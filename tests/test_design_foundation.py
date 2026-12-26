"""Unit and integration tests for Wave 1 of the Command Bento Visual Overhaul.

Covers:
1. Command Bento design tokens, backwards-compatible exports, font helpers, and UI primitives.
2. Pre-rendered Lucide monochrome PNG icon system (validity, tones, sizes, fallback, multi-root safety).
3. Unified 680x580 interactive workspace shell across all 8 in-widget stacked views + DPI/720p clamping.
"""
from __future__ import annotations

import os
import time
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

import ui.common as common
import ui.icons as icons
from app_core import AppController
from config import Config
from conftest import tick
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.widget import (
    WORKSPACE_H,
    WORKSPACE_MAX_H_RATIO,
    WORKSPACE_MAX_W_RATIO,
    WORKSPACE_W,
    WidgetView,
)

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)

REQUIRED_ICONS = (
    "calendar",
    "filter",
    "bell",
    "settings",
    "sun",
    "moon",
    "wifi_off",
    "cloud_off",
    "arrow_left",
    "plus",
    "refresh",
    "help",
    "external_link",
    "move",
    "volume_x",
    "volume_2",
    "check",
    "x",
    "trash",
    "pencil",
    "rotate_ccw",
    "maximize",
    "folder_open",
    "grip",
    "chevron_left",
    "chevron_right",
    "search",
    "key",
    "eye_off",
    "alert_triangle",
    "clock",
    "sliders",
    "zap",
    "layers",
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


def _setup(tmp_path, *, work_area=(0, 0, 1920, 1040)):
    root = _new_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        cfg = Config()
        notifier = Notifier(cfg, NullBackends(), common.TkTimers(root), lambda: T0)
        mp = MockProvider({"MSFT": [410], "NVDA": [134.50]})
        ctrl = AppController(cfg, st, mp, notifier, now_fn=lambda: T0)
        ctrl.on_ticks(
            [
                tick("207.50", "AAPL", T0, 200),
                tick("201.90", "TTWO", T0, 206),
            ],
            T0,
        )
        layer = FakeLayer(work_area=work_area)
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        view.render()
        return root, ctrl, view, layer, st
    except Exception:
        root.destroy()
        raise


# ---------------------------------------------------------------------------
# 1. Command Bento Tokens, Fonts & Reusable Primitives
# ---------------------------------------------------------------------------
def test_command_bento_tokens_and_backwards_compatible_exports():
    # Surface tokens
    assert common.SURFACE_SHELL == "#0D0F12"
    assert common.SURFACE_CARD == "#14171E"
    assert common.SURFACE_QUIET == "#101218"
    assert common.SURFACE_INSET == "#0E1015"
    assert common.SURFACE_DOCK == "#111319"
    assert common.SURFACE_CTRL == "#191D26"
    assert common.SURFACE_HOVER == "#222734"

    # Border tokens
    assert common.BORDER == "#232730"
    assert common.BORDER_CTRL == "#2B3140"
    assert common.BORDER_QUIET == "#1C2028"
    assert common.BORDER_INSET == "#1E222C"

    # Indigo-Cobalt brand tokens
    assert common.ACCENT == "#5E6AD2"
    assert common.ACCENT_FG == "#8E96FF"
    assert common.ACCENT_BTN == "#4B55BE"
    assert common.ACCENT_PILL_BG == "#181E38"
    assert common.ACCENT_PILL_BORDER == "#2E3866"
    assert common.ACCENT_ACTIVE_BG == "#1D2342"

    # Semantic & text tokens
    assert common.GREEN_SOLID == "#22C55E"
    assert common.GREEN == "#4ADE80"
    assert common.GREEN_TICK_BG == "#111E19"
    assert common.GREEN_PILL_BG == "#112A1F"
    assert common.GREEN_PILL_BORDER == "#1D4734"
    assert common.RED_SOLID == "#EF4444"
    assert common.RED == "#F87171"
    assert common.RED_PILL_BG == "#32181C"
    assert common.RED_PILL_BORDER == "#5B2930"
    assert common.AMBER_SOLID == "#F59E0B"
    assert common.AMBER == "#FBBF24"
    assert common.AMBER_PILL_BG == "#2E2009"
    assert common.AMBER_PILL_BORDER == "#543B12"
    assert common.CLOSED_SILVER == "#B8BFC9"
    assert common.FG == "#F8FAFC"
    assert common.FG_WHITE == "#FFFFFF"
    assert common.FG_SECONDARY == "#E2E8F0"
    assert common.MUTED == "#8E96A8"
    assert common.DIM == "#7C8496"
    assert common.GREY == common.MUTED

    # Backwards-compatible aliases
    assert common.BG == common.SURFACE_SHELL
    assert common.BG2 == common.SURFACE_CARD
    assert common.BTN == common.SURFACE_CTRL
    assert common.TRANSPARENT_KEY == "#010203"
    assert common.FONT == ("Segoe UI", 10)
    assert common.FONT_B == ("Segoe UI", 10, "bold")
    assert set(common.PRIO_COLORS) == {"HIGH", "MEDIUM", "LOW", "CUSTOM"}

    for helper in (
        "label",
        "button",
        "entry",
        "check",
        "menu",
        "card_frame",
        "badge_label",
        "pill_button",
        "divider",
        "styled_entry",
        "mono_font",
        "ui_font",
        "resolve_mono_family",
        "StockRowPopover",
        "TkTimers",
        "parse_dec",
        "fmt_pct",
        "format_day_range_info",
    ):
        assert hasattr(common, helper)


def test_font_helpers_and_mono_fallback(monkeypatch):
    root = _new_root()
    try:
        assert common.UI_FONT == "Segoe UI"
        assert common.MONO_FONT == "Cascadia Mono"
        assert common.ui_font(9, bold=True) == ("Segoe UI", 9, "bold")
        assert common.ui_font(11) == ("Segoe UI", 11)

        # Real resolution on this host
        monkeypatch.setattr(common, "_MONO_FAMILY_CACHE", None)
        fam = common.resolve_mono_family(root)
        assert fam in ("Cascadia Mono", "Consolas")
        assert common.mono_font(12, bold=True, master=root) == (fam, 12, "bold")

        # Fallback when Cascadia Mono is absent
        monkeypatch.setattr(common, "_MONO_FAMILY_CACHE", None)
        monkeypatch.setattr(common.tkfont, "families", lambda _m=None: ("Segoe UI", "Consolas", "Arial"))
        assert common.resolve_mono_family(root) == "Consolas"
        assert common.mono_font(10, master=root) == ("Consolas", 10)
    finally:
        root.destroy()


def test_reusable_primitives_and_button_icon_support():
    root = _new_root()
    try:
        card = common.card_frame(root)
        assert card.cget("bg").upper() == common.SURFACE_CARD
        assert card.cget("highlightbackground").upper() == common.BORDER
        assert int(card.cget("highlightthickness")) == 1

        qcard = common.card_frame(root, quiet=True)
        assert qcard.cget("bg").upper() == common.SURFACE_QUIET
        assert qcard.cget("highlightbackground").upper() == common.BORDER_QUIET

        icard = common.card_frame(root, inset=True)
        assert icard.cget("bg").upper() == common.SURFACE_INSET
        assert icard.cget("highlightbackground").upper() == common.BORDER_INSET

        b_buy = common.badge_label(card, "BUY", tone="buy")
        assert b_buy.cget("bg").upper() == common.GREEN_PILL_BG
        assert b_buy.cget("fg").upper() == common.GREEN
        assert b_buy.cget("highlightbackground").upper() == common.GREEN_PILL_BORDER

        b_hold = common.badge_label(card, "HOLD", tone="hold")
        assert b_hold.cget("bg").upper() == common.ACCENT_PILL_BG
        assert b_hold.cget("fg").upper() == common.ACCENT_FG

        div_h = common.divider(card)
        assert int(div_h.cget("height")) == 1
        div_v = common.divider(card, orient="vertical")
        assert int(div_v.cget("width")) == 1

        var = tk.StringVar(root, value="NVDA")
        ent = common.styled_entry(card, var, mono=True)
        assert ent.cget("bg").upper() == common.SURFACE_INSET
        assert ent.cget("highlightbackground").upper() == common.BORDER_INSET
        assert ent.cget("highlightcolor").upper() == common.ACCENT

        ico = icons.get_icon("plus", tone="white", size=14, master=root)
        btn = common.button(card, "Add", lambda: None, image=ico)
        assert btn._icon_ref is ico
        assert btn.cget("compound") == "left"

        pbtn = common.pill_button(card, "Filter", lambda: None, active=False, image=ico)
        assert pbtn._icon_ref is ico
        assert pbtn.cget("bg").upper() == common.SURFACE_CTRL
        pbtn.set_active(True)
        assert pbtn.cget("bg").upper() == common.ACCENT_ACTIVE_BG
        assert pbtn.cget("fg").upper() == common.ACCENT_FG
        assert pbtn.cget("highlightbackground").upper() == common.ACCENT
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 2. Lucide Monochrome PNG Icon System & Multi-Root Tk Safety
# ---------------------------------------------------------------------------
def test_icon_assets_complete_and_no_shadowing_init():
    icons_dir = Path(icons.__file__).resolve().parent / "icons"
    assert icons_dir.is_dir()
    assert not (icons_dir / "__init__.py").exists(), "ui/icons/__init__.py must not exist"

    available = set(icons.list_icons())
    missing = set(REQUIRED_ICONS) - available
    assert not missing, f"Missing required icons: {sorted(missing)}"

    for name in REQUIRED_ICONS:
        for size in icons.SUPPORTED_SIZES:
            p = icons_dir / f"{name}_{size}.png"
            assert p.is_file(), f"Missing PNG asset: {p}"
            assert p.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_icons_load_all_sizes_tones_and_fallback():
    root = _new_root()
    try:
        for name in REQUIRED_ICONS:
            for size in (12, 14, 16):
                img = icons.get_icon(name, tone="muted", size=size, master=root)
                assert isinstance(img, tk.PhotoImage)
                assert img.width() == size and img.height() == size

        # Verify every semantic tone + custom hex
        for tone in icons.ICON_TONES:
            img = icons.get_icon("bell", tone=tone, size=14, master=root)
            assert img.width() == 14 and img.height() == 14
        custom = icons.get_icon("zap", tone="#22C55E", size=16, master=root)
        assert custom.width() == 16 and custom.height() == 16

        # Unknown icon & aliases resolve cleanly without raising
        fb = icons.get_icon("nonexistent_icon_xyz", tone="amber", size=14, master=root)
        assert isinstance(fb, tk.PhotoImage) and fb.width() == 14
        alias = icons.get_icon("refresh-cw", tone="primary", size=14, master=root)
        assert alias is icons.get_icon("refresh", tone="primary", size=14, master=root)
    finally:
        root.destroy()


def test_icons_multi_root_sequential_and_simultaneous_isolation():
    # Sequential: destroy root 1, then create root 2 and load exact same icons
    r1 = _new_root()
    img1 = icons.get_icon("calendar", tone="accent_fg", size=14, master=r1)
    lbl1 = tk.Label(r1, image=img1)
    lbl1.pack()
    r1.update_idletasks()
    assert img1.width() == 14
    r1.destroy()

    r2 = _new_root()
    try:
        img2 = icons.get_icon("calendar", tone="accent_fg", size=14, master=r2)
        lbl2 = tk.Label(r2, image=img2)
        lbl2.pack()
        r2.update_idletasks()
        assert img2 is not img1
        assert img2.width() == 14

        # Simultaneous: two live Tk roots get distinct PhotoImage instances without collision
        r3 = _new_root()
        try:
            img3 = icons.get_icon("calendar", tone="accent_fg", size=14, master=r3)
            lbl3 = tk.Label(r3, image=img3)
            lbl3.pack()
            r3.update_idletasks()
            assert img3 is not img2
            assert img2.width() == 14 and img3.width() == 14
        finally:
            r3.destroy()
        # r2's icon remains valid after r3 is destroyed
        assert img2.width() == 14
    finally:
        r2.destroy()


# ---------------------------------------------------------------------------
# 3. Unified 680x580 Interactive Workspace Shell
# ---------------------------------------------------------------------------
def test_unified_workspace_shell_exact_680x580_across_all_8_views_and_tabs(tmp_path):
    root, _ctrl, view, layer, _st = _setup(tmp_path, work_area=(0, 0, 1920, 1040))
    try:
        expected = (WORKSPACE_W, WORKSPACE_H)
        assert expected == (680, 580)

        def _check_shell(label: str, frame: tk.Misc) -> None:
            root.update_idletasks()
            assert layer.fits[-1] == expected, f"{label}: got {layer.fits[-1]}, expected {expected}"
            assert frame.cget("bg").upper() == common.BG
            assert int(frame.cget("highlightthickness")) == 1
            assert frame.cget("highlightbackground").upper() == common.BORDER

        # 1. Alerts Inbox
        view.open_alert_inbox()
        _check_shell("inbox", view.inbox_dlg)
        view.inbox_dlg._close()

        # 2. First-Run Onboarding
        view.open_api_key_onboarding()
        _check_shell("onboarding", view._onboarding_dlg)
        view._onboarding_dlg._close()

        # 3. 2-Week Calendar
        view.enter_calendar()
        _check_shell("calendar", view.calendar_panel)
        view.exit_calendar()

        # 4. Edit Mode (collapsed + expanded stock -> zero outer-window bounce!)
        view.enter_edit()
        _check_shell("edit_collapsed", view.panel)
        view.panel.toggle("AAPL")
        root.update_idletasks()
        view.panel._resize()
        _check_shell("edit_expanded", view.panel)

        # 5. Settings (all 4 tabs)
        view.panel._open_settings("general")
        sd = view.panel._settings_dlg
        for tab in ("general", "alerts", "feed", "appearance"):
            sd.select_tab(tab)
            _check_shell(f"settings:{tab}", sd)
        sd._close()

        # 6. Help (all 3 tabs)
        view.panel._open_help("basics")
        hp = view.panel._help_dlg
        for tab in ("basics", "controls", "sessions"):
            hp.select_tab(tab)
            _check_shell(f"help:{tab}", hp)
        hp._close()

        # 7. Add Stock
        view.panel._add()
        _check_shell("add_stock", view.panel._add_dlg)
        view.panel._add_dlg._close()

        # 8. Alert Editor (main + message + notifications subviews)
        view.panel.editor._open_alert(None)
        ad = view.panel.editor._alert_dlg
        _check_shell("alert_editor:main", ad)
        ad._open_msg_subview()
        _check_shell("alert_editor:msg", ad)
        ad._cancel_msg_subview()
        ad._open_notif_subview()
        _check_shell("alert_editor:notif", ad)
        ad._cancel_notif_subview()
        ad._close()

        # Transparent mode never turns workspace shell magenta
        view.apply_look({"background_mode": "transparent"})
        assert root.cget("bg") == common.BG
        assert root.cget("bg") != common.TRANSPARENT_KEY

        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


@pytest.mark.parametrize(
    "work_area",
    [
        (0, 0, 1280, 680),  # 720p with taskbar
        (0, 0, 853, 480),   # 720p @ 150% DPI
    ],
)
def test_unified_workspace_shell_clamps_on_small_screens_with_scrollbars(tmp_path, work_area):
    root, _ctrl, view, layer, _st = _setup(tmp_path, work_area=work_area)
    try:
        wl, wt, wr, wb = work_area
        exp_w = min(WORKSPACE_W, max(360, int((wr - wl) * WORKSPACE_MAX_W_RATIO)))
        exp_h = min(WORKSPACE_H, max(240, int((wb - wt) * WORKSPACE_MAX_H_RATIO)))

        view.enter_edit()
        root.update_idletasks()
        assert layer.fits[-1] == (exp_w, exp_h)

        # Expanded stock inside Edit Mode stays clamped cleanly
        view.panel.toggle("AAPL")
        view.panel._resize()
        root.update_idletasks()
        assert layer.fits[-1] == (exp_w, exp_h)

        # Settings (alerts tab) clamps and shows scrollbar when shorter than content
        view.panel._open_settings("alerts")
        sd = view.panel._settings_dlg
        root.update_idletasks()
        assert layer.fits[-1] == (exp_w, exp_h)
        assert sd._tab_sb.winfo_manager() == "pack"
        sd._close()

        # Help clamps and shows scrollbar whenever content exceeds the clamped viewport
        view.panel._open_help("controls")
        hp = view.panel._help_dlg
        root.update_idletasks()
        assert layer.fits[-1] == (exp_w, exp_h)
        hp_req_h = hp._tab_frames["controls"].winfo_reqheight()
        hp_vis_h = int(hp._tab_canvas.cget("height"))
        if hp_req_h > hp_vis_h:
            assert hp._tab_sb.winfo_manager() == "pack"
        else:
            assert hp._tab_sb.winfo_manager() == ""
        if exp_h < WORKSPACE_H:
            assert hp._tab_sb.winfo_manager() == "pack"
        hp._close()

        # Alert Editor clamps and stays scrollable when shorter than content
        view.panel.editor._open_alert(None)
        ad = view.panel.editor._alert_dlg
        root.update_idletasks()
        assert layer.fits[-1] == (exp_w, exp_h)
        if exp_h < WORKSPACE_H:
            assert ad._scroll_needed is True
        ad._close()

        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()
