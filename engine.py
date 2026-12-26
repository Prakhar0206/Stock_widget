"""Alert evaluation engine: 13 TradingView operators, price/% targets, sessions, expiration, triggers."""
from __future__ import annotations

import bisect
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from uuid import uuid4

from config import Config
from data_checks import IGNORED, PAUSED, PriceFilter
from market_clock import AFTER_END_EARLY_T, AFTER_END_T, ET, MarketCalendar, Session, fmt_ist
from models import (
    ARMED,
    CHANNEL_OPERATORS,
    COOLDOWN,
    DISABLED,
    DISARMED,
    DONE,
    EXPIRED,
    MOVING_OPERATORS,
    OPERATOR_LABELS,
    STATE_OPERATORS,
    WAIT_CROSS,
    Alert,
    AlertEvent,
    CustomNotification,
    OHLCBar,
    PriceTick,
    StockConfig,
    resolve_notification_spec,
)
from positions import pct_distance_2dp, price_from_pct, q2, resolve_pct_base

VALID_ALERT_STATES = frozenset({ARMED, WAIT_CROSS, DISARMED, COOLDOWN, DONE, EXPIRED, DISABLED})
_SESSION_SHORT = {
    Session.PRE: "PH",
    Session.REGULAR: "RH",
    Session.AFTER: "AH",
    Session.CLOSED: "",
}


def event_urgency_rank(ev: AlertEvent) -> int:
    spec = ev.notification or resolve_notification_spec(ev.priority)
    if spec.repeat_until_ack or ev.priority == "HIGH":
        return 2
    if spec.popup or ev.priority == "MEDIUM":
        return 1
    return 0


def sort_by_priority(events: list) -> list:
    return sorted(events, key=lambda e: -event_urgency_rank(e))


class Notification:
    """Several events from one reading, merged into one notification (highest urgency first)."""

    def __init__(self, events: list):
        self.events = sort_by_priority(events)

    @property
    def priority(self) -> str:
        top = self.events[0]
        spec = top.notification or resolve_notification_spec(top.priority)
        if spec.repeat_until_ack or top.priority == "HIGH":
            return "HIGH"
        if spec.popup or top.priority == "MEDIUM":
            return "MEDIUM"
        return "LOW"

    @property
    def headline(self) -> AlertEvent:
        return self.events[0]


def merge_events(events: list) -> Optional[Notification]:
    return Notification(events) if events else None


def _safe_dec(v) -> Optional[Decimal]:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


def _parse_iso_utc(raw: Optional[object], fallback_tz=timezone.utc) -> Optional[datetime]:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=fallback_tz)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def compute_expires_at(preset: str, now: datetime, calendar: Optional[MarketCalendar] = None) -> Optional[str]:
    """Resolve an expiration preset into a UTC ISO-8601 string (None for open_ended)."""
    if preset == "open_ended":
        return None
    now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    if preset == "1_week":
        return (now_utc + timedelta(days=7)).isoformat(timespec="seconds")
    if preset == "1_month":
        return (now_utc + timedelta(days=30)).isoformat(timespec="seconds")
    if preset in ("end_of_session", "end_of_next_session"):
        cal = calendar or MarketCalendar()
        et = now_utc.astimezone(ET)
        found = []
        for i in range(15):
            d = et.date() + timedelta(days=i)
            if not cal.is_trading_day(d):
                continue
            end_t = AFTER_END_EARLY_T if cal.is_early_close(d) else AFTER_END_T
            end_dt = datetime.combine(d, end_t, ET)
            if end_dt > et:
                found.append(end_dt)
                if len(found) == (1 if preset == "end_of_session" else 2):
                    return found[-1].astimezone(timezone.utc).isoformat(timespec="seconds")
    return None


def session_matches_scope(session: Session, scope: str, extended_hours: bool = True) -> bool:
    """Return True if an alert with `scope` is eligible to evaluate during `session`."""
    if session == Session.CLOSED:
        return False
    if not extended_hours and session != Session.REGULAR:
        return False
    if scope == "regular":
        return session == Session.REGULAR
    if scope == "extended":
        return session in (Session.PRE, Session.AFTER)
    return session in (Session.PRE, Session.REGULAR, Session.AFTER)


def resolve_alert_targets(
    stock: StockConfig,
    alert: Alert,
    prev_close: Optional[Decimal] = None,
) -> tuple[Optional[Decimal], Optional[tuple[Decimal, Decimal]], str, str]:
    """Resolve alert condition target(s) in dollars and readable text.
    Returns (single_target, channel_bounds, target_text, base_desc)."""
    op = alert.operator
    if op in MOVING_OPERATORS:
        if alert.condition_mode == "pct" and alert.value is not None:
            txt = f"{q2(alert.value):.2f}% ({alert.window_min}m)"
        elif alert.value is not None:
            txt = f"${q2(alert.value):.2f} ({alert.window_min}m)"
        else:
            txt = f"({alert.window_min}m)"
        return None, None, txt, ""

    if alert.condition_mode == "price":
        if op in CHANNEL_OPERATORS:
            if alert.lower is None or alert.upper is None:
                return None, None, "", ""
            return None, (alert.lower, alert.upper), f"{q2(alert.lower):.2f}–{q2(alert.upper):.2f}", ""
        if alert.value is None:
            return None, None, "", ""
        return alert.value, None, f"{q2(alert.value):.2f}", ""

    # Percentage mode -> resolve base price
    base, base_label = resolve_pct_base(stock, alert.pct_base, prev_close=prev_close, ref_price=alert.ref_price)
    if base is None or base <= 0:
        return None, None, "", ""
    if op in CHANNEL_OPERATORS:
        if alert.lower is None or alert.upper is None:
            return None, None, "", base_label
        lo_p = price_from_pct(base, alert.lower)
        hi_p = price_from_pct(base, alert.upper)
        return None, (lo_p, hi_p), f"{q2(lo_p):.2f}–{q2(hi_p):.2f}", base_label
    if alert.value is None:
        return None, None, "", base_label
    tgt = price_from_pct(base, alert.value)
    return tgt, None, f"{q2(tgt):.2f}", base_label


