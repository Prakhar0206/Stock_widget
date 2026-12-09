"""Tests for Milestone 2: #2 Proximity Notifications & #3 Live Tick Flash + Hover-Only Day Range Bar."""
from __future__ import annotations

import os
import tkinter as tk
from dataclasses import replace
from datetime import datetime, time as dtime, timezone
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
from ui.common import DayRangeTooltip, TkTimers, format_day_range_info
from ui.settings import SettingsDialog
from ui.widget import TICK_FLASH_DOWN, TICK_FLASH_UP, WidgetView

# 2026-10-14 15:00 UTC == 11:00 ET (REGULAR) == 20:30 IST
T_REG = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)
# 2026-10-14 12:00 UTC == 08:00 ET (PRE)
T_PRE = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
# 2026-10-14 21:00 UTC == 17:00 ET (AFTER)
T_AH = datetime(2026, 10, 14, 21, 0, tzinfo=timezone.utc)
# 2026-10-15 02:00 UTC == 22:00 ET (CLOSED)
T_CLOSED = datetime(2026, 10, 15, 2, 0, tzinfo=timezone.utc)

_NEED_DISPLAY = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)


class _DummyTimers:
    def schedule(self, _ms, _fn):
        return 1

    def cancel(self, _handle):
        pass


class _RecBackends(NullBackends):
    def __init__(self):
        self.toasts = []
        self.beeps = []
        self.popups = []

    def toast(self, text: str, stay: bool, silent: bool):
        self.toasts.append((text, stay, silent))

    def beep(self, kind: str):
        self.beeps.append(kind)

    def popup_show(self, text: str, priority: str, seconds: int, on_ack):
        self.popups.append((text, priority, seconds))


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


def _tick_range(price, symbol="AAPL", t=T_REG, prev_close=200, day_low=None, day_high=None):
    return replace(
        tick(price, symbol, t, prev_close),
        day_low=None if day_low is None else Dc(str(day_low)),
        day_high=None if day_high is None else Dc(str(day_high)),
    )


# ---------------------------------------------------------------------------
# 1. Proximity Alert Logic, Anti-Spam Hysteresis & Delivery
# ---------------------------------------------------------------------------
def test_proximity_alert_defaults_persistence_and_hysteresis(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    rec = _RecBackends()
    now_box = [T_REG]
    notifier = Notifier(Config(), rec, TkTimers, lambda: now_box[0])
    ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: now_box[0])

    assert ctrl.get_proximity_alert_settings() == {
        "enabled": False,
        "threshold_pct": 1,
        "chime": True,
        "notification": True,
    }

    # While disabled (default), approaching AAPL $210 target fires nothing
    ctrl.on_ticks([tick("208.50", "AAPL", T_REG, 200)], T_REG)
    assert rec.toasts == [] and rec.beeps == []

    # Enable 1% threshold -> persists across controller reload
    ctrl.set_proximity_alert_settings(enabled=True, threshold_pct=1, chime=True, notification=True)
    ctrl2 = AppController(Config(), Store(tmp_path), MockProvider({}), notifier, now_fn=lambda: now_box[0])
    assert ctrl2.get_proximity_alert_settings() == {
        "enabled": True,
        "threshold_pct": 1,
        "chime": True,
        "notification": True,
    }

    # Move inside 1% of $210 (<= $2.10 away -> $208.50 is 0.71% away) -> fires ONCE
    ctrl.on_ticks([tick("208.50", "AAPL", T_REG, 200)], T_REG)
    assert len(rec.toasts) == 1
    assert "AAPL approaching alert ($210.00)" in rec.toasts[0][0]
    assert "0.71% away" in rec.toasts[0][0]
    assert rec.toasts[0][1] is False and rec.toasts[0][2] is True  # silent toast
    assert rec.beeps == ["chime"]
    # Never touches Alerts Inbox or _latest active popup state
    assert ctrl.unacked_alerts() == []
    assert notifier._latest is None

    # Staying inside 1% band does NOT re-fire
    ctrl.on_ticks([tick("209.00", "AAPL", T_REG, 200)], T_REG)
    assert len(rec.toasts) == 1 and len(rec.beeps) == 1

    # Pulling back to 1.5x band (~1.43% away at $207.00) does NOT reset hysteresis
    ctrl.on_ticks([tick("207.00", "AAPL", T_REG, 200)], T_REG)
    ctrl.on_ticks([tick("208.80", "AAPL", T_REG, 200)], T_REG)
    assert len(rec.toasts) == 1 and len(rec.beeps) == 1

    # Pulling back past 2x band (>2% away -> $205.00 is 2.38% away) resets, so re-entering fires once
    ctrl.on_ticks([tick("205.00", "AAPL", T_REG, 200)], T_REG)
    ctrl.on_ticks([tick("208.90", "AAPL", T_REG, 200)], T_REG)
    assert len(rec.toasts) == 2 and len(rec.beeps) == 2


