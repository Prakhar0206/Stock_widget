"""Comprehensive integration tests for the unified In-Widget View Stack in WidgetView."""
from __future__ import annotations

import os
import time
import tkinter as tk
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dc
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

from app_core import AppController
from config import Config
from conftest import tick
from market_clock import utcnow
from models import Alert, StockConfig, TradeInfo, Watchlist
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.common import BG, TRANSPARENT_KEY, TkTimers
from ui.editor import AddStockPanel, AlertEditorPanel
from ui.help import HelpPanel
from ui.inbox import AlertInboxPanel
from ui.settings import FirstRunKeyPanel, SettingsPanel
from ui.widget import EditPanel, IDLE_EDIT_S, WidgetView

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)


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


def _toplevel_children(root: tk.Tk) -> list[tk.Toplevel]:
    return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]


def _setup(tmp_path, *, work_area=(0, 0, 1920, 1040)):
    root = _new_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        cfg = Config()
        notifier = Notifier(cfg, NullBackends(), TkTimers(root), lambda: T0)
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


def _stack_kinds(view: WidgetView) -> list[str]:
    return [e["kind"] for e in view._view_stack]


def test_all_six_screens_open_in_widget_without_extra_toplevels(tmp_path):
    root, ctrl, view, layer, _st = _setup(tmp_path)
    try:
        base_tops = set(_toplevel_children(root))

        # 1. Alerts Inbox (standalone from HUD)
        view.open_alert_inbox()
        root.update_idletasks()
        assert _stack_kinds(view) == ["inbox"]
        assert isinstance(view.inbox_dlg, AlertInboxPanel)
        assert view.inbox_dlg.btn_back.cget("text") == "Stocks"
        assert str(view.inbox_dlg.btn_back.cget("image")) != ""
        assert set(_toplevel_children(root)) == base_tops
        view.inbox_dlg._close()
        assert _stack_kinds(view) == []
        assert view.inbox_dlg is None
        assert layer.interactive_calls[-1] is False

        # 2. First-Run API Key Onboarding
        view.open_api_key_onboarding()
        root.update_idletasks()
        assert _stack_kinds(view) == ["onboarding"]
        assert isinstance(view._onboarding_dlg, FirstRunKeyPanel)
        assert set(_toplevel_children(root)) == base_tops
        view._onboarding_dlg._close()
        assert _stack_kinds(view) == []
        assert view._onboarding_dlg is None

        # Enter Edit Mode for the remaining 4 screens
        view.enter_edit()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert isinstance(view.panel, EditPanel)
        assert view.panel.winfo_children()[0].winfo_children()[-1].cget("text") == "Exit edit mode"

        # 3. Settings
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "settings"]
        assert isinstance(view.panel._settings_dlg, SettingsPanel)
        assert set(_toplevel_children(root)) == base_tops
        # Clicking Settings again while open switches tab & reuses instance
        sd = view.panel._settings_dlg
        view.panel._open_settings(initial_tab="alerts")
        assert view.panel._settings_dlg is sd
        assert sd._active_tab == "alerts"
        sd._close()
        assert _stack_kinds(view) == ["edit"]
        assert view.panel._settings_dlg is None

        # 4. Help
        view.panel.btn_help.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "help"]
        assert isinstance(view.panel._help_dlg, HelpPanel)
        assert set(_toplevel_children(root)) == base_tops
        view.panel._help_dlg._close()
        assert _stack_kinds(view) == ["edit"]
        assert view.panel._help_dlg is None

        # 5. Add Stock
        view.panel._add()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "add_stock"]
        assert isinstance(view.panel._add_dlg, AddStockPanel)
        assert set(_toplevel_children(root)) == base_tops
        view.panel._add_dlg._close()
        assert _stack_kinds(view) == ["edit"]
        assert view.panel._add_dlg is None

        # 6. Alert Editor (with 1-line stock context strip)
        view.panel.toggle("TTWO")
        root.update_idletasks()
        view.panel.editor._open_alert(None)
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "alert_editor"]
        ad = view.panel.editor._alert_dlg
        assert isinstance(ad, AlertEditorPanel)
        assert set(_toplevel_children(root)) == base_tops
        ctx_text = ad.lbl_stock_context.cget("text")
        assert "TTWO" in ctx_text and "Live $201.90" in ctx_text and "Buy $202.73" in ctx_text

        # Delete / close cleans up stack & pointer
        ad._close()
        assert _stack_kinds(view) == ["edit"]
        assert view.panel.editor._alert_dlg is None
        view.exit_edit(force=True)
        assert _stack_kinds(view) == []
        view.cleanup()
    finally:
        root.destroy()


