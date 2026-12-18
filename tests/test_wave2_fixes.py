"""Wave 2 regression tests covering H9-H15, M9-M12, M14-M24, M26, M28, L14."""
from __future__ import annotations

import math
import os
import sys
import tkinter as tk
from contextlib import contextmanager
from datetime import datetime, time as dtime, timedelta, timezone
from decimal import Decimal as Dc
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import charts
import desktop_layer as dl
from app_core import AppController
from config import Config, _parse_quiet
from models import Alert, OHLCBar, PriceTick, StockConfig, TradeInfo, ValidationError, Watchlist
from notifier import Notifier, NullBackends
from providers.finnhub import FinnhubProvider
from store import Store
from ui.common import StockRowPopover, TkTimers, parse_dec
from ui.editor import AlertDialog, ChoiceDialog, StockEditor
from ui.help import HelpDialog
from ui.inbox import AlertInboxDialog
from ui.mini_tracker import MiniTrackerWindow, StockFilterDialog, _fmt_row
from ui.popup import AlertPopup
from ui.settings import FirstRunKeyDialog, SettingsDialog
from ui.widget import WidgetView
from watchlist import parse_alert


T0 = datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc)  # 11:00 ET (REGULAR)


def _new_tk_root():
    root = tk.Tk()
    root.withdraw()
    return root


class _DummyProvider:
    def fetch_quotes(self, symbols):
        return []

    def fetch_market_status(self):
        return None


# ---------------------------------------------------------------------------
# L14, M9, M10, M22 (config), H10 (watchlist), M28
# ---------------------------------------------------------------------------
def test_l14_parse_dec_rejects_nan_and_infinity():
    for bad in ("NaN", "nan", "Infinity", "-Infinity", "inf", "-inf"):
        with pytest.raises(ValidationError):
            parse_dec(bad, "Target")
    assert parse_dec("1,234.50", "Target") == Dc("1234.50")


def test_m9_yahoo_symbol_conversion_and_key_unblocked(monkeypatch):
    assert charts.yahoo_symbol("BRK.B") == "BRK-B"
    assert charts.yahoo_symbol("BF.A") == "BF-A"
    assert charts.yahoo_symbol("VOD.L") == "VOD.L"
    assert charts.yahoo_symbol("SHOP.TO") == "SHOP.TO"
    assert charts.build_chart_url("KEY", "tradingview") == "https://www.tradingview.com/chart/?symbol=KEY"
    assert charts.build_chart_url("BRK.B", "yahoo") == "https://finance.yahoo.com/quote/BRK-B/chart"
    assert charts.build_chart_url("BRK.B", "finviz") == "https://finviz.com/quote.ashx?t=BRK-B"
    assert charts.build_chart_url("VOD.L", "yahoo") == "https://finance.yahoo.com/quote/VOD.L/chart"

    seen_urls = []

    class _FakeResp:
        status_code = 200
        text = '{"chart": {"result": []}}'

    class _FakeSess:
        def get(self, url, params=None, timeout=None):
            seen_urls.append(url)
            return _FakeResp()

    fp = FinnhubProvider(["K1"])
    fp._uses_real_http = True

    @contextmanager
    def _fake_ys():
        yield _FakeSess()

    monkeypatch.setattr(fp, "_yahoo_session", _fake_ys)
    fp._fetch_yahoo_extended("BRK.B", session="REGULAR")
    fp._fetch_yahoo_1m_bars("BRK.B", T0 - timedelta(minutes=5), T0)
    assert all("BRK-B" in u for u in seen_urls)
    assert all("BRK.B" not in u for u in seen_urls)


def test_m10_custom_url_and_open_chart_validation(monkeypatch):
    for bad in (
        "https://:80/{SYMBOL}",
        "https://{SYMBOL}",
        "https://{SYMBOL}.example.com/chart",
        "https://example.com/\x7f/{SYMBOL}",
        "https://example.com:99999/{SYMBOL}",
    ):
        with pytest.raises(ValueError):
            charts.validate_custom_chart_url(bad)
    assert charts.clean_chart_symbol("..") == ""
    assert charts.clean_chart_symbol("...") == ""

    monkeypatch.setattr(charts.webbrowser, "open", lambda url, new=2: False)
    assert charts.open_chart_url("  https://example.com/aapl  ") is False

    seen = []
    assert charts.open_chart_url("  https://example.com/aapl  ", opener=lambda u: seen.append(u)) is True
    assert seen == ["https://example.com/aapl"]


