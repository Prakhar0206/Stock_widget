"""Integration tests for the Unified 2-Week Calendar wiring inside WidgetView, Mini Tracker, and AddStockDialog."""
from __future__ import annotations

import json
import os
import time
import tkinter as tk
from datetime import datetime, timezone

import pytest

from app_core import AppController
from config import Config
from conftest import tick
from notifier import Notifier, NullBackends
from providers.calendar_feeds import CalendarSnapshot, EarningsItem
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.calendar_panel import CalendarPanel, CalendarPopoutWindow
from ui.common import AMBER, BG2, MUTED, TkTimers
from ui.editor import AddStockDialog
from ui.widget import WidgetView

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

    def target_work_area(self):
        return (0, 0, 1920, 1040)


def _new_tk_root():
    last_exc = None
    for _ in range(8):
        try:
            root = tk.Tk()
            root.withdraw()
            return root
        except tk.TclError as exc:
            last_exc = exc
            time.sleep(0.05)
    raise last_exc


def _setup_app(tmp_path, *, snapshot: CalendarSnapshot | None = None):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        wl_data = json.loads(json.dumps(EXAMPLE))
        write(st.watchlist_path, wl_data)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        if snapshot is not None:
            ctrl.calendar_service._snapshot = snapshot
        ctrl.on_ticks(
            [
                tick("205.00", "AAPL", T0, 200),
                tick("200.00", "TTWO", T0, 202),
            ],
            T0,
        )
        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        view.render()
        return root, st, ctrl, layer, view
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        raise


