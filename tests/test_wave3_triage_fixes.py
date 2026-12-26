"""Targeted regression tests for Wave 3 (P2) fixes:
M18, M19, M26-M33, M36, L1-L14.
"""
from __future__ import annotations

import json
import sys
import tkinter as tk
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_core import AppController
from charts import open_chart_url, open_external_url
from config import Config, _recover_config, load_config
from desktop_layer import DesktopLayer
from engine import AlertEngine
from main import _NullStream, _fix_pythonw_streams, forward_pool_notices
from market_clock import fmt_ist
from models import Alert, OHLCBar, PriceTick, StockConfig, TradeInfo, Watchlist
from notifier import Notifier, WindowsBackends
from positions import manual_trade_summary, resolve_pct_base
from providers.base import MalformedResponse, NetworkFailure
from providers.finnhub import FinnhubProvider, validate_api_key
from providers.finnhub_ws import FinnhubWebSocketStream
from scheduler import Scheduler
from store import Store, redact
from symbol_search import clear_search_cache, search_yahoo_symbols

T_REG = datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc)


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


class _MockBackends:
    def toast(self, *_a, **_kw): pass
    def beep(self, *_a, **_kw): pass
    def popup_show(self, *_a, **_kw): pass
    def popup_close(self): pass
    def flash(self, *_a, **_kw): pass


class _Timers:
    def schedule(self, _ms, _fn): return 1
    def cancel(self, _h): pass


def _make_ctrl(tmp_path: Path, stocks: list[StockConfig], *, now: datetime = T_REG, cfg: Config | None = None):
    cfg = cfg or Config(extended_hours=True, poll_seconds=60)
    st = Store(tmp_path)
    st.save_watchlist(Watchlist(symbols=stocks), cfg)
    clk = _Clock(now)
    ctrl = AppController(cfg, st, SimpleNamespace(name="mock", key_count=1, server_down=False),
                         Notifier(cfg, _MockBackends(), _Timers(), clk), now_fn=clk)
    return ctrl, st, clk


# ------------------------------------------------------------------ M18
def test_m18_url_validation_ipv6_whitespace_and_hostname():
    assert open_chart_url("https://[::1/") is False
    assert open_chart_url("https://example.com/\nfoo") is False
    assert open_external_url("https://user@/x") is not None
    assert open_external_url("https://:443/x") is not None
    assert open_chart_url("https://example.com/chart", opener=lambda _u: True) is True


# ------------------------------------------------------------------ M19
def test_m19_mark_shutdown_idempotent_and_fast_write(tmp_path):
    ctrl, st, _clk = _make_ctrl(tmp_path, [], now=T_REG)
    calls = []
    orig_save = st.save_state
    st.save_state = lambda state, **kw: (calls.append(kw) or orig_save(state, **kw))
    ctrl.mark_shutdown(T_REG, fast=True)
    ctrl.mark_shutdown(T_REG + timedelta(seconds=1))
    assert len(calls) == 1
    assert calls[0].get("fast") is True


