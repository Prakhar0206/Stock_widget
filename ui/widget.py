"""The widget: normal view (click-through text on the desktop layer) and edit mode (a normal
interactive panel). Everything it shows comes from AppController."""
from __future__ import annotations

import math
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox
from typing import Callable, Optional

from ui.calendar_panel import CalendarPanel, CalendarPopoutWindow
from ui.common import (ACCENT, AMBER, BG, BG2, BTN, DIM, FG, GREEN, GREY,
                       MUTED, RED, TRANSPARENT_KEY, StockRowPopover, button, label)
from ui.editor import (AddStockDialog, AddStockPanel, AlertDialog, AlertEditorPanel,
                       ChoiceDialog, StockEditor)
from ui.help import HelpDialog, HelpPanel
from ui.inbox import AlertInboxDialog, AlertInboxPanel
from ui.mini_tracker import MiniTrackerWindow, StockFilterDialog, rounded_rect_points
from ui.settings import FirstRunKeyDialog, FirstRunKeyPanel, SettingsDialog, SettingsPanel
from market_clock import utcnow

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

# "monitor" is optional: None = stay on the monitor the widget is on, "primary", or a 0-based index
# (0 = primary, then left-to-right). It is ignored when pos_x/pos_y are set.
DEFAULT_LOOK = {"anchor": "top-right", "margin_x": 24, "margin_y": 24, "pos_x": None, "pos_y": None,
                "monitor": None, "click_through": False,
                "font": "Segoe UI", "size": 11, "text_color": "#FFFFFF", "shadow_color": "#000000",
                "shadow_offset": 0, "background_mode": "panel", "panel_color": "#202020",
                "opacity": 0.92, "padding": 10}
COLORS = {"up": GREEN, "down": RED, "neutral": GREY, "amber": AMBER, "dim": DIM}
CLOSED_FG = "#B8BFC9"                           # uniform crisp silver for closed PH/RH/AH & tickers
CLOSED_GREEN = "#5A9E74"                        # muted off-hours gain color when market is closed
CLOSED_RED = "#B56A6A"                          # muted off-hours loss color when market is closed
DIM_DOT_COLORS = {"green": "#1E5631", "amber": "#785116", "red": "#6E1D1D"}
FLASH_BG = "#4B5563"
TICK_FLASH_MS = 700
TICK_FLASH_UP = "#4ADE80"
TICK_FLASH_DOWN = "#F87171"
ROW_HOVER_BG = "#343438"
DRAG_CARD_BG = "#253042"
DRAG_SLOT_BG = "#14161A"
DRAG_SLOT_BORDER = "#334155"
DRAG_SHADOW_BG = "#090B10"
GRIP_DOT_IDLE = "#6B7280"
GRIP_DOT_HOVER = "#D1D5DB"
GRIP_DOT_ACTIVE = "#60A5FA"
DRAG_THRESHOLD_GRIP_PX = 3
DRAG_THRESHOLD_ROW_PX = 6
TOGGLE_W, TOGGLE_H, TOGGLE_GAP = 32, 16, 12      # Mini Tracker switch (far right of the header)
TOGGLE_OFF = {"track": BG2, "outline": MUTED, "thumb": FG, "thumb_outline": ""}
TOGGLE_ON = {"track": ACCENT, "outline": ACCENT, "thumb": "#FFFFFF", "thumb_outline": ""}
IDLE_EDIT_S = 60
HEARTBEAT_MIN_PULSE_GAP_S = 4.0
# Intentional: AlertInboxDialog is excluded from _EDIT_DIALOG_TYPES so exiting Edit Mode
# keeps an independently opened Inbox window alive.
_EDIT_DIALOG_TYPES = (
    AddStockDialog,
    AlertDialog,
    ChoiceDialog,
    FirstRunKeyDialog,
    HelpDialog,
    SettingsDialog,
)
_STATIC_TOOLTIP_TAGS = (
    "status_sun_moon",
    "status_heartbeat",
    "status_clocks",
    "status_problem_0",
    "status_problem_1",
    "status_problem_2",
    "status_problem_overflow",
    "status_muted",
)


def merged_look(cfg_look: dict) -> dict:
    raw = cfg_look or {}
    look = dict(DEFAULT_LOOK)
    look.update({k: v for k, v in raw.items() if k in DEFAULT_LOOK})
    if "time_font" in raw or "time_format" in raw:
        for k in ("background_mode", "panel_color", "shadow_offset", "padding"):
            look[k] = DEFAULT_LOOK[k]
    return look


def _create_grip_canvas(parent, bg: str, dot_color: str) -> tk.Canvas:
    """Create a crisp 2x3 pixel-aligned drag handle canvas."""
    c = tk.Canvas(parent, width=18, height=22, bg=bg, highlightthickness=0, bd=0, cursor="fleur")
    for x in (6, 11):
        for y in (6, 10, 14):
            c.create_rectangle(x, y, x + 2, y + 2, fill=dot_color, outline="", tags=("dot",))
    return c


def _style_grip_canvas(grip: tk.Canvas, bg: str, dot_color: str) -> None:
    try:
        grip.config(bg=bg)
        grip.itemconfig("dot", fill=dot_color)
    except tk.TclError:
        pass