@_NEED_DISPLAY
def test_calendar_header_button_calm_vs_urgent_and_tooltip(tmp_path):
    root, _st, ctrl, _layer, view = _setup_app(tmp_path)
    try:
        c = view.canvas
        cal_bbox = c.bbox("status_calendar_btn")
        flt_bbox = c.bbox("status_main_filter")
        assert cal_bbox is not None and flt_bbox is not None
        # Positioned immediately to the LEFT of the Filter pill
        assert cal_bbox[2] <= flt_bbox[0]
        assert len([i for i in c.find_all() if c.type(i) == "rectangle"]) == 0

        # Calm default when no urgent events exist
        assert c.itemcget(view._calendar_items["bg"], "fill") == BG2
        assert c.itemcget(view._calendar_items["lbl"], "fill") == MUTED
        assert view._calendar_items["dot"] is None
        assert "Calendar" in view.tooltips["status_calendar_btn"]

        # Inject urgent watchlist earnings today -> amber tint + dot + updated tooltip
        ctrl.calendar_service._snapshot = CalendarSnapshot(
            earnings=[
                EarningsItem(
                    symbol="AAPL",
                    company_name="Apple Inc.",
                    report_date="2026-10-14",
                    hour="amc",
                    eps_estimate=1.55,
                    revenue_estimate=90_000_000_000.0,
                    is_major=True,
                ),
            ],
        )
        ctrl._notify_calendar_listeners()
        root.update()

        assert view._calendar_items["urgent"] is True
        assert c.itemcget(view._calendar_items["bg"], "fill") == "#452A06"
        assert c.itemcget(view._calendar_items["lbl"], "fill") == AMBER
        assert view._calendar_items["dot"] is not None
        assert "AAPL" in view.tooltips["status_calendar_btn"]
        assert len([i for i in c.find_all() if c.type(i) == "rectangle"]) == 0

        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_calendar_panel_toggle_escape_edit_move_popout_hide_and_cleanup(tmp_path):
    root, _st, ctrl, layer, view = _setup_app(tmp_path)
    try:
        # Click calendar pill enters in-place CalendarPanel
        cal_bbox = view.canvas.bbox("status_calendar_btn")
        ev = type("E", (), {"x": (cal_bbox[0] + cal_bbox[2]) // 2, "y": (cal_bbox[1] + cal_bbox[3]) // 2})()
        view._on_calendar_release(ev)
        root.update_idletasks()
        assert view.in_calendar is True
        assert isinstance(view.calendar_panel, CalendarPanel)
        assert layer.interactive_calls[-1] is True

        # Esc returns cleanly to live HUD
        esc_ev = type("E", (), {"widget": root})()
        view._escape(esc_ev)
        root.update_idletasks()
        assert view.in_calendar is False
        assert view.calendar_panel is None
        assert layer.interactive_calls[-1] is False

        # enter_edit and enter_move_mode exit in-place calendar cleanly
        view.enter_calendar()
        assert view.in_calendar is True
        view.enter_edit()
        assert view.in_calendar is False
        assert view.editing is True
        view.exit_edit(force=True)

        view.enter_calendar()
        assert view.in_calendar is True
        view.enter_move_mode()
        assert view.in_calendar is False
        assert view.moving is True
        view.exit_move_mode()

        # popout_calendar exits in-place panel and creates CalendarPopoutWindow
        view.enter_calendar()
        view.popout_calendar()
        root.update_idletasks()
        assert view.in_calendar is False
        assert view.calendar_popout_open is True
        assert isinstance(view.calendar_popout, CalendarPopoutWindow)

        # Opacity propagates via apply_look
        view.apply_look({"opacity": 0.78})
        assert abs(view.calendar_popout.attributes("-alpha") - 0.78) < 0.05

        # Calling enter_calendar while popout is open keeps popout (no duplicate in-place panel)
        view.enter_calendar()
        assert view.in_calendar is False
        assert view.calendar_popout_open is True

        # Privacy hide withdraws popout and exits any in-place panel
        view.set_hidden(True)
        assert view.calendar_popout._privacy_hidden is True
        view.set_hidden(False)
        assert view.calendar_popout._privacy_hidden is False

        # Adding/removing a stock in Edit Mode refreshes an open CalendarPopoutWindow
        calls = []
        orig_refresh = view.calendar_popout.refresh
        view.calendar_popout.refresh = lambda: (calls.append(1), orig_refresh())
        view.enter_edit()
        view.panel._added("AAPL")
        assert len(calls) >= 1
        view.exit_edit(force=True)

        # Listener registered and removed cleanly on cleanup
        assert view._calendar_listener in ctrl._calendar_listeners
        view.cleanup()
        assert view._calendar_listener not in ctrl._calendar_listeners
        assert view.calendar_popout is None
        assert view.calendar_panel is None
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_open_add_stock_prefilled_and_popover_next_earnings_hud_and_mini(tmp_path):
    snap = CalendarSnapshot(
        earnings=[
            EarningsItem(
                symbol="AAPL",
                company_name="Apple Inc.",
                report_date="2026-10-20",
                hour="amc",
                eps_estimate=1.60,
                is_major=True,
            ),
        ],
    )
    root, _st, ctrl, _layer, view = _setup_app(tmp_path, snapshot=snap)
    try:
        # 1. Main HUD StockRowPopover shows Next Earnings for AAPL and hides it for TTWO
        ry1, ry2, sym = view._row_hitboxes[0]
        assert sym == "AAPL"
        view._on_canvas_right_click(type("E", (), {"y": (ry1 + ry2) / 2, "x_root": 120, "y_root": 160})())
        pop = view._row_popover
        assert pop.is_open
        assert "Next Earnings" in pop._lbl_earnings.cget("text")
        assert pop._lbl_earnings.winfo_manager() == "pack"

        ry1b, ry2b, symb = view._row_hitboxes[1]
        assert symb == "TTWO"
        view._on_canvas_right_click(type("E", (), {"y": (ry1b + ry2b) / 2, "x_root": 120, "y_root": 200})())
        assert pop.is_open
        assert pop._lbl_earnings.winfo_manager() == ""

        # 2. Mini Tracker rows carry earnings_text and popover renders it
        rows = {r["symbol"]: r for r in view._mini_rows()}
        assert "Next Earnings" in rows["AAPL"]["earnings_text"]
        assert rows["TTWO"]["earnings_text"] == ""

        view.toggle_mini()
        root.update()
        assert view.mini_open
        view.mini._on_row_right_click(type("E", (), {"x_root": 180, "y_root": 180})(), "AAPL")
        assert view.mini._row_popover.is_open
        assert "Next Earnings" in view.mini._row_popover._lbl_earnings.cget("text")
        assert view.mini._row_popover._lbl_earnings.winfo_manager() == "pack"

        view.mini._on_row_right_click(type("E", (), {"x_root": 180, "y_root": 220})(), "TTWO")
        assert view.mini._row_popover._lbl_earnings.winfo_manager() == ""

        # 3. open_add_stock_prefilled opens AddStockDialog pre-filled with ticker
        view.open_add_stock_prefilled("msft")
        root.update_idletasks()
        assert view.editing is True
        dlg = view.panel._add_dlg
        assert isinstance(dlg, AddStockDialog) and dlg.winfo_exists()
        assert dlg.v_sym.get() == "MSFT"
        dlg.destroy()

        # Backwards-compatible constructor without initial_query
        dlg2 = AddStockDialog(root, ctrl, lambda _s: None)
        assert dlg2.v_sym.get() == ""
        dlg2.destroy()

        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_in_place_calendar_skips_quote_tick_rebuild_and_prefill_uses_local_name(tmp_path):
    root, _st, ctrl, _layer, view = _setup_app(tmp_path)
    try:
        view.enter_calendar()
        root.update_idletasks()
        assert view.in_calendar is True

        calls = []
        orig_refresh = view.calendar_panel.refresh
        view.calendar_panel.refresh = lambda: (calls.append(1), orig_refresh())

        # Unchanged watchlist + ET date on quote tick -> MUST NOT rebuild calendar panel
        view.refresh(force=False)
        assert calls == []

        # Calendar listener update -> MUST refresh calendar panel
        view._on_calendar_changed()
        assert len(calls) == 1

        # Watchlist change -> MUST refresh calendar panel
        orig_symbols = ctrl.symbols
        ctrl.symbols = lambda: list(orig_symbols()) + ["MSFT"]
        view.refresh(force=False)
        assert len(calls) == 2
        ctrl.symbols = orig_symbols

        # force=True -> MUST refresh calendar panel
        view.refresh(force=True)
        assert len(calls) == 3

        view.exit_calendar()

        # open_add_stock_prefilled("META") populates local company name even before Yahoo enrichment
        view.open_add_stock_prefilled("META")
        root.update_idletasks()
        dlg = view.panel._add_dlg
        assert isinstance(dlg, AddStockDialog) and dlg.winfo_exists()
        assert dlg.v_sym.get() == "META"
        assert "Meta" in dlg.v_nick.get()
        assert dlg._auto_nick_sym == "META"
        dlg.destroy()

        view.cleanup()
    finally:
        root.destroy()
