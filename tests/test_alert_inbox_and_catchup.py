"""Tests for Item 6.1: Unacknowledged Alerts Inbox + Async Offline (Laptop-Closed) Catch-Up."""
from __future__ import annotations

import json
import os
import queue
import threading
import tkinter as tk
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dc

import pytest

from app_core import AppController
from config import Config
from market_clock import MarketCalendar, Session
from models import Alert, OHLCBar, StockConfig, TradeInfo, Watchlist
from notifier import Notifier, NullBackends
from providers.finnhub import FinnhubProvider
from providers.mock import MockProvider
from scheduler import Scheduler
from store import Store
from conftest import tick


T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)   # 11:00 ET (RH)
T_PRE = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)  # 08:00 ET (PH)


class FakeTimers:
    def __init__(self):
        self.items = []
        self._seq = 0

    def schedule(self, ms, fn):
        self._seq += 1
        self.items.append((self._seq, ms, fn, False))
        return self._seq

    def cancel(self, handle):
        for i, item in enumerate(self.items):
            if item[0] == handle:
                self.items[i] = (item[0], item[1], item[2], True)


class BarMockProvider(MockProvider):
    def __init__(self, quotes=None, bars=None, fail=False):
        super().__init__(quotes or {"NVDA": [149]})
        self._bars = bars or {}
        self.fail = fail
        self.fetch_bar_calls = []

    def fetch_intraday_bars(self, symbols: list, since: datetime, until: datetime) -> dict:
        self.fetch_bar_calls.append((list(symbols), since, until, threading.current_thread().name))
        if self.fail:
            raise RuntimeError("simulated network blip")
        return {s: list(self._bars.get(s, [])) for s in symbols if s in self._bars}


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self.text = json.dumps(payload)


class _FakeSession:
    def __init__(self, by_symbol: dict):
        self.by_symbol = by_symbol
        self.calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        sym = url.rsplit("/", 1)[-1]
        resp = self.by_symbol.get(sym)
        if resp is None:
            return _FakeResponse(404, {})
        if isinstance(resp, Exception):
            raise resp
        return resp

    def close(self):
        pass


def _make_stock(
    symbol="NVDA",
    alerts=None,
    trade=None,
):
    return StockConfig(
        symbol=symbol,
        nickname="Nvidia",
        category="BUY",
        alerts=list(alerts or []),
        trade=trade,
    )


def _bar(ts: datetime, o, h, l, c, prev_close=None, symbol="NVDA") -> OHLCBar:
    return OHLCBar(
        symbol=symbol,
        time=ts,
        open=Dc(str(o)),
        high=Dc(str(h)),
        low=Dc(str(l)),
        close=Dc(str(c)),
        prev_close=Dc(str(prev_close)) if prev_close is not None else None,
        source="yahoo_1m",
    )


# --------------------------------------------------------------------------- Yahoo 1m provider
def test_yahoo_fetch_intraday_bars_parses_ohlc_filters_window_and_never_sends_finnhub_key():
    prov = FinnhubProvider(api_key="FINNHUB_SECRET_KEY_XYZ", now_fn=lambda: T0)
    t_before = int((T0 - timedelta(minutes=10)).timestamp())
    t_b1 = int((T0 - timedelta(minutes=3)).timestamp())
    t_b2 = int((T0 - timedelta(minutes=1)).timestamp())
    t_after = int((T0 + timedelta(minutes=1)).timestamp())

    fake_yahoo = _FakeSession({
        "NVDA": _FakeResponse(200, {
            "chart": {
                "result": [{
                    "meta": {"chartPreviousClose": 145.0},
                    "timestamp": [t_before, t_b1, t_b2, t_after],
                    "indicators": {
                        "quote": [{
                            "open": [146.0, 148.0, 150.0, 155.0],
                            "high": [147.0, 151.5, 152.0, 156.0],
                            "low": [145.5, 147.5, 149.0, 154.0],
                            "close": [146.5, 149.0, 150.5, 155.5],
                        }]
                    },
                }]
            }
        }),
        "FAIL": RuntimeError("timeout"),
    })
    prov._yahoo_s = fake_yahoo
    prov._uses_real_http = True

    bars = prov.fetch_intraday_bars(["NVDA", "FAIL"], T0 - timedelta(minutes=5), T0)
    assert list(bars.keys()) == ["NVDA"]
    assert len(bars["NVDA"]) == 2
    assert bars["NVDA"][0].high == Dc("151.5")
    assert bars["NVDA"][0].low == Dc("147.5")
    assert bars["NVDA"][0].prev_close == Dc("145")
    assert bars["NVDA"][1].close == Dc("150.5")
    for _url, _params, hdrs in fake_yahoo.calls:
        assert "X-Finnhub-Token" not in hdrs

    # All-fail transport raises NetworkFailure so controller preserves catch-up window
    from providers.base import NetworkFailure
    with pytest.raises(NetworkFailure):
        prov.fetch_intraday_bars(["FAIL"], T0 - timedelta(minutes=5), T0)


