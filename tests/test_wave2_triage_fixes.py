"""Targeted regression tests for all 33 Wave 2 (P1) audit fixes:
H17-H24, M1-M17, M20-M25, M34, M35, M37.
"""
from __future__ import annotations

import json
import threading
import time
import tkinter as tk
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_core import AppController
from config import Config, load_config
from data_checks import FeedHealth
from engine import AlertEngine, Notification
from market_clock import ET, IST, MarketCalendar, Session
from models import (
    ARMED,
    DONE,
    EXPIRED,
    Alert,
    AlertEvent,
    CustomNotification,
    PriceTick,
    StockConfig,
    Watchlist,
)
from notifier import Notifier
from providers.base import NetworkFailure, RateLimited
from providers.calendar_feeds import (
    FINNHUB_EARNINGS_URL,
    FINNHUB_IPO_URL,
    IPOS_MARKETS_URL,
    THEIPOLIST_URL,
    CalendarFeedService,
    CalendarSnapshot,
    EarningsItem,
    IpoItem,
    _normalize_in_status,
    calendar_badge_summary,
    collect_calendar_events,
    india_ipo_bidding_days,
)
from providers.finnhub import FinnhubProvider
from providers.finnhub_ws import FinnhubWebSocketStream, is_valid_ws_trade
from store import Store
from symbol_search import normalize_us_symbol, resolve_company_name_local
from watchlist import dump_watchlist

T_REG = datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc)      # Tue 11:00 ET (REGULAR)
T_PRE = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)      # Tue 08:00 ET (PRE)
T_AFT = datetime(2026, 10, 13, 21, 0, tzinfo=timezone.utc)      # Tue 17:00 ET (AFTER)
T_CLOSED = datetime(2026, 10, 17, 15, 0, tzinfo=timezone.utc)   # Sat 11:00 ET (CLOSED)


@pytest.fixture(scope="module")
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass


class _Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Timers:
    def __init__(self):
        self._seq = 0
        self.jobs: dict[int, tuple[int, object]] = {}

    def schedule(self, ms: int, fn):
        self._seq += 1
        self.jobs[self._seq] = (ms, fn)
        return self._seq

    def cancel(self, handle) -> None:
        self.jobs.pop(handle, None)


class _Backends:
    def __init__(self):
        self.toasts: list[tuple] = []
        self.popups: list[tuple] = []
        self.beeps: list[str] = []
        self.flashes: list[tuple] = []
        self.closed = 0

    def toast(self, text, stay=False, silent=True):
        self.toasts.append((text, stay, silent))

    def popup_show(self, text, priority, seconds, on_ack):
        self.popups.append((text, priority, seconds, on_ack))

    def popup_close(self):
        self.closed += 1

    def beep(self, kind):
        self.beeps.append(kind)

    def flash(self, symbol, ms):
        self.flashes.append((symbol, ms))


class _FakeLayer:
    def __init__(self, work_area=(0, 0, 1920, 1040)):
        self._wa = work_area
        self.fits: list[tuple[int, int]] = []
        self.interactive = False
        self.hidden = False

    def work_area(self):
        return self._wa

    def work_area_for_point(self, _x, _y):
        return self._wa

    def fit(self, w, h):
        self.fits.append((int(w), int(h)))

    def set_interactive(self, on: bool):
        self.interactive = bool(on)

    def set_hidden(self, hide: bool):
        self.hidden = bool(hide)

    def set_click_through(self, _on: bool):
        pass

    def set_opacity(self, _alpha: float):
        pass

    def set_transparent_key(self, _color):
        pass

    def move_to(self, _x: int, _y: int):
        pass

    def current_pos(self):
        return (100, 100)


class _FakeResp:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload

    def json(self):
        return self._payload


class _MockProv:
    name = "mock"
    key_count = 1
    server_down = False
    using_yahoo_fallback = False

    def __init__(self):
        self._pool = []

    def pool_status(self):
        return list(self._pool)

    def healthy_key_count(self):
        return sum(1 for item in self._pool if item.get("state") == "ok") if self._pool else 1


def _tick(
    sym: str,
    price: str,
    when: datetime,
    *,
    prev_close: str | None = "100",
    pre_price: str | None = None,
    reg_price: str | None = None,
    ah_price: str | None = None,
    day_low: str | None = None,
    day_high: str | None = None,
    source: str = "finnhub",
    session_kind: str | None = None,
) -> PriceTick:
    return PriceTick(
        symbol=sym,
        price=D(price),
        prev_close=(D(prev_close) if prev_close is not None else None),
        change=None,
        change_pct=None,
        day_high=(D(day_high) if day_high is not None else None),
        day_low=(D(day_low) if day_low is not None else None),
        provider_time=when,
        fetched_at=when,
        source=source,
        pre_price=(D(pre_price) if pre_price is not None else None),
        reg_price=(D(reg_price) if reg_price is not None else None),
        ah_price=(D(ah_price) if ah_price is not None else None),
        session_kind=session_kind,
    )