def test_unsaved_stock_editor_draft_survives_help_settings_and_alert_editor(tmp_path):
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        view.panel.toggle("TTWO")
        ed = view.panel.editor
        ed.v_buy.set("199.25")
        ed.v_shares.set("15")
        ed.v_nick.set("Draft Take-Two")
        assert ed.is_dirty() is True

        # Help -> Open Settings -> Done
        view.panel.btn_help.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "help"]
        assert view.panel.winfo_manager() == ""  # hidden underneath, still alive!
        view.panel._help_dlg.btn_open_settings.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "settings"]
        assert view.panel._help_dlg is None
        view.panel._settings_dlg._close()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert view.panel.editor is ed
        assert ed.v_buy.get() == "199.25"
        assert ed.v_shares.get() == "15"
        assert ed.v_nick.get() == "Draft Take-Two"
        assert ed.is_dirty() is True

        # Alert Editor -> cancel back to Edit Mode (draft remains unsaved & intact!)
        ed._open_alert(None)
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "alert_editor"]
        assert "Buy $199.25" in ed._alert_dlg.lbl_stock_context.cget("text")
        ed._alert_dlg._close()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert ed.v_buy.get() == "199.25"
        assert ed.v_shares.get() == "15"
        assert ed.v_nick.get() == "Draft Take-Two"
        assert ed.is_dirty() is True

        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()


def test_escape_unwinds_stack_layer_by_layer(tmp_path):
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        esc = SimpleNamespace(widget=root)

        # Alert Editor subview -> Alert Editor main -> Edit Mode -> Stocks
        view.enter_edit()
        view.panel.toggle("AAPL")
        view.panel.editor._open_alert(None)
        ad = view.panel.editor._alert_dlg
        ad._open_msg_subview()
        root.update_idletasks()
        assert ad.f_msg.winfo_manager() != ""

        view._escape(esc)  # 1. closes f_msg subview
        assert _stack_kinds(view) == ["edit", "alert_editor"]
        assert ad.f_msg.winfo_manager() == ""
        assert ad.f_main.winfo_manager() != ""

        view._escape(esc)  # 2. pops Alert Editor
        assert _stack_kinds(view) == ["edit"]
        assert view.panel.editor._alert_dlg is None

        view._escape(esc)  # 3. exits Edit Mode to HUD
        assert _stack_kinds(view) == []
        assert view.editing is False

        # Add Stock suggestions -> Add Stock -> Edit Mode -> Stocks
        view.enter_edit()
        view.panel._add()
        add_p = view.panel._add_dlg
        add_p.v_sym.set("AP")
        add_p._show_local_suggestions("AP")
        assert add_p._sugg_visible is True

        view._escape(esc)  # 1. hides suggestions
        assert _stack_kinds(view) == ["edit", "add_stock"]
        assert add_p._sugg_visible is False

        view._escape(esc)  # 2. pops Add Stock
        assert _stack_kinds(view) == ["edit"]
        assert view.panel._add_dlg is None

        view._escape(esc)  # 3. exits Edit Mode
        assert _stack_kinds(view) == []
        view.cleanup()
    finally:
        root.destroy()