# ------------------------------------------------------------------ L1
def test_l1_null_stream_and_warning_cleanup(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    buf = _fix_pythonw_streams()
    assert isinstance(sys.stdout, _NullStream)
    assert buf is sys.stderr

    class _Prov:
        def pop_notices(self):
            return ["Finnhub key #2 works again and is back in rotation."]

    warns = ["Finnhub key #2 was rejected (HTTP 401) and is skipped."]
    forward_pool_notices(_Prov(), warns)
    assert not any("was rejected" in w for w in warns)


# ------------------------------------------------------------------ L2
def test_l2_bom_reads_non_dict_log_redact_and_max_symbols(tmp_path):
    st = Store(tmp_path)
    st.state_path.write_text('\ufeff{"version": 1, "symbols": {}}', encoding="utf-8")
    assert st.load_state() == {"version": 1, "symbols": {}}

    st.alert_log_path.write_text('123\n[]\n{"time":"2026-10-13T15:00:00+00:00","symbol":"AAPL"}\n', encoding="utf-8")
    recs = st.read_alert_log()
    assert len(recs) == 1 and recs[0]["symbol"] == "AAPL"

    masked = redact('actual_sell_fee=12.50 url=https://x?token%3DSECRET123456 "api_keys": ["k1","k2"]')
    assert "12.50" not in masked
    assert "SECRET123456" not in masked
    assert "k1" not in masked

    cfg_rec = _recover_config({"max_symbols": 50, "poll_seconds": 120, "sound": "bad"})
    assert cfg_rec.max_symbols == 50 and cfg_rec.poll_seconds == 120

    s1 = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    s2 = StockConfig("MSFT", "HOLD", "Microsoft", False, None, [])
    ctrl, _st2, _clk = _make_ctrl(tmp_path / "c2", [s1, s2])
    with pytest.raises(ValueError):
        ctrl.update_config(max_symbols=1)


# ------------------------------------------------------------------ L3
def test_l3_windows_backends_close_exists():
    wb = WindowsBackends()
    assert callable(getattr(wb, "close", None))
    wb.close()


# ------------------------------------------------------------------ L4
def test_l4_positions_custom_none_infinity_and_naive_age_seconds():
    s = StockConfig("AAPL", "HOLD", "Apple", False, TradeInfo(buy_price=D("Infinity")), [])
    assert resolve_pct_base(s, "custom", prev_close=D("100"), ref_price=None) == (None, "")
    assert manual_trade_summary(TradeInfo(buy_price=D("Infinity"))) == {}

    tick = PriceTick("AAPL", D("100"), D("99"), None, None, None, None, T_REG.replace(tzinfo=None), T_REG, "mock")
    assert tick.age_seconds(T_REG + timedelta(seconds=10)) == 10

    eng = AlertEngine(Config(), {})
    a_bad = Alert("b1", "inside_channel", lower=D("200"), upper=D("100"))
    assert eng.would_fire_now(StockConfig("AAPL", "HOLD", "", False, None, [a_bad]), a_bad, D("150")) is False


# ------------------------------------------------------------------ L5
def test_l5_header_reuses_strip_and_no_negative_zero(tmp_path):
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl, _st, _clk = _make_ctrl(tmp_path, [s], now=T_REG)
    strip = ctrl.status_strip(T_REG)
    hv = ctrl.header(T_REG, strip=strip)
    assert hv.session_icon == strip.session_icon
    ctrl.on_ticks([PriceTick("AAPL", D("99.999"), D("100.00"), None, None, None, None, T_REG, T_REG, "finnhub")], T_REG)
    rv = ctrl.row_views(T_REG)[0]
    assert "-0.00" not in rv.change_text


# ------------------------------------------------------------------ L6
def test_l6_html_200_validate_key_and_ws_error_log(caplog):
    class _HtmlSess:
        def get(self, *_a, **_kw):
            return SimpleNamespace(status_code=200, headers={"Content-Type": "text/html"}, text="<html>login</html>", json=lambda: (_ for _ in ()).throw(ValueError("bad json")))
    ok, msg = validate_api_key("TEST_KEY_9999", session=_HtmlSess())
    assert ok is False and "non-JSON" in msg

    import queue
    ws = FinnhubWebSocketStream(
        get_keys=lambda: [(1, "k1")], get_symbols=lambda: ["AAPL"], get_seed=lambda _s: None,
        is_rh_active=lambda: True, out=queue.Queue(), enabled=True,
    )
    with caplog.at_level("WARNING", logger="saw.finnhub_ws"):
        assert ws.ingest_raw_message(json.dumps({"type": "error", "msg": "Invalid symbol"})) == 0
    assert any("Invalid symbol" in r.message for r in caplog.records)

    # Negative cache for empty 200 search_yahoo_symbols
    clear_search_cache()
    calls = [0]
    class _EmptySess:
        def get(self, *_a, **_kw):
            calls[0] += 1
            return SimpleNamespace(status_code=200, json=lambda: {"quotes": []})
    assert search_yahoo_symbols("zzzznohit", session=_EmptySess()) == []
    assert search_yahoo_symbols("zzzznohit", session=_EmptySess()) == []
    assert calls[0] == 1
    clear_search_cache()


# ------------------------------------------------------------------ L7 & L14
def test_l7_l14_fmt_ist_naive_and_scheduler_multi_key_quarantine():
    assert fmt_ist(datetime(2026, 10, 13, 12, 0)) == "17:30"

    import queue
    from providers.base import RateLimited
    class _QProv:
        key_count = 2
        server_down = False
        using_yahoo_fallback = False
        def fetch_quotes(self, _syms, session=None):
            raise RateLimited("HTTP 429 on all keys")
        def usable_key_count(self): return 0
        def next_usable_in_s(self): return 75.0

    sched = Scheduler(_QProv(), lambda: ["AAPL"], queue.Queue(), Config(adaptive_polling=True), now_fn=lambda: T_REG, jitter_fn=lambda: 0.0)
    assert sched.poll_once() >= 75.0
    sched.close()


# ------------------------------------------------------------------ M28, M29, M32, L11, L13
def test_m28_m29_m32_l11_l13_ui_contracts(tmp_path, tk_root):
    from ui.common import RED, StockRowPopover
    from ui.help import HelpPanel
    from ui.mini_tracker import MiniTrackerSettingsDialog
    from ui.popup import AlertPopup, _parse_popup_text, _popup_price_color
    from ui.settings import _format_cadence_text

    # M29: strip duplicate [HIGH], keep custom "Source "/"Also " in body, downward price RED
    parsed = _parse_popup_text("[HIGH] Alert notice\nSource code leaked\nAlso check volume\nSource Test, data age 0 s.", "HIGH")
    assert not parsed["headline"].startswith("[HIGH]")
    assert any("Source code leaked" in ln for ln in parsed["body_lines"])
    assert any("Also check volume" in ln for ln in parsed["body_lines"])
    assert "Test" in parsed["source_line"]
    assert _popup_price_color(["crossing_down 100"], "MEDIUM") == RED

    # M32: empty_by_deletion caption
    dlg = MiniTrackerSettingsDialog(
        tk_root,
        {"category_filter": "ALL", "selected_symbols": [], "empty_by_deletion": True},
        lambda: [{"symbol": "AAPL", "category": "HOLD", "name": "Apple"}],
        on_apply=lambda **_kw: None,
    )
    try:
        assert "removed" in dlg.count_lbl.cget("text").lower()
    finally:
        dlg.destroy()

    # L13: updated copy in settings & help
    assert "15s" in _format_cadence_text({"is_demo": True, "rh_seconds": 15}, 0)
    ctrl, _st, _clk = _make_ctrl(tmp_path, [])
    hp = HelpPanel(tk_root, on_close=lambda: None)
    try:
        assert hp.winfo_reqheight() <= 600
    finally:
        hp.destroy()
    assert StockRowPopover is not None
    assert AlertPopup is not None
    assert DesktopLayer is not None


# ------------------------------------------------------------------ Final Polish Regressions
def test_final_m10_prev_close_merge_preserves_history_deques(tmp_path):
    from collections import deque
    a_pct = Alert("p1", "greater_than", condition_mode="pct", pct_base="prev_close", value=D("5"), trigger="once")
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [a_pct])
    ctrl, _st, _clk = _make_ctrl(tmp_path, [s], now=T_REG)
    rt = ctrl.engine.runtime("AAPL")
    orig_h_max = rt.history.maxlen
    orig_hs_max = rt.history_sessions.maxlen
    ctrl.on_ticks([PriceTick("AAPL", D("110"), None, None, None, None, None, T_REG, T_REG, "finnhub_ws")], T_REG)
    ctrl.on_ticks([PriceTick("AAPL", D("108"), D("100"), None, None, None, None, T_REG - timedelta(seconds=5), T_REG, "finnhub")], T_REG)
    assert isinstance(rt.history, deque)
    assert isinstance(rt.history_sessions, deque)
    assert rt.history.maxlen == orig_h_max
    assert rt.history_sessions.maxlen == orig_hs_max
    assert ctrl.engine.alert_state("AAPL", "p1")["state"] == "DONE"
    # Verify >24h history trim (popleft) does not crash with AttributeError
    t_next = T_REG + timedelta(hours=26)
    ctrl.on_ticks([PriceTick("AAPL", D("109"), D("100"), None, None, None, None, t_next, t_next, "finnhub_ws")], t_next)