def test_m22_identical_quiet_hours_rejected():
    with pytest.raises(ValueError):
        _parse_quiet({"start": "23:00", "end": "23:00"})


def test_h10_parse_alert_requires_trade_price_for_buy_sell_pct_base():
    cfg = Config()
    bare = StockConfig(symbol="AAPL")
    a_buy = {
        "id": "a1",
        "operator": "crossing_up",
        "condition_mode": "pct",
        "pct_base": "buy_price",
        "value": "5",
    }
    a_sell = {
        "id": "a2",
        "operator": "crossing_down",
        "condition_mode": "pct",
        "pct_base": "sell_price",
        "value": "-5",
    }
    with pytest.raises(ValidationError, match="Buy Price"):
        parse_alert(a_buy, bare, cfg)
    with pytest.raises(ValidationError, match="Sell Price"):
        parse_alert(a_sell, bare, cfg)

    with_trade = StockConfig(symbol="AAPL", trade=TradeInfo(buy_price=Dc("100"), sell_price=Dc("130")))
    assert parse_alert(a_buy, with_trade, cfg).pct_base == "buy_price"
    assert parse_alert(a_sell, with_trade, cfg).pct_base == "sell_price"


def test_m28_update_config_clamp_without_60_floor_and_rejects_explicit_overbudget(tmp_path):
    st = Store(tmp_path)
    st.save_watchlist(Watchlist(symbols=[StockConfig(symbol="AAPL")]), Config())
    cfg = Config(poll_seconds=15, max_symbols=30, api_keys=["K1", "K2", "K3", "K4"])
    ctrl = AppController(cfg, st, _DummyProvider(), Notifier(cfg, NullBackends(), None, lambda: T0), now_fn=lambda: T0)

    # Removing keys to 2 keys (capacity 96 calls/min, 30 symbols -> min_poll_seconds = 20s, not 60s)
    new_cfg = ctrl.update_config(api_keys=["K1", "K2"])
    assert new_cfg.poll_seconds == 20

    # Explicit invalid poll_seconds above budget raises ValueError instead of silent rewrite
    with pytest.raises(ValueError):
        ctrl.update_config(poll_seconds=10)


# ---------------------------------------------------------------------------
# M11, M12, M20 (AppController)
# ---------------------------------------------------------------------------
def test_m11_proximity_silence_persistence_narrow_channel_and_catchup(tmp_path):
    st = Store(tmp_path)
    cfg = Config(quiet_hours_ist=(dtime(0, 0), dtime(23, 59)), sound=True, toast=True)
    a_cross = Alert(id="p1", operator="crossing_up", condition_mode="price", value=Dc("100"), trigger="once")
    a_chan = Alert(id="p2", operator="exiting_channel", condition_mode="price", lower=Dc("99.80"), upper=Dc("100.21"), trigger="once")
    a_mid_chan = Alert(id="p3", operator="exiting_channel", condition_mode="price", lower=Dc("99.00"), upper=Dc("102.00"), trigger="once")
    st.save_watchlist(Watchlist(symbols=[StockConfig(symbol="AAPL", alerts=[a_cross, a_chan, a_mid_chan])]), cfg)
    notifier = Notifier(cfg, NullBackends(), None, lambda: T0)
    ctrl = AppController(cfg, st, _DummyProvider(), notifier, now_fn=lambda: T0)
    ctrl.set_proximity_alert_settings(enabled=True, threshold_pct=1, chime=True, notification=True)

    # During Quiet Hours, proximity notification is silenced -> must NOT latch key
    t1 = T0
    tick1 = PriceTick("AAPL", Dc("99.50"), Dc("98"), None, None, None, None, t1, t1, "finnhub")
    ctrl.on_ticks([tick1], t1)
    assert ("AAPL", "p1") not in ctrl._proximity_notified

    # Disable quiet hours -> now notification succeeds and persists to state
    ctrl.update_config(quiet_hours_ist=None)
    t2 = T0 + timedelta(seconds=5)
    ctrl.on_ticks([PriceTick("AAPL", Dc("99.50"), Dc("98"), None, None, None, None, t2, t2, "finnhub")], t2)
    assert ("AAPL", "p1") in ctrl._proximity_notified
    assert ["AAPL", "p1"] in ctrl.engine.state["proximity_notified"]

    # Reload controller -> _proximity_notified restores from state.json
    st.save_state(ctrl.engine.state)
    ctrl2 = AppController(ctrl.cfg, st, _DummyProvider(), Notifier(ctrl.cfg, NullBackends(), None, lambda: t2), now_fn=lambda: t2)
    assert ("AAPL", "p1") in ctrl2._proximity_notified

    # Ultra-narrow channel (99.80-100.21, half_pct=0.205% < thresh=1%) stays latched at midpoint 100.00 to prevent spam
    t3 = T0 + timedelta(seconds=10)
    ctrl2.on_ticks([PriceTick("AAPL", Dc("99.81"), Dc("98"), None, None, None, None, t3, t3, "finnhub")], t3)
    assert ("AAPL", "p2") in ctrl2._proximity_notified
    t4 = T0 + timedelta(seconds=15)
    ctrl2.on_ticks([PriceTick("AAPL", Dc("100.00"), Dc("98"), None, None, None, None, t4, t4, "finnhub")], t4)
    assert ("AAPL", "p2") in ctrl2._proximity_notified
    # Tight channel wider than thresh (99.00-102.00, half_pct=1.5% > thresh=1%, < reset_band=2%) resets cleanly at midpoint 100.50
    t5 = T0 + timedelta(seconds=20)
    ctrl2.on_ticks([PriceTick("AAPL", Dc("99.50"), Dc("98"), None, None, None, None, t5, t5, "finnhub")], t5)
    assert ("AAPL", "p3") in ctrl2._proximity_notified
    t6 = T0 + timedelta(seconds=25)
    ctrl2.on_ticks([PriceTick("AAPL", Dc("100.50"), Dc("98"), None, None, None, None, t6, t6, "finnhub")], t6)
    assert ("AAPL", "p3") not in ctrl2._proximity_notified


