"""Tests for the 3-tab Help & Quick Guide modal and Edit Mode Help/Hide UX."""
from __future__ import annotations

import os
import tkinter as tk
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

from app_core import AppController
from config import Config
from conftest import tick
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.common import TkTimers
from ui.help import HelpDialog, HelpPanel
from ui.settings import SettingsDialog, SettingsPanel
from ui.widget import WidgetView

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)


class FakeLayer:
    def __init__(self):
        self.fits, self.interactive_calls = [], []

    def fit(self, w, h):
        self.fits.append((w, h))

    def set_interactive(self, on):
        self.interactive_calls.append(on)


def _setup_app(tmp_path):
    root = tk.Tk()
    try:
        root.withdraw()
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        mp = MockProvider({"MSFT": [410]})
        ctrl = AppController(Config(), st, mp, notifier, now_fn=lambda: T0)
        ctrl.on_ticks([tick("207.50", "AAPL", T0, 200), tick("201.90", "TTWO", T0, 206)], T0)
        layer = FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0, request_quit=lambda: None)
        view.render()
        return root, ctrl, view, layer, st
    except Exception:
        root.destroy()
        raise


def _collect_texts(widget) -> list[str]:
    out: list[str] = []
    try:
        txt = widget.cget("text")
        if isinstance(txt, str) and txt.strip():
            out.append(txt)
    except tk.TclError:
        pass
    for ch in widget.winfo_children():
        out.extend(_collect_texts(ch))
    return out


def _assert_no_clipped_labels(dlg: HelpDialog | HelpPanel, root: tk.Tk) -> None:
    if isinstance(dlg, tk.Toplevel):
        dlg.deiconify()
    else:
        root.deiconify()
    root.update()
    try:
        for tab_key in ("basics", "controls", "sessions"):
            dlg.select_tab(tab_key)
            root.update_idletasks()
            assert dlg.winfo_reqheight() <= 600
            frame = dlg._tab_frames[tab_key]
            for card in frame.winfo_children():
                for child in card.winfo_children():
                    if isinstance(child, tk.Frame):
                        for cell in child.winfo_children():
                            if isinstance(cell, tk.Label):
                                assert cell.winfo_width() >= cell.winfo_reqwidth(), (
                                    f"Clipped label on {tab_key}: {cell.cget('text')!r} "
                                    f"width={cell.winfo_width()} < reqwidth={cell.winfo_reqwidth()}"
                                )
    finally:
        if not isinstance(dlg, tk.Toplevel):
            root.withdraw()


def test_edit_panel_help_button_opens_3_tab_guide_and_reuses_window(tmp_path):
    root, _ctrl, view, _layer, _st = _setup_app(tmp_path)
    try:
        view.enter_edit()
        root.update_idletasks()
        top = view.panel.winfo_children()[0]
        assert top.winfo_children()[-1].cget("text") == "Exit edit mode"
        assert view.panel.btn_help.cget("text") == "Help"
        assert str(view.panel.btn_help.cget("image")) != ""
        assert view.panel.btn_restart.cget("text") == "Restart"
        assert str(view.panel.btn_restart.cget("image")) != ""
        assert view.panel.btn_help.master is view.panel.btn_restart.master

        view.panel.btn_help.invoke()
        root.update_idletasks()
        dlg = view.panel._help_dlg
        assert isinstance(dlg, HelpPanel) and dlg.winfo_exists()
        assert dlg._active_tab == "basics"
        assert dlg._tab_frames["basics"].winfo_manager() == "pack"
        assert dlg._tab_frames["controls"].winfo_manager() == ""
        assert dlg._tab_frames["sessions"].winfo_manager() == ""

        # Switch through all 3 tabs and check fallback on unknown key
        dlg.select_tab("controls")
        root.update_idletasks()
        assert dlg._active_tab == "controls"
        assert dlg._tab_frames["controls"].winfo_manager() == "pack"
        assert dlg._tab_frames["basics"].winfo_manager() == ""
        assert dlg.winfo_reqheight() <= 600

        dlg.select_tab("sessions")
        root.update_idletasks()
        assert dlg._active_tab == "sessions"
        assert dlg._tab_frames["sessions"].winfo_manager() == "pack"
        assert dlg._tab_frames["controls"].winfo_manager() == ""
        assert dlg.winfo_reqheight() <= 600

        dlg.select_tab("nonexistent")
        assert dlg._active_tab == "basics"

        _assert_no_clipped_labels(dlg, root)

        # Clicking Help again reuses the existing dialog instance
        view.panel.btn_help.invoke()
        assert view.panel._help_dlg is dlg
    finally:
        root.destroy()


