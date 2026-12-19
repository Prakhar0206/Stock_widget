"""Tests for the Main Widget stock display filter (matching Mini Tracker filter semantics)."""
from __future__ import annotations

import json
import os
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal as Dc

import pytest

from app_core import AppController
from config import Config
from conftest import al, tick
from models import StockConfig
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.common import TkTimers
from ui.mini_tracker import MiniTrackerSettingsDialog, StockFilterDialog
from ui.widget import TICK_FLASH_UP, WidgetView

# 2026-10-14 15:00 UTC == 11:00 ET (REGULAR)
T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)
_NEED_DISPLAY = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)


class _FakeLayer:
    def __init__(self):
        self.fits = []
        self.interactive_calls = []
        self.hidden_calls = []
        self.on_peek_change = None
        self.peeking = False

    def fit(self, w, h):
        self.fits.append((w, h))

    def set_interactive(self, on):
        self.interactive_calls.append(on)

    def set_hidden(self, on):
        self.hidden_calls.append(on)


class _FakeBackends(NullBackends):
    def __init__(self):
        self.popups = []
        self.toasts = []
        self.sounds = []

    def sound_play(self, tone, duration_s=0):
        self.sounds.append((tone, duration_s))

    def toast_show(self, title, body, persistent=False):
        self.toasts.append((title, body, persistent))

    def popup_show(self, text, priority, seconds, on_ack):
        self.popups.append((text, priority, seconds))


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


