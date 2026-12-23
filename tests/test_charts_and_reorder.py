"""Tests for Milestone 1: #1 Open Chart & #4 Drag-to-Reorder."""
from __future__ import annotations

import json
import os
import tkinter as tk
from datetime import datetime, timezone

import pytest

import charts
from app_core import AppController
from config import Config
from conftest import tick
from models import StockConfig, ValidationError
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.common import TkTimers
from ui.editor import StockEditor
from ui.inbox import AlertInboxDialog
from ui.mini_tracker import MiniTrackerWindow
from ui.popup import AlertPopup
from ui.settings import SettingsDialog
from ui.widget import WidgetView

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)
_NEED_DISPLAY = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)


class _FakeLayer:
    def __init__(self):
        self.fits = []
        self.interactive_calls = []

    def fit(self, w, h):
        self.fits.append((w, h))

    def set_interactive(self, on):
        self.interactive_calls.append(on)


def _new_tk_root():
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
    return root


# ---------------------------------------------------------------------------
# 1. charts.py unit tests
# ---------------------------------------------------------------------------
def test_charts_builtin_providers_and_dotted_tickers():
    assert charts.build_chart_url("aapl", "tradingview") == "https://www.tradingview.com/chart/?symbol=AAPL"
    assert charts.build_chart_url("BRK.B", "tradingview") == "https://www.tradingview.com/chart/?symbol=BRK.B"
    assert charts.build_chart_url("BRK.B", "yahoo") == "https://finance.yahoo.com/quote/BRK-B/chart"
    assert charts.build_chart_url("BRK.B", "finviz") == "https://finviz.com/quote.ashx?t=BRK-B"
    assert charts.build_chart_url("KEY", "tradingview") == "https://www.tradingview.com/chart/?symbol=KEY"
    assert charts.build_chart_url("NVDA", "finviz") == "https://finviz.com/quote.ashx?t=NVDA"
    assert charts.build_chart_url("MSFT", "google") == "https://www.google.com/finance/?q=MSFT"
    # Unknown provider falls back to TradingView
    assert charts.build_chart_url("TSLA", "unknown") == "https://www.tradingview.com/chart/?symbol=TSLA"


def test_charts_custom_url_validation_and_blocked_symbols():
    norm = charts.validate_custom_chart_url(" https://stockanalysis.com/stocks/{symbol}/ ")
    assert norm == "https://stockanalysis.com/stocks/{SYMBOL}/"
    assert charts.build_chart_url("nvda", "custom", norm) == "https://stockanalysis.com/stocks/NVDA/"

    for bad_tpl in (
        "",
        "   ",
        "javascript:alert('{SYMBOL}')",
        "file:///C:/{SYMBOL}",
        "https://example.com/no-placeholder",
        "https://example.com/{SYMBOL} space",
        "/relative/{SYMBOL}",
    ):
        with pytest.raises(ValueError):
            charts.validate_custom_chart_url(bad_tpl)

    for bad_sym in ("", "FEED", "TEST", "ALERTS", "..", "...", "AAPL; rm -rf", "AAPL/../../etc"):
        assert charts.build_chart_url(bad_sym, "tradingview") is None


def test_charts_open_chart_url_refuses_non_http_and_uses_opener(monkeypatch):
    opened = []
    assert charts.open_chart_url("https://www.tradingview.com/chart/?symbol=AAPL", opener=opened.append) is True
    assert opened == ["https://www.tradingview.com/chart/?symbol=AAPL"]

    assert charts.open_chart_url("javascript:alert(1)", opener=opened.append) is False
    assert charts.open_chart_url("file:///C:/Windows/win.ini", opener=opened.append) is False
    assert len(opened) == 1

    def _boom(_u):
        raise RuntimeError("browser failed")

    assert charts.open_chart_url("https://finance.yahoo.com/quote/AAPL/chart", opener=_boom) is False

    wb_calls = []
    monkeypatch.setattr(charts.webbrowser, "open", lambda u, new=2: (wb_calls.append((u, new)), True)[1])
    assert charts.open_chart_url("https://finviz.com/quote.ashx?t=NVDA") is True
    assert wb_calls == [("https://finviz.com/quote.ashx?t=NVDA", 2)]