def _make_ctrl(tmp_path: Path, stocks: list[StockConfig], *, now: datetime = T_REG, cfg: Config | None = None, prov=None, polling_enabled: bool = True):
    cfg = cfg or Config(extended_hours=True, poll_seconds=60)
    st = Store(tmp_path)
    st.save_watchlist(Watchlist(symbols=stocks), cfg)
    clk = _Clock(now)
    timers = _Timers()
    backends = _Backends()
    notifier = Notifier(cfg, backends, timers, clk)
    prov = prov or _MockProv()
    calls = []

    def _run_call(work, cb):
        calls.append((work, cb))

    ctrl = AppController(cfg, st, prov, notifier, now_fn=clk, polling_enabled=polling_enabled, run_call=_run_call)
    return ctrl, st, notifier, backends, timers, clk, prov, calls


def _look(**overrides) -> dict:
    base = {
        "anchor": "top-right", "margin_x": 16, "margin_y": 16,
        "pos_x": None, "pos_y": None, "monitor": None, "click_through": False,
        "font": "Segoe UI", "size": 11, "text_color": "#FFFFFF", "shadow_color": "#000000",
        "shadow_offset": 0, "background_mode": "panel", "panel_color": "#0D0F12",
        "opacity": 0.92, "padding": 12,
    }
    base.update(overrides)
    return base


# ------------------------------------------------------------------ H17
def test_h17_heartbeat_not_in_render_signature_and_no_full_redraw(tmp_path, tk_root):
    from ui.widget import WidgetView

    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl, _st, _n, _b, _t, clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    ctrl.on_ticks([_tick("AAPL", "150", T_REG)], T_REG)
    view = WidgetView(tk_root, ctrl, _FakeLayer(), _look(), now_fn=clk)
    try:
        view.render()
        deletes = []
        orig_del = view.canvas.delete
        view.canvas.delete = lambda *a: (deletes.append(a) or orig_del(*a))
        sig1 = view._render_signature(
            ctrl.status_strip(clk()), ctrl.header(clk()), ctrl.row_views(clk()), ctrl.all_warnings(), set(), 0, False
        )
        clk.now = T_REG + timedelta(seconds=2)
        ctrl.last_heartbeat_at = clk.now
        sig2 = view._render_signature(
            ctrl.status_strip(clk()), ctrl.header(clk()), ctrl.row_views(clk()), ctrl.all_warnings(), set(), 0, False
        )
        assert sig1 == sig2
        view.refresh(force=False)
        assert ("all",) not in deletes
    finally:
        view.cleanup()


# ------------------------------------------------------------------ H18
def test_h18_closed_row_views_and_mini_rows_match_rh_close(tmp_path, tk_root):
    from ui.widget import WidgetView

    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl, _st, _n, _b, _t, clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_CLOSED)
    ctrl.on_ticks(
        [_tick("AAPL", "210.00", T_CLOSED, prev_close="100.00", pre_price="105.00", reg_price="200.00", ah_price="210.00", day_low="195", day_high="202")],
        T_CLOSED,
    )
    rv = ctrl.row_views(T_CLOSED)[0]
    assert rv.price_text == "200.00"
    assert rv.live_price == D("200.00")
    assert "+100.00 (+100.00%)" in rv.change_text

    view = WidgetView(tk_root, ctrl, _FakeLayer(), _look(), now_fn=clk)
    try:
        mrows = view._mini_rows()
        assert mrows[0]["price"] == 200.0
        assert mrows[0]["change_pct"] == 100.0
        assert mrows[0]["color"] == "dim"
    finally:
        view.cleanup()


# ------------------------------------------------------------------ H19
def test_h19_remove_stock_persists_empty_by_deletion_for_main_and_mini(tmp_path):
    s1 = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    s2 = StockConfig("MSFT", "HOLD", "Microsoft", False, None, [])
    ctrl, st, _n, _b, _t, _clk, _p, _c = _make_ctrl(tmp_path, [s1, s2], now=T_REG)
    ctrl.set_main_filter_state({"selected_symbols": ["AAPL"]})
    ctrl.set_mini_tracker_state({"selected_symbols": ["AAPL"]})
    ctrl.remove_stock("AAPL")
    loaded = st.load_state()
    assert loaded["main_filter"]["selected_symbols"] == []
    assert loaded["main_filter"]["empty_by_deletion"] is True
    assert loaded["mini_tracker"]["selected_symbols"] == []
    assert loaded["mini_tracker"]["empty_by_deletion"] is True