def _setup_app(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        wl_data = json.loads(json.dumps(EXAMPLE))
        wl_data["symbols"].append(
            {"symbol": "NVDA", "category": "WATCH", "nickname": "Nvidia", "alerts": []}
        )
        write(st.watchlist_path, wl_data)
        backends = _FakeBackends()
        notifier = Notifier(Config(), backends, TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        ctrl.on_ticks(
            [
                tick("205.00", "AAPL", T0, 200),
                tick("200.00", "TTWO", T0, 202),
                tick("130.00", "NVDA", T0, 125),
            ],
            T0,
        )
        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        view.render()
        return root, st, backends, notifier, ctrl, layer, view
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        raise


def test_main_filter_persistence_normalization_and_mini_independence(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    notifier = Notifier(Config(), NullBackends(), None, lambda: T0)
    ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)

    assert ctrl.get_main_filter_state() == {"category_filter": "ALL", "selected_symbols": [], "empty_by_deletion": False}

    saved = ctrl.set_main_filter_state({
        "category_filter": " hold ",
        "selected_symbols": [" aapl ", 123, "", "AAPL", "ttwo"],
    })
    assert saved == {"category_filter": "HOLD", "selected_symbols": ["AAPL", "TTWO"], "empty_by_deletion": False}

    # Mini Tracker state remains independent
    ctrl.set_mini_tracker_state({"category_filter": "WATCH", "selected_symbols": ["MSFT"]})
    assert ctrl.get_main_filter_state() == {"category_filter": "HOLD", "selected_symbols": ["AAPL", "TTWO"], "empty_by_deletion": False}
    assert ctrl.get_mini_tracker_state()["category_filter"] == "WATCH"
    assert ctrl.get_mini_tracker_state()["selected_symbols"] == ["MSFT"]
    assert ctrl.get_mini_tracker_state()["empty_by_deletion"] is False

    # Invalid category resets to ALL; persisted atomically to state.json
    ctrl.set_main_filter_state({"category_filter": "BOGUS"})
    assert ctrl.get_main_filter_state() == {"category_filter": "ALL", "selected_symbols": ["AAPL", "TTWO"], "empty_by_deletion": False}

    ctrl2 = AppController(Config(), Store(tmp_path), MockProvider({}), notifier, now_fn=lambda: T0)
    assert ctrl2.get_main_filter_state() == {"category_filter": "ALL", "selected_symbols": ["AAPL", "TTWO"], "empty_by_deletion": False}

    # Invariants: missing/non-bool defaults to False; non-empty selected_symbols forces False;
    # non-filter mini_tracker patches preserve empty_by_deletion; filter patches clear it.
    assert ctrl._normalize_filter_state({"category_filter": "ALL", "selected_symbols": []})["empty_by_deletion"] is False
    assert ctrl._normalize_filter_state({"empty_by_deletion": "yes"})["empty_by_deletion"] is False
    assert ctrl._normalize_filter_state({"selected_symbols": ["AAPL"], "empty_by_deletion": True})["empty_by_deletion"] is False
    ctrl.set_main_filter_state({"selected_symbols": [], "empty_by_deletion": True})
    assert ctrl.get_main_filter_state()["empty_by_deletion"] is True
    ctrl.set_main_filter_state({"category_filter": "BUY"})
    assert ctrl.get_main_filter_state()["empty_by_deletion"] is False
    ctrl.set_mini_tracker_state({"selected_symbols": [], "empty_by_deletion": True})
    assert ctrl.get_mini_tracker_state()["empty_by_deletion"] is True
    ctrl.set_mini_tracker_state({"pos_x": 100, "enabled": True})
    assert ctrl.get_mini_tracker_state()["empty_by_deletion"] is True
    ctrl.set_mini_tracker_state({"category_filter": "ALL"})
    assert ctrl.get_mini_tracker_state()["empty_by_deletion"] is False


@_NEED_DISPLAY
def test_main_filter_hud_header_button_filtering_and_zero_leak(tmp_path):
    root, st, _backends, _notifier, ctrl, _layer, view = _setup_app(tmp_path)
    try:
        c = view.canvas
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["AAPL", "TTWO", "NVDA"]
        assert len([i for i in c.find_all() if c.type(i) == "rectangle"]) == 0

        # Header button sits to the left of inbox badge and shows unfiltered tooltip
        f_bbox = c.bbox("status_main_filter")
        i_bbox = c.bbox("status_inbox_badge")
        assert f_bbox is not None and i_bbox is not None
        assert f_bbox[2] <= i_bbox[0]
        assert view.tooltips["status_main_filter"] == "Filter stocks (showing all)"
        assert c.tag_bind("status_main_filter", "<Enter>")
        assert c.tag_bind("status_main_filter", "<Leave>")

        # Apply ticker filter via controller + refresh
        ctrl.set_main_filter_state({"selected_symbols": ["NVDA", "AAPL"]})
        view.refresh()
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["AAPL", "NVDA"]
        assert view.tooltips["status_main_filter"] == "Filtered: 2 of 3 stocks shown (click to edit)"
        assert any("2/3" in c.itemcget(i, "text") for i in c.find_withtag("main_filter_label"))
        assert len([i for i in c.find_all() if c.type(i) == "rectangle"]) == 0

        # Respects Edit Mode reorder order
        ctrl.reorder_symbols(["NVDA", "TTWO", "AAPL"])
        view.refresh()
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["NVDA", "AAPL"]

        # Category filter alone narrows without needing selected_symbols
        ctrl.set_main_filter_state({"category_filter": "BUY", "selected_symbols": []})
        view.refresh()
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["TTWO"]
        assert view.tooltips["status_main_filter"] == "Filtered: 1 of 3 stocks shown (click to edit)"

        # Zero Tcl command leaks on repeated renders
        baseline = len(c._tclCommands)
        for step in range(15):
            ctrl.on_ticks([tick(f"{200 + step * 0.05:.2f}", "TTWO", T0, 202)], T0)
            view.render()
        assert len(c._tclCommands) == baseline

        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_main_filter_dialog_popover_and_lifecycle_cleanup(tmp_path):
    root, _st, _backends, _notifier, ctrl, layer, view = _setup_app(tmp_path)
    try:
        c = view.canvas
        assert StockFilterDialog is MiniTrackerSettingsDialog

        # Click header filter pill opens dialog aligned top-left
        f_bbox = c.bbox("status_main_filter")
        click_ev = type("E", (), {"x": (f_bbox[0] + f_bbox[2]) // 2, "y": (f_bbox[1] + f_bbox[3]) // 2})()
        view._on_filter_release(click_ev)
        root.update()
        assert view._filter_dlg is not None and view._filter_dlg.winfo_exists()
        assert isinstance(view._filter_dlg, StockFilterDialog)

        # Clicking again toggles it closed
        view._on_filter_release(click_ev)
        root.update()
        assert view._filter_dlg is None

        # Open via row right-click popover -> Filter...
        ry1, ry2, sym = view._row_hitboxes[0]
        assert sym == "AAPL"
        ev_hud = type("E", (), {"y": (ry1 + ry2) / 2, "x_root": 140, "y_root": 180})()
        assert view._on_canvas_right_click(ev_hud) == "break"
        assert view._row_popover.action_labels()[-1] == "Filter..."
        view._row_popover.invoke(3)
        root.update()
        assert view._filter_dlg is not None and view._filter_dlg.winfo_exists()

        # Select NVDA in dialog -> live updates HUD & syncs on stock addition
        view._filter_dlg.vars["NVDA"].set(True)
        view._filter_dlg._toggle()
        root.update()
        assert [s for _y1, _y2, s in view._row_hitboxes] == ["NVDA"]
        assert ctrl.get_main_filter_state()["selected_symbols"] == ["NVDA"]

        # Adding a stock live updates dialog checkboxes while keeping HUD filter active
        ctrl.add_stock(StockConfig("MSFT", "WATCH", "Microsoft"))
        view._sync_filter_dialog()
        root.update()
        assert "MSFT" in view._filter_dlg.vars
        assert [s for _y1, _y2, s in view._row_hitboxes] == ["NVDA"]

        # Category change refreshes label in open filter dialog and category filter match
        ctrl.update_stock(StockConfig("MSFT", "BUY", "Microsoft"))
        view._sync_filter_dialog()
        assert any(txt == "BUY" for txt in (r.category for r in ctrl.row_views(T0)))

        # Live opacity update propagates to open filter dialog
        view.apply_look({"opacity": 0.80})
        assert view._filter_dlg._alpha == pytest.approx(0.85, abs=0.01)

        # Entering Edit Mode closes filter dialog AND EditPanel still displays ALL stocks
        view.enter_edit()
        root.update()
        assert view._filter_dlg is None
        assert set(view.panel._rows.keys()) == {"AAPL", "TTWO", "NVDA", "MSFT"}
        view.exit_edit()

        # Disabled during Move Mode & closes if open before Move Mode / Hide / Peek-exit
        view.open_main_filter()
        assert view._filter_dlg is not None
        view.enter_move_mode()
        assert view._filter_dlg is None
        view._on_filter_release(click_ev)
        assert view._filter_dlg is None
        view.exit_move_mode()

        view.open_main_filter()
        assert view._filter_dlg is not None
        view.set_hidden(True)
        assert view._filter_dlg is None
        view.set_hidden(False)

        view.open_main_filter()
        assert view._filter_dlg is not None
        view._on_peek_change(False)
        assert view._filter_dlg is None

        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_main_filter_deletion_empty_state_hidden_alerts_and_rh_tick_flash(tmp_path):
    root, _st, backends, _notifier, ctrl, _layer, view = _setup_app(tmp_path)
    try:
        # Arm an alert on AAPL (which we will hide from Main HUD)
        ctrl.save_alert("AAPL", al("a1", "greater_than", "220", prio="MEDIUM"), choice="wait_cross")

        # Select only TTWO on Main HUD
        ctrl.set_main_filter_state({"selected_symbols": ["TTWO"]})
        view.refresh()
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["TTWO"]

        # Deleting a non-selected stock keeps selection untouched; deleting LAST selected shows empty-filter message
        ctrl.remove_stock("NVDA")
        view.refresh()
        assert ctrl.get_main_filter_state()["selected_symbols"] == ["TTWO"]
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["TTWO"]

        ctrl.remove_stock("TTWO")
        view.refresh()
        assert ctrl.get_main_filter_state()["selected_symbols"] == []
        assert view._row_hitboxes == []
        assert view.tooltips["status_main_filter"] == "Filtered: 0 of 1 stocks shown (click to edit)"
        texts = [
            view.canvas.itemcget(i, "text")
            for i in view.canvas.find_all()
            if view.canvas.type(i) == "text"
        ]
        assert "No stocks matching filter" in texts

        # Dialog Clear button restores showing all rows
        view.open_main_filter()
        view._filter_dlg._clear()
        view._filter_dlg.destroy()
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["AAPL"]

        # Zero-match category filter still keeps hidden stock alerts firing normally
        pop_before = len(backends.popups)
        ctrl.set_main_filter_state({"category_filter": "HOLD"})
        view.refresh()
        assert view._row_hitboxes == []
        assert "AAPL" in ctrl.symbols()

        ctrl.on_ticks([tick("225.00", "AAPL", T0, 200)], T0)
        view.refresh()
        assert len(backends.popups) == pop_before + 1
        assert "AAPL" in backends.popups[-1][0]
        assert ctrl.unacked_summary()["total"] >= 1
        # Filtered out AAPL does NOT get added to HUD tick flashes while hidden
        assert "AAPL" not in view._active_tick_flashes()

        # When AAPL IS visible, RH tick up flashes it normally
        ctrl.set_main_filter_state({"category_filter": "ALL"})
        view.refresh()
        ctrl.on_ticks([tick("226.00", "AAPL", T0, 200)], T0)
        view.render()
        assert view._active_tick_flashes().get("AAPL") == "up"
        assert any(
            view.canvas.itemcget(i, "text") == "226.00" and view.canvas.itemcget(i, "fill") == TICK_FLASH_UP
            for i in view.canvas.find_all()
            if view.canvas.type(i) == "text"
        )

        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_empty_by_deletion_persists_across_restart_and_resets_on_clear(tmp_path):
    from ui.mini_tracker import MiniTrackerWindow

    root, st, _backends, _notifier, ctrl, _layer, view = _setup_app(tmp_path)
    mini1 = None
    try:
        ctrl.set_main_filter_state({"selected_symbols": ["TTWO"]})
        ctrl.set_mini_tracker_state({"enabled": True, "selected_symbols": ["TTWO"]})
        view.refresh()
        mini1 = MiniTrackerWindow(
            root,
            get_state=ctrl.get_mini_tracker_state,
            set_state=ctrl.set_mini_tracker_state,
            get_rows=view._mini_rows,
            get_alerts=lambda: (0, "warn"),
            acknowledge=lambda: None,
            on_closed=lambda: None,
        )
        root.update()
        assert [sym for _y1, _y2, sym in view._row_hitboxes] == ["TTWO"]
        assert [r["symbol"] for r in mini1._visible] == ["TTWO"]

        # Delete the sole selected symbol -> both HUD and Mini Tracker go blank and persist flag
        ctrl.remove_stock("TTWO")
        view.refresh()
        mini1.refresh()
        root.update()
        assert view._row_hitboxes == []
        assert mini1._visible == []
        raw_state = json.loads(st.state_path.read_text(encoding="utf-8"))
        assert raw_state["main_filter"]["empty_by_deletion"] is True
        assert raw_state["main_filter"]["selected_symbols"] == []
        assert raw_state["mini_tracker"]["empty_by_deletion"] is True
        assert raw_state["mini_tracker"]["selected_symbols"] == []
    finally:
        if mini1 is not None:
            mini1.destroy()
        view.cleanup()

    # Simulate full restart: fresh AppController, WidgetView, and MiniTrackerWindow from disk
    notifier2 = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
    ctrl2 = AppController(Config(), Store(tmp_path), MockProvider({}), notifier2, now_fn=lambda: T0)
    view2 = WidgetView(root, ctrl2, _FakeLayer(), {}, now_fn=lambda: T0)
    mini2 = None
    try:
        view2.refresh()
        mini2 = MiniTrackerWindow(
            root,
            get_state=ctrl2.get_mini_tracker_state,
            set_state=ctrl2.set_mini_tracker_state,
            get_rows=view2._mini_rows,
            get_alerts=lambda: (0, "warn"),
            acknowledge=lambda: None,
            on_closed=lambda: None,
        )
        root.update()
        assert ctrl2.get_main_filter_state()["empty_by_deletion"] is True
        assert ctrl2.get_mini_tracker_state()["empty_by_deletion"] is True
        assert view2._row_hitboxes == []
        assert mini2._visible == []

        # Clicking Clear in both dialogs resets empty_by_deletion and restores remaining stocks
        view2.open_main_filter()
        view2._filter_dlg._clear()
        view2._filter_dlg.destroy()
        mini2.open_settings()
        mini2._settings._clear()
        mini2._settings.destroy()
        root.update()
        assert ctrl2.get_main_filter_state()["empty_by_deletion"] is False
        assert ctrl2.get_mini_tracker_state()["empty_by_deletion"] is False
        assert [sym for _y1, _y2, sym in view2._row_hitboxes] == ["AAPL", "NVDA"]
        assert [r["symbol"] for r in mini2._visible] == ["AAPL", "NVDA"]
    finally:
        if mini2 is not None:
            mini2.destroy()
        view2.cleanup()

    # Simulate another restart after Clear to confirm reset persisted
    notifier3 = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
    ctrl3 = AppController(Config(), Store(tmp_path), MockProvider({}), notifier3, now_fn=lambda: T0)
    assert ctrl3.get_main_filter_state()["empty_by_deletion"] is False
    assert ctrl3.get_mini_tracker_state()["empty_by_deletion"] is False
    root.destroy()