# ---------------------------------------------------------------------------
# 2. AppController chart & watchlist reorder tests
# ---------------------------------------------------------------------------
def test_controller_chart_settings_persist_and_open_chart(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    notifier = Notifier(Config(), NullBackends(), TkTimers, lambda: T0)
    ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)

    assert ctrl.get_chart_settings() == {"provider": "tradingview", "custom_url": ""}
    opened = []
    assert ctrl.open_chart("AAPL", opener=opened.append) == "https://www.tradingview.com/chart/?symbol=AAPL"
    assert opened[-1].endswith("symbol=AAPL")

    ctrl.set_chart_settings(provider="yahoo")
    assert ctrl.chart_url_for("AAPL") == "https://finance.yahoo.com/quote/AAPL/chart"

    with pytest.raises(ValueError):
        ctrl.set_chart_settings(provider="custom", custom_url="file:///bad/{SYMBOL}")
    # Failed validation leaves prior saved provider intact
    assert ctrl.get_chart_settings()["provider"] == "yahoo"

    ctrl.set_chart_settings(provider="custom", custom_url="https://charts.example.com/{symbol}")
    assert ctrl.open_chart("TTWO", opener=opened.append) == "https://charts.example.com/TTWO"

    ctrl2 = AppController(Config(), Store(tmp_path), MockProvider({}), notifier, now_fn=lambda: T0)
    assert ctrl2.get_chart_settings() == {
        "provider": "custom",
        "custom_url": "https://charts.example.com/{SYMBOL}",
    }