def test_inbox_from_edit_mode_and_edit_card_opens_alert_editor(tmp_path):
    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        a1 = Alert(id="vs-a1", operator="greater_than", value=Dc("210"), trigger="once", priority="HIGH")
        ctrl.save_alert("AAPL", a1, choice="wait_cross")
        t1 = T0 + timedelta(seconds=5)
        ctrl.on_ticks([tick("212.00", "AAPL", t1, 200)], t1)

        # Opened from Edit Mode -> back label says "← Edit Mode"
        view.enter_edit()
        view.panel.btn_alerts.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "inbox"]
        assert view.inbox_dlg.btn_back.cget("text") == "Edit Mode"
        assert str(view.inbox_dlg.btn_back.cget("image")) != ""
        assert len(view.inbox_dlg.cards) >= 1

        # Live quote update updates price label in-place
        t2 = T0 + timedelta(seconds=10)
        ctrl.on_ticks([tick("214.25", "AAPL", t2, 200)], t2)
        root.update()
        vs_card = next(c for c in view.inbox_dlg.cards if c["rec"].get("alert_id") == "vs-a1")
        assert "Now $214.25" in vs_card["price_lbl"].cget("text")

        # Re-arm resets alert state
        vs_card["buttons"]["rearm"].invoke()
        root.update_idletasks()
        assert ctrl.engine.alert_state("AAPL", "vs-a1")["state"] in ("ARMED", "WAIT_CROSS")

        # Clicking Edit pops Inbox and pushes Alert Editor for that alert on top of Edit Mode
        vs_card = next(c for c in view.inbox_dlg.cards if c["rec"].get("alert_id") == "vs-a1")
        vs_card["buttons"]["edit"].invoke()
        root.update_idletasks()
        assert view.inbox_dlg is None
        assert _stack_kinds(view) == ["edit", "alert_editor"]
        assert view.panel.open_symbol == "AAPL"
        assert view.panel.editor._alert_dlg.existing.id == "vs-a1"

        # Ack All works cleanly when reopened standalone
        view.exit_edit(force=True)
        view.open_alert_inbox()
        root.update_idletasks()
        assert _stack_kinds(view) == ["inbox"]
        view.inbox_dlg._ack_all()
        assert len(view.inbox_dlg.cards) == 0
        view.cleanup()
    finally:
        root.destroy()


def test_onboarding_privacy_hide_deferral_and_cleanup(tmp_path):
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.set_hidden(True)
        view.open_api_key_onboarding()
        assert view._onboarding_dlg is None
        assert view._pending_onboarding is True
        assert _stack_kinds(view) == []

        view.set_hidden(False)
        root.update_idletasks()
        assert _stack_kinds(view) == ["onboarding"]
        assert isinstance(view._onboarding_dlg, FirstRunKeyPanel)

        view.set_hidden(True)
        assert view._onboarding_dlg is None
        assert _stack_kinds(view) == []
        view.cleanup()
    finally:
        root.destroy()


def test_idle_auto_exit_pauses_on_pushed_views_and_settings_commits_dirty_opacity(tmp_path):
    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        assert view._has_open_edit_dialog() is True

        # Simulate elapsed idle time well past IDLE_EDIT_S -> must NOT auto-exit
        view._last_activity = time.monotonic() - (IDLE_EDIT_S + 30)
        if view._idle_job is not None:
            root.after_cancel(view._idle_job)
        cbs = []
        orig_after = root.after
        root.after = lambda _ms, cb: cbs.append(cb) or "j1"
        try:
            view._schedule_idle()
            root.after = lambda _ms, _cb: "j2"
            cbs[0]()
        finally:
            root.after = orig_after
        assert view.editing is True
        assert _stack_kinds(view) == ["edit", "settings"]

        # Dirty opacity commits on exit_edit(force=True)
        sd = view.panel._settings_dlg
        sd.v_opacity.set(68)
        sd._on_opacity_slide(68)
        assert sd._opacity_dirty is True
        view.exit_edit(force=True)
        assert float(ctrl.cfg.look["opacity"]) == pytest.approx(0.68)

        # Dirty opacity also commits on Privacy Hide (set_hidden(True))
        view.enter_edit()
        view.panel.btn_settings.invoke()
        sd2 = view.panel._settings_dlg
        sd2.v_opacity.set(74)
        sd2._on_opacity_slide(74)
        assert sd2._opacity_dirty is True
        view.set_hidden(True)
        assert _stack_kinds(view) == []
        assert float(ctrl.cfg.look["opacity"]) == pytest.approx(0.74)
        view.cleanup()
    finally:
        root.destroy()


def test_mousewheel_routes_only_to_top_view(tmp_path):
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        root.update_idletasks()
        edit_calls = []
        orig_yview = view.panel.canvas.yview_scroll
        view.panel.canvas.yview_scroll = lambda *a, **kw: (edit_calls.append(a), orig_yview(*a, **kw))

        view.panel.btn_settings.invoke()
        root.update_idletasks()
        sd = view.panel._settings_dlg
        settings_calls = []
        orig_wheel = sd.on_mousewheel
        sd.on_mousewheel = lambda e: (settings_calls.append(e.delta), orig_wheel(e))
        # Update stack wheel_fn reference
        view._view_stack[-1]["wheel_fn"] = sd.on_mousewheel

        ev = SimpleNamespace(delta=-120, widget=sd, num=0)
        view._on_root_wheel(ev)
        view.panel._wheel(ev)

        assert settings_calls == [-120]
        assert edit_calls == []
        view.cleanup()
    finally:
        root.destroy()