def test_m12_cold_rearm_uses_seed_and_unpause_refreshes_expired(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    past_exp = (T0 - timedelta(hours=1)).isoformat(timespec="seconds")
    a_done = Alert(id="d1", operator="greater_than", value=Dc("100"), trigger="once", enabled=True)
    a_paused = Alert(
        id="p1",
        operator="crossing_up",
        value=Dc("110"),
        trigger="once",
        enabled=False,
        expiration="end_of_session",
        expires_at=past_exp,
    )
    st.save_watchlist(Watchlist(symbols=[StockConfig(symbol="AAPL", alerts=[a_done, a_paused])]), cfg)
    et_date = T0.strftime("%Y-%m-%d")
    st.save_state({
        "version": 1,
        "symbols": {
            "AAPL": {
                "last_price": "105.00",
                "session_date": et_date,
                "alerts": {"d1": {"state": "DONE"}},
            }
        },
    })
    ctrl = AppController(cfg, st, _DummyProvider(), Notifier(cfg, NullBackends(), None, lambda: T0), now_fn=lambda: T0)
    assert ctrl.rearm_alert("AAPL", "d1", T0) is True
    assert ctrl.engine.alert_state("AAPL", "d1")["state"] == "WAIT_CROSS"

    ctrl.toggle_alert("AAPL", "p1", True)
    re_alert = next(a for a in ctrl.stock("AAPL").alerts if a.id == "p1")
    assert re_alert.enabled is True
    assert re_alert.expires_at != past_exp
    assert ctrl.engine.alert_state("AAPL", "p1")["state"] != "EXPIRED"


def test_m20_legacy_look_keys_stripped_and_reset_clears_cfg_pos(tmp_path):
    st = Store(tmp_path)
    st.save_watchlist(Watchlist(symbols=[StockConfig(symbol="AAPL")]), Config())
    cfg = Config(look={"opacity": 0.92, "time_font": "Consolas", "time_format": "24h", "pos_x": 123, "pos_y": 456})
    ctrl = AppController(cfg, st, _DummyProvider(), Notifier(cfg, NullBackends(), None, lambda: T0), now_fn=lambda: T0)

    upd = ctrl.update_config(look={"background_mode": "transparent"})
    assert "time_font" not in upd.look
    assert "time_format" not in upd.look
    assert upd.look["background_mode"] == "transparent"

    ctrl.set_widget_position(200, 300)
    ctrl.reset_widget_position()
    assert ctrl.get_widget_position() is None
    assert ctrl.cfg.look.get("pos_x") is None
    assert ctrl.cfg.look.get("pos_y") is None


# ---------------------------------------------------------------------------
# M14, M16, M19 (DesktopLayer)
# ---------------------------------------------------------------------------
def test_m14_m16_m19_desktop_layer_zorder_unhide_and_dpi(monkeypatch):
    root = _new_tk_root()
    try:
        layer = dl.DesktopLayer(root, {"opacity": 0.92})
        layer.hwnd = 100
        # M14: _zorder_ok skips cloaked window when desk_top is True
        monkeypatch.setattr(dl, "find_desktop_window", lambda: 10)
        monkeypatch.setattr(dl, "is_topmost", lambda h: h in (10, 100))
        prev_map = {10: 30, 30: 100}
        monkeypatch.setattr(dl, "GetWindow", lambda h, _f: prev_map.get(h, 0))
        monkeypatch.setattr(dl, "IsWindowVisible", lambda _h: True)
        monkeypatch.setattr(dl, "_is_cloaked", lambda h: h == 30)
        monkeypatch.setattr(dl, "_is_iconic", lambda _h: False)
        assert layer._zorder_ok(10) is True

        # M16: set_hidden(False) falls back to HWND_BOTTOM instead of HWND_TOP
        shown_targets = []
        layer.hidden = True
        monkeypatch.setattr(layer, "_zorder_target", lambda: None)
        monkeypatch.setattr(layer, "_show_native", lambda tgt: shown_targets.append(tgt))
        monkeypatch.setattr(layer, "enforce_zorder", lambda: None)
        layer.set_hidden(False)
        assert shown_targets == [dl.HWND_BOTTOM]

        # M19: poll defers _reposition while interactive=True and invokes on_dpi_change when non-interactive
        repos = []
        dpi_calls = []
        layer.on_dpi_change = lambda: dpi_calls.append(1)
        monkeypatch.setattr(layer, "_reposition", lambda: repos.append(1))
        monkeypatch.setattr(dl, "key_down", lambda _vk: False)
        layer.interactive = True
        layer.reposition_pending = True
        layer.dpi_changed_pending = True
        layer._poll_elapsed = dl.ZORDER_CHECK_MS
        layer.poll()
        assert repos == [] and dpi_calls == []

        layer.interactive = False
        layer._poll_elapsed = dl.ZORDER_CHECK_MS
        layer.poll()
        assert repos == [1] and dpi_calls == [1]
        assert layer.reposition_pending is False
        assert layer.dpi_changed_pending is False
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# H9-H15, M15-M26, L14 UI tests (Windows Tk)
# ---------------------------------------------------------------------------
def _make_view(tmp_path, root, *, demo=False):
    st = Store(tmp_path)
    cfg = Config()
    a1 = Alert(id="a1", operator="crossing_up", condition_mode="price", value=Dc("210"), trigger="once")
    a2 = Alert(id="a2", operator="crossing_down", condition_mode="price", value=Dc("190"), trigger="once")
    st.save_watchlist(Watchlist(symbols=[StockConfig(symbol="AAPL", alerts=[a1, a2])]), cfg)
    prov = _DummyProvider()
    ctrl = AppController(cfg, st, prov, Notifier(cfg, NullBackends(), TkTimers(root), lambda: T0), now_fn=lambda: T0)
    ctrl.is_demo = demo
    ctrl.on_ticks([PriceTick("AAPL", Dc("200.00"), Dc("198.00"), Dc("2"), Dc("1.01"), Dc("202"), Dc("197"), T0, T0, "finnhub")], T0)

    class _FakeLayer:
        def __init__(self):
            self.hidden = False
            self.interactive = False
            self.peeking = False
            self.look = {}
            self.on_peek_change = None
            self.on_dpi_change = None

        def fit(self, w, h):
            pass

        def set_interactive(self, on):
            self.interactive = bool(on)

        def set_hidden(self, on):
            self.hidden = bool(on)

        def apply_look(self, lk):
            self.look.update(lk)

        def work_area_size(self):
            return (1920, 1040)

    layer = _FakeLayer()
    quits = []
    view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0, request_quit=lambda: quits.append(1))
    return ctrl, view, layer, quits


