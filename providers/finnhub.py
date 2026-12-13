"""Finnhub REST provider (blueprint 8.4) with 15s slot-based 4-key rotation, in-slot failover,
and per-key progressive backoff.

The key goes in the X-Finnhub-Token header only: never in a URL, a log line or an error message.
Keys are named "key #1", "key #2", ... everywhere they are logged or shown.

Key pool & Slot Rotation:
  * Slot rotation: In each 15s poll slot, ONE key is assigned to fetch all watched stocks.
    Next slot advances to the next healthy key after the one that last SUCCEEDED.
  * In-slot failover: If the assigned key fails partway through a batch (429, 401/403, 5xx, timeout),
    all prices received so far are preserved and the remaining stocks are immediately dispatched to
    the next healthy key in the same slot. Each key is tried at most once per slot.
  * Per-key 429 backoff: 60s on first 429, then 120s, then 240s on repeated 429s.
    Problem icon state for a key clears ONLY when that key's next attempt succeeds.
  * HTTP 401/403: Marked invalid (red), emits an immediate one-time notification event, and is only
    probed occasionally (every 15 min) or immediately if keys are updated.
  * Internet loss pre-check: Network connectivity loss is detected before blaming keys; offline
    failures never quarantine or mark keys as failed.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Callable, Optional
from urllib.parse import quote

from market_clock import ET, MarketCalendar
from models import OHLCBar, PriceTick, clean_company_name
from providers.base import (MalformedResponse, NetworkFailure, ProviderError, QuoteProvider,
                            RateLimited)

log = logging.getLogger("saw.finnhub")
BASE = "https://finnhub.io/api/v1"
MIN_GAP_S = 0.1                      # requests at least 100 ms apart
RATE_LIMIT_QUARANTINE_S = 60.0       # initial 429 cooldown (60s -> 120s -> 240s)
RATE_LIMIT_BACKOFFS_S = (60.0, 120.0, 240.0)
REJECTED_RETRY_S = 900.0             # a 401/403 key is probed again after 15 minutes
YAHOO_REGULAR_TTL_S = 900.0
YAHOO_EXT_TTL_S = 12.0
YAHOO_CLOSED_TTL_S = 300.0
YAHOO_ERROR_TTL_S = 15.0
FINNHUB_OUTAGE_COOLDOWN_S = 45.0
TOKEN_HEADER = "X-Finnhub-Token"
_KEY_SPLIT = re.compile(r"[,;\s]+")


def _is_read_timeout(exc: BaseException) -> bool:
    return any(cls.__name__ in ("ReadTimeout", "ReadTimeoutError") for cls in type(exc).__mro__)


def _dec(v) -> Optional[Decimal]:
    if isinstance(v, bool) or v is None:
        return None
    d = v if isinstance(v, Decimal) else Decimal(str(v))
    return d if d.is_finite() else None


def _pos_dec(v) -> Optional[Decimal]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    return d if (d.is_finite() and d > 0) else None


def _int_ts(v) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        t = int(v)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return t if t > 0 else None


def normalize_keys(api_key) -> list:
    """A string (one key, or several separated by commas) or a list/tuple of strings -> clean,
    de-duplicated, non-empty keys in the original order. Stray quotes and whitespace are trimmed."""
    if isinstance(api_key, str):
        items = [api_key]
    elif isinstance(api_key, (list, tuple)):
        items = list(api_key)
    else:
        items = []
    keys = []
    for item in items:
        if not isinstance(item, str):
            continue
        for part in _KEY_SPLIT.split(item):
            key = part.strip().strip('"\'').strip()
            if key and key not in keys:
                keys.append(key)
    return keys


def validate_api_key(api_key: str, *, session=None, timeout: float = 8.0) -> tuple[bool, str]:
    """Validate a Finnhub API key against /quote without logging or exposing the raw key."""
    keys = normalize_keys(api_key)
    if not keys:
        return False, "API key cannot be empty."
    key = keys[0]
    own_sess = session is None
    sess = session
    if own_sess:
        import requests
        sess = requests.Session()
    try:
        resp = sess.get(
            f"{BASE}/quote",
            params={"symbol": "AAPL"},
            headers={TOKEN_HEADER: key, "Accept": "application/json"},
            timeout=timeout,
        )
        code = int(getattr(resp, "status_code", 0) or 0)
        if code in (401, 403):
            return False, f"Invalid API key (HTTP {code})."
        if code == 429:
            return True, "Key valid (currently rate-limited, HTTP 429)."
        if code >= 500:
            return False, f"Finnhub server error (HTTP {code})."
        if code != 200:
            return False, f"Unexpected status from Finnhub (HTTP {code})."
        data = resp.json()
        if not isinstance(data, dict):
            return False, "Unexpected response from Finnhub."
        err = data.get("error")
        if isinstance(err, str) and err.strip():
            return False, "Finnhub rejected this key."
        if "c" in data or "pc" in data:
            return True, "Key valid"
        return False, "Unexpected response from Finnhub."
    except Exception:
        return False, "Could not reach Finnhub — check internet connection."
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:
                pass


class FinnhubProvider(QuoteProvider):
    name = "finnhub"

    def __init__(self, api_key: str | list[str], session=None, timeout: float = 8.0,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep_fn: Callable[[float], None] = time.sleep,
                 clock_fn: Callable[[], float] = time.monotonic,
                 internet_check_fn: Optional[Callable[[], bool]] = None):
        self._uses_real_http = (session is None)
        self.current_session: Optional[str] = None
        self.trading_periods: Optional[dict] = None
        self.key_source: str = "unknown"
        self._yahoo_lock = threading.RLock()
        self._yahoo_s = None
        self._yahoo_idle: list = []
        self._yahoo_all: list = []
        self._yahoo_closed: bool = False
        self._default_yahoo_s = None
        self._default_yahoo_get = None
        if session is None:
            import requests
            session = requests.Session()
            self._yahoo_s = self._make_yahoo_session()
            self._default_yahoo_s = self._yahoo_s
            self._default_yahoo_get = self._yahoo_s.get
            self._yahoo_idle = [self._yahoo_s]
            self._yahoo_all = [self._yahoo_s]
        keys = normalize_keys(api_key)
        self._s = session
        headers = {"Accept": "application/json"}
        if keys:
            headers[TOKEN_HEADER] = keys[0]
        self._s.headers.update(headers)
        self._timeout = timeout
        self._now, self._sleep, self._clock = now_fn, sleep_fn, clock_fn
        self._internet_check_fn = internet_check_fn
        self._last_call = None
        self._lock = threading.Lock()
        self._count_lock = threading.Lock()
        self.bad_symbols = 0          # malformed answers seen (for the error counter)
        self.network_errors = 0       # per-symbol transient network failures skipped in a batch

        # ---- key pool. _pool_lock guards everything below and is never held during I/O --------
        self._keys = keys
        self._slots = keys or [None]            # keyless mode: one anonymous slot, no token header
        self._multi = len(keys) > 1             # failover and quarantine gating only exist with 2+ keys
        self._pool_lock = threading.Lock()
        self._next = 0                          # slot pointer: next key to lead a fetch_quotes slot
        self._status_next = 0                   # independent pointer for fetch_market_status (_get)
        self._calls = [0] * len(self._slots)    # attempts per slot (diagnostics)
        self.quarantined_until: dict = {}       # key -> monotonic deadline after a 429
        self.rejected_until: dict = {}          # key -> monotonic deadline after a 401/403
        self._rate_limit_strikes: dict = {}     # key -> consecutive 429 count (1->60s, 2->120s, 3+->240s)
        self._rate_limited_active: set = set()  # keys whose 429 icon stays until next attempt succeeds
        self._rejected_active: set = set()      # keys whose 401/403 icon stays until next attempt succeeds
        self._notified_invalid_keys: set = set()  # 1-based key numbers already notified once for 401/403
        self._invalid_key_events: deque = deque(maxlen=20)  # (key_num, code) for immediate notification
        self._server_down: bool = False         # True when 5xx or Finnhub timeout encountered, cleared on next 200 OK
        self._offline: bool = False             # True when internet connectivity check fails
        self._using_yahoo_fallback: bool = False
        self._finnhub_down_until: float = 0.0
        self._last_reject_code = 401
        self._notices: deque = deque(maxlen=20)
        self._ext_regular_cache: dict[str, tuple[float, dict]] = {}
        self._ext_session_cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self._yahoo_err_until: dict[str, float] = {}

    @staticmethod
    def _make_yahoo_session():
        """Create a token-free requests.Session for public Yahoo Finance chart requests."""
        import requests
        from requests.adapters import HTTPAdapter

        ys = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
        ys.mount("https://", adapter)
        ys.mount("http://", adapter)
        ys.headers.update({
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
            "Accept": "application/json",
        })
        return ys

    @contextmanager
    def _yahoo_session(self):
        """Check out a dedicated Yahoo session so concurrent workers never mutate one CookieJar."""
        pooled = False
        sess = None
        with self._yahoo_lock:
            ys = self._yahoo_s
            if ys is None:
                sess = None
            elif ys is not self._default_yahoo_s or getattr(ys, "get", None) != self._default_yahoo_get:
                sess = ys
            elif self._yahoo_closed:
                sess = None
            else:
                pooled = True
                if self._yahoo_idle:
                    sess = self._yahoo_idle.pop()
                else:
                    sess = self._make_yahoo_session()
                    self._yahoo_all.append(sess)
        try:
            yield sess
        finally:
            if pooled and sess is not None:
                to_close = None
                with self._yahoo_lock:
                    if self._yahoo_closed or len(self._yahoo_idle) >= 8:
                        self._yahoo_all = [s for s in self._yahoo_all if s is not sess]
                        to_close = sess
                    else:
                        self._yahoo_idle.append(sess)
                if to_close is not None:
                    try:
                        to_close.close()
                    except Exception:
                        pass

    def __repr__(self) -> str:                  # never include a key
        return f"<FinnhubProvider keys={len(self._keys)}>"

    # ---- key pool & status -----------------------------------------------------------------
    @property
    def key_count(self) -> int:
        return len(self._keys)

    def set_keys(self, api_key: str | list[str]) -> int:
        """Hot-swap the Finnhub API key pool while preserving retained key call counts."""
        new_keys = normalize_keys(api_key)
        with self._pool_lock:
            old_calls = {k: self._calls[i] for i, k in enumerate(self._keys) if i < len(self._calls)}
            new_calls = [old_calls.get(k, 0) for k in new_keys] if new_keys else [0]
            new_set = set(new_keys)
            added = new_set - set(self._keys)
            self._keys = new_keys
            self._slots = new_keys or [None]
            self._multi = len(new_keys) > 1
            self._calls = new_calls
            for d in (self.quarantined_until, self.rejected_until, self._rate_limit_strikes):
                for k in list(d):
                    if k not in new_set or k in added:
                        d.pop(k, None)
            self._rate_limited_active = {k for k in self._rate_limited_active if k in new_set and k not in added}
            self._rejected_active = {k for k in self._rejected_active if k in new_set and k not in added}
            self._notified_invalid_keys.clear()
            self._next = 0
            self._status_next = 0
            self._finnhub_down_until = 0.0
            self._using_yahoo_fallback = False
        if new_keys:
            self._s.headers[TOKEN_HEADER] = new_keys[0]
        else:
            self._s.headers.pop(TOKEN_HEADER, None)
        return len(new_keys)

    def _usable(self, key, now: float) -> bool:           # caller holds _pool_lock
        return (self.quarantined_until.get(key, 0.0) <= now
                and self.rejected_until.get(key, 0.0) <= now)

    def usable_key_count(self) -> int:
        now = self._clock()
        with self._pool_lock:
            return sum(1 for k in self._keys if self._usable(k, now))

    def healthy_key_count(self) -> int:
        now = self._clock()
        with self._pool_lock:
            return sum(1 for k in self._keys if self._usable(k, now)
                       and k not in self._rate_limited_active
                       and k not in self._rejected_active)

    def pool_status(self) -> list:
        """One dict per key for the UI:
        - num: 1-based key index
        - label: 'key #N'
        - state: 'ok' | 'rate_limited' | 'rejected'
          Note: per spec 3.4, a problem icon disappears ONLY when that key's next attempt SUCCEEDS,
          not merely when its cooldown timer expires.
        - retry_in_s: seconds remaining on current cooldown/probe timer (0.0 if ready to retry)
        - calls: total HTTP calls made with this key
        """
        now = self._clock()
        out = []
        with self._pool_lock:
            for i, k in enumerate(self._keys):
                rejected_wait = max(0.0, self.rejected_until.get(k, 0.0) - now)
                cooling_wait = max(0.0, self.quarantined_until.get(k, 0.0) - now)
                if k in self._rejected_active or rejected_wait > 0:
                    state, wait = "rejected", rejected_wait
                elif k in self._rate_limited_active or cooling_wait > 0:
                    state, wait = "rate_limited", cooling_wait
                else:
                    state, wait = "ok", 0.0
                out.append({
                    "num": i + 1,
                    "label": f"key #{i + 1}",
                    "state": state,
                    "retry_in_s": round(wait, 1),
                    "calls": self._calls[i],
                })
        return out

    @property
    def server_down(self) -> bool:
        with self._pool_lock:
            return self._server_down

    @property
    def is_offline(self) -> bool:
        with self._pool_lock:
            return self._offline

    @property
    def using_yahoo_fallback(self) -> bool:
        with self._pool_lock:
            return self._using_yahoo_fallback

    def pop_notices(self) -> list:
        """Pool events since the last call (key rejected, key back). Each is returned once."""
        with self._pool_lock:
            out = list(self._notices)
            self._notices.clear()
        return out

    def pop_invalid_key_events(self) -> list[tuple[int, int]]:
        """Returns list of (key_number_1_based, http_code) for keys newly marked 401/403.
        Each invalid key is emitted at most once per outage so the user receives a single immediate
        desktop notification."""
        with self._pool_lock:
            out = list(self._invalid_key_events)
            self._invalid_key_events.clear()
        return out

    def _acquire_slot_key(self, tried: set, status: bool = False) -> Optional[int]:
        """Select the next healthy key for the current slot, starting from the quote or status
        pointer, skipping keys already tried in this slot or in cooldown/rejected quarantine."""
        now = self._clock()
        with self._pool_lock:
            n = len(self._slots)
            start = self._status_next if status else self._next
            for step in range(n):
                i = (start + step) % n
                if i in tried:
                    continue
                if self._multi and not self._usable(self._slots[i], now):
                    continue
                return i
        return None

    def _record_call(self, idx: int) -> None:
        with self._pool_lock:
            self._calls[idx] += 1

    def _on_ok(self, idx: int) -> None:
        key = self._slots[idx]
        with self._pool_lock:
            self._offline = False
            self._server_down = False
            self._using_yahoo_fallback = False
            self._finnhub_down_until = 0.0
            was_rejected = (self.rejected_until.pop(key, None) is not None) or (key in self._rejected_active)
            self.quarantined_until.pop(key, None)
            self._rate_limit_strikes.pop(key, None)
            self._rate_limited_active.discard(key)
            self._rejected_active.discard(key)
            self._notified_invalid_keys.discard(idx + 1)
            if was_rejected and self._multi:
                self._notices.append(f"Finnhub key #{idx + 1} works again and is back in rotation.")
        if was_rejected:
            log.info("key #%d accepted again; back in rotation", idx + 1)

    def _on_slot_key_succeeded(self, idx: int, status: bool = False) -> None:
        """Rotation advances to the NEXT key after the one that last SUCCEEDED."""
        with self._pool_lock:
            n = len(self._slots)
            nxt = (idx + 1) % n
            if status:
                self._status_next = nxt
            else:
                self._next = nxt

    def _on_rate_limited(self, idx: int) -> RateLimited:
        key = self._slots[idx]
        now = self._clock()
        with self._pool_lock:
            self._offline = False
            strikes = self._rate_limit_strikes.get(key, 0) + 1
            self._rate_limit_strikes[key] = strikes
            cooldown = RATE_LIMIT_BACKOFFS_S[min(strikes - 1, len(RATE_LIMIT_BACKOFFS_S) - 1)]
            self.quarantined_until[key] = now + cooldown
            self._rate_limited_active.add(key)
            # A 429 proves the key itself is valid (not 401/403)
            self.rejected_until.pop(key, None)
            self._rejected_active.discard(key)
            self._notified_invalid_keys.discard(idx + 1)
            if len(self._slots) > 1:
                nxt = (idx + 1) % len(self._slots)
                if self._next == idx:
                    self._next = nxt
                if self._status_next == idx:
                    self._status_next = nxt
            healthy = sum(1 for k in self._keys if self._usable(k, now))
        log.warning("key #%d of %d rate limited (HTTP 429, strike #%d); quarantined %.0f s; %d healthy key(s) left",
                    idx + 1, len(self._slots), strikes, cooldown, healthy)
        return RateLimited(f"HTTP 429 on key #{idx + 1}")

    def _on_rejected(self, idx: int, code: int) -> ProviderError:
        key = self._slots[idx]
        now = self._clock()
        key_num = idx + 1
        with self._pool_lock:
            self._offline = False
            self.rejected_until[key] = now + REJECTED_RETRY_S
            self._rejected_active.add(key)
            self.quarantined_until.pop(key, None)
            self._rate_limited_active.discard(key)
            self._rate_limit_strikes.pop(key, None)
            self._last_reject_code = code
            if len(self._slots) > 1:
                nxt = (idx + 1) % len(self._slots)
                if self._next == idx:
                    self._next = nxt
                if self._status_next == idx:
                    self._status_next = nxt
            if key_num not in self._notified_invalid_keys:
                self._notified_invalid_keys.add(key_num)
                self._invalid_key_events.append((key_num, code))
            if self._multi:
                self._notices.append(f"Finnhub key #{key_num} was rejected (HTTP {code}) and is skipped.")
        log.warning("key #%d of %d rejected (HTTP %d); skipped, re-probe in %.0f min",
                    key_num, len(self._slots), code, REJECTED_RETRY_S / 60)
        return ProviderError(f"API key rejected (HTTP {code})")

    def _on_server_error(self, idx: int, code: int) -> RateLimited:
        with self._pool_lock:
            self._offline = False
            self._server_down = True
            if len(self._slots) > 1:
                nxt = (idx + 1) % len(self._slots)
                if self._next == idx:
                    self._next = nxt
                if self._status_next == idx:
                    self._status_next = nxt
        log.warning("Finnhub server error (HTTP %d) on key #%d", code, idx + 1)
        return RateLimited(f"HTTP {code}")

    def _exhausted(self, last: Optional[Exception]) -> Exception:
        """The exception to raise when no key is left for this slot."""
        if not self._multi:
            return last if last is not None else RateLimited("no usable key")
        if isinstance(last, NetworkFailure):
            return last
        now = self._clock()
        n = len(self._slots)
        with self._pool_lock:
            waits = [self.quarantined_until[k] - now for k in self._keys
                     if self.quarantined_until.get(k, 0.0) > now and self.rejected_until.get(k, 0.0) <= now]
            rejected_count = sum(
                1 for k in self._keys
                if self.rejected_until.get(k, 0.0) > now or k in self._rejected_active
            )
            server_down = self._server_down
            code = self._last_reject_code
        if waits:
            if rejected_count > 0:
                return RateLimited(
                    f"{rejected_count} of {n} keys rejected (HTTP {code}), {len(waits)} rate limited (HTTP 429); "
                    f"the next frees up in {min(waits):.0f} s"
                )
            if len(waits) == n:
                return RateLimited(f"HTTP 429 on all {n} keys; the next frees up in {min(waits):.0f} s")
            return RateLimited(f"HTTP 429 on {len(waits)} of {n} keys; the next frees up in {min(waits):.0f} s")
        if server_down and isinstance(last, RateLimited):
            return last
        if rejected_count > 0:
            if rejected_count == n:
                return ProviderError(f"API key rejected (HTTP {code}); all {n} keys in the pool were refused")
            return ProviderError(f"API key rejected (HTTP {code}); {rejected_count} of {n} keys in the pool were refused")
        if last is not None:
            return last
        return RateLimited("HTTP 429")

    # ---- connectivity pre-check & HTTP -----------------------------------------------------
    @staticmethod
    def _probe_internet() -> bool:
        """Lightweight TCP probe against reliable endpoints to distinguish Finnhub outage from offline."""
        for host in ("1.1.1.1", "query1.finance.yahoo.com"):
            try:
                with socket.create_connection((host, 443), timeout=1.5):
                    return True
            except OSError:
                continue
        return False

    def _is_internet_online(self) -> Optional[bool]:
        if self._internet_check_fn is not None:
            try:
                return bool(self._internet_check_fn())
            except Exception:
                return False
        if not self._uses_real_http:
            return None
        return self._probe_internet()

    def _classify_network_failure(self, exc: NetworkFailure) -> NetworkFailure:
        """Distinguish Finnhub read timeouts / Finnhub-only outages from actual internet loss."""
        is_srv = bool(getattr(exc, "server_timeout", False))
        if not is_srv and self._is_internet_online() is True:
            is_srv = True
        with self._pool_lock:
            if is_srv:
                self._offline = False
                self._server_down = True
                self._using_yahoo_fallback = False
            else:
                self._offline = True
                self._using_yahoo_fallback = False
        setattr(exc, "server_timeout", is_srv)
        return exc

    def _check_internet(self) -> None:
        """Detect network/internet connectivity failure BEFORE assigning blame to keys."""
        if self._internet_check_fn is not None:
            try:
                online = bool(self._internet_check_fn())
            except Exception:
                online = False
            if not online:
                with self._pool_lock:
                    self._offline = True
                    self._using_yahoo_fallback = False
                raise NetworkFailure("No internet connection")

    def _request_with_key(self, idx: int, path: str, params: dict):
        """Perform a single HTTP GET using slot `idx`. Raises NetworkFailure, RateLimited,
        ProviderError, or MalformedResponse."""
        self._check_internet()
        key = self._slots[idx]
        self._record_call(idx)
        with self._lock:
            if self._last_call is not None:                   # space requests >= 100 ms apart
                wait = MIN_GAP_S - (self._clock() - self._last_call)
                if wait > 0:
                    self._sleep(wait)
            if not self._uses_real_http and self._multi:      # fake session reads self._s.headers
                self._s.headers.update({TOKEN_HEADER: key})
            self._last_call = self._clock()
        try:
            if self._uses_real_http:
                req_headers = {TOKEN_HEADER: key} if key is not None else None
                r = self._s.get(BASE + path, params=params, timeout=self._timeout, headers=req_headers)
            else:
                r = self._s.get(BASE + path, params=params, timeout=self._timeout)
        except Exception as exc:                              # requests errors: never echo the text
            nf = NetworkFailure(type(exc).__name__)
            if _is_read_timeout(exc):
                setattr(nf, "server_timeout", True)
            raise nf
        code = r.status_code
        if code == 429:
            raise self._on_rate_limited(idx)
        if code in (401, 403):
            raise self._on_rejected(idx, code)
        if code >= 500:
            raise self._on_server_error(idx, code)
        if code != 200:
            raise MalformedResponse(f"HTTP {code}")
        self._on_ok(idx)
        try:
            return json.loads(r.text, parse_float=Decimal)
        except Exception:
            raise MalformedResponse("not JSON")

    def _get(self, path: str, params: dict):
        """Single-endpoint call (e.g. market status) with failover across available keys."""
        tried: set = set()
        last: Optional[Exception] = None
        while True:
            idx = self._acquire_slot_key(tried, status=True)
            if idx is None:
                raise self._exhausted(last)
            tried.add(idx)
            try:
                data = self._request_with_key(idx, path, params)
                self._on_slot_key_succeeded(idx, status=True)
                return data
            except (NetworkFailure, MalformedResponse):
                raise
            except (RateLimited, ProviderError) as exc:
                last = exc
                if not self._multi:
                    raise
                # For 5xx when single-call, if all keys aren't tried we can either fail over or stop;
                # trying next key at most once per slot satisfies section 2.2.
                continue

    # ---- interface -------------------------------------------------------------------------
    def fetch_quotes(self, symbols: list) -> list:
        """In each 15s slot, ONE key is assigned to fetch all watched stocks.
        If that key fails partway through the batch (HTTP 429, 401/403, 5xx, or timeout),
        KEEP all prices received so far and immediately dispatch the remaining stocks to the
        next available healthy key in the same slot.
        Try each key at most once per slot. Never enter an infinite retry loop."""
        symbols = list(symbols)
        if not symbols:
            return []

        self._check_internet()

        now_m = self._clock()
        with self._pool_lock:
            in_cooldown = self._uses_real_http and (now_m < self._finnhub_down_until)
            was_down_probe = self._uses_real_http and self._server_down and (self._finnhub_down_until > 0.0)
        if in_cooldown:
            fb_ticks = self._fetch_yahoo_fallback_ticks(symbols)
            if fb_ticks:
                with self._pool_lock:
                    self._offline = False
                    self._server_down = True
                    self._using_yahoo_fallback = True
                return fb_ticks
            with self._pool_lock:
                self._finnhub_down_until = 0.0
                self._using_yahoo_fallback = False
            raise self._classify_network_failure(NetworkFailure("No internet connection"))

        ticks: list[PriceTick] = []
        tried_keys: set[int] = set()
        last_exc: Optional[Exception] = None
        net_failures = 0
        consecutive_net_failures = 0
        last_net_exc: Optional[NetworkFailure] = None
        failed_symbols: list[str] = []
        aborted_on_net = False
        fail_limit = 1 if was_down_probe else 3

        sym_idx = 0
        current_key_idx = self._acquire_slot_key(tried_keys)
        if current_key_idx is None:
            raise self._exhausted(last_exc)
        tried_keys.add(current_key_idx)
        key_had_success = False

        while sym_idx < len(symbols):
            sym = symbols[sym_idx]
            try:
                raw = self._request_with_key(current_key_idx, "/quote", {"symbol": sym})
                key_had_success = True
                tick = self._parse_quote(sym, raw)
                ticks.append(tick)
                consecutive_net_failures = 0
                sym_idx += 1
            except MalformedResponse as exc:
                # Bad payload for one symbol: discard, count, continue with the same key
                consecutive_net_failures = 0
                with self._count_lock:
                    self.bad_symbols += 1
                log.warning("malformed quote for %s: %s", sym, exc)
                sym_idx += 1
            except NetworkFailure as exc:
                net_failures += 1
                consecutive_net_failures += 1
                last_net_exc = exc
                if sym not in failed_symbols:
                    failed_symbols.append(sym)
                with self._count_lock:
                    self.network_errors += 1
                log.warning("network failure for %s: %s", sym, exc)
                # Check if internet is completely down via pre-check hook if provided
                if self._internet_check_fn is not None:
                    try:
                        if not self._internet_check_fn():
                            with self._pool_lock:
                                self._offline = True
                                self._using_yahoo_fallback = False
                            if ticks:
                                self._enrich_ticks_yahoo(ticks)
                            exc.partial_ticks = list(ticks)
                            raise exc
                    except NetworkFailure:
                        raise
                    except Exception:
                        pass
                if consecutive_net_failures >= fail_limit:
                    for rem in symbols[sym_idx + 1:]:
                        if rem not in failed_symbols:
                            failed_symbols.append(rem)
                    aborted_on_net = True
                    break
                # Transient per-symbol timeout/connection error: skip symbol without blaming the key
                sym_idx += 1
            except (RateLimited, ProviderError) as exc:
                last_exc = exc
                # Single-key mode: abort batch immediately (or on 5xx) carrying partial_ticks
                if not self._multi:
                    if isinstance(exc, RateLimited):
                        if ticks:
                            self._enrich_ticks_yahoo(ticks)
                        exc.partial_ticks = list(ticks)
                    raise
                # Multi-key mode: fail over remaining symbols (starting with current `sym`)
                # to the next healthy key in the same 15s slot
                next_key_idx = self._acquire_slot_key(tried_keys)
                if next_key_idx is None:
                    final_exc = self._exhausted(last_exc)
                    if ticks:
                        self._enrich_ticks_yahoo(ticks)
                    if isinstance(final_exc, RateLimited):
                        final_exc.partial_ticks = list(ticks)
                    elif ticks:
                        # Attach partial_ticks even on ProviderError so partial batch data is never lost
                        setattr(final_exc, "partial_ticks", list(ticks))
                    raise final_exc
                tried_keys.add(next_key_idx)
                current_key_idx = next_key_idx
                key_had_success = False

        if ticks:
            self._enrich_ticks_yahoo(ticks)

        if failed_symbols and self._uses_real_http:
            fb_ticks = self._fetch_yahoo_fallback_ticks(failed_symbols)
            if fb_ticks:
                by_sym = {t.symbol: t for t in ticks}
                for ft in fb_ticks:
                    by_sym[ft.symbol] = ft
                merged = [by_sym.pop(s) for s in symbols if s in by_sym]
                major_outage = aborted_on_net or (not ticks) or (len(failed_symbols) >= 3)
                with self._pool_lock:
                    self._offline = False
                    if major_outage:
                        self._server_down = True
                        self._using_yahoo_fallback = True
                        self._finnhub_down_until = self._clock() + FINNHUB_OUTAGE_COOLDOWN_S
                    else:
                        self._server_down = False
                        self._using_yahoo_fallback = False
                        self._finnhub_down_until = 0.0
                if key_had_success and current_key_idx is not None:
                    self._on_slot_key_succeeded(current_key_idx)
                if major_outage:
                    log.warning(
                        "Finnhub timed out on %d symbol(s); served %d via Yahoo backup",
                        len(failed_symbols),
                        len(fb_ticks),
                    )
                else:
                    log.info(
                        "Finnhub timed out on %d symbol(s); backfilled %d via Yahoo",
                        len(failed_symbols),
                        len(fb_ticks),
                    )
                return merged

        if (aborted_on_net or (not ticks and net_failures)) and last_net_exc is not None:
            err = self._classify_network_failure(last_net_exc)
            if aborted_on_net:
                err.partial_ticks = list(ticks)
            raise err

        if key_had_success and current_key_idx is not None:
            self._on_slot_key_succeeded(current_key_idx)

        return ticks

    def _enrich_ticks_yahoo(self, ticks: list[PriceTick]) -> list[PriceTick]:
        if not self._uses_real_http or not ticks:
            return ticks
        idxs = [i for i, t in enumerate(ticks) if t.price > 0]
        if not idxs:
            return ticks
        if len(idxs) == 1:
            i = idxs[0]
            ticks[i] = self._apply_yahoo_extended(ticks[i].symbol, ticks[i])
            return ticks
        with ThreadPoolExecutor(max_workers=min(6, len(idxs))) as pool:
            for i, enriched in pool.map(
                lambda idx: (idx, self._apply_yahoo_extended(ticks[idx].symbol, ticks[idx])),
                idxs,
            ):
                ticks[i] = enriched
        return ticks

    def _parse_quote(self, sym: str, d) -> PriceTick:
        c = d.get("c") if isinstance(d, dict) else None
        if isinstance(c, bool) or not isinstance(c, (int, Decimal)):
            raise MalformedResponse("missing c")
        try:                                                   # junk numbers must only cost this symbol
            price = _dec(c)
            pc = _dec(d.get("pc"))
            chg, pct = _dec(d.get("d")), _dec(d.get("dp"))
            hi, lo = _dec(d.get("h")) or None, _dec(d.get("l")) or None
        except (ArithmeticError, ValueError, TypeError):
            raise MalformedResponse("bad number")
        if price is None or not price.is_finite() or price < 0: # 0 is allowed: it means "unknown symbol / no data"
            raise MalformedResponse("bad price")               # and the PriceFilter downstream ignores it
        t = d.get("t")
        ptime = None
        if isinstance(t, (int, Decimal)) and not isinstance(t, bool) and t:
            try:
                ptime = datetime.fromtimestamp(int(t), timezone.utc)
            except (OverflowError, OSError, ValueError):
                ptime = None
        return PriceTick(sym, price, pc if (pc is not None and pc > 0) else None,
                         chg, pct, hi, lo, ptime, self._now(), "finnhub")

    def _fetch_yahoo_extended(self, sym: str) -> Optional[dict]:
        """Fetch pre/regular/after-hours prices for `sym` from Yahoo v8 chart endpoint
        using the separate token-free session (never sends X-Finnhub-Token)."""
        if not self._uses_real_http:
            return None
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(sym, safe='')}"
        params = {"interval": "1m", "range": "1d", "includePrePost": "true"}
        try:
            with self._yahoo_session() as ys:
                if ys is None:
                    return None
                r = ys.get(url, params=params, timeout=3.0)
            if r.status_code != 200:
                return None
            data = json.loads(r.text, parse_float=Decimal)
            result = (data.get("chart") or {}).get("result") or []
            if not result:
                return None
            r0 = result[0]
            meta = r0.get("meta") or {}
        except Exception as exc:
            log.debug("yahoo extended fetch failed for %s: %s", sym, type(exc).__name__)
            return None

        periods = meta.get("currentTradingPeriod") or {}
        timestamps = r0.get("timestamp") or []
        quote_list = (r0.get("indicators") or {}).get("quote") or []
        q0 = quote_list[0] if quote_list and isinstance(quote_list[0], dict) else {}
        closes = q0.get("close") or []
        highs = q0.get("high") or []
        lows = q0.get("low") or []

        def _bounds(key: str) -> tuple[Optional[int], Optional[int]]:
            w = periods.get(key) if isinstance(periods, dict) else None
            if not isinstance(w, dict):
                return None, None
            return _int_ts(w.get("start")), _int_ts(w.get("end"))

        reg_s, reg_e = _bounds("regular")
        _, post_e = _bounds("post")
        if reg_s is not None and reg_e is not None and reg_s < reg_e:
            with self._yahoo_lock:
                self.trading_periods = {"regular_start": reg_s, "regular_end": reg_e, "post_end": post_e}

        def _last_bar(key: str) -> tuple[Optional[Decimal], Optional[int]]:
            start, end = _bounds(key)
            best_p, best_t = None, None
            if start is not None and end is not None:
                for ts_raw, cl_raw in zip(timestamps, closes):
                    ts = _int_ts(ts_raw)
                    if ts is None or not (start <= ts <= end):
                        continue
                    p = _pos_dec(cl_raw)
                    if p is not None:
                        best_p, best_t = p, ts
                if best_p is not None:
                    return best_p, best_t
            if key == "post" and self.current_session in ("PRE", "REGULAR", "OPEN"):
                return None, None
            if key == "post" and self.current_session == "AFTER" and start is not None and end is not None:
                return None, None

            # Fallback when currentTradingPeriod bounds are on another date (e.g. weekend/holiday)
            dated_bars: list[tuple[str, int, int, Decimal]] = []
            for ts_raw, cl_raw in zip(timestamps, closes):
                ts = _int_ts(ts_raw)
                p = _pos_dec(cl_raw)
                if ts is None or p is None:
                    continue
                dt_et = datetime.fromtimestamp(ts, timezone.utc).astimezone(ET)
                hm = dt_et.hour * 60 + dt_et.minute
                dated_bars.append((dt_et.strftime("%Y-%m-%d"), hm, ts, p))
            if not dated_bars:
                return None, None
            latest_date = max(d for d, _, _, _ in dated_bars)
            early = MarketCalendar().is_early_close(date.fromisoformat(latest_date))
            close_m = 780 if early else 960
            after_end_m = 1020 if early else 1200
            windows = {"pre": (240, 570), "regular": (570, close_m), "post": (close_m, after_end_m)}
            win = windows.get(key)
            if not win:
                return None, None
            lo_m, hi_m = win
            for d, hm, ts, p in dated_bars:
                if d == latest_date and lo_m <= hm < hi_m:
                    best_p, best_t = p, ts
            return best_p, best_t

        def _extract(price_key: str, time_key: str, period_key: str,
                     allow_outside_window: bool = False) -> tuple[Optional[Decimal], Optional[int]]:
            p = _pos_dec(meta.get(price_key))
            ts = _int_ts(meta.get(time_key))
            start, end = _bounds(period_key)
            if p is not None:
                if start is not None and end is not None and ts is not None:
                    if start <= ts <= end or allow_outside_window:
                        return p, ts
                elif allow_outside_window or not (period_key == "post" and self.current_session in ("PRE", "REGULAR", "OPEN")):
                    return p, ts
            return _last_bar(period_key)

        pre_price, pre_ts = _extract("preMarketPrice", "preMarketTime", "pre", allow_outside_window=True)
        reg_price, reg_ts = _extract("regularMarketPrice", "regularMarketTime", "regular",
                                     allow_outside_window=True)
        ah_price, ah_ts = _extract("postMarketPrice", "postMarketTime", "post",
                                   allow_outside_window=(self.current_session == "CLOSED"))

        pre_s, pre_e = _bounds("pre")
        has_reg_bars = False
        if reg_s is not None and reg_e is not None:
            for idx, ts_raw in enumerate(timestamps):
                ts = _int_ts(ts_raw)
                if ts is not None and reg_s <= ts <= reg_e:
                    if (idx < len(closes) and _pos_dec(closes[idx]) is not None) or (
                        idx < len(highs) and _pos_dec(highs[idx]) is not None
                    ):
                        has_reg_bars = True
                        break

        pre_low: Optional[Decimal] = None
        pre_high: Optional[Decimal] = None
        if pre_s is not None and pre_e is not None and not (self.current_session == "PRE" and has_reg_bars):
            for idx, ts_raw in enumerate(timestamps):
                ts = _int_ts(ts_raw)
                if ts is None or not (pre_s <= ts <= pre_e):
                    continue
                bar_hi = _pos_dec(highs[idx]) if idx < len(highs) else None
                bar_lo = _pos_dec(lows[idx]) if idx < len(lows) else None
                bar_cl = _pos_dec(closes[idx]) if idx < len(closes) else None
                vals = [v for v in (bar_hi, bar_lo, bar_cl) if v is not None]
                if vals:
                    cand_hi = max(vals)
                    cand_lo = min(vals)
                    pre_high = cand_hi if pre_high is None else max(pre_high, cand_hi)
                    pre_low = cand_lo if pre_low is None else min(pre_low, cand_lo)
            if pre_price is not None and pre_price > 0 and pre_ts is not None and pre_s <= pre_ts <= pre_e:
                pre_high = pre_price if pre_high is None else max(pre_high, pre_price)
                pre_low = pre_price if pre_low is None else min(pre_low, pre_price)

        reg_low = _pos_dec(meta.get("regularMarketDayLow"))
        reg_high = _pos_dec(meta.get("regularMarketDayHigh"))
        if reg_low is not None and reg_high is not None and reg_low > reg_high:
            reg_low, reg_high = reg_high, reg_low
        prev_close = _pos_dec(meta.get("chartPreviousClose")) or _pos_dec(meta.get("previousClose"))
        raw_name = meta.get("shortName") or meta.get("longName")
        comp_name = clean_company_name(raw_name) or None
        return {
            "pre_price": pre_price, "pre_ts": pre_ts,
            "reg_price": reg_price, "reg_ts": reg_ts,
            "ah_price": ah_price, "ah_ts": ah_ts,
            "pre_low": pre_low, "pre_high": pre_high,
            "reg_low": reg_low, "reg_high": reg_high,
            "prev_close": prev_close,
            "company_name": comp_name,
        }

    def _get_yahoo_extended(self, sym: str, *, fallback_live: bool = False) -> Optional[dict]:
        """Fetch/cache extended-hours and regular quote metadata from Yahoo."""
        sess = self.current_session
        is_regular = sess in ("REGULAR", "OPEN")
        sess_key = str(sess or "CLOSED")
        if is_regular and fallback_live:
            ttl = YAHOO_EXT_TTL_S
            cache_key = (sym, f"{sess_key}:live")
        else:
            ttl = YAHOO_REGULAR_TTL_S if is_regular else (
                YAHOO_EXT_TTL_S if sess in ("PRE", "AFTER") else YAHOO_CLOSED_TTL_S
            )
            cache_key = (sym, sess_key)
        now_m = self._clock()
        ext = None
        stale_ext = None
        skip_fetch = False
        with self._yahoo_lock:
            cached = (
                self._ext_regular_cache.get(sym)
                if (is_regular and not fallback_live)
                else self._ext_session_cache.get(cache_key)
            )
            if cached is not None:
                stale_ext = cached[1]
                if (now_m - cached[0]) < ttl:
                    ext = cached[1]
            if ext is None and now_m < self._yahoo_err_until.get(sym, 0.0):
                skip_fetch = True
                ext = None if fallback_live else stale_ext
        if ext is None and not skip_fetch:
            try:
                fetched = self._fetch_yahoo_extended(sym)
            except Exception as exc:
                log.debug("yahoo extended parse failed for %s: %s", sym, type(exc).__name__)
                fetched = None
            with self._yahoo_lock:
                if fetched:
                    self._yahoo_err_until.pop(sym, None)
                    ts_now = self._clock()
                    if is_regular and not fallback_live:
                        self._ext_regular_cache[sym] = (ts_now, fetched)
                    else:
                        self._ext_session_cache[cache_key] = (ts_now, fetched)
                    ext = fetched
                else:
                    self._yahoo_err_until[sym] = self._clock() + YAHOO_ERROR_TTL_S
                    ext = None if fallback_live else stale_ext
        return ext

    def _apply_yahoo_extended(self, sym: str, tick: PriceTick) -> PriceTick:
        """Overlay extended-hours prices onto `tick` without failing the Finnhub batch."""
        sess = self.current_session
        is_regular = sess in ("REGULAR", "OPEN")
        ext = self._get_yahoo_extended(sym, fallback_live=False)
        if not ext:
            if sess == "PRE":
                return replace(tick, day_low=None, day_high=None)
            return tick

        pre_price = ext["pre_price"]
        reg_price = (tick.price if (is_regular or sess in ("AFTER", "CLOSED")) and tick.price > 0
                     else (ext["reg_price"] or tick.price))
        ah_price = ext["ah_price"]

        if sess == "PRE":
            live_price, live_ts = pre_price, ext["pre_ts"]
        elif is_regular:
            live_price, live_ts = None, None
        elif sess == "AFTER":
            live_price, live_ts = ah_price, ext["ah_ts"]
        else:
            live_price = ah_price or reg_price or pre_price
            if ah_price:
                live_ts = ext["ah_ts"]
            elif ext["reg_price"]:
                live_ts = ext["reg_ts"]
            else:
                live_ts = ext["pre_ts"]

        pc = tick.prev_close or ext["prev_close"]
        new_price = live_price if (live_price is not None and live_price > 0) else tick.price
        chg, pct = tick.change, tick.change_pct
        if live_price is not None and live_price > 0 and pc is not None and pc > 0:
            chg = live_price - pc
            pct = (chg / pc) * Decimal("100")
        ptime = tick.provider_time
        if live_ts:
            try:
                ptime = datetime.fromtimestamp(live_ts, timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass
        kwargs = {
            "price": new_price,
            "prev_close": pc,
            "change": chg,
            "change_pct": pct,
            "provider_time": ptime,
        }
        if hasattr(tick, "pre_price"):
            kwargs.update({
                "pre_price": pre_price,
                "reg_price": reg_price,
                "ah_price": ah_price,
                "session_kind": sess,
            })
        if hasattr(tick, "company_name"):
            kwargs["company_name"] = ext.get("company_name") or getattr(tick, "company_name", None)
        if sess == "PRE":
            kwargs["day_low"] = ext.get("pre_low")
            kwargs["day_high"] = ext.get("pre_high")
        return replace(tick, **kwargs)

    def _build_yahoo_fallback_tick(self, sym: str) -> Optional[PriceTick]:
        """Build a full live PriceTick directly from Yahoo Finance when Finnhub times out."""
        ext = self._get_yahoo_extended(sym, fallback_live=True)
        if not ext:
            return None
        sess = self.current_session
        pre_price, reg_price, ah_price = ext["pre_price"], ext["reg_price"], ext["ah_price"]
        if sess == "PRE":
            candidates = ((pre_price, ext["pre_ts"]), (reg_price, ext["reg_ts"]), (ah_price, ext["ah_ts"]))
            day_low, day_high = ext.get("pre_low"), ext.get("pre_high")
        elif sess in ("REGULAR", "OPEN"):
            candidates = ((reg_price, ext["reg_ts"]),)
            day_low, day_high = ext.get("reg_low"), ext.get("reg_high")
        elif sess == "AFTER":
            candidates = ((ah_price, ext["ah_ts"]), (reg_price, ext["reg_ts"]))
            day_low, day_high = ext.get("reg_low"), ext.get("reg_high")
        else:
            candidates = ((ah_price, ext["ah_ts"]), (reg_price, ext["reg_ts"]), (pre_price, ext["pre_ts"]))
            day_low, day_high = ext.get("reg_low"), ext.get("reg_high")
        price, ts = next(((p, t) for p, t in candidates if p is not None and p > 0), (None, None))
        if price is None or price <= 0:
            return None
        pc = ext.get("prev_close")
        if pc is not None and pc > 0:
            chg = price - pc
            pct = (chg / pc) * Decimal("100")
        else:
            chg = pct = None
        ptime = None
        if ts:
            try:
                ptime = datetime.fromtimestamp(int(ts), timezone.utc)
            except (OverflowError, OSError, ValueError):
                ptime = None
        return PriceTick(
            symbol=sym,
            price=price,
            prev_close=pc,
            change=chg,
            change_pct=pct,
            day_high=day_high,
            day_low=day_low,
            provider_time=ptime,
            fetched_at=self._now(),
            source="yahoo_fallback",
            pre_price=pre_price,
            reg_price=reg_price,
            ah_price=ah_price,
            session_kind=sess,
            company_name=ext.get("company_name"),
        )

    def _fetch_yahoo_fallback_ticks(self, symbols: list[str]) -> list[PriceTick]:
        if not self._uses_real_http or not symbols:
            return []
        if len(symbols) == 1:
            t = self._build_yahoo_fallback_tick(symbols[0])
            return [t] if t is not None else []
        with ThreadPoolExecutor(max_workers=min(6, len(symbols))) as pool:
            built = list(pool.map(self._build_yahoo_fallback_tick, symbols))
        return [t for t in built if t is not None]

    def fetch_market_status(self) -> Optional[dict]:
        d = self._get("/stock/market-status", {"exchange": "US"})
        if not isinstance(d, dict) or "isOpen" not in d:
            raise MalformedResponse("market status")
        return {"isOpen": bool(d["isOpen"]), "holiday": d.get("holiday"), "session": d.get("session")}

    def fetch_intraday_bars(self, symbols: list, since: datetime, until: datetime) -> dict[str, list[OHLCBar]]:
        """Fetch 1-minute pre/regular/after-hours OHLC bars from Yahoo v8 chart API
        using the token-free `_yahoo_s` session for offline alert catch-up."""
        if not self._uses_real_http or self._yahoo_s is None or not symbols:
            return {}
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until <= since:
            return {}
        out: dict[str, list[OHLCBar]] = {}
        attempted = 0
        errors = 0
        for raw_sym in symbols:
            sym = str(raw_sym).upper().strip()
            if not sym:
                continue
            attempted += 1
            try:
                bars = self._fetch_yahoo_1m_bars(sym, since, until)
            except NetworkFailure as exc:
                errors += 1
                log.debug("yahoo 1m bars fetch failed for %s: %s", sym, exc)
                continue
            if bars:
                out[sym] = bars
        if attempted > 0 and errors == attempted:
            raise NetworkFailure("offline catch-up failed")
        return out

    def _fetch_yahoo_1m_bars(self, sym: str, since: datetime, until: datetime,
                             rng: Optional[str] = None) -> list[OHLCBar]:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(sym, safe='')}"
        p1 = max(0, int(since.timestamp()) - 60)
        p2 = int(until.timestamp()) + 60
        params = {"interval": "1m", "period1": p1, "period2": p2, "includePrePost": "true"}
        try:
            with self._yahoo_session() as ys:
                if ys is None:
                    raise NetworkFailure("no yahoo session")
                r = ys.get(url, params=params, timeout=5.0)
        except NetworkFailure:
            raise
        except Exception as exc:
            raise NetworkFailure(type(exc).__name__) from exc
        if r.status_code != 200:
            raise NetworkFailure(f"HTTP {r.status_code}")
        try:
            data = json.loads(r.text, parse_float=Decimal)
            result = (data.get("chart") or {}).get("result") or []
            if not result:
                return []
            r0 = result[0]
            meta = r0.get("meta") or {}
        except Exception as exc:
            log.debug("yahoo 1m bars parse failed for %s: %s", sym, type(exc).__name__)
            return []

        timestamps = r0.get("timestamp") or []
        quote_list = (r0.get("indicators") or {}).get("quote") or []
        q0 = quote_list[0] if quote_list and isinstance(quote_list[0], dict) else {}
        opens = q0.get("open") or []
        highs = q0.get("high") or []
        lows = q0.get("low") or []
        closes = q0.get("close") or []
        same_et_day = since.astimezone(ET).date() == until.astimezone(ET).date()
        prev_close = (
            _pos_dec(meta.get("previousClose"))
            or _pos_dec(meta.get("regularMarketPreviousClose"))
            or (_pos_dec(meta.get("chartPreviousClose")) if same_et_day else None)
        )

        by_ts: dict[datetime, OHLCBar] = {}
        for idx, ts_raw in enumerate(timestamps):
            ts_int = _int_ts(ts_raw)
            if ts_int is None:
                continue
            try:
                bar_dt = datetime.fromtimestamp(ts_int, timezone.utc)
            except (OverflowError, OSError, ValueError):
                continue
            if bar_dt <= since or bar_dt > until:
                continue
            cl = _pos_dec(closes[idx]) if idx < len(closes) else None
            if cl is None:
                continue
            op = (_pos_dec(opens[idx]) if idx < len(opens) else None) or cl
            hi = (_pos_dec(highs[idx]) if idx < len(highs) else None) or cl
            lo = (_pos_dec(lows[idx]) if idx < len(lows) else None) or cl
            hi = max(hi, op, cl, lo)
            lo = min(lo, op, cl, hi)
            by_ts[bar_dt] = OHLCBar(
                symbol=sym,
                time=bar_dt,
                open=op,
                high=hi,
                low=lo,
                close=cl,
                prev_close=prev_close,
                source="yahoo_1m",
            )
        return [by_ts[k] for k in sorted(by_ts)]

    # ---- teardown --------------------------------------------------------------------------
    def close(self) -> None:
        """Close the HTTP session's socket pool. Safe to call twice or during shutdown; it does not
        take the request lock, so it never blocks the caller behind a request in flight."""
        sessions = [self._s]
        with self._yahoo_lock:
            self._yahoo_closed = True
            for ys in (self._yahoo_s, *self._yahoo_all):
                if ys is not None and not any(ys is s for s in sessions):
                    sessions.append(ys)
            self._yahoo_idle.clear()
            self._yahoo_all.clear()
        for sess in sessions:
            if sess is None:
                continue
            try:
                sess.close()
            except Exception as exc:
                log.info("session close failed: %s", type(exc).__name__)