def test_proximity_operators_skips_and_quiet_mute(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, {"version": 1, "symbols": []})
    rec = _RecBackends()
    now_box = [T_REG]
    cfg = Config(quiet_hours_ist=(dtime(22, 0), dtime(23, 0)))
    notifier = Notifier(cfg, rec, _DummyTimers(), lambda: now_box[0])
    ctrl = AppController(cfg, st, MockProvider({}), notifier, now_fn=lambda: now_box[0])
    ctrl.set_proximity_alert_settings(enabled=True, threshold_pct=2, chime=True, notification=True)

    nvda = StockConfig(
        symbol="NVDA",
        category="WATCH",
        alerts=[
            al("up_pct", "crossing_up", value="5", condition_mode="pct", pct_base="prev_close", trigger="rearm"),
            al("chan_in", "entering_channel", upper="110", lower="100", condition_mode="price", trigger="rearm"),
            al("chan_out", "exiting_channel", upper="110", lower="100", condition_mode="price", trigger="rearm"),
            al("mov_skip", "moving_up_pct", value="2", condition_mode="pct", trigger="every_time"),
            al("reg_only", "crossing_down", value="90", condition_mode="price", session_scope="regular", trigger="rearm"),
        ],
    )
    ctrl.add_stock(nvda)

    # Set initial price cleanly away from targets ($105 is mid-channel so chan_out=4.55% away, up_pct target=$105 already met/wait_cross)
    # Use prev_close=100 -> up_pct target = $105. Start at $101.50 (inside channel [100,110] -> chan_out target $100 is 1.50% away!)
    ctrl.on_ticks([tick("101.50", "NVDA", T_REG, 100)], T_REG)
    assert len(rec.toasts) == 1
    assert "exiting channel" in rec.toasts[0][0].lower()

    # Cross up toward $105 target (at $103.50 -> 1.43% below $105) -> up_pct proximity fires
    ctrl.on_ticks([tick("103.50", "NVDA", T_REG, 100)], T_REG)
    assert any("$105.00" in t[0] for t in rec.toasts)

    # Test entering_channel approaching $100 from below ($98.50 is 1.5% below $100)
    rec.toasts.clear()
    rec.beeps.clear()
    ctrl.on_ticks([tick("98.50", "NVDA", T_REG, 100)], T_REG)
    assert any("entering channel" in t[0].lower() and "$100.00" in t[0] for t in rec.toasts)

    # moving_up_pct never triggers proximity alerts even at 99 -> 100
    assert not any("moving" in t[0].lower() for t in rec.toasts)

    # CLOSED session skips proximity even within threshold
    rec.toasts.clear()
    rec.beeps.clear()
    now_box[0] = T_CLOSED
    ctrl.on_ticks([tick("99.50", "NVDA", T_CLOSED, 100)], T_CLOSED)
    assert rec.toasts == []

    # Mute blocks proximity chime & toast; Quiet hours also block
    rec.toasts.clear()
    rec.beeps.clear()
    now_box[0] = T_REG
    notifier.toggle_mute()
    ctrl.on_ticks([tick("88.50", "NVDA", T_REG, 100)], T_REG)  # crossing_down must be > 90
    ctrl.on_ticks([tick("91.00", "NVDA", T_REG, 100)], T_REG)
    assert rec.toasts == [] and rec.beeps == []
    notifier.toggle_mute()

    # In quiet hours (22:30 IST == 17:00 UTC)
    rec.toasts.clear()
    rec.beeps.clear()
    ctrl.on_ticks([tick("95.00", "NVDA", T_REG, 100)], T_REG)  # reset reg_only > 4%
    t_quiet = datetime(2026, 10, 14, 17, 0, tzinfo=timezone.utc)
    now_box[0] = t_quiet
    ctrl.on_ticks([tick("91.00", "NVDA", t_quiet, 100)], t_quiet)
    assert rec.toasts == [] and rec.beeps == []


