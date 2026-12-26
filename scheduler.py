"""Polling (blueprint 8.3, 8.6). All network calls run here, on a worker thread. The main thread
only drains the queue. `poll_once()` is synchronous so tests can drive it."""
from __future__ import annotations

import inspect
import logging
import queue
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Callable, Optional

from config import BudgetError, Config, adaptive_poll_seconds, check_budget, min_poll_seconds
from data_checks import Backoff
from market_clock import MarketCalendar, Session, is_active_session, resolve_session, utcnow
from providers.base import MalformedResponse, NetworkFailure, ProviderError, QuoteProvider, RateLimited

log = logging.getLogger("saw.scheduler")
CLOSED_POLL_S = 900            # outside the regular session: every 15 minutes, display only
STATUS_POLL_S = 60.0           # throttle /stock/market-status calls when polling faster than 15s
WS_REST_RECONCILE_S = 60       # slow background REST reconciliation while WebSocket streams RH live


def next_delay(regular: bool, now_epoch: float, poll_seconds: int, jitter: float,
               seconds_to_open: Optional[float] = None) -> float:
    """Regular session: aligned to the poll boundary (15 s slots or 60 s) plus jitter.
    Closed session: every 15 minutes, but never sleep past the regular market open."""
    if not regular:
        if seconds_to_open is not None and 0 < seconds_to_open < CLOSED_POLL_S:
            return max(1.0, float(seconds_to_open))
        return float(CLOSED_POLL_S)
    d = poll_seconds - (now_epoch % poll_seconds)
    if d < min(5, poll_seconds / 3):
        d += poll_seconds
    return d + jitter