def default_alert_message(symbol: str, alert: Alert, target_text: str = "") -> str:
    op_lbl = OPERATOR_LABELS.get(alert.operator, alert.operator)
    if not target_text:
        if alert.operator in CHANNEL_OPERATORS and alert.lower is not None and alert.upper is not None:
            suffix = "%" if alert.condition_mode == "pct" else ""
            target_text = f"{alert.lower}{suffix}–{alert.upper}{suffix}"
        elif alert.value is not None:
            suffix = "%" if alert.condition_mode == "pct" else ""
            target_text = f"{alert.value}{suffix}"
    return f"{symbol} {op_lbl} {target_text}".strip()


def render_alert_message(template: str, ctx: dict) -> str:
    out = template
    tgt_val = str(ctx.get("target", ""))
    if "$" in tgt_val:
        out = out.replace("${{target}}", tgt_val)
    for key in ("ticker", "price", "target", "change_pct", "session", "time"):
        out = out.replace("{{" + key + "}}", str(ctx.get(key, "")))
    return out


class _Runtime:
    """In-memory per-stock data (never persisted across restarts)."""

    def __init__(self):
        self.filter = PriceFilter()
        self.prev_price: Optional[Decimal] = None
        self.prev_price_by_scope: dict[str, Optional[Decimal]] = {}
        self._scopes_seeded: bool = False
        self.history: deque[tuple[datetime, Decimal]] = deque(maxlen=30000)
        self.history_sessions: deque[Session] = deque(maxlen=30000)
        self.confirm: dict[str, int] = {}

    @property
    def paused(self) -> bool:
        return self.filter.paused


