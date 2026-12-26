"""Application controller: no Tk, no Win32. Everything the UI shows or changes goes through here,
which is why it can be tested with the mock provider and a fake notifier."""
from __future__ import annotations

import copy
import inspect
import logging
import math
import threading
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, time as dtime, timedelta, timezone
from decimal import Decimal
from typing import Callable, Optional
from uuid import uuid4

from charts import (CHART_PROVIDERS, DEFAULT_CHART_PROVIDER, build_chart_url,
                    open_chart_url, open_external_url as _open_external_url,
                    validate_custom_chart_url)
from config import (Config, adaptive_poll_seconds, calls_per_minute, combine_api_keys,
                    dump_config, in_quiet_hours, mask_api_key, max_calls_per_minute, min_poll_seconds,
                    parse_config, save_config)
from data_checks import FeedHealth
from engine import (AlertEngine, Notification, compute_expires_at, merge_events,
                    resolve_alert_targets, session_matches_scope, sort_by_priority)
from market_clock import ET, IST, MarketCalendar, Session, fmt_ist, is_active_session, resolve_session, utcnow
from models import (ARMED, CHANNEL_OPERATORS, COOLDOWN, DISABLED, DISARMED, DONE, EXPIRED,
                    MOVING_OPERATORS, OPERATOR_LABELS, WAIT_CROSS, Alert, AlertEvent,
                    PriceTick, StockConfig, ValidationError, Watchlist, resolve_notification_spec)
from positions import q2, resolve_pct_base
from providers.calendar_feeds import (CalendarFeedService, CalendarSnapshot,
                                      build_demo_calendar, calendar_badge_summary,
                                      format_next_earnings_line,
                                      next_earnings_for_symbol)
from scheduler import CLOSED_POLL_S
from store import Store
from symbol_search import SymbolSuggestion, merge_suggestions, normalize_us_symbol, search_local

log = logging.getLogger("saw.app")
DEFAULT_SESSION_ALERTS = {"enabled": False, "scope": "rh", "chime": True, "notification": True}
DEFAULT_PROXIMITY_ALERTS = {"enabled": False, "threshold_pct": 1, "chime": True, "notification": True}
DEFAULT_EARNINGS_REMINDERS = {"enabled": True, "chime": True, "notification": True}
VALID_PROXIMITY_THRESHOLDS = (1, 2, 3)
DEFAULT_MAIN_FILTER = {"category_filter": "ALL", "selected_symbols": [], "empty_by_deletion": False}
VALID_FILTER_CATEGORIES = ("ALL", "SELL", "HOLD", "BUY", "WATCH")
DEFAULT_CALENDAR_PREFS = {
    "type_filter": "all",
    "earnings_scope": "major",
    "ipo_region": "all",
    "india_board": "all",
    "view_mode": "day",
}
_CALENDAR_PREF_VALUES = {
    "type_filter": ("all", "earnings", "ipo"),
    "earnings_scope": ("watchlist", "major", "all"),
    "ipo_region": ("all", "us", "in"),
    "india_board": ("all", "mainboard", "sme"),
    "view_mode": ("day", "list"),
}
STATE_SAVE_INTERVAL_S = 30.0


def _safe_dec(v) -> Optional[Decimal]:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except Exception:
        return None
    return d if (d.is_finite() and d > 0) else None


def _fmt_session_price(p: Optional[Decimal]) -> str:
    return f"{q2(p):.2f}" if (p is not None and p > 0) else "—"


def _parse_iso_utc(raw) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@dataclass
class RowState:
    tick: Optional[PriceTick] = None       # last good reading
    last_ok: Optional[datetime] = None
    paused: bool = False
    pre_price: Optional[Decimal] = None
    reg_price: Optional[Decimal] = None
    ah_price: Optional[Decimal] = None
    day_low: Optional[Decimal] = None
    day_high: Optional[Decimal] = None
    company_name: Optional[str] = None


@dataclass
class RowView:
    symbol: str
    nickname: str
    price_text: str
    change_text: str
    arrow: str
    category: str
    alerts: int
    color: str          # up | down | neutral | amber | dim
    age_s: Optional[int]
    warning: str = ""
    ph_price_text: str = "—"
    rh_price_text: str = "—"
    ah_price_text: str = "—"
    live_price: Optional[Decimal] = None
    day_low: Optional[Decimal] = None
    day_high: Optional[Decimal] = None
    company_name: str = ""


@dataclass
class ProblemIconView:
    kind: str           # key_invalid | rate_limited | offline | server_down | custom
    glyph: str          # 🔑❌ | ⏳ | 🚫📶 | ☁️❌
    color: str          # red | amber
    badge: str          # e.g. "2" or "1, 3" or ""
    tooltip: str        # crisp single-line hover tooltip


@dataclass
class StatusStripView:
    session_icon: str                        # "🌅" PRE, "☀️" REGULAR, "🌇" AFTER, "🌙" CLOSED
    session_tooltip: str                     # e.g. "US market open (regular session)" / "US market closed"
    heartbeat_color: str                     # "green" | "amber" | "red"
    heartbeat_dim: bool                      # True when market polling session is inactive
    heartbeat_tooltip: str                   # e.g. "Live, updated 8s ago" / "Market closed, next update in 11 min"
    last_heartbeat_at: Optional[datetime]    # updated on every successful fetch
    problems: list[ProblemIconView] = field(default_factory=list)   # max 3 visible problem icons
    overflow_count: int = 0                  # >0 when >3 problems active (renders "+N")
    overflow_tooltip: str = ""
    session: str = "REGULAR"


@dataclass
class HeaderView:
    market: str
    ist: str
    ny: str
    muted: bool
    # Redesigned status strip fields attached for direct access
    session_icon: str = "🌙"
    heartbeat_dim: bool = False
    heartbeat_tooltip: str = ""
    problems: list[ProblemIconView] = field(default_factory=list)
    overflow_count: int = 0