# --------------------------------------------------------------------------- Engine offline bars
def test_engine_offline_bars_catches_intrabar_high_and_deduplicates_with_peak_price():
    cfg = Config()
    cal = MarketCalendar()
    from engine import AlertEngine

    a_cross = Alert(id="a1", operator="crossing_up", condition_mode="price", value=Dc("150"),
                    trigger="once", priority="HIGH", session_scope="all")
    a_gt = Alert(id="a2", operator="greater_than", condition_mode="price", value=Dc("150"),
                 trigger="every_time", cooldown_min=1, priority="MEDIUM", session_scope="all")
    stock = _make_stock(alerts=[a_cross, a_gt])
    eng = AlertEngine(cfg)
    eng.sym_state("NVDA")["last_price"] = "147.00"

    bars = [
        _bar(T0 - timedelta(minutes=4), 148, 151.20, 147.80, 149.10),  # intra-min spike above 150
        _bar(T0 - timedelta(minutes=2), 149, 154.60, 148.90, 153.00),  # higher offline peak
        _bar(T0 - timedelta(minutes=1), 153, 153.50, 148.50, 148.80),  # drifted back below 150
    ]
    evs = eng.evaluate_offline_bars(stock, bars, cal, T0)
    assert len(evs) == 2
    by_id = {e.alert_id: e for e in evs}
    assert by_id["a1"].offline is True
    assert by_id["a1"].peak_price == Dc("154.60")
    assert by_id["a2"].peak_price == Dc("154.60")
    assert eng.alert_state("NVDA", "a1")["state"] == "DONE"
    assert by_id["a1"].time == T0 - timedelta(minutes=4)


def test_engine_offline_bars_respects_session_scope_and_downside_peak():
    cfg = Config()
    cal = MarketCalendar()
    from engine import AlertEngine

    a_reg = Alert(id="r1", operator="less_than", condition_mode="price", value=Dc("145"),
                  trigger="once", priority="HIGH", session_scope="regular")
    a_all = Alert(id="r2", operator="less_than", condition_mode="price", value=Dc("145"),
                  trigger="once", priority="MEDIUM", session_scope="all")
    stock = _make_stock(alerts=[a_reg, a_all])
    eng = AlertEngine(cfg)

    bars = [
        _bar(T_PRE - timedelta(minutes=2), 146, 146.5, 142.10, 144.0),  # PH dip below 145
        _bar(T_PRE - timedelta(minutes=1), 144, 144.2, 141.30, 143.0),
    ]
    evs = eng.evaluate_offline_bars(stock, bars, cal, T_PRE)
    assert [e.alert_id for e in evs] == ["r2"]
    assert evs[0].peak_price == Dc("141.30")
    assert eng.alert_state("NVDA", "r1")["state"] == "ARMED"
    assert eng.alert_state("NVDA", "r2")["state"] == "DONE"


def test_engine_offline_peak_respects_session_scope():
    cfg = Config()
    cal = MarketCalendar()
    from engine import AlertEngine

    # Regular-only alert triggers during RH at 151, must NOT update peak from later AH spike (158)
    a_reg = Alert(id="reg_pk", operator="crossing_up", condition_mode="price", value=Dc("150"),
                  trigger="once", priority="HIGH", session_scope="regular")
    stock = _make_stock(alerts=[a_reg])
    eng = AlertEngine(cfg)
    eng.sym_state("NVDA")["last_price"] = "148.00"
    t_ah = datetime(2026, 10, 14, 21, 0, tzinfo=timezone.utc)   # 17:00 ET (AH)
    bars = [
        _bar(T0, 149, 152.00, 148.50, 151.00),                   # RH: peak 152.00
        _bar(t_ah, 151, 158.00, 150.50, 157.00),                 # AH: outside regular scope
    ]
    evs = eng.evaluate_offline_bars(stock, bars, cal, t_ah + timedelta(minutes=1))
    assert len(evs) == 1
    assert evs[0].peak_price == Dc("152.00")


# --------------------------------------------------------------------------- Controller + Notifier
def test_live_ack_clears_inbox_while_timeout_keeps_afk_alert(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="a1", operator="greater_than", condition_mode="price", value=Dc("150"),
               trigger="once", priority="MEDIUM")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)

    clock = [T0]
    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: clock[0])
    ctrl = AppController(cfg, st, MockProvider({"NVDA": [151]}), notifier, now_fn=lambda: clock[0])

    # Fire live alert -> enters inbox & active notification
    ctrl.on_ticks([tick("151.00", "NVDA", clock[0], 148)], clock[0])
    assert ctrl.unacked_summary() == {"total": 1, "offline": 0, "live": 1}

    # Simulate Alt+A / Ack -> clears live card from Inbox
    assert notifier.acknowledge_latest() is True
    assert ctrl.unacked_summary() == {"total": 0, "offline": 0, "live": 0}

    # Add a second alert and let popup time out without Ack -> remains in Inbox (AFK case)
    clock[0] += timedelta(minutes=1)
    a2 = Alert(id="a2", operator="less_than", condition_mode="price", value=Dc("149"),
               trigger="once", priority="MEDIUM")
    ctrl.save_alert("NVDA", a2, choice="wait_cross")
    ctrl.on_ticks([tick("148.00", "NVDA", clock[0], 150)], clock[0])
    assert ctrl.unacked_summary() == {"total": 1, "offline": 0, "live": 1}
    notifier._end_popup()
    assert ctrl.unacked_summary() == {"total": 1, "offline": 0, "live": 1}