def test_transparent_mode_does_not_turn_settings_panel_magenta_and_preview_updates(tmp_path):
    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        view.panel.btn_settings.invoke()
        sd = view.panel._settings_dlg
        sd.select_tab("appearance")
        root.update_idletasks()

        assert "NVDA" in sd.preview_sym.cget("text")
        sd.v_opacity.set(70)
        sd._on_opacity_slide(70)
        sd.v_bg_mode.set("transparent")
        sd._on_appearance_commit()
        view.apply_look(ctrl.cfg.look)
        root.update_idletasks()

        assert view.transparent is True
        assert view.bg == TRANSPARENT_KEY
        assert root.cget("bg") == BG
        assert root.cget("bg") != TRANSPARENT_KEY
        assert "Transparent" in sd.lbl_preview_meta.cget("text")
        assert "70%" in sd.lbl_preview_meta.cget("text")

        # Exiting back to HUD applies the transparent chroma key cleanly
        view.exit_edit(force=True)
        assert root.cget("bg") == TRANSPARENT_KEY
        view.cleanup()
    finally:
        root.destroy()


def test_work_area_clamping_on_720p_screen(tmp_path):
    root, _ctrl, view, layer, _st = _setup(tmp_path, work_area=(0, 0, 1280, 720))
    try:
        max_w = int(1280 * 0.92)
        max_h = int(720 * 0.88)

        view.enter_edit()
        for open_fn in (
            lambda: view.panel._open_settings(initial_tab="alerts"),
            lambda: view.panel._open_help(initial_tab="sessions"),
            lambda: (view.panel.toggle("AAPL"), view.panel.editor._open_alert(None)),
        ):
            open_fn()
            root.update_idletasks()
            w, h = layer.fits[-1]
            assert w <= max_w, f"width {w} > {max_w}"
            assert h <= max_h, f"height {h} > {max_h}"
            view._pop_view()

        view.exit_edit(force=True)
        view.open_alert_inbox()
        root.update_idletasks()
        w, h = layer.fits[-1]
        assert w <= max_w and h <= max_h
        view.cleanup()
    finally:
        root.destroy()


def test_add_stock_watchlist_full_leaves_no_blank_stack_entry(tmp_path, monkeypatch):
    from dataclasses import replace
    from tkinter import messagebox

    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        errors = []
        monkeypatch.setattr(messagebox, "showerror", lambda title, msg, **kw: errors.append((title, msg)))
        cap = len(ctrl.symbols())
        ctrl.cfg = replace(ctrl.cfg, max_symbols=cap)

        view.enter_edit()
        view.panel._add()
        root.update_idletasks()
        assert len(errors) == 1
        assert _stack_kinds(view) == ["edit"]
        assert view.panel._add_dlg is None
        view.cleanup()
    finally:
        root.destroy()


def test_open_stock_editor_drains_subviews_above_edit(tmp_path):
    """Regression #1: calling open_stock_editor while Settings/Help is open resumes EditPanel."""
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "settings"]

        view.open_stock_editor("TTWO")
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert view.panel._settings_dlg is None
        assert view.panel.open_symbol == "TTWO"
        assert root.pack_slaves() == [view.panel]
        view.cleanup()
    finally:
        root.destroy()


