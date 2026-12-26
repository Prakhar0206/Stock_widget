"""Comprehensive tests for Wave 2 of the Command Bento Visual Overhaul.

Covers all 4 always-visible / floating surfaces:
1. Main Desktop Bento HUD (680px, 2-col grid, odd-count left alignment, rails, alert pills,
   live RH tick-up/down highlights, real Day Range micro-bars, 2D hitboxes) + Bottom Utility Dock
   (5 controls, in-place clock update, Lucide outage icons, zero raw Unicode emojis).
2. Mini Tracker (2px rails, Lucide header icons, alert pill) + borderless Filter Popover.
3. Right-Click Stock Context Popover (Next Earnings strip, 2x2 grid, wired + Add Alert action).
4. AlertPopup (4px semantic left rail, indigo Acknowledge, Lucide Chart button, zero emojis).
"""
from __future__ import annotations

import os
import time
import tkinter as tk
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dc

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

import ui.common as common
from app_core import AppController, ProblemIconView
from config import Config
from models import Alert, PriceTick, StockConfig
from notifier import Notifier, NullBackends
from providers.calendar_feeds import CalendarSnapshot, EarningsItem
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.editor import AlertEditorPanel
from ui.mini_tracker import MiniTrackerWindow, StockFilterDialog
from ui.popup import AlertPopup
from ui.widget import (
    BENTO_RAIL_COLORS,
    HUD_WIDTH,
    TICK_DOWN_BG,
    WidgetView,
)

T_REG = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)  # 11:00 ET (REGULAR)

_FORBIDDEN_EMOJIS = (
    "☀️", "🌙", "🌅", "🌇", "📅", "🔔", "⚙", "🔇", "🚨", "🔑", "⏳", "📶", "☁", "✕", "↗", "✥", "↺", "✓",
)


class FakeLayer:
    def __init__(self, work_area=(0, 0, 1920, 1040)):
        self.fits: list[tuple[int, int]] = []
        self.interactive_calls: list[bool] = []
        self.hidden_calls: list[bool] = []
        self.work_area = work_area
        self.on_peek_change = None
        self.peeking = False
        self.look: dict = {}

    def fit(self, w: int, h: int) -> None:
        self.fits.append((int(w), int(h)))

    def set_interactive(self, on: bool) -> None:
        self.interactive_calls.append(bool(on))

    def set_hidden(self, on: bool) -> None:
        self.hidden_calls.append(bool(on))

    def target_work_area(self) -> tuple[int, int, int, int]:
        return self.work_area

    def work_area_size(self) -> tuple[int, int]:
        wl, wt, wr, wb = self.work_area
        return wr - wl, wb - wt


def _new_root() -> tk.Tk:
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


def _tick_range(price, sym, ts, prev, *, day_low=None, day_high=None):
    p = Dc(str(price))
    pc = Dc(str(prev))
    chg = p - pc
    pct = (chg / pc) * Dc("100") if pc else None
    return PriceTick(
        symbol=sym,
        price=p,
        prev_close=pc,
        change=chg,
        change_pct=pct,
        day_high=Dc(str(day_high)) if day_high is not None else None,
        day_low=Dc(str(day_low)) if day_low is not None else None,
        provider_time=ts,
        fetched_at=ts,
        source="mock",
    )


def _setup(tmp_path, *, snapshot: CalendarSnapshot | None = None, work_area=(0, 0, 1920, 1040)):
    root = _new_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        cfg = Config()
        notifier = Notifier(cfg, NullBackends(), common.TkTimers(root), lambda: T_REG)
        ctrl = AppController(cfg, st, MockProvider({}), notifier, now_fn=lambda: T_REG)
        if snapshot is not None and getattr(ctrl, "calendar_service", None) is not None:
            ctrl.calendar_service._snapshot = snapshot
        layer = FakeLayer(work_area=work_area)
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T_REG)
        return root, ctrl, view, layer, st
    except Exception:
        root.destroy()
        raise