class Scheduler(threading.Thread):
    """Puts messages on `out`:
       ("ticks", [PriceTick], now)
       ("status", dict, now)
       ("error", kind, text, now)          kind: rate | network | malformed | auth | budget | server
       ("invalid_key", key_num, code, now) emitted once per newly rejected key (HTTP 401/403)
       ("call", callback, result, exception)   from run_call()"""

    def __init__(self, provider: QuoteProvider, get_symbols: Callable[[], list], out: queue.Queue,
                 cfg: Config, calendar: MarketCalendar = None, now_fn=utcnow,
                 jitter_fn=lambda: random.uniform(0, 2.0), epoch_fn=time.time,
                 ws_live_fn: Optional[Callable[[], bool]] = None,
                 mono_fn: Optional[Callable[[], float]] = None):
        super().__init__(daemon=True, name="poller")
        self.provider, self.get_symbols, self.out, self.cfg = provider, get_symbols, out, cfg
        self.calendar = calendar or MarketCalendar()
        self.now_fn, self.jitter_fn, self.epoch_fn = now_fn, jitter_fn, epoch_fn
        # Use monotonic clock when caller relies on default wall-clock epoch_fn;
        # preserve custom injected epoch_fn in unit tests.
        self._mono_fn = mono_fn if mono_fn is not None else (time.monotonic if epoch_fn is time.time else epoch_fn)
        self.ws_live_fn = ws_live_fn
        self.backoff = Backoff()
        self._wake = threading.Event()
        self._stop_evt = threading.Event()   # NOT `_stop`: that name is Thread's own internal method
        self._paused = threading.Event()
        self.provider_session = None            # set by the controller when the provider says otherwise
        self.provider_status: Optional[dict] = None
        self.provider_status_at: Optional[datetime] = None
        self._last_status_at: Optional[datetime] = None
        self._last_session: Optional[Session] = None
        self._completed_polls: int = 0
        self.current_poll_seconds: int = int(cfg.poll_seconds)
        self._pool_lock = threading.Lock()
        self._call_pool: Optional[ThreadPoolExecutor] = None
        self._fetch_session_cache: tuple[int, bool] | None = None

    def _ws_reconcile_active(self, session: Session) -> bool:
        if self._completed_polls < 1 or session != Session.REGULAR or not callable(self.ws_live_fn):
            return False
        try:
            return bool(self.ws_live_fn())
        except Exception:
            return False

    def effective_poll_seconds(self, symbol_count: int, session: Session) -> int:
        """Target poll interval in seconds for the current session and usable key count."""
        extended = getattr(self.cfg, "extended_hours", True)
        if not is_active_session(session, extended):
            return CLOSED_POLL_S
        if self._ws_reconcile_active(session):
            if getattr(self.cfg, "adaptive_polling", False):
                return WS_REST_RECONCILE_S
            return max(WS_REST_RECONCILE_S, int(self.cfg.poll_seconds))
        if not getattr(self.cfg, "adaptive_polling", False):
            return int(self.cfg.poll_seconds)
        usable_fn = getattr(self.provider, "usable_key_count", None)
        if callable(usable_fn):
            keys = max(1, int(usable_fn()))
        else:
            keys = max(1, int(getattr(self.provider, "key_count", 1) or 1))
        return adaptive_poll_seconds(symbol_count, keys, session=session.name)

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused.set()
        else:
            self._paused.clear()
        self._wake.set()

    def request_now(self):
        """Wake, unlock, stock added: poll immediately."""
        self._wake.set()

    def on_wake(self):
        """Reset exponential outage backoff and wake poller immediately after OS resume."""
        self.backoff.reset()
        self._wake.set()

    def stop(self):
        self._stop_evt.set()
        self._wake.set()

    def close(self):
        """Stop polling and release the provider's HTTP session. Idempotent; never raises."""
        self.stop()
        with self._pool_lock:
            pool = getattr(self, "_call_pool", None)
            self._call_pool = None
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        closer = getattr(self.provider, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as exc:
                log.info("provider close failed: %s", type(exc).__name__)

    def run(self):
        while not self._stop_evt.is_set():
            self._wake.clear()
            if self._paused.is_set():
                if not self._stop_evt.is_set():
                    self._wake.wait(timeout=5.0)
                continue
            try:
                delay = self.poll_once()
            except Exception:                   # e.g. get_symbols() or the calendar failed: keep polling
                log.exception("poll cycle failed")
                delay = float(self.cfg.poll_seconds)
            if not self._stop_evt.is_set():
                self._wake.wait(timeout=delay)

    def run_call(self, fn, callback):
        """Run any network call off the main thread (e.g. checking a ticker); result comes back
        on the queue as ("call", callback, result, exception)."""
        def work():
            try:
                self.out.put(("call", callback, fn(), None))
            except Exception as exc:
                self.out.put(("call", callback, None, exc))
        with self._pool_lock:
            if self._stop_evt.is_set():
                return
            if self._call_pool is None:
                self._call_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="call")
            pool = self._call_pool
        try:
            pool.submit(work)
        except RuntimeError:
            if not self._stop_evt.is_set():
                threading.Thread(target=work, daemon=True, name="call").start()

    def _emit_invalid_keys(self, now: datetime) -> None:
        pop_fn = getattr(self.provider, "pop_invalid_key_events", None)
        if callable(pop_fn):
            for key_num, code in pop_fn():
                self.out.put(("invalid_key", key_num, code, now))

    def _emit_partial(self, exc: Exception, now: datetime) -> None:
        partial = getattr(exc, "partial_ticks", None)
        if partial:
            self.out.put(("ticks", partial, now))

    def _provider_accepts_session(self) -> bool:
        fn = getattr(self.provider, "fetch_quotes", None)
        fid = id(fn)
        cached = self._fetch_session_cache
        if cached is not None and cached[0] == fid:
            return cached[1]
        accepts = False
        if callable(fn):
            try:
                sig = inspect.signature(fn)
                accepts = "session" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts = False
        self._fetch_session_cache = (fid, accepts)
        return accepts

    def poll_once(self) -> float:
        cycle_start = self._mono_fn()
        now = self.now_fn()
        session = self.provider_session or resolve_session(
            self.calendar,
            now,
            provider_status=self.provider_status,
            provider_status_at=self.provider_status_at,
            trading_periods=getattr(self.provider, "trading_periods", None),
        )
        extended = getattr(self.cfg, "extended_hours", True)
        active = is_active_session(session, extended)
        adaptive = bool(getattr(self.cfg, "adaptive_polling", False))

        def _calc_nominal() -> float:
            cur_now = self.now_fn()
            sec_to_open = None
            if not active:
                nxt_sess = getattr(self.calendar, "next_session_open", None)
                if callable(nxt_sess):
                    t_open = nxt_sess(cur_now, extended)
                else:
                    nxt_open = getattr(self.calendar, "next_regular_open", None)
                    t_open = nxt_open(cur_now) if callable(nxt_open) else None
                if t_open is not None:
                    sec_to_open = (t_open - cur_now).total_seconds()
            poll_s = (
                max(WS_REST_RECONCILE_S, int(self.cfg.poll_seconds))
                if (not adaptive and self._ws_reconcile_active(session))
                else self.cfg.poll_seconds
            )
            return next_delay(active, self.epoch_fn(), poll_s, self.jitter_fn(),
                              seconds_to_open=sec_to_open)

        symbols = list(self.get_symbols())
        if not symbols:
            self.current_poll_seconds = int(self.cfg.poll_seconds)
            return _calc_nominal()
        num_keys = max(1, getattr(self.provider, "key_count", 1) or 1)
        interval = self.effective_poll_seconds(len(symbols), session)
        self.current_poll_seconds = interval
        if not adaptive:
            try:
                check_budget(len(symbols), interval, num_keys=num_keys)
            except BudgetError as exc:
                self.out.put(("error", "budget", str(exc), now))
                return _calc_nominal()

        def _adaptive_wait() -> float:
            target_s = self.effective_poll_seconds(len(symbols), session)
            self.current_poll_seconds = target_s
            elapsed = max(0.0, float(self._mono_fn()) - float(cycle_start))
            raw_jitter = max(0.0, float(self.jitter_fn()))
            capped_jitter = min(raw_jitter, max(0.0, target_s * 0.1)) if target_s < 15 else raw_jitter
            return max(0.5, float(target_s) - elapsed) + capped_jitter

        def _widened_delay() -> float:
            d = _calc_nominal()
            usable_fn = getattr(self.provider, "usable_key_count", None)
            if callable(usable_fn):
                usable = max(1, usable_fn())
                try:
                    check_budget(len(symbols), interval, num_keys=usable)
                except BudgetError:
                    d = max(d, float(min_poll_seconds(len(symbols), usable)))
            return d

        def _next_delay_after_attempt() -> float:
            if (adaptive and active) or (not adaptive and self._ws_reconcile_active(session)):
                if adaptive and active:
                    return _adaptive_wait()
                self.current_poll_seconds = max(WS_REST_RECONCILE_S, int(self.cfg.poll_seconds))
                return _calc_nominal()
            return _widened_delay()

        def _closed_wait(min_backoff: float) -> float:
            nominal = _calc_nominal()
            if active:
                return max(nominal, float(min_backoff))
            return min(nominal, max(1.0, float(min_backoff))) if nominal < CLOSED_POLL_S else max(nominal, float(min_backoff))

        try:
            setattr(self.provider, "current_session", session.value)
            if self._provider_accepts_session():
                ticks = self.provider.fetch_quotes(symbols, session=session.value)
            else:
                ticks = self.provider.fetch_quotes(symbols)
            ticks_now = self.now_fn()
            self._emit_invalid_keys(now)
            self.backoff.reset()
        except RateLimited as exc:
            self._emit_invalid_keys(now)
            self._emit_partial(exc, self.now_fn())
            text = str(exc)
            kind = "server" if ("HTTP 5" in text or getattr(self.provider, "server_down", False)) else "rate"
            self.out.put(("error", kind, text, now))
            # Multi-key slot rotation pauses until the next slot when all keys fail;
            # single-key retains exponential backoff compatibility.
            if kind == "server":
                delay = float(self.backoff.next_delay())
                if not active:
                    return _closed_wait(delay)
                if num_keys > 1:
                    return max(delay, _next_delay_after_attempt())
                return delay
            if num_keys > 1:
                if adaptive and active:
                    usable_fn = getattr(self.provider, "usable_key_count", None)
                    if callable(usable_fn) and usable_fn() == 0:
                        next_q_fn = getattr(self.provider, "next_usable_in_s", None)
                        q_wait = float(next_q_fn() or 0.0) if callable(next_q_fn) else 0.0
                        return max(15.0, q_wait, _next_delay_after_attempt())
                return _next_delay_after_attempt()
            delay = float(self.backoff.next_delay())
            next_q_fn = getattr(self.provider, "next_usable_in_s", None)
            if callable(next_q_fn):
                q_wait = float(next_q_fn() or 0.0)
                if q_wait > 0:
                    delay = max(delay, q_wait)
            return _closed_wait(delay) if not active else delay
        except NetworkFailure as exc:
            self._emit_partial(exc, self.now_fn())
            nominal = _calc_nominal()
            if not active:
                d = nominal
            else:
                cap = max(15.0, float(self.effective_poll_seconds(len(symbols), session))) if adaptive else nominal
                d = min(float(self.backoff.next_delay()), cap)
            kind = "server" if getattr(exc, "server_timeout", False) else "network"
            self.out.put(("error", kind, str(exc), now))
            return d
        except MalformedResponse as exc:
            self._emit_invalid_keys(now)
            self.out.put(("error", "malformed", str(exc), now))
            delay = float(self.backoff.next_delay())
            if not active:
                return _closed_wait(delay)
            return max(delay, _next_delay_after_attempt())
        except ProviderError as exc:
            self._emit_invalid_keys(now)
            self._emit_partial(exc, self.now_fn())
            self.out.put(("error", "auth", str(exc), now))
            if num_keys > 1:
                usable_fn = getattr(self.provider, "usable_key_count", None)
                if callable(usable_fn) and usable_fn() == 0:
                    return _closed_wait(300.0)
                return _next_delay_after_attempt()
            return _closed_wait(300.0)          # do not hammer with a rejected key
        except Exception as exc:                # never let the worker die
            log.exception("unexpected poll failure")
            self.out.put(("error", "malformed", type(exc).__name__, now))
            return _next_delay_after_attempt() if (adaptive and active) else _calc_nominal()
        if self.provider_session is None:
            if not adaptive:
                need_status = True
            else:
                session_changed = (self._last_session is not None and self._last_session != session)
                need_status = (
                    self._last_status_at is None
                    or session_changed
                    or abs((ticks_now - self._last_status_at).total_seconds()) >= STATUS_POLL_S
                )
            if need_status and not getattr(self.provider, "using_yahoo_fallback", False):
                try:                                    # market status rides along with polls
                    st = self.provider.fetch_market_status()
                    if st is not None:
                        self._last_status_at = ticks_now
                        self.provider_status = st
                        self.provider_status_at = ticks_now
                        self.out.put(("status", st, ticks_now))
                except Exception as exc:
                    self._last_status_at = ticks_now
                    log.info("market status unavailable: %s", type(exc).__name__)
        self._last_session = session
        self._completed_polls += 1
        self.out.put(("ticks", ticks, ticks_now))
        return _next_delay_after_attempt()