def test_controller_reorder_symbols_and_move_stock(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    notifier = Notifier(Config(), NullBackends(), TkTimers, lambda: T0)
    ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
    ctrl.add_stock(StockConfig(symbol="NVDA", category="WATCH"))

    ws_changes = []
    quote_notifies = []
    ctrl.on_symbols_changed = lambda: ws_changes.append(1)
    ctrl.add_quote_listener(lambda: quote_notifies.append(ctrl.symbols()))

    assert ctrl.symbols() == ["AAPL", "TTWO", "NVDA"]
    assert ctrl.reorder_symbols(["AAPL", "TTWO", "NVDA"]) is False
    assert quote_notifies == []

    assert ctrl.move_stock("NVDA", 0) is True
    assert ctrl.symbols() == ["NVDA", "AAPL", "TTWO"]
    assert ws_changes == []  # WS subscription set unchanged
    assert quote_notifies[-1] == ["NVDA", "AAPL", "TTWO"]

    saved_wl = json.loads(st.watchlist_path.read_text(encoding="utf-8"))
    saved_good = json.loads(st.last_good_path.read_text(encoding="utf-8"))
    assert [s["symbol"] for s in saved_wl["symbols"]] == ["NVDA", "AAPL", "TTWO"]
    assert [s["symbol"] for s in saved_good["symbols"]] == ["NVDA", "AAPL", "TTWO"]

    for bad_order in (
        ["AAPL", "TTWO"],
        ["AAPL", "AAPL", "NVDA"],
        ["AAPL", "TTWO", "MSFT"],
    ):
        with pytest.raises(ValidationError):
            ctrl.reorder_symbols(bad_order)
    with pytest.raises(ValidationError):
        ctrl.move_stock("MSFT", 0)


# ---------------------------------------------------------------------------
# 3. UI Tests (browser opener mocked)
# ---------------------------------------------------------------------------
@_NEED_DISPLAY
def test_settings_dialog_chart_provider_and_custom_url(tmp_path, monkeypatch):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)

        dlg = SettingsDialog(root, ctrl)
        root.update()
        assert dlg.v_chart_provider.get() == "TradingView"
        assert str(dlg.ent_chart_custom.cget("state")) == "disabled"

        dlg.v_chart_provider.set("Finviz")
        dlg._on_chart_provider_changed()
        assert ctrl.get_chart_settings()["provider"] == "finviz"
        assert dlg.lbl_status.cget("text") == "Saved"

        dlg.v_chart_provider.set("Custom URL")
        dlg._on_chart_provider_changed()
        assert str(dlg.ent_chart_custom.cget("state")) == "normal"

        dlg.v_chart_custom.set("not-a-url")
        dlg.btn_save_custom.invoke()
        assert "placeholder" in dlg.lbl_status.cget("text").lower() or "http" in dlg.lbl_status.cget("text").lower()
        assert ctrl.get_chart_settings()["provider"] == "finviz"

        dlg.v_chart_custom.set("https://example.org/t/{symbol}")
        dlg.btn_save_custom.invoke()
        assert dlg.lbl_status.cget("text") == "Saved"
        assert ctrl.get_chart_settings() == {
            "provider": "custom",
            "custom_url": "https://example.org/t/{SYMBOL}",
        }
        dlg.destroy()

        dlg2 = SettingsDialog(root, ctrl)
        root.update()
        assert dlg2.v_chart_provider.get() == "Custom URL"
        assert dlg2.v_chart_custom.get() == "https://example.org/t/{SYMBOL}"
        dlg2.destroy()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_popup_inbox_and_stock_editor_chart_buttons(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(charts.webbrowser, "open", lambda u, new=2: (opened.append(u), True)[1])

    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        ctrl.on_ticks([tick("211.00", "AAPL", T0, 200), tick("201.90", "TTWO", T0, 206)], T0)

        # 1. AlertPopup shows Chart button for stock alert without auto-acking
        acks = []
        popup_charts = []
        popup = AlertPopup(root, on_open_chart=popup_charts.append)
        popup.show("[HIGH] AAPL · Apple · $211.00 · 20:30 IST (RH)\nPrice greater than $210.00", "HIGH", 10, lambda: acks.append(1))
        root.update()
        assert popup.chart_btn is not None and popup.chart_btn.cget("text") == "Chart ↗"
        popup.chart_btn.invoke()
        assert popup_charts == ["AAPL"]
        assert acks == []

        # System alert popup omits Chart button
        popup.show("[HIGH] KEY · Finnhub key #1 is invalid", "HIGH", 10, lambda: None)
        root.update()
        assert popup.chart_btn is None
        popup.close()

        # 2. AlertInboxDialog card has Chart button
        assert ctrl.unacked_alerts()
        inbox = AlertInboxDialog(root, ctrl)
        root.update()
        chart_btn = inbox.cards[0]["buttons"]["chart"]
        assert chart_btn.cget("text") == "Chart ↗"
        chart_btn.invoke()
        assert opened == ["https://www.tradingview.com/chart/?symbol=AAPL"]
        inbox.destroy()

        # 3. StockEditor has Chart button
        ed = StockEditor(root, ctrl, "TTWO", lambda: T0, lambda: None, lambda: None)
        root.update()
        assert ed.btn_chart is not None and ed.btn_chart.cget("text") == "Chart ↗"
        ed.btn_chart.invoke()
        assert opened[-1] == "https://www.tradingview.com/chart/?symbol=TTWO"
        ed.destroy()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_hud_and_mini_tracker_right_click_context_menus(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(charts.webbrowser, "open", lambda u, new=2: (opened.append(u), True)[1])

    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        ctrl.on_ticks([tick("207.50", "AAPL", T0, 200), tick("201.90", "TTWO", T0, 206)], T0)
        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        view.render()
        root.update()

        # Verify card_polys count invariant (1 header + 2 rows = 3)
        card_polys = [
            i for i in view.canvas.find_all()
            if view.canvas.type(i) == "polygon"
            and not any(
                view.canvas.gettags(i) and tag in str(view.canvas.gettags(i))
                for tag in ("mini_toggle", "inbox_badge", "settings_gear", "main_filter", "calendar_btn")
            )
        ]
        assert len(card_polys) == 3

        # Hitbox resolves second row (TTWO) and opens right-click popover with actions
        ry1, ry2, sym = view._row_hitboxes[1]
        assert sym == "TTWO"
        assert view._symbol_at_canvas_y((ry1 + ry2) / 2) == "TTWO"
        assert view._symbol_at_canvas_y(0.0) is None

        ev_hud = type("E", (), {"y": (ry1 + ry2) / 2, "x_root": 140, "y_root": 180})()
        assert view._on_canvas_right_click(ev_hud) == "break"
        assert view._row_popover.is_open
        assert view._row_popover.action_labels() == [
            "Open Chart (TTWO) ↗",
            "Edit TTWO...",
            "---",
            "Filter...",
        ]
        view._row_popover.invoke(0)
        assert not view._row_popover.is_open
        assert opened[-1] == "https://www.tradingview.com/chart/?symbol=TTWO"

        assert view._on_canvas_right_click(ev_hud) == "break"
        view._row_popover.invoke(1)
        root.update()
        assert view.editing and view.panel.open_symbol == "TTWO"
        view.exit_edit()

        # Mini Tracker row right-click opens popover with chart, edit, inbox, filter, and close
        view.toggle_mini()
        root.update()
        assert isinstance(view.mini, MiniTrackerWindow)
        ev_mini = type("E", (), {"x_root": 180, "y_root": 220})()
        assert view.mini._on_row_right_click(ev_mini, "AAPL") == "break"
        assert view.mini._row_popover.is_open
        assert view.mini._row_popover.action_labels() == [
            "Open Chart (AAPL) ↗",
            "Edit AAPL...",
            "---",
            "Alerts Inbox",
            "Filter...",
            "Close Mini Tracker",
        ]
        view.mini._row_popover.invoke(0)
        assert not view.mini._row_popover.is_open
        assert opened[-1] == "https://www.tradingview.com/chart/?symbol=AAPL"
        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_edit_panel_drag_to_reorder_updates_watchlist_hud_and_mini(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        ctrl.add_stock(StockConfig(symbol="NVDA", category="WATCH"))
        ctrl.on_ticks([
            tick("207.50", "AAPL", T0, 200),
            tick("201.90", "TTWO", T0, 206),
            tick("140.00", "NVDA", T0, 138),
        ], T0)
        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        view.toggle_mini()
        view.enter_edit()
        root.update()

        panel = view.panel
        assert panel._row_order == ["AAPL", "TTWO", "NVDA"]
        box_ids_before = {sym: id(panel._rows[sym][0]) for sym in panel._row_order}

        # 1. Press & release below drag threshold on row text -> expands StockEditor (tap behavior)
        nvda_box, _ = panel._rows["NVDA"]
        nvda_y = nvda_box.winfo_rooty() + 10
        panel._on_row_press("NVDA", type("E", (), {"y_root": nvda_y})(), from_grip=False)
        panel._on_row_motion(type("E", (), {"y_root": nvda_y + 2})())
        assert panel._reordering is False
        panel._on_row_release()
        root.update()
        assert panel.open_symbol == "NVDA" and panel.editor is not None

        # Grip press & release below threshold does NOT open editor
        panel.toggle("NVDA")
        root.update()
        assert panel.open_symbol is None
        panel._on_row_press("TTWO", type("E", (), {"y_root": nvda_y})(), from_grip=True)
        panel._on_row_release()
        root.update()
        assert panel.open_symbol is None and panel._reordering is False

        # 2. Open an editor on AAPL, then drag NVDA past grip threshold -> auto-collapses editor,
        # spawns elevated ghost card + drop shadow + recessed slot placeholder, defers live refreshes
        panel.toggle("AAPL")
        root.update()
        assert panel.open_symbol == "AAPL" and panel.editor is not None
        nvda_y = panel._rows["NVDA"][0].winfo_rooty() + 10
        panel._on_row_press("NVDA", type("E", (), {"y_root": nvda_y})(), from_grip=True)
        panel._on_row_motion(type("E", (), {"y_root": nvda_y - 4})())
        root.update()
        assert panel._reordering is True
        assert panel.open_symbol is None and panel.editor is None
        assert panel._drag_ghost is not None and panel._drag_ghost.winfo_exists()
        assert panel._drag_shadow is not None and panel._drag_shadow.winfo_exists()
        assert panel._drag_slot is not None and panel._drag_slot.winfo_exists()

        # Refresh calls during drag defer cleanly without touching widgets
        panel.refresh()
        assert panel._pending_refresh is True

        # Move pointer to top of first slot -> targets index 0, siblings get shifted targets and ease on tick
        first_y_root = panel.inner.winfo_rooty() + 8
        panel._on_row_motion(type("E", (), {"y_root": first_y_root})())
        assert panel._drag_target_idx == 0
        assert panel._live_order == ["NVDA", "AAPL", "TTWO"]
        aapl_before_y = panel._row_cur_y["AAPL"]
        assert panel._row_target_y["AAPL"] > aapl_before_y
        panel._reorder_tick()
        assert panel._row_cur_y["AAPL"] > aapl_before_y

        # 3. Release -> zero-rebuild in-place re-pack (same Frame objects!), persists to watchlist & HUD/Mini
        panel._on_row_release()
        root.update()
        assert panel._reordering is False
        assert panel._pending_refresh is False
        assert panel._drag_ghost is None and panel._drag_shadow is None and panel._drag_slot is None
        assert {sym: id(panel._rows[sym][0]) for sym in panel._row_order} == box_ids_before
        assert ctrl.symbols() == ["NVDA", "AAPL", "TTWO"]
        assert panel._row_order == ["NVDA", "AAPL", "TTWO"]
        assert [r["symbol"] for r in view.mini._visible] == ["NVDA", "AAPL", "TTWO"]

        # Natural auto-sizing still works after drag (expanding StockEditor expands inner height cleanly)
        locked_h = panel.inner.winfo_height()
        panel.toggle("NVDA")
        root.update()
        assert panel.inner.winfo_reqheight() > locked_h

        view.exit_edit()
        root.update()
        assert [sym for _, _, sym in view._row_hitboxes] == ["NVDA", "AAPL", "TTWO"]
        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_edit_panel_escape_cancels_active_drag_without_saving(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        ctrl.add_stock(StockConfig(symbol="NVDA", category="WATCH"))
        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        view.enter_edit()
        root.update()

        panel = view.panel
        nvda_y = panel._rows["NVDA"][0].winfo_rooty() + 10
        panel._on_row_press("NVDA", type("E", (), {"y_root": nvda_y})(), from_grip=True)
        panel._on_row_motion(type("E", (), {"y_root": panel.inner.winfo_rooty() + 6})())
        assert panel._reordering is True and panel._drag_target_idx == 0

        # Pressing Escape mid-drag cancels reorder, restores original order, and keeps Edit Mode open
        ev = tk.Event()
        ev.widget = root
        view._escape(ev)
        root.update()

        assert view.editing is True
        assert panel._reordering is False
        assert panel._drag_ghost is None and panel._drag_slot is None
        assert panel._row_order == ["AAPL", "TTWO", "NVDA"]
        assert ctrl.symbols() == ["AAPL", "TTWO", "NVDA"]
        view.cleanup()
    finally:
        root.destroy()