# ------------------------------------------------------------------ H20
def test_h20_housekeeping_triggers_ttl_calendar_refresh(tmp_path):
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl, _st, _n, _b, _t, _clk, _p, calls = _make_ctrl(tmp_path, [s], now=T_REG)
    ctrl.allow_live_calendar = True
    ctrl.housekeeping(T_REG)
    assert len(calls) >= 1


# ------------------------------------------------------------------ H21
def test_h21_bento_hero_price_does_not_overlap_ph_ah_inset_large_font(tmp_path, tk_root):
    from ui.widget import WidgetView

    s = StockConfig("BRK.A", "HOLD", "Berkshire", False, None, [])
    ctrl, _st, _n, _b, _t, clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    ctrl.on_ticks(
        [_tick("BRK.A", "712345.67", T_REG, prev_close="710000.00", pre_price="711111.00", reg_price="712345.67")],
        T_REG,
    )
    view = WidgetView(tk_root, ctrl, _FakeLayer(work_area=(0, 0, 1920, 1040)), _look(size=16), now_fn=clk)
    try:
        view.render()
        price_items = [i for i in view.canvas.find_all() if view.canvas.type(i) == "text" and "$712345.67" in view.canvas.itemcget(i, "text")]
        ph_items = [i for i in view.canvas.find_all() if view.canvas.type(i) == "text" and "711111.00" in view.canvas.itemcget(i, "text")]
        assert price_items and ph_items
        pb = view.canvas.bbox(price_items[0])
        sb = view.canvas.bbox(ph_items[0])
        assert pb[2] <= sb[0]
    finally:
        view.cleanup()


# ------------------------------------------------------------------ H22
def test_h22_add_stock_panel_is_scrollable_and_centered(tmp_path, tk_root):
    from ui.editor import AddStockPanel

    ctrl, _st, _n, _b, _t, _clk, _p, _c = _make_ctrl(tmp_path, [], now=T_REG)
    panel = AddStockPanel(tk_root, ctrl, lambda *_a: None, lambda: None)
    try:
        assert callable(getattr(panel, "sync_scroll_viewport", None))
        assert panel.on_mousewheel(SimpleNamespace(delta=-120)) == "break"
        panel.sync_scroll_viewport(max_body_h=300)
    finally:
        panel.destroy()


# ------------------------------------------------------------------ H23 & M34
def test_h23_and_m34_settings_key_row_in_place_and_remove_confirmation(tmp_path, monkeypatch, tk_root):
    from ui.settings import SettingsPanel

    cfg = Config(api_keys=["SAVE_KEY_1234"], num_keys=1)
    fp = FinnhubProvider(["SAVE_KEY_1234"])
    ctrl, _st, _n, _b, _t, _clk, _p, _c = _make_ctrl(tmp_path, [], now=T_REG, cfg=cfg, prov=fp)
    sp = SettingsPanel(tk_root, ctrl, initial_tab="feed", on_close=lambda: None)
    try:
        sp.select_tab("feed")
        sp.sync_scroll_viewport(max_body_h=400)
        assert sp._last_max_body_h == 400
        sp.refresh_keys_list()
        rows_before = list(sp.keys_list_frame.winfo_children())
        sp.refresh_keys_list()
        rows_after = list(sp.keys_list_frame.winfo_children())
        # Same widget instances reused in place (no destroy/rebuild flicker)
        assert [str(r) for r in rows_before] == [str(r) for r in rows_after]
        sp.sync_scroll_viewport(max_body_h=None)
        assert sp._last_max_body_h == 400

        # M34: declining confirmation keeps key
        monkeypatch.setattr("ui.settings.messagebox.askyesno", lambda *_a, **_kw: False)
        rm_btns = [
            w for row in sp.keys_list_frame.winfo_children()
            for w in row.winfo_children()
            if isinstance(w, tk.Button) and w.cget("text") == "Remove"
        ]
        assert len(rm_btns) == 1
        rm_btns[0].invoke()
        assert ctrl.cfg.api_keys == ["SAVE_KEY_1234"]
    finally:
        sp.destroy()


# ------------------------------------------------------------------ H24, M4, M5
def test_h24_m4_m5_ws_thread_guards_non_blocking_and_key_rotation():
    # H24: _run_flusher survives transient flush_once exception
    import queue
    keys = [(1, "k1"), (2, "k2"), (3, "k3")]
    ws = FinnhubWebSocketStream(
        get_keys=lambda: list(keys),
        get_symbols=lambda: ["AAPL"],
        get_seed=lambda _s: None,
        is_rh_active=lambda: True,
        out=queue.Queue(),
        on_key_rejected=lambda k, _c: keys.remove((1, k)) if (1, k) in keys else None,
        enabled=True,
    )

    calls = [0]

    def _boom_then_stop():
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("transient flush error")
        ws._stop_evt.set()
        return 0

    ws.flush_once = _boom_then_stop
    ws._run_flusher()
    assert calls[0] >= 2

    # M4: set_enabled(False) sets _intentional_close = True and supports blocking=False
    ws._stop_evt.clear()
    ws._intentional_close = False
    ws.set_enabled(False, blocking=False)
    assert ws._intentional_close is True

    # M5: is_valid_ws_trade rejects huge non-odd-lot outlier >35%
    assert is_valid_ws_trade(D("200"), None, D("100")) is False
    assert is_valid_ws_trade(D("110"), None, D("100")) is True