# ---------------------------------------------------------------------------
# 2. Live 1-Second Tick Flash (Main HUD & Mini Tracker)
# ---------------------------------------------------------------------------
@_NEED_DISPLAY
def test_live_tick_flash_main_hud_and_mini_tracker(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        now_box = [T_REG]
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: now_box[0])
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: now_box[0])
        ctrl.on_ticks([
            _tick_range("207.50", "AAPL", T_REG, 200, day_low=205.0, day_high=209.0),
            _tick_range("201.90", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
        ], T_REG)

        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: now_box[0])
        view.toggle_mini()
        view.render()
        root.update()

        def _item_fill(txt):
            for iid in view.canvas.find_all():
                if view.canvas.type(iid) == "text" and view.canvas.itemcget(iid, "text") == txt:
                    return view.canvas.itemcget(iid, "fill")
            return None

        # Initial render does NOT tick-flash
        assert view._active_tick_flashes() == {}
        assert _item_fill("207.50") not in (TICK_FLASH_UP, TICK_FLASH_DOWN)
        assert view.mini._row_widgets[0]["price_lbl"].cget("fg") not in (TICK_FLASH_UP, TICK_FLASH_DOWN)

        # Live UP tick on AAPL, DOWN tick on TTWO -> only active RH column & Mini price_lbl flash
        ctrl.on_ticks([
            _tick_range("208.10", "AAPL", T_REG, 200, day_low=205.0, day_high=209.0),
            _tick_range("201.20", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
        ], T_REG)
        view.refresh()
        root.update()

        assert _item_fill("208.10") == TICK_FLASH_UP
        assert _item_fill("201.20") == TICK_FLASH_DOWN
        assert view.mini._row_widgets[0]["price_lbl"].cget("fg") == TICK_FLASH_UP
        assert view.mini._row_widgets[1]["price_lbl"].cget("fg") == TICK_FLASH_DOWN

        # Expiry callback reverts both cleanly back to normal colors
        view._tick_flash = {k: (d, 0.0) for k, (d, _) in view._tick_flash.items()}
        view.mini._tick_flash = {k: (d, 0.0) for k, (d, _) in view.mini._tick_flash.items()}
        view._on_tick_flash_expire()
        view.mini._on_tick_flash_expire()
        root.update()

        assert _item_fill("208.10") != TICK_FLASH_UP
        assert _item_fill("201.20") != TICK_FLASH_DOWN
        assert view.mini._row_widgets[0]["price_lbl"].cget("fg") == "#EEEEEE"
        assert view.mini._row_widgets[1]["price_lbl"].cget("fg") == "#EEEEEE"

        # Disabling tick flash prevents flashes on subsequent ticks
        ctrl.set_tick_flash_enabled(False)
        ctrl.on_ticks([_tick_range("208.90", "AAPL", T_REG, 200, day_low=205.0, day_high=209.0)], T_REG)
        view.refresh()
        root.update()
        assert _item_fill("208.90") != TICK_FLASH_UP

        # Re-enable, then CLOSED, PRE, and AFTER sessions do NOT tick-flash
        ctrl.set_tick_flash_enabled(True)
        now_box[0] = T_CLOSED
        ctrl.on_ticks([_tick_range("209.20", "AAPL", T_CLOSED, 200, day_low=205.0, day_high=209.2)], T_CLOSED)
        view.refresh()
        root.update()
        assert view._active_tick_flashes() == {}
        assert view.mini._tick_flash == {}

        t_pre = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)    # 08:00 ET (PRE)
        now_box[0] = t_pre
        ctrl.on_ticks([_tick_range("209.80", "AAPL", t_pre, 200, day_low=205.0, day_high=209.8)], t_pre)
        view.refresh()
        ctrl.on_ticks([_tick_range("210.20", "AAPL", t_pre, 200, day_low=205.0, day_high=210.2)], t_pre)
        view.refresh()
        root.update()
        assert view._active_tick_flashes() == {}
        assert view.mini._tick_flash == {}
        assert _item_fill("210.20") not in (TICK_FLASH_UP, TICK_FLASH_DOWN)

        t_after = datetime(2026, 10, 14, 21, 0, tzinfo=timezone.utc)  # 17:00 ET (AFTER)
        now_box[0] = t_after
        ctrl.on_ticks([_tick_range("210.70", "AAPL", t_after, 200, day_low=205.0, day_high=210.7)], t_after)
        view.refresh()
        ctrl.on_ticks([_tick_range("211.10", "AAPL", t_after, 200, day_low=205.0, day_high=211.1)], t_after)
        view.refresh()
        root.update()
        assert view._active_tick_flashes() == {}
        assert view.mini._tick_flash == {}
        assert _item_fill("211.10") not in (TICK_FLASH_UP, TICK_FLASH_DOWN)

        # Returning to REGULAR seeds cleanly without false-flashing on the first tick, then flashes on the next change
        now_box[0] = T_REG
        ctrl.on_ticks([_tick_range("211.50", "AAPL", T_REG, 200, day_low=205.0, day_high=211.5)], T_REG)
        view.refresh()
        assert view._active_tick_flashes() == {}
        assert view.mini._tick_flash == {}

        ctrl.on_ticks([_tick_range("212.00", "AAPL", T_REG, 200, day_low=205.0, day_high=212.0)], T_REG)
        view.refresh()
        root.update()
        assert _item_fill("212.00") == TICK_FLASH_UP
        assert view.mini._row_widgets[0]["price_lbl"].cget("fg") == TICK_FLASH_UP
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 3. Hover-Only Day Range Bar (HUD + Mini Tracker + Formatter)
# ---------------------------------------------------------------------------
def test_format_day_range_info_math():
    assert format_day_range_info(205, None, 210) is None
    assert format_day_range_info(205, 210, 200) is None
    flat = format_day_range_info(200, 200, 200)
    assert flat is not None and flat["pct"] is None and flat["frac"] == 0.5
    mid = format_day_range_info(205, 200, 210)
    assert mid is not None and mid["pct"] == 50 and abs(mid["frac"] - 0.5) < 1e-9
    clamped = format_day_range_info(220, 200, 210)
    assert clamped is not None and clamped["pct"] == 100 and clamped["frac"] == 1.0