def test_final_l4_l5_moving_rearm_band_and_no_plus_minus_zero():
    from market_clock import Session
    cfg = Config(level_rearm_band_pct=D("5.0"))
    eng = AlertEngine(cfg, {})
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [
        Alert("m1", "moving_up", value=D("10"), window_min=10, trigger="rearm"),
    ])
    eng.process_tick(s, PriceTick("AAPL", D("100"), D("100"), None, None, None, None, T_REG, T_REG, "finnhub"), T_REG, Session.REGULAR)
    ev1 = eng.process_tick(s, PriceTick("AAPL", D("110"), D("100"), None, None, None, None, T_REG + timedelta(minutes=1), T_REG + timedelta(minutes=1), "finnhub"), T_REG + timedelta(minutes=1), Session.REGULAR)
    assert [e.alert_id for e in ev1] == ["m1"]
    assert eng.alert_state("AAPL", "m1")["state"] == "DISARMED"
    # Tiny $0.10 flicker below $10 moving target (delta=9.90 > 9.50 rearm threshold) stays DISARMED
    eng.process_tick(s, PriceTick("AAPL", D("109.90"), D("100"), None, None, None, None, T_REG + timedelta(minutes=2), T_REG + timedelta(minutes=2), "finnhub"), T_REG + timedelta(minutes=2), Session.REGULAR)
    assert eng.alert_state("AAPL", "m1")["state"] == "DISARMED"
    # Deeper pullback (delta=9.40 <= 9.50) re-arms cleanly
    eng.process_tick(s, PriceTick("AAPL", D("109.40"), D("100"), None, None, None, None, T_REG + timedelta(minutes=3), T_REG + timedelta(minutes=3), "finnhub"), T_REG + timedelta(minutes=3), Session.REGULAR)
    assert eng.alert_state("AAPL", "m1")["state"] == "ARMED"

    # L5: -0.001 pct change formats as "+0.00%", never "+-0.00%"
    a_gt = Alert("g1", "greater_than", value=D("90"), trigger="once")
    ev = eng._make_event(
        StockConfig("AAPL", "HOLD", "Apple", False, None, [a_gt]),
        a_gt,
        PriceTick("AAPL", D("99.999"), D("100.00"), None, D("-0.001"), None, None, T_REG, T_REG, "finnhub"),
        T_REG,
        Session.REGULAR,
        "$90.00",
    )
    assert "+-0.00%" not in ev.message