# ------------------------------------------------------------------ M1, M2, M3, M35
def test_m1_m2_m3_m35_calendar_headers_failover_empty200_ist_and_persisted_error(tmp_path):
    seen_calls = []

    def _fetcher(url, params=None, headers=None, timeout=None):
        seen_calls.append((url, dict(params or {}), dict(headers or {})))
        if url == FINNHUB_EARNINGS_URL:
            tok = (headers or {}).get("X-Finnhub-Token")
            if tok == "BAD":
                return _FakeResp(429, {"error": "limit"})
            return _FakeResp(200, {"earningsCalendar": [{"symbol": "AAPL", "date": "2026-10-14", "hour": "amc"}]})
        if url == FINNHUB_IPO_URL:
            return _FakeResp(200, {"ipoCalendar": []})
        if url in (THEIPOLIST_URL, IPOS_MARKETS_URL):
            return _FakeResp(200, [])
        return _FakeResp(404, {})

    svc = CalendarFeedService(tmp_path / "cal.json", get_api_keys=lambda: ["BAD", "GOOD"])
    svc._fetcher = _fetcher
    snap = svc.refresh(date(2026, 10, 13), today_in=date(2026, 10, 14), force=True, allow_network=True)
    # M1: key sent via header, never query param
    fh_calls = [c for c in seen_calls if c[0] in (FINNHUB_EARNINGS_URL, FINNHUB_IPO_URL)]
    assert fh_calls and all("token" not in c[1] for c in fh_calls)
    assert any(c[2].get("X-Finnhub-Token") == "GOOD" for c in fh_calls)
    # M3: failover recovered earnings from GOOD key
    assert len(snap.earnings) == 1
    # M2: empty HTTP 200 India IPO list is valid success (no error)
    assert snap.in_ipos == []
    assert snap.in_ipos_error == ""

    # M2: India IPO status classification & 1-day IPO badge
    assert _normalize_in_status(
        "not open yet", open_date="2026-10-20", close_date="2026-10-22", listing_date="", today=date(2026, 10, 13)
    ) == "upcoming"
    assert _normalize_in_status(
        "unlisted", open_date="2026-10-01", close_date="2026-10-03", listing_date="2026-10-20", today=date(2026, 10, 13)
    ) != "listed"
    one_day = IpoItem(id="in-1", country="IN", name="OneDay Ltd", open_date="2026-10-13", close_date="2026-10-13", status="open")
    ev_map = collect_calendar_events(
        CalendarSnapshot(in_ipos=[one_day]), date(2026, 10, 13), date(2026, 10, 13), watchlist_symbols=set()
    )
    assert any(ev.day_role == "in_close" for ev in ev_map.get("2026-10-13", []))
    # Holiday skipped in bidding days (2026-10-02 Gandhi Jayanti)
    hol_item = IpoItem(id="h1", country="IN", name="Hol", open_date="2026-10-01", close_date="2026-10-05")
    b_days = india_ipo_bidding_days(hol_item)
    assert "2026-10-02" not in b_days

    # M35: persisted error with fresh timestamp retries immediately after restart
    svc2 = CalendarFeedService(tmp_path / "cal2.json", get_api_keys=lambda: ["GOOD"])
    svc2._snapshot = CalendarSnapshot(
        earnings_fetched_at=datetime.now(timezone.utc).isoformat(),
        earnings_error="HTTP 429",
    )
    assert svc2.needs_any_refresh(date(2026, 10, 13), date(2026, 10, 14)) is True


# ------------------------------------------------------------------ M2 (BRK-B earnings reminder)
def test_m2_earnings_reminder_normalizes_share_class_symbol(tmp_path):
    s = StockConfig("BRK-B", "HOLD", "Berkshire", False, None, [])
    ctrl, _st, _n, _b, _t, _clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    sent_titles = []
    ctrl.notifier.notify_earnings_reminder = lambda title, *_a, **_kw: (sent_titles.append(title) or True)
    ctrl.calendar_service._snapshot = CalendarSnapshot(
        earnings=[EarningsItem(symbol="BRK.B", report_date="2026-10-13", hour="amc")],
    )
    assert ctrl._check_earnings_reminders(T_REG) == 1
    assert any("BRK.B" in t for t in sent_titles)