class AlertEngine:
    def __init__(self, cfg: Config, state: Optional[dict] = None):
        self.cfg = cfg
        self.state = state if isinstance(state, dict) else {"version": 1, "symbols": {}}
        if not isinstance(self.state.get("symbols"), dict):
            self.state["symbols"] = {}
        self._rt: dict[str, _Runtime] = {}

    # ---- state helpers ---------------------------------------------------------------------
    def runtime(self, symbol: str) -> _Runtime:
        return self._rt.setdefault(symbol, _Runtime())

    def sym_state(self, symbol: str) -> dict:
        s = self.state["symbols"].get(symbol)
        if not isinstance(s, dict):
            s = {"last_price": None, "prev_close": None, "alerts": {}}
            self.state["symbols"][symbol] = s
        s.setdefault("last_price", None)
        s.setdefault("prev_close", None)
        if not isinstance(s.get("alerts"), dict):
            s["alerts"] = {}
        return s

    def alert_state(self, symbol: str, alert_id: str) -> dict:
        alerts = self.sym_state(symbol)["alerts"]
        st = alerts.get(alert_id)
        if not isinstance(st, dict):
            st = {"state": ARMED, "cooldown_until": None}
            alerts[alert_id] = st
        if st.get("state") not in VALID_ALERT_STATES:
            st["state"] = ARMED
        st.setdefault("cooldown_until", None)
        return st

    def is_paused(self, symbol: str) -> bool:
        return self.runtime(symbol).paused

    def remove_stock(self, symbol: str) -> None:
        self.state["symbols"].pop(symbol, None)
        self._rt.pop(symbol, None)

    def remove_alert(self, symbol: str, alert_id: str) -> None:
        self.sym_state(symbol)["alerts"].pop(alert_id, None)
        self.runtime(symbol).confirm.pop(alert_id, None)

    @staticmethod
    def _record_history(rt: _Runtime, ts: datetime, price: Decimal, session: Session = Session.REGULAR) -> None:
        if not rt.history or ts >= rt.history[-1][0]:
            rt.history.append((ts, price))
            rt.history_sessions.append(session)
        else:
            # Rare out-of-order insert (e.g. offline catch-up retry appending older bars after live ticks):
            # keep history chronologically sorted so reverse scans with early break never hide live ticks.
            items = list(zip(rt.history, rt.history_sessions))
            timestamps = [h_ts for (h_ts, _), _ in items]
            insert_at = bisect.bisect_right(timestamps, ts)
            items.insert(insert_at, ((ts, price), session))
            maxlen = rt.history.maxlen or 30000
            if len(items) > maxlen:
                items = items[-maxlen:]
            rt.history.clear()
            rt.history_sessions.clear()
            for (h_ts, h_px), h_sess in items:
                rt.history.append((h_ts, h_px))
                rt.history_sessions.append(h_sess)
        cutoff = rt.history[-1][0] - timedelta(hours=24)
        while rt.history and rt.history[0][0] < cutoff:
            rt.history.popleft()
            if rt.history_sessions:
                rt.history_sessions.popleft()

    @staticmethod
    def _seed_prev_scopes(rt: _Runtime, ss: dict) -> None:
        if not rt._scopes_seeded:
            lpbs = ss.get("last_price_by_scope")
            if isinstance(lpbs, dict):
                for sc in ("all", "regular", "extended"):
                    d = _safe_dec(lpbs.get(sc))
                    if d is not None and d > 0:
                        rt.prev_price_by_scope.setdefault(sc, d)
                if rt.prev_price is None:
                    base = rt.prev_price_by_scope.get("all")
                    if base is None and lpbs:
                        base = _safe_dec(ss.get("last_price"))
                    if base is not None and base > 0:
                        rt.prev_price = base
            else:
                base = rt.prev_price if rt.prev_price is not None else _safe_dec(ss.get("last_price"))
                if base is not None and base > 0:
                    rt.prev_price = base
                    for sc in ("all", "regular", "extended"):
                        rt.prev_price_by_scope.setdefault(sc, base)
            rt._scopes_seeded = True

    def effective_prev_close(
        self, symbol: str, tick_prev_close: Optional[Decimal], when: datetime
    ) -> Optional[Decimal]:
        pc = _safe_dec(tick_prev_close)
        if pc is not None and pc > 0:
            return pc
        ss = self.sym_state(symbol)
        saved = _safe_dec(ss.get("prev_close"))
        if saved is None or saved <= 0:
            return None
        when_utc = when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)
        et_date = when_utc.astimezone(ET).strftime("%Y-%m-%d")
        pc_date = ss.get("prev_close_date")
        if pc_date is not None:
            return saved if pc_date == et_date else None
        if ss.get("prev_close_from_closed"):
            return None
        if ss.get("session_date") not in (None, et_date):
            return None
        return saved

    # ---- main entry ------------------------------------------------------------------------
    def process_tick(self, stock: StockConfig, tick: PriceTick, now: datetime, session: Session) -> list:
        if (tick.price is None or not isinstance(tick.price, Decimal)
                or not tick.price.is_finite() or tick.price <= 0):
            return []
        rt = self.runtime(stock.symbol)
        ss = self.sym_state(stock.symbol)
        if rt.filter.last_trusted is None and not rt.filter.paused:
            saved_lp = _safe_dec(ss.get("last_price"))
            if saved_lp is not None and saved_lp > 0:
                rt.filter.last_trusted = saved_lp
        status = rt.filter.submit(tick.price)
        if status in (IGNORED, PAUSED):
            rt.confirm.clear()
            return []

        now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        et_date = now_utc.astimezone(ET).strftime("%Y-%m-%d")
        price = tick.price
        self._seed_prev_scopes(rt, ss)
        ss["last_price"] = str(price)
        tick_pc = _safe_dec(tick.prev_close)
        if tick_pc is not None and tick_pc > 0:
            if session != Session.CLOSED:
                ss["prev_close"] = str(tick_pc)
                ss["prev_close_date"] = et_date
                ss.pop("prev_close_from_closed", None)
            elif ss.get("prev_close") is None:
                ss["prev_close"] = str(tick_pc)
                ss["prev_close_from_closed"] = True
        t_sk = getattr(tick, "session_kind", None)
        t_pre_d = _safe_dec(tick.pre_price)
        if t_pre_d is not None and t_pre_d > 0:
            ss["pre_price"] = str(t_pre_d)
        elif session == Session.PRE and t_sk in (None, "PRE"):
            ss["pre_price"] = str(price)
        t_reg_d = _safe_dec(tick.reg_price)
        if t_reg_d is not None and t_reg_d > 0:
            ss["reg_price"] = str(t_reg_d)
        elif session == Session.REGULAR and t_sk in (None, "REGULAR"):
            ss["reg_price"] = str(price)
        t_ah_d = _safe_dec(tick.ah_price)
        if t_ah_d is not None and t_ah_d > 0:
            ss["ah_price"] = str(t_ah_d)
        elif session == Session.AFTER and t_sk in (None, "AFTER"):
            ss["ah_price"] = str(price)

        for a in stock.alerts:
            st = self.alert_state(stock.symbol, a.id)
            if not a.enabled:
                st["state"] = DISABLED
                continue
            if st["state"] == DISABLED:
                st["state"] = ARMED
            exp_dt = None if a.expiration == "open_ended" else _parse_iso_utc(a.expires_at)
            if exp_dt is not None and now_utc >= exp_dt:
                st["state"] = EXPIRED
                st["cooldown_until"] = None
                rt.confirm.pop(a.id, None)

        if session == Session.CLOSED or (not self.cfg.extended_hours and session != Session.REGULAR):
            if not isinstance(ss.get("last_price_by_scope"), dict):
                ss["last_price_by_scope"] = {}
            return []

        self._record_history(rt, now_utc, price, session)
        eff_pc = self.effective_prev_close(stock.symbol, tick_pc, now_utc)
        tick_for_eval = tick if eff_pc == tick.prev_close else PriceTick(
            symbol=tick.symbol,
            price=tick.price,
            prev_close=eff_pc,
            change=tick.change,
            change_pct=tick.change_pct,
            day_high=tick.day_high,
            day_low=tick.day_low,
            provider_time=tick.provider_time,
            fetched_at=tick.fetched_at,
            source=tick.source,
            pre_price=tick.pre_price,
            reg_price=tick.reg_price,
            ah_price=tick.ah_price,
            session_kind=tick.session_kind,
            company_name=tick.company_name,
        )

        events = []
        for a in stock.alerts:
            st = self.alert_state(stock.symbol, a.id)
            if not a.enabled or st["state"] in (DONE, EXPIRED, DISABLED):
                continue

            if not session_matches_scope(session, a.session_scope, self.cfg.extended_hours):
                continue

            ev = self._eval_alert(stock, a, st, rt, tick_for_eval, now_utc, session)
            if ev is not None:
                events.append(ev)

        rt.prev_price = price
        lpbs = ss.get("last_price_by_scope")
        if not isinstance(lpbs, dict):
            lpbs = {}
            ss["last_price_by_scope"] = lpbs
        for sc in ("all", "regular", "extended"):
            if session_matches_scope(session, sc, self.cfg.extended_hours):
                rt.prev_price_by_scope[sc] = price
                lpbs[sc] = str(price)
        return sort_by_priority(events)

    def evaluate_offline_bars(
        self,
        stock: StockConfig,
        bars: list[OHLCBar],
        calendar: MarketCalendar,
        now: datetime,
    ) -> list[AlertEvent]:
        """Replay chronological 1m OHLC bars missed while offline.
        Evaluates intra-minute High/Low/Open/Close across enabled alerts, deduplicates
        to at most one summary AlertEvent per alert rule, and tracks the offline peak price."""
        if not bars or not stock.alerts:
            return []
        now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        rt = self.runtime(stock.symbol)
        ss = self.sym_state(stock.symbol)
        self._seed_prev_scopes(rt, ss)

        dedup: dict[str, AlertEvent] = {}
        alert_by_id = {a.id: a for a in stock.alerts}
        def _pos_fin(v) -> bool:
            return isinstance(v, Decimal) and v.is_finite() and v > 0

        valid_bars = [
            b for b in bars
            if (_pos_fin(b.close) and _pos_fin(b.high) and _pos_fin(b.low) and _pos_fin(b.open))
        ]

        if not valid_bars:
            return []

        first_bar_utc = min(
            b.time.replace(tzinfo=timezone.utc) if b.time.tzinfo is None else b.time.astimezone(timezone.utc)
            for b in valid_bars
        )
        maxlen = rt.history.maxlen or 30000
        orig_hist = rt.history
        orig_hist_sess = rt.history_sessions
        seed_cutoff = first_bar_utc - timedelta(hours=24)
        work_hist: deque[tuple[datetime, Decimal]] = deque(maxlen=maxlen)
        work_hist_sess: deque[Session] = deque(maxlen=maxlen)
        tail_items: list[tuple[tuple[datetime, Decimal], Session]] = []
        for (h_ts, h_px), h_sess in zip(orig_hist, orig_hist_sess):
            if h_ts <= first_bar_utc:
                if h_ts >= seed_cutoff:
                    work_hist.append((h_ts, h_px))
                    work_hist_sess.append(h_sess)
            else:
                tail_items.append(((h_ts, h_px), h_sess))
        rt.history = work_hist
        rt.history_sessions = work_hist_sess

        try:
            for b_idx, bar in enumerate(valid_bars):
                bar_utc = bar.time.replace(tzinfo=timezone.utc) if bar.time.tzinfo is None else bar.time.astimezone(timezone.utc)
                session = calendar.session_at(bar_utc)
                for a in stock.alerts:
                    st = self.alert_state(stock.symbol, a.id)
                    if not a.enabled:
                        st["state"] = DISABLED
                        continue
                    if st["state"] == DISABLED:
                        st["state"] = ARMED
                    exp_dt = None if a.expiration == "open_ended" else _parse_iso_utc(a.expires_at)
                    if exp_dt is not None and bar_utc >= exp_dt:
                        st["state"] = EXPIRED
                        st["cooldown_until"] = None
                        rt.confirm.pop(a.id, None)
                if session == Session.CLOSED or (not self.cfg.extended_hours and session != Session.REGULAR):
                    if not isinstance(ss.get("last_price_by_scope"), dict):
                        ss["last_price_by_scope"] = {}
                    rt.filter.last_trusted = bar.close
                    rt.filter.suspicious = None
                    ss["last_price"] = str(bar.close)
                    continue

                # Reject isolated single-bar print glitches in multi-bar sequences while allowing real gap bars
                ref_px = rt.prev_price or rt.filter.last_trusted
                if (
                    ref_px is not None
                    and ref_px > 0
                    and b_idx + 1 < len(valid_bars)
                    and abs(bar.close - ref_px) / ref_px > Decimal("0.25")
                ):
                    nxt = valid_bars[b_idx + 1]
                    nxt_ok = (
                        abs(nxt.open - ref_px) / ref_px <= Decimal("0.25")
                        or abs(nxt.close - ref_px) / ref_px <= Decimal("0.25")
                    )
                    glitch_away = abs(bar.close - nxt.open) / nxt.open > Decimal("0.25")
                    if nxt_ok and glitch_away:
                        continue

                # Clamp extreme unconfirmed intra-bar wick spikes (>25% beyond bar body)
                body_hi = max(bar.open, bar.close)
                body_lo = min(bar.open, bar.close)
                eff_high = body_hi if bar.high > body_hi * Decimal("1.25") else bar.high
                eff_low = body_lo if bar.low < body_lo * Decimal("0.75") else bar.low
                if bar.close >= bar.open:
                    raw_probes = (bar.open, eff_low, eff_high, bar.close)
                else:
                    raw_probes = (bar.open, eff_high, eff_low, bar.close)
                probes: list[Decimal] = []
                for p in raw_probes:
                    if not probes or probes[-1] != p:
                        probes.append(p)

                pc = self.effective_prev_close(stock.symbol, bar.prev_close, bar_utc)
                channel_mids: list[tuple[Decimal, Decimal, Decimal]] = []
                for a in stock.alerts:
                    if a.operator not in ("entering_channel", "inside_channel"):
                        continue
                    st = self.alert_state(stock.symbol, a.id)
                    if not a.enabled or st["state"] in (DONE, EXPIRED, DISABLED):
                        continue
                    if not session_matches_scope(session, a.session_scope, self.cfg.extended_hours):
                        continue
                    _, bounds, _, _ = resolve_alert_targets(stock, a, pc)
                    if bounds is not None:
                        lo, hi = bounds
                        if lo <= hi:
                            channel_mids.append((lo, hi, (lo + hi) / Decimal("2")))

                probe_items: list[tuple[Decimal, bool]] = []
                for idx, p in enumerate(probes):
                    probe_items.append((p, False))
                    if idx + 1 < len(probes) and channel_mids:
                        p_next = probes[idx + 1]
                        mids: list[Decimal] = []
                        for lo, hi, mid in channel_mids:
                            if (p < lo and p_next > hi) or (p > hi and p_next < lo):
                                if mid != p and mid != p_next and mid not in mids:
                                    mids.append(mid)
                        mids.sort(reverse=(p_next < p))
                        for mid in mids:
                            probe_items.append((mid, True))

                prev_before_bar = rt.prev_price
                last_probe_idx = len(probe_items) - 1
                lpbs = ss.get("last_price_by_scope")
                if not isinstance(lpbs, dict):
                    lpbs = {}
                    ss["last_price_by_scope"] = lpbs
                for probe_idx, (p, is_synthetic) in enumerate(probe_items):
                    is_bar_close = (probe_idx == last_probe_idx)
                    if not is_synthetic:
                        self._record_history(rt, bar_utc, p, session)
                    for aid, ev in dedup.items():
                        alert_obj = alert_by_id.get(aid)
                        if alert_obj is not None and session_matches_scope(
                            session, alert_obj.session_scope, self.cfg.extended_hours
                        ):
                            self._update_offline_peak_price(ev, p)
                    probe_tick = PriceTick(
                        symbol=stock.symbol,
                        price=p,
                        prev_close=pc,
                        change=None,
                        change_pct=None,
                        day_high=eff_high,
                        day_low=eff_low,
                        provider_time=bar_utc,
                        fetched_at=now_utc,
                        source=bar.source or "yahoo_1m",
                    )
                    for a in stock.alerts:
                        if is_synthetic and a.operator not in ("entering_channel", "inside_channel"):
                            continue
                        st = self.alert_state(stock.symbol, a.id)
                        if not a.enabled or st["state"] in (DONE, EXPIRED, DISABLED):
                            continue
                        if not session_matches_scope(session, a.session_scope, self.cfg.extended_hours):
                            continue
                        cond, rearm_ok, needs_confirm, tgt_txt = self._eval_condition(
                            stock, a, rt, p, pc, bar_utc
                        )
                        state = st["state"]
                        if state == WAIT_CROSS:
                            if not cond:
                                st["state"] = ARMED
                            continue
                        if state == DISARMED:
                            if not rearm_ok:
                                continue
                            st["state"] = ARMED
                            prev_for_scope = (
                                rt.prev_price_by_scope.get(a.session_scope)
                                if rt._scopes_seeded
                                else rt.prev_price_by_scope.get(a.session_scope, rt.prev_price)
                            )
                            if a.operator == "crossing" and not self._crossing_prev_outside_band(
                                stock, a, prev_for_scope, pc
                            ):
                                continue
                        if st["state"] == COOLDOWN:
                            cd_until = _parse_iso_utc(st.get("cooldown_until"))
                            if cd_until is not None and bar_utc < cd_until:
                                continue
                            st["state"], st["cooldown_until"] = ARMED, None
                        if not cond:
                            if not (stock.noisy and needs_confirm) or is_bar_close:
                                rt.confirm[a.id] = 0
                            continue
                        if stock.noisy and needs_confirm:
                            if not is_bar_close:
                                continue
                            rt.confirm[a.id] = rt.confirm.get(a.id, 0) + 1
                            if rt.confirm[a.id] < 2:
                                continue
                        rt.confirm[a.id] = 0
                        self._after_fire(a, st, bar_utc)
                        if a.id not in dedup:
                            ev = self._make_event(stock, a, probe_tick, bar_utc, session, tgt_txt, offline=True)
                            ev.peak_price = p
                            dedup[a.id] = ev
                    if not is_synthetic:
                        rt.prev_price = p
                        for sc in ("all", "regular", "extended"):
                            if session_matches_scope(session, sc, self.cfg.extended_hours):
                                rt.prev_price_by_scope[sc] = p
                                lpbs[sc] = str(p)

                if prev_before_bar is None:
                    rt.prev_price = bar.close
                    for sc in ("all", "regular", "extended"):
                        if session_matches_scope(session, sc, self.cfg.extended_hours):
                            rt.prev_price_by_scope[sc] = bar.close
                            lpbs[sc] = str(bar.close)
                rt.filter.last_trusted = bar.close
                rt.filter.suspicious = None
                ss["last_price"] = str(bar.close)
        finally:
            # Merge offline working history with newer live ticks in O(N) without dropping
            # prior-day moving_* windows before evaluation completed.
            work_items = list(zip(work_hist, work_hist_sess))
            if tail_items:
                merged: list[tuple[tuple[datetime, Decimal], Session]] = []
                wi = ti = 0
                nw, nt = len(work_items), len(tail_items)
                while wi < nw and ti < nt:
                    if work_items[wi][0][0] <= tail_items[ti][0][0]:
                        merged.append(work_items[wi])
                        wi += 1
                    else:
                        merged.append(tail_items[ti])
                        ti += 1
                if wi < nw:
                    merged.extend(work_items[wi:])
                if ti < nt:
                    merged.extend(tail_items[ti:])
            else:
                merged = work_items
            if merged:
                latest_ts = merged[-1][0][0]
                cutoff = latest_ts - timedelta(hours=24)
                first_keep = 0
                n_merged = len(merged)
                while first_keep < n_merged and merged[first_keep][0][0] < cutoff:
                    first_keep += 1
                merged = merged[first_keep:]
                if len(merged) > maxlen:
                    merged = merged[-maxlen:]
            new_hist: deque[tuple[datetime, Decimal]] = deque(maxlen=maxlen)
            new_sess: deque[Session] = deque(maxlen=maxlen)
            for (h_ts, h_px), h_sess in merged:
                new_hist.append((h_ts, h_px))
                new_sess.append(h_sess)
            rt.history = new_hist
            rt.history_sessions = new_sess

        return sort_by_priority(list(dedup.values()))

    @staticmethod
    def _update_offline_peak_price(ev: AlertEvent, price: Decimal) -> None:
        cur = ev.peak_price if ev.peak_price is not None else ev.price
        if ev.kind in ("less_than", "crossing_down", "moving_down", "moving_down_pct"):
            if price < cur:
                ev.peak_price = price
        elif ev.kind in ("greater_than", "crossing_up", "moving_up", "moving_up_pct"):
            if price > cur:
                ev.peak_price = price
        else:
            if abs(price - ev.price) > abs(cur - ev.price):
                ev.peak_price = price

    def _eval_condition(
        self,
        stock: StockConfig,
        a: Alert,
        rt: _Runtime,
        price: Decimal,
        prev_close: Optional[Decimal],
        now_utc: datetime,
    ) -> tuple[bool, bool, bool, str]:
        """Returns (cond_met, rearm_ok, needs_confirm, target_text).
        `needs_confirm` is True for state/moving conditions when `noisy=True`."""
        op = a.operator
        prev = (
            rt.prev_price_by_scope.get(a.session_scope)
            if rt._scopes_seeded
            else rt.prev_price_by_scope.get(a.session_scope, rt.prev_price)
        )

        band = self.cfg.level_rearm_band_pct / Decimal("100")

        if op in MOVING_OPERATORS:
            if a.value is None or a.value <= 0:
                return False, False, False, ""
            win_start = now_utc - timedelta(minutes=a.window_min)
            prices_rev = []
            for (t, p), hist_sess in zip(reversed(rt.history), reversed(rt.history_sessions)):
                if t > now_utc:
                    continue
                if t < win_start:
                    break
                if session_matches_scope(hist_sess, a.session_scope, self.cfg.extended_hours):
                    prices_rev.append(p)
            prices = list(reversed(prices_rev))
            if len(prices) < 2:
                pre_s = "$" if op in ("moving_up", "moving_down") else ""
                suf_s = "%" if op in ("moving_up_pct", "moving_down_pct") else ""
                return False, False, False, f"{pre_s}{q2(a.value):.2f}{suf_s} ({a.window_min}m)"
            rearm_thresh = a.value * (Decimal("1") - band) if band > 0 else None
            if op in ("moving_up", "moving_up_pct"):
                ref_low = min(prices[:-1])
                if ref_low <= 0:
                    return False, False, False, ""
                if op == "moving_up":
                    delta = price - ref_low
                    cond = delta >= a.value
                    rearm_ok = (delta <= rearm_thresh) if rearm_thresh is not None else (not cond)
                    tgt_txt = f"+${q2(a.value):.2f} ({a.window_min}m)"
                else:
                    delta = (price - ref_low) / ref_low * Decimal("100")
                    cond = delta >= a.value
                    rearm_ok = (delta <= rearm_thresh) if rearm_thresh is not None else (not cond)
                    tgt_txt = f"+{q2(a.value):.2f}% ({a.window_min}m)"
            else:
                ref_high = max(prices[:-1])
                if ref_high <= 0:
                    return False, False, False, ""
                if op == "moving_down":
                    delta = ref_high - price
                    cond = delta >= a.value
                    rearm_ok = (delta <= rearm_thresh) if rearm_thresh is not None else (not cond)
                    tgt_txt = f"-${q2(a.value):.2f} ({a.window_min}m)"
                else:
                    delta = (ref_high - price) / ref_high * Decimal("100")
                    cond = delta >= a.value
                    rearm_ok = (delta <= rearm_thresh) if rearm_thresh is not None else (not cond)
                    tgt_txt = f"-{q2(a.value):.2f}% ({a.window_min}m)"
            return cond, rearm_ok, True, tgt_txt

        tgt, bounds, tgt_txt, _ = resolve_alert_targets(stock, a, prev_close)

        if op in CHANNEL_OPERATORS:
            if bounds is None:
                return False, False, False, ""
            lo, hi = bounds
            if lo <= 0 or hi <= 0 or lo >= hi:
                return False, False, False, ""
            inside_now = lo <= price <= hi
            inside_prev = (lo <= prev <= hi) if prev is not None else None
            if op == "entering_channel":
                cond = bool(inside_prev is False and inside_now)
                rearm_ok = price <= lo * (1 - band) or price >= hi * (1 + band) if band > 0 else (not inside_now)
                return cond, rearm_ok, False, tgt_txt
            mid = (lo + hi) / Decimal("2")
            width = hi - lo
            max_inset = width * Decimal("0.4")
            lo_in = min(lo + min(lo * band, max_inset), mid)
            hi_in = max(hi - min(hi * band, max_inset), mid)
            rearm_inside = (lo_in <= price <= hi_in) if band > 0 else inside_now
            if op == "exiting_channel":
                cond = bool(inside_prev is True and not inside_now)
                return cond, rearm_inside, False, tgt_txt
            if op == "inside_channel":
                rearm_ok = price <= lo * (1 - band) or price >= hi * (1 + band) if band > 0 else (not inside_now)
                return inside_now, rearm_ok, True, tgt_txt
            # outside_channel
            outside_now = not inside_now
            return outside_now, rearm_inside, True, tgt_txt

        if tgt is None or tgt <= 0:
            return False, False, False, ""

        if op == "crossing":
            cond = prev is not None and ((prev < tgt <= price) or (prev > tgt >= price))
            rearm_ok = (abs(price - tgt) >= tgt * band) if band > 0 else (price != tgt)
            return cond, rearm_ok, False, tgt_txt
        if op == "crossing_up":
            cond = prev is not None and (prev < tgt <= price)
            rearm_ok = (price <= tgt * (1 - band)) if band > 0 else (price < tgt)
            return cond, rearm_ok, False, tgt_txt
        if op == "crossing_down":
            cond = prev is not None and (prev > tgt >= price)
            rearm_ok = (price >= tgt * (1 + band)) if band > 0 else (price > tgt)
            return cond, rearm_ok, False, tgt_txt
        if op == "greater_than":
            cond = price > tgt
            rearm_ok = (price <= tgt * (1 - band)) if band > 0 else (price <= tgt)
            return cond, rearm_ok, True, tgt_txt
        # less_than
        cond = price < tgt
        rearm_ok = (price >= tgt * (1 + band)) if band > 0 else (price >= tgt)
        return cond, rearm_ok, True, tgt_txt

    def _crossing_prev_outside_band(
        self,
        stock: StockConfig,
        a: Alert,
        prev: Optional[Decimal],
        prev_close: Optional[Decimal],
    ) -> bool:
        if prev is None:
            return False
        tgt, _, _, _ = resolve_alert_targets(stock, a, prev_close)
        if tgt is None or tgt <= 0:
            return False
        band = self.cfg.level_rearm_band_pct / Decimal("100")
        return (abs(prev - tgt) >= tgt * band) if band > 0 else (prev != tgt)

    def _eval_alert(
        self,
        stock: StockConfig,
        a: Alert,
        st: dict,
        rt: _Runtime,
        tick: PriceTick,
        now_utc: datetime,
        session: Session,
    ) -> Optional[AlertEvent]:
        cond, rearm_ok, needs_confirm, tgt_txt = self._eval_condition(
            stock, a, rt, tick.price, tick.prev_close, now_utc
        )
        state = st["state"]

        if state == WAIT_CROSS:
            if not cond:
                st["state"] = ARMED
            return None

        if state == DISARMED:
            if not rearm_ok:
                return None
            st["state"] = state = ARMED
            prev_for_scope = (
                rt.prev_price_by_scope.get(a.session_scope)
                if rt._scopes_seeded
                else rt.prev_price_by_scope.get(a.session_scope, rt.prev_price)
            )
            if a.operator == "crossing" and not self._crossing_prev_outside_band(
                stock, a, prev_for_scope, tick.prev_close
            ):
                return None

        if state == COOLDOWN:
            cd_until = _parse_iso_utc(st.get("cooldown_until"))
            if cd_until is not None and now_utc < cd_until:
                return None
            st["state"], st["cooldown_until"] = ARMED, None
            state = ARMED

        # ARMED
        if not cond:
            rt.confirm[a.id] = 0
            return None

        if stock.noisy and needs_confirm:
            rt.confirm[a.id] = rt.confirm.get(a.id, 0) + 1
            if rt.confirm[a.id] < 2:
                return None

        rt.confirm[a.id] = 0
        self._after_fire(a, st, now_utc)
        return self._make_event(stock, a, tick, now_utc, session, tgt_txt)

    @staticmethod
    def _after_fire(a: Alert, st: dict, now_utc: datetime) -> None:
        if a.trigger == "once":
            st["state"] = DONE
            st["cooldown_until"] = None
        elif a.trigger == "rearm":
            st["state"] = DISARMED
            st["cooldown_until"] = None
        else:  # every_time
            st["state"] = COOLDOWN
            st["cooldown_until"] = (now_utc + timedelta(minutes=a.cooldown_min)).isoformat()

    # ---- creation check --------------------------------------------------------------------
    def would_fire_now(
        self,
        stock: StockConfig,
        alert: Alert,
        price: Optional[Decimal],
        prev_close: Optional[Decimal] = None,
    ) -> bool:
        if alert.operator not in STATE_OPERATORS or price is None:
            return False
        p = _safe_dec(price)
        if p is None or p <= 0:
            return False
        tgt, bounds, _, _ = resolve_alert_targets(stock, alert, prev_close)
        if alert.operator == "greater_than":
            return tgt is not None and p > tgt
        if alert.operator == "less_than":
            return tgt is not None and p < tgt
        if bounds is None:
            return False
        lo, hi = bounds
        if lo <= 0 or hi <= 0 or lo >= hi:
            return False
        if alert.operator == "inside_channel":
            return lo <= p <= hi
        return p < lo or p > hi

    def register_alert(
        self,
        stock: StockConfig,
        alert: Alert,
        tick: Optional[PriceTick],
        now: datetime,
        choice: Optional[str] = None,
        session: Session = Session.REGULAR,
    ) -> list:
        """Register or update alert state when created/edited/enabled.
        If `would_fire_now` is True and `choice == 'wait_cross'`, sets WAIT_CROSS;
        if `choice == 'fire_now'` and the session matches `session_scope`, fires immediately."""
        now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        st = self.alert_state(stock.symbol, alert.id)
        exp_dt = None if alert.expiration == "open_ended" else _parse_iso_utc(alert.expires_at)
        if not alert.enabled:
            st.update({"state": DISABLED, "cooldown_until": None})
            return []
        if exp_dt is not None and now_utc >= exp_dt:
            st.update({"state": EXPIRED, "cooldown_until": None})
            return []
        st.update({"state": ARMED, "cooldown_until": None})
        self.runtime(stock.symbol).confirm.pop(alert.id, None)

        p = _safe_dec(getattr(tick, "price", None)) if tick is not None else None
        if tick is None or p is None or p <= 0:
            return []
        eff_pc = self.effective_prev_close(stock.symbol, tick.prev_close, now_utc)
        if not self.would_fire_now(stock, alert, p, eff_pc):
            return []
        if choice == "wait_cross":
            st["state"] = WAIT_CROSS
            return []
        if choice != "fire_now":
            raise ValueError("This condition is already met: choose Fire now or Wait for next cross.")
        if not session_matches_scope(session, alert.session_scope, self.cfg.extended_hours):
            return []
        _, _, tgt_txt, _ = resolve_alert_targets(stock, alert, eff_pc)
        self._after_fire(alert, st, now_utc)
        tick_ev = tick if eff_pc == tick.prev_close else PriceTick(
            symbol=tick.symbol,
            price=tick.price,
            prev_close=eff_pc,
            change=tick.change,
            change_pct=tick.change_pct,
            day_high=tick.day_high,
            day_low=tick.day_low,
            provider_time=tick.provider_time,
            fetched_at=tick.fetched_at,
            source=tick.source,
            pre_price=tick.pre_price,
            reg_price=tick.reg_price,
            ah_price=tick.ah_price,
            session_kind=tick.session_kind,
            company_name=tick.company_name,
        )
        return [self._make_event(stock, alert, tick_ev, now_utc, session, tgt_txt)]

    # ---- event factory ---------------------------------------------------------------------
    def _make_event(
        self,
        stock: StockConfig,
        a: Alert,
        tick: PriceTick,
        now_utc: datetime,
        session: Session,
        target_text: str,
        offline: bool = False,
    ) -> AlertEvent:
        sess_code = _SESSION_SHORT.get(session, "")
        chg_pct = _safe_dec(tick.change_pct)
        t_pc = _safe_dec(tick.prev_close)
        if chg_pct is None and t_pc and t_pc > 0:
            chg_pct = pct_distance_2dp(tick.price, t_pc)
        if chg_pct is not None:
            chg_val = q2(chg_pct)
            if chg_val == 0:
                chg_val = Decimal("0.00")
            chg_str = f"{'+' if chg_val >= 0 else ''}{chg_val:.2f}%"
        else:
            chg_str = "N/A"
        default_msg = default_alert_message(stock.symbol, a, target_text)
        tmpl = a.message.strip() or default_msg
        rendered_msg = render_alert_message(
            tmpl,
            {
                "ticker": stock.symbol,
                "price": f"{q2(tick.price):.2f}",
                "target": target_text,
                "change_pct": chg_str,
                "session": sess_code or "CLOSED",
                "time": f"{fmt_ist(now_utc)} IST",
            },
        )
        spec: CustomNotification = resolve_notification_spec(a.priority, a.custom_notification)
        op_lbl = OPERATOR_LABELS.get(a.operator, a.operator)
        cond_str = f"{op_lbl} {target_text}".strip()
        return AlertEvent(
            symbol=stock.symbol,
            alert_id=a.id,
            kind=a.operator,
            label=a.label,
            priority=a.priority,
            price=tick.price,
            time=now_utc,
            source=tick.source,
            category=stock.category,
            condition=cond_str,
            session=sess_code,
            name=a.name,
            message=rendered_msg,
            target_text=target_text,
            change_pct=chg_pct,
            data_age_s=tick.age_seconds(now_utc),
            note=a.name,
            notification=spec,
            event_id=uuid4().hex[:12],
            offline=offline,
        )