def test_h9_h10_h12_h13_m21_editor_and_alert_dialog(tmp_path, monkeypatch):
    root = _new_tk_root()
    try:
        ctrl, view, _layer, _quits = _make_view(tmp_path, root)
        a1, a2 = ctrl.stock("AAPL").alerts

        # H13: StockEditor._open_alert switches to a different alert and _delete_alert closes open dialog
        view.enter_edit()
        view.panel.toggle("AAPL")
        ed = view.panel.editor
        ed._open_alert(a1)
        dlg1 = ed._alert_dlg
        assert dlg1 is not None and dlg1.existing.id == "a1"
        ed._open_alert(a2)
        dlg2 = ed._alert_dlg
        assert not dlg1.winfo_exists()
        assert dlg2 is not None and dlg2.existing.id == "a2"
        ctrl.save_alert("AAPL", Alert(id="a2", operator="crossing_down", value=Dc("185"), trigger="once"), "wait_cross")
        ed._delete_alert("a2")
        assert ed._alert_dlg is None

        # H9: saving uncustomized AlertDialog leaves alert.message == ""
        saved_out = []
        adlg = AlertDialog(root, ctrl, "AAPL", None, lambda s, a, c: saved_out.append(a))
        adlg.v_val.set("225")
        adlg._open_msg_subview()
        adlg.v_name.set("Breakout")
        adlg._apply_msg_subview()
        # M21: Esc inside subview returns to main view instead of closing dialog
        adlg._open_msg_subview()
        adlg._on_escape()
        assert adlg.winfo_exists() and adlg.f_main.winfo_manager()
        adlg._save()
        assert saved_out and saved_out[0].message == ""
        assert saved_out[0].name == "Breakout"

        # M21: _nudge handles commas and NaN cleanly, switching cmode converts existing alert
        adlg2 = AlertDialog(root, ctrl, "AAPL", a1, lambda s, a, c: None)
        adlg2.v_val.set("1,200.00")
        adlg2._nudge(1)
        assert adlg2.v_val.get() == "1201.00"
        adlg2.v_val.set("NaN")
        adlg2._nudge(1)
        assert adlg2.v_val.get() == "201.00"
        adlg2.v_cmode.set("Percent (%)")
        adlg2._on_cmode_changed()
        assert Dc(adlg2.v_val.get()) < Dc("20")  # converted from $201 vs prev_close $198 -> ~1.52%

        # H10: preview message explains missing buy/sell price
        adlg2.v_pct_base.set("Buy Price")
        adlg2._update_preview()
        assert "Buy Price" in adlg2.lbl_preview.cget("text")
        adlg2.destroy()

        # H12: ChoiceDialog sets transient when parent is viewable
        adlg3 = AlertDialog(root, ctrl, "AAPL", None, lambda s, a, c: None)
        adlg3.update()
        cd = ChoiceDialog(adlg3, "Already met", lambda _c: None)
        assert cd.transient()
        cd.destroy()
        adlg3.destroy()
        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


