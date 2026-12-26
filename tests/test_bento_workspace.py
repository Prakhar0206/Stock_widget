"""Comprehensive Wave 3 tests for the Command Bento Workspace & Wave 2 HUD polish fixes.

Covers:
1. All 8 stacked workspace views (edit, calendar, settings, help, inbox, add_stock,
   alert_editor, onboarding) fit cleanly at 680x580 with Command Bento surfaces, Lucide
   icons, and zero horizontal clipping inside EditPanel (including 6-digit BRK.A price
   both collapsed and expanded).
2. Zero raw Unicode emojis anywhere in string literals across ui/*.py (AST scan excluding
   docstrings and comments).
3. Settings Tab 4 (Appearance) live NVDA Bento preview card updates cleanly on Opacity,
   Background (Dark Panel vs Transparent), and Text Size (Compact/Standard/Large) changes.
4. Centered card layout (~460 px card centered inside 680x580) for AddStockPanel and
   FirstRunKeyPanel.
5. Regression tests for all 4 Wave 2 HUD polish fixes:
   - size=13 worst-case Bottom Dock (3 outages + +2 + muted + active filter + 12 unread)
     has >= 4 px gap (zero overlap).
   - size=16 Bento card has 0 text overlaps and clips normal delta text cleanly.
   - FLASH_BG parity (#2E2009 == AMBER_PILL_BG) in ui/widget.py and ui/mini_tracker.py,
     plus WidgetView.cleanup() clears _canvas_icon_refs and dock item refs.
   - Legacy panel_color: "#202020" migrates to SURFACE_SHELL (#0D0F12) in merged_look()
     while custom colors stay intact.
"""
from __future__ import annotations

import ast
import os
import re
import time
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal as Dc
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

import ui.common as common
import ui.mini_tracker as mini_mod
import ui.widget as widget_mod
from app_core import AppController, ProblemIconView
from config import Config
from models import Alert, PriceTick, StockConfig
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.widget import (
    FLASH_BG,
    HUD_WIDTH,
    WORKSPACE_H,
    WORKSPACE_W,
    WidgetView,
    merged_look,
)

T_REG = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)  # 11:00 ET (REGULAR)

_UI_DIR = Path(widget_mod.__file__).resolve().parent

_RAW_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"  # pictographs, symbols, transport, supplemental emojis
    "\u2600-\u26FF"          # misc symbols (☀, ⚙, ⚠, ☁, etc.)
    "\u2700-\u27BF"          # dingbats (✕, ✓, ✥, ❌, etc.)
    "\u2197\u21BA\u21BB"     # ↗, ↺, ↻
    "\u23F3\u2922"           # ⏳, ⤢
    "\u25C0\u25B6\u25B8\u25BE"  # ◀, ▶, ▸, ▾
    "]"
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


def _setup(tmp_path, *, look=None, work_area=(0, 0, 1920, 1040)):
    root = _new_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        cfg = Config()
        notifier = Notifier(cfg, NullBackends(), common.TkTimers(root), lambda: T_REG)
        ctrl = AppController(cfg, st, MockProvider({}), notifier, now_fn=lambda: T_REG)
        layer = FakeLayer(work_area=work_area)
        view = WidgetView(root, ctrl, layer, look or {}, now_fn=lambda: T_REG)
        return root, ctrl, view, layer, st
    except Exception:
        root.destroy()
        raise


def _walk_widgets(w: tk.Misc):
    yield w
    for ch in w.winfo_children():
        yield from _walk_widgets(ch)


def _has_lucide_image(container: tk.Misc) -> bool:
    for w in _walk_widgets(container):
        if isinstance(w, (tk.Button, tk.Label)):
            try:
                if str(w.cget("image") or "") != "":
                    return True
            except tk.TclError:
                pass
    return False


def _has_surface(container: tk.Misc, hex_colors: set[str]) -> bool:
    for w in _walk_widgets(container):
        try:
            if str(w.cget("bg")).upper() in hex_colors:
                return True
        except tk.TclError:
            pass
    return False


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr):
                val = body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    doc_ids.add(id(val))
    return doc_ids