class AppController:
    def __init__(self, cfg: Config, store: Store, provider, notifier, *, calendar: MarketCalendar = None,
                 now_fn: Callable[[], datetime] = utcnow, warnings: list = None, polling_enabled: bool = True,
                 run_call: Callable = None, poll_now: Callable = lambda: None,
                 session_override: Optional[Session] = None):
        self.cfg, self.store, self.provider, self.notifier = cfg, store, provider, notifier
        self.calendar = calendar or MarketCalendar()
        self.now_fn = now_fn
        self.warnings = list(warnings or [])
        self.polling_enabled = polling_enabled
        self.poll_now = poll_now
        self.session_override = session_override      # demo mode only: pretend the market is open
        self.run_call = run_call or self._run_inline
        wl, w = store.load_watchlist(cfg)
        self.wl: Watchlist = wl
        self.warnings += w
        self.engine = AlertEngine(cfg, store.load_state())
        self.rows: dict = {}
        self.feed = FeedHealth(cfg.stale_after_seconds)
        self.feed_kind = "ok" if polling_enabled else "nokey"
        self.provider_status: Optional[dict] = None
        self.provider_status_at: Optional[datetime] = None
        self.last_heartbeat_at: Optional[datetime] = None
        self.last_poll_at: Optional[datetime] = None
        self.server_down: bool = False
        self._using_yahoo_fallback: bool = False
        self.extra_problems: list[ProblemIconView] = []   # extensible for >3 simultaneous problem tests
        self._notified_invalid_keys: set[int] = set()
        self._last_session: Optional[Session] = None
        self._quote_listeners: list[Callable] = []
        self._inbox_listeners: list[Callable] = []
        self._calendar_listeners: list[Callable] = []
        self.calendar_service = CalendarFeedService(
            store.dir / "calendar_cache.json",
            get_api_key=self._first_live_api_key,
            get_api_keys=self._live_api_keys,
        )
        self._catchup_in_flight: bool = False
        self._catchup_since: Optional[datetime] = None
        self._last_catchup_at: Optional[datetime] = None
        self._pending_catchup_since: Optional[datetime] = _parse_iso_utc(
            self.engine.state.get("pending_catchup_since")
        )
        self._pending_catchup_symbols: dict[str, datetime] = {}
        self._catchup_retry_after: Optional[datetime] = None
        self._catchup_fail_count: int = 0
        self._pre_catchup_prev_prices: dict[str, tuple[Optional[Decimal], dict[str, Optional[Decimal]]]] = {}
        self._first_post_wake_live_ts: dict[str, datetime] = {}
        self._catchup_eligible_alerts: dict[str, set[str]] = {}
        self._queued_wake_since: Optional[datetime] = None
        self._buffered_ticks: list[tuple[list, datetime]] = []
        self._replaying_buffer: bool = False
        self._skip_proximity_replay: bool = False
        self._syncing_ack: bool = False
        self._state_lock = threading.RLock()
        if not isinstance(self.engine.state.get("unacked_alerts"), list):
            self.engine.state["unacked_alerts"] = []
        self._startup_last_active_at: Optional[datetime] = (
            self._pending_catchup_since or _parse_iso_utc(self.engine.state.get("last_active_at"))
        )
        self._last_active_saved_at: Optional[datetime] = None
        self._last_state_saved_at: Optional[datetime] = None
        self._state_dirty: bool = False
        self._shutdown_done: bool = False
        self._earnings_scan_cache_key: Optional[tuple] = None
        self.ws_stream = None
        self.config_path = store.dir / "config.json"
        self.env_keys: list[str] = []
        self.is_demo: bool = False
        self.allow_live_calendar: Optional[bool] = None
        self.on_config_changed: Optional[Callable[[Config], None]] = None
        self.on_keys_updated: Optional[Callable[[list[str]], None]] = None
        self.on_look_changed: Optional[Callable[[dict], None]] = None
        self.on_ws_setting_changed: Optional[Callable[[bool], None]] = None
        self.on_symbols_changed: Optional[Callable[[], None]] = None
        self._proximity_notified: set[tuple[str, str]] = self._load_proximity_state()
        add_ack = getattr(self.notifier, "add_ack_listener", None)
        if callable(add_ack):
            add_ack(self.acknowledge_live_events)

    @staticmethod
    def _run_inline(fn, cb):
        try:
            res = fn()
        except Exception as exc:
            cb(None, exc)
        else:
            cb(res, None)

    # ---- data in (main thread only) --------------------------------------------------------
    def drain(self, q) -> None:
        """Handle everything the poller thread has queued."""
        while not q.empty():
            msg = q.get_nowait()
            kind = msg[0]
            if kind == "ticks":
                self.on_ticks(msg[1], msg[2])
            elif kind == "status":
                with self._state_lock:
                    self.provider_status, self.provider_status_at = msg[1], msg[2]
            elif kind == "invalid_key":
                self.on_invalid_key(msg[1], msg[2], msg[3])
            elif kind == "error":
                self.on_error(msg[1], msg[2], msg[3])
            elif kind == "call":
                try:
                    msg[1](msg[2], msg[3])
                except Exception:
                    log.exception("callback failed")
        self._check_provider_invalid_keys(self.now_fn())

    def _check_provider_invalid_keys(self, now: datetime) -> None:
        pool_fn = getattr(self.provider, "pool_status", None)
        if callable(pool_fn):
            for item in pool_fn():
                num = item.get("num")
                if item.get("state") == "ok" and num is not None:
                    self._notified_invalid_keys.discard(num)
        pop_fn = getattr(self.provider, "pop_invalid_key_events", None)
        if callable(pop_fn):
            for key_num, code in pop_fn():
                self.on_invalid_key(key_num, code, now)

    def _notify_quote_listeners(self) -> None:
        for fn in list(self._quote_listeners):
            try:
                fn()
            except Exception:
                log.exception("quote listener failed")

    def add_inbox_listener(self, fn: Callable) -> None:
        if fn not in self._inbox_listeners:
            self._inbox_listeners.append(fn)

    def remove_inbox_listener(self, fn: Callable) -> None:
        if fn in self._inbox_listeners:
            self._inbox_listeners.remove(fn)

    def _notify_inbox_listeners(self) -> None:
        for fn in list(self._inbox_listeners):
            try:
                fn()
            except Exception:
                log.exception("inbox listener failed")

    # ---- 2-week Earnings & US/India IPO Calendar ------------------------------------------
    def _today_et(self, now: Optional[datetime] = None):
        return _to_utc(now or self.now_fn()).astimezone(ET).date()

    def _today_ist(self, now: Optional[datetime] = None):
        return _to_utc(now or self.now_fn()).astimezone(IST).date()

    def _live_api_keys(self) -> list[str]:
        """Read all available Finnhub API keys (non-quarantined first) without mutating pool state."""
        prov = self.provider
        lock = getattr(prov, "_pool_lock", None)
        keys = getattr(prov, "_keys", None)
        if lock is not None and isinstance(keys, (list, tuple)):
            clock_fn = getattr(prov, "_clock", None)
            usable_fn = getattr(prov, "_usable", None)
            try:
                with lock:
                    now_m = clock_fn() if callable(clock_fn) else 0.0
                    key_list = [str(k).strip() for k in keys if k and str(k).strip()]
                    if callable(usable_fn):
                        good = [k for k in key_list if usable_fn(k, now_m)]
                        rest = [k for k in key_list if k not in good]
                        return list(dict.fromkeys(good + rest))
                    return list(dict.fromkeys(key_list))
            except Exception:
                pass
        combined = combine_api_keys(list(self.env_keys or []), list(getattr(self.cfg, "api_keys", None) or []))
        return [k for k in dict.fromkeys(k.strip() for k in combined if k and k.strip())]

    def _first_live_api_key(self) -> Optional[str]:
        """Read the first non-quarantined/available Finnhub API key without mutating pool state."""
        keys = self._live_api_keys()
        return keys[0] if keys else None

    def supports_live_calendar(self) -> bool:
        """True when live calendar fetches are enabled (or Finnhub is active); MockProvider stays offline by default."""
        if self.allow_live_calendar is not None:
            return bool(self.allow_live_calendar)
        return getattr(self.provider, "name", "") == "finnhub"

    @staticmethod
    def _normalize_calendar_prefs(raw) -> dict:
        data = raw if isinstance(raw, dict) else {}
        out: dict = {}
        for key, default in DEFAULT_CALENDAR_PREFS.items():
            val = str(data.get(key, default) or default).strip().lower()
            if val not in _CALENDAR_PREF_VALUES[key]:
                val = default
            out[key] = val
        return out

    def get_calendar_prefs(self) -> dict:
        with self._state_lock:
            return self._normalize_calendar_prefs(self.engine.state.get("calendar_prefs"))

    def set_calendar_prefs(self, patch: dict) -> dict:
        with self._state_lock:
            cur = self._normalize_calendar_prefs(self.engine.state.get("calendar_prefs"))
            if isinstance(patch, dict):
                cur.update(patch)
            clean = self._normalize_calendar_prefs(cur)
            self.engine.state["calendar_prefs"] = dict(clean)
        self._save_state()
        return clean

    def add_calendar_listener(self, fn: Callable) -> None:
        if fn not in self._calendar_listeners:
            self._calendar_listeners.append(fn)

    def remove_calendar_listener(self, fn: Callable) -> None:
        if fn in self._calendar_listeners:
            self._calendar_listeners.remove(fn)

    def _notify_calendar_listeners(self) -> None:
        for fn in list(self._calendar_listeners):
            try:
                fn()
            except Exception:
                log.exception("calendar listener failed")

    def get_calendar_snapshot(self) -> CalendarSnapshot:
        if self.is_demo:
            return build_demo_calendar(self._today_et())
        return self.calendar_service.get_snapshot()

    def refresh_calendar(self, callback: Optional[Callable] = None, *, force: bool = False) -> None:
        """Refresh stale calendar feeds off-thread and notify listeners."""
        today = self._today_et()
        today_in = self._today_ist()
        demo = bool(self.is_demo)
        allow_network = self.supports_live_calendar()

        def work():
            ref_fn = self.calendar_service.refresh
            try:
                sig = inspect.signature(ref_fn)
                has_today_in = "today_in" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                has_today_in = False
            if has_today_in:
                return ref_fn(
                    today,
                    today_in=today_in,
                    force=force,
                    demo=demo,
                    allow_network=allow_network,
                )
            return ref_fn(
                today,
                force=force,
                demo=demo,
                allow_network=allow_network,
            )

        def done(snap, err):
            if err is None:
                self._check_earnings_reminders()
                self._notify_calendar_listeners()
            if callback is not None:
                callback(snap, err)

        self.run_call(work, done)

    def get_earnings_reminder_settings(self) -> dict:
        raw = self.engine.state.get("earnings_reminders")
        if not isinstance(raw, dict):
            raw = {}
        return {
            "enabled": bool(raw.get("enabled", DEFAULT_EARNINGS_REMINDERS["enabled"])),
            "chime": bool(raw.get("chime", DEFAULT_EARNINGS_REMINDERS["chime"])),
            "notification": bool(raw.get("notification", DEFAULT_EARNINGS_REMINDERS["notification"])),
        }

    def set_earnings_reminder_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        chime: Optional[bool] = None,
        notification: Optional[bool] = None,
    ) -> dict:
        with self._state_lock:
            cur = self.get_earnings_reminder_settings()
            if enabled is not None:
                cur["enabled"] = bool(enabled)
            if chime is not None:
                cur["chime"] = bool(chime)
            if notification is not None:
                cur["notification"] = bool(notification)
            self.engine.state["earnings_reminders"] = dict(cur)
        self._save_state()
        return cur

    def _check_earnings_reminders(self, now: Optional[datetime] = None) -> int:
        if self.is_demo:
            return 0
        prefs = self.get_earnings_reminder_settings()
        if not prefs["enabled"] or (not prefs["chime"] and not prefs["notification"]):
            return 0
        notify_fn = getattr(self.notifier, "notify_earnings_reminder", None)
        if not callable(notify_fn):
            return 0

        t_now = _to_utc(now or self.now_fn())
        today = self._today_et(t_now)
        today_s = today.isoformat()
        tomorrow_s = (today + timedelta(days=1)).isoformat()
        prune_before = (today - timedelta(days=7)).isoformat()

        with self._state_lock:
            raw_sent = self.engine.state.get("earnings_reminders_sent")
            sent = dict(raw_sent) if isinstance(raw_sent, dict) else {}
            wl_syms: set[str] = set()
            for s in self.wl.symbols:
                if s.symbol:
                    su = s.symbol.strip().upper()
                    wl_syms.add(su)
                    norm = normalize_us_symbol(su)
                    if norm:
                        wl_syms.add(norm)
        dirty = False
        for k in list(sent.keys()):
            parts = str(k).split("|")
            if len(parts) >= 2 and parts[1] < prune_before:
                sent.pop(k, None)
                dirty = True

        snap = self.get_calendar_snapshot()
        scan_key = (
            today_s,
            frozenset(wl_syms),
            getattr(snap, "earnings_fetched_at", None),
            len(snap.earnings),
            tuple(sorted(prefs.items())),
            bool(getattr(self.cfg, "toast", True)),
            bool(getattr(self.cfg, "sound", True)),
            bool(getattr(self.notifier, "muted", False)),
            in_quiet_hours(self.cfg, t_now),
        )
        if scan_key == self._earnings_scan_cache_key and not dirty:
            return 0

        hr_map = {
            "bmo": "Before Market Open (BMO)",
            "amc": "After Market Close (AMC)",
            "dmh": "During Market Hours",
        }
        delivered_count = 0
        for item in snap.earnings:
            raw_sym = str(item.symbol or "").strip().upper()
            norm_sym = normalize_us_symbol(raw_sym) if raw_sym else ""
            sym = norm_sym or raw_sym
            if not sym or (raw_sym not in wl_syms and norm_sym not in wl_syms):
                continue
            if item.report_date not in (today_s, tomorrow_s):
                continue
            stage = "today" if item.report_date == today_s else "tomorrow"
            dedup_key = f"{sym}|{item.report_date}|{stage}"
            if dedup_key in sent:
                continue
            msg_parts = []
            hr_lbl = hr_map.get((item.hour or "").lower(), "")
            if hr_lbl:
                msg_parts.append(hr_lbl)
            if item.eps_estimate is not None:
                msg_parts.append(f"Est ${item.eps_estimate:.2f}")
            title = f"📅 Earnings Today: {sym}" if stage == "today" else f"📅 Earnings Tomorrow: {sym}"
            body = " · ".join(msg_parts) if msg_parts else f"{sym} reports earnings {stage}."
            try:
                ok = bool(notify_fn(
                    title,
                    body,
                    chime=bool(prefs["chime"]),
                    toast=bool(prefs["notification"]),
                    now=t_now,
                ))
            except Exception:
                log.exception("earnings reminder notification failed for %s", sym)
                ok = False
            if ok:
                sent[dedup_key] = today_s
                delivered_count += 1
                dirty = True

        if dirty:
            with self._state_lock:
                self.engine.state["earnings_reminders_sent"] = sent
            self._save_state()
        self._earnings_scan_cache_key = scan_key if delivered_count == 0 else None
        return delivered_count

    def next_earnings_summary(self, symbol: str, now: Optional[datetime] = None) -> str:
        today = self._today_et(now)
        snap = self.get_calendar_snapshot()
        item = next_earnings_for_symbol(snap, symbol, today)
        return format_next_earnings_line(item, today)

    def calendar_badge_info(self, now: Optional[datetime] = None) -> dict:
        today = self._today_et(now)
        today_in = self._today_ist(now)
        snap = self.get_calendar_snapshot()
        with self._state_lock:
            wl_syms = {s.symbol.upper() for s in self.wl.symbols}
        return calendar_badge_summary(snap, wl_syms, today, today_in=today_in)

    def open_external_url(self, url: str) -> Optional[str]:
        return _open_external_url(url)

    def _touch_active(self, now: datetime, *, force: bool = False) -> None:
        now_utc = _to_utc(now)
        if not force:
            cur = _parse_iso_utc(self.engine.state.get("last_active_at"))
            if cur is not None and now_utc < cur:
                return
        self.engine.state["last_active_at"] = now_utc.isoformat(timespec="seconds")

    def _set_pending_catchup_since(self, since: Optional[datetime]) -> None:
        if since is None:
            self._pending_catchup_since = None
            self.engine.state.pop("pending_catchup_since", None)
        else:
            since_utc = _to_utc(since)
            self._pending_catchup_since = since_utc
            self.engine.state["pending_catchup_since"] = since_utc.isoformat(timespec="seconds")

    def get_session_alert_settings(self) -> dict:
        raw = self.engine.state.get("session_alerts")
        if not isinstance(raw, dict):
            raw = {}
        scope = raw.get("scope", DEFAULT_SESSION_ALERTS["scope"])
        if scope not in ("rh", "all"):
            scope = "rh"
        return {
            "enabled": bool(raw.get("enabled", DEFAULT_SESSION_ALERTS["enabled"])),
            "scope": scope,
            "chime": bool(raw.get("chime", DEFAULT_SESSION_ALERTS["chime"])),
            "notification": bool(raw.get("notification", DEFAULT_SESSION_ALERTS["notification"])),
        }

    def set_session_alert_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        scope: Optional[str] = None,
        chime: Optional[bool] = None,
        notification: Optional[bool] = None,
    ) -> dict:
        with self._state_lock:
            cur = self.get_session_alert_settings()
            if enabled is not None:
                cur["enabled"] = bool(enabled)
            if scope is not None:
                cur["scope"] = scope if scope in ("rh", "all") else "rh"
            if chime is not None:
                cur["chime"] = bool(chime)
            if notification is not None:
                cur["notification"] = bool(notification)
            self.engine.state["session_alerts"] = dict(cur)
        self._save_state()
        return cur

    def get_proximity_alert_settings(self) -> dict:
        raw = self.engine.state.get("proximity_alerts")
        if not isinstance(raw, dict):
            raw = {}
        try:
            thresh = int(raw.get("threshold_pct", DEFAULT_PROXIMITY_ALERTS["threshold_pct"]))
        except (TypeError, ValueError):
            thresh = DEFAULT_PROXIMITY_ALERTS["threshold_pct"]
        if isinstance(raw.get("threshold_pct"), bool) or thresh not in VALID_PROXIMITY_THRESHOLDS:
            thresh = DEFAULT_PROXIMITY_ALERTS["threshold_pct"]
        return {
            "enabled": bool(raw.get("enabled", DEFAULT_PROXIMITY_ALERTS["enabled"])),
            "threshold_pct": thresh,
            "chime": bool(raw.get("chime", DEFAULT_PROXIMITY_ALERTS["chime"])),
            "notification": bool(raw.get("notification", DEFAULT_PROXIMITY_ALERTS["notification"])),
        }

    def set_proximity_alert_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        threshold_pct: Optional[int] = None,
        chime: Optional[bool] = None,
        notification: Optional[bool] = None,
    ) -> dict:
        with self._state_lock:
            cur = self.get_proximity_alert_settings()
            old_thresh = cur["threshold_pct"]
            if enabled is not None:
                cur["enabled"] = bool(enabled)
            if threshold_pct is not None and not isinstance(threshold_pct, bool):
                try:
                    t_val = int(threshold_pct)
                except (TypeError, ValueError):
                    t_val = cur["threshold_pct"]
                if t_val in VALID_PROXIMITY_THRESHOLDS:
                    cur["threshold_pct"] = t_val
            if chime is not None:
                cur["chime"] = bool(chime)
            if notification is not None:
                cur["notification"] = bool(notification)
            if not cur["enabled"] or cur["threshold_pct"] != old_thresh:
                self._proximity_notified.clear()
                self._sync_proximity_state()
            self.engine.state["proximity_alerts"] = dict(cur)
        self._save_state()
        return cur

    def get_tick_flash_enabled(self) -> bool:
        with self._state_lock:
            val = self.engine.state.get("tick_flash")
            if isinstance(val, bool):
                return val
        return True

    def set_tick_flash_enabled(self, enabled: bool) -> bool:
        on = bool(enabled)
        with self._state_lock:
            self.engine.state["tick_flash"] = on
        self._save_state()
        self._notify_quote_listeners()
        return on

    def _load_proximity_state(self) -> set[tuple[str, str]]:
        raw = self.engine.state.get("proximity_notified")
        out: set[tuple[str, str]] = set()
        if isinstance(raw, list):
            for entry in raw:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and isinstance(entry[0], str)
                    and isinstance(entry[1], str)
                    and entry[0].strip()
                    and entry[1].strip()
                ):
                    out.add((entry[0].strip().upper(), entry[1].strip()))
        return out

    def _sync_proximity_state(self) -> None:
        self.engine.state["proximity_notified"] = sorted([s, a] for s, a in self._proximity_notified)
        self._state_dirty = True

    def _clear_proximity_for(self, symbol: str, alert_id: Optional[str] = None) -> None:
        before = len(self._proximity_notified)
        if alert_id is None:
            self._proximity_notified = {k for k in self._proximity_notified if k[0] != symbol}
        else:
            self._proximity_notified.discard((symbol, alert_id))
        if len(self._proximity_notified) != before:
            self._sync_proximity_state()

    @staticmethod
    def _proximity_target_for_alert(
        stock: StockConfig,
        alert: Alert,
        price: Decimal,
        prev_close: Optional[Decimal],
    ) -> Optional[tuple[Decimal, Decimal]]:
        if alert.operator in MOVING_OPERATORS:
            return None
        target, bounds, _txt, _base = resolve_alert_targets(stock, alert, prev_close=prev_close)
        if target is not None and target > 0:
            if alert.operator in ("crossing_up", "greater_than"):
                if price >= target:
                    return None
            elif alert.operator in ("crossing_down", "less_than"):
                if price <= target:
                    return None
            elif price == target:
                return None
            dist_pct = abs(target - price) / target * Decimal(100)
            return target, dist_pct
        if bounds is not None and alert.operator in CHANNEL_OPERATORS:
            lo_p, hi_p = bounds
            if lo_p <= 0 or hi_p <= 0 or hi_p < lo_p:
                return None
            if alert.operator in ("entering_channel", "inside_channel"):
                if price < lo_p:
                    tgt = lo_p
                elif price > hi_p:
                    tgt = hi_p
                else:
                    return None
            else:  # exiting_channel / outside_channel
                if not (lo_p < price < hi_p):
                    return None
                tgt = lo_p if abs(price - lo_p) <= abs(hi_p - price) else hi_p
            dist_pct = abs(tgt - price) / tgt * Decimal(100)
            return tgt, dist_pct
        return None

    def _check_proximity_alerts(
        self,
        stock: StockConfig,
        tick: PriceTick,
        session: Session,
        now: datetime,
        fired_alert_ids: set[str],
    ) -> int:
        for aid in fired_alert_ids:
            if (stock.symbol, aid) in self._proximity_notified:
                self._proximity_notified.discard((stock.symbol, aid))
                self._sync_proximity_state()
        if session == Session.CLOSED or tick.price is None or tick.price <= 0:
            return 0
        prefs = self.get_proximity_alert_settings()
        if not prefs["enabled"] or (not prefs["chime"] and not prefs["notification"]):
            return 0
        notify_fn = getattr(self.notifier, "notify_proximity_alert", None)
        if not callable(notify_fn):
            return 0
        thresh = Decimal(prefs["threshold_pct"])
        reset_band = thresh * Decimal(2)
        now_utc = _to_utc(now)
        extended = getattr(self.cfg, "extended_hours", True)
        sent = 0
        changed = False
        for a in stock.alerts:
            key = (stock.symbol, a.id)
            if a.id in fired_alert_ids or not a.enabled or a.operator in MOVING_OPERATORS:
                continue
            if self.engine.alert_state(stock.symbol, a.id).get("state") != ARMED:
                continue
            exp_dt = None if a.expiration == "open_ended" else _parse_iso_utc(a.expires_at)
            if exp_dt is not None and now_utc >= exp_dt:
                continue
            if not session_matches_scope(session, a.session_scope, extended_hours=extended):
                continue
            eff_pc = self.engine.effective_prev_close(stock.symbol, tick.prev_close, now)
            res = self._proximity_target_for_alert(stock, a, tick.price, eff_pc)
            if res is None:
                continue
            target_p, dist_pct = res
            eff_reset = reset_band
            if a.operator in ("exiting_channel", "outside_channel"):
                _, bnds, _, _ = resolve_alert_targets(stock, a, prev_close=eff_pc)
                if bnds is not None:
                    lo_p, hi_p = bnds
                    if lo_p > 0 and hi_p > lo_p and target_p > 0:
                        half_pct = ((hi_p - lo_p) / Decimal(2)) / target_p * Decimal(100)
                        if half_pct <= eff_reset:
                            # Keep eff_reset >= thresh so a flat price inside the trigger zone
                            # cannot alternate fire -> reset -> fire on every tick.
                            if half_pct > thresh:
                                eff_reset = min(eff_reset, max(thresh + Decimal("0.05"), half_pct * Decimal("0.85")))
                                if eff_reset >= half_pct:
                                    eff_reset = (thresh + half_pct) / Decimal(2)
                            else:
                                eff_reset = thresh
            if key in self._proximity_notified:
                if dist_pct > eff_reset:
                    self._proximity_notified.discard(key)
                    changed = True
                continue
            if Decimal(0) < dist_pct <= thresh:
                op_lbl = OPERATOR_LABELS.get(a.operator, a.operator)
                name_part = f" ({a.name})" if a.name else ""
                title = f"{stock.symbol} approaching alert (${q2(target_p):.2f})"
                body = f"Now ${q2(tick.price):.2f} ({q2(dist_pct):.2f}% away) · {op_lbl} ${q2(target_p):.2f}{name_part}"
                if notify_fn(
                    title,
                    body,
                    chime=prefs["chime"],
                    toast=prefs["notification"],
                    now=now,
                ):
                    self._proximity_notified.add(key)
                    changed = True
                    sent += 1
        if changed:
            self._sync_proximity_state()
        return sent

    def get_chart_settings(self) -> dict:
        raw = self.engine.state.get("chart")
        if not isinstance(raw, dict):
            raw = {}
        prov = str(raw.get("provider", DEFAULT_CHART_PROVIDER)).strip().lower()
        if prov not in CHART_PROVIDERS:
            prov = DEFAULT_CHART_PROVIDER
        custom_url = str(raw.get("custom_url") or "").strip()
        if prov == "custom":
            try:
                custom_url = validate_custom_chart_url(custom_url)
            except ValueError:
                prov = DEFAULT_CHART_PROVIDER
        return {"provider": prov, "custom_url": custom_url}

    def set_chart_settings(
        self,
        *,
        provider: Optional[str] = None,
        custom_url: Optional[str] = None,
    ) -> dict:
        raw = self.engine.state.get("chart")
        cur = raw if isinstance(raw, dict) else {}
        prov = str(cur.get("provider", DEFAULT_CHART_PROVIDER)).strip().lower()
        if prov not in CHART_PROVIDERS:
            prov = DEFAULT_CHART_PROVIDER
        if provider is not None:
            cand_prov = str(provider).strip().lower()
            if cand_prov not in CHART_PROVIDERS:
                raise ValueError("Unsupported chart provider.")
            prov = cand_prov
        url_tpl = str(cur.get("custom_url") or "").strip()
        if custom_url is not None:
            url_tpl = str(custom_url).strip()
        if prov == "custom":
            url_tpl = validate_custom_chart_url(url_tpl)
        elif custom_url is not None and url_tpl:
            url_tpl = validate_custom_chart_url(url_tpl)
        saved = {"provider": prov, "custom_url": url_tpl}
        with self._state_lock:
            self.engine.state["chart"] = dict(saved)
        self._save_state()
        return saved

    def chart_url_for(self, symbol: str) -> Optional[str]:
        prefs = self.get_chart_settings()
        return build_chart_url(symbol, prefs["provider"], prefs["custom_url"])

    def open_chart(self, symbol: str, *, opener=None) -> Optional[str]:
        url = self.chart_url_for(symbol)
        if not url:
            return None
        return url if open_chart_url(url, opener=opener) else None

    def shortcuts_bootstrapped(self) -> bool:
        return bool(self.engine.state.get("shortcuts_bootstrapped", False))

    def mark_shortcuts_bootstrapped(self) -> None:
        with self._state_lock:
            if self.engine.state.get("shortcuts_bootstrapped"):
                return
            self.engine.state["shortcuts_bootstrapped"] = True
        self._save_state()

    def _check_session_transition(self, sess: Session, now: Optional[datetime] = None) -> None:
        prev = self._last_session
        self._last_session = sess
        if prev is None or prev == sess:
            return
        if is_active_session(sess, getattr(self.cfg, "extended_hours", True)):
            log.info("Session changed (%s -> %s), requesting immediate poll",
                     prev.name, sess.name)
            self.poll_now()
        self._maybe_notify_session_transition(prev, sess, now or self.now_fn())

    def _maybe_notify_session_transition(self, prev: Session, sess: Session, now: datetime) -> bool:
        if self.session_override is not None:
            return False
        prefs = self.get_session_alert_settings()
        if not prefs["enabled"] or (not prefs["chime"] and not prefs["notification"]):
            return False
        t_str = fmt_ist(now)
        scope = prefs["scope"]
        title = body = ""
        if scope == "rh":
            if sess == Session.REGULAR:
                title = "US Regular Market Open (RH)"
                body = f"Regular trading session started · {t_str} IST"
            elif prev == Session.REGULAR and sess == Session.AFTER:
                title = "US Regular Market Closed"
                body = f"Regular session ended · After-Hours active · {t_str} IST"
            elif prev == Session.REGULAR and sess == Session.CLOSED:
                title = "US Regular Market Closed"
                body = f"Regular trading session ended · {t_str} IST"
            else:
                return False
        else:
            if sess == Session.PRE:
                title = "US Pre-Market Open (PH)"
                body = f"Pre-market session started · {t_str} IST"
            elif sess == Session.REGULAR:
                title = "US Regular Market Open (RH)"
                body = f"Regular trading session started · {t_str} IST"
            elif sess == Session.AFTER:
                title = "US After-Hours Started (AH)"
                body = f"Regular session closed · After-Hours active · {t_str} IST"
            elif sess == Session.CLOSED:
                title = "US Market Closed"
                body = f"All US trading sessions ended · {t_str} IST"
            else:
                return False
        notify_fn = getattr(self.notifier, "notify_session_transition", None)
        if not callable(notify_fn):
            return False
        return bool(notify_fn(
            title,
            body,
            chime=prefs["chime"],
            toast=prefs["notification"],
            now=now,
        ))

    def session(self, now: datetime) -> Session:
        """Resolve authoritative US session from calendar rules, holiday closures, and live exchange periods."""
        with self._state_lock:
            if self.session_override is not None:
                return self.session_override
            return resolve_session(
                self.calendar,
                now,
                provider_status=self.provider_status,
                provider_status_at=self.provider_status_at,
                trading_periods=getattr(self.provider, "trading_periods", None),
            )

    def _snapshot_pre_catchup_prev_prices(self) -> None:
        syms_state = self.engine.state.get("symbols") or {}
        for s in self.wl.symbols:
            if s.symbol in self._pre_catchup_prev_prices:
                continue
            rt = self.engine.runtime(s.symbol)
            ss = syms_state.get(s.symbol) if isinstance(syms_state, dict) else {}
            if not isinstance(ss, dict):
                ss = {}
            self.engine._seed_prev_scopes(rt, ss)
            self._pre_catchup_prev_prices[s.symbol] = (rt.prev_price, dict(rt.prev_price_by_scope))

    def _restore_pre_catchup_prev_prices(self, symbols: Optional[set[str]] = None) -> None:
        if not self._pre_catchup_prev_prices:
            return
        keys = list(self._pre_catchup_prev_prices.keys()) if symbols is None else [s for s in symbols if s in self._pre_catchup_prev_prices]
        for sym in keys:
            prev_px, by_scope = self._pre_catchup_prev_prices.pop(sym)
            rt = self.engine.runtime(sym)
            rt.prev_price = prev_px
            rt.prev_price_by_scope = dict(by_scope)
            rt._scopes_seeded = True

    def on_ticks(self, ticks: list, now: datetime) -> None:
        now = _to_utc(now)
        with self._state_lock:
            if self._catchup_in_flight and not self._replaying_buffer:
                if ticks:
                    self._buffered_ticks.append((list(ticks), now))
                    if len(self._buffered_ticks) > 200:
                        del self._buffered_ticks[: len(self._buffered_ticks) - 200]
                return
            if ticks and not self._replaying_buffer:
                catchup_since = self._pending_catchup_since
                need_sym_retry = bool(self._pending_catchup_symbols)
                if catchup_since is None and not need_sym_retry:
                    prev_active = _parse_iso_utc(self.engine.state.get("last_active_at"))
                    gap_s = max(90.0, float(getattr(self.cfg, "poll_seconds", 60) or 60) + 30.0)
                    if prev_active is not None and (_to_utc(now) - prev_active).total_seconds() > gap_s:
                        catchup_since = prev_active
                if catchup_since is not None or need_sym_retry:
                    now_utc = _to_utc(now)
                    if self._catchup_retry_after is not None and now_utc < self._catchup_retry_after:
                        if catchup_since is not None:
                            keep = (
                                catchup_since
                                if self._pending_catchup_since is None
                                else min(self._pending_catchup_since, catchup_since)
                            )
                            self._set_pending_catchup_since(keep)
                        self._snapshot_pre_catchup_prev_prices()
                    else:
                        if catchup_since is not None:
                            self._set_pending_catchup_since(None)
                        started = self.start_offline_catchup(now, since=catchup_since)
                        if started and self._catchup_in_flight:
                            self._buffered_ticks.append((list(ticks), now))
                            if len(self._buffered_ticks) > 200:
                                del self._buffered_ticks[: len(self._buffered_ticks) - 200]
                            return
        # Call outside _state_lock so _process_ticks_now drops RLock depth to 0 before dispatch/I/O (M6).
        self._process_ticks_now(ticks, now)

    def _tick_state_signature(self) -> tuple:
        syms_state = self.engine.state.get("symbols") or {}
        out = []
        for s in self.wl.symbols:
            row = self.rows.get(s.symbol)
            ss = syms_state.get(s.symbol) or {}
            out.append((
                s.symbol,
                bool(row.paused) if row is not None else False,
                ss.get("session_date"),
                tuple((a.id, self.engine.alert_state(s.symbol, a.id).get("state")) for a in s.alerts),
            ))
        return tuple(out)

    def _process_ticks_now(self, ticks: list, now: datetime) -> None:
        notify_events: list = []
        notify_quotes = False
        with self._state_lock:
            self._check_provider_invalid_keys(now)
            by = {t.symbol: t for t in ticks}
            session = self.session(now)
            has_symbols = bool(self.wl.symbols)
            active_sess = has_symbols and is_active_session(session, getattr(self.cfg, "extended_hours", True))
            if ticks:
                any_valid = any(t.price is not None and t.price > 0 for t in ticks)
                if any_valid:
                    self.feed.record_success(now)
                    if self.feed.stale:
                        self.feed.check(now)
                    self.last_heartbeat_at = now
                    if not self._replaying_buffer:
                        for t in ticks:
                            if t.price is not None and t.price > 0 and (
                                self._pending_catchup_since is not None
                                or t.symbol in self._pending_catchup_symbols
                            ):
                                self._first_post_wake_live_ts.setdefault(t.symbol, now)
                self.last_poll_at = now
                if self.polling_enabled:
                    has_fallback = any(getattr(t, "source", "") == "yahoo_fallback" for t in ticks)
                    all_ws = all(getattr(t, "source", "") == "finnhub_ws" for t in ticks)
                    if has_fallback and any_valid:
                        provider_srv_down = bool(getattr(self.provider, "server_down", True))
                        provider_fb = bool(getattr(self.provider, "using_yahoo_fallback", True))
                        if provider_srv_down or provider_fb:
                            self.feed_kind = "degraded"
                            self.server_down = True
                            self._using_yahoo_fallback = True
                        else:
                            self.feed_kind = "ok"
                            self.server_down = False
                            self._using_yahoo_fallback = False
                    elif all_ws and any_valid:
                        self.feed_kind = "ok"
                        clear_off = getattr(self.provider, "clear_offline", None)
                        if callable(clear_off):
                            clear_off()
                    elif any_valid:
                        self.feed_kind = "ok"
                        self.server_down = False
                        self._using_yahoo_fallback = False
            self.feed.note_session(self.polling_enabled and active_sess, now)
            et_date = now.astimezone(ET).strftime("%Y-%m-%d")
            before_sig = self._tick_state_signature()
            events = []
            syms_map = self.engine.state.get("symbols")
            if not isinstance(syms_map, dict):
                syms_map = {}
                self.engine.state["symbols"] = syms_map
            for stock in list(self.wl.symbols):
                t = by.get(stock.symbol)
                if t is None:
                    continue
                row = self.rows.setdefault(stock.symbol, RowState())
                ss = syms_map.get(stock.symbol)
                if not isinstance(ss, dict):
                    ss = {}
                    syms_map[stock.symbol] = ss

                # Prevent slower REST polls with older provider_time from regressing fresher WS prices
                if (
                    session == Session.REGULAR
                    and not row.paused
                    and row.tick is not None
                    and getattr(row.tick, "source", "") == "finnhub_ws"
                    and getattr(t, "source", "") != "finnhub_ws"
                    and t.provider_time is not None
                    and row.tick.provider_time is not None
                    and _to_utc(t.provider_time) < _to_utc(row.tick.provider_time)
                    and _to_utc(t.provider_time).astimezone(ET).date() == _to_utc(row.tick.provider_time).astimezone(ET).date()
                ):
                    if t.price > 0:
                        row.last_ok = now
                    new_pc = _safe_dec(t.prev_close) or _safe_dec(row.tick.prev_close)
                    new_pre = _safe_dec(getattr(t, "pre_price", None)) or _safe_dec(getattr(row.tick, "pre_price", None))
                    new_name = (
                        t.company_name.strip()
                        if isinstance(getattr(t, "company_name", None), str) and t.company_name.strip()
                        else getattr(row.tick, "company_name", None)
                    )
                    t_lo = _safe_dec(t.day_low)
                    r_lo = _safe_dec(row.tick.day_low)
                    merged_lo = min(x for x in (t_lo, r_lo) if x is not None) if (t_lo is not None or r_lo is not None) else None
                    t_hi = _safe_dec(t.day_high)
                    r_hi = _safe_dec(row.tick.day_high)
                    merged_hi = max(x for x in (t_hi, r_hi) if x is not None) if (t_hi is not None or r_hi is not None) else None
                    if new_pc is not None and new_pc > 0 and row.tick.price > 0:
                        m_chg = row.tick.price - new_pc
                        m_pct = (m_chg / new_pc) * Decimal("100")
                        ss["prev_close"] = str(new_pc)
                        ss["prev_close_date"] = et_date
                    else:
                        m_chg, m_pct = row.tick.change, row.tick.change_pct
                    old_pc = _safe_dec(row.tick.prev_close)
                    row.tick = replace(
                        row.tick,
                        prev_close=new_pc,
                        change=m_chg,
                        change_pct=m_pct,
                        day_low=merged_lo,
                        day_high=merged_hi,
                        pre_price=new_pre,
                        company_name=new_name,
                    )
                    if new_pre is not None:
                        row.pre_price = new_pre
                        ss["pre_price"] = str(new_pre)
                    if merged_lo is not None and merged_lo > 0 and session == Session.REGULAR:
                        row.day_low = merged_lo
                        ss["day_low"] = str(merged_lo)
                        ss["day_range_session"] = "REGULAR"
                    if merged_hi is not None and merged_hi > 0 and session == Session.REGULAR:
                        row.day_high = merged_hi
                        ss["day_high"] = str(merged_hi)
                        ss["day_range_session"] = "REGULAR"
                    if isinstance(new_name, str) and new_name:
                        row.company_name = new_name
                        ss["company_name"] = new_name
                    if new_pc is not None and new_pc != old_pc:
                        if ss.get("session_date") != et_date:
                            ss["session_date"] = et_date
                        # Only re-evaluate alerts whose target actually depends on prev_close so
                        # noisy=True non-prev_close alerts never double-increment confirm counts (M10).
                        pc_alerts = [
                            a for a in stock.alerts
                            if a.condition_mode == "pct"
                            and a.operator not in MOVING_OPERATORS
                            and a.pct_base in ("prev_close", "auto")
                            and resolve_pct_base(stock, a.pct_base, new_pc, a.ref_price)[1] == "prev close"
                        ]
                        if pc_alerts:
                            rt_sym = self.engine.runtime(stock.symbol)
                            orig_h_max = rt_sym.history.maxlen
                            orig_hs_max = rt_sym.history_sessions.maxlen
                            saved_hist = list(rt_sym.history)
                            saved_hsess = list(rt_sym.history_sessions)
                            saved_confirm = dict(rt_sym.confirm)
                            pc_stock = replace(stock, alerts=pc_alerts)
                            events += self.engine.process_tick(pc_stock, row.tick, now, session)
                            rt_sym.history = deque(saved_hist, maxlen=orig_h_max)
                            rt_sym.history_sessions = deque(saved_hsess, maxlen=orig_hs_max)
                            for k_aid, v_cnt in saved_confirm.items():
                                if not any(a.id == k_aid for a in pc_alerts):
                                    rt_sym.confirm[k_aid] = v_cnt
                            row.paused = self.engine.is_paused(stock.symbol)
                    continue

                stock_events = self.engine.process_tick(stock, t, now, session)
                events += stock_events
                row.paused = self.engine.is_paused(stock.symbol)
                if t.price > 0 and not row.paused:
                    row.tick, row.last_ok = t, now
                    if session == Session.CLOSED:
                        if not ss.get("session_date"):
                            ss["session_date"] = "CLOSED"
                    elif ss.get("session_date") != et_date:
                        ss["session_date"] = et_date
                        ss.pop("pre_price", None)
                        ss.pop("ah_price", None)
                        ss.pop("day_low", None)
                        ss.pop("day_high", None)
                        ss.pop("day_range_session", None)
                        row.pre_price = None
                        row.ah_price = None
                        row.day_low = None
                        row.day_high = None
                    t_pre = _safe_dec(getattr(t, "pre_price", None))
                    t_reg = _safe_dec(getattr(t, "reg_price", None))
                    t_ah = _safe_dec(getattr(t, "ah_price", None))
                    t_lo = _safe_dec(getattr(t, "day_low", None))
                    t_hi = _safe_dec(getattr(t, "day_high", None))
                    if session == Session.PRE:
                        if t_lo is not None and t_hi is not None and t_hi >= t_lo:
                            row.day_low = t_lo
                            row.day_high = t_hi
                            ss["day_low"] = str(t_lo)
                            ss["day_high"] = str(t_hi)
                            ss["day_range_session"] = "PRE"
                        else:
                            row.day_low = None
                            row.day_high = None
                            ss.pop("day_low", None)
                            ss.pop("day_high", None)
                            ss.pop("day_range_session", None)
                    elif session == Session.REGULAR:
                        if ss.get("day_range_session") == "PRE":
                            row.day_low = None
                            row.day_high = None
                            ss.pop("day_low", None)
                            ss.pop("day_high", None)
                            ss.pop("day_range_session", None)
                        if t_lo is not None and t_lo > 0:
                            merged_lo = min(row.day_low, t_lo) if (row.day_low is not None and row.day_low > 0) else t_lo
                            row.day_low = merged_lo
                            ss["day_low"] = str(merged_lo)
                            ss["day_range_session"] = "REGULAR"
                        if t_hi is not None and t_hi > 0:
                            merged_hi = max(row.day_high, t_hi) if (row.day_high is not None and row.day_high > 0) else t_hi
                            row.day_high = merged_hi
                            ss["day_high"] = str(merged_hi)
                            ss["day_range_session"] = "REGULAR"
                    else:
                        if t_lo is not None and t_lo > 0:
                            row.day_low = t_lo
                            ss["day_low"] = str(t_lo)
                            ss["day_range_session"] = "REGULAR"
                        elif session == Session.CLOSED and row.day_low is None:
                            if ss.get("day_range_session") != "PRE":
                                prev_lo = _safe_dec(ss.get("day_low"))
                                if prev_lo is not None and prev_lo > 0:
                                    row.day_low = prev_lo
                        if t_hi is not None and t_hi > 0:
                            row.day_high = t_hi
                            ss["day_high"] = str(t_hi)
                            ss["day_range_session"] = "REGULAR"
                        elif session == Session.CLOSED and row.day_high is None:
                            if ss.get("day_range_session") != "PRE":
                                prev_hi = _safe_dec(ss.get("day_high"))
                                if prev_hi is not None and prev_hi > 0:
                                    row.day_high = prev_hi
                    t_sk = getattr(t, "session_kind", None)
                    if t_pre is not None:
                        row.pre_price = t_pre
                        ss["pre_price"] = str(t_pre)
                    elif session == Session.PRE and t_sk in (None, "PRE"):
                        row.pre_price = t.price
                        ss["pre_price"] = str(t.price)
                    elif session == Session.CLOSED and row.pre_price is None:
                        prev_pre = _safe_dec(ss.get("pre_price"))
                        if prev_pre is not None:
                            row.pre_price = prev_pre
                    if t_reg is not None:
                        row.reg_price = t_reg
                        ss["reg_price"] = str(t_reg)
                    elif session == Session.REGULAR:
                        row.reg_price = t.price
                        ss["reg_price"] = str(t.price)
                    elif session == Session.CLOSED:
                        if row.reg_price is None:
                            row.reg_price = _safe_dec(ss.get("reg_price"))
                        if row.reg_price is None:
                            row.reg_price = t.price
                            ss["reg_price"] = str(t.price)
                    if t_ah is not None:
                        row.ah_price = t_ah
                        ss["ah_price"] = str(t_ah)
                    elif session in (Session.PRE, Session.REGULAR):
                        row.ah_price = None
                        ss.pop("ah_price", None)
                    elif session == Session.AFTER and t_sk in (None, "AFTER"):
                        row.ah_price = t.price
                        ss["ah_price"] = str(t.price)
                    elif session == Session.CLOSED and row.ah_price is None:
                        prev_ah = _safe_dec(ss.get("ah_price"))
                        if prev_ah is not None:
                            row.ah_price = prev_ah
                    t_name = getattr(t, "company_name", None)
                    if isinstance(t_name, str) and t_name.strip():
                        cleaned_name = t_name.strip()
                        row.company_name = cleaned_name
                        ss["company_name"] = cleaned_name
                    if not getattr(self, "_skip_proximity_replay", False):
                        self._check_proximity_alerts(stock, t, session, now, {ev.alert_id for ev in stock_events})
                if session == Session.REGULAR and t.price > 0 and not row.paused:
                    last_reg_map = self.engine.state.get("last_regular")
                    if not isinstance(last_reg_map, dict):
                        last_reg_map = {}
                        self.engine.state["last_regular"] = last_reg_map
                    last_reg_map[stock.symbol] = {
                        "price": str(t.price),
                        "prev_close": str(t.prev_close) if t.prev_close else None,
                        "time": now.isoformat(),
                    }
            touched_active = False
            if ticks and not self._catchup_in_flight and self._pending_catchup_since is None and not self._pending_catchup_symbols:
                self._touch_active(now)
                touched_active = True
            now_utc = _to_utc(now)
            after_sig = self._tick_state_signature()
            elapsed_s = None if self._last_state_saved_at is None else (now_utc - self._last_state_saved_at).total_seconds()
            must_save = (
                bool(events)
                or (after_sig != before_sig)
                or (elapsed_s is None)
                or (elapsed_s >= STATE_SAVE_INTERVAL_S)
                or (elapsed_s < 0)
            )
            notify_events = list(events)
            notify_quotes = True
        # Dispatch notifications and listeners outside _state_lock (M6).
        saved_now = bool(self.dispatch(notify_events, now=now_utc))
        if saved_now:
            if touched_active:
                with self._state_lock:
                    self._last_active_saved_at = now_utc
        elif must_save:
            self._save_state(now_utc, active_touched=touched_active)
        else:
            with self._state_lock:
                self._state_dirty = True
        if notify_quotes:
            self._notify_quote_listeners()

    def on_invalid_key(self, key_num: int, code: int, now: datetime) -> None:
        """Immediate one-time desktop notification when a key returns HTTP 401/403."""
        if key_num in self._notified_invalid_keys:
            return
        self._notified_invalid_keys.add(key_num)
        msg = f"Finnhub key #{key_num} is invalid (HTTP {code})"
        ev = AlertEvent(
            symbol="KEY",
            alert_id=f"key-invalid-{key_num}",
            kind="key_invalid",
            label="RISK",
            priority="HIGH",
            price=Decimal(0),
            time=now,
            source="finnhub",
            condition=msg,
            note=msg,
        )
        self.dispatch([ev], now=now)

    def on_error(self, kind: str, text: str, now: datetime) -> None:
        if not self.polling_enabled:
            return
        self._check_provider_invalid_keys(now)
        self.last_poll_at = now
        self._using_yahoo_fallback = False
        if kind == "network":
            self.feed_kind = "offline"
        elif kind == "server" or "HTTP 5" in text:
            self.feed_kind = "degraded"
            self.server_down = True
        elif kind in ("rate", "malformed"):
            self.feed_kind = "degraded"
        else:
            self.feed_kind = kind
        log.warning("poll error: %s %s", kind, text)

    def dispatch(self, events: list, *, now: Optional[datetime] = None) -> bool:
        """Every alert is logged BEFORE any notification is sent. Returns True if state was saved."""
        if not events:
            return False
        added_inbox = False
        for ev in events:
            try:
                self.store.log_alert(ev)
            except OSError:
                log.exception("could not write the alert log")
            if self._record_unacked_event(ev):
                added_inbox = True
        if added_inbox:
            self._save_state(now)
            self._notify_inbox_listeners()
        try:
            note = merge_events(events)
            if getattr(self.notifier, "NOTIFY_SUPPORTS_NOW", False):
                self.notifier.notify(note, now=now or self.now_fn())
            else:
                self.notifier.notify(note)
        except Exception:
            log.exception("notification failed")      # a broken backend never stops evaluation
        return added_inbox

    def _record_unacked_event(self, ev: AlertEvent) -> bool:
        if ev.kind in ("feed_stale", "key_invalid", "offline_summary") or ev.alert_id == "__test_alert__":
            return False
        with self._state_lock:
            items = self.engine.state.setdefault("unacked_alerts", [])
            if not isinstance(items, list):
                items = []
                self.engine.state["unacked_alerts"] = items
            stock = self.wl.get(ev.symbol)
            alert = next((a for a in stock.alerts if a.id == ev.alert_id), None) if stock else None
            trigger_type = alert.trigger if alert else "once"
            peak = ev.peak_price if ev.peak_price is not None else ev.price
            if ev.offline:
                for existing in items:
                    if not isinstance(existing, dict):
                        continue
                    if (existing.get("offline")
                            and existing.get("symbol") == ev.symbol
                            and existing.get("alert_id") == ev.alert_id):
                        op = existing.get("operator") or ev.kind
                        cur_peak = _safe_dec(existing.get("peak_price")) or _safe_dec(existing.get("trigger_price"))
                        if cur_peak is None:
                            existing["peak_price"] = str(peak)
                        elif op in ("less_than", "crossing_down", "moving_down", "moving_down_pct"):
                            if peak < cur_peak:
                                existing["peak_price"] = str(peak)
                        elif op in ("greater_than", "crossing_up", "moving_up", "moving_up_pct"):
                            if peak > cur_peak:
                                existing["peak_price"] = str(peak)
                        else:
                            trig = _safe_dec(existing.get("trigger_price")) or ev.price
                            if abs(peak - trig) > abs(cur_peak - trig):
                                existing["peak_price"] = str(peak)
                        return True
            if not ev.event_id:
                ev.event_id = uuid4().hex[:12]
            ev_utc = ev.time.replace(tzinfo=timezone.utc) if ev.time.tzinfo is None else ev.time.astimezone(timezone.utc)
            spec = ev.notification or resolve_notification_spec(ev.priority)
            eff_prio = "HIGH" if (spec.repeat_until_ack or ev.priority == "HIGH") else ("MEDIUM" if (spec.popup or ev.priority == "MEDIUM") else "LOW")
            rec = {
                "event_id": ev.event_id,
                "symbol": ev.symbol,
                "alert_id": ev.alert_id,
                "name": ev.name or "",
                "operator": ev.kind,
                "priority": ev.priority,
                "effective_priority": eff_prio,
                "condition": ev.condition or ev.kind,
                "target_text": ev.target_text or "",
                "trigger_price": str(ev.price),
                "peak_price": str(peak),
                "trigger_time": ev_utc.isoformat(timespec="seconds"),
                "session": ev.session or "",
                "source": ev.source or "",
                "offline": bool(ev.offline),
                "trigger_type": trigger_type,
                "message": ev.message or "",
            }
            items.append(rec)
            if len(items) > 300:
                del items[: len(items) - 300]
            return True

    def unacked_alerts(self, source_filter: str = "all", symbol: Optional[str] = None) -> list[dict]:
        with self._state_lock:
            items = list(self.engine.state.get("unacked_alerts") or ()) if isinstance(self.engine.state.get("unacked_alerts"), list) else []
        sym_u = symbol.strip().upper() if symbol else None
        out = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            is_off = bool(raw.get("offline"))
            if source_filter == "offline" and not is_off:
                continue
            if source_filter == "live" and is_off:
                continue
            if sym_u and raw.get("symbol") != sym_u:
                continue
            sym = raw.get("symbol", "")
            aid = raw.get("alert_id", "")
            stock = self.wl.get(sym)
            alert = next((a for a in stock.alerts if a.id == aid), None) if stock else None
            row = self.rows.get(sym)
            live_p = row.tick.price if (row and row.tick and row.tick.price > 0) else None
            if live_p is None:
                ss = self.engine.state.get("symbols", {}).get(sym, {})
                live_p = _safe_dec(ss.get("last_price"))
            rec = dict(raw)
            rec["live_price"] = str(live_p) if live_p is not None else None
            rec["live_price_text"] = f"${q2(live_p):.2f}" if live_p is not None else "—"
            rec["rule_exists"] = alert is not None
            rec["alert_status"] = self.alert_status_label(sym, alert) if alert is not None else "Deleted"
            rec["can_rearm"] = self.can_rearm(sym, aid)
            out.append(rec)
        out.sort(key=lambda r: r.get("trigger_time", ""), reverse=True)
        return out

    def unacked_summary(self) -> dict:
        items = self.engine.state.get("unacked_alerts")
        if not isinstance(items, list):
            return {"total": 0, "offline": 0, "live": 0}
        off = sum(1 for r in items if isinstance(r, dict) and r.get("offline"))
        live = sum(1 for r in items if isinstance(r, dict) and not r.get("offline"))
        return {"total": off + live, "offline": off, "live": live}

    def acknowledge_alert(self, event_id: str) -> bool:
        with self._state_lock:
            items = self.engine.state.get("unacked_alerts")
            if not isinstance(items, list):
                return False
            removed_live: set[str] = set()
            removed_offline = False
            kept = []
            removed = False
            for r in items:
                if isinstance(r, dict) and r.get("event_id") == event_id:
                    removed = True
                    if r.get("offline"):
                        removed_offline = True
                    else:
                        removed_live.add(event_id)
                else:
                    kept.append(r)
            if not removed:
                return False
            self.engine.state["unacked_alerts"] = kept
        self._save_state()
        self._notify_inbox_listeners()
        self._sync_notifier_after_inbox_ack(removed_live, removed_offline)
        return True

    def acknowledge_all_alerts(self, source_filter: str = "all", symbol: Optional[str] = None) -> int:
        with self._state_lock:
            items = self.engine.state.get("unacked_alerts")
            if not isinstance(items, list):
                return 0
            sym_u = symbol.strip().upper() if symbol else None
            kept = []
            removed = 0
            removed_live: set[str] = set()
            removed_offline = False
            for r in items:
                if not isinstance(r, dict):
                    continue
                is_off = bool(r.get("offline"))
                match_src = (
                    source_filter == "all"
                    or (source_filter == "offline" and is_off)
                    or (source_filter == "live" and not is_off)
                )
                match_sym = (not sym_u) or (r.get("symbol") == sym_u)
                if match_src and match_sym:
                    removed += 1
                    if is_off:
                        removed_offline = True
                    elif r.get("event_id"):
                        removed_live.add(r["event_id"])
                else:
                    kept.append(r)
            if removed:
                self.engine.state["unacked_alerts"] = kept
        if removed:
            self._save_state()
            self._notify_inbox_listeners()
            self._sync_notifier_after_inbox_ack(removed_live, removed_offline)
        return removed

    def _sync_notifier_after_inbox_ack(self, removed_live_ids: set[str], removed_offline: bool = False) -> None:
        if self._syncing_ack or (not removed_live_ids and not removed_offline):
            return
        items = self.engine.state.get("unacked_alerts") or []
        remaining_live = {
            r.get("event_id")
            for r in items
            if isinstance(r, dict) and not r.get("offline") and r.get("event_id")
        }
        offline_items = [r for r in items if isinstance(r, dict) and r.get("offline")]
        remaining_offline_count = len(offline_items)
        rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        remaining_offline_max_prio = (
            max(
                (r.get("effective_priority") or r.get("priority") or "MEDIUM" for r in offline_items),
                key=lambda p: rank.get(p, 1),
            )
            if offline_items else None
        )
        remaining_offline_text: Optional[str] = None
        if remaining_offline_count == 1:
            o0 = offline_items[0]
            trig_px = _safe_dec(o0.get("trigger_price")) or Decimal(0)
            remaining_offline_text = (
                f"1 alert triggered while offline: {o0.get('symbol', '')} "
                f"{o0.get('condition', '')} @ ${q2(trig_px):.2f}"
            )
        elif remaining_offline_count > 1:
            o_syms = list(dict.fromkeys(r.get("symbol", "") for r in offline_items if r.get("symbol")))
            sym_l = ", ".join(o_syms[:4]) + ("..." if len(o_syms) > 4 else "")
            remaining_offline_text = f"{remaining_offline_count} alerts triggered while offline ({sym_l})"

        sync_fn = getattr(self.notifier, "sync_inbox_ack", None)
        if callable(sync_fn):
            self._syncing_ack = True
            try:
                try:
                    n_params = len(inspect.signature(sync_fn).parameters)
                except (TypeError, ValueError):
                    n_params = 4
                if n_params >= 5:
                    sig = inspect.signature(sync_fn)
                    if "removed_offline" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        sync_fn(
                            removed_live_ids,
                            remaining_live,
                            remaining_offline_count,
                            remaining_offline_max_prio,
                            remaining_offline_text,
                            removed_offline=removed_offline,
                        )
                    else:
                        sync_fn(
                            removed_live_ids,
                            remaining_live,
                            remaining_offline_count,
                            remaining_offline_max_prio,
                            remaining_offline_text,
                        )
                else:
                    sync_fn(removed_live_ids, remaining_live, remaining_offline_count, remaining_offline_max_prio)
            finally:
                self._syncing_ack = False
            return

        if not removed_live_ids:
            return
        latest = getattr(self.notifier, "_latest", None)
        pending = getattr(self.notifier, "_pending_high", None)
        batch_live: set[str] = set()
        if isinstance(latest, dict) and not latest.get("acked"):
            batch_live.update(latest.get("live_event_ids") or ())
        if isinstance(pending, dict) and not pending.get("acked"):
            batch_live.update(pending.get("live_event_ids") or ())
        if not batch_live or not (batch_live & removed_live_ids):
            return
        if batch_live & remaining_live:
            return
        ack_fn = getattr(self.notifier, "acknowledge_latest", None)
        if not callable(ack_fn):
            return
        self._syncing_ack = True
        try:
            ack_fn()
        finally:
            self._syncing_ack = False

    def acknowledge_live_events(self, event_ids: list[str]) -> int:
        if self._syncing_ack or not event_ids:
            return 0
        id_set = set(event_ids)
        with self._state_lock:
            items = self.engine.state.get("unacked_alerts")
            if not isinstance(items, list):
                return 0
            kept = []
            removed = 0
            for r in items:
                if not isinstance(r, dict):
                    continue
                if not r.get("offline") and r.get("event_id") in id_set:
                    removed += 1
                else:
                    kept.append(r)
            if removed:
                self.engine.state["unacked_alerts"] = kept
        if removed:
            self._save_state()
            self._notify_inbox_listeners()
        return removed

    def _refresh_expiration_on_rearm(self, target: Alert, now: datetime) -> None:
        if target.expiration in ("end_of_session", "end_of_next_session", "1_week", "1_month"):
            target.expires_at = compute_expires_at(target.expiration, now, self.calendar)
        elif target.expiration == "custom":
            exp_dt = _parse_iso_utc(target.expires_at)
            if exp_dt is None or _to_utc(now) >= exp_dt:
                target.expiration = "open_ended"
                target.expires_at = None

    def can_rearm(self, symbol: str, alert_id: str) -> bool:
        stock = self.wl.get(symbol)
        if stock is None:
            return False
        alert = next((a for a in stock.alerts if a.id == alert_id), None)
        if alert is None:
            return False
        return self.engine.alert_state(symbol, alert_id).get("state") in (DONE, EXPIRED)

    def _tick_for_registration(self, symbol: str) -> Optional[PriceTick]:
        row_tick = (self.rows.get(symbol) or RowState()).tick
        if row_tick is not None and row_tick.price is not None and row_tick.price > 0:
            return row_tick
        seed = self.seed_tick_for(symbol)
        if seed is not None and seed.price is not None and seed.price > 0:
            return seed
        return row_tick

    def rearm_alert(self, symbol: str, alert_id: str, now: Optional[datetime] = None) -> bool:
        stock = self.wl.get(symbol)
        if stock is None:
            return False
        alert = next((a for a in stock.alerts if a.id == alert_id), None)
        if alert is None:
            return False
        with self._state_lock:
            cur_state = self.engine.alert_state(symbol, alert_id).get("state")
            if cur_state not in (DONE, EXPIRED) and alert.enabled:
                return False
            t_now = now or self.now_fn()
            cand = copy.deepcopy(self.wl)
            cand_stock = cand.get(symbol)
            target = next(a for a in cand_stock.alerts if a.id == alert_id)
            target.enabled = True
            self._refresh_expiration_on_rearm(target, t_now)
            self._commit(cand)
            committed_stock = self.wl.get(symbol)
            committed_alert = next(a for a in committed_stock.alerts if a.id == alert_id)
            tick = self._tick_for_registration(symbol)
            sess = self.session(t_now)
            self.engine.register_alert(committed_stock, committed_alert, tick, t_now, choice="wait_cross", session=sess)
            self._clear_proximity_for(symbol, alert_id)
        self._save_state()
        self._notify_quote_listeners()
        self._notify_inbox_listeners()
        return True

    def housekeeping(self, now: datetime) -> None:
        """Call every few seconds: stale-feed alert (>3 min offline during market hours)."""
        now = _to_utc(now)
        self._check_provider_invalid_keys(now)
        session = self.session(now)
        self._check_session_transition(session, now)
        self._check_earnings_reminders(now)
        with self._state_lock:
            has_symbols = bool(self.wl.symbols)
            self.feed.note_session(
                self.polling_enabled and has_symbols and is_active_session(session, getattr(self.cfg, "extended_hours", True)),
                now,
            )
            stale_event = None
            if self.polling_enabled and has_symbols:
                r = self.feed.check(now)
                if r == "stale":
                    feed_src = getattr(self.provider, "name", None) or "feed"
                    stale_event = AlertEvent(
                        "FEED", "feed-stale", "feed_stale", "RISK", "MEDIUM", Decimal(0), now,
                        feed_src, condition="Feed offline: price data is stale",
                        note="Feed offline: price data is stale",
                    )
        if stale_event is not None:
            self.dispatch([stale_event], now=now)
        now_utc = _to_utc(now)
        with self._state_lock:
            should_save_active = (
                self.polling_enabled
                and not self._catchup_in_flight
                and self._pending_catchup_since is None
                and not self._pending_catchup_symbols
                and (self._last_active_saved_at is None or (now_utc - self._last_active_saved_at).total_seconds() >= 25)
            )
            should_flush_dirty = bool(self._state_dirty)
            if should_save_active:
                self._touch_active(now_utc)
        if should_save_active:
            self._save_state(now_utc, active_touched=True)
        elif should_flush_dirty:
            self._save_state(now_utc)
        if self.supports_live_calendar():
            needs_fn = getattr(self.calendar_service, "needs_any_refresh", None)
            if callable(needs_fn):
                try:
                    if needs_fn(self._today_et(now_utc), self._today_ist(now_utc), now=now_utc):
                        self.refresh_calendar(force=False)
                except Exception:
                    log.debug("calendar needs_any_refresh failed", exc_info=True)

    def mark_shutdown(self, now: Optional[datetime] = None, *, fast: bool = False) -> None:
        with self._state_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
            t_now = _to_utc(now or self.now_fn())
            candidates = [
                d for d in (
                    self._pending_catchup_since,
                    self._catchup_since if self._catchup_in_flight else None,
                    *self._pending_catchup_symbols.values(),
                ) if d is not None
            ]
            if candidates:
                preserve = min(candidates)
                self._set_pending_catchup_since(preserve)
                self._touch_active(preserve, force=True)
            else:
                self._set_pending_catchup_since(None)
                self._touch_active(t_now)
        self._save_state(t_now, active_touched=True, fast=fast)
        try:
            self.calendar_service.close()
        except Exception:
            pass

    def on_wake(self, now: datetime) -> None:
        """Wake, unlock or remote-desktop reconnect: poll immediately and run async offline catch-up."""
        now = _to_utc(now)
        with self._state_lock:
            prev_active = self._pending_catchup_since or _parse_iso_utc(self.engine.state.get("last_active_at"))
            self._last_session = self.session(now)
            self._catchup_retry_after = None
            self._catchup_fail_count = 0
            self.feed.reset_clock(now)
        self.poll_now()
        self.start_offline_catchup(now, since=prev_active)

    def start_offline_catchup(self, now: Optional[datetime] = None, since: Optional[datetime] = None) -> bool:
        """Fetch missed 1m OHLC bars since `last_active_at` on background thread and evaluate alerts."""
        with self._state_lock:
            if not self.polling_enabled:
                return False
            t_now = now or self.now_fn()
            now_utc = _to_utc(t_now)
            if self._catchup_in_flight:
                if since is not None:
                    s_utc = _to_utc(since)
                    self._queued_wake_since = s_utc if self._queued_wake_since is None else min(self._queued_wake_since, s_utc)
                elif self._queued_wake_since is None:
                    self._queued_wake_since = self._catchup_since or now_utc
                return False
            pending_sym_map = dict(self._pending_catchup_symbols)
            retry_only_syms = bool(pending_sym_map) and (since is None) and (self._pending_catchup_since is None)
            if since is None:
                if self._pending_catchup_since is not None:
                    since = self._pending_catchup_since
                elif pending_sym_map:
                    since = min(pending_sym_map.values())
                else:
                    since = self._startup_last_active_at
                    self._startup_last_active_at = None
            elif pending_sym_map:
                since = min(_to_utc(since), min(pending_sym_map.values()))
            if since is None:
                since = _parse_iso_utc(self.engine.state.get("last_active_at"))
            if since is None:
                self._set_pending_catchup_since(None)
                self._touch_active(now_utc)
                self._save_state()
                return False
            since = _to_utc(since)
            if (now_utc - since).total_seconds() <= 60:
                self._set_pending_catchup_since(None)
                self._pending_catchup_symbols.clear()
                self._pre_catchup_prev_prices.clear()
                self._first_post_wake_live_ts.clear()
                self._catchup_eligible_alerts.clear()
                self._touch_active(now_utc)
                self._save_state()
                return False
            oldest = now_utc - timedelta(days=6)
            if since < oldest:
                since = oldest
            active_syms = [
                s.symbol
                for s in self.wl.symbols
                if any(
                    a.enabled and self.engine.alert_state(s.symbol, a.id).get("state") not in (DONE, EXPIRED)
                    for a in s.alerts
                )
            ]
            if retry_only_syms:
                target_syms = [s for s in active_syms if s in pending_sym_map]
                if not target_syms:
                    self._pending_catchup_symbols.clear()
                    self._pre_catchup_prev_prices.clear()
                    self._first_post_wake_live_ts.clear()
                    self._catchup_eligible_alerts.clear()
                    self._catchup_fail_count = 0
                    self._catchup_retry_after = None
                    self._touch_active(now_utc)
                    self._save_state(now_utc)
                    return False
            else:
                target_syms = active_syms
            fetch_fn = getattr(self.provider, "fetch_intraday_bars", None)
            if not target_syms or not callable(fetch_fn):
                self._set_pending_catchup_since(None)
                self._pending_catchup_symbols.clear()
                self._pre_catchup_prev_prices.clear()
                self._first_post_wake_live_ts.clear()
                self._catchup_eligible_alerts.clear()
                self._touch_active(now_utc)
                self._save_state()
                return False

            self._set_pending_catchup_since(None)
            self._catchup_in_flight = True
            self._catchup_since = since
            self._snapshot_pre_catchup_prev_prices()
            target_set_init = set(target_syms)
            run_eligible: dict[str, set[str]] = {}
            for s in self.wl.symbols:
                if s.symbol not in target_set_init:
                    continue
                cur_ids = {
                    a.id for a in s.alerts
                    if a.enabled and self.engine.alert_state(s.symbol, a.id).get("state") not in (DONE, EXPIRED)
                }
                prev_ids = self._catchup_eligible_alerts.get(s.symbol)
                allowed = (cur_ids & prev_ids) if prev_ids is not None else cur_ids
                self._catchup_eligible_alerts[s.symbol] = allowed
                run_eligible[s.symbol] = set(allowed)

        def work():
            return fetch_fn(target_syms, since, now_utc)

        def on_done(bars_by_sym, exc):
            with self._state_lock:
                done_now = _to_utc(self.now_fn())
                if done_now < now_utc:
                    done_now = now_utc
                in_flight_since = self._catchup_since
                self._catchup_in_flight = False
                self._catchup_since = None
                self._last_catchup_at = done_now
                buffered = list(self._buffered_ticks)
                self._buffered_ticks.clear()
                buffered.sort(key=lambda item: _to_utc(item[1]))
                covered_until = max([now_utc] + [_to_utc(ts) for _, ts in buffered])
                live_syms = {s.symbol for s in self.wl.symbols}
                for cache in (
                    self._pending_catchup_symbols,
                    self._pre_catchup_prev_prices,
                    self._first_post_wake_live_ts,
                    self._catchup_eligible_alerts,
                ):
                    for dead in [k for k in cache if k not in live_syms]:
                        cache.pop(dead, None)
                if exc is not None:
                    log.warning("offline catch-up failed: %s", exc)
                    self._catchup_fail_count += 1
                    backoff_s = min(300, 15 * (2 ** (self._catchup_fail_count - 1)))
                    self._catchup_retry_after = done_now + timedelta(seconds=backoff_s)
                    queued_err = self._queued_wake_since
                    self._queued_wake_since = None
                    if retry_only_syms and queued_err is None:
                        for sym in target_syms:
                            if sym not in live_syms:
                                continue
                            prev_s = self._pending_catchup_symbols.get(sym)
                            self._pending_catchup_symbols[sym] = since if prev_s is None else min(prev_s, since)
                    else:
                        cands = [since]
                        if self._pending_catchup_since is not None:
                            cands.append(self._pending_catchup_since)
                        if queued_err is not None:
                            cands.append(queued_err)
                        self._set_pending_catchup_since(min(cands))
                    self._save_state()
                    if buffered:
                        self._replaying_buffer = True
            if exc is not None:
                if buffered:
                    n_buf = len(buffered)
                    try:
                        for idx, (b_ticks, b_now) in enumerate(buffered):
                            self._skip_proximity_replay = (idx < n_buf - 1)
                            self._process_ticks_now(b_ticks, b_now)
                    finally:
                        with self._state_lock:
                            self._skip_proximity_replay = False
                            self._replaying_buffer = False
                return
            with self._state_lock:
                self._set_pending_catchup_since(None)
                failed_fn = getattr(self.provider, "get_last_intraday_failed_symbols", None)
                failed_syms = set(failed_fn()) if callable(failed_fn) else set()
                target_set = set(target_syms)
                succeeded_syms = (target_set - failed_syms) & live_syms
                for sym in target_set:
                    if sym in failed_syms and sym in live_syms:
                        prev_s = self._pending_catchup_symbols.get(sym)
                        self._pending_catchup_symbols[sym] = since if prev_s is None else min(prev_s, since)
                    else:
                        self._pending_catchup_symbols.pop(sym, None)
                        self._catchup_eligible_alerts.pop(sym, None)
                if self._pending_catchup_symbols:
                    self._catchup_fail_count += 1
                    backoff_s = min(300, 15 * (2 ** (self._catchup_fail_count - 1)))
                    self._catchup_retry_after = done_now + timedelta(seconds=backoff_s)
                else:
                    self._catchup_fail_count = 0
                    self._catchup_retry_after = None

                filtered_bars: dict = {}
                if bars_by_sym:
                    earliest_buf = _to_utc(buffered[0][1]) if buffered else None
                    for sym, sym_bars in bars_by_sym.items():
                        cutoff_cands: list[datetime] = []
                        if earliest_buf is not None:
                            cutoff_cands.append(earliest_buf)
                        pw_ts = self._first_post_wake_live_ts.get(sym)
                        if pw_ts is not None:
                            cutoff_cands.append(_to_utc(pw_ts))
                        if cutoff_cands:
                            cutoff = min(cutoff_cands)
                            sym_bars = [b for b in sym_bars if _to_utc(b.time) < cutoff]
                        if sym_bars:
                            filtered_bars[sym] = sym_bars

                # Preserve newer live engine state for symbols that already processed live ticks
                # during backoff, and restore pre-catch-up prev_price ONLY for symbols with bars.
                saved_live_post_wake: dict[str, tuple] = {}
                syms_with_bars: set[str] = set()
                for sym in succeeded_syms:
                    has_bars = bool(filtered_bars.get(sym))
                    if sym in self._first_post_wake_live_ts:
                        rt = self.engine.runtime(sym)
                        ss = self.engine.sym_state(sym)
                        saved_live_post_wake[sym] = (
                            rt.prev_price,
                            dict(rt.prev_price_by_scope),
                            rt.filter.last_trusted,
                            ss.get("last_price"),
                            copy.deepcopy(ss.get("last_price_by_scope")),
                        )
                    if has_bars:
                        syms_with_bars.add(sym)
                    else:
                        self._pre_catchup_prev_prices.pop(sym, None)
                self._restore_pre_catchup_prev_prices(syms_with_bars)

                offline_summary_payload = None
                if filtered_bars:
                    _, offline_summary_payload = self._apply_offline_catchup(
                        filtered_bars, done_now, eligible_alerts=run_eligible, defer_notify=True
                    )

                for sym, (lp_rt, lp_scope, lt, lp_ss, lp_ss_scope) in saved_live_post_wake.items():
                    rt = self.engine.runtime(sym)
                    ss = self.engine.sym_state(sym)
                    rt.prev_price = lp_rt
                    rt.prev_price_by_scope = dict(lp_scope)
                    rt.filter.last_trusted = lt
                    if lp_ss is not None:
                        ss["last_price"] = lp_ss
                    if lp_ss_scope is not None:
                        ss["last_price_by_scope"] = lp_ss_scope
                for sym in succeeded_syms:
                    self._first_post_wake_live_ts.pop(sym, None)

                if not self._pending_catchup_symbols and self._pending_catchup_since is None:
                    self._first_post_wake_live_ts.clear()
                    self._catchup_eligible_alerts.clear()
                    self._pre_catchup_prev_prices.clear()

                if buffered:
                    self._replaying_buffer = True
            if buffered:
                n_buf = len(buffered)
                try:
                    for idx, (b_ticks, b_now) in enumerate(buffered):
                        self._skip_proximity_replay = (idx < n_buf - 1)
                        self._process_ticks_now(b_ticks, b_now)
                finally:
                    with self._state_lock:
                        self._skip_proximity_replay = False
                        self._replaying_buffer = False
            with self._state_lock:
                if not self._pending_catchup_symbols:
                    self._touch_active(covered_until)
                self._save_state(done_now)
                queued = self._queued_wake_since
                self._queued_wake_since = None
                if queued is not None and in_flight_since is not None and queued < in_flight_since:
                    self.start_offline_catchup(self.now_fn(), since=queued)
                elif queued is not None and (_to_utc(self.now_fn()) - now_utc).total_seconds() > 60:
                    self.start_offline_catchup(self.now_fn(), since=now_utc)
            if offline_summary_payload is not None:
                self._emit_offline_summary(*offline_summary_payload)

        self.run_call(work, on_done)
        return True

    def _emit_offline_summary(self, summary_ev: AlertEvent, now: datetime) -> None:
        self._notify_inbox_listeners()
        self._notify_quote_listeners()
        try:
            note = Notification([summary_ev])
            if getattr(self.notifier, "NOTIFY_SUPPORTS_NOW", False):
                self.notifier.notify(note, now=now)
            else:
                self.notifier.notify(note)
        except Exception:
            log.exception("offline summary notification failed")

    def _apply_offline_catchup(
        self,
        bars_by_sym: dict,
        now: datetime,
        *,
        eligible_alerts: Optional[dict[str, set[str]]] = None,
        defer_notify: bool = False,
    ):
        offline_events: list[AlertEvent] = []
        for stock in list(self.wl.symbols):
            bars = bars_by_sym.get(stock.symbol) or []
            if not bars:
                continue
            eval_stock = stock
            if eligible_alerts is not None:
                allowed = eligible_alerts.get(stock.symbol)
                if allowed is None:
                    continue
                eval_stock = replace(stock, alerts=[a for a in stock.alerts if a.id in allowed])
                if not eval_stock.alerts:
                    continue
            offline_events.extend(self.engine.evaluate_offline_bars(eval_stock, bars, self.calendar, now))
        offline_events = sort_by_priority(offline_events)
        if not offline_events:
            return ([], None) if defer_notify else []
        for ev in offline_events:
            self._proximity_notified.discard((ev.symbol, ev.alert_id))
            try:
                self.store.log_alert(ev)
            except OSError:
                log.exception("could not write offline alert log")
            self._record_unacked_event(ev)
        self._sync_proximity_state()
        self._save_state(now)

        syms = list(dict.fromkeys(ev.symbol for ev in offline_events))
        if len(offline_events) == 1:
            e0 = offline_events[0]
            summary_msg = f"1 alert triggered while offline: {e0.symbol} {e0.condition} @ ${q2(e0.price):.2f}"
        else:
            sym_list = ", ".join(syms[:4]) + ("..." if len(syms) > 4 else "")
            summary_msg = f"{len(offline_events)} alerts triggered while offline ({sym_list})"
        top_ev = offline_events[0]
        summary_ev = AlertEvent(
            symbol=top_ev.symbol if len(syms) == 1 else "OFFLINE",
            alert_id="offline-summary",
            kind="offline_summary",
            label=top_ev.label,
            priority=top_ev.priority,
            price=top_ev.price,
            time=now,
            source="yahoo_1m",
            category=top_ev.category,
            condition=summary_msg,
            message=summary_msg,
            note=f"{len(offline_events)} offline alert(s)",
            notification=top_ev.notification or resolve_notification_spec(top_ev.priority),
            event_id=uuid4().hex[:12],
            offline=False,
        )
        if defer_notify:
            return offline_events, (summary_ev, now)
        self._emit_offline_summary(summary_ev, now)
        return offline_events

    # ---- watchlist edits (save first; memory changes only if the save worked) --------------------
    def _commit(self, cand: Watchlist) -> None:
        with self._state_lock:
            self.store.save_watchlist(cand, self.cfg)    # validates, then writes atomically; raises on failure
            self.wl = cand

    def stock(self, symbol: str) -> Optional[StockConfig]:
        with self._state_lock:
            return self.wl.get(symbol)

    def supports_remote_symbol_search(self) -> bool:
        """True when the active quote provider supports live remote ticker/company search."""
        return callable(getattr(self.provider, "search_symbols", None))

    def search_symbols_local(self, query: str, limit: int = 7) -> list[SymbolSuggestion]:
        """Instant 0ms local search across curated US stocks/ETFs plus mock/demo provider symbols."""
        extra: list[tuple[str, str, str]] = []
        for attr in ("paths", "specs"):
            mapping = getattr(self.provider, attr, None)
            if isinstance(mapping, dict):
                for raw_sym in mapping:
                    s = str(raw_sym or "").strip().upper()
                    if s:
                        extra.append((s, "", ""))
        return search_local(query, limit=limit, extra_entries=extra)

    def search_symbols(self, query: str, callback: Callable, limit: int = 7) -> None:
        """Search US stocks/ETFs by ticker or company name. callback(suggestions, exception)."""
        q = str(query or "").strip()
        if not q:
            callback([], None)
            return
        local_items = self.search_symbols_local(q, limit=limit)
        if not self.supports_remote_symbol_search():
            callback(local_items, None)
            return
        search_fn = getattr(self.provider, "search_symbols")

        def work():
            remote_items = list(search_fn(q, limit=max(limit, 8)) or [])
            return merge_suggestions(q, local_items, remote_items, limit=limit)

        self.run_call(work, callback)

    def check_symbol(self, symbol: str, callback: Callable) -> None:
        """Validate a ticker with the provider on the worker thread. callback(tick, exception)."""
        symbol = symbol.strip().upper()
        if self.stock(symbol):
            callback(None, ValidationError(f"{symbol} is already in the watchlist."))
            return

        sess = self.session(self.now_fn())

        def work():
            probe_fn = getattr(self.provider, "probe_symbol", None)
            if callable(probe_fn):
                tick = probe_fn(symbol, session=sess.value)
                if tick is None or tick.price <= 0:
                    raise ValidationError(f"No price data for {symbol}. Check the ticker.")
                return tick
            setattr(self.provider, "current_session", sess.value)
            ticks = self.provider.fetch_quotes([symbol])
            if not ticks or ticks[0].price <= 0:
                raise ValidationError(f"No price data for {symbol}. Check the ticker.")
            return ticks[0]
        self.run_call(work, callback)

    def add_stock(self, stock: StockConfig) -> None:
        with self._state_lock:
            if self.wl.get(stock.symbol):
                raise ValidationError(f"{stock.symbol} is already in the watchlist.")
            new = copy.deepcopy(stock)
            cand = copy.deepcopy(self.wl)
            cand.symbols.append(new)
            self._commit(cand)
            self.engine.remove_stock(stock.symbol)       # new stock: its first reading only sets state
        self._notify_quote_listeners()
        if callable(self.on_symbols_changed):
            try:
                self.on_symbols_changed()
            except Exception:
                log.exception("on_symbols_changed failed")
        self._check_earnings_reminders()
        self.poll_now()

    def update_stock(self, new: StockConfig, choices: Optional[dict] = None) -> None:
        events = []
        with self._state_lock:
            old = self.wl.get(new.symbol)
            if old is None:
                raise ValidationError(f"{new.symbol} is not in the watchlist.")
            new = copy.deepcopy(new)
            for a in new.alerts:
                if a.condition_mode == "pct" and a.operator not in MOVING_OPERATORS:
                    if a.pct_base == "buy_price" and (new.trade is None or new.trade.buy_price is None or new.trade.buy_price <= 0):
                        raise ValidationError(f"{new.symbol}/{a.id}: '% vs Buy Price' requires a Buy Price above 0 on this stock.")
                    if a.pct_base == "sell_price" and (new.trade is None or new.trade.sell_price is None or new.trade.sell_price <= 0):
                        raise ValidationError(f"{new.symbol}/{a.id}: '% vs Sell Price' requires a Sell Price above 0 on this stock.")
            cand = copy.deepcopy(self.wl)
            cand.symbols = [new if s.symbol == new.symbol else s for s in cand.symbols]
            self._commit(cand)
            stock = self.wl.get(new.symbol)
            old_alerts = {a.id: a for a in old.alerts}
            for aid in set(old_alerts) - {a.id for a in stock.alerts}:
                self.engine.remove_alert(stock.symbol, aid)
            tick = (self.rows.get(stock.symbol) or RowState()).tick
            now = self.now_fn()
            sess = self.session(now)
            trade_or_cat_changed = (old.trade != stock.trade) or (old.category != stock.category)
            for a in stock.alerts:
                unchanged = old_alerts.get(a.id) == a
                if unchanged:
                    cur_state = self.engine.alert_state(stock.symbol, a.id).get("state")
                    pct_base_changed = (
                        trade_or_cat_changed
                        and a.condition_mode == "pct"
                        and a.operator not in MOVING_OPERATORS
                        and a.pct_base not in ("prev_close", "custom")
                        and cur_state not in (DONE, EXPIRED)
                        and resolve_pct_base(old, a.pct_base, None, a.ref_price)[0]
                            != resolve_pct_base(stock, a.pct_base, None, a.ref_price)[0]
                    )
                    if not pct_base_changed:
                        continue                              # unchanged: keep its state
                choice = (choices or {}).get(a.id) or "wait_cross"
                events += self.engine.register_alert(stock, a, tick, now, choice, session=sess)
            if trade_or_cat_changed or old.alerts != stock.alerts:
                self._clear_proximity_for(stock.symbol)
        self.dispatch(events, now=now)
        self._save_state()
        self._notify_quote_listeners()
        self._notify_inbox_listeners()

    def save_stock_and_alert(self, stock_cfg: StockConfig, alert: Alert, choice: Optional[str] = None) -> None:
        """Atomically save stock edits and one alert update together in a single commit (M31)."""
        with self._state_lock:
            old = self.wl.get(stock_cfg.symbol)
            if old is None:
                raise ValidationError(f"{stock_cfg.symbol} is not in the watchlist.")
            new_stock = copy.deepcopy(stock_cfg)
            saved = copy.deepcopy(alert)
            if saved.expiration == "open_ended":
                saved.expires_at = None
            replaced = False
            for i, existing in enumerate(new_stock.alerts):
                if existing.id == saved.id:
                    new_stock.alerts[i] = saved
                    replaced = True
                    break
            if not replaced:
                new_stock.alerts.append(saved)
            for a in new_stock.alerts:
                if a.condition_mode == "pct" and a.operator not in MOVING_OPERATORS:
                    if a.pct_base == "buy_price" and (new_stock.trade is None or new_stock.trade.buy_price is None or new_stock.trade.buy_price <= 0):
                        raise ValidationError(f"{new_stock.symbol}/{a.id}: '% vs Buy Price' requires a Buy Price above 0 on this stock.")
                    if a.pct_base == "sell_price" and (new_stock.trade is None or new_stock.trade.sell_price is None or new_stock.trade.sell_price <= 0):
                        raise ValidationError(f"{new_stock.symbol}/{a.id}: '% vs Sell Price' requires a Sell Price above 0 on this stock.")
            tick = (self.rows.get(new_stock.symbol) or RowState()).tick
            now = self.now_fn()
            sess = self.session(now)
            exp_dt = None if saved.expiration == "open_ended" else _parse_iso_utc(saved.expires_at)
            eff_pc = (
                self.engine.effective_prev_close(new_stock.symbol, tick.prev_close, now)
                if (tick is not None and hasattr(self.engine, "effective_prev_close"))
                else (tick.prev_close if tick is not None else None)
            )
            if (
                saved.enabled
                and (exp_dt is None or _to_utc(now) < exp_dt)
                and tick is not None
                and tick.price > 0
                and self.engine.would_fire_now(new_stock, saved, tick.price, eff_pc)
                and choice not in ("fire_now", "wait_cross")
            ):
                raise ValueError("This condition is already met: choose Fire now or Wait for next cross.")
            cand = copy.deepcopy(self.wl)
            cand.symbols = [new_stock if s.symbol == new_stock.symbol else s for s in cand.symbols]
            self._commit(cand)
            committed_stock = self.wl.get(new_stock.symbol)
            old_alerts = {a.id: a for a in old.alerts}
            for aid in set(old_alerts) - {a.id for a in committed_stock.alerts}:
                self.engine.remove_alert(committed_stock.symbol, aid)
            events = []
            trade_or_cat_changed = (old.trade != committed_stock.trade) or (old.category != committed_stock.category)
            for a in committed_stock.alerts:
                if a.id == saved.id:
                    events += self.engine.register_alert(committed_stock, a, tick, now, choice, session=sess)
                    continue
                if old_alerts.get(a.id) == a:
                    cur_state = self.engine.alert_state(committed_stock.symbol, a.id).get("state")
                    pct_base_changed = (
                        trade_or_cat_changed
                        and a.condition_mode == "pct"
                        and a.operator not in MOVING_OPERATORS
                        and a.pct_base not in ("prev_close", "custom")
                        and cur_state not in (DONE, EXPIRED)
                        and resolve_pct_base(old, a.pct_base, None, a.ref_price)[0]
                            != resolve_pct_base(committed_stock, a.pct_base, None, a.ref_price)[0]
                    )
                    if not pct_base_changed:
                        continue
                events += self.engine.register_alert(committed_stock, a, tick, now, "wait_cross", session=sess)
            self._clear_proximity_for(committed_stock.symbol, None if trade_or_cat_changed else saved.id)
        self.dispatch(events, now=now)
        self._save_state()
        self._notify_quote_listeners()
        self._notify_inbox_listeners()

    def save_alert(self, symbol: str, alert: Alert, choice: Optional[str] = None) -> None:
        """Immediately add or update a single alert on `symbol` and persist atomically."""
        with self._state_lock:
            old = self.wl.get(symbol)
            if old is None:
                raise ValidationError(f"{symbol} is not in the watchlist.")
            cand = copy.deepcopy(self.wl)
            stock = cand.get(symbol)
            saved = copy.deepcopy(alert)
            if saved.expiration == "open_ended":
                saved.expires_at = None
            if saved.condition_mode == "pct" and saved.operator not in MOVING_OPERATORS:
                if saved.pct_base == "buy_price" and (stock.trade is None or stock.trade.buy_price is None or stock.trade.buy_price <= 0):
                    raise ValidationError(f"{symbol}/{saved.id}: '% vs Buy Price' requires a Buy Price above 0 on this stock.")
                if saved.pct_base == "sell_price" and (stock.trade is None or stock.trade.sell_price is None or stock.trade.sell_price <= 0):
                    raise ValidationError(f"{symbol}/{saved.id}: '% vs Sell Price' requires a Sell Price above 0 on this stock.")
            replaced = False
            for i, existing in enumerate(stock.alerts):
                if existing.id == saved.id:
                    stock.alerts[i] = saved
                    replaced = True
                    break
            if not replaced:
                stock.alerts.append(saved)
            tick = (self.rows.get(symbol) or RowState()).tick
            now = self.now_fn()
            sess = self.session(now)
            exp_dt = None if saved.expiration == "open_ended" else _parse_iso_utc(saved.expires_at)
            eff_pc = (
                self.engine.effective_prev_close(symbol, tick.prev_close, now)
                if (tick is not None and hasattr(self.engine, "effective_prev_close"))
                else (tick.prev_close if tick is not None else None)
            )
            if (
                saved.enabled
                and (exp_dt is None or _to_utc(now) < exp_dt)
                and tick is not None
                and tick.price > 0
                and self.engine.would_fire_now(stock, saved, tick.price, eff_pc)
                and choice not in ("fire_now", "wait_cross")
            ):
                raise ValueError("This condition is already met: choose Fire now or Wait for next cross.")
            self._commit(cand)
            committed_stock = self.wl.get(symbol)
            committed_alert = next(a for a in committed_stock.alerts if a.id == saved.id)
            events = self.engine.register_alert(committed_stock, committed_alert, tick, now, choice, session=sess)
            self._clear_proximity_for(symbol, saved.id)
        self.dispatch(events, now=now)
        self._save_state()
        self._notify_quote_listeners()
        self._notify_inbox_listeners()

    def delete_alert(self, symbol: str, alert_id: str) -> None:
        """Immediately remove an alert from `symbol` and persist atomically."""
        with self._state_lock:
            if self.wl.get(symbol) is None:
                raise ValidationError(f"{symbol} is not in the watchlist.")
            cand = copy.deepcopy(self.wl)
            stock = cand.get(symbol)
            stock.alerts = [a for a in stock.alerts if a.id != alert_id]
            self._commit(cand)
            self.engine.remove_alert(symbol, alert_id)
            self._clear_proximity_for(symbol, alert_id)
        self._save_state()
        self._notify_quote_listeners()
        self._notify_inbox_listeners()

    def toggle_alert(self, symbol: str, alert_id: str, enabled: bool) -> None:
        """Immediately enable/disable an alert (re-arming DONE/EXPIRED alerts) and persist."""
        with self._state_lock:
            if self.wl.get(symbol) is None:
                raise ValidationError(f"{symbol} is not in the watchlist.")
            cand = copy.deepcopy(self.wl)
            stock = cand.get(symbol)
            target = next((a for a in stock.alerts if a.id == alert_id), None)
            if target is None:
                raise ValidationError(f"{symbol}/{alert_id}: alert not found.")
            target.enabled = bool(enabled)
            now = self.now_fn()
            cur_state = self.engine.alert_state(symbol, alert_id).get("state")
            exp_dt = None if target.expiration == "open_ended" else _parse_iso_utc(target.expires_at)
            if target.enabled and (cur_state in (DONE, EXPIRED) or (exp_dt is not None and _to_utc(now) >= exp_dt)):
                self._refresh_expiration_on_rearm(target, now)
            self._commit(cand)
            committed_stock = self.wl.get(symbol)
            committed_alert = next(a for a in committed_stock.alerts if a.id == alert_id)
            tick = self._tick_for_registration(symbol)
            sess = self.session(now)
            self.engine.register_alert(committed_stock, committed_alert, tick, now, choice="wait_cross", session=sess)
            self._clear_proximity_for(symbol, alert_id)
        self._save_state()
        self._notify_quote_listeners()
        self._notify_inbox_listeners()

    def alert_status_label(self, symbol: str, alert: Alert) -> str:
        if not alert.enabled:
            return "Paused"
        st = self.engine.alert_state(symbol, alert.id).get("state", ARMED)
        return {
            ARMED: "Active",
            WAIT_CROSS: "Waiting",
            DISARMED: "Re-arming",
            COOLDOWN: "Cooldown",
            DONE: "Triggered",
            EXPIRED: "Expired",
            DISABLED: "Paused",
        }.get(st, "Active")

    def remove_stock(self, symbol: str) -> None:
        sym_u = str(symbol or "").strip().upper()
        with self._state_lock:
            cand = copy.deepcopy(self.wl)
            cand.symbols = [s for s in cand.symbols if s.symbol != symbol]
            self._commit(cand)
            self.engine.remove_stock(symbol)             # delete its entries in state.json too
            last_reg = self.engine.state.get("last_regular")
            if isinstance(last_reg, dict):
                last_reg.pop(symbol, None)
            self.rows.pop(symbol, None)
            self._pending_catchup_symbols.pop(symbol, None)
            self._pre_catchup_prev_prices.pop(symbol, None)
            self._first_post_wake_live_ts.pop(symbol, None)
            self._catchup_eligible_alerts.pop(symbol, None)
            self._clear_proximity_for(symbol)
            # H19: prune deleted symbol from persisted main/mini filter lists so
            # empty_by_deletion privacy survives even when HUD/Mini are closed.
            for fkey in ("main_filter", "mini_tracker"):
                fst = self.engine.state.get(fkey)
                if isinstance(fst, dict) and isinstance(fst.get("selected_symbols"), list):
                    norm_prev = [
                        str(s).strip().upper()
                        for s in fst["selected_symbols"]
                        if isinstance(s, str) and str(s).strip()
                    ]
                    if sym_u in norm_prev:
                        kept = [s for s in norm_prev if s != sym_u]
                        fst["selected_symbols"] = kept
                        if not kept:
                            fst["empty_by_deletion"] = True
            active_syms = {s.symbol for s in self.wl.symbols}
        self._save_state()
        prune_fn = getattr(self.provider, "prune_caches", None)
        if callable(prune_fn):
            try:
                prune_fn(active_symbols=active_syms)
            except Exception:
                log.debug("prune_caches failed", exc_info=True)
        self._notify_quote_listeners()
        self._notify_inbox_listeners()
        if callable(self.on_symbols_changed):
            try:
                self.on_symbols_changed()
            except Exception:
                log.exception("on_symbols_changed failed")

    def reorder_symbols(self, new_order: list[str]) -> bool:
        """Persist a custom watchlist order without altering subscribed WS symbols."""
        with self._state_lock:
            cur = [s.symbol for s in self.wl.symbols]
            target = [str(sym).strip().upper() for sym in new_order]
            if len(target) != len(cur) or set(target) != set(cur):
                raise ValidationError("Reorder list must match current watchlist symbols.")
            if target == cur:
                return False
            by_sym = {s.symbol: s for s in self.wl.symbols}
            cand = copy.deepcopy(self.wl)
            cand.symbols = [copy.deepcopy(by_sym[sym]) for sym in target]
            self._commit(cand)
        self._notify_quote_listeners()
        return True

    def move_stock(self, symbol: str, new_index: int) -> bool:
        """Move `symbol` to `new_index` in the watchlist."""
        sym = str(symbol or "").strip().upper()
        cur = [s.symbol for s in self.wl.symbols]
        if sym not in cur:
            raise ValidationError(f"{sym} is not in the watchlist.")
        dst = max(0, min(len(cur) - 1, int(new_index)))
        order = [s for s in cur if s != sym]
        order.insert(dst, sym)
        return self.reorder_symbols(order)

    def _save_state(self, now: Optional[datetime] = None, *, active_touched: bool = False, fast: bool = False) -> None:
        with self._state_lock:
            snapshot = copy.deepcopy(self.engine.state)
        try:
            if fast:
                self.store.save_state(snapshot, fast=True)
            else:
                self.store.save_state(snapshot)
        except (OSError, ValueError, TypeError):
            with self._state_lock:
                self._state_dirty = True
            log.exception("could not save state.json")
        else:
            t_now = _to_utc(now) if now is not None else _to_utc(self.now_fn())
            with self._state_lock:
                self._last_state_saved_at = t_now
                self._state_dirty = False
                if active_touched:
                    self._last_active_saved_at = t_now

    def get_mini_tracker_state(self) -> dict:
        with self._state_lock:
            raw = self.engine.state.get("mini_tracker")
            if isinstance(raw, dict):
                raw.pop("pinned", None)
                out = dict(raw)
                out.update(self._normalize_filter_state(out))
                return out
            return {}

    def set_mini_tracker_state(self, patch: dict) -> None:
        with self._state_lock:
            st = self.engine.state.get("mini_tracker")
            if not isinstance(st, dict):
                st = {}
                self.engine.state["mini_tracker"] = st
            if isinstance(patch, dict):
                if ("category_filter" in patch or "selected_symbols" in patch) and "empty_by_deletion" not in patch:
                    st["empty_by_deletion"] = False
                st.update(patch)
            st.pop("pinned", None)
            st.update(self._normalize_filter_state(st))
        self._save_state()

    @staticmethod
    def _normalize_filter_state(raw: object) -> dict:
        data = raw if isinstance(raw, dict) else {}
        cat = str(data.get("category_filter", DEFAULT_MAIN_FILTER["category_filter"])).strip().upper()
        if cat not in VALID_FILTER_CATEGORIES:
            cat = "ALL"
        raw_syms = data.get("selected_symbols")
        sel: list[str] = []
        if isinstance(raw_syms, (list, tuple)):
            seen: set[str] = set()
            for item in raw_syms:
                if not isinstance(item, str):
                    continue
                sym = item.strip().upper()
                if sym and sym not in seen:
                    seen.add(sym)
                    sel.append(sym)
        ebd = False if sel else (data.get("empty_by_deletion") is True)
        return {"category_filter": cat, "selected_symbols": sel, "empty_by_deletion": ebd}

    def get_main_filter_state(self) -> dict:
        return self._normalize_filter_state(self.engine.state.get("main_filter"))

    def set_main_filter_state(self, patch: dict) -> dict:
        with self._state_lock:
            cur = self._normalize_filter_state(self.engine.state.get("main_filter"))
            if isinstance(patch, dict):
                if ("category_filter" in patch or "selected_symbols" in patch) and "empty_by_deletion" not in patch:
                    cur["empty_by_deletion"] = False
                cur.update(patch)
            clean = self._normalize_filter_state(cur)
            self.engine.state["main_filter"] = dict(clean)
        self._save_state()
        return clean

    def get_widget_position(self) -> Optional[tuple[int, int]]:
        with self._state_lock:
            raw = self.engine.state.get("widget_position")
            if not isinstance(raw, dict):
                return None
            px, py = raw.get("pos_x"), raw.get("pos_y")
        if px is None or py is None or isinstance(px, bool) or isinstance(py, bool):
            return None
        try:
            return int(px), int(py)
        except (TypeError, ValueError):
            return None

    def set_widget_position(self, pos_x: int, pos_y: int) -> tuple[int, int]:
        px, py = int(pos_x), int(pos_y)
        with self._state_lock:
            self.engine.state["widget_position"] = {"pos_x": px, "pos_y": py}
        self._save_state()
        return px, py

    def reset_widget_position(self) -> None:
        changed = False
        with self._state_lock:
            if "widget_position" in self.engine.state:
                self.engine.state.pop("widget_position", None)
                changed = True
        if changed:
            self._save_state()
        cur_look = dict(getattr(self.cfg, "look", None) or {})
        if cur_look.get("pos_x") is not None or cur_look.get("pos_y") is not None:
            self.update_config(look={"pos_x": None, "pos_y": None})

    def add_quote_listener(self, fn: Callable) -> None:
        if fn not in self._quote_listeners:
            self._quote_listeners.append(fn)

    def remove_quote_listener(self, fn: Callable) -> None:
        if fn in self._quote_listeners:
            self._quote_listeners.remove(fn)

    def symbols(self) -> list:
        with self._state_lock:
            return [s.symbol for s in self.wl.symbols]

    def get_ws_streaming_enabled(self) -> bool:
        val = self.engine.state.get("ws_streaming")
        if isinstance(val, bool):
            return val
        return True

    def set_ws_streaming_enabled(self, enabled: bool) -> bool:
        on = bool(enabled)
        with self._state_lock:
            self.engine.state["ws_streaming"] = on
        self._save_state()
        cb = self.on_ws_setting_changed
        if callable(cb):
            try:
                cb(on)
            except Exception:
                log.exception("on_ws_setting_changed failed")
        return on

    def get_ws_status(self) -> dict:
        ws = self.ws_stream
        if ws is not None and callable(getattr(ws, "status", None)):
            try:
                return dict(ws.status())
            except Exception:
                pass
        return {
            "available": False,
            "enabled": self.get_ws_streaming_enabled(),
            "connected": False,
            "streaming_live": False,
            "subscribed": 0,
            "active_key_num": None,
        }

    def is_ws_streaming_live(self) -> bool:
        return bool(self.get_ws_status().get("streaming_live", False))

    def seed_tick_for(self, symbol: str) -> Optional[PriceTick]:
        with self._state_lock:
            sym = str(symbol).strip().upper()
            today_et = _to_utc(self.now_fn()).astimezone(ET).strftime("%Y-%m-%d")
            ss = (self.engine.state.get("symbols") or {}).get(sym) or {}
            if not isinstance(ss, dict):
                ss = {}
            same_day = (ss.get("session_date") == today_et)
            row = self.rows.get(sym)
            if row is not None and row.tick is not None and row.tick.price > 0:
                tick_stale_day = (
                    row.tick.fetched_at is not None
                    and _to_utc(row.tick.fetched_at).astimezone(ET).strftime("%Y-%m-%d") != today_et
                )
                is_closed_tick = (getattr(row.tick, "session_kind", None) == "CLOSED")
                state_stale_day = bool(ss.get("session_date") and not same_day)
                if tick_stale_day or is_closed_tick or state_stale_day:
                    return replace(
                        row.tick,
                        prev_close=None,
                        pre_price=None,
                        ah_price=None,
                        day_low=None,
                        day_high=None,
                    )
                if getattr(row.tick, "session_kind", None) == "PRE":
                    return replace(row.tick, ah_price=None, day_low=None, day_high=None)
                return replace(row.tick, ah_price=None)
            last_reg = (self.engine.state.get("last_regular") or {}).get(sym) or {}
            if not isinstance(last_reg, dict):
                last_reg = {}
            px = _safe_dec(ss.get("last_price")) or _safe_dec(last_reg.get("price")) or _safe_dec(ss.get("reg_price"))
            pc_same_day = (ss.get("prev_close_date") == today_et) if ss.get("prev_close_date") else same_day
            pc = _safe_dec(ss.get("prev_close")) if pc_same_day else None
            pre_p = (row.pre_price if (row and row.pre_price) else _safe_dec(ss.get("pre_price"))) if same_day else None
            reg_p = (row.reg_price if (row and row.reg_price) else _safe_dec(ss.get("reg_price"))) if same_day else None
            ah_p = None  # never seed prior-day AH into today's Regular Hours WebSocket ticks
            if px is None and pc is None and pre_p is None and reg_p is None:
                return None
            return PriceTick(
                symbol=sym,
                price=px or Decimal(0),
                prev_close=pc,
                change=None,
                change_pct=None,
                day_high=None,
                day_low=None,
                provider_time=None,
                fetched_at=_to_utc(self.now_fn()),
                source="state_seed",
                pre_price=pre_p,
                reg_price=reg_p,
                ah_price=ah_p,
            )

    def poll_cadence_info(self) -> dict:
        """Current target poll cadence for Regular Hours and Extended Hours."""
        adaptive = bool(getattr(self.cfg, "adaptive_polling", False))
        stocks = len(self.wl.symbols)
        usable_fn = getattr(self.provider, "usable_key_count", None)
        if callable(usable_fn):
            usable_keys = max(1, int(usable_fn()))
        else:
            usable_keys = max(1, int(getattr(self.provider, "key_count", 1) or 1))
        if adaptive:
            rh_s = adaptive_poll_seconds(stocks, usable_keys, session="REGULAR")
            ext_s = adaptive_poll_seconds(stocks, usable_keys, session="PRE")
        else:
            rh_s = int(getattr(self.cfg, "poll_seconds", 60) or 60)
            ext_s = rh_s
        ws_st = self.get_ws_status()
        return {
            "adaptive": adaptive,
            "extended_hours": bool(getattr(self.cfg, "extended_hours", True)),
            "is_demo": bool(getattr(self, "is_demo", False)) or getattr(self.provider, "name", "") in ("demo", "mock"),
            "stocks": stocks,
            "usable_keys": usable_keys,
            "rh_seconds": rh_s,
            "ext_seconds": ext_s,
            "ws_enabled": bool(ws_st.get("enabled", False)),
            "ws_connected": bool(ws_st.get("connected", False)),
            "ws_streaming_live": bool(ws_st.get("streaming_live", False)),
            "ws_available": bool(ws_st.get("available", False)),
        }

    def key_pool_info(self) -> dict:
        """Read-only summary of configured API keys and their pool health."""
        pool_fn = getattr(self.provider, "pool_status", None)
        keys = list(pool_fn()) if callable(pool_fn) else []
        source = getattr(self.provider, "key_source", None)
        if not source or source == "unknown":
            if self.env_keys and self.cfg.api_keys:
                source = "both"
            elif self.env_keys:
                source = "environment"
            elif self.cfg.api_keys:
                source = "config.json"
            elif keys:
                source = "environment"
            else:
                source = "none"
        return {
            "source": source,
            "total": len(keys),
            "ok": sum(1 for k in keys if k.get("state") == "ok"),
            "rate_limited": sum(1 for k in keys if k.get("state") == "rate_limited"),
            "rejected": sum(1 for k in keys if k.get("state") == "rejected"),
            "keys": keys,
            "reject_code": getattr(self.provider, "_last_reject_code", 401),
            "poll_cadence": self.poll_cadence_info(),
        }

    def update_config(self, **patch) -> Config:
        """Validate, persist atomically to config.json, and hot-reload runtime Config."""
        from store import register_keys_for_redaction

        raw = dump_config(self.cfg)
        for k, v in patch.items():
            if k == "quiet_hours_ist":
                if v in (None, "none"):
                    raw["quiet_hours_ist"] = None
                elif isinstance(v, (tuple, list)) and len(v) == 2:
                    s_v, e_v = v
                    if isinstance(s_v, dtime) and isinstance(e_v, dtime):
                        s_t, e_t = s_v, e_v
                    else:
                        s_t = datetime.strptime(str(s_v).strip(), "%H:%M").time()
                        e_t = datetime.strptime(str(e_v).strip(), "%H:%M").time()
                    if s_t == e_t:
                        raise ValueError("Quiet Hours start and end times must be different.")
                    raw["quiet_hours_ist"] = {"start": s_t.strftime("%H:%M"), "end": e_t.strftime("%H:%M")}
                elif isinstance(v, dict):
                    s_t = datetime.strptime(str(v.get("start", "")).strip(), "%H:%M").time()
                    e_t = datetime.strptime(str(v.get("end", "")).strip(), "%H:%M").time()
                    if s_t == e_t:
                        raise ValueError("Quiet Hours start and end times must be different.")
                    raw["quiet_hours_ist"] = {"start": s_t.strftime("%H:%M"), "end": e_t.strftime("%H:%M")}
                else:
                    raise ValueError("Invalid Quiet Hours format. Use HH:MM.")
            elif k == "look":
                if not isinstance(v, dict):
                    raise ValueError("look must be an object")
                lk = dict(raw.get("look") or {})
                lk.pop("time_font", None)
                lk.pop("time_format", None)
                for lk_k, lk_v in v.items():
                    if lk_k == "opacity":
                        op = float(lk_v)
                        if not (0.5 <= op <= 1.0):
                            raise ValueError("Opacity must be between 50% and 100%.")
                        lk["opacity"] = round(op, 2)
                    elif lk_k == "background_mode":
                        if lk_v not in ("panel", "transparent"):
                            raise ValueError("Background mode must be panel or transparent.")
                        lk["background_mode"] = lk_v
                    elif lk_k == "size":
                        sz = int(lk_v)
                        if not (7 <= sz <= 20):
                            raise ValueError("Text size must be between 7 and 20.")
                        lk["size"] = sz
                    else:
                        lk[lk_k] = lk_v
                raw["look"] = lk
            elif k == "api_keys":
                from providers.finnhub import normalize_keys
                if v is None:
                    raw["api_keys"] = []
                else:
                    raw["api_keys"] = normalize_keys(v if isinstance(v, (list, str)) else list(v))
            else:
                raw[k] = v

        combined = combine_api_keys(self.env_keys, list(raw.get("api_keys") or []))
        if combined:
            register_keys_for_redaction(combined)
        max_sym = int(raw.get("max_symbols", 30))
        with self._state_lock:
            cur_wl_count = len(self.wl.symbols)
        if "max_symbols" in patch and max_sym < cur_wl_count:
            raise ValueError(f"max_symbols ({max_sym}) cannot be less than current watchlist size ({cur_wl_count}).")
        poll_s = int(raw.get("poll_seconds", 60))
        if poll_s <= 0:
            raise ValueError("poll_seconds must be positive.")
        if self.is_demo:
            n_keys = max(4, int(getattr(self.provider, "key_count", 0) or getattr(self.cfg, "num_keys", 4) or 4))
            raw["num_keys"] = n_keys
            raw["poll_seconds"] = poll_s
        else:
            n_keys = max(1, len(combined))
            if calls_per_minute(max_sym, poll_s) > max_calls_per_minute(n_keys):
                if "poll_seconds" in patch:
                    raise ValueError(
                        f"poll_seconds={poll_s} exceeds rate budget for {max_sym} symbols and {n_keys} key(s) "
                        f"(minimum {min_poll_seconds(max_sym, n_keys)}s)."
                    )
                raw["poll_seconds"] = min_poll_seconds(max_sym, n_keys)
            elif "api_keys" in patch and poll_s == 60 and n_keys >= 4:
                if calls_per_minute(max_sym, 15) <= max_calls_per_minute(n_keys):
                    raw["poll_seconds"] = 15

        new_cfg = parse_config(
            raw,
            num_env_keys=(n_keys if self.is_demo else len(self.env_keys)),
            env_keys=(None if self.is_demo else self.env_keys),
        )
        if self.is_demo:
            new_cfg = replace(new_cfg, num_keys=n_keys, poll_seconds=poll_s)
        save_config(
            self.config_path,
            new_cfg,
            env_keys=(None if self.is_demo else self.env_keys),
            num_env_keys=(n_keys if self.is_demo else None),
        )
        self.cfg = new_cfg
        self.engine.cfg = new_cfg
        self.notifier.cfg = new_cfg
        self.feed.stale_after = timedelta(seconds=new_cfg.stale_after_seconds)
        if "api_keys" in patch:
            if combined:
                register_keys_for_redaction(combined)
            if callable(self.on_keys_updated):
                try:
                    self.on_keys_updated(combined)
                except Exception:
                    log.exception("on_keys_updated failed")
        if callable(self.on_config_changed):
            try:
                self.on_config_changed(new_cfg)
            except Exception:
                log.exception("on_config_changed failed")
        if "look" in patch and callable(self.on_look_changed):
            try:
                self.on_look_changed(dict(new_cfg.look))
            except Exception:
                log.exception("on_look_changed failed")
        self._notify_quote_listeners()
        return new_cfg

    def managed_api_keys_info(self) -> list[dict]:
        """Return masked API keys combining env vars and config.json with health & removability."""
        env_set = set(combine_api_keys(self.env_keys, []))
        cfg_list = list(self.cfg.api_keys or [])
        cfg_index_map: dict[str, int] = {}
        for idx, k in enumerate(cfg_list):
            if k not in cfg_index_map:
                cfg_index_map[k] = idx
        combined = combine_api_keys(self.env_keys, cfg_list)
        pool_fn = getattr(self.provider, "pool_status", None)
        pool_items = list(pool_fn()) if callable(pool_fn) else []
        by_num = {int(item.get("num", i + 1)): item for i, item in enumerate(pool_items)}

        out = []
        for idx, key in enumerate(combined, start=1):
            in_env = key in env_set
            cfg_idx = cfg_index_map.get(key)
            in_cfg = cfg_idx is not None
            if in_env and in_cfg:
                source = "both"
            elif in_env:
                source = "environment"
            else:
                source = "config.json"
            stat = by_num.get(idx, {})
            out.append({
                "num": idx,
                "masked": mask_api_key(key),
                "source": source,
                "removable": in_cfg,
                "config_index": cfg_idx,
                "state": stat.get("state", "ok"),
                "retry_in_s": float(stat.get("retry_in_s", 0.0) or 0.0),
                "calls": int(stat.get("calls", 0) or 0),
            })
        return out

    def validate_candidate_api_keys(
        self,
        raw_text: str,
        existing_keys: Optional[list[str]] = None,
        *,
        validator=None,
    ) -> tuple[list[str], int]:
        """Thread-safe key validation helper returning (valid_fresh_keys, skipped_duplicate_count)."""
        from providers.finnhub import normalize_keys, validate_api_key
        from store import register_keys_for_redaction

        parsed = normalize_keys(raw_text)
        if not parsed:
            raise ValueError("Enter at least one Finnhub API key.")
        register_keys_for_redaction(parsed)
        if existing_keys is None:
            existing = set(combine_api_keys(self.env_keys, list(self.cfg.api_keys or [])))
        else:
            existing = set(existing_keys)
        fresh = [k for k in parsed if k not in existing]
        dups = len(parsed) - len(fresh)
        val_fn = validator or validate_api_key
        for k in fresh:
            ok, msg = val_fn(k)
            if not ok:
                raise ValueError(f"Key {mask_api_key(k)}: {msg}")
        return fresh, dups

    def test_and_add_api_keys(self, raw_text: str, *, validator=None) -> dict:
        """Validate one or more Finnhub API keys live and save new ones into config.json."""
        existing = combine_api_keys(self.env_keys, list(self.cfg.api_keys or []))
        fresh, dups = self.validate_candidate_api_keys(raw_text, existing, validator=validator)
        if not fresh:
            return {"added": 0, "skipped_duplicates": dups, "total": len(existing)}

        new_cfg_keys = list(self.cfg.api_keys or []) + fresh
        self.update_config(api_keys=new_cfg_keys)
        total = len(combine_api_keys(self.env_keys, new_cfg_keys))
        return {"added": len(fresh), "skipped_duplicates": dups, "total": total}

    def remove_saved_api_key(self, config_index: int) -> dict:
        """Remove an app-saved key from config.json by its index and reload the key pool."""
        cur = list(self.cfg.api_keys or [])
        idx = int(config_index)
        if idx < 0 or idx >= len(cur):
            raise ValueError("Saved API key not found.")
        remaining = [k for i, k in enumerate(cur) if i != idx]
        self.update_config(api_keys=remaining)
        return {"total": len(combine_api_keys(self.env_keys, remaining))}

    def send_test_alert(self, now: Optional[datetime] = None) -> None:
        """Send a synthetic HIGH test alert (audio, toast & popup) without logging or mutating state."""
        t_now = now or self.now_fn()
        if self.wl.symbols:
            first = self.wl.symbols[0]
            sym, cat = first.symbol, first.category
            row = self.rows.get(sym)
            price = row.tick.price if (row and row.tick and row.tick.price > 0) else Decimal("100.00")
        else:
            sym, cat = "TEST", "WATCH"
            price = Decimal("100.00")
        ev = AlertEvent(
            symbol=sym,
            alert_id="__test_alert__",
            kind="crossing",
            label="TEST",
            priority="HIGH",
            price=price,
            time=t_now,
            source="test",
            category=cat,
            condition="Test notification",
            session="RH",
            name="Test Alert",
            message="Test notification (popup, toast & alarm)",
            note="Edit Mode test check",
            notification=resolve_notification_spec("HIGH"),
        )
        note = Notification([ev])
        preview_fn = getattr(self.notifier, "notify_test_preview", None)
        if callable(preview_fn):
            preview_fn(note, now=t_now)
            return
        try:
            sig = inspect.signature(self.notifier.notify)
            params = [
                p for p in sig.parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
            ]
            accepts_two = any(p.kind == p.VAR_POSITIONAL for p in params) or len(params) >= 2
        except (TypeError, ValueError):
            accepts_two = None
        if accepts_two is False:
            self.notifier.notify(note)
        elif accepts_two is True:
            self.notifier.notify(note, t_now)
        else:
            try:
                self.notifier.notify(note, t_now)
            except TypeError:
                self.notifier.notify(note)

    # ---- status strip & views ------------------------------------------------------------------
    @staticmethod
    def _fmt_age(seconds: float) -> str:
        s = max(0, int(round(seconds)))
        if s < 60:
            return f"{s}s"
        m = max(1, int(round(s / 60)))
        return f"{m} min"

    def _build_problems(self, now: datetime) -> list[ProblemIconView]:
        """Collect active problem icons, respecting offline exclusivity and severity ordering
        (Red first, then Amber)."""
        offline = (self.feed_kind == "offline") or bool(getattr(self.provider, "is_offline", False))
        if offline:
            # Spec 3.4 Offline exclusivity: When internet is down, show ONLY the No-WiFi icon.
            if self.last_heartbeat_at is not None:
                age_str = self._fmt_age((_to_utc(now) - _to_utc(self.last_heartbeat_at)).total_seconds())
                tip = f"No internet, last update {age_str} ago"
            else:
                tip = "No internet, waiting for connection"
            return [ProblemIconView(
                kind="offline",
                glyph="🚫📶",
                color="amber",
                badge="",
                tooltip=tip,
            )]

        pool_fn = getattr(self.provider, "pool_status", None)
        pool = pool_fn() if callable(pool_fn) else []

        rejected_nums: list[int] = []
        rate_limited_items: list[tuple[int, float]] = []
        for idx, item in enumerate(pool):
            num = item.get("num") or (idx + 1)
            st = item.get("state")
            wait = float(item.get("retry_in_s") or 0.0)
            if st == "rejected":
                rejected_nums.append(num)
            elif st == "rate_limited":
                rate_limited_items.append((num, wait))

        if not rejected_nums and self.feed_kind == "auth" and (pool or getattr(self.provider, "key_count", 0)):
            rejected_nums.append(1)

        problems: list[ProblemIconView] = []

        # 1. Red severity: Key invalid/expired (401/403) -> 🔑❌
        if rejected_nums:
            badge = ", ".join(str(n) for n in rejected_nums)
            if len(rejected_nums) == 1:
                tip = f"Key {rejected_nums[0]} invalid, check it in settings"
            else:
                tip = f"Keys {badge} invalid, check them in settings"
            problems.append(ProblemIconView(
                kind="key_invalid",
                glyph="🔑❌",
                color="red",
                badge=badge,
                tooltip=tip,
            ))

        # Additional red problems from extra_problems
        for ep in self.extra_problems:
            if ep.color == "red":
                problems.append(ep)

        # 2. Amber severity: Rate limited (HTTP 429) -> ⏳
        if rate_limited_items:
            nums = [n for n, _ in rate_limited_items]
            waits = [w for _, w in rate_limited_items if w > 0]
            badge = ", ".join(str(n) for n in nums)
            wait_s = max(1, int(round(min(waits)))) if waits else 0
            if len(nums) == 1:
                if wait_s > 0:
                    tip = f"Key {nums[0]} rate limited, retrying in ~{wait_s}s"
                else:
                    tip = f"Key {nums[0]} rate limited, retrying on next turn"
            else:
                if wait_s > 0:
                    tip = f"Keys {badge} rate limited, retrying in ~{wait_s}s"
                else:
                    tip = f"Keys {badge} rate limited, retrying on next turn"
            problems.append(ProblemIconView(
                kind="rate_limited",
                glyph="⏳",
                color="amber",
                badge=badge,
                tooltip=tip,
            ))

        # 3. Amber severity: Finnhub server slow/down (5xx/timeout) -> ☁️❌
        srv_down = self.server_down or bool(getattr(self.provider, "server_down", False))
        if srv_down:
            using_fb = self._using_yahoo_fallback or bool(getattr(self.provider, "using_yahoo_fallback", False))
            ws_live = self.is_ws_streaming_live()
            if ws_live and using_fb:
                tip = "Finnhub REST slow (WS live + Yahoo backup)"
            elif ws_live:
                tip = "Finnhub REST slow (WS live)"
            elif using_fb:
                tip = "Finnhub not responding, using Yahoo backup"
            else:
                tip = "Finnhub not responding, retrying"
            problems.append(ProblemIconView(
                kind="server_down",
                glyph="☁️❌",
                color="amber",
                badge="",
                tooltip=tip,
            ))

        # Additional amber problems from extra_problems
        for ep in self.extra_problems:
            if ep.color != "red":
                problems.append(ep)

        return problems

    def status_strip(self, now: datetime) -> StatusStripView:
        now = _to_utc(now)
        sess = self.session(now)
        self._check_session_transition(sess, now)
        extended = getattr(self.cfg, "extended_hours", True)
        active = is_active_session(sess, extended)
        _session_meta = {
            Session.PRE: ("🌅", "US market pre-market (PH)"),
            Session.REGULAR: ("☀️", "US market open (regular session)"),
            Session.AFTER: ("🌇", "US market after-hours (AH)"),
            Session.CLOSED: ("🌙", f"US market closed ({sess.value})"),
        }
        session_icon, session_tooltip = _session_meta.get(sess, ("🌙", f"US market closed ({sess.value})"))

        all_problems = self._build_problems(now)
        visible_problems = all_problems[:3]
        overflow_count = max(0, len(all_problems) - 3)
        overflow_tooltip = ", ".join(p.tooltip for p in all_problems[3:]) if overflow_count > 0 else ""

        # Heartbeat dot color:
        # - Offline: turns amber initially, then red when stale (>= 3 min)
        # - Complete outage (all keys failed / auth / budget / stale): red
        # - Degraded (some stocks failing, rate-limited failover, server slow): amber
        # - Healthy: green
        has_symbols = bool(self.wl.symbols)
        stale = bool(self.feed.stale and has_symbols)
        hb_ref = max(
            (_to_utc(t) for t in (self.last_heartbeat_at, self.feed.regular_since) if t is not None),
            default=None,
        )
        if hb_ref is not None and active and has_symbols and self.polling_enabled:
            if (now - hb_ref).total_seconds() >= self.cfg.stale_after_seconds:
                stale = True

        healthy_fn = getattr(self.provider, "healthy_key_count", None)
        key_count_fn = getattr(self.provider, "key_count", None)
        total_keys = key_count_fn if isinstance(key_count_fn, int) else (key_count_fn() if callable(key_count_fn) else 1)
        healthy_keys = healthy_fn() if callable(healthy_fn) else 1

        pool_fn = getattr(self.provider, "pool_status", None)
        pool_items = pool_fn() if callable(pool_fn) else []
        rejected_count = sum(1 for item in pool_items if item.get("state") == "rejected")
        all_keys_rejected = bool(total_keys > 0 and rejected_count >= total_keys)

        srv_down = self.server_down or bool(getattr(self.provider, "server_down", False))
        if not self.polling_enabled or self.feed_kind in ("nokey", "budget"):
            hb_color = "red"
        elif self.feed_kind == "offline":
            hb_color = "red" if stale else "amber"
        elif stale:
            hb_color = "red"
        elif self.feed_kind == "auth" or all_keys_rejected:
            hb_color = "red"
        elif total_keys > 0 and healthy_keys == 0:
            hb_color = "green" if self.is_ws_streaming_live() else "amber"
        elif self.feed_kind == "degraded" or (srv_down and not self.is_ws_streaming_live()):
            hb_color = "amber"
        else:
            hb_color = "green"

        hb_dim = not active

        # Heartbeat tooltip
        if not active:
            ref = self.last_poll_at or self.last_heartbeat_at
            if ref is not None:
                elapsed = max(0.0, (now - _to_utc(ref)).total_seconds())
                rem_min = max(1, int(math.ceil(max(0.0, CLOSED_POLL_S - elapsed) / 60.0)))
            else:
                rem_min = 15
            nxt_sess = getattr(self.calendar, "next_session_open", None)
            if callable(nxt_sess):
                t_open = nxt_sess(now, extended)
            else:
                nxt_open = getattr(self.calendar, "next_regular_open", None)
                t_open = nxt_open(now) if callable(nxt_open) else None
            if t_open is not None:
                sec_to_open = (t_open - now).total_seconds()
                if 0 < sec_to_open < CLOSED_POLL_S:
                    rem_min = max(1, int(math.ceil(sec_to_open / 60.0)))
            hb_tooltip = f"Market closed, next update in {rem_min} min"
        else:
            if hb_color == "red":
                if self.last_heartbeat_at is not None:
                    age_s = self._fmt_age((now - _to_utc(self.last_heartbeat_at)).total_seconds())
                    hb_tooltip = f"Outage, last update {age_s} ago"
                else:
                    hb_tooltip = "Outage, no data received"
            elif hb_color == "amber":
                using_fb = self._using_yahoo_fallback or bool(getattr(self.provider, "using_yahoo_fallback", False))
                if self.last_heartbeat_at is not None:
                    age_s = self._fmt_age((now - _to_utc(self.last_heartbeat_at)).total_seconds())
                    hb_tooltip = (
                        f"Yahoo backup, updated {age_s} ago"
                        if using_fb
                        else f"Degraded, updated {age_s} ago"
                    )
                else:
                    hb_tooltip = "Yahoo backup active" if using_fb else "Feed degraded, retrying"
            else:
                if self.last_heartbeat_at is not None:
                    age_s = max(0, int((now - _to_utc(self.last_heartbeat_at)).total_seconds()))
                    live_lbl = "Live (WS)" if self.is_ws_streaming_live() else "Live"
                    hb_tooltip = f"{live_lbl}, updated {age_s}s ago"
                else:
                    hb_tooltip = "Live, waiting for first update"

        return StatusStripView(
            session_icon=session_icon,
            session_tooltip=session_tooltip,
            heartbeat_color=hb_color,
            heartbeat_dim=hb_dim,
            heartbeat_tooltip=hb_tooltip,
            last_heartbeat_at=self.last_heartbeat_at,
            problems=visible_problems,
            overflow_count=overflow_count,
            overflow_tooltip=overflow_tooltip,
            session=sess.name,
        )

    def header(self, now: datetime, *, strip: Optional[StatusStripView] = None) -> HeaderView:
        now = _to_utc(now)
        sess = self.session(now)
        if strip is None:
            strip = self.status_strip(now)
        return HeaderView(
            market=sess.value,
            ist=now.astimezone(IST).strftime("%H:%M IST"),
            ny=now.astimezone(ET).strftime("%H:%M ET"),
            muted=self.notifier.muted,
            session_icon=strip.session_icon,
            heartbeat_dim=strip.heartbeat_dim,
            heartbeat_tooltip=strip.heartbeat_tooltip,
            problems=strip.problems,
            overflow_count=strip.overflow_count,
        )

    def all_warnings(self) -> list:
        w = list(self.warnings)
        if not self.polling_enabled:
            w.append("No Finnhub API key configured (FINNHUB_API_KEY), so prices are not polled. Add a key in Settings -> Live Feed & Keys.")
        return w

    def display_name_for(self, symbol: str) -> str:
        """Return non-redundant display name from user nickname or auto-fetched company metadata."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return ""
        stock = self.wl.get(sym)
        nick = (stock.nickname or "").strip() if stock else ""
        if nick and nick.upper() != sym:
            return nick
        row = self.rows.get(sym)
        if row and row.company_name:
            cname = row.company_name.strip()
            if cname and cname.upper() != sym:
                return cname
        ss = (self.engine.state.get("symbols") or {}).get(sym) or {}
        st_name = ss.get("company_name")
        if isinstance(st_name, str):
            cname = st_name.strip()
            if cname and cname.upper() != sym:
                return cname
        return ""

    def row_views(self, now: datetime) -> list:
        now = _to_utc(now)
        sess = self.session(now)
        active_sess = is_active_session(sess, getattr(self.cfg, "extended_hours", True))
        et_date = now.astimezone(ET).strftime("%Y-%m-%d")
        out = []
        with self._state_lock:
            symbols_snapshot = list(self.wl.symbols)
            for s in symbols_snapshot:
                row = self.rows.get(s.symbol) or RowState()
                t = row.tick
                active = sum(
                    1 for a in s.alerts
                    if a.enabled and self.engine.alert_state(s.symbol, a.id)["state"] not in (DONE, EXPIRED, DISABLED)
                )
                ss = self.engine.state.get("symbols", {}).get(s.symbol, {})
                has_session_date = bool(ss.get("session_date"))
                same_day = (ss.get("session_date") == et_date)
                pre_ok = True if sess == Session.CLOSED else (same_day if has_session_date else True)
                pre = (
                    (row.pre_price if row.pre_price is not None else _safe_dec(ss.get("pre_price")))
                    if pre_ok
                    else None
                )
                # Intentional: during PH, RH retains the previous Regular Hours closing price as the
                # reference anchor price (while PH/AH clear on ET date rollover).
                reg = (row.reg_price if row.reg_price is not None else
                       (_safe_dec(ss.get("reg_price")) or
                        _safe_dec((self.engine.state.get("last_regular", {}).get(s.symbol) or {}).get("price"))))
                ah_ok = True if sess == Session.CLOSED else (same_day if has_session_date else True)
                ah = (
                    (row.ah_price if row.ah_price is not None else _safe_dec(ss.get("ah_price")))
                    if ah_ok
                    else None
                )
                range_sess = ss.get("day_range_session")
                if sess == Session.PRE:
                    allow_saved_range = same_day and range_sess == "PRE"
                elif sess in (Session.REGULAR, Session.AFTER):
                    allow_saved_range = (same_day if has_session_date else True) and range_sess != "PRE"
                else:
                    allow_saved_range = (range_sess != "PRE")
                row_range_ok = allow_saved_range if has_session_date else True
                day_lo = row.day_low if (row_range_ok and row.day_low is not None) else (_safe_dec(ss.get("day_low")) if allow_saved_range else None)
                day_hi = row.day_high if (row_range_ok and row.day_high is not None) else (_safe_dec(ss.get("day_high")) if allow_saved_range else None)
                comp_name = self.display_name_for(s.symbol)
                ph_txt, rh_txt, ah_txt = _fmt_session_price(pre), _fmt_session_price(reg), _fmt_session_price(ah)
                if t is None:
                    out.append(RowView(s.symbol, s.nickname, "…", "", "", s.category, active, "neutral", None, "",
                                       ph_txt, rh_txt, ah_txt, None, day_lo, day_hi, comp_name))
                    continue
                # H18: in CLOSED, display RH close consistently across price_text, change_text,
                # arrow, and Day Range live_price (provider tick keeps t.price == ah_price).
                hero_p = reg if (sess == Session.CLOSED and reg is not None and reg > 0) else t.price
                if sess == Session.CLOSED and reg is not None and reg > 0 and t.prev_close and t.prev_close > 0:
                    chg = reg - t.prev_close
                    pct = chg / t.prev_close * Decimal("100")
                else:
                    chg, pct = t.change, t.change_pct
                    if chg is not None and not chg.is_finite():
                        chg = None
                    if pct is not None and not pct.is_finite():
                        pct = None
                    if (chg is None or pct is None) and t.prev_close and t.prev_close > 0:
                        if chg is None:
                            chg = hero_p - t.prev_close
                        if pct is None:
                            pct = chg / t.prev_close * 100
                if chg is None:
                    ctext, arrow = "", ""
                else:
                    q_chg = q2(chg)
                    arrow = "▲" if q_chg > 0 else ("▼" if q_chg < 0 else "–")
                    chg_sign = "+" if q_chg >= 0 else "-"
                    if pct is not None:
                        q_pct = q2(pct)
                        pct_sign = "+" if q_pct >= 0 else "-"
                        ctext = f"{chg_sign}{abs(q_chg):.2f} ({pct_sign}{abs(q_pct):.2f}%)"
                    else:
                        ctext = f"{chg_sign}{abs(q_chg):.2f}"
                age = int((now - _to_utc(row.last_ok)).total_seconds()) if row.last_ok else None
                row_ref = max(
                    (_to_utc(t) for t in (row.last_ok, self.feed.regular_since) if t is not None),
                    default=None,
                )
                stale_age = int((now - row_ref).total_seconds()) if row_ref else None
                warn = ""
                # Rows turn amber when feed offline/degraded (without live backup), stale_after_seconds (3 min), or price jump paused
                degraded_stale = (self.feed_kind == "degraded" and not self._using_yahoo_fallback)
                stale = (self.feed_kind == "offline" or degraded_stale or self.feed.stale or row.paused or
                         (active_sess and stale_age is not None and stale_age >= self.cfg.stale_after_seconds))
                if row.paused:
                    warn = "price jump paused"
                if stale:
                    color = "amber"
                elif not active_sess:
                    color = "dim"
                elif chg is None or chg == 0:
                    color = "neutral"
                else:
                    color = "up" if chg > 0 else "down"
                live_p = hero_p if hero_p > 0 else None
                if sess == Session.PRE:
                    tick_range_ok = (getattr(t, "session_kind", None) == "PRE") and row_range_ok
                elif sess in (Session.REGULAR, Session.AFTER):
                    tick_range_ok = (getattr(t, "session_kind", None) != "PRE") and row_range_ok
                else:
                    tick_range_ok = (getattr(t, "session_kind", None) != "PRE")
                if tick_range_ok:
                    if day_lo is None and t.day_low is not None and t.day_low > 0:
                        day_lo = t.day_low
                    if day_hi is None and t.day_high is not None and t.day_high > 0:
                        day_hi = t.day_high
                out.append(RowView(s.symbol, s.nickname, f"{hero_p:.2f}", ctext, arrow, s.category,
                                   active, color, age, warn, ph_txt, rh_txt, ah_txt, live_p, day_lo, day_hi, comp_name))
        return out