def test_h11_m15_m16_edit_panel_and_privacy_hide(tmp_path, monkeypatch):
    root = _new_tk_root()
    try:
        ctrl, view, _layer, quits = _make_view(tmp_path, root)
        ctrl.add_stock(StockConfig(symbol="NVDA"))
        view.enter_edit()
        view.panel.toggle("AAPL")
        view.panel.editor.v_nick.set("Modified")
        assert view._has_unsaved_editor_changes() is True

        # H11: reorder drag prompt on unsaved edits returns False and does NOT enter _reordering
        monkeypatch.setattr("ui.widget.messagebox.askyesno", lambda *a, **kw: True)
        assert view.panel._begin_reorder_drag("AAPL", 10.0, 30.0) is False
        assert view.panel._reordering is False

        # M15: toggle / _on_quit_click prompt when unsaved and abort if user says No
        view.panel.toggle("AAPL")
        view.panel.editor.v_nick.set("Dirty2")
        prompts = []
        monkeypatch.setattr("ui.widget.messagebox.askyesno", lambda *a, **kw: (prompts.append(1), False)[1])
        view.panel.toggle("NVDA")
        assert view.panel.open_symbol == "AAPL" and len(prompts) == 1
        view._on_quit_click()
        assert quits == [] and len(prompts) == 2

        # M15: EditPanel.refresh() updates StockEditor Live P/L
        view.panel.editor.v_buy.set("150")
        view.panel.editor.v_shares.set("10")
        view.panel.refresh()
        assert "Live P/L +$500.00" in view.panel.editor.lbl_info.cget("text")

        # M16: Edit panel closing SettingsDialog commits dirty opacity via _close()
        view.panel._open_settings()
        sd = view.panel._settings_dlg
        sd.v_opacity.set(70)
        sd._on_opacity_slide(70)
        assert sd._opacity_dirty is True
        view.exit_edit(force=True)
        assert float(ctrl.cfg.look["opacity"]) == pytest.approx(0.70)

        # M16: Privacy hide blocks onboarding until unhidden, and Peek blocks clicks
        ctrl2, view2, _l2, _q2 = _make_view(tmp_path / "b", root)
        view2.set_hidden(True)
        view2.open_api_key_onboarding()
        assert view2._onboarding_dlg is None
        assert view2._pending_onboarding is True
        view2.on_settings_gear_click()
        assert view2.editing is False
        view2.set_hidden(False)
        assert view2._onboarding_dlg is not None and view2._onboarding_dlg.winfo_exists()
        view2._onboarding_dlg.destroy()
        view2.cleanup()
        view.cleanup()
    finally:
        root.destroy()