def test_async_offline_catchup_via_scheduler_option_a_and_2a_rearm_and_privacy(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="off1", operator="crossing_up", condition_mode="price", value=Dc("150"),
               trigger="once", priority="HIGH", session_scope="all")
    stock = _make_stock(
        alerts=[a1],
        trade=TradeInfo(shares=Dc("25"), buy_price=Dc("123.45"), fees=Dc("4.99")),
    )
    st.save_watchlist(Watchlist(symbols=[stock]), cfg)
    # Persist prior state with last_active_at 10 minutes before T0
    last_seen = (T0 - timedelta(minutes=10)).isoformat()
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "147.00", "alerts": {}}},
                   "last_active_at": last_seen, "unacked_alerts": []})

    bars = [
        _bar(T0 - timedelta(minutes=6), 148, 151.00, 147.50, 149.20),
        _bar(T0 - timedelta(minutes=3), 149, 155.25, 148.80, 149.50),
    ]
    prov = BarMockProvider(bars={"NVDA": bars})
    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: T0)
    q_in = queue.Queue()
    sched = Scheduler(prov, lambda: ["NVDA"], q_in, cfg, now_fn=lambda: T0)
    ctrl = AppController(cfg, st, prov, notifier, run_call=sched.run_call, now_fn=lambda: T0)

    started = ctrl.start_offline_catchup(T0)
    assert started is True

    # Wait briefly for worker thread to push ("call", cb, res, exc) onto queue, then drain on main thread
    deadline = threading.Event()
    for _ in range(40):
        if not q_in.empty():
            break
        deadline.wait(0.025)
    assert not q_in.empty()
    ctrl.drain(q_in)

    # Worker executed off MainThread
    assert prov.fetch_bar_calls
    assert prov.fetch_bar_calls[0][3] != threading.current_thread().name

    # Option A: ONE summary notification fired; dismissing it MUST NOT ack offline cards in 6.1
    assert notifier._latest is not None
    assert "offline" in notifier._latest["text"].lower()
    assert notifier.acknowledge_latest() is True
    summary = ctrl.unacked_summary()
    assert summary == {"total": 1, "offline": 1, "live": 0}

    recs = ctrl.unacked_alerts("offline")
    assert len(recs) == 1
    assert recs[0]["peak_price"] == "155.25"
    assert recs[0]["can_rearm"] is True
    assert recs[0]["alert_status"] == "Triggered"

    # Privacy: no trade cost basis / shares leaked into state unacked_alerts or alerts_log.jsonl
    raw_state = st.state_path.read_text(encoding="utf-8")
    raw_log = st.alert_log_path.read_text(encoding="utf-8")
    for text in (raw_state, raw_log):
        assert "123.45" not in text
        assert "4.99" not in text
        assert "buy_price" not in text
        assert "shares" not in text

    # Persistence across controller reload
    ctrl2 = AppController(cfg, Store(tmp_path), prov, Notifier(cfg, NullBackends(), FakeTimers(), lambda: T0), now_fn=lambda: T0)
    assert ctrl2.unacked_summary() == {"total": 1, "offline": 1, "live": 0}

    # Option 2A: 1-click Re-arm resets DONE -> ARMED/WAIT_CROSS cleanly
    assert ctrl2.rearm_alert("NVDA", "off1", now=T0) is True
    assert ctrl2.engine.alert_state("NVDA", "off1")["state"] in ("ARMED", "WAIT_CROSS")
    assert ctrl2.unacked_alerts("offline")[0]["can_rearm"] is False

    # Per-card Ack clears it cleanly
    assert ctrl2.acknowledge_alert(recs[0]["event_id"]) is True
    assert ctrl2.unacked_summary() == {"total": 0, "offline": 0, "live": 0}


def test_inbox_ack_silences_active_notifier_alarm_and_pill(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="h1", operator="greater_than", condition_mode="price", value=Dc("150"),
               trigger="once", priority="HIGH")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)

    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: T0)
    ctrl = AppController(cfg, st, MockProvider({"NVDA": [151]}), notifier, now_fn=lambda: T0)
    ctrl.on_ticks([tick("151.00", "NVDA", T0, 148)], T0)
    assert notifier._latest is not None and not notifier._latest["acked"]
    rec = ctrl.unacked_alerts("live")[0]

    assert ctrl.acknowledge_alert(rec["event_id"]) is True
    assert notifier._latest["acked"] is True
    assert ctrl.unacked_summary() == {"total": 0, "offline": 0, "live": 0}