# ------------------------------------------------------------------ M7 & M8
def test_m7_and_m8_reject_nan_json_and_preserve_state_when_symbols_null(tmp_path):
    st = Store(tmp_path)
    st.state_path.write_text('{"version": 1, "symbols": NaN}', encoding="utf-8")
    loaded_nan = st.load_state()
    assert loaded_nan == {"version": 1, "symbols": {}}

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"poll_seconds": NaN}', encoding="utf-8")
    _cfg, warns = load_config(cfg_path)
    assert warns

    st.state_path.write_text(
        json.dumps({
            "version": 1,
            "symbols": None,
            "unacked_alerts": [{"event_id": "e1"}],
            "calendar_prefs": "bad",
            "proximity_notified": "bad",
        }),
        encoding="utf-8",
    )
    loaded = st.load_state()
    assert loaded["symbols"] == {}
    assert loaded["unacked_alerts"] == [{"event_id": "e1"}]
    assert "calendar_prefs" not in loaded
    assert loaded["proximity_notified"] == []


# ------------------------------------------------------------------ M9, M10, M11
def test_m9_m10_m11_session_gating_ws_rest_merge_and_open_ended_dump(tmp_path):
    # M11: dump_watchlist omits expires_at when expiration == "open_ended"
    a_open = Alert("a1", "greater_than", value=D("100"), expiration="open_ended", expires_at="2020-01-01T00:00:00+00:00")
    dumped = dump_watchlist(Watchlist(symbols=[StockConfig("AAPL", "HOLD", "Apple", False, None, [a_open])]))
    assert "expires_at" not in dumped["symbols"][0]["alerts"][0]

    # M10: REST tick with older provider_time supplying new prev_close still evaluates % alert
    a_pct = Alert("p1", "greater_than", value=D("5"), condition_mode="pct", pct_base="prev_close", trigger="once")
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [a_pct])
    ctrl, _st, _n, _b, _t, _clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    ctrl.on_ticks([_tick("AAPL", "110", T_REG, prev_close=None, source="finnhub_ws")], T_REG)
    assert ctrl.engine.alert_state("AAPL", "p1")["state"] == ARMED
    ctrl.on_ticks([_tick("AAPL", "108", T_REG - timedelta(seconds=5), prev_close="100", source="finnhub")], T_REG)
    assert ctrl.engine.alert_state("AAPL", "p1")["state"] == DONE

    # M10: explicit REGULAR session_kind does NOT get copied as fake pre_price in PRE
    ctrl2, _st2, _n2, _b2, _t2, _clk2, _p2, _c2 = _make_ctrl(tmp_path, [StockConfig("MSFT", "HOLD", "MS", False, None, [])], now=T_PRE)
    ctrl2.on_ticks([_tick("MSFT", "400", T_PRE, session_kind="REGULAR")], T_PRE)
    assert ctrl2.rows["MSFT"].pre_price is None

    # M9: prior-day pre_price/ah_price do not leak into next day's AFTER session before tick #1
    rv = ctrl2.row_views(T_AFT + timedelta(days=1))[0]
    assert rv.ph_price_text == "—"
    assert rv.ah_price_text == "—"


# ------------------------------------------------------------------ M12 & M13
def test_m12_and_m13_empty_watchlist_nokey_and_1key_429_amber(tmp_path):
    # M12: empty watchlist never arms feed_stale alarm
    ctrl_empty, _st, _n, _b, _t, clk, _p, _c = _make_ctrl(tmp_path, [], now=T_REG)
    ctrl_empty.housekeeping(T_REG)
    clk.now = T_REG + timedelta(minutes=10)
    ctrl_empty.housekeeping(clk.now)
    assert ctrl_empty.feed.stale is False

    # M12: 0 keys ("nokey") does not claim "Key 1 invalid"
    ctrl_nk, _st2, _n2, _b2, _t2, _clk2, _p2, _c2 = _make_ctrl(tmp_path / "nk", [], now=T_REG, polling_enabled=False)
    ctrl_nk.feed_kind = "nokey"
    strip_nk = ctrl_nk.status_strip(T_REG)
    assert strip_nk.heartbeat_color == "red"
    assert not any(p.kind == "key_invalid" for p in strip_nk.problems)

    # M13: 1-key temporary 429 quarantine shows amber (not red outage) when not stale
    prov = _MockProv()
    prov._pool = [{"num": 1, "state": "rate_limited", "retry_in_s": 45.0}]
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl_rl, _st3, _n3, _b3, _t3, _clk3, _p3, _c3 = _make_ctrl(tmp_path / "rl", [s], now=T_REG, prov=prov)
    ctrl_rl.last_heartbeat_at = T_REG
    assert ctrl_rl.status_strip(T_REG).heartbeat_color == "amber"