def test_h14_h15_m17_m18_m23_m24_m26_companions_and_settings(tmp_path, monkeypatch):
    root = _new_tk_root()
    try:
        ctrl, view, _layer, _quits = _make_view(tmp_path, root)
        a_done = Alert(id="i1", operator="greater_than", value=Dc("195"), trigger="once")
        ctrl.save_alert("AAPL", a_done, "fire_now")
        ctrl.on_ticks([PriceTick("AAPL", Dc("200"), Dc("198"), None, None, None, None, T0 + timedelta(seconds=1), T0 + timedelta(seconds=1), "finnhub")], T0 + timedelta(seconds=1))

        # H14 & M23: Inbox puts buttons in own row so Chart button isn't squished, _rearm catches errors, refresh_prices tracks status
        inbox = AlertInboxDialog(root, ctrl, on_open_chart=lambda _s: None)
        inbox.update()
        assert len(inbox.cards) >= 1
        card = inbox.cards[0]
        if "chart" in card["buttons"]:
            assert card["buttons"]["chart"].winfo_width() >= 40
        monkeypatch.setattr(ctrl, "rearm_alert", lambda _s, _a: (_ for _ in ()).throw(OSError("disk full")))
        inbox._rearm("AAPL", "i1")
        assert "disk full" in inbox.lbl_summary.cget("text")
        inbox.cards[0]["rec"]["alert_status"] = "StaleStatus"
        rebuilt = []
        orig_ref = inbox.refresh
        monkeypatch.setattr(inbox, "refresh", lambda: (rebuilt.append(1), orig_ref())[1])
        inbox.refresh_prices()
        assert rebuilt == [1]
        inbox.destroy()

        # M18: _fmt_row tiny negatives & NaN; _mini_rows price=0 doesn't show -100%
        assert _fmt_row(10.0, -0.004) == ("―", _fmt_row(10.0, 0.0)[1], "0.00%")
        assert _fmt_row(10.0, math.nan) == ("―", _fmt_row(10.0, 0.0)[1], "  --.--%")
        ctrl.rows["AAPL"].reg_price = None
        ctrl.engine.state["last_regular"].clear()
        ctrl.rows["AAPL"].tick = PriceTick("AAPL", Dc("0"), Dc("200"), Dc("-200"), Dc("-100"), None, None, T0, T0, "finnhub")
        mrows = view._mini_rows()
        assert mrows[0]["price"] is None and mrows[0]["change_pct"] is None

        # H14 & M18: MiniTracker & StockFilterDialog
        mt = MiniTrackerWindow(
            root,
            get_state=ctrl.get_mini_tracker_state,
            set_state=ctrl.set_mini_tracker_state,
            get_rows=lambda: [{"symbol": "AAPL", "price": 200.0, "change_pct": 1.0, "category": "WATCH", "alert": None, "flashing": False, "stale": True, "color": "amber"}],
            get_alerts=lambda: (0, "warn"),
            acknowledge=lambda: None,
        )
        mt.update()
        assert mt._header_h >= 30 and mt._row_h >= 24
        mt.set_privacy_hidden(True)
        assert mt._last_prices == {} and mt._tick_flash == {}
        sfd = StockFilterDialog(root, ctrl.get_mini_tracker_state(), lambda: [], ctrl.set_mini_tracker_state)
        sfd.update()
        sfd_hdr = next(
            (ch for ch in sfd.winfo_children() if isinstance(ch, tk.Frame)), None
        )
        assert sfd_hdr is not None and sfd_hdr.winfo_reqheight() >= 30
        sfd.destroy()
        mt.destroy()

        # M17: StockRowPopover has dismiss button and schedules/cancels outside-click watcher
        pop = StockRowPopover(root)
        pop.show("AAPL", 200.0, 198.0, 202.0, 100, 100)
        assert pop.is_open is True
        assert pop._outside_click_job is not None
        top_btns = [
            w for parent in pop.win.winfo_children()
            for sub in parent.winfo_children()
            for w in sub.winfo_children()
            if isinstance(w, tk.Button) and w.cget("text") == "✕"
        ]
        assert len(top_btns) == 1
        top_btns[0].invoke()
        assert pop.is_open is False
        assert pop._outside_click_job is None
        pop.destroy()

        # M24: AlertPopup caps long name and scrolls huge bursts so Acknowledge stays inside work area
        popup = AlertPopup(root)
        monkeypatch.setattr("ui.popup.work_area_for_point", lambda _x, _y: (0, 0, 1280, 720))
        long_name = "N" * 120
        extra = "\n".join(f"Also AAPL Rule #{k}" for k in range(35))
        popup.show(f"[HIGH] AAPL · {long_name} · $200.00 · 11:00 ET (RH)\nCrossed $195\n{extra}", "HIGH", 10, lambda: None)
        popup.win.update()
        assert popup.win.winfo_reqwidth() < 750
        assert popup.win.winfo_reqheight() <= int(720 * 0.78) + 20
        popup.close()

        # H15 & M26: SettingsDialog validated_set check, Demo lock, rollback, wrapped lbl_status
        seen_vals = []

        def _val(k):
            seen_vals.append(k)
            return (True, "ok")

        sdlg = SettingsDialog(root, ctrl, key_validator=_val)
        sdlg.v_new_keys.set("KEY_ONE")
        sdlg._on_test_add_keys()
        assert "KEY_ONE" in ctrl.cfg.api_keys and seen_vals == ["KEY_ONE"]
        # M22 rollback on invalid quiet hours
        sdlg.v_quiet_enabled.set(True)
        sdlg.v_quiet_start.set("23:00")
        sdlg.v_quiet_end.set("23:00")
        sdlg._on_toggle_quiet_hours()
        assert sdlg.v_quiet_enabled.get() is False
        # M26 wrapped lbl_status keeps window compact
        sdlg.lbl_status.config(text="Very long error message " * 12)
        sdlg.update_idletasks()
        assert sdlg.winfo_reqwidth() < 750
        sdlg._close()

        # H15: FirstRunKeyDialog._on_save uses validated_set (never unconditional lambda _k: (True, "ok"))
        seen_fr = []
        fr_used_validators = []
        orig_add = ctrl.test_and_add_api_keys

        def _spy_add(raw_text, *, validator=None):
            fr_used_validators.append(validator)
            return orig_add(raw_text, validator=validator)

        monkeypatch.setattr(ctrl, "test_and_add_api_keys", _spy_add)
        fdlg = FirstRunKeyDialog(root, ctrl, validator=lambda k: (seen_fr.append(k) or True, "ok"))
        fdlg.v_keys.set("KEY_TWO")
        fdlg._on_save()
        assert seen_fr == ["KEY_TWO"]
        assert fr_used_validators and fr_used_validators[0]("UNVALIDATED_KEY")[0] in (False, True)
        # Specifically verify an unvalidated key calls our validator instead of blindly returning True
        seen_fr.clear()
        fr_used_validators[0]("KEY_EXTRA")
        assert seen_fr == ["KEY_EXTRA"]

        # M26: Demo mode disables key controls; HelpDialog wraps long lbl_status
        ctrl.is_demo = True
        sdlg_demo = SettingsDialog(root, ctrl, initial_tab="feed")
        assert str(sdlg_demo.btn_add_keys.cget("state")) == "disabled"
        sdlg_demo._close()

        hdlg = HelpDialog(root, ctrl)
        hdlg.lbl_status.config(text="Very long help status " * 12)
        hdlg.update_idletasks()
        assert hdlg.winfo_reqwidth() < 750
        hdlg._close()

        view.cleanup()
    finally:
        root.destroy()