def test_open_alert_editor_same_alert_and_missing_alert_no_blank_window(tmp_path):
    """Regression #2 & #5: Inbox stacked over AlertEditor/Settings never leaves blank window or wedged subview."""
    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        a1 = Alert(id="repro-a1", operator="greater_than", value=Dc("220"), trigger="once", priority="HIGH")
        ctrl.save_alert("AAPL", a1, choice="wait_cross")

        # Case A: ['edit', 'alert_editor(a1)', 'inbox'] -> open_alert_editor('AAPL', 'repro-a1')
        view.enter_edit()
        view.panel.toggle("AAPL")
        view.panel.editor._open_alert(a1)
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "alert_editor"]

        view.open_alert_inbox()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "alert_editor", "inbox"]
        assert view.inbox_dlg.btn_back.cget("text") == "Alert Editor"
        assert str(view.inbox_dlg.btn_back.cget("image")) != ""

        view.open_alert_editor("AAPL", "repro-a1")
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "alert_editor"]
        assert len(root.pack_slaves()) == 1
        assert isinstance(root.pack_slaves()[0], AlertEditorPanel)
        assert view.panel.editor._alert_dlg.existing.id == "repro-a1"

        # Case B: ['edit', 'settings', 'inbox'] -> open_alert_editor('AAPL', 'repro-a1') drains settings
        view._pop_view("alert_editor")
        view.panel.btn_settings.invoke()
        view.open_alert_inbox()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "settings", "inbox"]
        assert view.inbox_dlg.btn_back.cget("text") == "Settings"
        assert str(view.inbox_dlg.btn_back.cget("image")) != ""

        view.open_alert_editor("AAPL", "repro-a1")
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "alert_editor"]
        assert view.panel._settings_dlg is None
        assert len(root.pack_slaves()) == 1
        assert isinstance(root.pack_slaves()[0], AlertEditorPanel)

        # Case C: ['edit', 'settings', 'inbox'] -> missing alert_id resumes EditPanel cleanly
        view._pop_view("alert_editor")
        view.panel.btn_settings.invoke()
        view.open_alert_inbox()
        view.open_alert_editor("AAPL", "nonexistent-id")
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert root.pack_slaves() == [view.panel]
        view.cleanup()
    finally:
        root.destroy()


def test_open_add_stock_prefilled_from_settings_no_dual_pack(tmp_path, monkeypatch):
    """Regression #3 (+ watchlist-full resume): never dual-packs or leaves blank root."""
    from dataclasses import replace
    from tkinter import messagebox

    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.enter_edit()
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "settings"]

        view.open_add_stock_prefilled("MSFT")
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "add_stock"]
        assert view.panel._settings_dlg is None
        assert len(root.pack_slaves()) == 1
        assert isinstance(root.pack_slaves()[0], AddStockPanel)

        view.panel._added("MSFT")
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert root.pack_slaves() == [view.panel]

        # Watchlist-full while Settings is open still re-packs EditPanel cleanly (no blank window!)
        errors = []
        monkeypatch.setattr(messagebox, "showerror", lambda title, msg, **kw: errors.append((title, msg)))
        ctrl.cfg = replace(ctrl.cfg, max_symbols=len(ctrl.symbols()))
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit", "settings"]
        view.open_add_stock_prefilled("NVDA")
        root.update_idletasks()
        assert len(errors) == 1
        assert _stack_kinds(view) == ["edit"]
        assert root.pack_slaves() == [view.panel]
        view.cleanup()
    finally:
        root.destroy()


def test_choice_dialog_cleaned_on_privacy_hide_and_panel_close(tmp_path):
    """Regression #4 & #7: ChoiceDialog never leaks on AlertEditor close or Privacy Hide (set_hidden(True))."""
    from ui.editor import ChoiceDialog

    root, ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        # 1. Closing AlertEditorPanel cleans up its ChoiceDialog
        view.enter_edit()
        view.panel.toggle("AAPL")
        view.panel.editor._open_alert(None)
        ad = view.panel.editor._alert_dlg
        ad.v_op.set("Greater Than")
        ad._on_op_changed()
        ad.v_val.set("200")  # AAPL live is 207.50 -> already met -> spawns ChoiceDialog
        ad._save()
        root.update_idletasks()
        choices = [w for w in root.winfo_children() if isinstance(w, ChoiceDialog) and w.winfo_exists()]
        assert len(choices) == 1
        ad._close()
        root.update_idletasks()
        assert [w for w in root.winfo_children() if isinstance(w, ChoiceDialog) and w.winfo_exists()] == []

        # 2. Double-save replaces prior ChoiceDialog & Privacy Hide destroys it
        view.panel.editor._open_alert(None)
        ad2 = view.panel.editor._alert_dlg
        ad2.v_op.set("Greater Than")
        ad2._on_op_changed()
        ad2.v_val.set("200")
        ad2._save()
        root.update_idletasks()
        ad2._save()
        root.update_idletasks()
        assert len([w for w in root.winfo_children() if isinstance(w, ChoiceDialog) and w.winfo_exists()]) == 1

        view.set_hidden(True)
        root.update_idletasks()
        assert _stack_kinds(view) == []
        assert [w for w in root.winfo_children() if isinstance(w, ChoiceDialog) and w.winfo_exists()] == []
        view.cleanup()
    finally:
        root.destroy()