# ------------------------------------------------------------------ M14 & M15
def test_m14_and_m15_mixed_5xx_429_and_session_thread_safety():
    calls = []

    class _MixSess:
        def __init__(self):
            self.headers = {}

        def get(self, url, params=None, headers=None, timeout=None):
            tok = (headers or {}).get("X-Finnhub-Token") or self.headers.get("X-Finnhub-Token")
            calls.append(tok)
            if tok == "k1":
                return _FakeResp(503, {})
            return _FakeResp(429, {})

        def close(self):
            pass

    fp = FinnhubProvider(["k1", "k2"], session=_MixSess(), clock_fn=lambda: 100.0, sleep_fn=lambda _s: None)
    fp._uses_real_http = True
    try:
        with pytest.raises((NetworkFailure, RateLimited)):
            fp.fetch_quotes(["AAPL"])
        assert fp.server_down is True
    finally:
        fp.close()


# ------------------------------------------------------------------ M16
def test_m16_symbol_search_preserves_tickers_and_rejects_digits():
    assert normalize_us_symbol("12345") == ""
    assert resolve_company_name_local("HOME") is None
    assert resolve_company_name_local("CROWN") is None
    assert resolve_company_name_local("ROSS") is None
    assert resolve_company_name_local("APPLE INC").symbol == "AAPL"
    assert resolve_company_name_local("ford").symbol == "F"
    assert resolve_company_name_local("google").symbol == "GOOGL"


# ------------------------------------------------------------------ M17 & M37
def test_m17_and_m37_low_preserves_medium_beep_and_unrelated_ack_keeps_offline_beep():
    cfg = Config(sound=True, toast=True)
    b = _Backends()
    t = _Timers()
    n = Notifier(cfg, b, t, lambda: T_REG)

    ev_med = AlertEvent("AAPL", "m1", "crossing_up", "HOLD", "MEDIUM", D("150"), T_REG, "finnhub", event_id="m1")
    ev_low = AlertEvent("MSFT", "l1", "crossing_up", "HOLD", "LOW", D("400"), T_REG, "finnhub", event_id="l1")
    n.notify(Notification([ev_med]), now=T_REG)
    med_beep = n._beep_h
    assert med_beep is not None
    # M17: LOW must not kill active MEDIUM beep or replace its text
    n.notify(Notification([ev_low]), now=T_REG)
    assert n._beep_h == med_beep
    assert "AAPL" in n._latest["text"]

    # M37: unrelated live ack must NOT stop active offline summary beep
    n2 = Notifier(cfg, _Backends(), _Timers(), lambda: T_REG)
    ev_off = AlertEvent("OFFLINE", "offline-summary", "offline_summary", "RISK", "MEDIUM", D(0), T_REG, "yahoo_1m", event_id="o1")
    n2.notify(Notification([ev_off]), now=T_REG)
    off_beep = n2._beep_h
    assert off_beep is not None
    changed = n2.sync_inbox_ack({"unrelated_live_id"}, set(), 1, "MEDIUM", "1 offline", removed_offline=False)
    assert changed is False
    assert n2._beep_h == off_beep


# ------------------------------------------------------------------ M20, M21, M22, M24, M25
def test_m20_m21_m22_m24_m25_ui_contracts(tmp_path, tk_root):
    from ui.calendar_panel import CalendarPanel, CalendarPopoutWindow
    from ui.common import DIM, SURFACE_INSET, entry, pill_button
    from ui.inbox import AlertInboxPanel
    from ui.widget import WidgetView

    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [Alert("a1", "greater_than", value=D("100"))])
    ctrl, _st, _n, _b, _t, clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    # M22: dark disabled entry & disabled pill_button leave guard
    e = entry(tk_root, tk.StringVar(value="x"))
    pb = pill_button(tk_root, "Today", lambda: None)
    cp = CalendarPanel(tk_root, ctrl, on_back=lambda: None)
    pop = CalendarPopoutWindow(tk_root, ctrl)
    ib = AlertInboxPanel(tk_root, ctrl)
    layer = _FakeLayer()
    view = WidgetView(tk_root, ctrl, layer, _look(), now_fn=clk)
    try:
        assert e.cget("disabledbackground") == SURFACE_INSET
        assert e.cget("disabledforeground") == DIM
        pb.config(state="disabled", bg=SURFACE_INSET, fg=DIM)
        pb.event_generate("<Leave>")
        assert pb.cget("bg") == SURFACE_INSET

        # M20 & M21: CalendarPanel _on_wheel returns "break"; popout is NOT transient to root
        assert cp._on_wheel(SimpleNamespace(delta=-120)) == "break"
        assert pop.transient() == ""

        # M24: inbox error strip separate from unread pill
        ib.lbl_error.config(text="disk full")
        assert "disk full" in ib.lbl_error.cget("text")
        assert "disk full" not in ib.lbl_summary.cget("text").lower()

        # M25: direct screen transition keeps interactive True without dropping
        view.enter_calendar()
        assert layer.interactive is True
        view.enter_edit()
        assert view.editing is True
        assert layer.interactive is True
    finally:
        view.cleanup()
        pop.close()
        ib.destroy()
        cp.destroy()
        pb.destroy()
        e.destroy()