def test_help_dialog_pauses_idle_exit_closes_on_escape_and_exits_with_edit_mode(tmp_path):
    root, _ctrl, view, _layer, _st = _setup_app(tmp_path)
    try:
        view.enter_edit()
        assert view._has_open_edit_dialog() is False

        view.panel.btn_help.invoke()
        root.update_idletasks()
        dlg = view.panel._help_dlg
        assert dlg is not None and dlg.winfo_exists()
        assert view._has_open_edit_dialog() is True

        dlg._close()
        root.update_idletasks()
        assert not dlg.winfo_exists()
        assert view._has_open_edit_dialog() is False

        # Re-open and verify exit_edit destroys HelpDialog cleanly
        view.panel.btn_help.invoke()
        root.update_idletasks()
        dlg2 = view.panel._help_dlg
        assert dlg2 is not None and dlg2.winfo_exists()

        # Simulate Escape key handler on View Stack with HelpPanel on top
        ev = tk.Event()
        ev.widget = dlg2
        view._escape(ev)
        root.update_idletasks()
        assert not dlg2.winfo_exists()

        # Re-open and exit Edit Mode directly
        view.panel.btn_help.invoke()
        root.update_idletasks()
        dlg3 = view.panel._help_dlg
        assert dlg3 is not None and dlg3.winfo_exists()
        view.exit_edit()
        assert not dlg3.winfo_exists()
    finally:
        root.destroy()


def test_help_dialog_footer_actions_and_content_coverage(tmp_path):
    root, ctrl, view, _layer, st = _setup_app(tmp_path)
    try:
        opened_folders = []
        dlg = HelpDialog(
            root,
            ctrl,
            place_anchor=root,
            on_open_settings=lambda: view.panel._open_settings_from_help() if view.panel else None,
            open_folder_fn=lambda path: opened_folders.append(path),
        )
        root.update_idletasks()

        all_text = "\n".join(_collect_texts(dlg))
        for expected in (
            "Alert-only tool",
            "Main Widget",
            "Mini Tracker",
            "Edit Mode",
            "Alt + W (hold)",
            "Alt + Shift + H",
            "Alt + Shift + T",
            "Alt + Shift + W",
            "Alt + A",
            "Alt + M",
            "Ctrl + Alt + Shift + R",
            "Ctrl + Alt + Shift + Q",
            "Ctrl + Alt + S",
            "PH",
            "RH",
            "AH",
            "Closed",
            "Approaching Alerts",
        ):
            assert expected in all_text, f"Missing expected guide text: {expected}"

        assert dlg.btn_open_settings is not None
        dlg.btn_open_folder.invoke()
        assert opened_folders == [str(st.dir)]
        dlg.destroy()

        # Verify Open Settings from Help closes HelpDialog and opens SettingsDialog
        view.enter_edit()
        view.panel.btn_help.invoke()
        root.update_idletasks()
        help_dlg = view.panel._help_dlg
        assert help_dlg is not None and help_dlg.winfo_exists()
        assert help_dlg.btn_open_settings is not None

        help_dlg.btn_open_settings.invoke()
        root.update_idletasks()
        assert not help_dlg.winfo_exists()
        assert isinstance(view.panel._settings_dlg, SettingsPanel)
        assert view.panel._settings_dlg.winfo_exists()
    finally:
        root.destroy()


def test_edit_panel_hide_button_tooltip_shows_restore_hint_without_touching_head(tmp_path):
    root, _ctrl, view, _layer, _st = _setup_app(tmp_path)
    try:
        view.enter_edit()
        root.update_idletasks()
        orig_head = view.panel.lbl_head.cget("text")

        view.panel._show_hide_tip()
        root.update_idletasks()
        assert view.panel.lbl_head.cget("text") == orig_head
        assert view.panel._hide_tip_win is not None and view.panel._hide_tip_win.winfo_exists()
        assert (
            view.panel._hide_tip_lbl.cget("text")
            == "Hide widgets (press Alt+Shift+H to show again)"
        )

        view.panel._hide_hide_tip()
        root.update_idletasks()
        assert view.panel._hide_tip_win.state() == "withdrawn"

        tip_win = view.panel._hide_tip_win
        view.exit_edit()
        assert not tip_win.winfo_exists()
    finally:
        root.destroy()