@_NEED_DISPLAY
def test_day_range_hover_only_hud_mini_and_card_polys_invariant(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T_REG)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T_REG)
        ctrl.on_ticks([
            _tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
            _tick_range("201.90", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
        ], T_REG)

        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T_REG)
        view.toggle_mini()
        view.render()
        root.update()

        # Verify card_polys invariant remains strictly 3 (1 header + 2 rows; no inline HUD range polygons!)
        card_polys = [
            i for i in view.canvas.find_all()
            if view.canvas.type(i) == "polygon"
            and not any(
                view.canvas.gettags(i) and tag in str(view.canvas.gettags(i))
                for tag in ("mini_toggle", "inbox_badge", "settings_gear", "main_filter")
            )
        ]
        assert len(card_polys) == 3

        # Right-click over AAPL row -> shows Popover Day Range card with 75% (207.50 in [200, 210])
        ry1, ry2, sym = view._row_hitboxes[0]
        assert sym == "AAPL"
        view._on_canvas_right_click(type("E", (), {"y": (ry1 + ry2) / 2, "x_root": 100, "y_root": 100})())
        pop = view._row_popover
        assert pop.is_open
        assert pop._lbl_title.cget("text") == "AAPL · Apple"
        assert pop._lbl_pct.cget("text") == "75%"
        assert pop._lbl_low.cget("text") == "L $200.00"
        assert pop._lbl_high.cget("text") == "H $210.00"
        assert pop._lbl_cur.cget("text") == "$207.50"

        # Live tick while popover is open updates Day Range bar in-place without closing actions
        ctrl.on_ticks([_tick_range("209.00", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0)], T_REG)
        view.refresh()
        root.update()
        assert pop.is_open
        assert pop._lbl_pct.cget("text") == "90%"
        assert pop._lbl_cur.cget("text") == "$209.00"

        # Left press on canvas dismisses the popover cleanly
        view._on_canvas_left_press()
        assert not pop.is_open

        # Mini Tracker row right-click shows its Popover Day Range card too & drag hides it
        view.mini._on_row_right_click(type("E", (), {"x_root": 120, "y_root": 120})(), "TTWO")
        mpop = view.mini._row_popover
        assert mpop.is_open
        assert mpop._lbl_title.cget("text") == "TTWO · Take-Two"
        assert mpop._lbl_low.cget("text") == "L $200.00"
        assert mpop._lbl_high.cget("text") == "H $205.00"

        view.mini._drag_start(type("E", (), {"widget": None, "x_root": 120, "y_root": 120})())
        assert not mpop.is_open
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 4. SettingsDialog Controls for Proximity Notifications & Tick Flash
# ---------------------------------------------------------------------------
@_NEED_DISPLAY
def test_settings_dialog_proximity_and_tick_flash_controls(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T_REG)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T_REG)

        dlg = SettingsDialog(root, ctrl)
        root.update()
        assert dlg.v_prox_enabled.get() is False
        assert str(dlg.rb_prox_1.cget("state")) == "disabled"
        assert dlg.v_tick_flash.get() is True

        dlg.cb_prox_enabled.invoke()
        assert str(dlg.rb_prox_2.cget("state")) == "normal"
        dlg.rb_prox_2.invoke()
        dlg.cb_prox_chime.invoke()
        dlg.cb_tick_flash.invoke()
        root.update()

        assert ctrl.get_proximity_alert_settings() == {
            "enabled": True,
            "threshold_pct": 2,
            "chime": False,
            "notification": True,
        }
        assert ctrl.get_tick_flash_enabled() is False
        assert dlg.lbl_status.cget("text") == "Saved"
        dlg.destroy()

        dlg2 = SettingsDialog(root, ctrl)
        root.update()
        assert dlg2.v_prox_enabled.get() is True
        assert dlg2.v_prox_thresh.get() == 2
        assert dlg2.v_prox_chime.get() is False
        assert dlg2.v_prox_notif.get() is True
        assert dlg2.v_tick_flash.get() is False
        dlg2.destroy()
    finally:
        root.destroy()