def test_final_l3_windows_backends_honors_wt_retry_after(monkeypatch):
    import types
    wb = WindowsBackends()
    wt_calls = []
    wn_calls = []
    fake_wt = types.ModuleType("windows_toasts")
    class _FailToaster:
        def __init__(self, _name): pass
        def show_toast(self, _t):
            wt_calls.append(1)
            raise RuntimeError("transient toast error")
    fake_wt.Toast = lambda *_a, **_kw: None
    fake_wt.ToastScenario = SimpleNamespace(Alarm="alarm")
    fake_wt.WindowsToaster = _FailToaster
    fake_wt_audio = types.ModuleType("windows_toasts.toast_audio")
    fake_wt_audio.ToastAudio = lambda **_kw: None
    monkeypatch.setitem(sys.modules, "windows_toasts", fake_wt)
    monkeypatch.setitem(sys.modules, "windows_toasts.toast_audio", fake_wt_audio)
    monkeypatch.setattr(wb, "_send_winotify", lambda *_a, **_kw: wn_calls.append(1))
    wb._mode = "wt"
    wb._wt_retry_after = 0.0
    wb._toast_blocking("T1", False, True)
    wb._toast_blocking("T2", False, True)
    assert len(wt_calls) == 1  # second call skipped windows_toasts during 5m cooldown
    assert len(wn_calls) == 2