def test_wake_catchup_network_failure_preserves_pending_and_retries_on_next_tick(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="w1", operator="greater_than", condition_mode="price", value=Dc("150"),
               trigger="once", priority="HIGH", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)
    last_seen = (T0 - timedelta(minutes=15)).isoformat()
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "148.00", "alerts": {}}},
                   "last_active_at": last_seen, "unacked_alerts": []})

    prov = BarMockProvider(bars={"NVDA": [_bar(T0 - timedelta(minutes=3), 149, 154.0, 148.5, 149.2)]}, fail=True)
    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: T0)
    polls = []
    q_in = queue.Queue()
    sched = Scheduler(prov, lambda: ["NVDA"], q_in, cfg, now_fn=lambda: T0)
    ctrl = AppController(cfg, st, prov, notifier, run_call=sched.run_call,
                         poll_now=lambda: polls.append(1), now_fn=lambda: T0)

    ctrl.on_wake(T0)
    assert polls == [1]
    assert ctrl._catchup_in_flight is True

    ev = threading.Event()
    for _ in range(40):
        if not q_in.empty():
            break
        ev.wait(0.025)
    assert not q_in.empty()
    ctrl.drain(q_in)
    assert ctrl._catchup_in_flight is False
    # Failed wake fetch preserves _pending_catchup_since and does not overwrite last_active_at
    assert ctrl._pending_catchup_since is not None
    assert ctrl.unacked_summary() == {"total": 0, "offline": 0, "live": 0}

    # Next successful live tick automatically retries offline catch-up once network recovers
    prov.fail = False
    t_next = T0 + timedelta(seconds=15)
    ctrl.on_ticks([tick("149.20", "NVDA", t_next, 148)], t_next)
    for _ in range(40):
        if not q_in.empty():
            break
        ev.wait(0.025)
    assert not q_in.empty()
    ctrl.drain(q_in)
    assert ctrl._pending_catchup_since is None
    assert ctrl.unacked_summary() == {"total": 1, "offline": 1, "live": 0}


def test_main_relaunch_self_builds_detached_popen_cmd(monkeypatch):
    import main as main_mod

    captured = {}

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        captured["kw"] = kw
        return "PROC"

    monkeypatch.setattr(main_mod.subprocess, "Popen", fake_popen)
    res = main_mod.relaunch_self(argv=["--mock"], executable="C:/py/pythonw.exe")
    assert res == "PROC"
    assert captured["cmd"][0] == "C:/py/pythonw.exe"
    assert captured["cmd"][1].endswith("main.py")
    assert captured["cmd"][2:] == ["--mock"]
    assert captured["kw"]["close_fds"] is True


# --------------------------------------------------------------------------- UI Integration
@pytest.mark.skipif(not os.environ.get("DISPLAY") and os.name != "nt", reason="needs a display")
def test_ui_inbox_dialog_widget_badge_and_mini_tracker(tmp_path):
    from test_ui_smoke import FakeLayer
    from ui.common import TkTimers
    from ui.inbox import AlertInboxPanel
    from ui.widget import WidgetView

    root = None
    for _ in range(5):
        try:
            root = tk.Tk()
            break
        except tk.TclError:
            import time
            time.sleep(0.05)
    if root is None:
        root = tk.Tk()
    root.withdraw()
    try:
        st = Store(tmp_path)
        cfg = Config()
        a_off = Alert(id="off1", operator="crossing_up", condition_mode="price", value=Dc("150"),
                      trigger="once", priority="HIGH", session_scope="all")
        a_live = Alert(id="live1", operator="less_than", condition_mode="price", value=Dc("147"),
                       trigger="once", priority="MEDIUM", session_scope="all")
        st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a_off, a_live])]), cfg)
        last_seen = (T0 - timedelta(minutes=10)).isoformat()
        st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "147.00", "alerts": {}}},
                       "last_active_at": last_seen, "unacked_alerts": []})

        bars = [_bar(T0 - timedelta(minutes=4), 148, 153.40, 147.50, 149.10)]
        prov = BarMockProvider(quotes={"NVDA": [146.50]}, bars={"NVDA": bars})
        notifier = Notifier(cfg, NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(cfg, st, prov, notifier, now_fn=lambda: T0)
        ctrl.start_offline_catchup(T0)
        ctrl.on_ticks([tick("146.50", "NVDA", T0, 147)], T0)

        layer = FakeLayer()
        restarts = []
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0, request_restart=lambda: restarts.append(1))
        view.render()

        # Header badge drawn to the LEFT of Mini without breaking card_polys or gear > mini
        c = view.canvas
        badge_bbox = c.bbox("status_inbox_badge")
        mini_bbox = c.bbox("status_mini_tracker")
        gear_bbox = c.bbox("status_settings_gear")
        assert badge_bbox is not None
        assert badge_bbox[2] <= mini_bbox[0]
        assert gear_bbox[0] > mini_bbox[2]
        assert any(c.itemcget(i, "text") == "2" for i in c.find_withtag("status_inbox_badge")
                   if c.type(i) == "text")

        # Edit Mode Alerts (2) appears before Quit / Exit edit mode; Restart (↻) sits in bottom-right footer
        view.enter_edit()
        assert "Alerts (2)" in view.panel.btn_alerts.cget("text")
        top_frame = view.panel.btn_alerts.master
        assert top_frame.winfo_children()[-1].cget("text") == "Exit edit mode"
        assert view.panel.btn_restart.master is not top_frame
        assert view.panel.btn_restart.cget("text") == "Restart"
        assert str(view.panel.btn_restart.cget("image")) != ""
        view.panel.btn_restart.invoke()
        assert restarts == [1]
        view.exit_edit()

        # Mini Tracker left inbox button shows 🔔 1 after live1 is acked while off1 persists
        notifier.acknowledge_latest()
        root.update()
        view.toggle_mini()
        root.update_idletasks()
        assert view.mini is not None
        assert view.mini.inbox_btn.cget("text").strip() == "1"
        assert str(view.mini.inbox_btn.cget("image")) != ""

        # Open simplified AlertInboxPanel (in-widget, no filter bar) + 1-click Re-arm + scroll lock
        view.open_alert_inbox()
        root.update()
        dlg = view.inbox_dlg
        assert isinstance(dlg, AlertInboxPanel) and dlg.winfo_exists()
        assert not hasattr(dlg, "_filter_btns")
        assert len(dlg.cards) == 1
        assert dlg.yview if hasattr(dlg, "yview") else dlg.canvas.yview() == (0.0, 1.0)
        assert not dlg.sb.winfo_manager()

        # Wheel scroll while short/empty does not move banner/content
        class _WheelEv:
            delta = -120
        dlg._on_wheel(_WheelEv())
        assert dlg.canvas.yview() == (0.0, 1.0)

        # Clicking Re-arm resets DONE -> ARMED/WAIT_CROSS cleanly
        assert "rearm" in dlg.cards[0]["buttons"]
        dlg.cards[0]["buttons"]["rearm"].invoke()
        root.update_idletasks()
        assert ctrl.engine.alert_state("NVDA", "off1")["state"] in ("ARMED", "WAIT_CROSS")

        # Clicking Edit closes topmost Inbox and opens Edit Mode on stock
        dlg.cards[0]["buttons"]["edit"].invoke()
        root.update_idletasks()
        assert view.inbox_dlg is None
        assert view.editing and view.panel.open_symbol == "NVDA"
        view.exit_edit()

        # Reopen Inbox, Ack All clears cards and hides scrollbar cleanly
        view.open_alert_inbox()
        root.update()
        dlg = view.inbox_dlg
        dlg._ack_all()
        root.update_idletasks()
        assert len(dlg.cards) == 0
        assert not dlg.sb.winfo_manager()
        assert dlg.canvas.yview() == (0.0, 1.0)
        assert str(dlg.btn_ack_all.cget("state")) == "disabled"

        # Privacy hide closes Inbox cleanly
        view.set_hidden(True)
        assert view.inbox_dlg is None
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