def test_panel_mousewheel_returns_break_no_double_scroll(tmp_path):
    """Regression #6: AlertInboxPanel, HelpPanel, and SettingsPanel return 'break' on MouseWheel."""
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        ev = SimpleNamespace(delta=-120, num=0, widget=root)

        # SettingsPanel
        view.enter_edit()
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        sd = view.panel._settings_dlg
        sd.select_tab("alerts")
        root.update_idletasks()
        assert sd.on_mousewheel(ev) == "break"
        sd._close()

        # HelpPanel
        view.panel.btn_help.invoke()
        root.update_idletasks()
        hp = view.panel._help_dlg
        assert hp.on_mousewheel(ev) == "break"
        hp._close()

        # AlertInboxPanel
        view.panel.btn_alerts.invoke()
        root.update_idletasks()
        ip = view.inbox_dlg
        assert ip.on_mousewheel(ev) == "break"
        assert ip._on_wheel(ev) == "break"
        ip._close()
        view.cleanup()
    finally:
        root.destroy()


def test_onboarding_dismissed_by_edit_calendar_and_inbox(tmp_path):
    """Top-level view stack hygiene: stale onboarding is dismissed by Edit, Inbox, and Calendar."""
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        # Onboarding -> enter_edit
        view.open_api_key_onboarding()
        assert _stack_kinds(view) == ["onboarding"]
        view.enter_edit()
        root.update_idletasks()
        assert _stack_kinds(view) == ["edit"]
        assert view._onboarding_dlg is None
        view.exit_edit()
        assert _stack_kinds(view) == []

        # Onboarding -> open_alert_inbox
        view.open_api_key_onboarding()
        assert _stack_kinds(view) == ["onboarding"]
        view.open_alert_inbox()
        root.update_idletasks()
        assert _stack_kinds(view) == ["inbox"]
        assert view._onboarding_dlg is None
        assert view.inbox_dlg.btn_back.cget("text") == "Stocks"
        assert str(view.inbox_dlg.btn_back.cget("image")) != ""
        view.inbox_dlg._close()
        assert _stack_kinds(view) == []

        # Onboarding -> enter_calendar
        view.open_api_key_onboarding()
        assert _stack_kinds(view) == ["onboarding"]
        view.enter_calendar()
        root.update_idletasks()
        assert _stack_kinds(view) == ["calendar"]
        assert view._onboarding_dlg is None
        view.exit_calendar()
        assert _stack_kinds(view) == []
        view.cleanup()
    finally:
        root.destroy()


def test_enter_calendar_dismisses_standalone_inbox(tmp_path):
    """Top-level view stack hygiene: entering Calendar dismisses standalone Inbox."""
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        view.open_alert_inbox()
        root.update_idletasks()
        assert _stack_kinds(view) == ["inbox"]
        view.enter_calendar()
        root.update_idletasks()
        assert _stack_kinds(view) == ["calendar"]
        assert view.inbox_dlg is None
        view.exit_calendar()
        assert _stack_kinds(view) == []
        view.cleanup()
    finally:
        root.destroy()


def test_push_view_moves_focus_off_hidden_edit_button_and_preserves_entry_focus(tmp_path):
    """Focus moves into newly pushed panel instead of staying trapped on hidden EditPanel buttons."""
    root, _ctrl, view, _layer, _st = _setup(tmp_path)
    try:
        root.deiconify()
        root.update()
        view.enter_edit()
        root.update()
        view.panel.btn_settings.focus_force()
        root.update()

        view.panel._open_settings("general")
        root.update()
        sd = view.panel._settings_dlg
        cur = root.focus_get()
        in_settings = False
        w = cur
        while w is not None:
            if w is sd:
                in_settings = True
                break
            w = getattr(w, "master", None)
        assert in_settings, f"Expected focus inside SettingsPanel, got {cur!r}"

        sd._close()
        root.update()
        view.panel._add()
        root.update()
        assert root.focus_get() is view.panel._add_dlg.ent_sym
        view.panel._add_dlg._close()
        view.exit_edit(force=True)
        view.cleanup()
    finally:
        root.destroy()