def _canvas_texts(c: tk.Canvas) -> list[str]:
    return [c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text"]


def _assert_no_emojis(texts: list[str], context: str) -> None:
    joined = " ".join(texts)
    for em in _FORBIDDEN_EMOJIS:
        assert em not in joined, f"Unexpected raw emoji {em!r} in {context}: {joined!r}"


def _all_widget_texts(w: tk.Misc) -> list[str]:
    out: list[str] = []
    try:
        if isinstance(w, (tk.Label, tk.Button, tk.Checkbutton)):
            t = str(w.cget("text") or "")
            if t:
                out.append(t)
    except tk.TclError:
        return out
    for ch in w.winfo_children():
        out.extend(_all_widget_texts(ch))
    return out


# ---------------------------------------------------------------------------
# 1. Main Desktop Bento HUD (680px, 2-col grid, odd alignment, rails, ticks)
# ---------------------------------------------------------------------------
def test_bento_hud_680px_two_column_grid_odd_alignment_and_alert_pills(tmp_path):
    root, ctrl, view, layer, _st = _setup(tmp_path)
    try:
        ctrl.add_stock(StockConfig(symbol="NVDA", category="HOLD", nickname="NVIDIA"))
        ctrl.add_stock(StockConfig(symbol="MSFT", category="WATCH", nickname="Microsoft"))
        ctrl.add_stock(StockConfig(symbol="AMZN", category="BUY", nickname="Amazon"))
        # 5 stocks total (odd count) -> 3 rows, 5th card left-aligned in col 1
        ctrl.save_alert("AAPL", Alert(id="bh-1", operator="greater_than", value=Dc("250"), trigger="once"), choice="wait_cross")
        ctrl.on_ticks(
            [
                _tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
                _tick_range("201.90", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
                _tick_range("130.87", "NVDA", T_REG, 126, day_low=124.0, day_high=134.0),
                _tick_range("424.18", "MSFT", T_REG, 422),  # no day range -> track only, no fill bar
                _tick_range("207.94", "AMZN", T_REG, 204, day_low=202.0, day_high=209.0),
            ],
            T_REG,
        )
        view.render()
        c = view.canvas
        assert layer.fits[-1][0] == HUD_WIDTH == 680

        assert len(c.find_withtag("bento_card")) == 5
        assert len(c.find_withtag("bento_dock")) == 1
        assert len(view._row_hitboxes) == 5

        # Row 0: col 0 and col 1 have identical widths and y-coords
        x1_0, y1_0, x2_0, y2_0, sym0 = view._row_hitboxes[0]
        x1_1, y1_1, x2_1, y2_1, sym1 = view._row_hitboxes[1]
        assert (x2_0 - x1_0) == (x2_1 - x1_1)
        assert y1_0 == y1_1 and x1_1 > x2_0

        # Odd 5th card sits left-aligned in column 0 with identical card width (never stretched)
        x1_4, y1_4, x2_4, y2_4, sym4 = view._row_hitboxes[4]
        assert sym4 == "AMZN"
        assert x1_4 == x1_0 and (x2_4 - x1_4) == (x2_0 - x1_0)
        assert y1_4 > y2_0

        # Category rails present for HOLD / BUY / SELL / WATCH
        rails = [c.itemcget(i, "fill").upper() for i in c.find_withtag("bento_rail")]
        assert BENTO_RAIL_COLORS["HOLD"].upper() in rails
        assert BENTO_RAIL_COLORS["BUY"].upper() in rails
        assert BENTO_RAIL_COLORS["WATCH"].upper() in rails

        # Alert count pill hidden when 0 alerts; shown ONLY for stocks with alerts > 0
        alert_texts = [c.itemcget(i, "text") for i in c.find_withtag("bento_alert_text")]
        assert not any(t.startswith("0 alert") for t in alert_texts)
        assert any("alert" in t for t in alert_texts)

        # Day Range micro-bar: 5 tracks, exactly 4 filled bars (MSFT has no day_low/day_high)
        assert len(c.find_withtag("bento_range_track")) == 5
        assert len(c.find_withtag("bento_range_fill")) == 4

        # Zero raw Unicode emojis on the entire HUD canvas
        _assert_no_emojis(_canvas_texts(c), "Main Bento HUD")
        view.cleanup()
    finally:
        root.destroy()


def test_bento_hud_live_rh_tick_highlights_and_2d_hitboxes(tmp_path):
    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        ctrl.on_ticks(
            [
                _tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
                _tick_range("201.90", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
            ],
            T_REG,
        )
        view.render()

        # Live RH tick-up on AAPL (col 0) and tick-down on TTWO (col 1)
        ctrl.on_ticks(
            [
                _tick_range("208.25", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
                _tick_range("201.10", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
            ],
            T_REG,
        )
        view.refresh()
        c = view.canvas
        aapl_card = c.find_withtag("card_AAPL")[0]
        ttwo_card = c.find_withtag("card_TTWO")[0]
        assert c.itemcget(aapl_card, "fill").upper() == common.GREEN_TICK_BG
        assert c.itemcget(aapl_card, "outline").upper() == common.GREEN_SOLID
        assert c.itemcget(ttwo_card, "fill").upper() == TICK_DOWN_BG.upper()
        assert c.itemcget(ttwo_card, "outline").upper() == common.RED_SOLID

        # 2D hitboxes: col 0 (AAPL) and col 1 (TTWO) resolve distinctly
        x1_0, y1_0, x2_0, y2_0, sym0 = view._row_hitboxes[0]
        x1_1, y1_1, x2_1, y2_1, sym1 = view._row_hitboxes[1]
        assert sym0 == "AAPL" and sym1 == "TTWO"
        assert view._symbol_at_canvas_xy((x1_0 + x2_0) / 2, (y1_0 + y2_0) / 2) == "AAPL"
        assert view._symbol_at_canvas_xy((x1_1 + x2_1) / 2, (y1_1 + y2_1) / 2) == "TTWO"
        assert view._symbol_at_canvas_xy((x2_0 + x1_1) / 2, (y1_0 + y2_0) / 2) is None

        # Double-clicking column 2 (TTWO) opens Edit Mode expanded to TTWO
        view._on_canvas_double_click(type("E", (), {"x": (x1_1 + x2_1) / 2, "y": (y1_1 + y2_1) / 2})())
        root.update_idletasks()
        assert view.editing is True and view.panel.open_symbol == "TTWO"
        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 2. Bottom Utility Dock: 5 controls, in-place clock, outage Lucide icons
# ---------------------------------------------------------------------------
def test_bottom_dock_five_controls_outage_icons_and_inplace_clock(tmp_path, monkeypatch):
    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        ctrl.on_ticks([_tick_range("207.50", "AAPL", T_REG, 200)], T_REG)
        ctrl.notifier.muted = True
        ctrl.extra_problems = [
            ProblemIconView("offline", "🚫📶", "red", "", "Offline"),
            ProblemIconView("server_down", "☁️❌", "amber", "Y", "Finnhub down"),
            ProblemIconView("key_invalid", "🔑❌", "red", "1", "Key 1 rejected"),
        ]
        view.render()
        c = view.canvas

        # All 5 right-side dock controls ordered left-to-right: Calendar < Filter < Bell < Mini < Settings
        cal_b = c.bbox("status_calendar_btn")
        flt_b = c.bbox("status_main_filter")
        bell_b = c.bbox("status_inbox_badge")
        mini_b = c.bbox("status_mini_tracker")
        gear_b = c.bbox("status_settings_gear")
        assert cal_b[2] <= flt_b[0] <= flt_b[2] <= bell_b[0] <= bell_b[2] <= mini_b[0] <= mini_b[2] <= gear_b[0]

        # Outage & muted items are rendered as Canvas images (Lucide PNGs), NOT raw emojis
        for tag in ("status_problem_0", "status_problem_1", "status_problem_2", "status_muted"):
            items = c.find_withtag(tag)
            assert any(c.type(i) == "image" for i in items), f"Expected Lucide image for {tag}"
        _assert_no_emojis(_canvas_texts(c), "Bottom Utility Dock with outages")

        # In-place clock update skips canvas.delete("all")
        deletes = []
        orig_del = c.delete
        monkeypatch.setattr(c, "delete", lambda *a: (deletes.append(a), orig_del(*a))[1])
        t_next = T_REG + timedelta(minutes=1)
        view.now_fn = lambda: t_next
        view.refresh(force=False)
        assert deletes == []
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 3. Right-Click Popover Next Earnings + Wired + Add Alert (HUD & Mini)
# ---------------------------------------------------------------------------
def test_popover_next_earnings_and_wired_add_alert_from_hud_and_mini(tmp_path):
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
    root, ctrl, view, _layer, _st = _setup(tmp_path, snapshot=snap)
    try:
        ctrl.on_ticks(
            [
                _tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
                _tick_range("201.90", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
            ],
            T_REG,
        )
        view.render()
        rx1, ry1, rx2, ry2, sym = view._row_hitboxes[0]
        assert sym == "AAPL"

        view._on_canvas_right_click(
            type("E", (), {"x": (rx1 + rx2) / 2, "y": (ry1 + ry2) / 2, "x_root": 120, "y_root": 120})()
        )
        pop = view._row_popover
        assert pop.is_open
        assert "Next Earnings" in pop._lbl_earnings.cget("text")
        assert pop._lbl_earnings.winfo_manager() == "pack"
        assert pop.action_labels() == ["Edit Stock", "+ Add Alert", "Open Chart", "Filter..."]
        _assert_no_emojis(_all_widget_texts(pop.win), "StockRowPopover")

        # Clicking "+ Add Alert" enters Edit Mode on AAPL and pushes fresh AlertEditorPanel(None)
        pop.invoke(1)
        root.update_idletasks()
        assert view.editing is True and view.panel.open_symbol == "AAPL"
        assert view._view_stack[-1]["kind"] == "alert_editor"
        assert isinstance(view._view_stack[-1]["frame"], AlertEditorPanel)
        assert view._view_stack[-1]["frame"].existing is None
        view.exit_edit(force=True)

        # Mini Tracker "+ Add Alert" works identically
        view.toggle_mini()
        root.update_idletasks()
        view.mini._on_row_right_click(type("E", (), {"x_root": 180, "y_root": 180})(), "TTWO")
        mpop = view.mini._row_popover
        assert mpop.is_open
        assert mpop.action_labels()[1] == "+ Add Alert"
        mpop.invoke(1)
        root.update_idletasks()
        assert view.editing is True and view.panel.open_symbol == "TTWO"
        assert view._view_stack[-1]["kind"] == "alert_editor"
        assert "TTWO" in str(view._view_stack[-1]["frame"].v_symbol.get())
        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 4. Mini Tracker, Filter Popover & AlertPopup Zero-Emoji Bento Styling
# ---------------------------------------------------------------------------
def test_mini_tracker_filter_and_alert_popup_bento_zero_emojis():
    root = _new_root()
    try:
        rows = [
            {"symbol": "AAPL", "price": 228.54, "change_pct": 1.41, "category": "HOLD", "alert": None, "flashing": False},
            {"symbol": "NVDA", "price": 130.87, "change_pct": 3.66, "category": "SELL", "alert": "ALERT", "flashing": True},
        ]
        state = {"pos_x": 80, "pos_y": 80}
        mini = MiniTrackerWindow(
            root,
            get_state=lambda: state,
            set_state=lambda p: state.update(p),
            get_rows=lambda: rows,
            get_alerts=lambda: (2, "critical"),
            acknowledge=lambda: None,
            get_unacked_count=lambda: 3,
        )
        root.update_idletasks()
        _assert_no_emojis(_all_widget_texts(mini), "MiniTrackerWindow")
        assert mini._row_widgets[0]["rail"].cget("bg").upper() == common.ACCENT
        assert str(mini.gear_btn.cget("image")) != ""
        assert str(mini.close_btn.cget("image")) != ""
        assert str(mini.inbox_btn.cget("image")) != ""

        mini.open_settings()
        root.update_idletasks()
        assert isinstance(mini._settings, StockFilterDialog)
        _assert_no_emojis(_all_widget_texts(mini._settings), "StockFilterDialog")
        assert str(mini._settings.close_btn.cget("image")) != ""
        mini.destroy()

        popup = AlertPopup(root, on_open_chart=lambda _s: None)
        popup.show(
            "[HIGH] NVDA · NVIDIA · $130.87 · 11:05 ET (RH)\nNVDA crossed above $130.00",
            "HIGH",
            10,
            lambda: None,
        )
        root.update_idletasks()
        _assert_no_emojis(_all_widget_texts(popup.win), "AlertPopup")
        assert popup.win.cget("bg").upper() == common.SURFACE_SHELL
        assert popup.win.cget("highlightbackground").upper() == common.BORDER
        assert popup.chart_btn is not None and popup.chart_btn.cget("text") == "Chart"
        assert str(popup.chart_btn.cget("image")) != ""
        popup.close()
    finally:
        root.destroy()