# --------------------------------------------------------------------------- Wave 1 P0 Regressions
def test_c1_sleep_wake_on_ticks_before_housekeeping_triggers_catchup(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="c1a", operator="crossing_up", condition_mode="price", value=Dc("150"),
               trigger="once", priority="HIGH", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)
    t_sleep = T0 - timedelta(minutes=20)
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "147.00", "alerts": {}}},
                   "last_active_at": t_sleep.isoformat(), "unacked_alerts": []})

    bars = [_bar(T0 - timedelta(minutes=5), 148, 152.00, 147.50, 149.00)]
    prov = BarMockProvider(bars={"NVDA": bars})
    ctrl = AppController(cfg, st, prov, Notifier(cfg, NullBackends(), FakeTimers(), lambda: T0), now_fn=lambda: T0)

    # First live tick arrives after wake BEFORE housekeeping() calls on_wake()
    ctrl.on_ticks([tick("149.00", "NVDA", T0, 147)], T0)
    assert len(prov.fetch_bar_calls) == 1
    assert ctrl.unacked_summary() == {"total": 1, "offline": 1, "live": 0}

    # Subsequent housekeeping -> on_wake 2s later does not re-fetch the already caught-up gap
    ctrl.on_wake(T0 + timedelta(seconds=2))
    assert len(prov.fetch_bar_calls) == 1


def test_c2_live_ticks_buffered_during_catchup_and_replayed_chronologically(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a_et = Alert(id="c2et", operator="greater_than", condition_mode="price", value=Dc("150"),
                 trigger="every_time", cooldown_min=60, priority="MEDIUM", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a_et])]), cfg)
    last_seen = (T0 - timedelta(minutes=15)).isoformat()
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "147.00", "alerts": {}}},
                   "last_active_at": last_seen, "unacked_alerts": []})

    bars = [
        _bar(T0 - timedelta(minutes=5), 148, 153.00, 147.50, 152.00),
        _bar(T0 + timedelta(seconds=10), 152, 154.00, 151.00, 153.00),  # at/after buffered tick: must be excluded
    ]
    prov = BarMockProvider(bars={"NVDA": bars})
    pending_calls = []
    clock = [T0]
    notifier = Notifier(cfg, NullBackends(), FakeTimers(), lambda: clock[0])
    ctrl = AppController(
        cfg, st, prov, notifier,
        run_call=lambda work, cb: pending_calls.append((work, cb)),
        now_fn=lambda: clock[0],
    )

    assert ctrl.start_offline_catchup(T0) is True
    assert ctrl._catchup_in_flight is True

    # Live ticks arrive out of / during in-flight catch-up (one crosses 150+ at T0)
    t_live1 = T0
    t_live2 = T0 + timedelta(seconds=15)
    ctrl.on_ticks([tick("151.25", "NVDA", t_live1, 147)], t_live1)
    ctrl.on_ticks([tick("151.50", "NVDA", t_live2, 147)], t_live2)
    assert len(ctrl._buffered_ticks) == 2

    # Worker finishes
    work, cb = pending_calls[0]
    clock[0] = t_live2
    cb(work(), None)

    assert ctrl._catchup_in_flight is False
    # Offline alert fired on the historical bar (not suppressed by live tick cooldown), and buffered ticks replayed
    assert ctrl.unacked_summary() == {"total": 1, "offline": 1, "live": 0}
    hist = ctrl.engine.runtime("NVDA").history
    assert [t for t, _ in hist] == sorted(t for t, _ in hist)
    assert all(t <= t_live2 for t, _ in hist)
    assert ctrl.engine.runtime("NVDA").prev_price == Dc("151.50")