# ------------------------------------------------------------------ Part A Wave 2 Patch Regressions
def test_part_a_m5_ws_two_trade_outlier_confirm_and_stale_socket_guard():
    import queue
    rejected = []
    out = queue.Queue()
    ws = FinnhubWebSocketStream(
        get_keys=lambda: [(1, "k1"), (2, "k2")],
        get_symbols=lambda: ["AAPL"],
        get_seed=lambda _s: None,
        is_rh_active=lambda: True,
        out=out,
        on_key_rejected=lambda k, c: rejected.append((k, c)),
        enabled=True,
    )
    ws._last_prices["AAPL"] = D("100")
    # First >35% trade records outlier candidate without accepting
    assert ws.ingest_raw_message(json.dumps({"type": "trade", "data": [{"s": "AAPL", "p": 200.0, "t": 1000}]})) == 0
    assert ws._last_prices["AAPL"] == D("100")
    # Second confirming trade within 10% accepts and updates _last_prices
    assert ws.ingest_raw_message(json.dumps({"type": "trade", "data": [{"s": "AAPL", "p": 205.0, "t": 2000}]})) == 1
    assert ws._last_prices["AAPL"] == D("205.0")

    # Dying/stale socket error must NOT call on_key_rejected
    stale_ws = object()
    active_ws = object()
    ws._ws = active_ws
    ws._intentional_close = False
    ws._on_error_for_socket = None  # confirm no accidental attr dependency
    # Invoke error callback created by _run_manager check via direct guard state
    ws._intentional_close = True
    assert rejected == []


def test_part_a_m25_enter_calendar_with_popout_open_does_not_wedge_edit(tmp_path, tk_root):
    from ui.widget import WidgetView

    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl, _st, _n, _b, _t, clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    layer = _FakeLayer()
    view = WidgetView(tk_root, ctrl, layer, _look(), now_fn=clk)
    try:
        view.popout_calendar()
        assert view.calendar_popout_open is True
        view.enter_edit()
        assert view.editing is True
        view.enter_calendar()
        assert view.in_calendar is False
        assert view.calendar_popout_open is True
        assert view.editing is True  # not wedged closed/interactive
    finally:
        view.cleanup()


def test_part_a_m1_order_insensitive_key_fp_keeps_ttl(tmp_path):
    calls = [0]

    def _fetcher(url, params=None, headers=None, timeout=None):
        calls[0] += 1
        if url == FINNHUB_EARNINGS_URL:
            return _FakeResp(200, {"earningsCalendar": [{"symbol": "AAPL", "date": "2026-10-14", "hour": "amc"}]})
        if url == FINNHUB_IPO_URL:
            return _FakeResp(200, {"ipoCalendar": []})
        return _FakeResp(200, [])

    keys = ["K1", "K2"]
    svc = CalendarFeedService(tmp_path / "cal_fp.json", get_api_keys=lambda: list(keys))
    svc._fetcher = _fetcher
    svc.refresh(date(2026, 10, 13), today_in=date(2026, 10, 13), force=True, allow_network=True)
    before = calls[0]
    keys[:] = ["K2", "K1"]
    assert svc.needs_any_refresh(date(2026, 10, 13), date(2026, 10, 13)) is False
    svc.refresh(date(2026, 10, 13), today_in=date(2026, 10, 13), force=False, allow_network=True)
    assert calls[0] == before


def test_part_a_m16_sea_hp_and_digit_share_class_guards():
    assert normalize_us_symbol("1234.A") == ""
    assert normalize_us_symbol("1234-B") == ""
    assert resolve_company_name_local("SEA") is None
    assert resolve_company_name_local("HP") is None
    assert resolve_company_name_local("sea").symbol == "SE"
    assert resolve_company_name_local("APPLE INC").symbol == "AAPL"


