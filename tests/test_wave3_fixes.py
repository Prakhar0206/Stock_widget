"""Wave 3 regression tests covering M25, M27, L1-L13, and L15-L31."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime, time as dtime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

import config as cfg_mod
import desktop_layer as dl
import engine as engine_mod
import main as main_mod
import market_clock
import messages
import models
from app_core import AppController
from config import Config, in_quiet_hours
from models import Alert, AlertEvent, CustomNotification, PriceTick, StockConfig, Watchlist
from notifier import Notifier, NullBackends
from providers.base import RateLimited
from providers.finnhub import FinnhubProvider
from providers.finnhub_ws import FinnhubWebSocketStream
from providers.mock import DemoProvider
from scheduler import Scheduler, WS_REST_RECONCILE_S
from store import Store
from tools import make_sample_day, startup_shortcut
from ui import common as ui_common
from ui import editor as ui_editor
from ui import widget as ui_widget
from ui.editor import place_near_widget, prio_choices, watchlist_full_message
from ui.help import HelpDialog
from ui.inbox import AlertInboxDialog
from ui.mini_tracker import MiniTrackerSettingsDialog
from ui.settings import SettingsDialog, _format_cadence_text
from ui.widget import EditPanel, WidgetView
from watchlist import parse_alert


T_REG = datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc)    # 11:00 ET (REGULAR)
T_PRE = datetime(2026, 6, 15, 11, 0, tzinfo=timezone.utc)    # 07:00 ET (PRE)
T_CLOSED = datetime(2026, 6, 15, 2, 0, tzinfo=timezone.utc)  # 22:00 ET prev (CLOSED)


def _new_tk_root():
    import time
    for _ in range(5):
        try:
            root = tk.Tk()
            root.withdraw()
            return root
        except tk.TclError:
            time.sleep(0.05)
    root = tk.Tk()
    root.withdraw()
    return root


@pytest.fixture(scope="module")
def _tk_mod_root():
    root = _new_tk_root()
    try:
        yield root
    finally:
        for w in list(root.winfo_children()):
            try:
                w.destroy()
            except tk.TclError:
                pass
        try:
            root.destroy()
        except tk.TclError:
            pass


@pytest.fixture
def tk_root(_tk_mod_root):
    try:
        yield _tk_mod_root
    finally:
        for w in list(_tk_mod_root.winfo_children()):
            try:
                w.destroy()
            except tk.TclError:
                pass


class _DummyProvider:
    name = "finnhub"
    key_count = 1

    def usable_key_count(self):
        return 1

    def fetch_quotes(self, symbols):
        return []

    def fetch_market_status(self):
        return None


class _FakeClock:
    def __init__(self, now=T_REG):
        self.now = now

    def __call__(self):
        return self.now


class _FakeLayer:
    def __init__(self):
        self.fits = []
        self.looks = []
        self.interactive_calls = []
        self.positions = []
        self.hidden = False
        self.peeking = False
        self.on_dpi_change = None

    def fit(self, w, h):
        self.fits.append((w, h))

    def apply_look(self, look):
        self.looks.append(dict(look))

    def set_interactive(self, on):
        self.interactive_calls.append(on)

    def move_to(self, x, y):
        self.positions.append(("move", x, y))

    def set_position(self, x, y):
        self.positions.append(("set", x, y))
        return int(x), int(y)

    def reset_position(self):
        return (100, 100)

    def enforce_zorder(self, force=False):
        pass


class _RecNotifier(Notifier):
    pass


def _make_ctrl(tmp_path, *, cfg=None, provider=None, notifier=None, clock=None, polling_enabled=True, watchlist=None):
    st = Store(tmp_path)
    wl = watchlist or Watchlist(symbols=[StockConfig("AAPL", "HOLD", "Apple", False, None, [])])
    c = cfg or Config()
    st.save_watchlist(wl, c)
    clk = clock or _FakeClock()
    notif = notifier or _RecNotifier(
        c,
        NullBackends(),
        SimpleNamespace(schedule=lambda *a: None, cancel=lambda *a: None),
        clk,
    )
    ctrl = AppController(c, st, provider or _DummyProvider(), notif, now_fn=clk, polling_enabled=polling_enabled)
    return ctrl, st, notif


# ---- M25 & L25: Startup shortcut & make_sample_day -----------------------------------------------
def test_m25_l25_startup_shortcut_error_handling_and_dummy_lnk(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    startup_file = startup_shortcut.shortcut_path()
    startup_file.parent.mkdir(parents=True, exist_ok=True)
    startup_file.write_text("dummy", encoding="utf-8")
    assert startup_shortcut.is_installed() is True

    fake_pyw = tmp_path / "pythonw.exe"
    fake_pyw.write_text("", encoding="utf-8")
    monkeypatch.setattr(startup_shortcut.sys, "executable", str(tmp_path / "python.exe"))

    seen_cmds = []

    def fake_run(cmd, **kw):
        seen_cmds.append((cmd, kw))
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=cmd,
            stderr="COM Save failed: access denied\nsecond line",
        )

    monkeypatch.setattr(startup_shortcut.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc_info:
        startup_shortcut._create_lnk(tmp_path / "out.lnk", hotkey="Ctrl+Alt+S")
    err_msg = str(exc_info.value)
    assert "access denied" in err_msg
    assert "WScript.Shell" not in err_msg
    assert seen_cmds and "$ErrorActionPreference='Stop';" in seen_cmds[0][0][-1]


def test_l25_make_sample_day_uses_est_for_winter_dates():
    winter = make_sample_day.build_extended_hours_day(day_start_et_date=(2026, 1, 15))
    bars = winter["extended"]["AAPL"]["ohlc"]
    ph_first = next(b for b in bars if b["session"] == "PH")
    rh_first = next(b for b in bars if b["session"] == "RH")
    ah_first = next(b for b in bars if b["session"] == "AH")
    # 2026-01-15 is EST (UTC-5): 04:00 ET = 09:00 UTC, 09:30 ET = 14:30 UTC, 16:00 ET = 21:00 UTC
    assert ph_first["time"].startswith("2026-01-15T09:00:00")
    assert rh_first["time"].startswith("2026-01-15T14:30:00")
    assert ah_first["time"].startswith("2026-01-15T21:00:00")


def test_m25_settings_shortcut_toggle_runs_async_and_reverts_on_failure(tmp_path, tk_root):
    ctrl, _st, _n = _make_ctrl(tmp_path)
    pending_calls = []
    ctrl.run_call = lambda work, done: pending_calls.append((work, done))

    ops = SimpleNamespace(
        LAUNCH_HOTKEY="Ctrl+Alt+S",
        is_installed=lambda: False,
        is_launch_shortcut_installed=lambda: False,
        create_startup_shortcut=lambda: (_ for _ in ()).throw(RuntimeError("Access denied")),
        remove=lambda: True,
        create_launch_shortcut=lambda hotkey="Ctrl+Alt+S": Path("x"),
        remove_launch_shortcut=lambda: True,
    )

    dlg = SettingsDialog(tk_root, ctrl, shortcut_ops=ops)
    tk_root.update_idletasks()
    dlg.v_startup.set(True)
    dlg._on_toggle_startup()
    assert len(pending_calls) == 1
    assert str(dlg.cb_startup.cget("state")) == "disabled"

    work, done = pending_calls[0]
    try:
        res = work()
        exc = None
    except Exception as e:
        res = None
        exc = e
    done(res, exc)

    assert dlg.v_startup.get() is False
    assert str(dlg.cb_startup.cget("state")) == "normal"
    assert "Access denied" in dlg.lbl_status.cget("text")
    dlg.destroy()


# ---- M27, L10, L23, L31: HelpDialog, SettingsDialog, place_near_widget -------------------------
def test_m27_help_dialog_scrolls_on_short_work_area_and_place_near_clamps_chrome(tmp_path, monkeypatch, tk_root):
    ctrl, _st, _n = _make_ctrl(tmp_path)
    monkeypatch.setattr("ui.help.work_area_for_point", lambda _x, _y: (0, 0, 1024, 520))
    monkeypatch.setattr("ui.editor.work_area_for_point", lambda _x, _y: (0, 0, 1024, 520))

    dlg = HelpDialog(tk_root, ctrl, initial_tab="sessions")
    tk_root.update_idletasks()
    assert hasattr(dlg, "_tab_canvas")
    assert dlg._tab_sb.winfo_manager() == "pack"
    dlg._clamp_to_work_area()
    tk_root.update_idletasks()
    assert dlg.winfo_y() + dlg.winfo_reqheight() <= 520

    top = tk.Toplevel(tk_root)
    tk.Frame(top, width=200, height=200).pack()
    top.geometry("+900+480")
    place_near_widget(top, tk_root)
    top.update_idletasks()
    assert top.winfo_y() <= 520 - 200 - 20
    top.destroy()
    dlg.destroy()


def test_l10_l23_l31_settings_copy_cadence_and_custom_size(tmp_path, tk_root):
    cfg = Config(look={"size": 12, "opacity": 0.90, "background_mode": "panel"})
    ctrl, _st, _n = _make_ctrl(tmp_path, cfg=cfg, provider=DemoProvider())

    cad = ctrl.poll_cadence_info()
    assert cad["is_demo"] is True
    assert "Demo mode" in _format_cadence_text(cad, 0)
    assert "Extended Hours off" in _format_cadence_text(
        {"adaptive": True, "extended_hours": False, "rh_seconds": 15, "ext_seconds": 15, "stocks": 5},
        1,
    )

    dlg = SettingsDialog(tk_root, ctrl)
    tk_root.update_idletasks()
    assert "approaching alerts" in dlg.cb_quiet.cget("text").lower()
    assert dlg._custom_font_size == 12
    dlg.v_opacity.set(80)
    dlg._on_appearance_commit()
    assert ctrl.cfg.look["size"] == 12
    dlg.destroy()


# ---- L1, L2, L3, L4: Scheduler, WS, Provider, Cache pruning, Market status ----------------------
def test_l1_l3_scheduler_ws_reconcile_and_run_call():
    q = queue.Queue()
    cfg = Config(poll_seconds=15, adaptive_polling=False)
    sched = Scheduler(
        _DummyProvider(),
        lambda: ["AAPL"],
        q,
        cfg,
        now_fn=lambda: T_REG,
        ws_live_fn=lambda: True,
    )
    sched._completed_polls = 1
    assert sched.effective_poll_seconds(1, market_clock.Session.REGULAR) == WS_REST_RECONCILE_S

    sched.on_wake()
    sched.run_call(lambda: 42, lambda v, e: None)
    kind, cb, val, err = q.get(timeout=2.0)
    assert kind == "call" and callable(cb) and val == 42 and err is None
    sched.close()


def test_l2_l4_provider_healthy_snapshot_ws_rejection_prune_and_status_5xx():
    class _Sess:
        def __init__(self, codes):
            self.headers = {}
            self.codes = list(codes)
            self.idx = 0

        def get(self, url, params=None, timeout=None, headers=None):
            code = self.codes[min(self.idx, len(self.codes) - 1)]
            self.idx += 1
            return SimpleNamespace(status_code=code, text='{"c": 100, "pc": 99, "h": -5, "l": 0}')

        def close(self):
            pass

    sess = _Sess([503, 503])
    p = FinnhubProvider(["keyA", "keyB"], session=sess, clock_fn=lambda: 100.0, sleep_fn=lambda _s: None)
    assert p.get_healthy_keys_snapshot() == [(1, "keyA"), (2, "keyB")]
    with pytest.raises(RateLimited):
        p.fetch_market_status()
    assert p.server_down is False

    p.mark_key_rejected_by_value("keyA", 401)
    assert p.get_healthy_keys_snapshot() == [(2, "keyB")]

    neg_hl_tick = p._parse_quote("AAPL", {"c": 100, "pc": 99, "h": -5, "l": 0})
    assert neg_hl_tick.day_high is None and neg_hl_tick.day_low is None

    p._ext_regular_cache["OLD"] = (10.0, "2026-06-15", {})
    p._ext_regular_cache["AAPL"] = (10.0, "2026-06-15", {})
    p._ext_session_cache[("OLD", "PRE")] = (10.0, "2026-06-15", {})
    p._yahoo_err_until["OLD"] = 1000.0
    p.prune_caches({"AAPL"})
    assert "OLD" not in p._ext_regular_cache
    assert ("OLD", "PRE") not in p._ext_session_cache
    assert "OLD" not in p._yahoo_err_until
    assert "AAPL" in p._ext_regular_cache
    p.close()

    demo = DemoProvider()
    ticks = demo.fetch_quotes(["AAPL"])
    assert ticks and ticks[0].day_high >= ticks[0].day_low > 0


def test_l2_finnhub_ws_key_pairs_intentional_wake_error_1000_and_intra_sec_order():
    q = queue.Queue()
    rejected = []
    captured_cbs = {}
    ran_done = threading.Event()
    idx_after_1000 = []
    idx_after_401 = []

    class _FakeWS:
        def send(self, _txt):
            pass

        def close(self):
            pass

        def run_forever(self, **_kw):
            captured_cbs["on_open"](self)
            # Clean close 1000 must be ignored by _on_error (must NOT rotate _key_idx)
            err_1000 = Exception("normal closure")
            err_1000.status_code = 1000
            captured_cbs["on_error"](self, err_1000)
            idx_after_1000.append(ws._key_idx)
            # HTTP 401 notifies REST pool and rotates _key_idx to next key
            err_401 = Exception("Unauthorized")
            err_401.status_code = 401
            captured_cbs["on_error"](self, err_401)
            idx_after_401.append(ws._key_idx)
            ran_done.set()
            ws.stop()

    def fake_factory(url, **kw):
        captured_cbs.update(kw)
        captured_cbs["url"] = url
        return _FakeWS()

    ws = FinnhubWebSocketStream(
        lambda: [(1, "k1"), (2, "k2")],
        lambda: ["AAPL"],
        lambda _s: None,
        lambda: True,
        q,
        on_key_rejected=lambda k, c: rejected.append((k, c)),
        ws_factory=fake_factory,
    )
    # Intra-second out-of-order trade timestamps: newer ms (2000) beats older (1000)
    ws.ingest_raw_message(json.dumps({
        "type": "trade",
        "data": [
            {"s": "AAPL", "p": 205.0, "t": 1781535600200, "c": []},
            {"s": "AAPL", "p": 199.0, "t": 1781535600100, "c": []},
        ],
    }))
    assert ws._pending["AAPL"]["price"] == Decimal("205.0")

    ws.start()
    assert ran_done.wait(3.0)
    ws.stop()
    assert "token=k1" in captured_cbs.get("url", "")
    assert idx_after_1000 == [0]
    assert idx_after_401 == [1]
    assert rejected == [("k1", 401)]

    ws.on_wake()
    assert ws._intentional_close is True


# ---- L3 & L9 & L7: AppController / MarketClock / Watchlist / Engine ----------------------------
def test_l3_l7_l9_app_core_nokey_catchup_closed_pre_and_state_dirty(tmp_path):
    st = Store(tmp_path)
    wl = Watchlist(symbols=[StockConfig("AAPL", "HOLD", "Apple", False, None, [])])
    cfg = Config()
    past = (T_REG - timedelta(hours=3)).isoformat()
    st.save_watchlist(wl, cfg)
    st.save_state({
        "last_active_at": past,
        "mini_tracker": {"enabled": True, "pos_x": 50, "category_filter": "INVALID", "selected_symbols": [" aapl ", 123, "AAPL"]},
        "symbols": {
            "AAPL": {
                "last_price": "195",
                "prev_close": "190",
                "day_low": "188",
                "day_high": "196",
                "day_range_session": "PRE",
                "pre_price": "195",
                "session_date": "2026-06-14",
            }
        },
    })

    class _NoKeyProv(_DummyProvider):
        key_count = 0

    notif = _RecNotifier(cfg, NullBackends(), SimpleNamespace(schedule=lambda *a: None, cancel=lambda *a: None), lambda: T_REG)
    ctrl = AppController(cfg, st, _NoKeyProv(), notif, now_fn=lambda: T_REG, polling_enabled=False)
    assert ctrl.start_offline_catchup(T_REG) is False
    ctrl.housekeeping(T_REG)
    assert ctrl.engine.state["last_active_at"] == past
    assert ctrl._startup_last_active_at is not None

    mt = ctrl.get_mini_tracker_state()
    assert mt["enabled"] is True and mt["pos_x"] == 50
    assert mt["category_filter"] == "ALL"
    assert mt["selected_symbols"] == ["AAPL"]

    # Naive datetimes handled without TypeError; prior-day pre_price does not leak in PRE
    naive_pre = T_PRE.replace(tzinfo=None)
    rvs = ctrl.row_views(naive_pre)
    assert rvs[0].ph_price_text == "—"

    # CLOSED fallback excludes PRE saved day range
    ctrl2, st2, _ = _make_ctrl(tmp_path / "c2", clock=lambda: T_CLOSED)
    st2.save_state({
        "symbols": {
            "AAPL": {
                "last_price": "195",
                "prev_close": "190",
                "day_low": "188",
                "day_high": "196",
                "day_range_session": "PRE",
            }
        }
    })
    ctrl2.engine.state = st2.load_state()
    ctrl2.on_ticks([
        PriceTick("AAPL", Decimal("195"), Decimal("190"), None, None, None, None, T_CLOSED, T_CLOSED, "finnhub")
    ], T_CLOSED)
    rv_closed = ctrl2.row_views(T_CLOSED)[0]
    assert rv_closed.day_low is None and rv_closed.day_high is None

    def _boom(_state):
        raise OSError("disk full")

    st2.save_state = _boom
    ctrl2._state_dirty = False
    ctrl2._save_state(T_CLOSED)
    assert ctrl2._state_dirty is True


def test_l5_l6_l7_l8_models_messages_engine_watchlist_market_clock():
    assert messages.SOURCE_NAMES["finnhub_ws"] == "Finnhub (Live)"
    assert models.clean_company_name("JPMorgan Chase & Co.") == "JPMorgan Chase"
    assert models.clean_company_name("AT&T Inc.") == "AT&T"

    # Naive UTC safety (19:00 UTC == 00:30 IST -> True; 06:00 UTC == 11:30 IST -> False)
    cfg = Config(quiet_hours_ist=(dtime(23, 0), dtime(7, 0)))
    assert in_quiet_hours(cfg, datetime(2026, 6, 15, 19, 0)) is True
    assert in_quiet_hours(cfg, datetime(2026, 6, 15, 6, 0)) is False
    assert market_clock.MarketCalendar().session_at(T_REG.replace(tzinfo=None)) == market_clock.Session.REGULAR

    # Strict bool + open_ended clears expires_at
    tmp_stock = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    parsed = parse_alert({
        "id": "a1",
        "operator": "crossing_up",
        "value": "200",
        "expiration": "open_ended",
        "expires_at": "2026-01-01T00:00:00Z",
    }, tmp_stock, cfg)
    assert parsed.expires_at is None
    with pytest.raises(models.ValidationError):
        parse_alert({"id": "a2", "operator": "crossing_up", "value": "200", "enabled": "false"}, tmp_stock, cfg)

    # Engine reverse moving scan skips future timestamps + invalid channel lo >= hi safely false
    eng = engine_mod.AlertEngine(cfg, {"symbols": {}})
    bad_chan = Alert("c1", "entering_channel", lower=Decimal("200"), upper=Decimal("100"))
    mov = Alert("m1", "moving_up", value=Decimal("20"), window_min=5)
    stock = StockConfig("AAPL", "HOLD", "Apple", False, None, [bad_chan, mov])
    rt = eng.runtime("AAPL")
    rt.history.append((T_REG - timedelta(minutes=2), Decimal("100")))
    rt.history.append((T_REG + timedelta(minutes=10), Decimal("250")))
    tick_now = PriceTick("AAPL", Decimal("105"), Decimal("100"), None, None, None, None, T_REG, T_REG, "finnhub")
    events = eng.process_tick(stock, tick_now, T_REG, market_clock.Session.REGULAR)
    assert events == []


# ---- L11, L12, L13, L15, L28, L31: main, desktop_layer, editor, mini_tracker, widget ----------
def test_l3_relaunch_self_resolves_relative_data_dir(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        captured["kw"] = kw
        return SimpleNamespace(pid=1234)

    monkeypatch.setattr(main_mod.subprocess, "Popen", fake_popen)
    main_mod.relaunch_self(argv=["--demo", "--data-dir", "rel_data"])
    idx = captured["cmd"].index("--data-dir")
    assert Path(captured["cmd"][idx + 1]).is_absolute()


def test_l12_l13_l28_desktop_layer_flags_endsession_and_cleanup(tk_root):
    assert not hasattr(dl, "GetWindowRect")
    assert not hasattr(dl, "HTTRANSPARENT")
    assert not hasattr(dl, "MONITOR_DEFAULTTONULL")
    assert hasattr(dl, "GetCursorPos")

    hl = dl.HotkeyListener()
    hl.peek_key_down = True
    hl.clear_peek()
    assert hl.peek_key_down is False
    hl.stop()

    ended = []
    layer = dl.DesktopLayer(tk_root, {"opacity": 0.9, "click_through": False})
    layer.on_session_end = lambda: ended.append(True)
    assert layer._wndproc(0, dl.WM_ENDSESSION, 1, 0) == 0
    assert ended == [True]
    assert layer.quit_requested is True
    layer.apply_look({"click_through": True, "opacity": 0.8})
    assert layer.click_through is True

    assert not hasattr(ui_common, "DayRangeTooltip")
    assert not hasattr(models, "PRIORITY_RANK")
    assert not hasattr(cfg_mod, "SLOT_POLL_S")
    assert not hasattr(ui_widget, "PULSE_DOT_COLORS")
    assert not hasattr(ui_widget, "MAX_NICKNAME_CHARS")
    assert not hasattr(ui_widget, "_cap_nickname")
    assert not hasattr(ui_editor, "ApiKeysStatusDialog")
    import app_core as app_core_mod
    assert "feed_dot" not in app_core_mod.HeaderView.__dataclass_fields__
    assert "feed_text" not in app_core_mod.HeaderView.__dataclass_fields__
    assert not hasattr(market_clock.MarketCalendar, "covers")
    assert not hasattr(market_clock.MarketCalendar, "covered_years")


def test_l13_l15_l17_l21_l22_l26_l29_l31_ui_polish(tmp_path, tk_root):
    assert prio_choices(120)["HIGH"] == "HIGH (Popup + 2m repeat alarm)"
    assert prio_choices(60)["HIGH"] == "HIGH (Popup + 1m repeat alarm)"
    assert "48 calls per minute" in watchlist_full_message(30, 30)
    assert "144 calls per minute" in watchlist_full_message(30, 30, num_keys=3)

    wl = Watchlist(symbols=[
        StockConfig("AAPL", "HOLD", "Apple", False, None, []),
        StockConfig("BRK.A", "HOLD", "Berkshire", False, None, []),
    ])
    cfg = Config()
    ctrl, _st, notifier = _make_ctrl(tmp_path, cfg=cfg, watchlist=wl)
    ctrl.on_ticks([
        PriceTick("AAPL", Decimal("200"), Decimal("198"), None, None, None, None, T_REG, T_REG, "finnhub"),
        PriceTick("BRK.A", Decimal("750000"), Decimal("748000"), None, None, None, None, T_REG, T_REG, "finnhub"),
    ], T_REG)

    sub_win = tk.Toplevel(tk_root)
    sub_win.withdraw()
    layer = _FakeLayer()
    view = WidgetView(sub_win, ctrl, layer, cfg.look, request_quit=lambda: None, request_restart=lambda: None, now_fn=_FakeClock())
    view.toggle_mini()
    tk_root.update_idletasks()
    assert view.mini_open

    view.apply_look({"font": "Consolas", "size": 11, "opacity": 0.90})
    assert int(view.mini._row_font.cget("size")) == 10
    view.apply_look({"font": "Consolas", "size": 13, "opacity": 0.75})
    assert view.f.cget("family") == "Consolas"
    assert int(view.f.cget("size")) == 13
    assert int(view.mini._row_font.cget("size")) == 12
    assert abs(view.mini._alpha - 0.75) < 1e-6

    dlg = MiniTrackerSettingsDialog(
        sub_win,
        {"category_filter": "ALL", "selected_symbols": []},
        lambda: [{"symbol": "AAPL", "category": "HOLD"}],
        lambda **kw: None,
    )
    assert "none = show all" not in dlg.count_lbl.cget("text").lower()
    dlg.destroy()

    view._schedule_quote_refresh()
    view._schedule_quote_refresh()
    assert view._quote_refresh_pending is True
    tk_root.update()
    assert view._quote_refresh_pending is False

    view.enter_move_mode()
    tk_root.update_idletasks()
    view._dragging = True
    view._drag_start_pos = (420, 220)
    view._drag_pos = (900, 600)
    view._escape(SimpleNamespace(widget=view.root))
    assert ("set", 420, 220) in layer.positions
    assert view.moving is False

    assert not hasattr(EditPanel, "_open_keys_status")
    view.enter_edit()
    tk_root.update_idletasks()
    brk_lbl = view.panel._row_widgets["BRK.A"]["lbl_price"].cget("text")
    assert "750000.00" in brk_lbl
    view.exit_edit()

    ev_custom = AlertEvent(
        "AAPL", "a1", "crossing_up", "HOLD", "CUSTOM", Decimal("200"), T_REG, "finnhub",
        notification=CustomNotification(popup=True, toast=False, sound_tone="chime", sound_seconds=0),
        event_id="e-cust",
    )
    ev_sys = AlertEvent("FEED", "feed-stale", "feed_stale", "RISK", "MEDIUM", Decimal(0), T_REG, "finnhub", event_id="e-sys")
    notifier.notify(engine_mod.Notification([ev_custom, ev_sys]), now=T_REG)
    assert notifier._latest["popup_priority"] == "CUSTOM"
    assert notifier._latest["system_event_count"] == 1

    inbox = AlertInboxDialog(sub_win, ctrl)
    inbox.schedule_refresh_prices()
    inbox._close()
    assert inbox._price_refresh_job is None

    view.cleanup()
    sub_win.destroy()