def test_h1_mark_shutdown_preserves_pending_and_inflight_catchup_across_reload(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="h1a", operator="greater_than", condition_mode="price", value=Dc("150"),
               trigger="once", priority="HIGH", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)
    t_old = T0 - timedelta(minutes=30)
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "147.00", "alerts": {}}},
                   "last_active_at": t_old.isoformat(), "unacked_alerts": []})

    prov = BarMockProvider(bars={"NVDA": [_bar(T0 - timedelta(minutes=5), 148, 153.0, 147.5, 149.0)]}, fail=True)
    pending_calls = []
    ctrl = AppController(
        cfg, st, prov, Notifier(cfg, NullBackends(), FakeTimers(), lambda: T0),
        run_call=lambda work, cb: pending_calls.append((work, cb)),
        now_fn=lambda: T0,
    )
    ctrl.start_offline_catchup(T0)
    assert ctrl._catchup_in_flight is True

    # Shutdown while catch-up is still in flight preserves t_old
    ctrl.mark_shutdown(T0 + timedelta(minutes=10))
    saved = st.load_state()
    assert saved["last_active_at"] == t_old.isoformat()
    assert saved["pending_catchup_since"] == t_old.isoformat()

    # Reload controller, fail once more, shutdown while _pending_catchup_since is set -> still preserved
    prov.fail = False
    ctrl2 = AppController(
        cfg, Store(tmp_path), prov, Notifier(cfg, NullBackends(), FakeTimers(), lambda: T0 + timedelta(minutes=12)),
        now_fn=lambda: T0 + timedelta(minutes=12),
    )
    assert ctrl2.start_offline_catchup(T0 + timedelta(minutes=12)) is True
    assert ctrl2.unacked_summary() == {"total": 1, "offline": 1, "live": 0}
    assert "pending_catchup_since" not in Store(tmp_path).load_state()


def test_h2_yahoo_1m_overnight_uses_period1_period2_and_safe_prev_close():
    from market_clock import ET

    t_mon_1500 = datetime(2026, 10, 12, 15, 0, tzinfo=ET).astimezone(timezone.utc)
    t_tue_0945 = datetime(2026, 10, 13, 9, 45, tzinfo=ET).astimezone(timezone.utc)
    t_fri_1500 = datetime(2026, 10, 16, 15, 0, tzinfo=ET).astimezone(timezone.utc)
    ts_mon = int((t_mon_1500 + timedelta(minutes=30)).timestamp())
    ts_tue = int((t_tue_0945 - timedelta(minutes=10)).timestamp())

    prov = FinnhubProvider(api_key="k1", now_fn=lambda: t_tue_0945)
    try:
        fake_yahoo = _FakeSession({
            "NVDA": _FakeResponse(200, {
                "chart": {
                    "result": [{
                        "meta": {
                            "chartPreviousClose": 100.0,
                            "previousClose": 150.0,
                            "regularMarketTime": ts_tue,
                        },
                        "timestamp": [ts_mon, ts_tue],
                        "indicators": {"quote": [{"open": [149.0, 151.0], "high": [152.0, 153.0], "low": [148.5, 150.5], "close": [151.0, 152.5]}]},
                    }]
                }
            }),
            "ONLYCPC": _FakeResponse(200, {
                "chart": {
                    "result": [{
                        "meta": {"chartPreviousClose": 100.0},
                        "timestamp": [ts_mon],
                        "indicators": {"quote": [{"open": [149.0], "high": [152.0], "low": [148.5], "close": [151.0]}]},
                    }]
                }
            }),
        })
        prov._yahoo_s = fake_yahoo
        prov._uses_real_http = True

        # Overnight <=20h gap uses period1/period2 (never range=1d): Monday bar must NOT get
        # Tuesday's future meta_pc (150.0), while Tuesday bar gets Monday's regular close (151.0).
        bars = prov.fetch_intraday_bars(["NVDA"], t_mon_1500, t_tue_0945)
        assert len(bars["NVDA"]) == 2
        assert bars["NVDA"][0].prev_close is None
        assert bars["NVDA"][1].prev_close == Dc("151.0")
        _url, params, _hdrs = fake_yahoo.calls[0]
        assert "range" not in params
        assert params["period1"] == int(t_mon_1500.timestamp()) - 60
        assert params["period2"] == int(t_tue_0945.timestamp()) + 60

        # Multi-day gap must NOT fall back to 5-day-old chartPreviousClose
        bars_multi = prov.fetch_intraday_bars(["ONLYCPC"], t_mon_1500, t_fri_1500)
        assert bars_multi["ONLYCPC"][0].prev_close is None
    finally:
        prov.close()