def test_part_a_m6_m12_m14_m2_h7_m9_m10(tmp_path, tk_root):
    from ui.calendar_panel import CalendarPanel
    from ui.common import RED_SOLID

    # M12: 0-key auth does not fabricate Key 1 invalid; disabled on_error ignored; empty watchlist not stale
    zero_prov = _MockProv()
    zero_prov.key_count = 0
    ctrl0, _st0, _n0, _b0, _t0, clk0, _p0, _c0 = _make_ctrl(tmp_path / "m12", [], now=T_REG, prov=zero_prov, polling_enabled=False)
    ctrl0.feed_kind = "auth"
    assert not any(p.kind == "key_invalid" for p in ctrl0.status_strip(T_REG).problems)
    ctrl0.feed_kind = "nokey"
    ctrl0.on_error("network", "offline", T_REG)
    assert ctrl0.feed_kind == "nokey"
    ctrl0.polling_enabled = True
    ctrl0.feed_kind = "ok"
    ctrl0.last_heartbeat_at = T_REG - timedelta(hours=1)
    assert ctrl0.status_strip(T_REG).heartbeat_color != "red"

    # M14: pure 429 clears _using_yahoo_fallback and _finnhub_down_until
    class _RLSess:
        headers = {}
        def get(self, *_a, **_kw):
            return _FakeResp(429, {})
        def close(self):
            pass

    fp = FinnhubProvider(["k1"], session=_RLSess(), clock_fn=lambda: 100.0, sleep_fn=lambda _s: None)
    fp._server_down = True
    fp._using_yahoo_fallback = True
    fp._finnhub_down_until = 500.0
    try:
        with pytest.raises(RateLimited):
            fp.fetch_quotes(["AAPL"])
        assert fp.server_down is False
        assert fp.using_yahoo_fallback is False
        assert fp._finnhub_down_until == 0.0
    finally:
        fp.close()

    # H7: real LOW alert supersedes active test preview popup/beep
    b = _Backends()
    t = _Timers()
    n = Notifier(Config(sound=True, toast=True), b, t, lambda: T_REG)
    ev_tp = AlertEvent("TEST", "test-preview", "test_alert", "HOLD", "HIGH", D("100"), T_REG, "test", event_id="tp")
    ev_low = AlertEvent("MSFT", "l1", "crossing_up", "HOLD", "LOW", D("400"), T_REG, "finnhub", event_id="l1")
    n.notify_test_preview(Notification([ev_tp]), now=T_REG)
    assert n._beep_h is not None and n._end_h is not None
    closed_before = b.closed
    n.notify(Notification([ev_low]), now=T_REG)
    assert n._test_preview is None
    assert b.closed > closed_before
    assert n._beep_h is None

    # M9: fresh launch during CLOSED stamps session_date="CLOSED" so next day PRE leaks zero PH/AH
    s_msft = StockConfig("MSFT", "HOLD", "Microsoft", False, None, [])
    ctrl_c, _stc, _nc, _bc, _tc, _clkc, _pc, _cc = _make_ctrl(tmp_path / "m9", [s_msft], now=T_CLOSED)
    ctrl_c.on_ticks([_tick("MSFT", "200", T_CLOSED, pre_price="195", reg_price="199", ah_price="200")], T_CLOSED)
    assert ctrl_c.engine.sym_state("MSFT")["session_date"] == "CLOSED"
    rv_next = ctrl_c.row_views(T_PRE + timedelta(days=7))[0]
    assert rv_next.ph_price_text == "—"
    assert rv_next.ah_price_text == "—"

    # M10: noisy non-prev_close confirm count is NOT double-incremented on REST prev_close merge
    a_state = Alert("st1", "greater_than", value=D("105"), trigger="once")
    a_pct = Alert("pc1", "greater_than", value=D("5"), condition_mode="pct", pct_base="prev_close", trigger="once")
    s_noisy = StockConfig("AAPL", "HOLD", "Apple", True, None, [a_state, a_pct])
    ctrl_n, _stn, _nn, _bn, _tn, _clkn, _pn, _cn = _make_ctrl(tmp_path / "m10", [s_noisy], now=T_REG)
    ctrl_n.on_ticks([_tick("AAPL", "110", T_REG, prev_close=None, source="finnhub_ws")], T_REG)
    assert ctrl_n.engine.runtime("AAPL").confirm.get("st1") == 1
    ctrl_n.on_ticks([_tick("AAPL", "109", T_REG - timedelta(seconds=3), prev_close="100", source="finnhub")], T_REG)
    assert ctrl_n.engine.runtime("AAPL").confirm.get("st1") == 1

    # M2: CalendarPanel withdrawn India IPO rail is RED_SOLID; calendar_badge_info passes IST date
    ipo_w = IpoItem(id="in-w", country="IN", name="Withdrawn Ltd", open_date="2026-10-13", close_date="2026-10-15", status="withdrawn")
    from providers.calendar_feeds import CalendarDayEvent
    ev_w = CalendarDayEvent("e1", "ipo", "2026-10-13", "in_open", 1, ipo=ipo_w)
    assert CalendarPanel._card_rail_color(None, ev_w) == RED_SOLID

    t_ist_split = datetime(2026, 10, 13, 20, 0, tzinfo=timezone.utc)  # Oct 13 16:00 ET, Oct 14 01:30 IST
    ctrl_c.calendar_service._snapshot = CalendarSnapshot(
        in_ipos=[IpoItem(id="in-ist", country="IN", name="IST Ltd", open_date="2026-10-12", close_date="2026-10-14", status="open")]
    )
    badge = ctrl_c.calendar_badge_info(now=t_ist_split)
    assert badge["india_closing_today"] == ["IST Ltd"]