class EditPanel(tk.Frame):
    """Header buttons, the stock list (one row open at a time) and the expanded section."""

    def __init__(self, view: "WidgetView"):
        super().__init__(view.root, bg=BG)
        self.view, self.ctrl = view, view.ctrl
        self.open_symbol = None
        self.editor = None
        self._add_dlg = None
        self._settings_dlg = None
        self._help_dlg = None
        self._rows: dict = {}
        self._row_bars: dict[str, tuple[tk.Frame, tk.Canvas]] = {}
        self._row_order: list[str] = []
        self._hover_symbol: str | None = None
        self._press_symbol: str | None = None
        self._press_y_root: float = 0.0
        self._press_from_grip: bool = False
        self._reordering: bool = False
        self._pending_refresh: bool = False
        self._drag_symbol: str | None = None
        self._drag_start_idx: int = -1
        self._drag_target_idx: int = -1
        self._live_order: list[str] = []
        self._drag_row_h: int = 28
        self._drag_step: int = 30
        self._drag_inner_w: int = 660
        self._drag_total_h: int = 0
        self._drag_grab_offset_y: float = 14.0
        self._drag_last_y_root: float = 0.0
        self._row_cur_y: dict[str, float] = {}
        self._row_target_y: dict[str, float] = {}
        self._drag_slot: tk.Frame | None = None
        self._drag_shadow: tk.Frame | None = None
        self._drag_ghost: tk.Frame | None = None
        self._anim_job: str | None = None
        self._resize_job = None
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=10, pady=(10, 4))
        button(top, "+ Add stock", self._add, bg="#3B82F6").pack(side="left")
        self.btn_mute = button(top, "", self._mute)
        self.btn_mute.pack(side="left", padx=6)
        self.btn_mini = button(top, "Mini Tracker", view.toggle_mini, bg=ACCENT if view.mini_open else BTN)
        self.btn_mini.pack(side="left", padx=6)
        # Intentional: EditPanel Hide shares instant panic Privacy Hide (no unsaved-edits prompt).
        self.btn_hide = button(top, "Hide", view.toggle_hidden)
        self.btn_hide.pack(side="left", padx=6)
        self._hide_tip_win: tk.Toplevel | None = None
        self._hide_tip_lbl: tk.Label | None = None
        self.btn_hide.bind("<Enter>", self._show_hide_tip)
        self.btn_hide.bind("<Leave>", self._hide_hide_tip)
        self.btn_hide.bind("<ButtonPress>", self._hide_hide_tip)
        self.btn_alerts = button(top, "Alerts", view.open_alert_inbox)
        self.btn_alerts.pack(side="left", padx=6)
        button(top, "Quit", view._on_quit_click, bg="#7F1D1D").pack(side="right")
        button(top, "Exit edit mode", view.exit_edit).pack(side="right", padx=6)
        self.lbl_head = label(self, "", fg=MUTED)
        self.lbl_head.pack(fill="x", padx=12)
        self.lbl_warn = label(self, "", fg=AMBER, wraplength=640, justify="left")
        self.lbl_warn.pack(fill="x", padx=12)
        bottom = tk.Frame(self, bg=BG)
        bottom.pack(side="bottom", fill="x", padx=10, pady=(0, 8))
        self.btn_settings = button(bottom, "⚙ Settings", self._open_settings)
        self.btn_settings.pack(side="left")
        self.btn_move = button(bottom, "✥ Move", view.enter_move_mode)
        self.btn_move.pack(side="left", padx=(6, 0))
        self.btn_reset_pos = button(bottom, "Reset position", view.reset_position)
        self.btn_reset_pos.pack(side="left", padx=(6, 0))
        self._restart_tip_win: tk.Toplevel | None = None
        self._restart_tip_lbl: tk.Label | None = None
        self.btn_restart = button(bottom, "↻", view._on_restart_click)
        self.btn_restart.config(padx=8)
        self.btn_restart.pack(side="right")
        self.btn_restart.bind("<Enter>", self._show_restart_tip)
        self.btn_restart.bind("<Leave>", self._hide_restart_tip)
        self.btn_help = button(bottom, "? Help", self._open_help)
        self.btn_help.pack(side="right", padx=(0, 6))
        wrap = tk.Frame(self, bg=BG)
        wrap.pack(fill="both", expand=True, padx=6, pady=6)
        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, width=660, height=100)
        self.sb = tk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self._inner_win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.sb.pack(side="right", fill="y")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._wheel_bind_id = self.view.root.bind("<MouseWheel>", self._wheel, add="+")
        self.rebuild()

    def destroy(self):
        self._cleanup_reorder(restore_pack=False)
        if getattr(self, "_resize_job", None) is not None:
            try:
                self.after_cancel(self._resize_job)
            except tk.TclError:
                pass
            self._resize_job = None
        if getattr(self, "_wheel_bind_id", None):
            try:
                self.view.root.unbind("<MouseWheel>", self._wheel_bind_id)
            except tk.TclError:
                pass
            self._wheel_bind_id = None
        for attr in ("_add_dlg", "_settings_dlg", "_help_dlg"):
            dlg = getattr(self, attr, None)
            if dlg is not None:
                setattr(self, attr, None)
                popped = False
                if hasattr(self.view, "_pop_view_by_frame"):
                    try:
                        popped = self.view._pop_view_by_frame(dlg, hide_after=True)
                    except Exception:
                        popped = False
                if not popped:
                    try:
                        if dlg.winfo_exists():
                            close_fn = getattr(dlg, "_close", None)
                            if callable(close_fn):
                                close_fn()
                            else:
                                dlg.destroy()
                    except tk.TclError:
                        pass
        for attr in ("_restart_tip_win", "_hide_tip_win"):
            dlg = getattr(self, attr, None)
            if dlg is not None:
                try:
                    if dlg.winfo_exists():
                        dlg.destroy()
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        super().destroy()

    def _show_button_tip(self, btn: tk.Misc, win_attr: str, lbl_attr: str, text: str, event=None) -> None:
        try:
            if not btn.winfo_exists():
                return
            tip_win = getattr(self, win_attr, None)
            tip_lbl = getattr(self, lbl_attr, None)
            if tip_win is None or not tip_win.winfo_exists():
                tip_win = tk.Toplevel(self.view.root, bg="#111827", bd=1, relief="solid")
                tip_win.overrideredirect(True)
                try:
                    tip_win.attributes("-topmost", True)
                except tk.TclError:
                    pass
                tip_lbl = tk.Label(
                    tip_win, text=text, bg="#111827", fg="#F9FAFB",
                    font=self.view.fs, padx=6, pady=2, justify="left",
                )
                tip_lbl.pack()
                setattr(self, win_attr, tip_win)
                setattr(self, lbl_attr, tip_lbl)
            elif tip_lbl is not None:
                tip_lbl.config(text=text)
            if event is not None and hasattr(event, "x_root") and hasattr(event, "y_root"):
                px, py = int(event.x_root), int(event.y_root)
                x, y = px + 10, py + 16
            else:
                px = btn.winfo_rootx()
                py = btn.winfo_rooty() - 26
                x, y = px, py
            tip_win.update_idletasks()
            tw = tip_win.winfo_reqwidth()
            th = tip_win.winfo_reqheight()
            l, t, r, b = self.view._tooltip_work_area(px, py)
            x = max(l, min(x, r - tw))
            y = max(t, min(y, b - th))
            tip_win.geometry(f"+{x}+{y}")
            tip_win.deiconify()
        except tk.TclError:
            pass

    def _hide_button_tip(self, win_attr: str) -> None:
        tip_win = getattr(self, win_attr, None)
        if tip_win is not None:
            try:
                tip_win.withdraw()
            except tk.TclError:
                pass

    def _show_restart_tip(self, event=None) -> None:
        self._show_button_tip(self.btn_restart, "_restart_tip_win", "_restart_tip_lbl", "Restart widget", event)

    def _hide_restart_tip(self, _event=None) -> None:
        self._hide_button_tip("_restart_tip_win")

    def _show_hide_tip(self, event=None) -> None:
        self._show_button_tip(
            self.btn_hide,
            "_hide_tip_win",
            "_hide_tip_lbl",
            "Hide widgets (press Alt+Shift+H to show again)",
            event,
        )

    def _hide_hide_tip(self, _event=None) -> None:
        self._hide_button_tip("_hide_tip_win")

    def _wheel(self, e):
        try:
            top = self.view._top_view()
            if top is not None and top["frame"] is not self:
                return
            if not e.delta or e.widget.winfo_toplevel() is not self.view.root:
                return                             # pop-up dialogs handle their own scrolling
            self.view._touch()
            steps = int(-e.delta / 120) or (-1 if e.delta > 0 else 1)   # touchpads send small deltas
            self.canvas.yview_scroll(steps, "units")
        except (tk.TclError, AttributeError, KeyError):
            pass

    # ---- structure & smooth drag-to-reorder -------------------------------------------------------
    def _on_row_hover(self, symbol: str, enter: bool) -> None:
        if self._reordering:
            return
        flashing = self.view.flashing()
        if enter:
            old = self._hover_symbol
            if old == symbol:
                return
            self._hover_symbol = symbol
            if old is not None:
                self._style_row(old, flashing)
            self._style_row(symbol, flashing)
        elif self._hover_symbol == symbol:
            self._hover_symbol = None
            self._style_row(symbol, flashing)

    def _style_row(self, symbol: str, flashing: set | None = None) -> None:
        if symbol not in self._rows or symbol not in self._row_bars:
            return
        if flashing and symbol in flashing:
            row_bg, dot_col = FLASH_BG, FG
        elif symbol == self._hover_symbol and not self._reordering:
            row_bg, dot_col = ROW_HOVER_BG, GRIP_DOT_HOVER
        else:
            row_bg, dot_col = BG2, GRIP_DOT_IDLE
        _, head = self._rows[symbol]
        row_hdr, grip = self._row_bars[symbol]
        try:
            row_hdr.config(bg=row_bg)
            head.config(bg=row_bg)
            _style_grip_canvas(grip, row_bg, dot_col)
        except tk.TclError:
            pass

    def _on_row_press(self, symbol: str, event, *, from_grip: bool) -> str:
        self._press_symbol = symbol
        self._press_y_root = float(getattr(event, "y_root", 0.0))
        self._press_from_grip = bool(from_grip)
        self.view._touch()
        return "break"

    def _on_row_motion(self, event) -> str:
        if self._press_symbol is None and not self._reordering:
            return "break"
        y_root = float(getattr(event, "y_root", self._press_y_root))
        if not self._reordering:
            thresh = DRAG_THRESHOLD_GRIP_PX if self._press_from_grip else DRAG_THRESHOLD_ROW_PX
            if abs(y_root - self._press_y_root) < thresh:
                return "break"
            if len(self._row_order) <= 1 or self._press_symbol not in self._row_order:
                return "break"
            if not self._begin_reorder_drag(self._press_symbol, self._press_y_root, y_root):
                self._press_symbol = None
                return "break"
        self._update_reorder_drag(y_root)
        return "break"

    def _on_row_release(self, _event=None) -> str:
        if self._reordering:
            self._commit_reorder_drag()
            self._press_symbol = None
            return "break"
        sym = self._press_symbol
        from_grip = self._press_from_grip
        self._press_symbol = None
        if sym and not from_grip and sym in self._rows:
            self.toggle(sym)
        return "break"

    def _begin_reorder_drag(self, symbol: str, press_y_root: float, cur_y_root: float) -> bool:
        if len(self._row_order) <= 1 or symbol not in self._row_order:
            return False
        collapsed_open = self.open_symbol is not None
        if collapsed_open:
            if self.view._has_unsaved_editor_changes():
                discard = self.view._confirm_discard_unsaved()
                self.view._touch()
                if discard:
                    self._close()
                    self.refresh()
                    self.schedule_resize()
                return False
            self._close()
            self.update_idletasks()
        self.update_idletasks()
        inner_w = max(self.inner.winfo_width(), self.inner.winfo_reqwidth(), 660)
        box0, _ = self._rows[self._row_order[0]]
        row_h = max(24, int(box0.winfo_height() or box0.winfo_reqheight() or 28))
        step = row_h + 2
        total_h = len(self._row_order) * step

        drag_idx = self._row_order.index(symbol)
        drag_box, drag_head = self._rows[symbol]
        if collapsed_open:
            grab_offset = row_h / 2.0
        else:
            raw_off = press_y_root - float(drag_box.winfo_rooty())
            grab_offset = max(2.0, min(float(row_h - 2), raw_off))

        self._reordering = True
        self._hover_symbol = None
        self._drag_symbol = symbol
        self._drag_start_idx = drag_idx
        self._drag_target_idx = drag_idx
        self._live_order = list(self._row_order)
        self._drag_row_h = row_h
        self._drag_step = step
        self._drag_inner_w = inner_w
        self._drag_total_h = total_h
        self._drag_grab_offset_y = grab_offset
        self._drag_last_y_root = cur_y_root
        self._row_cur_y = {}
        self._row_target_y = {}

        self.inner.pack_propagate(False)
        self.inner.config(width=inner_w, height=total_h)
        self.canvas.configure(scrollregion=(0, 0, inner_w, total_h))

        flashing = self.view.flashing()
        for idx, sym in enumerate(self._row_order):
            b, _ = self._rows[sym]
            y = float(idx * step + 1)
            self._row_cur_y[sym] = y
            self._row_target_y[sym] = y
            b.pack_forget()
            if sym != symbol:
                self._style_row(sym, flashing)
                b.place(x=0, y=round(y), width=inner_w, height=row_h)

        self._drag_slot = tk.Frame(
            self.inner,
            bg=DRAG_SLOT_BG,
            highlightthickness=1,
            highlightbackground=DRAG_SLOT_BORDER,
            highlightcolor=DRAG_SLOT_BORDER,
        )
        self._drag_slot.place(x=2, y=drag_idx * step + 1, width=max(10, inner_w - 4), height=row_h)
        self._drag_slot.lower()

        self._drag_shadow = tk.Frame(self.inner, bg=DRAG_SHADOW_BG)
        ghost = tk.Frame(
            self.inner,
            bg=DRAG_CARD_BG,
            highlightthickness=1,
            highlightbackground=ACCENT,
            highlightcolor=ACCENT,
        )
        ghost_grip = _create_grip_canvas(ghost, DRAG_CARD_BG, GRIP_DOT_ACTIVE)
        ghost_grip.pack(side="left", padx=(4, 2))
        tk.Label(
            ghost,
            text=drag_head.cget("text"),
            bg=DRAG_CARD_BG,
            fg=drag_head.cget("fg"),
            anchor="w",
            font=("Consolas", 10),
            padx=4,
            pady=4,
            cursor="fleur",
        ).pack(side="left", fill="x", expand=True)
        self._drag_ghost = ghost

        self._update_reorder_drag(cur_y_root)
        return True

    def _update_reorder_drag(self, y_root: float, *, schedule_anim: bool = True) -> None:
        if not self._reordering or self._drag_symbol is None:
            return
        self._drag_last_y_root = y_root
        try:
            inner_root_y = float(self.inner.winfo_rooty())
        except tk.TclError:
            return
        rel_y = float(y_root) - inner_root_y - self._drag_grab_offset_y
        max_y = max(1.0, float(self._drag_total_h - self._drag_row_h - 1))
        ghost_y = max(1.0, min(max_y, rel_y))

        if self._drag_shadow is not None and self._drag_shadow.winfo_exists():
            self._drag_shadow.place(
                x=3,
                y=round(ghost_y) + 3,
                width=max(10, self._drag_inner_w - 6),
                height=self._drag_row_h,
            )
            self._drag_shadow.lift()
        if self._drag_ghost is not None and self._drag_ghost.winfo_exists():
            self._drag_ghost.place(
                x=0,
                y=round(ghost_y),
                width=self._drag_inner_w,
                height=self._drag_row_h,
            )
            self._drag_ghost.lift()

        center_y = ghost_y + self._drag_row_h / 2.0
        new_idx = int(center_y // self._drag_step)
        new_idx = max(0, min(len(self._row_order) - 1, new_idx))
        if new_idx != self._drag_target_idx:
            self._drag_target_idx = new_idx
            live = [s for s in self._row_order if s != self._drag_symbol]
            live.insert(new_idx, self._drag_symbol)
            self._live_order = live
            for idx, sym in enumerate(live):
                self._row_target_y[sym] = float(idx * self._drag_step + 1)
            if self._drag_slot is not None and self._drag_slot.winfo_exists():
                self._drag_slot.place(
                    x=2,
                    y=new_idx * self._drag_step + 1,
                    width=max(10, self._drag_inner_w - 4),
                    height=self._drag_row_h,
                )
                self._drag_slot.lower()

        if schedule_anim:
            self._ensure_anim_tick()
        self.view._touch()

    def _ensure_anim_tick(self) -> None:
        if self._anim_job is None and self._reordering and self.winfo_exists():
            self._anim_job = self.after(16, self._reorder_tick)

    def _reorder_tick(self) -> None:
        self._anim_job = None
        if not self._reordering or self._drag_symbol is None or not self.winfo_exists():
            return
        need_more = False
        try:
            y0, y1 = self.canvas.yview()
            ch = float(self.canvas.winfo_height())
            if (y0 > 0.0 or y1 < 1.0) and ch > 48 and self._drag_total_h > 0:
                cy = self._drag_last_y_root - float(self.canvas.winfo_rooty())
                zone = 24.0
                delta_px = 0.0
                if cy < zone and y0 > 0.0:
                    delta_px = -max(1.5, (zone - max(0.0, cy)) / zone * 8.0)
                elif cy > ch - zone and y1 < 1.0:
                    delta_px = max(1.5, (min(ch, cy) - (ch - zone)) / zone * 8.0)
                if delta_px != 0.0:
                    new_y0 = max(0.0, min(1.0, y0 + delta_px / float(self._drag_total_h)))
                    self.canvas.yview_moveto(new_y0)
                    self._update_reorder_drag(self._drag_last_y_root, schedule_anim=False)
                    need_more = True
        except tk.TclError:
            pass

        for sym in self._live_order:
            if sym == self._drag_symbol or sym not in self._rows:
                continue
            cur = self._row_cur_y.get(sym, 0.0)
            tgt = self._row_target_y.get(sym, cur)
            diff = tgt - cur
            if abs(diff) <= 0.5:
                if cur != tgt:
                    self._row_cur_y[sym] = tgt
                    try:
                        self._rows[sym][0].place_configure(y=round(tgt))
                    except tk.TclError:
                        pass
            else:
                nxt = cur + diff * 0.35
                old_px, new_px = round(cur), round(nxt)
                self._row_cur_y[sym] = nxt
                if new_px != old_px:
                    try:
                        self._rows[sym][0].place_configure(y=new_px)
                    except tk.TclError:
                        pass
                need_more = True

        if need_more and self._reordering:
            self._anim_job = self.after(16, self._reorder_tick)

    def _cleanup_reorder(self, *, restore_pack: bool, final_order: list[str] | None = None) -> None:
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except tk.TclError:
                pass
            self._anim_job = None
        for attr in ("_drag_ghost", "_drag_shadow", "_drag_slot"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    if w.winfo_exists():
                        w.destroy()
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        self._reordering = False
        self._drag_symbol = None
        self._drag_start_idx = -1
        self._drag_target_idx = -1
        self._live_order = []
        self._row_cur_y = {}
        self._row_target_y = {}
        if restore_pack and self.winfo_exists() and self.inner.winfo_exists():
            order = list(final_order) if final_order is not None else list(self._row_order)
            self.inner.pack_propagate(True)
            for sym in list(self._rows):
                box, _ = self._rows[sym]
                try:
                    box.place_forget()
                    box.pack_forget()
                except tk.TclError:
                    pass
            for sym in order:
                if sym in self._rows:
                    self._rows[sym][0].pack(fill="x", pady=1)
            self._row_order = [s for s in order if s in self._rows]
            self.update_idletasks()
            try:
                self.canvas.configure(scrollregion=self.canvas.bbox("all"))
            except tk.TclError:
                pass

    def _commit_reorder_drag(self) -> None:
        if not self._reordering:
            return
        changed = self._drag_target_idx != self._drag_start_idx
        final_order = list(self._live_order)
        self._cleanup_reorder(restore_pack=True, final_order=final_order)
        self._pending_refresh = False
        if changed and callable(getattr(self.ctrl, "reorder_symbols", None)):
            try:
                self.ctrl.reorder_symbols(final_order)
            except Exception:
                self.rebuild()
                raise
            self.refresh()
            self.view.refresh()
        else:
            self.refresh()
        self.view._touch()

    def cancel_reorder_drag(self) -> None:
        if not self._reordering:
            return
        orig_order = list(self._row_order)
        self._press_symbol = None
        self._cleanup_reorder(restore_pack=True, final_order=orig_order)
        self._pending_refresh = False
        self.refresh()
        self.view._touch()

    def rebuild(self):
        self._press_symbol = None
        self._hover_symbol = None
        self._cleanup_reorder(restore_pack=False)
        for w in self.inner.winfo_children():
            w.destroy()
        self._rows, self._row_bars, self._row_order, self.editor = {}, {}, [], None
        for symbol in self.ctrl.symbols():
            box = tk.Frame(self.inner, bg=BG)
            box.pack(fill="x", pady=1)
            row_hdr = tk.Frame(box, bg=BG2)
            row_hdr.pack(fill="x")
            grip = _create_grip_canvas(row_hdr, BG2, GRIP_DOT_IDLE)
            grip.pack(side="left", padx=(4, 2))
            head = tk.Label(
                row_hdr,
                text="",
                bg=BG2,
                anchor="w",
                font=("Consolas", 10),
                padx=4,
                pady=4,
                cursor="hand2",
            )
            head.pack(side="left", fill="x", expand=True)
            for w in (row_hdr, grip, head):
                w.bind("<Enter>", lambda _e, s=symbol: self._on_row_hover(s, True))
                w.bind("<Leave>", lambda _e, s=symbol: self._on_row_hover(s, False))
                w.bind("<B1-Motion>", self._on_row_motion)
                w.bind("<ButtonRelease-1>", self._on_row_release)
            grip.bind("<ButtonPress-1>", lambda e, s=symbol: self._on_row_press(s, e, from_grip=True))
            row_hdr.bind("<ButtonPress-1>", lambda e, s=symbol: self._on_row_press(s, e, from_grip=False))
            head.bind("<ButtonPress-1>", lambda e, s=symbol: self._on_row_press(s, e, from_grip=False))
            self._rows[symbol] = (box, head)
            self._row_bars[symbol] = (row_hdr, grip)
            self._row_order.append(symbol)
        if not self._rows:
            label(self.inner, "No stocks yet. Use + Add stock.", fg=MUTED).pack(padx=10, pady=10)
        if self.open_symbol in self._rows:
            self._open(self.open_symbol)
        else:
            self.open_symbol = None
        self.refresh()
        self.schedule_resize()

    def toggle(self, symbol):
        if self.open_symbol == symbol:
            if not self.view._confirm_discard_unsaved():
                self.view._touch()
                return
            self._close()
        else:
            if self.open_symbol is not None and not self.view._confirm_discard_unsaved():
                self.view._touch()
                return
            self._close()
            self._open(symbol)
        self.refresh()
        self.schedule_resize()

    def _open(self, symbol):
        self.open_symbol = symbol
        box, _ = self._rows[symbol]
        self.editor = StockEditor(
            box,
            self.ctrl,
            symbol,
            self.view.now_fn,
            self.schedule_resize,
            self._removed,
            on_alerts_changed=self.refresh,
            on_open_alert=self._open_alert_panel,
        )
        self.editor.pack(fill="x", pady=(1, 4))

    def _open_alert_panel(self, symbol, alert, done, draft):
        ed = self.editor

        def _fit(p):
            self.view._fit_panel(p, min_w=460, min_h=240, max_w_ratio=0.92, max_h_ratio=0.88)

        def _on_size():
            top = self.view._top_view()
            if top is not None and top["frame"] is panel:
                _fit(panel)

        panel = AlertEditorPanel(
            self.view.root,
            self.ctrl,
            symbol,
            alert,
            done,
            stock_override=draft,
            on_close=lambda: self.view._pop_view("alert_editor"),
            back_label="← Edit Mode",
            show_header_back=True,
            on_size_change=_on_size,
        )

        def _cleanup():
            panel.cleanup()
            if ed is not None and getattr(ed, "_alert_dlg", None) is panel:
                ed._alert_dlg = None

        self.view._push_view(
            "alert_editor",
            panel,
            fit_fn=lambda: _fit(panel),
            cleanup_fn=_cleanup,
            escape_fn=panel.handle_escape,
            wheel_fn=panel.on_mousewheel,
        )
        self.view._touch()
        return panel

    def _close(self):
        if self.editor is not None:
            self.editor.destroy()
        self.editor, self.open_symbol = None, None

    def _removed(self):
        self.open_symbol = None
        self.rebuild()
        self.view._refresh_calendar_popout(force=True)

    # ---- header actions --------------------------------------------------------------------------
    def _open_add_panel(self, initial_query: str = "", *, replace_existing: bool = False):
        if self._add_dlg is not None:
            try:
                if self._add_dlg.winfo_exists():
                    if replace_existing:
                        self.view._pop_view_by_frame(self._add_dlg, hide_after=True)
                    else:
                        self._add_dlg.lift()
                        self._add_dlg.focus_force()
                        return self._add_dlg
                else:
                    self._add_dlg = None
            except tk.TclError:
                self._add_dlg = None

        holder: list[AddStockPanel] = []

        def _fit(p):
            self.view._fit_panel(p, min_w=460, min_h=200, max_w_ratio=0.92, max_h_ratio=0.88)

        def _on_size():
            if not holder:
                return
            top = self.view._top_view()
            if top is not None and top["frame"] is holder[0]:
                _fit(holder[0])

        panel = AddStockPanel(
            self.view.root,
            self.ctrl,
            self._added,
            initial_query=initial_query,
            on_close=lambda: self.view._pop_view("add_stock"),
            back_label="← Edit Mode",
            show_header_back=True,
            on_size_change=_on_size,
        )
        holder.append(panel)
        if getattr(panel, "_closed", False) or not panel.winfo_exists():
            try:
                if panel.winfo_exists():
                    panel.destroy()
            except tk.TclError:
                pass
            self._add_dlg = None
            return None

        self._add_dlg = panel

        def _cleanup():
            panel.cleanup()
            if self._add_dlg is panel:
                self._add_dlg = None

        self.view._push_view(
            "add_stock",
            panel,
            fit_fn=lambda: _fit(panel),
            cleanup_fn=_cleanup,
            escape_fn=panel.handle_escape,
            auto_focus=False,
        )
        self.view._touch()
        return panel

    def _add(self):
        if not self.view._confirm_discard_unsaved():
            self.view._touch()
            return
        self._open_add_panel()

    def _added(self, symbol):
        dlg = self._add_dlg
        self._add_dlg = None
        if dlg is not None:
            self.view._pop_view_by_frame(dlg, resume=False)
        self.view._drain_above_edit(resume=False)
        self.open_symbol = symbol                  # open it so alerts can be added (blueprint 9.6 step 4)
        if self.winfo_exists():
            self.pack(fill="both", expand=True)
            self.rebuild()
            self._scroll_to_symbol(symbol)
            self._resize()
        self.view._refresh_calendar_popout(force=True)

    def _scroll_to_symbol(self, symbol: str) -> None:
        if not symbol or symbol not in self._rows or not self.winfo_exists():
            return
        try:
            self.update_idletasks()
            ih = int(self.inner.winfo_reqheight() or 0)
            ch = int(self.canvas.winfo_height() or 0)
            if ih <= ch or ih <= 0:
                return
            box, _ = self._rows[symbol]
            frac = max(0.0, min(1.0, float(box.winfo_y()) / float(ih)))
            self.canvas.yview_moveto(frac)
        except (tk.TclError, ZeroDivisionError, ValueError):
            pass

    def _mute(self):
        self.ctrl.notifier.toggle_mute()
        self.refresh()

    def _open_settings(self, initial_tab: str = "general"):
        self.view._touch()
        if self._settings_dlg is not None:
            try:
                if self._settings_dlg.winfo_exists():
                    if hasattr(self._settings_dlg, "select_tab"):
                        self._settings_dlg.select_tab(initial_tab)
                    top = self.view._top_view()
                    if top is not None and top["frame"] is self._settings_dlg:
                        self._settings_dlg.lift()
                        self._settings_dlg.focus_force()
                        return
                    self.view._pop_view_by_frame(self._settings_dlg, hide_after=True)
                else:
                    self._settings_dlg = None
            except tk.TclError:
                self._settings_dlg = None

        holder: list[SettingsPanel] = []

        def _fit(p):
            self.view._fit_panel(p, min_w=520, min_h=300, max_w_ratio=0.92, max_h_ratio=0.88, cap_h=720)

        def _on_size():
            if not holder:
                return
            top = self.view._top_view()
            if top is not None and top["frame"] is holder[0]:
                _fit(holder[0])

        panel = SettingsPanel(
            self.view.root,
            self.ctrl,
            initial_tab=initial_tab,
            on_test_alert=self._test_alert,
            on_close=lambda: self.view._pop_view("settings"),
            back_label="← Edit Mode",
            show_header_back=True,
            on_size_change=_on_size,
        )
        holder.append(panel)
        self._settings_dlg = panel

        def _cleanup():
            panel.cleanup()
            if self._settings_dlg is panel:
                self._settings_dlg = None

        self.view._push_view(
            "settings",
            panel,
            fit_fn=lambda: _fit(panel),
            cleanup_fn=_cleanup,
            wheel_fn=panel.on_mousewheel,
        )

    def _open_help(self, initial_tab: str = "basics"):
        self.view._touch()
        if self._help_dlg is not None:
            try:
                if self._help_dlg.winfo_exists():
                    if hasattr(self._help_dlg, "select_tab"):
                        self._help_dlg.select_tab(initial_tab)
                    top = self.view._top_view()
                    if top is not None and top["frame"] is self._help_dlg:
                        self._help_dlg.lift()
                        self._help_dlg.focus_force()
                        return
                    self.view._pop_view_by_frame(self._help_dlg, hide_after=True)
                else:
                    self._help_dlg = None
            except tk.TclError:
                self._help_dlg = None

        holder: list[HelpPanel] = []

        def _fit(p):
            self.view._fit_panel(p, min_w=560, min_h=300, max_w_ratio=0.92, max_h_ratio=0.88, cap_h=640)

        def _on_size():
            if not holder:
                return
            top = self.view._top_view()
            if top is not None and top["frame"] is holder[0]:
                _fit(holder[0])

        panel = HelpPanel(
            self.view.root,
            self.ctrl,
            initial_tab=initial_tab,
            on_open_settings=self._open_settings_from_help,
            on_close=lambda: self.view._pop_view("help"),
            back_label="← Edit Mode",
            show_header_back=True,
            on_size_change=_on_size,
        )
        holder.append(panel)
        self._help_dlg = panel

        def _cleanup():
            panel.cleanup()
            if self._help_dlg is panel:
                self._help_dlg = None

        self.view._push_view(
            "help",
            panel,
            fit_fn=lambda: _fit(panel),
            cleanup_fn=_cleanup,
            wheel_fn=panel.on_mousewheel,
        )

    def _open_settings_from_help(self) -> None:
        if self._help_dlg is not None:
            dlg = self._help_dlg
            self._help_dlg = None
            self.view._pop_view_by_frame(dlg, resume=False)
        self._open_settings()

    def _test_alert(self):
        self.ctrl.send_test_alert(self.view.now_fn())
        self.view.refresh()

    # ---- live refresh ------------------------------------------------------------------------------
    def refresh(self):
        if self._reordering:
            self._pending_refresh = True
            return
        now = self.view.now_fn()
        hv = self.ctrl.header(now)
        strip = self.ctrl.status_strip(now)
        prob_txt = "  ".join(f"{p.glyph}{(' ' + p.badge) if p.badge else ''}" for p in strip.problems)
        if strip.overflow_count > 0:
            prob_txt += f" +{strip.overflow_count}"
        self.lbl_head.config(
            text=f"{strip.session_icon} {hv.market} · {hv.ist} · {hv.ny} · {strip.heartbeat_tooltip}"
                 + (f" · {prob_txt}" if prob_txt else "")
                 + ("  · MUTED" if hv.muted else "")
        )
        self.lbl_warn.config(text="\n".join(self.ctrl.all_warnings()))
        self.btn_mute.config(text="Unmute" if hv.muted else "Mute")
        self.btn_mini.config(bg=ACCENT if self.view.mini_open else BTN)
        unacked_n = self.view._unacked_count()
        self.btn_alerts.config(
            text=f"Alerts ({unacked_n})" if unacked_n > 0 else "Alerts",
            bg="#92400E" if unacked_n > 0 else BTN,
        )
        flashing = self.view.flashing()
        rvs = list(self.ctrl.row_views(now))
        px_w = max(
            [7] + [
                len(str(getattr(rv, k, "—")))
                for rv in rvs
                for k in ("ph_price_text", "rh_price_text", "ah_price_text")
            ]
        )
        for rv in rvs:
            if rv.symbol not in self._rows:
                continue
            _, head = self._rows[rv.symbol]
            sel = "▾" if rv.symbol == self.open_symbol else "▸"
            ph = getattr(rv, "ph_price_text", "—")
            rh = getattr(rv, "rh_price_text", "—")
            ah = getattr(rv, "ah_price_text", "—")
            disp_name = (getattr(rv, "company_name", "") or rv.nickname)[:12]
            warn_part = f" {rv.warning[:18]:<18}" if rv.warning else ""
            text = (f"{sel} {rv.symbol:<6} {disp_name:<12} "
                    f"PH {ph:>{px_w}}  RH {rh:>{px_w}}  AH {ah:>{px_w}}  {rv.arrow} {rv.change_text:<17} "
                    f"{rv.category:<5}{warn_part}  {rv.alerts} alert{'s' if rv.alerts != 1 else ''}")
            head.config(text=text, fg=COLORS.get(rv.color, FG))
            self._style_row(rv.symbol, flashing)
        if self.editor is not None and self.editor.winfo_exists():
            self.editor._update_live()
            self.editor.refresh_alerts_if_changed()

    def schedule_resize(self):
        if self._resize_job is None:
            self._resize_job = self.after_idle(self._resize)

    def _resize(self):
        self._resize_job = None
        if not self.winfo_exists():
            return
        top = self.view._top_view()
        if top is not None and top["frame"] is not self:
            return
        self.update_idletasks()
        try:                                       # height of the monitor the widget is actually on
            max_h = int(self.view.layer.work_area_size()[1] * 0.85)
        except Exception:
            max_h = int(self.winfo_screenheight() * 0.85)
        chrome = self.winfo_reqheight() - self.canvas.winfo_reqheight()
        inner_h = self.inner.winfo_reqheight()
        self.canvas.config(height=max(60, min(inner_h, max_h - chrome)), width=max(660, self.inner.winfo_reqwidth()))
        self.update_idletasks()
        self.view.layer.fit(self.winfo_reqwidth() + 8, self.winfo_reqheight() + 8)


class WidgetView:
    def __init__(self, root: tk.Tk, ctrl, layer, look: dict, now_fn: Callable = utcnow,
                 request_quit: Callable = lambda: None, request_restart: Callable | None = None):
        self.root, self.ctrl, self.layer, self.now_fn, self.request_quit = root, ctrl, layer, now_fn, request_quit
        self.request_restart = request_restart or (lambda: None)
        self.look = merged_look(look)
        get_pos = getattr(self.ctrl, "get_widget_position", None)
        saved_pos = get_pos() if callable(get_pos) else None
        if saved_pos is not None:
            px, py = int(saved_pos[0]), int(saved_pos[1])
            self.look["pos_x"], self.look["pos_y"] = px, py
            layer_look = getattr(self.layer, "look", None)
            if isinstance(layer_look, dict):
                layer_look["pos_x"] = px
                layer_look["pos_y"] = py
        lk = self.look
        self.transparent = lk["background_mode"] == "transparent"
        self.bg = TRANSPARENT_KEY if self.transparent else lk["panel_color"]
        root.configure(bg=self.bg)
        if self.transparent:
            try:
                root.attributes("-transparentcolor", TRANSPARENT_KEY)     # Windows only
            except tk.TclError:
                pass
        self.f = tkfont.Font(root, family=lk["font"], size=lk["size"])
        self.fb = tkfont.Font(root, family=lk["font"], size=lk["size"], weight="bold")
        self.fs = tkfont.Font(root, family=lk["font"], size=max(8, lk["size"] - 2))
        self.fbadge = tkfont.Font(root, family=lk["font"], size=max(7, lk["size"] - 3), weight="bold")
        if self.transparent:
            self.canvas = tk.Canvas(root, bg=self.bg, highlightthickness=0, bd=0, width=10, height=10)
        else:
            self.canvas = tk.Canvas(
                root, bg=self.bg, highlightthickness=1,
                highlightbackground="#444444", highlightcolor="#444444", bd=0,
                width=10, height=10,
            )
        self.canvas.pack()
        self.panel = None
        self._view_stack: list[dict] = []
        self._view_wheel_bind_id = root.bind("<MouseWheel>", self._on_root_wheel, add="+")
        self._flash: dict = {}
        self._flash_jobs: set[str] = set()
        self._last_activity = time.monotonic()
        self._idle_job = None
        self._clock_job = None
        self._pulse_job = None
        self._mini_init_job = None
        self._cleaned_up = False
        self._last_seen_heartbeat = None
        self._last_pulse_mono: float = 0.0
        self._last_render_sig = None
        self._clock_str = ""
        self._clock_slot_w = 0
        self._hb_core_id = None
        self._hb_ring_id = None
        self._hb_center = (0, 0)
        self._hb_base_r = 4.5
        self._hb_color = "green"
        self._hb_dim = False
        self.tooltips: dict[str, str] = {}         # canvas tag -> tooltip text
        self._bound_tooltip_tags: set[str] = set()
        self._filter_items: dict | None = None
        self._calendar_items: dict | None = None
        self._inbox_items: dict | None = None
        self._gear_items: dict | None = None
        self._row_hitboxes: list[tuple[float, float, str]] = []
        self._last_live_prices: dict[str, object] = {}
        self._tick_flash: dict[str, tuple[str, float]] = {}
        self._tick_flash_job: str | None = None
        self._row_range_data: dict[str, tuple] = {}
        self._row_popover = StockRowPopover(self.root)
        self._filter_dlg: StockFilterDialog | None = None
        self._filter_prev_known_symbols: set[str] = set()
        self._filter_empty_by_deletion: bool = bool(self._main_filter_state().get("empty_by_deletion", False))
        self._active_tooltip_tag: str | None = None
        self._tip_win: tk.Toplevel | None = None
        self._tip_lbl: tk.Label | None = None
        self.mini: MiniTrackerWindow | None = None
        self.inbox_dlg: AlertInboxPanel | AlertInboxDialog | None = None
        self.calendar_panel: Optional[CalendarPanel] = None
        self.calendar_popout: Optional[CalendarPopoutWindow] = None
        self._onboarding_dlg: FirstRunKeyPanel | FirstRunKeyDialog | None = None
        self._pending_onboarding: bool = False
        self.hidden: bool = False
        self.moving: bool = False
        self._move_bar: tk.Toplevel | None = None
        self._move_bar_side: str | None = None
        self._dragging: bool = False
        self._drag_origin: tuple[int, int] | None = None
        self._drag_pos: tuple[int, int] | None = None
        self._drag_start_pos: tuple[int, int] | None = None
        self._pending_move_refresh: bool = False
        self._quote_refresh_pending: bool = False
        self._inbox_refresh_pending: bool = False
        self._mini_refresh_pending: bool = False
        self._calendar_refresh_pending: bool = False
        self._calendar_panel_sig: tuple | None = None
        self._calendar_popout_wl_sig: tuple | None = None
        self._bind_static_tags()
        try:
            self.layer.on_peek_change = self._on_peek_change
        except Exception:
            pass
        try:
            if hasattr(self.layer, "on_dpi_change"):
                self.layer.on_dpi_change = self.apply_look
        except Exception:
            pass
        self._quote_listener = self._schedule_quote_refresh
        self._inbox_listener = self._schedule_inbox_refresh
        self._notifier_listener = self._schedule_mini_refresh
        self._calendar_listener = self._schedule_calendar_refresh
        self.ctrl.add_quote_listener(self._quote_listener)
        if callable(getattr(self.ctrl, "add_inbox_listener", None)):
            self.ctrl.add_inbox_listener(self._inbox_listener)
        if callable(getattr(self.ctrl, "add_calendar_listener", None)):
            self.ctrl.add_calendar_listener(self._calendar_listener)
        if callable(getattr(getattr(self.ctrl, "notifier", None), "add_listener", None)):
            self.ctrl.notifier.add_listener(self._notifier_listener)
        try:
            if self.ctrl.get_mini_tracker_state().get("enabled"):
                self._mini_init_job = self.root.after(100, self._safe_init_mini)
        except Exception:
            pass
        self._bind_all_ids = [
            ("<Button>", root.bind_all("<Button>", self._touch, add="+")),
            ("<Key>", root.bind_all("<Key>", self._touch, add="+")),
            ("<Escape>", root.bind_all("<Escape>", self._escape, add="+")),
            ("<Return>", root.bind_all("<Return>", self._return_key, add="+")),
        ]

    def _root_exists(self) -> bool:
        try:
            return bool(self.root.winfo_exists())
        except tk.TclError:
            return False

    def _schedule_quote_refresh(self) -> None:
        if self._quote_refresh_pending or self._cleaned_up or not self._root_exists():
            return
        self._quote_refresh_pending = True
        try:
            self.root.after(0, self._on_quote_changed)
        except tk.TclError:
            self._quote_refresh_pending = False

    def _schedule_inbox_refresh(self) -> None:
        if self._inbox_refresh_pending or self._cleaned_up or not self._root_exists():
            return
        self._inbox_refresh_pending = True
        try:
            self.root.after(0, self._on_inbox_changed)
        except tk.TclError:
            self._inbox_refresh_pending = False

    def _schedule_mini_refresh(self) -> None:
        if self._mini_refresh_pending or self._cleaned_up or not self._root_exists():
            return
        self._mini_refresh_pending = True
        try:
            self.root.after(0, self._safe_refresh_mini)
        except tk.TclError:
            self._mini_refresh_pending = False

    def _schedule_calendar_refresh(self) -> None:
        if self._calendar_refresh_pending or self._cleaned_up or not self._root_exists():
            return
        self._calendar_refresh_pending = True
        try:
            self.root.after(0, self._on_calendar_changed)
        except tk.TclError:
            self._calendar_refresh_pending = False

    def _calendar_sync_sig(self) -> tuple:
        try:
            syms = tuple(self.ctrl.symbols())
        except Exception:
            syms = ()
        try:
            today_fn = getattr(self.ctrl, "_today_et", None)
            day = today_fn(self.now_fn()) if callable(today_fn) else self.now_fn().date()
        except Exception:
            day = None
        return (syms, day)

    def _on_calendar_changed(self) -> None:
        self._calendar_refresh_pending = False
        if self._cleaned_up or not self._root_exists():
            return
        if self.calendar_panel is not None:
            try:
                if self.calendar_panel.winfo_exists():
                    self._calendar_panel_sig = self._calendar_sync_sig()
                    self.calendar_panel.refresh()
                else:
                    self.calendar_panel = None
                    self._calendar_panel_sig = None
            except tk.TclError:
                self.calendar_panel = None
                self._calendar_panel_sig = None
        if self.calendar_popout_open:
            try:
                self._calendar_popout_wl_sig = self._calendar_sync_sig()
                self.calendar_popout.refresh()
            except tk.TclError:
                self.calendar_popout = None
                self._calendar_popout_wl_sig = None
        if not self.editing and not self.in_calendar and not self._view_stack and (not self.hidden or self.peeking):
            self.refresh(force=False)

    def _on_quote_changed(self) -> None:
        self._quote_refresh_pending = False
        if self._cleaned_up or not self._root_exists():
            return
        self._sync_filter_dialog()
        self._refresh_mini()
        self._refresh_inbox_prices()

    def _safe_refresh_mini(self) -> None:
        self._mini_refresh_pending = False
        if self._cleaned_up or not self._root_exists():
            return
        self._refresh_mini()

    def _safe_init_mini(self) -> None:
        self._mini_init_job = None
        if self._cleaned_up or not self._root_exists() or self.mini_open:
            return
        try:
            if not self.ctrl.get_mini_tracker_state().get("enabled"):
                return
        except Exception:
            return
        self.toggle_mini()

    def cleanup(self) -> None:
        """Unregister controller/notifier listeners and cancel active Tk timers."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        rm_quote = getattr(self.ctrl, "remove_quote_listener", None)
        if callable(rm_quote):
            rm_quote(self._quote_listener)
        rm_inbox = getattr(self.ctrl, "remove_inbox_listener", None)
        if callable(rm_inbox):
            rm_inbox(self._inbox_listener)
        rm_cal = getattr(self.ctrl, "remove_calendar_listener", None)
        if callable(rm_cal):
            rm_cal(self._calendar_listener)
        notifier = getattr(self.ctrl, "notifier", None)
        rm_notifier = getattr(notifier, "remove_listener", None)
        if callable(rm_notifier):
            rm_notifier(self._notifier_listener)
        for attr in ("_idle_job", "_clock_job", "_pulse_job", "_mini_init_job", "_tick_flash_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        for job in list(self._flash_jobs):
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass
        self._flash_jobs.clear()
        self._hide_row_popover()
        self._close_main_filter()
        if getattr(self, "_row_popover", None) is not None:
            self._row_popover.destroy()
        if getattr(self, "_view_wheel_bind_id", None):
            try:
                self.root.unbind("<MouseWheel>", self._view_wheel_bind_id)
            except tk.TclError:
                pass
            self._view_wheel_bind_id = None
        self._pop_all_views(hide_after=True)
        if getattr(self, "_onboarding_dlg", None) is not None:
            try:
                if self._onboarding_dlg.winfo_exists():
                    self._onboarding_dlg.destroy()
            except tk.TclError:
                pass
            self._onboarding_dlg = None
        if self._move_bar is not None:
            try:
                if self._move_bar.winfo_exists():
                    self._move_bar.destroy()
            except tk.TclError:
                pass
            self._move_bar = None
        if self._tip_win is not None:
            try:
                if self._tip_win.winfo_exists():
                    self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None
        for seq, funcid in getattr(self, "_bind_all_ids", ()):
            try:
                self.root.unbind_all(seq)
            except tk.TclError:
                pass
        self._bind_all_ids = []
        if getattr(self, "mini", None) is not None:
            try:
                if self.mini.winfo_exists():
                    self.mini.destroy()
            except tk.TclError:
                pass
            self.mini = None
        if getattr(self, "inbox_dlg", None) is not None:
            try:
                if self.inbox_dlg.winfo_exists():
                    self.inbox_dlg.destroy()
            except tk.TclError:
                pass
            self.inbox_dlg = None
        if getattr(self, "calendar_panel", None) is not None:
            try:
                if callable(getattr(self.calendar_panel, "cleanup", None)):
                    self.calendar_panel.cleanup()
                if self.calendar_panel.winfo_exists():
                    self.calendar_panel.destroy()
            except tk.TclError:
                pass
            self.calendar_panel = None
            self._calendar_panel_sig = None
        if getattr(self, "calendar_popout", None) is not None:
            try:
                if callable(getattr(self.calendar_popout, "close", None)):
                    self.calendar_popout.close()
                elif self.calendar_popout.winfo_exists():
                    self.calendar_popout.destroy()
            except tk.TclError:
                pass
            self.calendar_popout = None
            self._calendar_popout_wl_sig = None
        if self.panel is not None:
            for jattr in ("_resize_job", "_anim_job"):
                job = getattr(self.panel, jattr, None)
                if job is not None:
                    try:
                        self.panel.after_cancel(job)
                    except tk.TclError:
                        pass
                    setattr(self.panel, jattr, None)
            wb_id = getattr(self.panel, "_wheel_bind_id", None)
            if wb_id:
                try:
                    self.root.unbind("<MouseWheel>", wb_id)
                except tk.TclError:
                    pass
                self.panel._wheel_bind_id = None
            for tip_fn in ("_hide_restart_tip", "_hide_hide_tip"):
                fn = getattr(self.panel, tip_fn, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass

    # ---- view stack -------------------------------------------------------------------------------
    def _prune_dead_views(self) -> None:
        alive: list[dict] = []
        for entry in self._view_stack:
            fr = entry.get("frame")
            try:
                if fr is not None and fr.winfo_exists():
                    alive.append(entry)
                    continue
            except tk.TclError:
                pass
            cleanup_fn = entry.get("cleanup_fn")
            if callable(cleanup_fn):
                try:
                    cleanup_fn()
                except Exception:
                    pass
        self._view_stack = alive

    def _top_view(self) -> Optional[dict]:
        self._prune_dead_views()
        return self._view_stack[-1] if self._view_stack else None

    def _has_view(self, kind: str) -> bool:
        self._prune_dead_views()
        return any(v["kind"] == kind for v in self._view_stack)

    def _find_view(self, kind: str) -> Optional[dict]:
        self._prune_dead_views()
        for v in reversed(self._view_stack):
            if v["kind"] == kind:
                return v
        return None

    def _restore_canvas(self, *, hide_after: bool = False) -> None:
        if not self._root_exists():
            return
        self.root.configure(bg=self.bg)
        self.canvas.pack()
        if not hide_after:
            self.layer.set_interactive(False)
            self.render()

    def _fit_panel(
        self,
        frame: tk.Widget,
        *,
        min_w: int = 440,
        min_h: int = 160,
        max_w_ratio: float = 0.92,
        max_h_ratio: float = 0.88,
        pad_w: int = 8,
        pad_h: int = 8,
        cap_h: int | None = None,
    ) -> None:
        if not self._root_exists() or frame is None:
            return
        try:
            if not frame.winfo_exists():
                return
            top = self._top_view()
            if top is not None and top["frame"] is not frame:
                return
            wl, wt, wr, wb = self._widget_work_area()
            max_w = max(360, int((wr - wl) * max_w_ratio))
            max_h = max(240, int((wb - wt) * max_h_ratio))
            if cap_h is not None:
                max_h = min(max_h, int(cap_h))
            sync_fn = getattr(frame, "sync_scroll_viewport", None)
            if callable(sync_fn):
                sync_fn(max(120, max_h - 140))
            self.root.update_idletasks()
            pref_fn = getattr(frame, "preferred_size", None)
            if callable(pref_fn):
                try:
                    req_w, req_h = pref_fn()
                except Exception:
                    req_w = int(frame.winfo_reqwidth() or min_w)
                    req_h = int(frame.winfo_reqheight() or min_h)
            else:
                req_w = int(frame.winfo_reqwidth() or min_w)
                req_h = int(frame.winfo_reqheight() or min_h)
            if callable(sync_fn) and req_h + pad_h > max_h:
                chrome = max(140, 140 + (req_h + pad_h - max_h))
                sync_fn(max(100, max_h - chrome))
                self.root.update_idletasks()
                req_w = int(frame.winfo_reqwidth() or min_w)
                req_h = int(frame.winfo_reqheight() or min_h)
            w = min(max_w, max(min(min_w, max_w), int(req_w) + pad_w))
            h = min(max_h, max(min(min_h, max_h), int(req_h) + pad_h))
            self.layer.fit(w, h)
        except tk.TclError:
            pass

    def _push_view(
        self,
        kind: str,
        frame: tk.Widget,
        *,
        fit_fn: Callable | None = None,
        cleanup_fn: Callable | None = None,
        escape_fn: Optional[Callable[[], bool]] = None,
        wheel_fn: Optional[Callable] = None,
        on_resume_fn: Optional[Callable] = None,
        auto_focus: bool = True,
    ) -> dict:
        self._prune_dead_views()
        if not self._view_stack:
            self.hide_tooltip()
            self._hide_row_popover()
            self._close_main_filter()
            self.layer.set_interactive(True)
            self.canvas.pack_forget()
            self.root.configure(bg=BG)
        else:
            prev = self._view_stack[-1]
            try:
                prev["frame"].pack_forget()
            except tk.TclError:
                pass
        entry = {
            "kind": kind,
            "frame": frame,
            "fit_fn": fit_fn,
            "cleanup_fn": cleanup_fn,
            "escape_fn": escape_fn,
            "wheel_fn": wheel_fn,
            "on_resume_fn": on_resume_fn,
        }
        self._view_stack.append(entry)
        frame.pack(fill="both", expand=True)
        if callable(fit_fn):
            fit_fn()
        if auto_focus:
            try:
                cur_focus = self.root.focus_get()
                in_frame = False
                w = cur_focus
                while w is not None:
                    if w is frame:
                        in_frame = True
                        break
                    w = getattr(w, "master", None)
                if not in_frame:
                    frame.focus_set()
            except tk.TclError:
                pass
        return entry

    def _finish_pop(self, entry: dict, *, was_top: bool, hide_after: bool, resume: bool) -> None:
        cleanup_fn = entry.get("cleanup_fn")
        if callable(cleanup_fn):
            try:
                cleanup_fn()
            except Exception:
                pass
        fr = entry.get("frame")
        if fr is not None:
            try:
                if fr.winfo_exists():
                    fr.destroy()
            except tk.TclError:
                pass
        if not resume:
            return
        self._prune_dead_views()
        if not was_top and self._view_stack:
            return
        if self._view_stack:
            nxt = self._view_stack[-1]
            try:
                if nxt["frame"].winfo_exists():
                    nxt["frame"].pack(fill="both", expand=True)
                    if callable(nxt.get("on_resume_fn")):
                        nxt["on_resume_fn"]()
                    if callable(nxt.get("fit_fn")):
                        nxt["fit_fn"]()
            except tk.TclError:
                pass
        elif not hide_after and not self.moving:
            self._restore_canvas(hide_after=False)
        elif hide_after and not self.moving and self._root_exists():
            self.root.configure(bg=self.bg)
            self.canvas.pack()

    def _pop_view(self, kind: str | None = None, *, hide_after: bool = False, resume: bool = True) -> Optional[dict]:
        if not self._view_stack:
            return None
        idx = None
        if kind is None:
            idx = len(self._view_stack) - 1
        else:
            for i in range(len(self._view_stack) - 1, -1, -1):
                if self._view_stack[i]["kind"] == kind:
                    idx = i
                    break
        if idx is None:
            return None
        was_top = (idx == len(self._view_stack) - 1)
        entry = self._view_stack.pop(idx)
        self._finish_pop(entry, was_top=was_top, hide_after=hide_after, resume=resume)
        return entry

    def _pop_view_by_frame(self, frame: tk.Widget, *, hide_after: bool = False, resume: bool = True) -> bool:
        for i in range(len(self._view_stack) - 1, -1, -1):
            if self._view_stack[i]["frame"] is frame:
                was_top = (i == len(self._view_stack) - 1)
                entry = self._view_stack.pop(i)
                self._finish_pop(entry, was_top=was_top, hide_after=hide_after, resume=resume)
                return True
        return False

    def _close_floating_edit_dialogs(self) -> None:
        for w in list(self.root.winfo_children()):
            if isinstance(w, _EDIT_DIALOG_TYPES):
                try:
                    close_fn = getattr(w, "_close", None)
                    if callable(close_fn):
                        close_fn()
                    else:
                        w.destroy()
                except tk.TclError:
                    pass

    def _drain_above_edit(self, *, resume: bool = True) -> bool:
        """Pop any views stacked above 'edit' (top-to-bottom), optionally resuming EditPanel."""
        self._prune_dead_views()
        edit_idx = None
        for i in range(len(self._view_stack) - 1, -1, -1):
            if self._view_stack[i]["kind"] == "edit":
                edit_idx = i
                break
        if edit_idx is None:
            return False
        if len(self._view_stack) - 1 > edit_idx:
            while len(self._view_stack) - 1 > edit_idx:
                entry = self._view_stack.pop()
                self._finish_pop(entry, was_top=True, hide_after=True, resume=False)
        if resume and self._view_stack:
            nxt = self._view_stack[-1]
            try:
                if nxt["frame"].winfo_exists():
                    nxt["frame"].pack(fill="both", expand=True)
                    if callable(nxt.get("on_resume_fn")):
                        nxt["on_resume_fn"]()
                    if callable(nxt.get("fit_fn")):
                        nxt["fit_fn"]()
            except tk.TclError:
                pass
        return True

    def _pop_all_views(self, *, hide_after: bool = False) -> None:
        self._close_floating_edit_dialogs()
        while self._view_stack:
            entry = self._view_stack.pop()
            self._finish_pop(entry, was_top=True, hide_after=True, resume=False)
        if self._idle_job is not None and not self.moving:
            try:
                self.root.after_cancel(self._idle_job)
            except tk.TclError:
                pass
            self._idle_job = None
        if not hide_after and not self.moving:
            self._restore_canvas(hide_after=False)
        elif hide_after and not self.moving and self._root_exists():
            self.root.configure(bg=self.bg)
            self.canvas.pack()

    def _on_root_wheel(self, e) -> None:
        top = self._top_view()
        if top is None or top["kind"] == "edit":
            return
        try:
            if e.widget.winfo_toplevel() is not self.root:
                return
        except (tk.TclError, AttributeError, KeyError):
            return
        self._touch()
        wfn = top.get("wheel_fn")
        if callable(wfn):
            wfn(e)

    def _edit_escape(self) -> bool:
        if self.panel is not None and getattr(self.panel, "_reordering", False):
            self.panel.cancel_reorder_drag()
            return True
        self.exit_edit()
        return True

    # ---- normal view -------------------------------------------------------------------------------
    @property
    def editing(self) -> bool:
        return self.panel is not None and self._has_view("edit")

    @property
    def in_calendar(self) -> bool:
        return self.calendar_panel is not None and self._has_view("calendar")

    @property
    def calendar_popout_open(self) -> bool:
        if self.calendar_popout is not None:
            try:
                if self.calendar_popout.winfo_exists():
                    return True
            except tk.TclError:
                pass
            self.calendar_popout = None
        return False

    def _calendar_badge_info(self, now=None) -> dict:
        fn = getattr(self.ctrl, "calendar_badge_info", None)
        if callable(fn):
            try:
                info = fn(self.now_fn() if now is None else now)
                if isinstance(info, dict):
                    return {
                        "urgent": bool(info.get("urgent", False)),
                        "tooltip": str(info.get("tooltip") or "2-Week Earnings & IPO Calendar"),
                    }
            except Exception:
                pass
        return {"urgent": False, "tooltip": "2-Week Earnings & IPO Calendar"}

    def _earnings_summary(self, symbol: str, now=None) -> str:
        fn = getattr(self.ctrl, "next_earnings_summary", None)
        if callable(fn):
            try:
                return str(fn(symbol, self.now_fn() if now is None else now) or "")
            except Exception:
                pass
        return ""

    @property
    def peeking(self) -> bool:
        return bool(getattr(self.layer, "peeking", False))

    def _on_peek_change(self, on: bool) -> None:
        if on:
            if self.hidden and not self.editing:
                self.render()
        else:
            self.hide_tooltip()
            self._hide_row_popover()
            self._close_main_filter()
            if self.hidden and self._pulse_job is not None:
                try:
                    self.root.after_cancel(self._pulse_job)
                except tk.TclError:
                    pass
                self._pulse_job = None

    def flashing(self) -> set:
        now = time.monotonic()
        self._flash = {k: v for k, v in self._flash.items() if v > now}
        return set(self._flash)

    def flash(self, symbol: str, ms: int = 2000):
        if self._cleaned_up or not self._root_exists():
            return
        self._flash[symbol] = time.monotonic() + ms / 1000
        self.refresh(force=False)
        self._refresh_mini()
        holder: list[str] = []
        job = self.root.after(ms + 60, lambda: self._on_flash_end(holder))
        holder.append(job)
        self._flash_jobs.add(job)

    def _on_flash_end(self, holder=None):
        if holder:
            self._flash_jobs.discard(holder[0])
        if self._cleaned_up or not self._root_exists():
            return
        self.refresh(force=False)
        self._refresh_mini()

    def _tick_flash_enabled(self) -> bool:
        fn = getattr(self.ctrl, "get_tick_flash_enabled", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return True
        return True

    def _active_tick_flashes(self, now_m: float | None = None) -> dict[str, str]:
        now_val = time.monotonic() if now_m is None else now_m
        self._tick_flash = {sym: (d, exp) for sym, (d, exp) in self._tick_flash.items() if exp > now_val}
        return {sym: d for sym, (d, _exp) in self._tick_flash.items()}

    def _schedule_tick_flash_clear(self) -> None:
        if self._tick_flash_job is not None:
            try:
                self.root.after_cancel(self._tick_flash_job)
            except tk.TclError:
                pass
            self._tick_flash_job = None
        if not self._tick_flash or self._cleaned_up or not self._root_exists():
            return
        now_m = time.monotonic()
        soonest = min(exp for _d, exp in self._tick_flash.values())
        delay_ms = max(25, int((soonest - now_m) * 1000) + 25)
        try:
            self._tick_flash_job = self.root.after(delay_ms, self._on_tick_flash_expire)
        except tk.TclError:
            self._tick_flash_job = None

    def _on_tick_flash_expire(self) -> None:
        self._tick_flash_job = None
        if self._cleaned_up or not self._root_exists():
            return
        self._active_tick_flashes()
        if self._tick_flash:
            self._schedule_tick_flash_clear()
        if not self.editing and not self.moving and not self._view_stack and (not self.hidden or self.peeking):
            self.refresh(force=True)

    def _update_tick_flashes(self, rows, active_sess: str) -> None:
        if active_sess != "REGULAR":
            self._tick_flash.clear()
            self._last_live_prices.clear()
            if self._tick_flash_job is not None:
                try:
                    self.root.after_cancel(self._tick_flash_job)
                except tk.TclError:
                    pass
                self._tick_flash_job = None
            return
        enabled = self._tick_flash_enabled()
        now_m = time.monotonic()
        live_syms = set()
        for r in rows:
            live_syms.add(r.symbol)
            p = getattr(r, "live_price", None)
            if p is not None and p > 0:
                prev = self._last_live_prices.get(r.symbol)
                self._last_live_prices[r.symbol] = p
                if prev is not None and enabled and p != prev and r.color != "amber":
                    self._tick_flash[r.symbol] = (
                        "up" if p > prev else "down",
                        now_m + TICK_FLASH_MS / 1000.0,
                    )
        for sym in list(self._last_live_prices):
            if sym not in live_syms:
                self._last_live_prices.pop(sym, None)
                self._tick_flash.pop(sym, None)
        if not enabled:
            self._tick_flash.clear()
        self._schedule_tick_flash_clear()

    def _main_filter_state(self) -> dict:
        fn = getattr(self.ctrl, "get_main_filter_state", None)
        if callable(fn):
            try:
                st = fn()
                if isinstance(st, dict):
                    return {
                        "category_filter": str(st.get("category_filter", "ALL")).upper(),
                        "selected_symbols": list(st.get("selected_symbols") or []),
                        "empty_by_deletion": bool(st.get("empty_by_deletion", False)),
                    }
            except Exception:
                pass
        return {"category_filter": "ALL", "selected_symbols": [], "empty_by_deletion": False}

    def _set_main_filter_state(self, patch: dict) -> None:
        fn = getattr(self.ctrl, "set_main_filter_state", None)
        if callable(fn):
            try:
                fn(patch)
            except Exception:
                pass

    def _main_filter_active(self, st: dict | None = None) -> bool:
        data = st if st is not None else self._main_filter_state()
        return bool(
            str(data.get("category_filter", "ALL")).upper() != "ALL"
            or data.get("selected_symbols")
            or self._filter_empty_by_deletion
            or bool(data.get("empty_by_deletion", False))
        )

    @staticmethod
    def _main_filter_tooltip(is_active: bool, shown: int, total: int) -> str:
        if is_active:
            return f"Filtered: {shown} of {total} stocks shown (click to edit)"
        return "Filter stocks (showing all)"

    def _filtered_main_rows(self, all_rows: list) -> list:
        st = self._main_filter_state()
        sel = list(st.get("selected_symbols") or [])
        cat = str(st.get("category_filter", "ALL")).upper()
        known = {r.symbol for r in all_rows}
        if sel:
            self._filter_empty_by_deletion = False
            if all_rows:
                pruned = [s for s in sel if s in known]
                if pruned != sel:
                    # Intentional: keep Main HUD blank instead of exposing hidden stocks when
                    # the sole selected symbol is deleted; persists across restarts via state.json
                    # until Clear/edit resets the filter.
                    empty_by_del = bool(not pruned and any(s in self._filter_prev_known_symbols for s in sel))
                    self._filter_empty_by_deletion = empty_by_del
                    self._set_main_filter_state({"selected_symbols": pruned, "empty_by_deletion": empty_by_del})
                    sel = pruned
        elif callable(getattr(self.ctrl, "get_main_filter_state", None)):
            self._filter_empty_by_deletion = bool(st.get("empty_by_deletion", False))
        if all_rows:
            self._filter_prev_known_symbols = known
        rows = list(all_rows)
        if sel:
            sel_set = set(sel)
            rows = [r for r in rows if r.symbol in sel_set]
        elif self._filter_empty_by_deletion:
            rows = []
        if cat != "ALL":
            rows = [r for r in rows if (r.category or "").upper() == cat]
        return rows

    def _filter_rows_for_dialog(self) -> list[dict]:
        return [{"symbol": s.symbol, "category": s.category} for s in self.ctrl.wl.symbols]

    def _sync_filter_dialog(self) -> None:
        dlg = getattr(self, "_filter_dlg", None)
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    dlg.sync_rows(self._filter_rows_for_dialog())
                    return
            except tk.TclError:
                pass
            self._filter_dlg = None

    def _close_main_filter(self) -> None:
        dlg = getattr(self, "_filter_dlg", None)
        self._filter_dlg = None
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except tk.TclError:
                pass

    def open_main_filter(self) -> None:
        if self.moving or self.editing or self.hidden:
            return
        self.hide_tooltip()
        self._hide_row_popover()
        dlg = getattr(self, "_filter_dlg", None)
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    dlg.lift()
                    dlg.focus_force()
                    return
            except tk.TclError:
                pass
            self._filter_dlg = None

        def _apply(**kw):
            self._filter_empty_by_deletion = False
            kw["empty_by_deletion"] = False
            self._set_main_filter_state(kw)
            self.refresh(force=True)

        alpha = min(0.96, max(0.85, float(self.look.get("opacity", 0.92))))
        self._filter_dlg = StockFilterDialog(
            self.root,
            self._main_filter_state(),
            self._filter_rows_for_dialog,
            on_apply=_apply,
            title="Main Widget Filter",
            align="top",
            alpha=alpha,
        )

    def toggle_main_filter(self) -> None:
        dlg = getattr(self, "_filter_dlg", None)
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    self._close_main_filter()
                    return
            except tk.TclError:
                pass
            self._filter_dlg = None
        self.open_main_filter()

    def _render_signature(self, strip, hv, rows, warns, flashing, unacked_n: int, mini_open: bool,
                          tick_flashes: dict[str, str] | None = None,
                          filter_meta: tuple[bool, int, int] | None = None) -> tuple:
        tfs = tick_flashes if tick_flashes is not None else {}
        return (
            strip.session_icon,
            strip.heartbeat_color,
            strip.heartbeat_dim,
            strip.last_heartbeat_at,
            tuple((p.kind, p.glyph, p.color, p.badge) for p in strip.problems),
            strip.overflow_count,
            getattr(strip, "session", "REGULAR"),
            hv.muted,
            tuple(
                (
                    r.symbol,
                    getattr(r, "ph_price_text", "—"),
                    getattr(r, "rh_price_text", "—"),
                    getattr(r, "ah_price_text", "—"),
                    r.arrow,
                    r.change_text,
                    r.category,
                    r.warning,
                    r.alerts,
                    r.color,
                )
                for r in rows
            ),
            tuple(warns),
            frozenset(flashing),
            tuple(sorted(tfs.items())),
            unacked_n,
            mini_open,
            filter_meta,
            self.transparent,
            self.moving,
        )

    def _sync_tooltips(self, strip, hv, unacked_n: int, mini_open: bool,
                       filter_meta: tuple[bool, int, int] = (False, 0, 0),
                       cal_tooltip: str = "2-Week Earnings & IPO Calendar") -> None:
        self.tooltips["status_sun_moon"] = strip.session_tooltip
        self.tooltips["status_heartbeat"] = strip.heartbeat_tooltip
        self.tooltips["status_clocks"] = f"{strip.session_tooltip} · {strip.heartbeat_tooltip}"
        for idx, prob in enumerate(strip.problems):
            if prob.tooltip:
                self.tooltips[f"status_problem_{idx}"] = prob.tooltip
        if strip.overflow_count > 0:
            self.tooltips["status_problem_overflow"] = strip.overflow_tooltip or f"{strip.overflow_count} more problem(s)"
        if hv.muted:
            self.tooltips["status_muted"] = "Alerts muted"
        self.tooltips["status_calendar_btn"] = cal_tooltip or "2-Week Earnings & IPO Calendar"
        f_active, shown_n, total_n = filter_meta
        self.tooltips["status_main_filter"] = self._main_filter_tooltip(f_active, shown_n, total_n)
        self.tooltips["status_inbox_badge"] = (
            f"Alerts Inbox: {unacked_n} unacknowledged" if unacked_n > 0 else "Alerts Inbox (all caught up)"
        )
        self.tooltips["status_mini_tracker"] = "Disable Mini Tracker" if mini_open else "Enable Mini Tracker"
        self.tooltips["status_settings_gear"] = "Settings / Edit Mode (Alt+Shift+W)"

    def _update_clock_in_place(self, clock_str: str) -> bool:
        if clock_str == self._clock_str:
            return True
        if not self.canvas.find_withtag("status_clocks"):
            return False
        if self.f.measure(clock_str) > self._clock_slot_w:
            return False
        try:
            self.canvas.itemconfig("status_clocks", text=clock_str)
            self._clock_str = clock_str
            return True
        except tk.TclError:
            return False

    def refresh(self, force: bool = False):
        if self._cleaned_up or not self._root_exists():
            return
        if self._dragging:
            self._pending_move_refresh = True
            return
        if self.hidden and not self.peeking:
            return
        if self.editing:
            self.panel.refresh()
        elif self.in_calendar:
            try:
                if self.calendar_panel.winfo_exists():
                    cur_sig = self._calendar_sync_sig()
                    if force or cur_sig != self._calendar_panel_sig:
                        self._calendar_panel_sig = cur_sig
                        self.calendar_panel.refresh()
                else:
                    self.calendar_panel = None
                    self._calendar_panel_sig = None
            except tk.TclError:
                self.calendar_panel = None
                self._calendar_panel_sig = None
        elif self._view_stack:
            pass
        else:
            if not force:
                now = self.now_fn()
                strip = self.ctrl.status_strip(now)
                hv = self.ctrl.header(now)
                all_rows = self.ctrl.row_views(now)
                rows = self._filtered_main_rows(all_rows)
                filter_meta = (self._main_filter_active(), len(rows), len(all_rows))
                cal_info = self._calendar_badge_info(now)
                warns = self.ctrl.all_warnings()
                flashing = self.flashing()
                unacked_n = self._unacked_count()
                mini_open = self.mini_open
                sig = self._render_signature(
                    strip, hv, rows, warns, flashing, unacked_n, mini_open,
                    self._active_tick_flashes(), filter_meta,
                )
                clock_str = f"{hv.ist}  |  {hv.ny}"
                if sig == self._last_render_sig:
                    raw_sess = getattr(strip, "session", "REGULAR")
                    active_sess = getattr(raw_sess, "name", getattr(raw_sess, "value", raw_sess))
                    if active_sess == "OPEN":
                        active_sess = "REGULAR"
                    range_lbl = "PH Range" if active_sess == "PRE" else "Day Range"
                    for r in rows:
                        self._row_range_data[r.symbol] = (
                            getattr(r, "live_price", None),
                            getattr(r, "day_low", None),
                            getattr(r, "day_high", None),
                            getattr(r, "company_name", "") or r.nickname,
                            range_lbl,
                        )
                    if self._row_popover.is_open:
                        psym = self._row_popover.symbol
                        if psym in self._row_range_data:
                            p, lo, hi, cname, rlbl = self._row_range_data[psym]
                            self._row_popover.update_if_visible(
                                psym, p, lo, hi, company_name=cname, range_label=rlbl,
                                earnings_text=self._earnings_summary(psym, now),
                            )
                        else:
                            self._hide_row_popover()
                    self._sync_filter_dialog()
                    if self._update_clock_in_place(clock_str) or self._pulse_job is not None:
                        self._sync_tooltips(strip, hv, unacked_n, mini_open, filter_meta, cal_info["tooltip"])
                        if not self.hidden:
                            self._refresh_mini()
                            self._refresh_inbox_prices()
                        return
            self.render()
            self._sync_filter_dialog()
        if not self.hidden:
            self._refresh_mini()
            self._refresh_inbox_prices()
        self._refresh_calendar_popout()

    def _t(self, x, y, text, fill, font, anchor="nw", width=None, tags=()):
        c, lk = self.canvas, self.look
        kw = {"width": width} if width else {}
        if tags:
            kw["tags"] = tags
        if lk["shadow_color"] and lk["shadow_offset"]:
            o = lk["shadow_offset"]
            c.create_text(x + o, y + o, text=text, fill=lk["shadow_color"], font=font, anchor=anchor, **kw)
        return c.create_text(x, y, text=text, fill=fill, font=font, anchor=anchor, **kw)

    # ---- hover tooltips & static tag bindings -----------------------------------------------------
    def _bind_static_tags(self) -> None:
        c = self.canvas
        for tag in _STATIC_TOOLTIP_TAGS:
            c.tag_bind(tag, "<Enter>", lambda e, t=tag: self.show_tooltip(t, e))
            c.tag_bind(tag, "<Leave>", lambda _e, t=tag: self.hide_tooltip(t))
            self._bound_tooltip_tags.add(tag)

        c.tag_bind("status_calendar_btn", "<Enter>", self._on_calendar_enter)
        c.tag_bind("status_calendar_btn", "<Leave>", self._on_calendar_leave)
        c.tag_bind("status_calendar_btn", "<ButtonPress-1>", self._on_calendar_press)
        c.tag_bind("status_calendar_btn", "<ButtonRelease-1>", self._on_calendar_release)
        self._bound_tooltip_tags.add("status_calendar_btn")

        c.tag_bind("status_main_filter", "<Enter>", self._on_filter_enter)
        c.tag_bind("status_main_filter", "<Leave>", self._on_filter_leave)
        c.tag_bind("status_main_filter", "<ButtonPress-1>", self._on_filter_press)
        c.tag_bind("status_main_filter", "<ButtonRelease-1>", self._on_filter_release)
        self._bound_tooltip_tags.add("status_main_filter")

        c.tag_bind("status_inbox_badge", "<Enter>", self._on_inbox_enter)
        c.tag_bind("status_inbox_badge", "<Leave>", self._on_inbox_leave)
        c.tag_bind("status_inbox_badge", "<ButtonPress-1>", self._on_inbox_press)
        c.tag_bind("status_inbox_badge", "<ButtonRelease-1>", self._on_inbox_release)
        self._bound_tooltip_tags.add("status_inbox_badge")

        c.tag_bind("status_mini_tracker", "<Enter>", self._on_mini_enter)
        c.tag_bind("status_mini_tracker", "<Leave>", self._on_mini_leave)
        c.tag_bind("status_mini_tracker", "<Button-1>", self.on_mini_toggle_click)
        self._bound_tooltip_tags.add("status_mini_tracker")

        c.tag_bind("status_settings_gear", "<Enter>", self._on_gear_enter)
        c.tag_bind("status_settings_gear", "<Leave>", self._on_gear_leave)
        c.tag_bind("status_settings_gear", "<ButtonPress-1>", self._on_gear_press)
        c.tag_bind("status_settings_gear", "<ButtonRelease-1>", self._on_gear_release)
        self._bound_tooltip_tags.add("status_settings_gear")

        c.bind("<ButtonPress-1>", self._on_canvas_left_press, add="+")
        c.bind("<ButtonPress-1>", self._on_move_drag_start, add="+")
        c.bind("<B1-Motion>", self._on_move_drag_move, add="+")
        c.bind("<ButtonRelease-1>", self._on_move_drag_end, add="+")
        c.bind("<Double-Button-1>", self._on_canvas_double_click, add="+")
        c.bind("<Button-3>", self._on_canvas_right_click, add="+")

    def _bind_tooltip(self, tag: str, text: str) -> None:
        if not text:
            return
        self.tooltips[tag] = text
        if tag not in self._bound_tooltip_tags:
            self.canvas.tag_bind(tag, "<Enter>", lambda e, t=tag: self.show_tooltip(t, e))
            self.canvas.tag_bind(tag, "<Leave>", lambda _e, t=tag: self.hide_tooltip(t))
            self._bound_tooltip_tags.add(tag)

    def _primary_work_area(self) -> tuple[int, int, int, int]:
        try:
            from desktop_layer import work_area
            return work_area()
        except Exception:
            return 0, 0, max(1, self.root.winfo_screenwidth()), max(1, self.root.winfo_screenheight())

    def _widget_work_area(self) -> tuple[int, int, int, int]:
        target_fn = getattr(self.layer, "target_work_area", None)
        if callable(target_fn):
            try:
                wl, wt, wr, wb = target_fn()
                if wr > wl and wb > wt:
                    return wl, wt, wr, wb
            except Exception:
                pass
        size_fn = getattr(self.layer, "work_area_size", None)
        if callable(size_fn):
            try:
                w, h = size_fn()
                if w > 0 and h > 0:
                    return 0, 0, int(w), int(h)
            except Exception:
                pass
        return self._primary_work_area()

    def _tooltip_work_area(self, x: int, y: int) -> tuple[int, int, int, int]:
        if work_area_for_point is not None:
            try:
                wl, wt, wr, wb = work_area_for_point(int(x), int(y))
                if wr > wl and wb > wt:
                    return wl, wt, wr, wb
            except Exception:
                pass
        target_fn = getattr(self.layer, "target_work_area", None)
        if callable(target_fn):
            try:
                wl, wt, wr, wb = target_fn()
                if wr > wl and wb > wt:
                    return wl, wt, wr, wb
            except Exception:
                pass
        return self._primary_work_area()

    def show_tooltip(self, tag: str, event=None) -> str:
        """Display a crisp single-line tooltip for `tag`. Returns the tooltip text."""
        if self.moving:
            return ""
        text = self.tooltips.get(tag, "")
        if not text:
            return ""
        self._active_tooltip_tag = tag
        try:
            if self._tip_win is None or not self._tip_win.winfo_exists():
                self._tip_win = tk.Toplevel(self.root, bg="#111827", bd=1, relief="solid")
                self._tip_win.overrideredirect(True)
                try:
                    self._tip_win.attributes("-topmost", True)
                except tk.TclError:
                    pass
                self._tip_lbl = tk.Label(
                    self._tip_win, text=text, bg="#111827", fg="#F9FAFB",
                    font=self.fs, padx=6, pady=2, justify="left"
                )
                self._tip_lbl.pack()
            else:
                self._tip_lbl.config(text=text)
            if event is not None and hasattr(event, "x_root") and hasattr(event, "y_root"):
                px, py = int(event.x_root), int(event.y_root)
                x = px + 10
                y = py + 16
            else:
                bbox = self.canvas.bbox(tag) or (0, 0, 0, 0)
                px = self.canvas.winfo_rootx() + bbox[0]
                py = self.canvas.winfo_rooty() + bbox[3] + 4
                x, y = px, py
            self._tip_win.update_idletasks()
            tw = self._tip_win.winfo_reqwidth()
            th = self._tip_win.winfo_reqheight()
            l, t, r, b = self._tooltip_work_area(px, py)
            x = max(l, min(x, r - tw))
            y = max(t, min(y, b - th))
            self._tip_win.geometry(f"+{x}+{y}")
            self._tip_win.deiconify()
        except tk.TclError:
            pass
        return text

    def hide_tooltip(self, tag: str | None = None) -> None:
        if tag is not None and self._active_tooltip_tag not in (None, tag):
            return
        self._active_tooltip_tag = None
        if self._tip_win is not None:
            try:
                self._tip_win.withdraw()
            except tk.TclError:
                pass

    def pulse_heartbeat(self):
        """Manually trigger the pulse animation (useful for testing or demo)."""
        self._trigger_heartbeat_pulse(force=True)

    def _trigger_heartbeat_pulse(self, *, force: bool = False) -> None:
        """Trigger an expanding sonar ripple and organic core bloom on fetch."""
        if not force:
            now_m = time.monotonic()
            if self._last_pulse_mono and (now_m - self._last_pulse_mono) < HEARTBEAT_MIN_PULSE_GAP_S:
                return
        if self._pulse_job is not None:
            try:
                self.root.after_cancel(self._pulse_job)
            except tk.TclError:
                pass
            self._pulse_job = None

        if self.editing or self._hb_core_id is None:
            return
        self._last_pulse_mono = time.monotonic()

        cx, cy = self._hb_center
        base_r = self._hb_base_r
        col = self._hb_color
        dim = self._hb_dim

        # Animation frames: (core_radius_boost, core_color, ring_radius, ring_outline_color, ring_width)
        if dim:
            frames = [
                (1.8, "#22C55E", base_r + 2.0, "#1E5631", 2),
                (1.4, "#1E5631", base_r + 4.5, "#166534", 1.5),
                (0.8, "#1E5631", base_r + 7.0, "#14532D", 1.0),
                (0.4, "#1E5631", base_r + 9.5, "#052E16", 1.0),
                (0.0, DIM_DOT_COLORS.get(col, DIM), 0.0, "", 0),
            ]
        elif col == "red":
            frames = [
                (3.2, "#FECACA", base_r + 2.0, "#F87171", 2.5),
                (2.6, "#F87171", base_r + 4.5, "#EF4444", 2.0),
                (2.0, "#EF4444", base_r + 7.5, "#DC2626", 2.0),
                (1.4, "#DC2626", base_r + 10.5, "#B91C1C", 1.5),
                (0.8, "#DC2626", base_r + 13.5, "#991B1B", 1.5),
                (0.4, "#DC2626", base_r + 16.0, "#7F1D1D", 1.0),
                (0.1, "#DC2626", base_r + 18.0, "#450A0A", 1.0),
                (0.0, RED, 0.0, "", 0),
            ]
        elif col == "amber":
            frames = [
                (3.2, "#FEF3C7", base_r + 2.0, "#FBBF24", 2.5),
                (2.6, "#FBBF24", base_r + 4.5, "#F59E0B", 2.0),
                (2.0, "#F59E0B", base_r + 7.5, "#D97706", 2.0),
                (1.4, "#D97706", base_r + 10.5, "#B45309", 1.5),
                (0.8, "#D97706", base_r + 13.5, "#92400E", 1.5),
                (0.4, "#D97706", base_r + 16.0, "#78350F", 1.0),
                (0.1, "#D97706", base_r + 18.0, "#451A03", 1.0),
                (0.0, AMBER, 0.0, "", 0),
            ]
        else:  # vivid emerald green live heartbeat
            frames = [
                (3.2, "#DCFCE7", base_r + 2.5, "#86EFAC", 2.5),
                (2.6, "#86EFAC", base_r + 5.0, "#4ADE80", 2.0),
                (2.0, "#4ADE80", base_r + 8.0, "#22C55E", 2.0),
                (1.4, "#22C55E", base_r + 11.0, "#16A34A", 1.5),
                (0.8, "#22C55E", base_r + 14.0, "#15803D", 1.5),
                (0.4, "#22C55E", base_r + 16.5, "#166534", 1.0),
                (0.1, "#22C55E", base_r + 18.5, "#14532D", 1.0),
                (0.0, GREEN, 0.0, "", 0),
            ]

        def step(idx: int):
            if idx >= len(frames) or self.editing:
                self._pulse_job = None
                return
            boost, c_col, r_rad, r_col, r_w = frames[idx]
            try:
                if self._hb_core_id and self.canvas.winfo_exists():
                    cr = base_r + boost
                    self.canvas.coords(self._hb_core_id, cx - cr, cy - cr, cx + cr, cy + cr)
                    self.canvas.itemconfig(self._hb_core_id, fill=c_col)
                    if r_rad > 0 and r_col:
                        self.canvas.coords(self._hb_ring_id, cx - r_rad, cy - r_rad, cx + r_rad, cy + r_rad)
                        self.canvas.itemconfig(self._hb_ring_id, outline=r_col, width=r_w)
                    else:
                        self.canvas.itemconfig(self._hb_ring_id, outline="", width=0)

                self._pulse_job = self.root.after(35, lambda: step(idx + 1))
            except tk.TclError:
                self._pulse_job = None

        step(0)

    def render(self) -> tuple:
        """Draw the corner status strip and stock rows, then fit the window. Returns (width, height)."""
        if self._view_stack or self.editing or self.in_calendar or (self.hidden and not self.peeking):
            return (0, 0)
        now = self.now_fn()
        c, lk, f, fb = self.canvas, self.look, self.f, self.fb
        strip = self.ctrl.status_strip(now)
        hv = self.ctrl.header(now)
        all_rows = self.ctrl.row_views(now)
        rows = self._filtered_main_rows(all_rows)
        filter_active = self._main_filter_active()
        shown_n, total_n = len(rows), len(all_rows)
        filter_meta = (filter_active, shown_n, total_n)
        warns = self.ctrl.all_warnings()

        # Cancel any in-flight pulse before clearing canvas
        if self._pulse_job is not None:
            try:
                self.root.after_cancel(self._pulse_job)
            except tk.TclError:
                pass
            self._pulse_job = None

        new_fetch = (strip.last_heartbeat_at is not None and strip.last_heartbeat_at != self._last_seen_heartbeat)
        if new_fetch:
            self._last_seen_heartbeat = strip.last_heartbeat_at

        c.delete("all")
        self.tooltips.clear()
        self._row_hitboxes.clear()
        self._row_range_data.clear()
        self._filter_items = None
        self._calendar_items = None
        self._inbox_items = None
        self._gear_items = None
        pad, gap = lk["padding"], 10
        text_h = f.metrics("linespace")
        lh = text_h + 2
        chip_h = text_h + 6
        row_gap = 3
        row_step = chip_h + row_gap
        card_pad = max(4, pad - 4)
        inner_pad = 7
        card_x1 = card_pad
        content_x1 = card_x1 + inner_pad
        flashing = self.flashing()
        text = lk["text_color"]

        def _card_pts(x1, y1, x2, y2):
            return [x1, y1, x2, y1, x2, y2, x1, y2]

        def wmax(font, vals):
            return max([font.measure(v) for v in vals] + [0])
        cw = [wmax(fb, [r.symbol for r in rows]),
              wmax(fb, ["PH", *(getattr(r, "ph_price_text", "—") for r in rows)]),
              wmax(fb, ["RH", *(getattr(r, "rh_price_text", "—") for r in rows)]),
              wmax(fb, ["AH", *(getattr(r, "ah_price_text", "—") for r in rows)]),
              wmax(f, [f"{r.arrow} {r.change_text}" for r in rows]),
              wmax(f, [r.category for r in rows]), wmax(f, [r.warning for r in rows]),
              wmax(f, [f"{r.alerts} alert{'s' if r.alerts != 1 else ''}" for r in rows])]
        xs, x = [], content_x1
        for i, w_ in enumerate(cw):
            xs.append(x)
            if w_ > 0 or i != 6:
                x += w_ + gap
        table_w = max(x - gap, content_x1) - content_x1
        pill_hh = max(9, (self.fs.metrics("linespace") + 4) // 2)
        hdr_y1 = card_pad
        hdr_y2 = card_pad + max(lh + 6, pill_hh * 2 + 6)
        header_mid = (hdr_y1 + hdr_y2) // 2
        header_card = None
        if not self.transparent:
            header_card = c.create_polygon(
                _card_pts(card_x1, hdr_y1, card_x1 + 120, hdr_y2),
                fill=BG2, outline="#444444", width=1, tags=("header_card",),
            )

        # ---- Corner Status Strip: [ ☀️ / 🌙 ] [ Heartbeat Dot ] [ Clocks ] [ Problems ] [ Mini ] [ ⚙ ]
        hx = content_x1

        # 1. Sun / Moon Icon
        sun_moon_tag = "status_sun_moon"
        sm_item = self._t(hx, header_mid, strip.session_icon, text, fb, anchor="w", tags=(sun_moon_tag,))
        self._bind_tooltip(sun_moon_tag, strip.session_tooltip)
        hx = c.bbox(sm_item)[2] + 10

        # 2. Heartbeat Dot & Sonar Ripple Wave
        hb_tag = "status_heartbeat"
        base_r = max(4.5, min(6.0, lh / 3.8))
        self._hb_base_r = base_r
        self._hb_color = strip.heartbeat_color
        self._hb_dim = strip.heartbeat_dim

        # Dedicated arena for expanding sonar ripple
        cx = hx + int(base_r + 6)
        cy = header_mid
        self._hb_center = (cx, cy)

        if strip.heartbeat_dim:
            core_col = DIM_DOT_COLORS.get(strip.heartbeat_color, DIM)
        else:
            core_col = {"green": GREEN, "amber": AMBER, "red": RED}.get(strip.heartbeat_color, GREY)

        # Expanding Ripple Ring (under the core dot)
        self._hb_ring_id = c.create_oval(
            cx - base_r, cy - base_r, cx + base_r, cy + base_r,
            outline="", width=0, tags=(hb_tag, "status_heartbeat_ring")
        )

        # Solid Core Dot
        self._hb_core_id = c.create_oval(
            cx - base_r, cy - base_r, cx + base_r, cy + base_r,
            fill=core_col, outline="", tags=(hb_tag,)
        )
        self._bind_tooltip(hb_tag, strip.heartbeat_tooltip)
        hx = cx + int(base_r + 10)

        # 3. Direct Clocks (IST | NY) - crisp FG text visible at a glance
        clock_str = f"{hv.ist}  |  {hv.ny}"
        clk_item = self._t(hx, header_mid, clock_str, FG, f, anchor="w", tags=("status_clocks",))
        self._bind_tooltip("status_clocks", f"{strip.session_tooltip} · {strip.heartbeat_tooltip}")
        hx = c.bbox(clk_item)[2] + 12

        # 4. Problem Icons Strip (ordered Red first, then Amber, with key badges & +N overflow)
        for idx, prob in enumerate(strip.problems):
            ptag = f"status_problem_{idx}"
            pcol = RED if prob.color == "red" else AMBER
            g_item = self._t(hx, header_mid, prob.glyph, pcol, self.fs, anchor="w", tags=(ptag,))
            hx = c.bbox(g_item)[2]
            if prob.badge:
                b_item = self._t(hx + 2, header_mid + 1, prob.badge, pcol, self.fbadge, anchor="w", tags=(ptag,))
                hx = c.bbox(b_item)[2]
            self._bind_tooltip(ptag, prob.tooltip)
            hx += 10

        if strip.overflow_count > 0:
            otag = "status_problem_overflow"
            o_item = self._t(hx, header_mid, f"+{strip.overflow_count}", AMBER, self.fbadge, anchor="w", tags=(otag,))
            self._bind_tooltip(otag, strip.overflow_tooltip or f"{strip.overflow_count} more problem(s)")
            hx = c.bbox(o_item)[2] + 10

        if hv.muted:
            mtag = "status_muted"
            m_item = self._t(hx, header_mid, "🔇", AMBER, self.fs, anchor="w", tags=(mtag,))
            self._bind_tooltip(mtag, "Alerts muted")
            hx = c.bbox(m_item)[2] + 8

        # 5. Calendar + Filter button + Inbox badge + Mini Tracker switch + Settings gear: reserve room now, draw right-aligned
        cal_info = self._calendar_badge_info(now)
        cal_gap = 6
        cal_w = max(24, self.fs.measure("📅") + 10)
        filter_gap = 6
        if filter_active:
            filter_w = max(44, 18 + self.fs.measure(f"{shown_n}/{total_n}") + 8)
        else:
            filter_w = max(22, self.fs.metrics("linespace") + 8)
        unacked_n = self._unacked_count()
        inbox_txt = f"🔔 {unacked_n}" if unacked_n > 0 else "🔔"
        inbox_w = max(22, self.fs.measure(inbox_txt) + 12)
        inbox_gap = 8
        mini_open = self.mini_open
        gear_w, gear_gap = max(16, min(28, self.fs.measure("⚙") + 4)), 5
        mini_w = self.fs.measure("Mini") + 6 + TOGGLE_W
        hx_end = hx + inbox_gap + cal_w + cal_gap + filter_w + filter_gap + inbox_w + TOGGLE_GAP + mini_w + 4 + gear_gap + gear_w

        y = hdr_y2 + 4
        strip_div_y = y
        strip_div = c.create_line(card_x1 + 2, strip_div_y, card_x1 + 3, strip_div_y, fill="#333333", width=1)
        y += 4

        # ---- Stock rows ----------------------------------------------------------------------------
        raw_sess = getattr(strip, "session", "REGULAR")
        active_sess = getattr(raw_sess, "name", getattr(raw_sess, "value", raw_sess))
        if active_sess == "OPEN":
            active_sess = "REGULAR"
        range_lbl = "PH Range" if active_sess == "PRE" else "Day Range"
        self._update_tick_flashes(rows, active_sess)
        active_tfs = self._active_tick_flashes()
        hdr_div = None
        hdr_div_y = 0
        if rows:
            lh_small = self.fs.metrics("linespace") + 2
            for col_idx, hdr_txt, sess_key in ((1, "PH", "PRE"), (2, "RH", "REGULAR"), (3, "AH", "AFTER")):
                is_active_col = (active_sess == sess_key)
                hdr_col = ACCENT if is_active_col else GREY
                hdr_item = self._t(xs[col_idx] + cw[col_idx], y, hdr_txt, hdr_col, self.fs, anchor="ne")
                if is_active_col:
                    hb = c.bbox(hdr_item)
                    if hb:
                        uy = hb[3] + 1
                        c.create_line(hb[0], uy, hb[2], uy, fill=ACCENT, width=2)
            y += lh_small + 4
            hdr_div_y = y - 1
            hdr_div = c.create_line(card_x1 + 2, hdr_div_y, card_x1 + 3, hdr_div_y, fill="#2A2A2A", width=1)
            y += 4
        wl, wt, wr, wb = self._widget_work_area()
        max_w = max(360, wr - wl)
        max_h = max(160, wb - wt)
        shadow_pad = lk["shadow_offset"] if (lk["shadow_color"] and lk["shadow_offset"]) else 0
        warn_lh = self.fs.metrics("linespace") + 6
        est_warn_h = len(warns) * warn_lh if warns else 0
        overflow_h = lh + 4
        row_chips = []
        flash_rects = []
        drawn_rows = 0
        truncated_rows = False
        for idx, r in enumerate(rows):
            ry1, ry2 = y, y + chip_h
            reserve = est_warn_h + card_pad + shadow_pad + (overflow_h if idx < len(rows) - 1 else 0)
            if ry2 + reserve > max_h and idx > 0:
                rem = len(rows) - idx
                self._t(content_x1, y + 2, f"+{rem} more", GREY, self.fs, anchor="nw")
                y += overflow_h
                truncated_rows = True
                break
            drawn_rows += 1
            self._row_hitboxes.append((ry1, ry2, r.symbol))
            self._row_range_data[r.symbol] = (
                getattr(r, "live_price", None),
                getattr(r, "day_low", None),
                getattr(r, "day_high", None),
                getattr(r, "company_name", "") or r.nickname,
                range_lbl,
            )
            if r.symbol in flashing:
                flash_rects.append((
                    c.create_rectangle(card_x1, ry1, card_x1 + max(table_w, 120), ry2,
                                       fill=FLASH_BG, outline=AMBER, width=1),
                    ry1, ry2,
                ))
            elif not self.transparent:
                row_chips.append((
                    c.create_polygon(
                        _card_pts(card_x1, ry1, card_x1 + max(table_w, 120), ry2),
                        fill=BG2, outline="#444444", width=1,
                    ),
                    ry1, ry2,
                ))
            row_cy = (ry1 + ry2) / 2
            is_warn = r.color == "amber"
            is_closed = (r.color == "dim") or (active_sess not in ("PRE", "REGULAR", "AFTER"))
            if is_warn:
                sym_col = AMBER
                chg_col = AMBER
                ph_col = rh_col = ah_col = AMBER
                ph_font = rh_font = ah_font = f
            elif is_closed:
                sym_col = CLOSED_FG
                chg_col = CLOSED_GREEN if r.arrow == "▲" else (CLOSED_RED if r.arrow == "▼" else MUTED)
                ph_col = rh_col = ah_col = CLOSED_FG
                ph_font = rh_font = ah_font = f
            else:
                sym_col = FG
                chg_col = GREEN if r.arrow == "▲" else (RED if r.arrow == "▼" else MUTED)
                if active_sess == "PRE":
                    ph_col, rh_col, ah_col = FG, MUTED, MUTED
                    ph_font, rh_font, ah_font = fb, f, f
                elif active_sess == "REGULAR":
                    ph_col, rh_col, ah_col = MUTED, FG, MUTED
                    ph_font, rh_font, ah_font = f, fb, f
                else:  # AFTER
                    ph_col, rh_col, ah_col = MUTED, MUTED, FG
                    ph_font, rh_font, ah_font = f, f, fb
                tf_dir = None if (r.symbol in flashing or active_sess != "REGULAR") else active_tfs.get(r.symbol)
                if tf_dir:
                    rh_col = TICK_FLASH_UP if tf_dir == "up" else TICK_FLASH_DOWN
            tail_txt = r.warning or ""
            if r.warning or is_warn:
                tail_col = AMBER
            else:
                tail_col = CLOSED_FG if is_closed else FG
            self._t(xs[0], row_cy, r.symbol, sym_col, fb, anchor="w")
            self._t(xs[1] + cw[1], row_cy, getattr(r, "ph_price_text", "—"), ph_col, ph_font, anchor="e")
            self._t(xs[2] + cw[2], row_cy, getattr(r, "rh_price_text", "—"), rh_col, rh_font, anchor="e")
            self._t(xs[3] + cw[3], row_cy, getattr(r, "ah_price_text", "—"), ah_col, ah_font, anchor="e")
            self._t(xs[4], row_cy, f"{r.arrow} {r.change_text}".strip(), chg_col, f, anchor="w")
            self._t(xs[5], row_cy, r.category, MUTED, f, anchor="w")
            if tail_txt:
                self._t(xs[6], row_cy, tail_txt, tail_col, f, anchor="w")
            self._t(xs[7], row_cy, f"{r.alerts} alert{'s' if r.alerts != 1 else ''}", MUTED, f, anchor="w")
            y += row_step
        if not rows:
            empty_msg = "No stocks matching filter" if all_rows else "Click ⚙ or Alt+Shift+W, then + Add stock."
            item = self._t(content_x1, y, empty_msg, GREY, f)
            table_w = max(table_w, c.bbox(item)[2] - content_x1)
            y += lh
        max_inner_w = max(360, max_w - 2 * card_pad - 2 * inner_pad - shadow_pad)
        inner_w = min(max_inner_w, max(360, table_w, hx_end - content_x1))
        for msg in warns:
            if y + warn_lh + card_pad + shadow_pad > max_h:
                break
            item = self._t(content_x1, y + 4, msg, AMBER, self.fs, width=inner_w)
            y = min(max_h - card_pad - shadow_pad, c.bbox(item)[3] + 2)
        total_w = min(max_w, card_pad + inner_pad + inner_w + inner_pad + card_pad + shadow_pad)
        if drawn_rows and not truncated_rows and not warns:
            y -= row_gap
        total_h = min(max_h, y + card_pad + shadow_pad)
        card_x2 = total_w - card_pad - shadow_pad
        if header_card is not None:
            c.coords(header_card, *_card_pts(card_x1, hdr_y1, card_x2, hdr_y2))
        for chip_id, ry1, ry2 in row_chips:
            c.coords(chip_id, *_card_pts(card_x1, ry1, card_x2, ry2))
        for rect_id, ry1, ry2 in flash_rects:
            c.coords(rect_id, card_x1, ry1, card_x2, ry2)
        c.coords(strip_div, card_x1 + 2, strip_div_y, card_x2 - 2, strip_div_y)
        if hdr_div is not None:
            c.coords(hdr_div, card_x1 + 2, hdr_div_y, card_x2 - 2, hdr_div_y)
        gear_x2 = card_x2 - inner_pad
        mini_x1 = gear_x2 - gear_w - gear_gap - mini_w - 4
        inbox_x2 = mini_x1 - 8
        filter_x2 = inbox_x2 - inbox_w - filter_gap
        cal_x2 = filter_x2 - filter_w - cal_gap
        self._draw_calendar_btn(cal_x2, header_mid, cal_w, cal_info, pill_hh=pill_hh)
        self._draw_main_filter_btn(filter_x2, header_mid, filter_w, filter_active, shown_n, total_n, pill_hh=pill_hh)
        self._draw_inbox_badge(inbox_x2, header_mid, inbox_w, unacked_n, pill_hh=pill_hh)
        self._draw_mini_toggle(mini_x1, header_mid, mini_open)
        self._draw_settings_gear(gear_x2, header_mid, gear_w, pill_hh=pill_hh)
        c.config(width=total_w, height=total_h)
        bw = 0 if self.transparent else 1
        self.layer.fit(total_w + 2 * bw, total_h + 2 * bw)
        self._last_render_sig = self._render_signature(
            strip, hv, rows, warns, flashing, unacked_n, mini_open, active_tfs, filter_meta,
        )
        self._clock_str = clock_str
        self._clock_slot_w = f.measure(clock_str)
        if self._row_popover.is_open:
            psym = self._row_popover.symbol
            if psym in self._row_range_data:
                p, lo, hi, cname, rlbl = self._row_range_data[psym]
                self._row_popover.update_if_visible(
                    psym, p, lo, hi, company_name=cname, range_label=rlbl,
                    earnings_text=self._earnings_summary(psym, now),
                )
            else:
                self._hide_row_popover()
        if new_fetch:
            self._trigger_heartbeat_pulse()
        if self.moving:
            c.create_rectangle(
                1, 1, max(2, total_w - 2), max(2, total_h - 2),
                outline=ACCENT, width=2, tags=("move_mode_outline",),
            )
            if self._move_bar is not None:
                self._position_move_bar()
        return total_w, total_h

    # ---- Inbox badge, Mini Tracker switch & Settings gear ----------------------------------------
    def _unacked_count(self) -> int:
        fn = getattr(self.ctrl, "unacked_summary", None)
        if callable(fn):
            try:
                return int((fn() or {}).get("total", 0))
            except Exception:
                return 0
        return 0

    def _on_inbox_changed(self) -> None:
        self._inbox_refresh_pending = False
        if self._cleaned_up or not self._root_exists():
            return
        if not self.hidden:
            self.refresh()
        if self.inbox_dlg is not None:
            try:
                if self.inbox_dlg.winfo_exists():
                    self.inbox_dlg.refresh()
                else:
                    self.inbox_dlg = None
            except tk.TclError:
                self.inbox_dlg = None

    def _refresh_inbox_prices(self) -> None:
        if self.inbox_dlg is None:
            return
        try:
            if self.inbox_dlg.winfo_exists():
                self.inbox_dlg.refresh_prices()
            else:
                self.inbox_dlg = None
        except tk.TclError:
            self.inbox_dlg = None

    def open_alert_inbox(self) -> None:
        if self.hidden:
            self.set_hidden(False)
        if self.moving:
            self.exit_move_mode()
        self.hide_tooltip()
        self._hide_row_popover()
        if self.inbox_dlg is not None:
            try:
                if self.inbox_dlg.winfo_exists():
                    self.inbox_dlg.refresh()
                    top = self._top_view()
                    if top is not None and top["frame"] is self.inbox_dlg:
                        self.inbox_dlg.lift()
                        self.inbox_dlg.focus_force()
                        return
                    self._pop_view_by_frame(self.inbox_dlg, resume=False)
                else:
                    self.inbox_dlg = None
            except tk.TclError:
                self.inbox_dlg = None
        if not self.editing and self.in_calendar:
            self.exit_calendar()
        if self._has_view("onboarding"):
            self._pop_view("onboarding", resume=False)
        _BACK_LABELS = {
            "edit": "← Edit Mode",
            "settings": "← Settings",
            "help": "← Help",
            "add_stock": "← Add Stock",
            "alert_editor": "← Alert Editor",
            "calendar": "← Calendar",
        }
        top_now = self._top_view()
        back_label = _BACK_LABELS.get(top_now["kind"], "← Stocks") if top_now is not None else "← Stocks"
        holder: list[AlertInboxPanel] = []
        panel = AlertInboxPanel(
            self.root,
            self.ctrl,
            on_edit_rule=self.open_alert_editor,
            on_change=self.refresh,
            on_open_chart=self.open_chart,
            on_close=lambda: self._pop_view("inbox"),
            back_label=back_label,
            show_header_back=True,
        )
        holder.append(panel)
        self.inbox_dlg = panel

        def _cleanup():
            panel.cleanup()
            if self.inbox_dlg is panel:
                self.inbox_dlg = None

        self._push_view(
            "inbox",
            panel,
            fit_fn=lambda: self._fit_panel(panel, min_w=540, min_h=200, max_w_ratio=0.92, max_h_ratio=0.88, cap_h=560),
            cleanup_fn=_cleanup,
            wheel_fn=panel.on_mousewheel,
        )
        try:
            panel.focus_force()
        except tk.TclError:
            pass
        self._touch()

    def open_chart(self, symbol: str) -> str | None:
        fn = getattr(self.ctrl, "open_chart", None)
        if callable(fn):
            return fn(symbol)
        return None

    def _symbol_at_canvas_y(self, y: float) -> str | None:
        for ry1, ry2, sym in self._row_hitboxes:
            if ry1 <= y <= ry2:
                return sym
        return None

    def _hide_row_popover(self) -> None:
        pop = getattr(self, "_row_popover", None)
        if pop is not None:
            pop.hide()

    def _row_popover_actions(self, symbol: str) -> list:
        # Intentional: Main HUD rows omit hover tooltips in favor of right-click StockRowPopover,
        # and omit Alerts Inbox here because the header bell badge is always visible.
        return [
            (f"Open Chart ({symbol}) ↗", lambda s=symbol: self.open_chart(s)),
            (f"Edit {symbol}...", lambda s=symbol: self.open_stock_editor(s)),
            None,
            ("Filter...", self.open_main_filter),
        ]

    def _on_canvas_left_press(self, _e=None) -> None:
        if not self.moving:
            self._hide_row_popover()

    def _on_canvas_double_click(self, e) -> str | None:
        if self.moving or self.editing or self.hidden:
            return None
        sym = self._symbol_at_canvas_y(float(e.y))
        if not sym:
            return None
        self.hide_tooltip()
        self._hide_row_popover()
        self.open_stock_editor(sym)
        return "break"

    def _on_canvas_right_click(self, e) -> str | None:
        if self.moving or self.editing or self.hidden:
            return None
        sym = self._symbol_at_canvas_y(float(e.y))
        if not sym:
            self._hide_row_popover()
            return None
        self.hide_tooltip()
        p, lo, hi, cname, rlbl = self._row_range_data.get(sym, (None, None, None, "", "Day Range"))
        self._row_popover.show(
            sym, p, lo, hi, int(e.x_root), int(e.y_root),
            actions=self._row_popover_actions(sym),
            work_area_fn=self._tooltip_work_area,
            company_name=cname,
            range_label=rlbl,
            earnings_text=self._earnings_summary(sym),
        )
        return "break"

    def apply_look(self, patch: dict | None = None) -> None:
        """Apply updated appearance settings (opacity, background mode, font size) live."""
        if self._cleaned_up or not self._root_exists():
            return
        prev_px, prev_py = self.look.get("pos_x"), self.look.get("pos_y")
        if isinstance(patch, dict):
            self.look = merged_look({**self.look, **patch})
            if patch.get("pos_x") is None and prev_px is not None:
                self.look["pos_x"] = prev_px
            if patch.get("pos_y") is None and prev_py is not None:
                self.look["pos_y"] = prev_py
        lk = self.look
        self.transparent = lk["background_mode"] == "transparent"
        self.bg = TRANSPARENT_KEY if self.transparent else lk["panel_color"]
        sz = int(lk.get("size", 11))
        fam = str(lk.get("font") or "").strip()
        for font_obj, new_sz in (
            (self.f, sz),
            (self.fb, sz),
            (self.fs, max(8, sz - 2)),
            (self.fbadge, max(7, sz - 3)),
        ):
            try:
                if fam:
                    font_obj.config(family=fam, size=new_sz)
                else:
                    font_obj.config(size=new_sz)
            except tk.TclError:
                pass
        try:
            self.root.attributes("-transparentcolor", TRANSPARENT_KEY if self.transparent else "")
        except tk.TclError:
            pass
        if bool(self._view_stack):
            self.root.configure(bg=BG)
        elif self.moving:
            move_bg = BG if self.transparent else self.bg
            self.root.configure(bg=move_bg)
        else:
            self.root.configure(bg=self.bg)
        if not self.moving:
            if self.transparent:
                self.canvas.config(bg=self.bg, highlightthickness=0)
            else:
                self.canvas.config(bg=self.bg, highlightthickness=1,
                                   highlightbackground="#444444", highlightcolor="#444444")
        apply_fn = getattr(self.layer, "apply_look", None)
        if callable(apply_fn):
            apply_fn(self.look)
        else:
            layer_lk = getattr(self.layer, "look", None)
            if isinstance(layer_lk, dict):
                layer_lk.update(self.look)
            try:
                self.root.attributes("-alpha", float(lk.get("opacity", 0.92)))
            except tk.TclError:
                pass
        if self.mini_open:
            if callable(getattr(self.mini, "apply_look", None)):
                self.mini.apply_look(lk)
            elif callable(getattr(self.mini, "set_opacity", None)):
                self.mini.set_opacity(float(lk.get("opacity", 0.92)))
        if self._filter_dlg is not None:
            try:
                if self._filter_dlg.winfo_exists():
                    self._filter_dlg.set_opacity(min(0.96, max(0.85, float(lk.get("opacity", 0.92)))))
            except tk.TclError:
                pass
        if self.calendar_popout_open:
            if callable(getattr(self.calendar_popout, "set_opacity", None)):
                try:
                    self.calendar_popout.set_opacity(float(lk.get("opacity", 0.92)))
                except tk.TclError:
                    pass
        self._last_render_sig = None
        if not self._view_stack and not self.editing and not self.in_calendar and (not self.hidden or self.peeking):
            self.render()

    def open_api_key_onboarding(self) -> None:
        if self._cleaned_up or not self._root_exists():
            return
        if self.hidden:
            self._pending_onboarding = True
            return
        self._pending_onboarding = False
        if self._onboarding_dlg is not None:
            try:
                if self._onboarding_dlg.winfo_exists():
                    top = self._top_view()
                    if top is not None and top["frame"] is self._onboarding_dlg:
                        self._onboarding_dlg.lift()
                        self._onboarding_dlg.focus_force()
                        return
                    self._pop_view_by_frame(self._onboarding_dlg, resume=False)
                else:
                    self._onboarding_dlg = None
            except tk.TclError:
                self._onboarding_dlg = None
        panel = FirstRunKeyPanel(
            self.root,
            self.ctrl,
            on_close=lambda: self._pop_view("onboarding"),
        )
        self._onboarding_dlg = panel

        def _cleanup():
            panel.cleanup()
            if self._onboarding_dlg is panel:
                self._onboarding_dlg = None

        self._push_view(
            "onboarding",
            panel,
            fit_fn=lambda: self._fit_panel(panel, min_w=420, min_h=180, max_w_ratio=0.92, max_h_ratio=0.88, cap_h=560),
            cleanup_fn=_cleanup,
            auto_focus=False,
        )

    def open_alert_editor(self, symbol: str, alert_id: str = "") -> None:
        if self.editing and self.panel is not None and self.panel.open_symbol and self.panel.open_symbol != symbol:
            if not self._confirm_discard_unsaved():
                self._touch()
                return
        if self.inbox_dlg is not None:
            dlg = self.inbox_dlg
            self.inbox_dlg = None
            if not self._pop_view_by_frame(dlg, resume=False):
                try:
                    if dlg.winfo_exists():
                        dlg.destroy()
                except tk.TclError:
                    pass
        # Fast path: reuse an already-stacked AlertEditorPanel for the exact same (symbol, alert_id)
        if (
            alert_id
            and self.editing
            and self.panel is not None
            and self.panel.open_symbol == symbol
            and self.panel.editor is not None
            and self.panel.editor.winfo_exists()
            and getattr(self.panel.editor, "_alert_dlg", None) is not None
        ):
            cur_ad = self.panel.editor._alert_dlg
            try:
                if cur_ad.winfo_exists() and cur_ad.existing is not None and cur_ad.existing.id == alert_id:
                    ad_idx = next(
                        (i for i in range(len(self._view_stack) - 1, -1, -1) if self._view_stack[i]["frame"] is cur_ad),
                        None,
                    )
                    if ad_idx is not None:
                        while len(self._view_stack) - 1 > ad_idx:
                            entry = self._view_stack.pop()
                            self._finish_pop(entry, was_top=True, hide_after=True, resume=False)
                        cur_ad.pack(fill="both", expand=True)
                        fit_fn = self._view_stack[ad_idx].get("fit_fn")
                        if callable(fit_fn):
                            fit_fn()
                        try:
                            cur_ad.lift()
                            cur_ad.focus_force()
                        except tk.TclError:
                            pass
                        self._touch()
                        return
            except tk.TclError:
                pass
        if self.editing:
            self._drain_above_edit(resume=False)
        self.open_stock_editor(symbol)
        opened_alert = False
        if (
            alert_id
            and self.panel is not None
            and self.panel.open_symbol == symbol
            and self.panel.editor is not None
            and self.panel.editor.winfo_exists()
        ):
            stock = self.ctrl.stock(symbol)
            alert = next((a for a in stock.alerts if a.id == alert_id), None) if stock else None
            if alert is not None:
                self.panel.editor._open_alert(alert)
                opened_alert = self._top_view() is not None and self._top_view()["kind"] == "alert_editor"
        if not opened_alert and self.editing and self.panel is not None and self.panel.winfo_exists():
            top = self._top_view()
            if top is not None and top["frame"] is self.panel:
                self.panel.pack(fill="both", expand=True)
                self.panel.refresh()
                self.panel._resize()

    def _on_calendar_enter(self, e) -> None:
        if self.moving:
            return
        self.show_tooltip("status_calendar_btn", e)
        c = self.canvas
        items = self._calendar_items
        try:
            c.config(cursor="hand2")
            if items:
                c.itemconfig(items["lbl"], fill="#FFFFFF")
                if not self.transparent:
                    c.itemconfig(items["bg"], fill=BTN)
        except tk.TclError:
            pass

    def _on_calendar_leave(self, _e) -> None:
        if self.moving:
            return
        self.hide_tooltip("status_calendar_btn")
        c = self.canvas
        items = self._calendar_items
        try:
            c.config(cursor="")
            if items:
                c.itemconfig(items["lbl"], fill=items["fg"])
                if not self.transparent:
                    c.itemconfig(items["bg"], fill=items["base_fill"])
        except tk.TclError:
            pass

    def _on_calendar_press(self, _e):
        if self.moving or self.hidden:
            return None
        self._hide_row_popover()
        return "break"

    def _on_calendar_release(self, e) -> None:
        if self.moving or self.hidden:
            return
        bbox = self.canvas.bbox("status_calendar_btn")
        if bbox and bbox[0] <= e.x <= bbox[2] and bbox[1] <= e.y <= bbox[3]:
            self.hide_tooltip()
            self.toggle_calendar()

    def _draw_calendar_btn(self, x2: int, cy: int, w: int, cal_info: dict, *, pill_hh: int = 9) -> None:
        c, tag = self.canvas, "status_calendar_btn"
        cx1, cx2 = x2 - w, x2
        cy1, cy2 = cy - pill_hh, cy + pill_hh
        base_fill = "" if self.transparent else BG2
        bg_poly = c.create_polygon(
            rounded_rect_points(cx1, cy1, cx2, cy2, 4), smooth=True,
            fill=base_fill, outline="", width=0,
            tags=(tag, "calendar_btn_bg"),
        )
        fg = MUTED
        lbl = c.create_text(
            (cx1 + cx2) // 2, cy, text="📅", fill=fg,
            font=self.fs, anchor="center", tags=(tag, "calendar_btn_label"),
        )
        self._calendar_items = {
            "bg": bg_poly,
            "lbl": lbl,
            "dot": None,
            "fg": fg,
            "base_fill": base_fill,
        }
        self._bind_tooltip(tag, str(cal_info.get("tooltip") or "2-Week Earnings & IPO Calendar"))

    def _on_filter_enter(self, e) -> None:
        if self.moving:
            return
        self.show_tooltip("status_main_filter", e)
        c = self.canvas
        items = self._filter_items
        try:
            c.config(cursor="hand2")
            if items:
                c.itemconfig(items["icon"], fill="#FFFFFF")
                if items["lbl"] is not None:
                    c.itemconfig(items["lbl"], fill="#FFFFFF")
                if not self.transparent:
                    c.itemconfig(items["bg"], fill="#1E3A8A" if items["is_active"] else BTN)
        except tk.TclError:
            pass

    def _on_filter_leave(self, _e) -> None:
        if self.moving:
            return
        self.hide_tooltip("status_main_filter")
        c = self.canvas
        items = self._filter_items
        try:
            c.config(cursor="")
            if items:
                c.itemconfig(items["icon"], fill=items["fg"])
                if items["lbl"] is not None:
                    c.itemconfig(items["lbl"], fill=items["fg"])
                if not self.transparent:
                    c.itemconfig(items["bg"], fill=items["base_fill"])
        except tk.TclError:
            pass

    def _on_filter_press(self, _e):
        if self.moving or self.hidden:
            return None
        self._hide_row_popover()
        return "break"

    def _on_filter_release(self, e) -> None:
        if self.moving or self.hidden:
            return
        bbox = self.canvas.bbox("status_main_filter")
        if bbox and bbox[0] <= e.x <= bbox[2] and bbox[1] <= e.y <= bbox[3]:
            self.hide_tooltip()
            self.toggle_main_filter()

    def _draw_main_filter_btn(self, x2: int, cy: int, w: int, is_active: bool, shown: int, total: int, *, pill_hh: int = 9) -> None:
        c, tag = self.canvas, "status_main_filter"
        fx1, fx2 = x2 - w, x2
        fy1, fy2 = cy - pill_hh, cy + pill_hh
        base_fill = "" if self.transparent else ("#172554" if is_active else BG2)
        bg_poly = c.create_polygon(
            rounded_rect_points(fx1, fy1, fx2, fy2, 4), smooth=True,
            fill=base_fill, outline="", width=0,
            tags=(tag, "main_filter_bg"),
        )
        fg = (ACCENT if self.transparent else "#93C5FD") if is_active else MUTED
        ix = (fx1 + 10) if is_active else ((fx1 + fx2) // 2)
        funnel_pts = [
            ix - 5, cy - 4,
            ix + 5, cy - 4,
            ix + 1, cy,
            ix + 1, cy + 4,
            ix - 1, cy + 4,
            ix - 1, cy,
        ]
        icon_poly = c.create_polygon(
            funnel_pts, fill=fg, outline="",
            tags=(tag, "main_filter_icon"),
        )
        lbl_id = None
        if is_active:
            lbl_id = c.create_text(
                ix + 8, cy, text=f"{shown}/{total}", fill=fg,
                font=self.fs, anchor="w", tags=(tag, "main_filter_label"),
            )
        self._filter_items = {
            "bg": bg_poly,
            "icon": icon_poly,
            "lbl": lbl_id,
            "fg": fg,
            "base_fill": base_fill,
            "is_active": is_active,
        }
        self._bind_tooltip(tag, self._main_filter_tooltip(is_active, shown, total))

    def _on_inbox_enter(self, e) -> None:
        if self.moving:
            return
        self.show_tooltip("status_inbox_badge", e)
        c = self.canvas
        items = self._inbox_items
        try:
            c.config(cursor="hand2")
            if items:
                c.itemconfig(items["lbl"], fill="#FFFFFF")
                if not self.transparent:
                    c.itemconfig(items["bg"], fill="#78350F" if items["has_unread"] else BTN)
        except tk.TclError:
            pass

    def _on_inbox_leave(self, _e) -> None:
        if self.moving:
            return
        self.hide_tooltip("status_inbox_badge")
        c = self.canvas
        items = self._inbox_items
        try:
            c.config(cursor="")
            if items:
                c.itemconfig(items["lbl"], fill=items["fg"])
                if not self.transparent:
                    c.itemconfig(items["bg"], fill=items["base_fill"])
        except tk.TclError:
            pass

    def _on_inbox_press(self, _e):
        if self.moving or self.hidden:
            return None
        self._hide_row_popover()
        return "break"

    def _on_inbox_release(self, e) -> None:
        if self.moving or self.hidden:
            return
        bbox = self.canvas.bbox("status_inbox_badge")
        if bbox and bbox[0] <= e.x <= bbox[2] and bbox[1] <= e.y <= bbox[3]:
            self.hide_tooltip()
            self.open_alert_inbox()

    def _draw_inbox_badge(self, x2: int, cy: int, w: int, count: int, *, pill_hh: int = 9) -> None:
        c, tag = self.canvas, "status_inbox_badge"
        bx1, bx2 = x2 - w, x2
        by1, by2 = cy - pill_hh, cy + pill_hh
        has_unread = count > 0
        base_fill = "" if self.transparent else ("#452A06" if has_unread else BG2)
        bg_poly = c.create_polygon(
            rounded_rect_points(bx1, by1, bx2, by2, 4), smooth=True,
            fill=base_fill, outline="", width=0,
            tags=(tag, "inbox_badge_bg"),
        )
        txt = f"🔔 {count}" if has_unread else "🔔"
        fg = AMBER if has_unread else MUTED
        lbl = c.create_text(
            (bx1 + bx2) // 2, cy, text=txt, fill=fg,
            font=self.fs, anchor="center", tags=(tag, "inbox_badge_label"),
        )
        self._inbox_items = {
            "bg": bg_poly,
            "lbl": lbl,
            "fg": fg,
            "base_fill": base_fill,
            "has_unread": has_unread,
        }
        self._bind_tooltip(
            tag,
            f"Alerts Inbox: {count} unacknowledged" if has_unread else "Alerts Inbox (all caught up)",
        )

    @property
    def mini_open(self) -> bool:
        if self.mini is not None and not self.mini.winfo_exists():
            self.mini = None                       # closed behind our back: stay in sync
        return self.mini is not None

    def _on_mini_enter(self, e) -> None:
        if self.moving:
            return
        self.show_tooltip("status_mini_tracker", e)
        try:
            self.canvas.config(cursor="hand2")
        except tk.TclError:
            pass

    def _on_mini_leave(self, _e) -> None:
        if self.moving:
            return
        self.hide_tooltip("status_mini_tracker")
        try:
            self.canvas.config(cursor="")
        except tk.TclError:
            pass

    def _draw_mini_toggle(self, x1: int, cy: int, on: bool) -> None:
        """Pill switch matching reference design:
        Label 'Mini' on left + pill toggle on right.
        OFF: hollow outline track with light thumb on left.
        ON: filled accent track with white thumb on right."""
        c, tag = self.canvas, "status_mini_tracker"
        st = TOGGLE_ON if on else TOGGLE_OFF

        lbl_col = ACCENT if on else GREY
        lbl_item = self._t(x1, cy, "Mini", lbl_col, self.fs, anchor="w", tags=(tag,))
        bbox = c.bbox(lbl_item)
        sw_x = (bbox[2] + 6) if bbox else (x1 + 30)

        y1, x2, y2 = cy - TOGGLE_H // 2, sw_x + TOGGLE_W, cy - TOGGLE_H // 2 + TOGGLE_H
        c.create_polygon(rounded_rect_points(sw_x, y1, x2, y2, TOGGLE_H // 2), smooth=True,
                         fill=st["track"], outline=st["outline"], width=2,
                         tags=(tag, "mini_toggle_track"))
        d, m = TOGGLE_H - 6, 3
        tx = x2 - m - d if on else sw_x + m
        c.create_oval(tx, y1 + m, tx + d, y1 + m + d, fill=st["thumb"], outline=st.get("thumb_outline", ""),
                      width=1, tags=(tag, "mini_toggle_thumb"))
        self._bind_tooltip(tag, "Disable Mini Tracker" if on else "Enable Mini Tracker")

    def on_mini_toggle_click(self, event=None) -> None:
        if self.moving or self.hidden:
            return
        self.hide_tooltip()
        self._hide_row_popover()
        self.toggle_mini()

    def _on_gear_enter(self, e) -> None:
        if self.moving:
            return
        self.show_tooltip("status_settings_gear", e)
        c = self.canvas
        items = self._gear_items
        try:
            c.config(cursor="hand2")
            if items:
                c.itemconfig(items["glyph"], fill="#FFFFFF")
                if not self.transparent:
                    c.itemconfig(items["bg"], fill=BTN)
        except tk.TclError:
            pass

    def _on_gear_leave(self, _e) -> None:
        if self.moving:
            return
        self.hide_tooltip("status_settings_gear")
        c = self.canvas
        items = self._gear_items
        try:
            c.config(cursor="")
            if items:
                c.itemconfig(items["glyph"], fill=MUTED)
                if not self.transparent:
                    c.itemconfig(items["bg"], fill=BG2)
        except tk.TclError:
            pass

    def _on_gear_press(self, _e):
        if self.moving or self.hidden:
            return None
        self._hide_row_popover()
        return "break"

    def _on_gear_release(self, e) -> None:
        if self.moving or self.hidden:
            return
        bbox = self.canvas.bbox("status_settings_gear")
        if bbox and bbox[0] <= e.x <= bbox[2] and bbox[1] <= e.y <= bbox[3]:
            self.on_settings_gear_click()

    def _draw_settings_gear(self, x2: int, cy: int, w: int = 18, *, pill_hh: int = 9) -> None:
        """Compact ⚙ icon button right beside the Mini toggle to enter Edit Mode."""
        c, tag = self.canvas, "status_settings_gear"
        gx1, gx2 = x2 - w, x2
        gy1, gy2 = cy - pill_hh, cy + pill_hh
        base_fill = "" if self.transparent else BG2
        bg_poly = c.create_polygon(
            rounded_rect_points(gx1, gy1, gx2, gy2, 3), smooth=True,
            fill=base_fill, outline="", width=0,
            tags=(tag, "settings_gear_bg"),
        )
        glyph = c.create_text(
            (gx1 + gx2) // 2, cy, text="⚙", fill=MUTED,
            font=(self.look["font"], max(11, self.look["size"] + 1)),
            anchor="center", tags=(tag, "settings_gear_icon"),
        )
        self._gear_items = {"bg": bg_poly, "glyph": glyph}
        self._bind_tooltip(tag, "Settings / Edit Mode (Alt+Shift+W)")

    def on_settings_gear_click(self, event=None) -> None:
        if self.moving or self.hidden:
            return
        self.hide_tooltip()
        self.toggle_edit()

    # ---- clock tick: refresh status & age tooltips -----------------------------------------------
    def start_clock(self):
        def tick():
            if self._cleaned_up or not self._root_exists():
                self._clock_job = None
                return
            try:
                self.refresh(force=False)
            finally:                               # one failed refresh must not stop the clock
                if not self._cleaned_up and self._root_exists():
                    now = time.time()
                    self._clock_job = self.root.after(int((15 - now % 15) * 1000) + 50, tick)
        tick()

    # ---- edit mode & move mode ---------------------------------------------------------------------
    def toggle_edit(self):
        if self.moving:
            self.exit_move_mode()
            return
        (self.exit_edit if self.editing else self.enter_edit)()

    def _fit_calendar_panel(self) -> None:
        if self.calendar_panel is None:
            return
        self._fit_panel(
            self.calendar_panel,
            min_w=700,
            min_h=560,
            max_w_ratio=0.92,
            max_h_ratio=0.88,
            cap_h=680,
        )

    def toggle_calendar(self) -> None:
        if self.in_calendar:
            self.exit_calendar()
        else:
            self.enter_calendar()

    def enter_calendar(self) -> None:
        if self.moving:
            self.exit_move_mode()
        if self.editing and not self.exit_edit():
            return
        if self.hidden:
            self.set_hidden(False)
        if self.calendar_popout_open:
            try:
                self.calendar_popout.deiconify()
                self.calendar_popout.lift()
                self.calendar_popout.focus_force()
            except tk.TclError:
                pass
            return
        if self.in_calendar:
            return
        if self._has_view("onboarding"):
            self._pop_view("onboarding", resume=False)
        if self._has_view("inbox"):
            self._pop_view("inbox", resume=False)
        panel = CalendarPanel(
            self.root,
            self.ctrl,
            on_back=self.exit_calendar,
            on_popout=self.popout_calendar,
            on_open_chart=self.open_chart,
            on_edit_stock=self.open_stock_editor,
            on_add_stock=self.open_add_stock_prefilled,
            now_fn=self.now_fn,
        )
        self.calendar_panel = panel
        self._calendar_panel_sig = self._calendar_sync_sig()

        def _cleanup():
            if callable(getattr(panel, "cleanup", None)):
                panel.cleanup()
            if self.calendar_panel is panel:
                self.calendar_panel = None
                self._calendar_panel_sig = None

        self._push_view(
            "calendar",
            panel,
            fit_fn=lambda: self._fit_panel(panel, min_w=700, min_h=560, max_w_ratio=0.92, max_h_ratio=0.88, cap_h=680),
            cleanup_fn=_cleanup,
            wheel_fn=getattr(panel, "on_mousewheel", None),
        )
        ref_fn = getattr(self.ctrl, "refresh_calendar", None)
        if callable(ref_fn):
            try:
                ref_fn()
            except Exception:
                pass

    def exit_calendar(self, *, hide_after: bool = False) -> None:
        if not self.in_calendar:
            return
        panel = self.calendar_panel
        if panel is not None:
            self._pop_view_by_frame(panel, hide_after=hide_after)
        else:
            self._pop_view("calendar", hide_after=hide_after)

    def _on_calendar_popout_closed(self) -> None:
        self.calendar_popout = None
        self._calendar_popout_wl_sig = None

    def _refresh_calendar_popout(self, *, force: bool = False) -> None:
        if not self.calendar_popout_open:
            return
        cur_sig = self._calendar_sync_sig()
        if not force and cur_sig == self._calendar_popout_wl_sig:
            return
        self._calendar_popout_wl_sig = cur_sig
        try:
            self.calendar_popout.refresh()
        except tk.TclError:
            self.calendar_popout = None
            self._calendar_popout_wl_sig = None

    def popout_calendar(self) -> None:
        if self.in_calendar:
            self.exit_calendar()
        if self.calendar_popout_open:
            try:
                self.calendar_popout.deiconify()
                self.calendar_popout.lift()
                self.calendar_popout.focus_force()
            except tk.TclError:
                pass
            return
        self.calendar_popout = CalendarPopoutWindow(
            self.root,
            self.ctrl,
            on_open_chart=self.open_chart,
            on_edit_stock=self.open_stock_editor,
            on_add_stock=self.open_add_stock_prefilled,
            now_fn=self.now_fn,
            alpha=float(self.look.get("opacity", 0.92)),
            on_closed=self._on_calendar_popout_closed,
        )
        self._calendar_popout_wl_sig = self._calendar_sync_sig()

    def open_add_stock_prefilled(self, symbol: str) -> None:
        sym = str(symbol or "").strip().upper()
        if not self.editing:
            self.enter_edit()
        if not self.editing or self.panel is None:
            return
        if not self._confirm_discard_unsaved():
            self._touch()
            return
        self._drain_above_edit(resume=False)
        if self.panel._open_add_panel(initial_query=sym, replace_existing=True) is None:
            self._drain_above_edit(resume=True)

    def enter_edit(self):
        if self.moving:
            self.exit_move_mode()
        if self.in_calendar:
            self.exit_calendar()
        if self.editing:
            return
        if self.hidden:
            self.set_hidden(False)
        if self._has_view("onboarding"):
            self._pop_view("onboarding", resume=False)
        panel = EditPanel(self)
        self.panel = panel

        def _cleanup():
            if self.panel is panel:
                self.panel = None
            if self._idle_job is not None and not self.moving:
                try:
                    self.root.after_cancel(self._idle_job)
                except tk.TclError:
                    pass
                self._idle_job = None

        def _resume():
            if panel.winfo_exists():
                panel.refresh()
                panel._resize()

        self._push_view(
            "edit",
            panel,
            fit_fn=panel._resize,
            cleanup_fn=_cleanup,
            escape_fn=self._edit_escape,
            on_resume_fn=_resume,
        )
        self._touch()
        self._schedule_idle()

    def _confirm_discard_unsaved(self) -> bool:
        if not self._has_unsaved_editor_changes():
            return True
        sym = self.panel.open_symbol if (self.panel is not None and self.panel.open_symbol) else "this stock"
        return bool(messagebox.askyesno(
            "Unsaved changes",
            f"Discard unsaved changes to {sym}?",
            parent=self.root,
        ))

    def _on_restart_click(self) -> None:
        if not self._confirm_discard_unsaved():
            self._touch()
            return
        self.request_restart()

    def _on_quit_click(self) -> None:
        if not self._confirm_discard_unsaved():
            self._touch()
            return
        self.request_quit()

    def _destroy_edit_panel(self, *, hide_after: bool = False) -> None:
        self._close_floating_edit_dialogs()
        # Drain any subviews pushed above "edit" (top-to-bottom), then pop "edit" itself.
        # Views pushed below "edit" (e.g. an independently opened Alerts Inbox) survive!
        edit_idx = None
        for i in range(len(self._view_stack) - 1, -1, -1):
            if self._view_stack[i]["kind"] == "edit":
                edit_idx = i
                break
        if edit_idx is not None:
            while len(self._view_stack) - 1 > edit_idx:
                entry = self._view_stack.pop()
                self._finish_pop(entry, was_top=True, hide_after=True, resume=False)
            edit_entry = self._view_stack.pop(edit_idx)
            self._finish_pop(edit_entry, was_top=True, hide_after=hide_after, resume=not hide_after)
        elif self.panel is not None:
            p = self.panel
            self.panel = None
            try:
                p.destroy()
            except tk.TclError:
                pass
        if self._idle_job is not None:
            try:
                self.root.after_cancel(self._idle_job)
            except tk.TclError:
                pass
            self._idle_job = None

    def exit_edit(self, *, hide_after: bool = False, force: bool = False) -> bool:
        if not self.editing:
            return True
        if not force and not self._confirm_discard_unsaved():
            self._touch()
            return False
        self._destroy_edit_panel(hide_after=hide_after)
        if hide_after and not self._view_stack and not self.moving and self._root_exists():
            self.root.configure(bg=self.bg)
            self.canvas.pack()
        return True

    def enter_move_mode(self) -> bool:
        """Temporarily show the compact HUD with an interactive drag frame and Reset/Done bar."""
        if self.moving:
            return True
        if self.in_calendar:
            self.exit_calendar()
        if self.editing and not self._confirm_discard_unsaved():
            self._touch()
            return False
        if self.hidden:
            self.set_hidden(False)
        self.hide_tooltip()
        self._hide_row_popover()
        self._close_main_filter()
        had_stack = bool(self._view_stack)
        if had_stack:
            self._pop_all_views(hide_after=True)
        else:
            self.layer.set_interactive(True)
        self.moving = True
        self._move_bar_side = None
        self._dragging = False
        self._drag_origin = None
        self._drag_pos = None
        self._drag_start_pos = None
        self._pending_move_refresh = False
        move_bg = BG if self.transparent else self.bg
        self.root.configure(bg=move_bg)
        if self.transparent:
            self.canvas.config(bg=move_bg, highlightthickness=0, cursor="fleur")
        else:
            self.canvas.config(bg=move_bg, highlightthickness=1,
                               highlightbackground=ACCENT, highlightcolor=ACCENT, cursor="fleur")
        self.canvas.pack()
        self.render()
        self._build_move_bar()
        self._position_move_bar()
        self._touch()
        self._schedule_idle()
        return True

    def _build_move_bar(self) -> None:
        if self._move_bar is not None:
            try:
                if self._move_bar.winfo_exists():
                    self._move_bar.destroy()
            except tk.TclError:
                pass
            self._move_bar = None
        bar = tk.Toplevel(self.root, bg=BG2, highlightthickness=1,
                          highlightbackground=ACCENT, highlightcolor=ACCENT)
        bar.overrideredirect(True)
        for attr, val in (("-topmost", True), ("-alpha", 0.96)):
            try:
                bar.attributes(attr, val)
            except tk.TclError:
                pass
        bar.protocol("WM_DELETE_WINDOW", self.exit_move_mode)
        bar.bind("<Escape>", self._escape)
        bar.bind("<Return>", lambda _e: self.exit_move_mode())
        row = tk.Frame(bar, bg=BG2)
        row.pack(fill="both", expand=True)
        lbl = tk.Label(
            row, text="✥ Drag widget to move", bg=BG2, fg=FG,
            font=("Segoe UI", 9, "bold"), cursor="fleur", padx=8, pady=4,
        )
        lbl.pack(side="left")
        btn_done = button(row, "✓ Done", self.exit_move_mode, bg=ACCENT)
        btn_done.pack(side="right", padx=(4, 6), pady=3)
        btn_reset = button(row, "↺ Reset", self.reset_position, bg=BTN)
        btn_reset.pack(side="right", padx=(6, 0), pady=3)
        bar.btn_reset = btn_reset
        bar.btn_done = btn_done
        for w in (row, lbl):
            w.bind("<ButtonPress-1>", self._on_move_drag_start, add="+")
            w.bind("<B1-Motion>", self._on_move_drag_move, add="+")
            w.bind("<ButtonRelease-1>", self._on_move_drag_end, add="+")
        self._move_bar = bar

    def _position_move_bar(self, wx: int | None = None, wy: int | None = None) -> None:
        bar = self._move_bar
        if bar is None:
            return
        try:
            if not bar.winfo_exists():
                return
            self.root.update_idletasks()
            bar.update_idletasks()
            if wx is None:
                wx = int(self.root.winfo_x())
            if wy is None:
                wy = int(self.root.winfo_y())
            rw = int(self.root.winfo_width())
            rh = int(self.root.winfo_height())
            ww = max(1, rw if rw > 1 else int(self.canvas.winfo_reqwidth() or 1))
            wh = max(1, rh if rh > 1 else int(self.canvas.winfo_reqheight() or 1))
            bw = max(1, int(bar.winfo_reqwidth()))
            bh = max(1, int(bar.winfo_reqheight()))
            wl, wt, wr, wb = self._tooltip_work_area(wx + ww // 2, wy + wh // 2)
            bx = max(wl, min(wx + (ww - bw) // 2, wr - bw))
            gap = 6
            above_y = wy - bh - gap
            below_y = wy + wh + gap
            if self._dragging and self._move_bar_side in ("above", "below"):
                by = max(wt, min(above_y if self._move_bar_side == "above" else below_y, wb - bh))
            elif above_y >= wt:
                self._move_bar_side = "above"
                by = above_y
            elif below_y + bh <= wb:
                self._move_bar_side = "below"
                by = below_y
            else:
                self._move_bar_side = "above"
                by = max(wt, min(wy, wb - bh))
            bar.geometry(f"+{bx}+{by}")
            bar.lift()
        except tk.TclError:
            pass

    def _apply_live_move(self, x: int, y: int) -> None:
        move_fn = getattr(self.layer, "move_to", None)
        if callable(move_fn):
            move_fn(int(x), int(y))
        else:
            try:
                self.root.geometry(f"+{int(x)}+{int(y)}")
            except tk.TclError:
                pass

    def _commit_widget_position(self, x: int, y: int) -> tuple[int, int]:
        set_layer_pos = getattr(self.layer, "set_position", None)
        if callable(set_layer_pos):
            cx, cy = set_layer_pos(int(x), int(y))
        else:
            ww = max(1, int(self.root.winfo_width() or self.canvas.winfo_reqwidth() or 1))
            wh = max(1, int(self.root.winfo_height() or self.canvas.winfo_reqheight() or 1))
            wl, wt, wr, wb = self._tooltip_work_area(int(x) + ww // 2, int(y) + wh // 2)
            cx = max(wl, min(int(x), wr - ww))
            cy = max(wt, min(int(y), wb - wh))
            layer_look = getattr(self.layer, "look", None)
            if isinstance(layer_look, dict):
                layer_look["pos_x"], layer_look["pos_y"] = cx, cy
            try:
                self.root.geometry(f"+{cx}+{cy}")
            except tk.TclError:
                pass
        self.look["pos_x"], self.look["pos_y"] = int(cx), int(cy)
        set_ctrl_pos = getattr(self.ctrl, "set_widget_position", None)
        if callable(set_ctrl_pos):
            set_ctrl_pos(int(cx), int(cy))
        return int(cx), int(cy)

    def _on_move_drag_start(self, e):
        if not self.moving or isinstance(getattr(e, "widget", None), tk.Button):
            return None
        try:
            rx = int(self.root.winfo_x())
            ry = int(self.root.winfo_y())
        except tk.TclError:
            return None
        self._dragging = True
        self._drag_start_pos = (rx, ry)
        self._drag_origin = (int(e.x_root) - rx, int(e.y_root) - ry)
        self._drag_pos = None
        self._touch()
        return "break"

    def _on_move_drag_move(self, e):
        if not self.moving or not self._dragging or self._drag_origin is None:
            return None
        nx = int(e.x_root) - self._drag_origin[0]
        ny = int(e.y_root) - self._drag_origin[1]
        self._drag_pos = (nx, ny)
        self._apply_live_move(nx, ny)
        self._position_move_bar(nx, ny)
        self._touch()
        return "break"

    def _on_move_drag_end(self, _e):
        if not self._dragging:
            return None
        self._dragging = False
        pos = self._drag_pos
        self._drag_origin = None
        self._drag_pos = None
        self._drag_start_pos = None
        if pos is not None:
            cx, cy = self._commit_widget_position(pos[0], pos[1])
            self._position_move_bar(cx, cy)
        self._touch()
        if self._pending_move_refresh:
            self._pending_move_refresh = False
            self.refresh(force=True)
        return "break"

    def reset_position(self) -> None:
        """Reset widget position back to the default anchor corner and clear saved coordinates."""
        reset_ctrl = getattr(self.ctrl, "reset_widget_position", None)
        if callable(reset_ctrl):
            reset_ctrl()
        self.look["pos_x"] = None
        self.look["pos_y"] = None
        x = y = None
        reset_layer = getattr(self.layer, "reset_position", None)
        if callable(reset_layer):
            pos = reset_layer()
            if isinstance(pos, (tuple, list)) and len(pos) >= 2:
                x, y = int(pos[0]), int(pos[1])
        else:
            layer_look = getattr(self.layer, "look", None)
            if isinstance(layer_look, dict):
                layer_look["pos_x"] = None
                layer_look["pos_y"] = None
        if self.moving:
            self._move_bar_side = None
            if x is not None and y is not None:
                self._position_move_bar(x, y)
            else:
                self._position_move_bar()
        self._touch()

    def exit_move_mode(self, *, hide_after: bool = False) -> None:
        if not self.moving:
            return
        self.moving = False
        self._move_bar_side = None
        self._dragging = False
        self._drag_origin = None
        self._drag_pos = None
        self._drag_start_pos = None
        self._pending_move_refresh = False
        if self._move_bar is not None:
            try:
                if self._move_bar.winfo_exists():
                    self._move_bar.destroy()
            except tk.TclError:
                pass
            self._move_bar = None
        if self._idle_job is not None:
            self.root.after_cancel(self._idle_job)
            self._idle_job = None
        self.root.configure(bg=self.bg)
        if self.transparent:
            self.canvas.config(bg=self.bg, highlightthickness=0, cursor="")
        else:
            self.canvas.config(bg=self.bg, highlightthickness=1,
                               highlightbackground="#444444", highlightcolor="#444444", cursor="")
        if not hide_after:
            self.layer.set_interactive(False)
            self.render()

    def _touch(self, event=None):
        if self._cleaned_up:
            return
        self._last_activity = time.monotonic()

    def _escape(self, event):
        if self._cleaned_up or not self._root_exists():
            return
        try:
            top = event.widget.winfo_toplevel()
        except (tk.TclError, AttributeError, KeyError):
            return
        if self.moving and top in (self.root, self._move_bar):
            if self._dragging and self._drag_start_pos is not None:
                sx, sy = self._drag_start_pos
                self._dragging = False
                self._drag_origin = None
                self._drag_pos = None
                self._drag_start_pos = None
                saved_pos = self.ctrl.get_widget_position() if callable(getattr(self.ctrl, "get_widget_position", None)) else None
                had_saved = (saved_pos is not None) or (
                    self.look.get("pos_x") is not None and self.look.get("pos_y") is not None
                )
                if had_saved:
                    self._commit_widget_position(sx, sy)
                else:
                    set_layer_pos = getattr(self.layer, "set_position", None)
                    if callable(set_layer_pos):
                        set_layer_pos(sx, sy)
                    else:
                        self._apply_live_move(sx, sy)
                    layer_look = getattr(self.layer, "look", None)
                    if isinstance(layer_look, dict):
                        layer_look["pos_x"], layer_look["pos_y"] = None, None
                    self.look["pos_x"], self.look["pos_y"] = None, None
                self._position_move_bar(sx, sy)
            self.exit_move_mode()
            return
        if self._view_stack and top is self.root:
            cur = self._top_view()
            if cur is not None:
                esc_fn = cur.get("escape_fn")
                if callable(esc_fn) and esc_fn():
                    return
                if cur["kind"] == "edit":
                    self.exit_edit()
                else:
                    self._pop_view(cur["kind"])
            return

    def _return_key(self, event):
        if self._cleaned_up or not self._root_exists() or not self.moving:
            return
        try:
            top = event.widget.winfo_toplevel()
        except (tk.TclError, AttributeError, KeyError):
            return
        if top in (self.root, self._move_bar):
            self.exit_move_mode()

    def _has_open_edit_dialog(self) -> bool:
        self._prune_dead_views()
        edit_idx = None
        for i, entry in enumerate(self._view_stack):
            if entry["kind"] == "edit":
                edit_idx = i
                break
        if edit_idx is not None and edit_idx < len(self._view_stack) - 1:
            return True
        containers = [self.root]
        if self.panel is not None:
            containers.append(self.panel)
        for parent in containers:
            try:
                for w in list(parent.winfo_children()):
                    if isinstance(w, _EDIT_DIALOG_TYPES) and w.winfo_exists():
                        return True
            except tk.TclError:
                pass
        return False

    def _has_unsaved_editor_changes(self) -> bool:
        ed = self.panel.editor if self.panel is not None else None
        return bool(ed is not None and ed.winfo_exists() and ed.is_dirty())

    def _schedule_idle(self):
        def check():
            self._idle_job = None
            if not (self.editing or self.moving):
                return
            if self._dragging or self._has_open_edit_dialog() or self._has_unsaved_editor_changes() or (self.panel is not None and getattr(self.panel, "_reordering", False)):
                self._touch()
                self._idle_job = self.root.after(1000, check)
            elif time.monotonic() - self._last_activity >= IDLE_EDIT_S:
                if self.moving:
                    self.exit_move_mode()
                else:
                    self.exit_edit()
            else:
                self._idle_job = self.root.after(1000, check)
        self._idle_job = self.root.after(1000, check)

    def toggle_hidden(self) -> None:
        self.set_hidden(not self.hidden)

    def set_hidden(self, on: bool) -> None:
        """Privacy hide/show for Main Widget and Mini Tracker while alerts continue running."""
        on = bool(on)
        if on == self.hidden:
            return
        if on:
            if self._pulse_job is not None:
                try:
                    self.root.after_cancel(self._pulse_job)
                except tk.TclError:
                    pass
                self._pulse_job = None
            if self._tick_flash_job is not None:
                try:
                    self.root.after_cancel(self._tick_flash_job)
                except tk.TclError:
                    pass
                self._tick_flash_job = None
            self._tick_flash.clear()
            self._last_live_prices.clear()
            self.hide_tooltip()
            self._hide_row_popover()
            self._close_main_filter()
            self.hidden = True
            # Intentional: Alt+Shift+H Privacy Hide uses force=True so the boss-key hides
            # instantly without blocking on an unsaved-changes modal.
            self._pop_all_views(hide_after=True)
            if self.inbox_dlg is not None:
                try:
                    if self.inbox_dlg.winfo_exists():
                        self.inbox_dlg.destroy()
                except tk.TclError:
                    pass
                self.inbox_dlg = None
            if self._onboarding_dlg is not None:
                try:
                    if self._onboarding_dlg.winfo_exists():
                        self._onboarding_dlg.destroy()
                except tk.TclError:
                    pass
                self._onboarding_dlg = None
            if self.moving:
                self.exit_move_mode(hide_after=True)
            if self.mini_open:
                self.mini.set_privacy_hidden(True)
            if self.calendar_popout_open and callable(getattr(self.calendar_popout, "set_privacy_hidden", None)):
                self.calendar_popout.set_privacy_hidden(True)
            setter = getattr(self.layer, "set_hidden", None)
            if callable(setter):
                setter(True)
        else:
            self.hidden = False
            self.render()
            setter = getattr(self.layer, "set_hidden", None)
            if callable(setter):
                setter(False)
            if self.mini_open:
                self.mini.set_privacy_hidden(False)
            if self.calendar_popout_open and callable(getattr(self.calendar_popout, "set_privacy_hidden", None)):
                self.calendar_popout.set_privacy_hidden(False)
            if self._pending_onboarding:
                self._pending_onboarding = False
                if not getattr(self.ctrl, "is_demo", False):
                    total_keys = 0
                    info_fn = getattr(self.ctrl, "key_pool_info", None)
                    if callable(info_fn):
                        try:
                            total_keys = int((info_fn() or {}).get("total", 0))
                        except Exception:
                            total_keys = 0
                    if total_keys == 0:
                        self.open_api_key_onboarding()

    # ---- mini tracker ------------------------------------------------------------------------------
    def open_stock_editor(self, symbol: str) -> None:
        if not self.editing:
            self.enter_edit()
        else:
            self._drain_above_edit(resume=True)
        if self.panel is not None and symbol in self.panel._rows:
            if self.panel.open_symbol != symbol:
                self.panel.toggle(symbol)
            self.refresh()
            self._touch()

    def toggle_mini(self):
        if self._mini_init_job is not None:
            try:
                self.root.after_cancel(self._mini_init_job)
            except tk.TclError:
                pass
            self._mini_init_job = None
        if self.mini_open:
            self.mini.hide()
            self.mini = None
        else:
            self.ctrl.set_mini_tracker_state({"enabled": True})
            self.mini = MiniTrackerWindow(
                self.root,
                get_state=self.ctrl.get_mini_tracker_state,
                set_state=self.ctrl.set_mini_tracker_state,
                get_rows=self._mini_rows,
                get_alerts=self._mini_alerts,
                acknowledge=self.ctrl.notifier.acknowledge_latest,
                on_closed=self._on_mini_closed,
                get_alert_tooltip=self._mini_alert_tooltip,
                on_row_double_click=self.open_stock_editor,
                hidden=self.hidden,
                on_open_inbox=self.open_alert_inbox,
                get_unacked_count=self._unacked_count,
                on_open_chart=self.open_chart,
                alpha=float(self.look.get("opacity", 0.92)),
            )
            if callable(getattr(self.mini, "apply_look", None)):
                self.mini.apply_look(self.look)
        self.refresh()

    def _on_mini_closed(self):
        self.mini = None
        self.refresh()

    def _refresh_mini(self):
        if self.hidden:
            return
        if self.mini is not None and self.mini.winfo_exists():
            self.mini.refresh()

    def _mini_rows(self) -> list[dict]:
        flashing = self.flashing()
        now = self.now_fn()
        sess = self.ctrl.session(now)
        active_sess = (sess.name == "REGULAR")
        range_lbl = "PH Range" if sess.name == "PRE" else "Day Range"
        rv_by_sym = {rv.symbol: rv for rv in self.ctrl.row_views(now)}
        tf_on = self._tick_flash_enabled()
        out = []
        for s in self.ctrl.wl.symbols:
            row = self.ctrl.rows.get(s.symbol)
            rv = rv_by_sym.get(s.symbol)
            t = row.tick if row else None
            last_reg = (self.ctrl.engine.state.get("last_regular") or {}).get(s.symbol) if isinstance(getattr(self.ctrl, "engine", None), object) and isinstance(getattr(self.ctrl.engine, "state", None), dict) else None
            if not isinstance(last_reg, dict):
                last_reg = {}
            price = None
            if t and t.price is not None:
                try:
                    tp = float(t.price)
                    if math.isfinite(tp) and tp > 0:
                        price = tp
                except (TypeError, ValueError):
                    price = None
            if price is None:
                for cand in (
                    getattr(row, "ah_price", None) if row else None,
                    getattr(row, "reg_price", None) if row else None,
                    getattr(row, "pre_price", None) if row else None,
                    last_reg.get("price"),
                ):
                    if cand is not None:
                        try:
                            cp = float(cand)
                            if math.isfinite(cp) and cp > 0:
                                price = cp
                                break
                        except (TypeError, ValueError):
                            pass
            pct = None
            if price is not None:
                if t and t.price is not None and t.price > 0 and t.change_pct is not None:
                    try:
                        cp = float(t.change_pct)
                        if math.isfinite(cp):
                            pct = cp
                    except (TypeError, ValueError):
                        pct = None
                elif t and t.price is not None and t.price > 0 and t.prev_close and t.prev_close > 0:
                    try:
                        cp = float((t.price - t.prev_close) / t.prev_close * 100)
                        if math.isfinite(cp):
                            pct = cp
                    except (TypeError, ValueError, ArithmeticError):
                        pct = None
                elif last_reg.get("prev_close"):
                    try:
                        pc_f = float(last_reg["prev_close"])
                        if math.isfinite(pc_f) and pc_f > 0:
                            cp = (price - pc_f) / pc_f * 100.0
                            if math.isfinite(cp):
                                pct = cp
                    except (TypeError, ValueError, ZeroDivisionError):
                        pct = None
            day_lo = rv.day_low if rv is not None else None
            day_hi = rv.day_high if rv is not None else None
            alert_badge = "ALERT" if s.symbol in flashing else None
            disp_fn = getattr(self.ctrl, "display_name_for", None)
            comp_name = disp_fn(s.symbol) if callable(disp_fn) else s.nickname
            rv_col = rv.color if rv is not None else "neutral"
            out.append({
                "symbol": s.symbol,
                "company_name": comp_name,
                "price": price,
                "change_pct": pct,
                "category": s.category,
                "alert": alert_badge,
                "flashing": s.symbol in flashing,
                "color": rv_col,
                "stale": rv_col == "amber",
                "day_low": day_lo,
                "day_high": day_hi,
                "range_label": range_lbl,
                "earnings_text": self._earnings_summary(s.symbol, now),
                "session_active": active_sess,
                "tick_flash_enabled": tf_on,
            })
        return out

    def _mini_alerts(self) -> tuple[int, str]:
        latest = getattr(self.ctrl.notifier, "_latest", None)
        if latest and not latest.get("acked"):
            prio = latest.get("priority", "HIGH")
            level = "critical" if prio == "HIGH" else "warn"
            return int(latest.get("count", 1)), level
        return 0, "warn"

    def _mini_alert_tooltip(self) -> str:
        latest = getattr(self.ctrl.notifier, "_latest", None)
        if latest and not latest.get("acked"):
            return str(latest.get("text") or "")
        return ""