def test_h3_offline_bars_noisy_requires_two_closes_and_resets_on_pullback():
    from engine import AlertEngine

    cfg = Config()
    cal = MarketCalendar()
    a1 = Alert(id="n1", operator="greater_than", condition_mode="price", value=Dc("100"),
               trigger="once", priority="HIGH", session_scope="all")
    stock = _make_stock(alerts=[a1])
    stock.noisy = True
    eng = AlertEngine(cfg)
    eng.runtime("NVDA").confirm["n1"] = 1  # stale pre-offline confirm

    # Bar 1: pullback (low=98, close=99) resets stale confirm=1 -> 0
    # Bar 2: single wick spike (high=101, close=99.5) must NOT trigger
    # Bar 3: first close above 100 (close=101) -> confirm=1 (no fire yet)
    # Bar 4: second consecutive close above 100 (close=102) -> fires!
    bars_1_2_3 = [
        _bar(T0 - timedelta(minutes=4), 99.5, 100.0, 98.0, 99.0),
        _bar(T0 - timedelta(minutes=3), 99.0, 101.0, 98.8, 99.5),
        _bar(T0 - timedelta(minutes=2), 99.5, 101.5, 99.5, 101.0),
    ]
    assert eng.evaluate_offline_bars(stock, bars_1_2_3, cal, T0) == []
    assert eng.runtime("NVDA").confirm["n1"] == 1
    assert eng.alert_state("NVDA", "n1")["state"] == "ARMED"

    evs = eng.evaluate_offline_bars(
        stock, [_bar(T0 - timedelta(minutes=1), 101.0, 102.5, 100.8, 102.0)], cal, T0
    )
    assert len(evs) == 1
    assert eng.alert_state("NVDA", "n1")["state"] == "DONE"


def test_h4_offline_bars_updates_price_filter_last_trusted_after_large_move(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="m1", operator="greater_than", condition_mode="price", value=Dc("125"),
               trigger="once", priority="MEDIUM", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)
    last_seen = (T0 - timedelta(minutes=15)).isoformat()
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "100.00", "alerts": {}}},
                   "last_active_at": last_seen, "unacked_alerts": []})

    prov = BarMockProvider(bars={"NVDA": [_bar(T0 - timedelta(minutes=3), 128, 132.0, 127.0, 130.0)]})
    ctrl = AppController(cfg, st, prov, Notifier(cfg, NullBackends(), FakeTimers(), lambda: T0), now_fn=lambda: T0)
    ctrl.engine.runtime("NVDA").filter.submit(Dc("100.00"))
    ctrl.start_offline_catchup(T0)

    # First live tick at $130 (+30% vs pre-sleep $100) must NOT be falsely paused
    ctrl.on_ticks([tick("130.00", "NVDA", T0, 100)], T0)
    assert ctrl.engine.is_paused("NVDA") is False
    assert ctrl.rows["NVDA"].paused is False


def test_h5_inbox_ack_silences_offline_summary_high_alarm(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="off_h", operator="greater_than", condition_mode="price", value=Dc("150"),
               trigger="once", priority="HIGH", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a1])]), cfg)
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "148.00", "alerts": {}}},
                   "last_active_at": (T0 - timedelta(minutes=10)).isoformat(), "unacked_alerts": []})

    prov = BarMockProvider(bars={"NVDA": [_bar(T0 - timedelta(minutes=3), 149, 155.0, 148.5, 152.0)]})
    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: T0)
    ctrl = AppController(cfg, st, prov, notifier, now_fn=lambda: T0)
    ctrl.start_offline_catchup(T0)
    assert notifier._latest is not None and notifier._latest["acked"] is False
    assert notifier._esc_h is not None

    # Single-card Inbox Ack on the offline alert silences the offline summary HIGH alarm
    rec = ctrl.unacked_alerts("offline")[0]
    assert ctrl.acknowledge_alert(rec["event_id"]) is True
    assert notifier._latest["acked"] is True
    assert notifier._esc_h is None
    assert ctrl.unacked_summary() == {"total": 0, "offline": 0, "live": 0}


