"""Finnhub free-tier WebSocket stream (Regular Hours live ~1s trade coalescing + Adaptive REST fallback).

Key design guarantees:
  * API keys are NEVER logged, stored in errors, or exposed in __repr__().
  * Non-price-setting SIP trade conditions (Form T, extended/out-of-sequence, VWAP/avg price,
    prior-reference, contingent, non-standard settlement) and extreme odd-lot spikes (>5% on '37')
    are filtered before entering the 1-second coalescer.
  * Coalesced 1-second ticks preserve seed prev_close, pre_price (PH), and ah_price (AH).
  * Disconnections immediately trigger `on_disconnect` so the REST Scheduler resumes right away.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Optional

from market_clock import utcnow
from models import PriceTick

log = logging.getLogger("saw.finnhub_ws")

WS_URL = "wss://ws.finnhub.io"
WS_MAX_SYMBOLS = 50
WS_FLUSH_INTERVAL_S = 1.0
WS_BACKOFFS_S = (5.0, 15.0, 30.0, 60.0)
ODD_LOT_CONDITION = "37"
ODD_LOT_MAX_JUMP = Decimal("0.05")
NON_ODD_LOT_MAX_JUMP = Decimal("0.35")
# SIP condition codes that are delayed/non-last-sale/extended/average-price reports:
NON_PRICE_SETTING_CONDITIONS = frozenset({
    "2", "7", "10", "12", "13", "20", "21", "22", "29", "32", "33", "38", "41",
})


def ws_library_available() -> bool:
    """Return True if websocket-client is installed with WebSocketApp."""
    try:
        import websocket
        return hasattr(websocket, "WebSocketApp")
    except Exception:
        return False


def _to_decimal(v) -> Optional[Decimal]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


def _parse_conditions(conditions) -> set[str]:
    cond_set: set[str] = set()
    if isinstance(conditions, (list, tuple, set, frozenset)):
        for item in conditions:
            if item is None or isinstance(item, bool):
                continue
            s = str(item).strip()
            if s:
                cond_set.add(s)
    elif conditions is not None and not isinstance(conditions, bool):
        s = str(conditions).strip()
        if s:
            cond_set.add(s)
    return cond_set


def is_valid_ws_trade(price: Decimal, conditions, last_price: Optional[Decimal] = None) -> bool:
    """Filter non-price-setting SIP condition codes and extreme odd-lot spikes."""
    d_price = _to_decimal(price)
    if d_price is None or d_price <= 0:
        return False
    cond_set = _parse_conditions(conditions)

    if cond_set & NON_PRICE_SETTING_CONDITIONS:
        return False
    d_last = _to_decimal(last_price)
    if d_last is not None and d_last > 0:
        rel_jump = abs(d_price - d_last) / d_last
        if ODD_LOT_CONDITION in cond_set and rel_jump > ODD_LOT_MAX_JUMP:
            return False
        if rel_jump > NON_ODD_LOT_MAX_JUMP:
            return False
    return True


def _normalize_dt_utc(dt) -> Optional[datetime]:
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _seed_ts(seed) -> Optional[datetime]:
    if seed is None:
        return None
    return _normalize_dt_utc(getattr(seed, "provider_time", None)) or _normalize_dt_utc(
        getattr(seed, "fetched_at", None)
    )


def _parse_ts_ms(ts_ms) -> Optional[datetime]:
    if isinstance(ts_ms, bool) or ts_ms is None:
        return None
    try:
        val = float(ts_ms) / 1000.0
        if val <= 0:
            return None
        return datetime.fromtimestamp(val, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class FinnhubWebSocketStream:
    """Manages one Finnhub WebSocket connection during Regular Hours with 1-second tick coalescing."""

    def __init__(
        self,
        get_keys: Callable[[], list],
        get_symbols: Callable[[], list[str]],
        get_seed: Callable[[str], Optional[PriceTick]],
        is_rh_active: Callable[[], bool],
        out: queue.Queue,
        *,
        enabled: bool = True,
        flush_interval_s: float = WS_FLUSH_INTERVAL_S,
        now_fn: Callable[[], datetime] = utcnow,
        clock_fn: Callable[[], float] = time.monotonic,
        on_disconnect: Optional[Callable[[], None]] = None,
        on_key_rejected: Optional[Callable[[str, int], None]] = None,
        ws_factory: Optional[Callable] = None,
    ):
        self._get_keys = get_keys
        self._get_symbols = get_symbols
        self._get_seed = get_seed
        self._is_rh_active = is_rh_active
        self.out = out
        self._enabled = bool(enabled)
        self._flush_interval_s = max(0.05, float(flush_interval_s))
        self._now = now_fn
        self._clock = clock_fn
        self._on_disconnect = on_disconnect
        self._on_key_rejected = on_key_rejected
        self._ws_factory = ws_factory

        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._connected = False
        self._intentional_close = False
        self._conn_gen = 0
        self._ws = None
        self._subscribed: set[str] = set()
        self._pending: dict[str, dict] = {}
        self._pending_ts: dict[str, datetime] = {}
        self._last_flushed_ts: dict[str, datetime] = {}
        self._last_prices: dict[str, Decimal] = {}
        self._last_seed_ts: dict[str, datetime] = {}
        self._outlier_cand: dict[str, Decimal] = {}
        self._key_idx = 0
        self._active_key_num: Optional[int] = None
        self._backoff_step = 0
        self._recv_thread: Optional[threading.Thread] = None
        self._flush_thread: Optional[threading.Thread] = None
        self._ctl_queue: queue.Queue = queue.Queue()
        self._ctl_thread: Optional[threading.Thread] = None

    def __repr__(self) -> str:
        with self._lock:
            return (
                f"<FinnhubWebSocketStream enabled={self._enabled} "
                f"connected={self._connected} subscribed={len(self._subscribed)}>"
            )

    def _desired_symbols(self) -> list[str]:
        raw = self._get_symbols() or []
        out: list[str] = []
        seen: set[str] = set()
        for s in raw:
            sym = str(s).strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                out.append(sym)
            if len(out) >= WS_MAX_SYMBOLS:
                break
        return out

    def is_streaming_live(self) -> bool:
        try:
            rh_active = bool(self._is_rh_active())
        except Exception:
            rh_active = False
        raw_syms = [str(s).strip().upper() for s in (self._get_symbols() or []) if str(s).strip()]
        desired = set(raw_syms)
        if not desired or len(desired) > WS_MAX_SYMBOLS:
            return False
        with self._lock:
            if not (self._enabled and self._connected and rh_active):
                return False
            return bool(self._subscribed) and desired.issubset(self._subscribed)

    def status(self) -> dict:
        streaming = self.is_streaming_live()
        with self._lock:
            return {
                "available": self._ws_factory is not None or ws_library_available(),
                "enabled": self._enabled,
                "connected": self._connected,
                "streaming_live": streaming,
                "subscribed": len(self._subscribed),
                "active_key_num": self._active_key_num,
            }

    def _run_ctl(self) -> None:
        while True:
            item = self._ctl_queue.get()
            if item is None:
                return
            try:
                item()
            except Exception as exc:
                log.warning("WebSocket control action failed (%s)", type(exc).__name__)

    def _enqueue_ctl(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if self._stop_evt.is_set():
                return
            if self._ctl_thread is None or not self._ctl_thread.is_alive():
                self._ctl_thread = threading.Thread(
                    target=self._run_ctl, daemon=True, name="ws-ctl"
                )
                self._ctl_thread.start()
        self._ctl_queue.put(fn)

    def set_enabled(self, on: bool, blocking: bool = True) -> None:
        on = bool(on)
        ws_to_close = None
        with self._lock:
            self._enabled = on
            if not on:
                self._intentional_close = True
                self._conn_gen += 1
                ws_to_close = self._ws
                self._connected = False
                self._subscribed.clear()
                self._pending.clear()
                self._pending_ts.clear()
                self._last_flushed_ts.clear()
                self._last_prices.clear()
                self._last_seed_ts.clear()
                self._outlier_cand.clear()
            else:
                self._backoff_step = 0
        if ws_to_close is not None:
            if blocking:
                self._safe_close_ws(ws_to_close)
            else:
                self._enqueue_ctl(lambda ws=ws_to_close: self._safe_close_ws(ws))
        self._wake_evt.set()

    @staticmethod
    def _safe_close_ws(ws) -> None:
        if ws is None:
            return
        try:
            ws.close()
        except Exception:
            pass

    def sync_symbols(self, blocking: bool = True) -> None:
        desired_list = self._desired_symbols()
        desired = set(desired_list)
        to_sub: list[str] = []
        to_unsub: list[str] = []
        ws_ref = None
        ws_to_close = None
        with self._lock:
            if not desired and self._ws is not None:
                self._intentional_close = True
                ws_to_close = self._ws
                self._subscribed.clear()
                self._pending.clear()
                self._pending_ts.clear()
                self._last_flushed_ts.clear()
                self._last_prices.clear()
                self._last_seed_ts.clear()
                self._outlier_cand.clear()
            elif self._ws is not None and self._connected:
                ws_ref = self._ws
                to_unsub = sorted(self._subscribed - desired)
                to_sub = [s for s in desired_list if s not in self._subscribed]
                for s in to_unsub:
                    self._subscribed.discard(s)
                    self._pending.pop(s, None)
                    self._pending_ts.pop(s, None)
                    self._last_flushed_ts.pop(s, None)
                    self._last_prices.pop(s, None)
                    self._last_seed_ts.pop(s, None)
                    self._outlier_cand.pop(s, None)

        def _do_io() -> None:
            with self._send_lock:
                if ws_to_close is not None:
                    self._safe_close_ws(ws_to_close)
                if ws_ref is not None:
                    for s in to_unsub:
                        self._send_json(ws_ref, {"type": "unsubscribe", "symbol": s})
                    subscribed_ok: list[str] = []
                    for s in to_sub:
                        with self._lock:
                            still_ok = (self._ws is ws_ref and self._connected and not self._stop_evt.is_set())
                        if not still_ok:
                            break
                        if self._send_json(ws_ref, {"type": "subscribe", "symbol": s}):
                            subscribed_ok.append(s)
                        else:
                            break
                    if subscribed_ok:
                        with self._lock:
                            if self._ws is ws_ref and self._connected:
                                self._subscribed.update(subscribed_ok)

        if ws_to_close is not None or to_unsub or to_sub:
            if blocking:
                _do_io()
            else:
                self._enqueue_ctl(_do_io)
        if desired:
            self._wake_evt.set()

    @staticmethod
    def _send_json(ws, payload: dict) -> bool:
        try:
            ws.send(json.dumps(payload))
            return True
        except Exception:
            return False

    def on_wake(self, blocking: bool = True) -> None:
        with self._lock:
            self._backoff_step = 0
            self._intentional_close = True
            self._conn_gen += 1
            self._pending.clear()
            self._pending_ts.clear()
            self._last_flushed_ts.clear()
            self._last_prices.clear()
            self._last_seed_ts.clear()
            self._outlier_cand.clear()
            ws_to_close = self._ws
        if ws_to_close is not None:
            if blocking:
                self._safe_close_ws(ws_to_close)
            else:
                self._enqueue_ctl(lambda ws=ws_to_close: self._safe_close_ws(ws))
        self._wake_evt.set()

    def reconnect(self, blocking: bool = True) -> None:
        """Reset key index and backoff, close any active socket, and reconnect with updated keys."""
        with self._lock:
            self._backoff_step = 0
            self._key_idx = 0
            self._intentional_close = True
            self._conn_gen += 1
            self._pending.clear()
            self._pending_ts.clear()
            self._last_flushed_ts.clear()
            self._last_prices.clear()
            self._last_seed_ts.clear()
            self._outlier_cand.clear()
            ws_to_close = self._ws
        if ws_to_close is not None:
            if blocking:
                self._safe_close_ws(ws_to_close)
            else:
                self._enqueue_ctl(lambda ws=ws_to_close: self._safe_close_ws(ws))
        self._wake_evt.set()

    def start(self) -> None:
        with self._lock:
            self._stop_evt.clear()
            if self._recv_thread is None or not self._recv_thread.is_alive():
                self._recv_thread = threading.Thread(
                    target=self._run_manager, daemon=True, name="ws-recv"
                )
                self._recv_thread.start()
            if self._flush_thread is None or not self._flush_thread.is_alive():
                self._flush_thread = threading.Thread(
                    target=self._run_flusher, daemon=True, name="ws-flush"
                )
                self._flush_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        with self._lock:
            self._intentional_close = True
            self._conn_gen += 1
            ws_to_close = self._ws
            self._ws = None
            self._connected = False
            self._subscribed.clear()
            self._pending.clear()
            self._pending_ts.clear()
            self._last_flushed_ts.clear()
            self._last_prices.clear()
            self._last_seed_ts.clear()
            self._outlier_cand.clear()
            ctl_t = self._ctl_thread
        if ctl_t is not None and ctl_t.is_alive():
            self._ctl_queue.put(None)
        self._safe_close_ws(ws_to_close)
        current = threading.current_thread()
        for t in (self._recv_thread, self._flush_thread, ctl_t):
            if t is not None and t is not current and t.is_alive():
                t.join(timeout=1.5)

    close = stop

    def ingest_raw_message(self, raw: str) -> int:
        """Parse one Finnhub WebSocket frame and fold valid trades into `_pending`."""
        try:
            msg = json.loads(raw, parse_float=Decimal)
        except Exception:
            return 0
        if not isinstance(msg, dict):
            return 0
        if msg.get("type") == "error":
            err_msg = str(msg.get("msg") or msg.get("message") or "unknown error")
            try:
                for item in self._get_keys() or []:
                    raw_k = (
                        str(item[1])
                        if (isinstance(item, (tuple, list)) and len(item) == 2 and item[1])
                        else (str(item) if isinstance(item, str) else "")
                    )
                    if raw_k and len(raw_k) >= 4 and raw_k in err_msg:
                        err_msg = err_msg.replace(raw_k, "[REDACTED]")
            except Exception:
                pass
            if "token=" in err_msg.lower():
                import re as _re
                err_msg = _re.sub(r"(token=)[^&\s'\"]+", r"\1[REDACTED]", err_msg, flags=_re.IGNORECASE)
            log.warning("WebSocket server error frame: %s", err_msg[:160])
            return 0
        if msg.get("type") != "trade":
            return 0
        data = msg.get("data")
        if not isinstance(data, list) or not data:
            return 0

        desired = set(self._desired_symbols())
        accepted = 0
        now_dt = self._now()

        for item in data:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("s") or "").strip().upper()
            if not sym or sym not in desired:
                continue
            price = _to_decimal(item.get("p"))
            if price is None or price <= 0:
                continue

            with self._lock:
                last_px = self._last_prices.get(sym)
                last_ft = self._last_flushed_ts.get(sym)
                prev_pt = self._pending_ts.get(sym)
                last_seed_dt = self._last_seed_ts.get(sym)
            try:
                seed = self._get_seed(sym)
            except Exception:
                seed = None
            seed_px = _to_decimal(getattr(seed, "price", None)) if seed is not None else None
            if seed_px is not None and seed_px > 0:
                seed_dt = _seed_ts(seed)
                ws_ts_candidates = [_normalize_dt_utc(t) for t in (last_ft, prev_pt) if t is not None]
                ws_ts_candidates = [t for t in ws_ts_candidates if t is not None]
                latest_ws_ts = max(ws_ts_candidates) if ws_ts_candidates else None
                is_new_seed = (
                    seed_dt is not None
                    and (last_seed_dt is None or seed_dt > last_seed_dt)
                    and (latest_ws_ts is None or seed_dt > latest_ws_ts)
                )
                if last_px is None or is_new_seed:
                    last_px = seed_px
                    with self._lock:
                        self._last_prices[sym] = seed_px
                        if seed_dt is not None:
                            self._last_seed_ts[sym] = seed_dt
                        self._outlier_cand.pop(sym, None)

            conds = item.get("c")
            if not is_valid_ws_trade(price, conds, last_px):
                cond_set = _parse_conditions(conds)
                d_last = _to_decimal(last_px)
                is_non_odd_jump = (
                    not (cond_set & NON_PRICE_SETTING_CONDITIONS)
                    and ODD_LOT_CONDITION not in cond_set
                    and d_last is not None
                    and d_last > 0
                    and (abs(price - d_last) / d_last) > NON_ODD_LOT_MAX_JUMP
                )
                if not is_non_odd_jump:
                    continue
                with self._lock:
                    cand = self._outlier_cand.get(sym)
                    if cand is not None and cand > 0 and (abs(price - cand) / cand) <= Decimal("0.10"):
                        self._outlier_cand.pop(sym, None)
                    else:
                        self._outlier_cand[sym] = price
                        continue
            else:
                with self._lock:
                    self._outlier_cand.pop(sym, None)

            ptime = _parse_ts_ms(item.get("t")) or now_dt
            with self._lock:
                last_ft = self._last_flushed_ts.get(sym)
                if last_ft is not None and ptime < last_ft:
                    continue
                rec = self._pending.get(sym)
                prev_pt = self._pending_ts.get(sym)
                if rec is None:
                    self._pending[sym] = {
                        "price": price,
                        "min_price": price,
                        "max_price": price,
                        "provider_time": ptime,
                    }
                    self._pending_ts[sym] = ptime
                    self._last_prices[sym] = price
                else:
                    if price < rec["min_price"]:
                        rec["min_price"] = price
                    if price > rec["max_price"]:
                        rec["max_price"] = price
                    if prev_pt is None or ptime >= prev_pt:
                        rec["price"] = price
                        rec["provider_time"] = ptime
                        self._pending_ts[sym] = ptime
                        self._last_prices[sym] = price
            accepted += 1
        return accepted

    def flush_once(self) -> list[PriceTick]:
        """Coalesce buffered trades into one PriceTick batch and push onto `self.out`."""
        with self._lock:
            if not self._pending:
                return []
            snapshot = self._pending
            self._pending = {}
            for sym, ptime in self._pending_ts.items():
                prev_ft = self._last_flushed_ts.get(sym)
                if prev_ft is None or ptime > prev_ft:
                    self._last_flushed_ts[sym] = ptime
            self._pending_ts.clear()

        now_dt = self._now()
        batch: list[PriceTick] = []
        for sym, rec in snapshot.items():
            try:
                seed = self._get_seed(sym)
            except Exception:
                seed = None
            price: Decimal = rec["price"]
            prev_close = getattr(seed, "prev_close", None) if seed is not None else None
            pre_price = getattr(seed, "pre_price", None) if seed is not None else None
            ah_price = getattr(seed, "ah_price", None) if seed is not None else None
            seed_hi = getattr(seed, "day_high", None) if seed is not None else None
            seed_lo = getattr(seed, "day_low", None) if seed is not None else None

            if prev_close is not None and prev_close > 0:
                change = price - prev_close
                change_pct = (change / prev_close) * Decimal("100")
            else:
                change = None
                change_pct = None

            day_high = max(seed_hi, rec["max_price"]) if (seed_hi is not None and seed_hi > 0) else rec["max_price"]
            day_low = min(seed_lo, rec["min_price"]) if (seed_lo is not None and seed_lo > 0) else rec["min_price"]

            batch.append(
                PriceTick(
                    symbol=sym,
                    price=price,
                    prev_close=prev_close,
                    change=change,
                    change_pct=change_pct,
                    day_high=day_high,
                    day_low=day_low,
                    provider_time=rec["provider_time"],
                    fetched_at=now_dt,
                    source="finnhub_ws",
                    pre_price=pre_price,
                    reg_price=price,
                    ah_price=ah_price,
                    session_kind="REGULAR",
                )
            )
        if batch:
            self.out.put(("ticks", batch, now_dt))
        return batch

    def _create_ws(self, url: str, *, on_open, on_message, on_error, on_close):
        if self._ws_factory is not None:
            return self._ws_factory(
                url,
                on_open=on_open,
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
            )
        import websocket
        return websocket.WebSocketApp(
            url,
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )

    def _run_manager(self) -> None:
        while not self._stop_evt.is_set():
            self._wake_evt.clear()
            try:
                raw_keys = self._get_keys() or []
                key_pairs: list[tuple[int, str]] = []
                for i, item in enumerate(raw_keys, start=1):
                    if isinstance(item, (tuple, list)) and len(item) == 2 and item[1]:
                        key_pairs.append((int(item[0]), str(item[1])))
                    elif isinstance(item, str) and item:
                        key_pairs.append((i, item))
                desired = self._desired_symbols()
            except Exception as exc:
                log.warning("WebSocket manager setup error (%s)", type(exc).__name__)
                self._stop_evt.wait(1.0)
                continue
            try:
                rh_active = bool(self._is_rh_active())
            except Exception:
                rh_active = False
            lib_ok = self._ws_factory is not None or ws_library_available()

            if not (self._enabled and rh_active and key_pairs and desired and lib_ok):
                self._wake_evt.wait(timeout=2.0)
                continue

            with self._lock:
                idx = self._key_idx % len(key_pairs)
                key_num, key = key_pairs[idx]
                self._intentional_close = False
                gen = self._conn_gen

            url = f"{WS_URL}?token={key}"
            conn_box = {"was_connected": False}

            def _on_open(_ws):
                with self._lock:
                    if self._ws is not _ws:
                        return
                    conn_box["was_connected"] = True
                    self._connected = True
                    self._active_key_num = key_num
                    self._backoff_step = 0
                    self._subscribed.clear()
                log.info("WebSocket connected using key #%d", key_num)
                self.sync_symbols()

            def _on_message(_ws, raw):
                with self._lock:
                    if self._ws is not _ws or self._intentional_close or self._stop_evt.is_set() or not self._enabled:
                        return
                self.ingest_raw_message(raw)

            def _on_error(_ws, err):
                code = getattr(err, "status_code", None)
                if code == 1000:
                    return
                with self._lock:
                    is_current = (self._ws is _ws and not self._intentional_close)
                if not is_current:
                    return
                rejected_cb_ran = False
                if code in (401, 403) and callable(self._on_key_rejected):
                    rejected_cb_ran = True
                    try:
                        self._on_key_rejected(key, int(code))
                    except Exception:
                        pass
                refreshed_keys: Optional[list[str]] = None
                if rejected_cb_ran:
                    try:
                        raw_after = self._get_keys() or []
                        refreshed_keys = [
                            str(item[1]) if (isinstance(item, (tuple, list)) and len(item) == 2) else str(item)
                            for item in raw_after
                            if (isinstance(item, (tuple, list)) and len(item) == 2 and item[1])
                            or (isinstance(item, str) and item)
                        ]
                    except Exception:
                        refreshed_keys = None
                with self._lock:
                    if self._ws is _ws and not self._intentional_close:
                        if refreshed_keys is not None and key not in refreshed_keys:
                            self._key_idx = idx % max(1, len(refreshed_keys))
                        else:
                            self._key_idx = (idx + 1) % max(1, len(key_pairs))
                if code is not None:
                    log.warning("WebSocket error on key #%d (HTTP %s)", key_num, code)
                else:
                    log.warning("WebSocket error on key #%d (%s)", key_num, type(err).__name__)

            def _on_close(_ws, *_args):
                with self._lock:
                    if self._ws is not _ws:
                        return
                    was_conn = conn_box["was_connected"] or self._connected
                    conn_box["was_connected"] = False
                    self._connected = False
                    self._ws = None
                    self._active_key_num = None
                    self._subscribed.clear()
                    self._pending.clear()
                    self._pending_ts.clear()
                    self._last_flushed_ts.clear()
                    self._last_prices.clear()
                    self._last_seed_ts.clear()
                    self._outlier_cand.clear()
                if was_conn and not self._stop_evt.is_set() and callable(self._on_disconnect):
                    try:
                        self._on_disconnect()
                    except Exception:
                        pass

            try:
                ws = self._create_ws(
                    url,
                    on_open=_on_open,
                    on_message=_on_message,
                    on_error=_on_error,
                    on_close=_on_close,
                )
            except Exception as exc:
                log.warning("WebSocket setup failed (%s)", type(exc).__name__)
                ws = None

            if ws is not None:
                run_ws = False
                gen_changed = False
                with self._lock:
                    gen_changed = (self._conn_gen != gen)
                    if not gen_changed and not self._stop_evt.is_set() and self._enabled:
                        self._ws = ws
                        run_ws = True
                if not run_ws:
                    self._safe_close_ws(ws)
                    if gen_changed:
                        continue
                else:
                    try:
                        ws.run_forever(ping_interval=25, ping_timeout=10)
                    except Exception as exc:
                        log.warning("WebSocket loop stopped on key #%d (%s)", key_num, type(exc).__name__)
                    finally:
                        _on_close(ws)

            if self._stop_evt.is_set():
                break
            try:
                still_rh = bool(self._is_rh_active())
            except Exception:
                still_rh = False
            if not (self._enabled and still_rh):
                continue
            with self._lock:
                if self._intentional_close:
                    self._intentional_close = False
                    self._backoff_step = 0
                    continue
                delay = WS_BACKOFFS_S[min(self._backoff_step, len(WS_BACKOFFS_S) - 1)]
                self._backoff_step += 1
            self._wake_evt.wait(timeout=delay)

    def _run_flusher(self) -> None:
        while not self._stop_evt.wait(timeout=self._flush_interval_s):
            try:
                ws_to_close = None
                try:
                    rh_active = bool(self._is_rh_active())
                except Exception:
                    rh_active = False
                with self._lock:
                    if (self._connected or self._ws is not None) and (not self._enabled or not rh_active):
                        self._intentional_close = True
                        ws_to_close = self._ws
                        self._connected = False
                        self._subscribed.clear()
                        self._pending.clear()
                        self._pending_ts.clear()
                        self._last_flushed_ts.clear()
                        self._last_prices.clear()
                        self._last_seed_ts.clear()
                        self._outlier_cand.clear()
                if ws_to_close is not None:
                    self._safe_close_ws(ws_to_close)
                    continue
                self.flush_once()
            except Exception as exc:
                log.warning("WebSocket flusher error (%s)", type(exc).__name__)
                self._stop_evt.wait(1.0)
