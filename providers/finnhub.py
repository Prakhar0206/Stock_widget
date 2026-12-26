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
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable, Optional
from urllib.parse import quote

try:
    from charts import yahoo_symbol
except ImportError:
    _US_SHARE_CLASS_RE = re.compile(r"^([A-Z0-9]+)\.([A-C])$")

    def yahoo_symbol(symbol: str) -> str:
        sym = str(symbol or "").strip().upper()
        m = _US_SHARE_CLASS_RE.match(sym)
        return f"{m.group(1)}-{m.group(2)}" if m else sym

from market_clock import ET, MarketCalendar
from models import OHLCBar, PriceTick, clean_company_name
from providers.base import (MalformedResponse, NetworkFailure, ProviderError, QuoteProvider,
                            RateLimited)
from symbol_search import SymbolSuggestion, normalize_us_symbol, search_yahoo_symbols

log = logging.getLogger("saw.finnhub")
BASE = "https://finnhub.io/api/v1"
MIN_GAP_S = 0.1                      # requests at least 100 ms apart
RATE_LIMIT_BACKOFFS_S = (60.0, 120.0, 240.0)
REJECTED_RETRY_S = 900.0             # a 401/403 key is probed again after 15 minutes
YAHOO_REGULAR_TTL_S = 900.0
YAHOO_EXT_TTL_S = 12.0
YAHOO_CLOSED_TTL_S = 300.0
YAHOO_ERROR_TTL_S = 15.0
YAHOO_429_COOLDOWN_S = 60.0
YAHOO_STALE_MAX_AGE_S = 300.0
YAHOO_STALE_CLOSED_MAX_AGE_S = 900.0
YAHOO_LIVE_POOL_TIMEOUT_S = 15.0
YAHOO_CATCHUP_POOL_TIMEOUT_S = 30.0
NET_PROBE_CACHE_TTL_S = 5.0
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
        headers_map = getattr(resp, "headers", None)
        ctype = ""
        if hasattr(headers_map, "get"):
            ctype = str(headers_map.get("Content-Type") or headers_map.get("content-type") or "").lower()
        raw_text = getattr(resp, "text", None)
        text_str = raw_text if isinstance(raw_text, str) else ""
        if (ctype and "json" not in ctype) or text_str.lstrip().startswith("<"):
            return False, "Finnhub returned non-JSON content (check proxy or captive portal)."
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError):
            return False, "Finnhub returned invalid JSON (check proxy or captive portal)."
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
        self._is_fake_session = (session is not None)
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
        self._default_s = None
        self._default_s_get = None
        self._http_local = threading.local()
        self._http_sessions: list = []
        if session is None:
            import requests
            session = requests.Session()
            self._default_s = session
            self._default_s_get = session.get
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
        self._pool_gen: int = 0
        self._next = 0                          # slot pointer: next key to lead a fetch_quotes slot
        self._status_next = 0                   # independent pointer for fetch_market_status (_get)
        self._calls = [0] * len(self._slots)    # attempts per slot (diagnostics)
        self.quarantined_until: dict = {}       # key -> monotonic deadline after a 429
        self.rejected_until: dict = {}          # key -> monotonic deadline after a 401/403
        self._rate_limit_strikes: dict = {}     # key -> consecutive 429 count (1->60s, 2->120s, 3+->240s)
        self._rate_limited_active: set = set()  # keys whose 429 icon stays until next attempt succeeds
        self._rejected_active: set = set()      # keys whose 401/403 icon stays until next attempt succeeds
        self._notified_invalid_keys: set = set()  # raw keys already notified once for 401/403
        self._invalid_key_events: deque = deque(maxlen=20)  # (key_num, code) for immediate notification
        self._net_probe_lock = threading.Lock()
        self._net_probe_cache: Optional[tuple[bool, float, datetime]] = None
        self._server_down: bool = False         # True when 5xx or Finnhub timeout encountered, cleared on next 200 OK
        self._offline: bool = False             # True when internet connectivity check fails
        self._using_yahoo_fallback: bool = False
        self._finnhub_down_until: float = 0.0
        self._last_reject_code = 401
        self._notices: deque = deque(maxlen=20)
        self._ext_regular_cache: dict[str, tuple[float, str, dict]] = {}
        self._ext_session_cache: dict[tuple[str, str], tuple[float, str, dict]] = {}
        self._yahoo_err_until: dict[str, float] = {}
        self._yahoo_429_until: float = 0.0
        self._yahoo_pool: Optional[ThreadPoolExecutor] = None
        self._last_intraday_failed_symbols: list[str] = []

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
        with self._pool_lock:
            return len(self._keys)

    def set_keys(self, api_key: str | list[str]) -> int:
        """Hot-swap the Finnhub API key pool while preserving retained key call counts."""
        new_keys = normalize_keys(api_key)
        with self._pool_lock:
            old_calls = {k: self._calls[i] for i, k in enumerate(self._keys) if i < len(self._calls)}
            new_calls = [old_calls.get(k, 0) for k in new_keys] if new_keys else [0]
            new_set = set(new_keys)
            added = new_set - set(self._keys)
            self._pool_gen += 1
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
            self._invalid_key_events.clear()
            self._notices.clear()
            self._next = 0
            self._status_next = 0
            self._server_down = False
            self._offline = False
            self._finnhub_down_until = 0.0
            self._using_yahoo_fallback = False
        with self._lock:
            if new_keys:
                self._s.headers[TOKEN_HEADER] = new_keys[0]
            else:
                self._s.headers.pop(TOKEN_HEADER, None)
        return len(new_keys)

    def _get_http_session(self):
        """Return a thread-local requests.Session for real HTTP so concurrent threads
        never mutate a shared Session's headers/cookies, while preserving injected fakes."""
        if (
            self._uses_real_http
            and not self._is_fake_session
            and self._default_s is not None
            and self._s is self._default_s
            and getattr(self._s, "get", None) == self._default_s_get
        ):
            sess = getattr(self._http_local, "session", None)
            if sess is None:
                import requests
                sess = requests.Session()
                sess.headers.update({"Accept": "application/json"})
                self._http_local.session = sess
                with self._lock:
                    self._http_sessions.append(sess)
            return sess
        return self._s

    def clear_offline(self) -> None:
        with self._pool_lock:
            self._offline = False

    def _resolve_slot_idx_locked(
        self, idx: int, key: Optional[str] = None, gen: Optional[int] = None
    ) -> Optional[int]:
        n = len(self._slots)
        if gen is None or gen == self._pool_gen:
            if 0 <= idx < n and (key is None or self._slots[idx] == key):
                return idx
            if key is not None and key in self._slots:
                return self._slots.index(key)
            return None
        if key is not None and key in self._slots:
            return self._slots.index(key)
        return None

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

    def next_usable_in_s(self) -> float:
        """Seconds until the earliest quarantined key becomes usable (0.0 if any key is usable now
        or no key is in 429 quarantine)."""
        now = self._clock()
        with self._pool_lock:
            if not self._keys:
                return 0.0
            if any(self._usable(k, now) for k in self._keys):
                return 0.0
            waits = [
                self.quarantined_until[k] - now
                for k in self._keys
                if k in self.quarantined_until and self.quarantined_until[k] > now
            ]
            return max(0.0, min(waits)) if waits else 0.0

    def _acquire_slot_entry(
        self, tried: set, status: bool = False
    ) -> Optional[tuple[int, Optional[str], int]]:
        """Select (idx, key_token, pool_gen) atomically under `_pool_lock`."""
        now = self._clock()
        with self._pool_lock:
            n = len(self._slots)
            start = self._status_next if status else self._next
            for step in range(n):
                i = (start + step) % n
                slot_key = self._slots[i]
                if i in tried or slot_key in tried:
                    continue
                if self._multi and not self._usable(slot_key, now):
                    continue
                return i, slot_key, self._pool_gen
        return None

    def _acquire_slot_key(self, tried: set, status: bool = False) -> Optional[int]:
        """Select the next healthy key for the current slot, starting from the quote or status
        pointer, skipping keys already tried in this slot or in cooldown/rejected quarantine."""
        entry = self._acquire_slot_entry(tried, status=status)
        return entry[0] if entry is not None else None

    def _record_call(self, idx: int, key: Optional[str] = None, gen: Optional[int] = None) -> None:
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is not None:
                self._calls[r_idx] += 1

    def _on_ok(
        self,
        idx: int,
        key: Optional[str] = None,
        gen: Optional[int] = None,
        *,
        clear_server_down: bool = True,
    ) -> None:
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is None:
                return
            r_key = self._slots[r_idx]
            self._offline = False
            if clear_server_down:
                self._server_down = False
                self._using_yahoo_fallback = False
                self._finnhub_down_until = 0.0
            was_rejected = (self.rejected_until.pop(r_key, None) is not None) or (r_key in self._rejected_active)
            self.quarantined_until.pop(r_key, None)
            self._rate_limit_strikes.pop(r_key, None)
            self._rate_limited_active.discard(r_key)
            self._rejected_active.discard(r_key)
            self._notified_invalid_keys.discard(r_key)
            if was_rejected and self._multi:
                self._notices.append(f"Finnhub key #{r_idx + 1} works again and is back in rotation.")
        if was_rejected:
            log.info("key #%d accepted again; back in rotation", r_idx + 1)

    def _on_slot_key_succeeded(
        self, idx: int, status: bool = False, *, key: Optional[str] = None, gen: Optional[int] = None
    ) -> None:
        """Rotation advances to the NEXT key after the one that last SUCCEEDED."""
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is None:
                return
            n = len(self._slots)
            nxt = (r_idx + 1) % n
            if status:
                self._status_next = nxt
            else:
                self._next = nxt

    def _on_rate_limited(self, idx: int, key: Optional[str] = None, gen: Optional[int] = None) -> RateLimited:
        now = self._clock()
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is None:
                return RateLimited("HTTP 429 on replaced key")
            r_key = self._slots[r_idx]
            self._offline = False
            strikes = self._rate_limit_strikes.get(r_key, 0) + 1
            self._rate_limit_strikes[r_key] = strikes
            cooldown = RATE_LIMIT_BACKOFFS_S[min(strikes - 1, len(RATE_LIMIT_BACKOFFS_S) - 1)]
            self.quarantined_until[r_key] = now + cooldown
            self._rate_limited_active.add(r_key)
            # A 429 proves the key itself is valid (not 401/403)
            self.rejected_until.pop(r_key, None)
            self._rejected_active.discard(r_key)
            self._notified_invalid_keys.discard(r_key)
            n = len(self._slots)
            if n > 1:
                nxt = (r_idx + 1) % n
                if self._next == r_idx:
                    self._next = nxt
                if self._status_next == r_idx:
                    self._status_next = nxt
            healthy = sum(1 for k in self._keys if self._usable(k, now))
        log.warning("key #%d of %d rate limited (HTTP 429, strike #%d); quarantined %.0f s; %d healthy key(s) left",
                    r_idx + 1, n, strikes, cooldown, healthy)
        return RateLimited(f"HTTP 429 on key #{r_idx + 1}")

    def _on_rejected(
        self, idx: int, code: int, key: Optional[str] = None, gen: Optional[int] = None
    ) -> ProviderError:
        now = self._clock()
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is None:
                return ProviderError(f"API key rejected (HTTP {code})")
            r_key = self._slots[r_idx]
            if r_key is None:
                return ProviderError(f"API key rejected (HTTP {code})")
            key_num = r_idx + 1
            n = len(self._slots)
            self._offline = False
            self.rejected_until[r_key] = now + REJECTED_RETRY_S
            self._rejected_active.add(r_key)
            self.quarantined_until.pop(r_key, None)
            self._rate_limited_active.discard(r_key)
            self._rate_limit_strikes.pop(r_key, None)
            self._last_reject_code = code
            if n > 1:
                nxt = (r_idx + 1) % n
                if self._next == r_idx:
                    self._next = nxt
                if self._status_next == r_idx:
                    self._status_next = nxt
            if r_key not in self._notified_invalid_keys:
                self._notified_invalid_keys.add(r_key)
                self._invalid_key_events.append((key_num, code))
            if self._multi:
                self._notices.append(f"Finnhub key #{key_num} was rejected (HTTP {code}) and is skipped.")
        log.warning("key #%d of %d rejected (HTTP %d); skipped, re-probe in %.0f min",
                    key_num, n, code, REJECTED_RETRY_S / 60)
        return ProviderError(f"API key rejected (HTTP {code})")

    def _on_server_error(
        self, idx: int, code: int, key: Optional[str] = None, gen: Optional[int] = None
    ) -> RateLimited:
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is None:
                return RateLimited(f"HTTP {code}")
            self._offline = False
            self._server_down = True
            n = len(self._slots)
            if n > 1:
                nxt = (r_idx + 1) % n
                if self._next == r_idx:
                    self._next = nxt
                if self._status_next == r_idx:
                    self._status_next = nxt
        log.warning("Finnhub server error (HTTP %d) on key #%d", code, r_idx + 1)
        return RateLimited(f"HTTP {code}")

    def _exhausted(self, last: Optional[Exception]) -> Exception:
        """The exception to raise when no key is left for this slot."""
        if isinstance(last, NetworkFailure):
            return last
        now = self._clock()
        with self._pool_lock:
            if not self._multi:
                return last if last is not None else RateLimited("no usable key")
            n = len(self._slots)
            waits = [self.quarantined_until[k] - now for k in self._keys
                     if self.quarantined_until.get(k, 0.0) > now and self.rejected_until.get(k, 0.0) <= now]
            rejected_count = sum(
                1 for k in self._keys
                if self.rejected_until.get(k, 0.0) > now or k in self._rejected_active
            )
            server_down = self._server_down
            code = self._last_reject_code
        if server_down and isinstance(last, RateLimited) and "HTTP 5" in str(last):
            return last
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
        try:
            proxies = urllib.request.getproxies()
        except Exception:
            proxies = {}
        if proxies and any(k.lower() in ("http", "https", "all") and v for k, v in proxies.items()):
            try:
                import requests
                resp = requests.head(
                    "https://query1.finance.yahoo.com/v8/finance/chart/AAPL",
                    timeout=2.0,
                    allow_redirects=False,
                )
                if getattr(resp, "status_code", 0):
                    return True
            except Exception:
                pass
        return False

    def _is_internet_online(self) -> Optional[bool]:
        if self._internet_check_fn is not None:
            try:
                return bool(self._internet_check_fn())
            except Exception:
                return False
        if not self._uses_real_http:
            return None
        now_m = self._clock()
        now_w = self._now()
        with self._net_probe_lock:
            cached = self._net_probe_cache
            if cached is not None:
                c_val, c_mono, c_wall = cached
                if (
                    abs(now_m - c_mono) < NET_PROBE_CACHE_TTL_S
                    and abs((now_w - c_wall).total_seconds()) < NET_PROBE_CACHE_TTL_S
                ):
                    return c_val
        res = self._probe_internet()
        with self._net_probe_lock:
            self._net_probe_cache = (res, now_m, now_w)
        return res

    def _classify_network_failure(self, exc: NetworkFailure) -> NetworkFailure:
        """Distinguish Finnhub read timeouts / Finnhub-only outages from actual internet loss."""
        online = self._is_internet_online()
        if online is False:
            is_srv = False
        elif online is True:
            is_srv = True
        else:
            is_srv = bool(getattr(exc, "server_timeout", False))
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

    def _request_with_key(
        self,
        idx: int,
        path: str,
        params: dict,
        *,
        key: Optional[str] = None,
        gen: Optional[int] = None,
        isolated: bool = False,
        mark_server_down: bool = True,
    ):
        """Perform a single HTTP GET using slot `idx`. Raises NetworkFailure, RateLimited,
        ProviderError, or MalformedResponse."""
        if not isolated:
            self._check_internet()
        elif self._internet_check_fn is not None:
            try:
                online = bool(self._internet_check_fn())
            except Exception:
                online = False
            if not online:
                raise NetworkFailure("No internet connection")
        with self._pool_lock:
            r_idx = self._resolve_slot_idx_locked(idx, key, gen)
            if r_idx is None:
                raise RateLimited("Key pool updated")
            req_key = self._slots[r_idx]
        self._record_call(r_idx, req_key, None)
        with self._lock:
            if self._last_call is not None:                   # space requests >= 100 ms apart
                wait = MIN_GAP_S - (self._clock() - self._last_call)
                if wait > 0:
                    self._sleep(wait)
            if not self._uses_real_http and self._multi and not isolated:      # fake session reads self._s.headers
                self._s.headers.update({TOKEN_HEADER: req_key})
            self._last_call = self._clock()
        try:
            if self._uses_real_http:
                req_headers = {TOKEN_HEADER: req_key} if req_key is not None else None
                r = self._get_http_session().get(BASE + path, params=params, timeout=self._timeout, headers=req_headers)
            else:
                r = self._s.get(BASE + path, params=params, timeout=self._timeout)
        except Exception as exc:                              # requests errors: never echo the text
            nf = NetworkFailure(type(exc).__name__)
            if _is_read_timeout(exc):
                setattr(nf, "server_timeout", True)
            raise nf
        code = r.status_code
        if code == 429:
            if isolated:
                raise RateLimited(f"HTTP 429 on key #{(r_idx + 1) if r_idx is not None else idx + 1}")
            raise self._on_rate_limited(idx, key=key, gen=gen)
        if code in (401, 403):
            if isolated:
                raise ProviderError(f"API key rejected (HTTP {code})")
            raise self._on_rejected(idx, code, key=key, gen=gen)
        if code >= 500:
            if isolated or not mark_server_down:
                raise RateLimited(f"HTTP {code}")
            raise self._on_server_error(idx, code, key=key, gen=gen)
        if code != 200:
            raise MalformedResponse(f"HTTP {code}")
        if not isolated:
            self._on_ok(idx, key=key, gen=gen, clear_server_down=mark_server_down)
        try:
            return json.loads(r.text, parse_float=Decimal)
        except Exception:
            raise MalformedResponse("not JSON")

    def _get_yahoo_pool(self) -> Optional[ThreadPoolExecutor]:
        with self._yahoo_lock:
            if self._yahoo_closed:
                return None
            if self._yahoo_pool is None:
                self._yahoo_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="yahoo")
            return self._yahoo_pool

    def prune_caches(self, active_symbols: Optional[set[str]] = None) -> None:
        """Evict expired or removed-ticker entries from Yahoo caches."""
        now_m = self._clock()
        today_et = self._now().astimezone(ET).strftime("%Y-%m-%d")
        with self._yahoo_lock:
            self._prune_yahoo_caches_locked(now_m, today_et, active_symbols=active_symbols)

    def _prune_yahoo_caches_locked(
        self, now_m: float, today_et: str, *, active_symbols: Optional[set[str]] = None
    ) -> None:
        if active_symbols is not None:
            for k in list(self._ext_regular_cache):
                if k not in active_symbols:
                    self._ext_regular_cache.pop(k, None)
            for k in list(self._ext_session_cache):
                if k[0] not in active_symbols:
                    self._ext_session_cache.pop(k, None)
            for k in list(self._yahoo_err_until):
                if k not in active_symbols:
                    self._yahoo_err_until.pop(k, None)
        for k in list(self._yahoo_err_until):
            if now_m >= self._yahoo_err_until[k]:
                self._yahoo_err_until.pop(k, None)
        if len(self._ext_regular_cache) > 200:
            for k, (c_ts, c_date, _) in list(self._ext_regular_cache.items()):
                if c_date != today_et or (now_m - c_ts) > YAHOO_STALE_CLOSED_MAX_AGE_S:
                    self._ext_regular_cache.pop(k, None)
            while len(self._ext_regular_cache) > 200:
                self._ext_regular_cache.pop(next(iter(self._ext_regular_cache)), None)
        if len(self._ext_session_cache) > 200:
            for k, (c_ts, c_date, _) in list(self._ext_session_cache.items()):
                if c_date != today_et or (now_m - c_ts) > YAHOO_STALE_CLOSED_MAX_AGE_S:
                    self._ext_session_cache.pop(k, None)
            while len(self._ext_session_cache) > 200:
                self._ext_session_cache.pop(next(iter(self._ext_session_cache)), None)

    def get_healthy_keys_snapshot(self) -> list[tuple[int, str]]:
        """Thread-safe snapshot of `(1-based key_num, raw_key)` excluding rejected keys."""
        now = self._clock()
        with self._pool_lock:
            out: list[tuple[int, str]] = []
            for idx, key in enumerate(self._keys, start=1):
                if self.rejected_until.get(key, 0.0) > now or key in self._rejected_active:
                    continue
                out.append((idx, key))
            return out

    def mark_key_rejected_by_value(self, raw_key: str, code: int = 401) -> None:
        """Sync a WebSocket HTTP 401/403 rejection back into the REST key pool."""
        now = self._clock()
        r_idx: Optional[int] = None
        with self._pool_lock:
            for idx, k in enumerate(self._slots):
                if k == raw_key and k is not None:
                    r_idx = idx
                    break
            if r_idx is None:
                return
            r_key = self._slots[r_idx]
            key_num = r_idx + 1
            n = len(self._slots)
            self.rejected_until[r_key] = now + REJECTED_RETRY_S
            self._rejected_active.add(r_key)
            self.quarantined_until.pop(r_key, None)
            self._rate_limited_active.discard(r_key)
            self._rate_limit_strikes.pop(r_key, None)
            self._last_reject_code = int(code)
            if n > 1:
                nxt = (r_idx + 1) % n
                if self._next == r_idx:
                    self._next = nxt
                if self._status_next == r_idx:
                    self._status_next = nxt
            if r_key not in self._notified_invalid_keys:
                self._notified_invalid_keys.add(r_key)
                self._invalid_key_events.append((key_num, int(code)))
            if self._multi:
                self._notices.append(f"Finnhub key #{key_num} was rejected (HTTP {int(code)}) and is skipped.")
        log.warning("key #%d rejected by WebSocket (HTTP %d); quarantined in REST pool", key_num, int(code))

    def _get(
        self,
        path: str,
        params: dict,
        *,
        isolated: bool = False,
        mark_server_down: bool = True,
    ):
        """Single-endpoint call (e.g. market status) with failover across available keys."""
        tried: set = set()
        last: Optional[Exception] = None
        while True:
            entry = self._acquire_slot_entry(tried, status=True)
            if entry is None:
                raise self._exhausted(last)
            idx, key, gen = entry
            tried.add(key)
            try:
                data = self._request_with_key(
                    idx,
                    path,
                    params,
                    key=key,
                    gen=gen,
                    isolated=isolated,
                    mark_server_down=mark_server_down,
                )
                if not isolated:
                    self._on_slot_key_succeeded(idx, status=True, key=key, gen=gen)
                return data
            except (NetworkFailure, MalformedResponse):
                raise
            except (RateLimited, ProviderError) as exc:
                last = exc
                with self._pool_lock:
                    multi = self._multi
                if not multi:
                    raise
                # For 5xx when single-call, if all keys aren't tried we can either fail over or stop;
                # trying next key at most once per slot satisfies section 2.2.
                continue

    # ---- interface -------------------------------------------------------------------------
    def probe_symbol(self, symbol: str, session: Optional[str] = None) -> Optional[PriceTick]:
        """Isolated single-symbol lookup (e.g. Add Stock) that never mutates global outage flags."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        sess = session if session is not None else self.current_session
        now_m = self._clock()
        with self._pool_lock:
            in_cooldown = self._uses_real_http and (now_m < self._finnhub_down_until)
        if in_cooldown:
            fb = self._build_yahoo_fallback_tick(sym, session=sess)
            if fb is not None:
                return fb
            raise NetworkFailure("Finnhub unavailable and Yahoo fallback returned no data")

        tried: set = set()
        last_exc: Optional[Exception] = None
        while True:
            entry = self._acquire_slot_entry(tried)
            if entry is None:
                break
            idx, key, gen = entry
            tried.add(key)
            try:
                raw = self._request_with_key(
                    idx, "/quote", {"symbol": sym}, key=key, gen=gen, isolated=True
                )
                tick = self._parse_quote(sym, raw)
                if tick.price > 0:
                    tick = self._apply_yahoo_extended(sym, tick, session=sess)
                return tick
            except NetworkFailure as exc:
                last_exc = exc
                if self._uses_real_http and self._is_internet_online() is not False:
                    fb = self._build_yahoo_fallback_tick(sym, session=sess)
                    if fb is not None:
                        return fb
                raise
            except RateLimited as exc:
                last_exc = exc
                with self._pool_lock:
                    multi = self._multi
                if not multi:
                    break
            except ProviderError as exc:
                last_exc = exc
                with self._pool_lock:
                    multi = self._multi
                if not multi:
                    raise

        if self._uses_real_http and self._is_internet_online() is not False:
            fb = self._build_yahoo_fallback_tick(sym, session=sess)
            if fb is not None:
                return fb
        if last_exc is not None:
            raise last_exc
        raise RateLimited("HTTP 429")

    def search_symbols(self, query: str, limit: int = 8) -> list[SymbolSuggestion]:
        """Search US stocks/ETFs via zero-key Yahoo Finance first, falling back to isolated Finnhub /search."""
        q = str(query or "").strip()
        if len(q) < 2 or limit <= 0:
            return []
        yahoo_fn = getattr(self, "_search_yahoo_fn", None)
        if callable(yahoo_fn):
            try:
                items = list(yahoo_fn(q, limit=limit) or [])
                if items:
                    return items[:limit]
            except Exception:
                log.debug("custom yahoo search hook failed for %r", q, exc_info=True)
        elif self._uses_real_http:
            items = search_yahoo_symbols(q, limit=limit)
            if items:
                return items[:limit]

        # Quiet fallback: at most ONE isolated Finnhub /search call if Yahoo returned empty.
        if not self._uses_real_http and not callable(yahoo_fn):
            return []
        with self._pool_lock:
            in_cooldown = self._uses_real_http and (self._clock() < self._finnhub_down_until)
        if in_cooldown:
            return []
        entry = self._acquire_slot_entry(set())
        if entry is None:
            return []
        idx, key, gen = entry
        try:
            raw = self._request_with_key(
                idx, "/search", {"q": q, "exchange": "US"}, key=key, gen=gen, isolated=True
            )
        except Exception:
            log.debug("finnhub isolated /search failed for %r", q, exc_info=True)
            return []
        results = raw.get("result") if isinstance(raw, dict) else None
        if not isinstance(results, list):
            return []
        out: list[SymbolSuggestion] = []
        seen: set[str] = set()
        allowed_types = frozenset({
            "common stock", "etp", "etf", "adr", "equity", "nyse arca",
            "reit", "mlp", "closed-end fund", "cef", "limited partnership",
            "real estate investment trust", "trust",
        })
        for row in results:
            if not isinstance(row, dict):
                continue
            rtype = str(row.get("type") or "").strip().lower()
            if rtype and (
                any(bad in rtype for bad in ("warrant", "right", "preferred"))
                or rtype not in allowed_types
            ):
                continue
            sym = normalize_us_symbol(str(row.get("symbol") or ""))
            if not sym or sym in seen:
                continue
            desc = str(row.get("description") or "").strip()
            name = clean_company_name(desc) or desc or sym
            seen.add(sym)
            out.append(SymbolSuggestion(symbol=sym, name=name, exchange="US", source="finnhub"))
            if len(out) >= limit:
                break
        return out

    def fetch_quotes(self, symbols: list, session: Optional[str] = None) -> list:
        """In each 15s slot, ONE key is assigned to fetch all watched stocks.
        If that key fails partway through the batch (HTTP 429, 401/403, 5xx, or timeout),
        KEEP all prices received so far and immediately dispatch the remaining stocks to the
        next available healthy key in the same slot.
        Try each key at most once per slot. Never enter an infinite retry loop."""
        symbols = list(symbols)
        if not symbols:
            return []

        sess = session if session is not None else self.current_session
        self._check_internet()

        now_m = self._clock()
        with self._pool_lock:
            in_cooldown = self._uses_real_http and (now_m < self._finnhub_down_until)
            was_down_probe = self._uses_real_http and self._server_down and (self._finnhub_down_until > 0.0)
        if in_cooldown:
            if self._is_internet_online() is False:
                with self._pool_lock:
                    self._offline = True
                    self._finnhub_down_until = 0.0
                    self._using_yahoo_fallback = False
                raise NetworkFailure("No internet connection")
            fb_ticks = self._fetch_yahoo_fallback_ticks(symbols, session=sess)
            if fb_ticks:
                with self._pool_lock:
                    self._offline = False
                    self._server_down = True
                    self._using_yahoo_fallback = True
                return fb_ticks
            with self._pool_lock:
                self._finnhub_down_until = 0.0
                self._using_yahoo_fallback = False
            raise self._classify_network_failure(NetworkFailure("Finnhub unavailable and Yahoo fallback returned no data"))

        ticks: list[PriceTick] = []
        tried_keys: set = set()
        last_exc: Optional[Exception] = None
        saw_server_err = False
        net_failures = 0
        consecutive_net_failures = 0
        last_net_exc: Optional[NetworkFailure] = None
        failed_symbols: list[str] = []
        aborted_on_net = False
        fail_limit = 1 if was_down_probe else 3

        sym_idx = 0
        entry = self._acquire_slot_entry(tried_keys)
        if entry is None:
            raise self._exhausted(last_exc)
        current_key_idx, current_key, current_gen = entry
        tried_keys.add(current_key)
        key_had_success = False

        while sym_idx < len(symbols):
            sym = symbols[sym_idx]
            try:
                raw = self._request_with_key(
                    current_key_idx,
                    "/quote",
                    {"symbol": sym},
                    key=current_key,
                    gen=current_gen,
                )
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
                            setattr(exc, "server_timeout", False)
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
                if isinstance(exc, RateLimited) and "HTTP 5" in str(exc):
                    saw_server_err = True
                if isinstance(exc, RateLimited) and str(exc) == "Key pool updated":
                    next_entry = self._acquire_slot_entry(tried_keys)
                    if next_entry is not None:
                        current_key_idx, current_key, current_gen = next_entry
                        tried_keys.add(current_key)
                        key_had_success = False
                        continue
                with self._pool_lock:
                    is_multi = self._multi
                if not is_multi:
                    if isinstance(exc, RateLimited):
                        if saw_server_err and self._uses_real_http:
                            if self._is_internet_online() is False:
                                with self._pool_lock:
                                    self._offline = True
                                    self._using_yahoo_fallback = False
                                nf = NetworkFailure("No internet connection")
                                nf.partial_ticks = list(ticks)
                                raise nf
                            fb_ticks = self._fetch_yahoo_fallback_ticks(symbols[sym_idx:], session=sess)
                            if fb_ticks:
                                if ticks:
                                    self._enrich_ticks_yahoo(ticks, session=sess)
                                by_sym = {t.symbol: t for t in ticks}
                                for ft in fb_ticks:
                                    by_sym[ft.symbol] = ft
                                merged = [by_sym.pop(s) for s in symbols if s in by_sym]
                                with self._pool_lock:
                                    self._offline = False
                                    self._server_down = True
                                    self._using_yahoo_fallback = True
                                    self._finnhub_down_until = self._clock() + FINNHUB_OUTAGE_COOLDOWN_S
                                return merged
                        elif not saw_server_err:
                            with self._pool_lock:
                                self._server_down = False
                                self._using_yahoo_fallback = False
                                self._finnhub_down_until = 0.0
                        if ticks and self._is_internet_online() is not False:
                            self._enrich_ticks_yahoo(ticks, session=sess)
                        exc.partial_ticks = list(ticks)
                    elif ticks:
                        if self._is_internet_online() is not False:
                            self._enrich_ticks_yahoo(ticks, session=sess)
                        setattr(exc, "partial_ticks", list(ticks))
                    raise
                # Multi-key mode: fail over remaining symbols (starting with current `sym`)
                # to the next healthy key in the same 15s slot
                next_entry = self._acquire_slot_entry(tried_keys)
                if next_entry is None:
                    final_exc = self._exhausted(last_exc)
                    if not saw_server_err and isinstance(final_exc, RateLimited):
                        with self._pool_lock:
                            self._server_down = False
                            self._using_yahoo_fallback = False
                            self._finnhub_down_until = 0.0
                    if self._uses_real_http and saw_server_err:
                        if self._is_internet_online() is False:
                            with self._pool_lock:
                                self._offline = True
                                self._using_yahoo_fallback = False
                            nf = NetworkFailure("No internet connection")
                            nf.partial_ticks = list(ticks)
                            raise nf
                        fb_ticks = self._fetch_yahoo_fallback_ticks(symbols[sym_idx:], session=sess)
                        if fb_ticks:
                            if ticks:
                                self._enrich_ticks_yahoo(ticks, session=sess)
                            by_sym = {t.symbol: t for t in ticks}
                            for ft in fb_ticks:
                                by_sym[ft.symbol] = ft
                            merged = [by_sym.pop(s) for s in symbols if s in by_sym]
                            with self._pool_lock:
                                self._offline = False
                                self._server_down = True
                                self._using_yahoo_fallback = True
                                self._finnhub_down_until = self._clock() + FINNHUB_OUTAGE_COOLDOWN_S
                            return merged
                    if ticks and self._is_internet_online() is not False:
                        self._enrich_ticks_yahoo(ticks, session=sess)
                    if isinstance(final_exc, RateLimited):
                        final_exc.partial_ticks = list(ticks)
                    elif ticks:
                        # Attach partial_ticks even on ProviderError so partial batch data is never lost
                        setattr(final_exc, "partial_ticks", list(ticks))
                    raise final_exc
                current_key_idx, current_key, current_gen = next_entry
                tried_keys.add(current_key)
                key_had_success = False

        if ticks and not (failed_symbols and self._is_internet_online() is False):
            self._enrich_ticks_yahoo(ticks, session=sess)

        if failed_symbols and self._uses_real_http:
            if self._is_internet_online() is False:
                with self._pool_lock:
                    self._offline = True
                    self._using_yahoo_fallback = False
                err = last_net_exc if last_net_exc is not None else NetworkFailure("No internet connection")
                setattr(err, "server_timeout", False)
                err.partial_ticks = list(ticks)
                raise err
            fb_ticks = self._fetch_yahoo_fallback_ticks(failed_symbols, session=sess)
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
                    self._on_slot_key_succeeded(current_key_idx, key=current_key, gen=current_gen)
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
            self._on_slot_key_succeeded(current_key_idx, key=current_key, gen=current_gen)

        return ticks

    def _enrich_ticks_yahoo(self, ticks: list[PriceTick], session: Optional[str] = None) -> list[PriceTick]:
        if not self._uses_real_http or not ticks:
            return ticks
        idxs = [i for i, t in enumerate(ticks) if t.price > 0]
        if not idxs:
            return ticks
        sess = session if session is not None else self.current_session
        if len(idxs) == 1:
            i = idxs[0]
            ticks[i] = self._apply_yahoo_extended(ticks[i].symbol, ticks[i], session=sess)
            return ticks
        pool = self._get_yahoo_pool()
        if pool is None:
            return ticks
        try:
            futs = {
                pool.submit(self._apply_yahoo_extended, ticks[idx].symbol, ticks[idx], session=sess): idx
                for idx in idxs
            }
            done, not_done = futures_wait(futs.keys(), timeout=YAHOO_LIVE_POOL_TIMEOUT_S)
            for fut in not_done:
                fut.cancel()
            for fut in done:
                idx = futs[fut]
                try:
                    ticks[idx] = fut.result()
                except Exception:
                    pass
        except RuntimeError:
            return ticks
        return ticks

    def _parse_quote(self, sym: str, d) -> PriceTick:
        c = d.get("c") if isinstance(d, dict) else None
        if isinstance(c, bool) or not isinstance(c, (int, Decimal)):
            raise MalformedResponse("missing c")
        try:                                                   # junk numbers must only cost this symbol
            price = _dec(c)
            pc = _dec(d.get("pc"))
            chg, pct = _dec(d.get("d")), _dec(d.get("dp"))
            hi, lo = _pos_dec(d.get("h")), _pos_dec(d.get("l"))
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

    def _fetch_yahoo_extended(self, sym: str, session: Optional[str] = None) -> Optional[dict]:
        """Fetch pre/regular/after-hours prices for `sym` from Yahoo v8 chart endpoint
        using the separate token-free session (never sends X-Finnhub-Token)."""
        if not self._uses_real_http:
            return None
        sess = session if session is not None else self.current_session
        y_sym = yahoo_symbol(sym)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(y_sym, safe='')}"
        params = {"interval": "1m", "range": "1d", "includePrePost": "true"}
        try:
            with self._yahoo_session() as ys:
                if ys is None:
                    return None
                r = ys.get(url, params=params, timeout=3.0)
            if r.status_code == 429:
                with self._yahoo_lock:
                    self._yahoo_429_until = self._clock() + YAHOO_429_COOLDOWN_S
                return None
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
        tz_name = meta.get("exchangeTimezoneName")
        if tz_name in (None, "America/New_York") and reg_s is not None and reg_e is not None and reg_s < reg_e:
            valid_post_e = post_e if (isinstance(post_e, int) and post_e > reg_e) else None
            with self._yahoo_lock:
                cur_tp = self.trading_periods if isinstance(self.trading_periods, dict) else None
                keep_post = valid_post_e
                if keep_post is None and cur_tp is not None:
                    cur_rs, cur_re, cur_pe = cur_tp.get("regular_start"), cur_tp.get("regular_end"), cur_tp.get("post_end")
                    if (
                        isinstance(cur_rs, int) and isinstance(cur_re, int)
                        and isinstance(cur_pe, int) and cur_pe > cur_re
                        and datetime.fromtimestamp(cur_rs, timezone.utc).astimezone(ET).date()
                        == datetime.fromtimestamp(reg_s, timezone.utc).astimezone(ET).date()
                    ):
                        keep_post = cur_pe
                self.trading_periods = {"regular_start": reg_s, "regular_end": reg_e, "post_end": keep_post}

        def _last_bar(key: str) -> tuple[Optional[Decimal], Optional[int]]:
            if key == "post" and sess in ("PRE", "REGULAR", "OPEN"):
                return None, None
            start, end = _bounds(key)
            best_p, best_t = None, None
            if start is not None and end is not None:
                for ts_raw, cl_raw in zip(timestamps, closes):
                    ts = _int_ts(ts_raw)
                    if ts is None or not (start <= ts < end):
                        continue
                    p = _pos_dec(cl_raw)
                    if p is not None:
                        best_p, best_t = p, ts
                if best_p is not None:
                    return best_p, best_t
            if key == "post" and sess == "AFTER" and start is not None and end is not None:
                return None, None
            if key == "pre" and sess == "PRE" and start is not None and end is not None:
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
            if period_key == "post" and sess in ("PRE", "REGULAR", "OPEN"):
                return None, None
            p = _pos_dec(meta.get(price_key))
            ts = _int_ts(meta.get(time_key))
            start, end = _bounds(period_key)
            if p is not None:
                if start is not None and end is not None and ts is not None:
                    if start <= ts < end or allow_outside_window:
                        return p, ts
                elif allow_outside_window:
                    return p, ts
                elif not (
                    (period_key == "post" and sess in ("PRE", "REGULAR", "OPEN", "AFTER"))
                    or (period_key == "pre" and sess == "PRE")
                ):
                    return p, ts
            return _last_bar(period_key)

        pre_price, pre_ts = _extract("preMarketPrice", "preMarketTime", "pre",
                                     allow_outside_window=(sess != "PRE"))
        reg_price, reg_ts = _extract("regularMarketPrice", "regularMarketTime", "regular",
                                     allow_outside_window=True)
        ah_price, ah_ts = _extract("postMarketPrice", "postMarketTime", "post",
                                   allow_outside_window=(sess == "CLOSED"))

        pre_s, pre_e = _bounds("pre")
        has_reg_bars = False
        if reg_s is not None and reg_e is not None:
            for idx, ts_raw in enumerate(timestamps):
                ts = _int_ts(ts_raw)
                if ts is not None and reg_s <= ts < reg_e:
                    if (idx < len(closes) and _pos_dec(closes[idx]) is not None) or (
                        idx < len(highs) and _pos_dec(highs[idx]) is not None
                    ):
                        has_reg_bars = True
                        break

        if sess == "PRE" and has_reg_bars:
            pre_price, pre_ts = None, None
            ah_price, ah_ts = None, None

        pre_low: Optional[Decimal] = None
        pre_high: Optional[Decimal] = None
        if pre_s is not None and pre_e is not None and not (sess == "PRE" and has_reg_bars):
            for idx, ts_raw in enumerate(timestamps):
                ts = _int_ts(ts_raw)
                if ts is None or not (pre_s <= ts < pre_e):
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
            if pre_price is not None and pre_price > 0 and pre_ts is not None and pre_s <= pre_ts < pre_e:
                pre_high = pre_price if pre_high is None else max(pre_high, pre_price)
                pre_low = pre_price if pre_low is None else min(pre_low, pre_price)

        reg_low = _pos_dec(meta.get("regularMarketDayLow"))
        reg_high = _pos_dec(meta.get("regularMarketDayHigh"))
        if reg_low is not None and reg_high is not None and reg_low > reg_high:
            reg_low, reg_high = reg_high, reg_low
        prev_close = (
            _pos_dec(meta.get("previousClose"))
            or _pos_dec(meta.get("regularMarketPreviousClose"))
            or _pos_dec(meta.get("chartPreviousClose"))
        )
        chart_prev_close = _pos_dec(meta.get("chartPreviousClose"))
        raw_name = meta.get("shortName") or meta.get("longName")
        comp_name = clean_company_name(raw_name) or None
        return {
            "pre_price": pre_price, "pre_ts": pre_ts,
            "reg_price": reg_price, "reg_ts": reg_ts,
            "ah_price": ah_price, "ah_ts": ah_ts,
            "pre_low": pre_low, "pre_high": pre_high,
            "reg_low": reg_low, "reg_high": reg_high,
            "prev_close": prev_close,
            "chart_prev_close": chart_prev_close,
            "company_name": comp_name,
        }

    def _get_yahoo_extended(
        self, sym: str, *, fallback_live: bool = False, session: Optional[str] = None
    ) -> Optional[dict]:
        """Fetch/cache extended-hours and regular quote metadata from Yahoo."""
        sess = session if session is not None else self.current_session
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
        today_et = self._now().astimezone(ET).strftime("%Y-%m-%d")
        stale_cap = YAHOO_STALE_MAX_AGE_S if sess in ("PRE", "AFTER") else YAHOO_STALE_CLOSED_MAX_AGE_S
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
                c_ts, c_date, c_data = cached
                if c_date == today_et:
                    if (now_m - c_ts) < ttl:
                        ext = c_data
                    if (now_m - c_ts) <= stale_cap:
                        stale_ext = c_data
            if ext is None and (now_m < self._yahoo_err_until.get(sym, 0.0) or now_m < self._yahoo_429_until):
                skip_fetch = True
                ext = None if fallback_live else stale_ext
        if ext is None and not skip_fetch:
            try:
                fetched = self._fetch_yahoo_extended(sym, session=sess)
            except Exception as exc:
                log.debug("yahoo extended parse failed for %s: %s", sym, type(exc).__name__)
                fetched = None
            fetch_et_date = self._now().astimezone(ET).strftime("%Y-%m-%d")
            with self._yahoo_lock:
                if fetched:
                    self._yahoo_err_until.pop(sym, None)
                    ts_now = self._clock()
                    entry = (ts_now, fetch_et_date, fetched)
                    if is_regular and not fallback_live:
                        self._ext_regular_cache[sym] = entry
                    else:
                        self._ext_session_cache[cache_key] = entry
                    ext = fetched
                else:
                    self._yahoo_err_until[sym] = self._clock() + YAHOO_ERROR_TTL_S
                    ext = None if fallback_live else stale_ext
                if len(self._ext_regular_cache) > 200 or len(self._ext_session_cache) > 200 or len(self._yahoo_err_until) > 200:
                    self._prune_yahoo_caches_locked(self._clock(), fetch_et_date)
        return ext

    def _apply_yahoo_extended(
        self, sym: str, tick: PriceTick, session: Optional[str] = None
    ) -> PriceTick:
        """Overlay extended-hours prices onto `tick` without failing the Finnhub batch."""
        sess = session if session is not None else self.current_session
        is_regular = sess in ("REGULAR", "OPEN")
        ext = self._get_yahoo_extended(sym, fallback_live=False, session=sess)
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
        if sess == "PRE" and ext.get("pre_ts") and tick.provider_time is not None:
            try:
                pre_et_date = datetime.fromtimestamp(ext["pre_ts"], timezone.utc).astimezone(ET).date()
                pt = tick.provider_time
                pt_utc = pt.replace(tzinfo=timezone.utc) if pt.tzinfo is None else pt.astimezone(timezone.utc)
                if pre_et_date > pt_utc.astimezone(ET).date():
                    # Finnhub /quote has not rolled over to today yet: c is yesterday's close
                    # and pc is 2 trading days old.
                    pc = (
                        (tick.price if tick.price is not None and tick.price > 0 else None)
                        or ext.get("reg_price")
                        or ext.get("chart_prev_close")
                        or ext.get("prev_close")
                        or tick.prev_close
                    )
            except (OverflowError, OSError, ValueError):
                pass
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

    def _build_yahoo_fallback_tick(
        self, sym: str, session: Optional[str] = None
    ) -> Optional[PriceTick]:
        """Build a full live PriceTick directly from Yahoo Finance when Finnhub times out."""
        sess = session if session is not None else self.current_session
        ext = self._get_yahoo_extended(sym, fallback_live=True, session=sess)
        if not ext:
            return None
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

    def _fetch_yahoo_fallback_ticks(
        self, symbols: list[str], session: Optional[str] = None
    ) -> list[PriceTick]:
        if not self._uses_real_http or not symbols:
            return []
        sess = session if session is not None else self.current_session
        if len(symbols) == 1:
            t = self._build_yahoo_fallback_tick(symbols[0], session=sess)
            return [t] if t is not None else []
        pool = self._get_yahoo_pool()
        if pool is None:
            return []
        built: list[PriceTick] = []
        try:
            futs = [pool.submit(self._build_yahoo_fallback_tick, s, session=sess) for s in symbols]
            done, not_done = futures_wait(futs, timeout=YAHOO_LIVE_POOL_TIMEOUT_S)
            for fut in not_done:
                fut.cancel()
            for fut in futs:
                if fut in done:
                    try:
                        t = fut.result()
                        if t is not None:
                            built.append(t)
                    except Exception:
                        pass
        except RuntimeError:
            return []
        return built

    def fetch_market_status(self) -> Optional[dict]:
        d = self._get("/stock/market-status", {"exchange": "US"}, mark_server_down=False)
        if not isinstance(d, dict) or "isOpen" not in d:
            raise MalformedResponse("market status")
        return {"isOpen": bool(d["isOpen"]), "holiday": d.get("holiday"), "session": d.get("session")}

    def get_last_intraday_failed_symbols(self) -> list[str]:
        with self._yahoo_lock:
            return list(self._last_intraday_failed_symbols)

    def fetch_intraday_bars(self, symbols: list, since: datetime, until: datetime) -> dict[str, list[OHLCBar]]:
        """Fetch 1-minute pre/regular/after-hours OHLC bars from Yahoo v8 chart API
        using the token-free `_yahoo_s` session for offline alert catch-up."""
        if not self._uses_real_http or self._yahoo_s is None or not symbols:
            with self._yahoo_lock:
                self._last_intraday_failed_symbols = []
            return {}
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until <= since:
            with self._yahoo_lock:
                self._last_intraday_failed_symbols = []
            return {}
        clean_syms = [str(raw_sym).upper().strip() for raw_sym in symbols if str(raw_sym).strip()]
        if not clean_syms:
            with self._yahoo_lock:
                self._last_intraday_failed_symbols = []
            return {}
        out: dict[str, list[OHLCBar]] = {}
        failed_syms: list[str] = []
        attempted = len(clean_syms)
        errors = 0

        def _fetch_one(sym: str):
            try:
                return sym, self._fetch_yahoo_1m_bars(sym, since, until), None
            except NetworkFailure as exc:
                return sym, None, exc

        use_pool = False
        if len(clean_syms) > 1:
            try:
                import requests as _req_mod
                use_pool = isinstance(self._yahoo_s, _req_mod.Session)
            except Exception:
                use_pool = False
        pool = self._get_yahoo_pool() if use_pool else None
        if pool is not None:
            try:
                futs = {pool.submit(_fetch_one, s): s for s in clean_syms}
                done, not_done = futures_wait(futs.keys(), timeout=YAHOO_CATCHUP_POOL_TIMEOUT_S)
                results = []
                for fut in not_done:
                    fut.cancel()
                    results.append((futs[fut], None, NetworkFailure("Yahoo 1m bars timeout")))
                for fut, s in futs.items():
                    if fut in done:
                        try:
                            results.append(fut.result())
                        except Exception as exc:
                            results.append((s, None, NetworkFailure(type(exc).__name__)))
            except RuntimeError:
                results = [_fetch_one(s) for s in clean_syms]
        else:
            results = [_fetch_one(s) for s in clean_syms]
        for sym, bars, exc in results:
            if exc is not None:
                errors += 1
                failed_syms.append(sym)
                log.debug("yahoo 1m bars fetch failed for %s: %s", sym, exc)
                continue
            if bars:
                out[sym] = bars
        with self._yahoo_lock:
            self._last_intraday_failed_symbols = list(failed_syms)
        if attempted > 0 and errors == attempted:
            raise NetworkFailure("offline catch-up failed")
        return out

    def _fetch_yahoo_1m_bars(self, sym: str, since: datetime, until: datetime) -> list[OHLCBar]:
        with self._yahoo_lock:
            blocked_429 = self._clock() < self._yahoo_429_until
        if blocked_429:
            raise NetworkFailure("Yahoo 429 cooldown")
        y_sym = yahoo_symbol(sym)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(y_sym, safe='')}"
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
        if r.status_code in (400, 404, 422):
            log.debug("yahoo 1m bars permanent HTTP %d for %s; skipping", r.status_code, sym)
            return []
        if r.status_code == 429:
            with self._yahoo_lock:
                self._yahoo_429_until = max(self._yahoo_429_until, self._clock() + YAHOO_429_COOLDOWN_S)
            raise NetworkFailure("HTTP 429")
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
        meta_pc = (
            _pos_dec(meta.get("previousClose"))
            or _pos_dec(meta.get("regularMarketPreviousClose"))
            or (_pos_dec(meta.get("chartPreviousClose")) if same_et_day else None)
        )
        reg_ts_meta = _int_ts(meta.get("regularMarketTime"))
        meta_et_date = (
            datetime.fromtimestamp(reg_ts_meta, timezone.utc).astimezone(ET).date()
            if reg_ts_meta is not None
            else until.astimezone(ET).date()
        )

        by_ts: dict[datetime, OHLCBar] = {}
        reg_close_by_day: dict[date, Decimal] = {}
        cal = MarketCalendar()
        for idx, ts_raw in enumerate(timestamps):
            ts_int = _int_ts(ts_raw)
            if ts_int is None:
                continue
            try:
                bar_dt = datetime.fromtimestamp(ts_int, timezone.utc)
            except (OverflowError, OSError, ValueError):
                continue
            cl = _pos_dec(closes[idx]) if idx < len(closes) else None
            if cl is None:
                continue
            et_dt = bar_dt.astimezone(ET)
            d_et = et_dt.date()
            hm = et_dt.hour * 60 + et_dt.minute
            close_m = 780 if cal.is_early_close(d_et) else 960
            if 570 <= hm < close_m:
                reg_close_by_day[d_et] = cl
            if bar_dt <= since or bar_dt > until:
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
                prev_close=None,
                source="yahoo_1m",
            )
        if not by_ts:
            return []
        ordered_dates = sorted(reg_close_by_day)
        out_bars: list[OHLCBar] = []
        for k in sorted(by_ts):
            bar = by_ts[k]
            d_et = k.astimezone(ET).date()
            prev_days = [d for d in ordered_dates if d < d_et]
            if prev_days:
                pc = reg_close_by_day[prev_days[-1]]
            elif same_et_day or d_et == meta_et_date:
                pc = meta_pc
            else:
                pc = None
            out_bars.append(replace(bar, prev_close=pc) if bar.prev_close != pc else bar)
        return out_bars

    # ---- teardown --------------------------------------------------------------------------
    def close(self) -> None:
        """Close the HTTP session's socket pool. Safe to call twice or during shutdown; it does not
        take the request lock, so it never blocks the caller behind a request in flight."""
        sessions = [self._s]
        with self._lock:
            for hs in self._http_sessions:
                if hs is not None and not any(hs is s for s in sessions):
                    sessions.append(hs)
            self._http_sessions.clear()
        pool_to_close = None
        with self._yahoo_lock:
            self._yahoo_closed = True
            pool_to_close = self._yahoo_pool
            self._yahoo_pool = None
            for ys in (self._yahoo_s, *self._yahoo_all):
                if ys is not None and not any(ys is s for s in sessions):
                    sessions.append(ys)
            self._yahoo_idle.clear()
            self._yahoo_all.clear()
        if pool_to_close is not None:
            try:
                pool_to_close.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        for sess in sessions:
            if sess is None:
                continue
            try:
                sess.close()
            except Exception as exc:
                log.info("session close failed: %s", type(exc).__name__)