def test_h6_offline_summary_ack_keeps_live_alerts_and_partial_ack_downgrades_high(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    a_live_m = Alert(id="lm", operator="greater_than", condition_mode="price", value=Dc("145"),
                     trigger="once", priority="MEDIUM", session_scope="all")
    a_live_h = Alert(id="lh", operator="greater_than", condition_mode="price", value=Dc("155"),
                     trigger="once", priority="HIGH", session_scope="all")
    a_live_l = Alert(id="ll", operator="greater_than", condition_mode="price", value=Dc("155"),
                     trigger="once", priority="LOW", session_scope="all")
    a_off = Alert(id="offh", operator="crossing_up", condition_mode="price", value=Dc("150"),
                  trigger="once", priority="HIGH", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a_live_m, a_live_h, a_live_l, a_off])]), cfg)

    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: T0)
    prov = BarMockProvider(bars={"NVDA": [_bar(T0 - timedelta(minutes=4), 148, 152.0, 147.5, 149.0)]})
    ctrl = AppController(cfg, st, prov, notifier, now_fn=lambda: T0)

    # (a) Live MEDIUM alert fires, then offline_summary (HIGH) fires; dismissing summary must NOT wipe live alert
    ctrl.on_ticks([tick("146.00", "NVDA", T0, 144)], T0)
    assert ctrl.unacked_summary() == {"total": 1, "offline": 0, "live": 1}
    ctrl.start_offline_catchup(T0 + timedelta(seconds=5), since=T0 - timedelta(minutes=10))
    assert ctrl.unacked_summary() == {"total": 2, "offline": 1, "live": 1}
    assert notifier.acknowledge_latest() is True
    assert ctrl.unacked_summary() == {"total": 2, "offline": 1, "live": 1}
    ctrl.acknowledge_all_alerts("all")

    # (b) HIGH live alert followed by LOW live alert -> acking HIGH card in Inbox downgrades to LOW & stops 2m alarm
    t1 = T0 + timedelta(minutes=1)
    ctrl.on_ticks([tick("156.00", "NVDA", t1, 144)], t1)
    live_recs = {r["alert_id"]: r for r in ctrl.unacked_alerts("live")}
    assert notifier._latest["priority"] == "HIGH"
    assert notifier._esc_h is not None

    assert ctrl.acknowledge_alert(live_recs["lh"]["event_id"]) is True
    assert notifier._latest["acked"] is False
    assert notifier._latest["priority"] == "LOW"
    assert notifier._esc_h is None

    assert ctrl.acknowledge_alert(live_recs["ll"]["event_id"]) is True
    assert notifier._latest["acked"] is True


def test_h6_live_high_alarm_survives_low_offline_summary_and_system_event_downgrades(tmp_path):
    from models import AlertEvent
    st = Store(tmp_path)
    cfg = Config()
    a_live_h = Alert(id="lh", operator="greater_than", condition_mode="price", value=Dc("155"),
                     trigger="once", priority="HIGH", session_scope="all")
    a_off_l = Alert(id="offl", operator="crossing_up", condition_mode="price", value=Dc("150"),
                    trigger="once", priority="LOW", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[_make_stock(alerts=[a_live_h, a_off_l])]), cfg)

    timers = FakeTimers()
    notifier = Notifier(cfg, NullBackends(), timers, lambda: T0)
    prov = BarMockProvider(bars={"NVDA": [_bar(T0 - timedelta(minutes=4), 148, 152.0, 147.5, 149.0)]})
    ctrl = AppController(cfg, st, prov, notifier, now_fn=lambda: T0)

    # Bug A: Live HIGH alert arms _esc_h; subsequent LOW offline_summary must NOT silence live HIGH alarm
    ctrl.on_ticks([tick("156.00", "NVDA", T0, 144)], T0)
    assert notifier._latest["priority"] == "HIGH"
    assert notifier._esc_h is not None

    ctrl.start_offline_catchup(T0 + timedelta(seconds=5), since=T0 - timedelta(minutes=10))
    assert ctrl.unacked_summary() == {"total": 2, "offline": 1, "live": 1}
    assert notifier._latest["priority"] == "HIGH"
    assert notifier._esc_h is not None
    assert notifier._pending_high is not None and notifier._pending_high.get("acked") is False

    # Acking the live HIGH alert downgrades to offline LOW and cancels _esc_h
    live_rec = ctrl.unacked_alerts("live")[0]
    assert ctrl.acknowledge_alert(live_rec["event_id"]) is True
    assert notifier._latest["acked"] is False
    assert notifier._latest["priority"] == "LOW"
    assert notifier._esc_h is None
    ctrl.acknowledge_all_alerts("all")

    # Bug B: Live HIGH alert + MEDIUM feed_stale system event batched -> acking HIGH card downgrades to MEDIUM
    st.save_watchlist(
        Watchlist(symbols=[_make_stock(alerts=[
            Alert(id="lh2", operator="greater_than", condition_mode="price", value=Dc("160"),
                  trigger="once", priority="HIGH", session_scope="all")
        ])]),
        cfg,
    )
    ctrl2 = AppController(cfg, st, prov, Notifier(cfg, NullBackends(), FakeTimers(), lambda: T0), now_fn=lambda: T0)
    ctrl2.on_ticks([tick("161.00", "NVDA", T0, 144)], T0)
    feed_ev = AlertEvent("FEED", "feed-stale", "feed_stale", "RISK", "MEDIUM", Dc(0), T0, "finnhub",
                         condition="Feed offline: price data is stale")
    ctrl2.dispatch([feed_ev])
    assert ctrl2.notifier._latest["priority"] == "HIGH"
    assert ctrl2.notifier._esc_h is not None

    live_rec2 = ctrl2.unacked_alerts("live")[0]
    assert ctrl2.acknowledge_alert(live_rec2["event_id"]) is True
    assert ctrl2.notifier._latest["acked"] is False
    assert ctrl2.notifier._latest["priority"] == "MEDIUM"
    assert ctrl2.notifier._esc_h is None