def test_final_l8_dpi_rect_cleared_on_set_position_and_ignored_when_anchored(tk_root):
    dl = DesktopLayer(tk_root, {"anchor": "top-right", "margin_x": 16, "margin_y": 16, "pos_x": None, "pos_y": None})
    dl.hwnd = None
    dl._pending_dpi_rect = (10, 10, 500, 400)
    dl.reposition_pending = True
    dl.set_position(120, 120)
    assert dl._pending_dpi_rect is None
    assert dl.reposition_pending is False

    dl._pending_dpi_rect = (10, 10, 500, 400)
    dl.reposition_pending = True
    dl.reset_position()
    assert dl._pending_dpi_rect is None
    assert dl.reposition_pending is False

    # Anchored poll() must call _reposition(), not _apply_geometry(pending_rect)
    called = []
    dl._reposition = lambda: called.append("reposition")
    dl._apply_geometry = lambda x, y: called.append(("apply", x, y))
    dl.enforce_zorder = lambda: None
    dl.interactive = False
    dl.hidden = False
    dl._pending_dpi_rect = (10, 10, 500, 400)
    dl.reposition_pending = True
    dl._poll_elapsed = 10_000
    dl.poll()
    assert called == ["reposition"]


def test_final_m16_m29_l10_l12_polish(tmp_path, monkeypatch, tk_root):
    from symbol_search import resolve_company_name_local
    from ui import icons as icons_mod
    from ui.calendar_panel import CalendarPopoutWindow
    from ui.common import GREEN, RED
    from ui.editor import AddStockPanel
    from ui.popup import _popup_price_color

    # M16: ALL-CAPS share-class tickers outside catalog are not hijacked
    assert resolve_company_name_local("BANK.A") is None
    assert resolve_company_name_local("BANK-A") is None

    # M29: spaced "Less Than" / "Greater Than" color direction
    assert _popup_price_color(["Price Less Than $150.00"], "MEDIUM") == RED
    assert _popup_price_color(["Price Greater Than $150.00"], "MEDIUM") == GREEN

    # L10: transient decode failure does NOT permanently cache fallback circle in per_root
    icons_mod.clear_icon_cache(tk_root)
    icons_mod._ALPHA_CACHE.pop(("bell", 14), None)
    orig_decode = icons_mod._decode_png_alpha
    monkeypatch.setattr(icons_mod, "_decode_png_alpha", lambda _b: (_ for _ in ()).throw(ValueError("boom")))
    img_fail = icons_mod.get_icon("bell", master=tk_root)
    monkeypatch.setattr(icons_mod, "_decode_png_alpha", orig_decode)
    img_ok = icons_mod.get_icon("bell", master=tk_root)
    assert img_ok is not img_fail

    # L12: AddStockPanel._check() with lowercase ticker suppresses dropdown reopen
    ctrl, _st, _clk = _make_ctrl(tmp_path, [])
    p = AddStockPanel(tk_root, ctrl, lambda *_a: None, lambda: None)
    try:
        p.v_sym.set("aapl")
        p._check()
        assert p.v_sym.get() == "AAPL"
        assert p._sugg_visible is False
        assert p._search_after_id is None
    finally:
        p.destroy()

    # L12: CalendarPopoutWindow exposes refresh_async()
    pop = CalendarPopoutWindow(tk_root, ctrl)
    try:
        assert callable(getattr(pop, "refresh_async", None))
    finally:
        pop.close()