def _bboxes_overlap(b1: tuple[int, int, int, int], b2: tuple[int, int, int, int]) -> bool:
    return b1[0] < b2[2] and b2[0] < b1[2] and b1[1] < b2[3] and b2[1] < b1[3]


# ---------------------------------------------------------------------------
# 1. All 8 Workspace Views @ 680x580 + Bento Surfaces + Icons + Zero Clipping
# ---------------------------------------------------------------------------
def test_all_eight_workspace_views_bento_surfaces_icons_and_brk_a_no_clip(tmp_path):
    root, ctrl, view, layer, _st = _setup(tmp_path)
    try:
        ctrl.add_stock(StockConfig(symbol="BRK.A", category="HOLD", nickname="Berkshire Hathaway Class A"))
        ctrl.save_alert("BRK.A", Alert(id="bw-1", operator="greater_than", value=Dc("700000"), trigger="once"), choice="wait_cross")
        ctrl.on_ticks(
            [
                _tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
                _tick_range("201.90", "TTWO", T_REG, 206, day_low=200.0, day_high=205.0),
                _tick_range("698420.00", "BRK.A", T_REG, 695000, day_low=694000.0, day_high=701000.0),
            ],
            T_REG,
        )
        view.render()
        expected = (WORKSPACE_W, WORKSPACE_H)
        assert expected == (680, 580)

        def _verify_view(name: str, frame: tk.Misc) -> None:
            root.update_idletasks()
            assert layer.fits[-1] == expected, f"{name}: got {layer.fits[-1]}, expected {expected}"
            assert _has_surface(frame, {common.SURFACE_SHELL, common.SURFACE_CARD, common.SURFACE_DOCK}), (
                f"{name}: missing Command Bento surfaces"
            )
            assert _has_lucide_image(frame), f"{name}: expected at least one Lucide icon image"

        # 1. inbox
        view.open_alert_inbox()
        _verify_view("inbox", view.inbox_dlg)
        view.inbox_dlg._close()

        # 2. onboarding
        view.open_api_key_onboarding()
        _verify_view("onboarding", view._onboarding_dlg)
        view._onboarding_dlg._close()

        # 3. calendar
        view.enter_calendar()
        _verify_view("calendar", view.calendar_panel)
        view.exit_calendar()

        # 4. edit (collapsed + expanded BRK.A -> zero horizontal clipping)
        view.enter_edit()
        _verify_view("edit", view.panel)
        root.update_idletasks()
        view.panel.sync_scroll_viewport()
        root.update_idletasks()

        canvas_w = int(view.panel.canvas.winfo_width())
        if canvas_w <= 1:
            canvas_w = WORKSPACE_W - 22  # fallback when root is withdrawn before mapping
        brk_rw = view.panel._row_widgets["BRK.A"]
        brk_box = view.panel._rows["BRK.A"][0]
        brk_hdr = view.panel._row_bars["BRK.A"][0]
        assert "698420.00" in brk_rw["lbl_price"].cget("text")
        collapsed_hdr_reqw = brk_hdr.winfo_reqwidth()
        assert collapsed_hdr_reqw <= canvas_w, (
            f"BRK.A collapsed row overflows canvas: {collapsed_hdr_reqw} > {canvas_w}"
        )

        view.panel.toggle("BRK.A")
        root.update_idletasks()
        view.panel._resize()
        root.update_idletasks()
        expanded_hdr_reqw = brk_hdr.winfo_reqwidth()
        expanded_box_reqw = brk_box.winfo_reqwidth()
        assert expanded_hdr_reqw <= canvas_w, (
            f"BRK.A expanded row header overflows canvas: {expanded_hdr_reqw} > {canvas_w}"
        )
        assert expanded_box_reqw <= canvas_w, (
            f"BRK.A expanded StockEditor overflows canvas: {expanded_box_reqw} > {canvas_w}"
        )
        assert expanded_hdr_reqw == collapsed_hdr_reqw, (
            f"BRK.A row header shifted when expanded: collapsed={collapsed_hdr_reqw}, expanded={expanded_hdr_reqw}"
        )

        # 5. settings (all 4 tabs)
        view.panel._open_settings("general")
        sd = view.panel._settings_dlg
        for tab in ("general", "alerts", "feed", "appearance"):
            sd.select_tab(tab)
            _verify_view(f"settings:{tab}", sd)
        sd._close()

        # 6. help (all 3 tabs)
        view.panel._open_help("basics")
        hp = view.panel._help_dlg
        for tab in ("basics", "controls", "sessions"):
            hp.select_tab(tab)
            _verify_view(f"help:{tab}", hp)
            assert hp.winfo_reqheight() <= 600
        hp._close()

        # 7. add_stock
        view.panel._add()
        _verify_view("add_stock", view.panel._add_dlg)
        view.panel._add_dlg._close()

        # 8. alert_editor
        view.panel.editor._open_alert(None)
        ad = view.panel.editor._alert_dlg
        _verify_view("alert_editor", ad)
        ad._close()

        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 2. Zero Raw Unicode Emojis Across ui/*.py (AST Scan Excluding Docstrings)
# ---------------------------------------------------------------------------
def test_zero_raw_unicode_emojis_in_ui_string_literals():
    py_files = sorted(_UI_DIR.glob("*.py"))
    assert py_files, f"No ui/*.py files found in {_UI_DIR}"

    offenders: list[str] = []
    for path in py_files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        doc_ids = _collect_docstring_node_ids(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in doc_ids:
                    continue
                matches = _RAW_EMOJI_RE.findall(node.value)
                if matches:
                    offenders.append(f"{path.name}:{node.lineno}: {matches} in {node.value!r}")

    assert not offenders, "Raw Unicode emojis/icon symbols found in ui/:\n" + "\n".join(offenders)


# ---------------------------------------------------------------------------
# 3. Settings Tab 4 (Appearance) Live NVDA Bento Preview Card
# ---------------------------------------------------------------------------
def test_settings_appearance_tab_live_nvda_bento_preview_updates(tmp_path):
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        view.panel._open_settings("appearance")
        sd = view.panel._settings_dlg
        root.update_idletasks()

        assert sd.preview_sym.cget("text") == "NVDA"
        assert sd.preview_cat.cget("text") == "HOLD"
        sd.v_opacity.set(100)
        sd._on_opacity_slide("100")
        root.update_idletasks()
        assert sd.preview_rail.cget("bg").upper() == common.ACCENT.upper()
        base_panel_bg = sd.preview_swatch.cget("bg").upper()
        base_meta = sd.lbl_preview_meta.cget("text")
        assert base_meta == "Dark Panel · 100%"

        # Opacity change updates meta label and preview swatch colour
        sd.v_opacity.set(60)
        sd._on_opacity_slide("60")
        root.update_idletasks()
        assert "60%" in sd.lbl_preview_meta.cget("text")
        op60_bg = sd.preview_swatch.cget("bg").upper()
        assert op60_bg != base_panel_bg

        # Background mode toggle (Dark Panel -> Transparent) updates meta & bg
        sd.rb_bg_transparent.invoke()
        root.update_idletasks()
        assert sd.v_bg_mode.get() == "transparent"
        assert "Transparent · 60%" == sd.lbl_preview_meta.cget("text")
        trans_bg = sd.preview_swatch.cget("bg").upper()
        assert trans_bg != op60_bg

        # Text Size toggles (Compact=9, Standard=11, Large=13) update NVDA & price font size
        sd.rb_size_9.invoke()
        root.update_idletasks()
        assert "9" in str(sd.preview_sym.cget("font"))
        assert "9" in str(sd.preview_price.cget("font"))

        sd.rb_size_11.invoke()
        root.update_idletasks()
        assert "11" in str(sd.preview_sym.cget("font"))

        sd.rb_size_13.invoke()
        root.update_idletasks()
        assert "13" in str(sd.preview_sym.cget("font"))
        assert "13" in str(sd.preview_price.cget("font"))

        # Switching back to Dark Panel restores panel tint
        sd.rb_bg_panel.invoke()
        root.update_idletasks()
        assert "Dark Panel · 60%" == sd.lbl_preview_meta.cget("text")
        assert sd.preview_swatch.cget("bg").upper() == op60_bg

        sd._close()
        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 4. Centered ~460 px Card Layout for AddStockPanel & FirstRunKeyPanel
# ---------------------------------------------------------------------------
def test_centered_card_layout_for_add_stock_and_onboarding(tmp_path):
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        # AddStockPanel inside 680x580 shell
        view.enter_edit()
        view.panel._add()
        ad = view.panel._add_dlg
        root.update_idletasks()
        card = next(
            w for w in _walk_widgets(ad)
            if isinstance(w, tk.Frame)
            and str(w.cget("bg")).upper() == common.SURFACE_CARD
            and int(w.cget("highlightthickness")) == 1
            and str(w.cget("highlightbackground")).upper() == common.BORDER
        )
        card_w = card.winfo_reqwidth()
        assert 430 <= card_w <= 490, f"AddStockPanel card width {card_w}px outside ~460px range"
        assert str(card.pack_info().get("anchor")) == "center"
        assert str(card.pack_info().get("expand")) in ("1", "True", "true")
        ad._close()
        view.exit_edit(force=True)

        # FirstRunKeyPanel inside 680x580 shell (centered via 1x1 weight=1 grid)
        view.open_api_key_onboarding()
        ob = view._onboarding_dlg
        root.update_idletasks()
        ob_card = ob.card
        ob_w = ob_card.winfo_reqwidth()
        assert 430 <= ob_w <= 490, f"FirstRunKeyPanel card width {ob_w}px outside ~460px range"
        assert ob_card.winfo_manager() == "grid"
        gi = ob_card.grid_info()
        assert int(gi["row"]) == 0 and int(gi["column"]) == 0
        assert int(ob.grid_rowconfigure(0)["weight"]) >= 1
        assert int(ob.grid_columnconfigure(0)["weight"]) >= 1
        ob._close()
        view.cleanup()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 5. Regression Tests for All 4 Wave 2 HUD Polish Fixes
# ---------------------------------------------------------------------------
def test_wave2_polish_size13_worst_case_dock_has_gap_no_overlap(tmp_path):
    root, ctrl, view, layer, _st = _setup(tmp_path, look={"size": 13})
    try:
        ctrl.on_ticks([_tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0)], T_REG)
        ctrl.notifier.muted = True
        ctrl.set_main_filter_state({"category_filter": "HOLD", "selected_symbols": []})
        ctrl.extra_problems = [
            ProblemIconView("offline", "OFF", "red", "", "Offline"),
            ProblemIconView("server_down", "SRV", "amber", "Y", "Finnhub down"),
            ProblemIconView("key_invalid", "KEY", "red", "1", "Key 1 rejected"),
            ProblemIconView("rate_limit_2", "RL2", "amber", "2", "Key 2 limited"),
            ProblemIconView("rate_limit_3", "RL3", "amber", "3", "Key 3 limited"),
        ]
        # 12 unread inbox alerts
        ctrl.engine.state["unacked_alerts"] = [
            {
                "event_id": f"u-{i}",
                "alert_id": f"a-{i}",
                "symbol": "AAPL",
                "operator": "greater_than",
                "priority": "HIGH",
                "trigger_price": "205.00",
                "target": "200.00",
                "triggered_at": T_REG.isoformat(),
                "message": f"Alert {i}",
                "source": "mock",
            }
            for i in range(12)
        ]
        view.render()
        c = view.canvas
        assert layer.fits[-1][0] == HUD_WIDTH == 680

        dock_items = set(c.find_withtag("bento_dock"))
        cal_bbox = c.bbox("status_calendar_btn")
        assert cal_bbox is not None
        cal_x1 = cal_bbox[0]

        right_tags = (
            "status_calendar_btn",
            "status_main_filter",
            "status_inbox_badge",
            "status_mini_tracker",
            "status_settings_gear",
        )
        right_items: set[int] = set()
        for t in right_tags:
            right_items.update(c.find_withtag(t))

        left_max_x = 0
        for item in c.find_all():
            if item in dock_items or item in right_items:
                continue
            bb = c.bbox(item)
            if bb is None:
                continue
            # Only inspect items inside the dock's vertical band
            if bb[1] >= cal_bbox[1] - 6 and bb[3] <= cal_bbox[3] + 6 and bb[0] < cal_x1 + 20:
                left_max_x = max(left_max_x, bb[2])

        gap = cal_x1 - left_max_x
        assert gap >= 4, f"size=13 worst-case dock gap too tight: {gap}px (left_max_x={left_max_x}, cal_x1={cal_x1})"
        view.cleanup()
    finally:
        root.destroy()


def test_wave2_polish_size16_bento_card_zero_text_overlaps_and_delta_clipped(tmp_path):
    root, ctrl, view, _layer, _st = _setup(tmp_path, look={"size": 16})
    try:
        ctrl.add_stock(StockConfig(symbol="BRK.A", category="HOLD", nickname="Berkshire Hathaway Class A Very Long Name"))
        ctrl.save_alert("BRK.A", Alert(id="s16-1", operator="greater_than", value=Dc("750000"), trigger="once"), choice="wait_cross")
        ctrl.on_ticks(
            [
                _tick_range("698420.00", "BRK.A", T_REG, 695000, day_low=694000.0, day_high=701000.0),
                _tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0),
            ],
            T_REG,
        )
        view.render()
        c = view.canvas
        card_id = c.find_withtag("card_BRK.A")[0]
        cx1, cy1, cx2, cy2 = c.bbox(card_id)

        # Collect all text items inside BRK.A's card bounds
        card_texts: list[tuple[int, str, tuple[int, int, int, int]]] = []
        for item in c.find_all():
            if c.type(item) != "text":
                continue
            bb = c.bbox(item)
            if bb is None:
                continue
            mx, my = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
            if cx1 <= mx <= cx2 and cy1 <= my <= cy2:
                card_texts.append((item, c.itemcget(item, "text"), bb))

        assert len(card_texts) >= 4
        # Zero text-to-text overlaps
        for i in range(len(card_texts)):
            for j in range(i + 1, len(card_texts)):
                _id1, t1, b1 = card_texts[i]
                _id2, t2, b2 = card_texts[j]
                assert not _bboxes_overlap(b1, b2), (
                    f"size=16 Bento card text overlap: {t1!r} {b1} vs {t2!r} {b2}"
                )

        # Every text item stays clipped inside the card's horizontal bounds
        for _iid, txt, bb in card_texts:
            assert bb[0] >= cx1 and bb[2] <= cx2 + 1, (
                f"size=16 text {txt!r} clipped outside card ({cx1}..{cx2}): {bb}"
            )
        view.cleanup()
    finally:
        root.destroy()


def test_wave2_polish_flash_bg_parity_and_cleanup_clears_refs(tmp_path):
    assert FLASH_BG.upper() == common.AMBER_PILL_BG.upper() == "#2E2009"
    assert mini_mod.FLASH_BG.upper() == common.AMBER_PILL_BG.upper() == "#2E2009"

    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        ctrl.on_ticks([_tick_range("207.50", "AAPL", T_REG, 200, day_low=200.0, day_high=210.0)], T_REG)
        view.render()
        assert len(view._canvas_icon_refs) > 0
        assert view._calendar_items is not None
        assert view._filter_items is not None
        assert view._inbox_items is not None
        assert view._gear_items is not None

        view.cleanup()
        assert view._canvas_icon_refs == []
        assert view._calendar_items is None
        assert view._filter_items is None
        assert view._inbox_items is None
        assert view._gear_items is None
    finally:
        root.destroy()


def test_wave2_polish_merged_look_migrates_legacy_panel_color_preserves_custom():
    migrated = merged_look({"panel_color": "#202020"})
    assert migrated["panel_color"].upper() == common.SURFACE_SHELL.upper() == "#0D0F12"

    migrated_lower = merged_look({"panel_color": "#202020".lower()})
    assert migrated_lower["panel_color"].upper() == common.SURFACE_SHELL.upper()

    custom = merged_look({"panel_color": "#1A2233"})
    assert custom["panel_color"].upper() == "#1A2233"
