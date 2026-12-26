"""3-tab Help & Quick Guide Command Bento panel and thin modal wrapper for Stock Alert Widget."""
from __future__ import annotations

import os
import subprocess
import tkinter as tk
from typing import Callable, Optional

from ui.common import (
    ACCENT_FG,
    AMBER,
    BORDER,
    BORDER_CTRL,
    BORDER_INSET,
    DIM,
    FG,
    FG_SECONDARY,
    FONT_B,
    FONT_SM_B,
    FONT_XS,
    FONT_XS_B,
    GREEN,
    MUTED,
    RED,
    SURFACE_CARD,
    SURFACE_CTRL,
    SURFACE_DOCK,
    SURFACE_HOVER,
    SURFACE_INSET,
    SURFACE_SHELL,
    badge_label,
    divider,
    label,
    mono_font,
    pill_button,
    set_transient_if_mapped,
    ui_font,
)
from ui.editor import place_near_widget
from ui.icons import get_icon

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

_TAB_ORDER = (
    ("basics", "Basics"),
    ("controls", "Clicks & Shortcuts"),
    ("sessions", "Sessions & Alerts"),
)

_SMALL_FONT = ui_font(9)
_SMALL_BOLD = ui_font(9, bold=True)


def _strip_back_arrow(text: str) -> str:
    cleaned = str(text or "").lstrip("←").strip()
    return cleaned or "Back"


class HelpPanel(tk.Frame):
    """3-tab plain-English Command Bento Quick Guide panel: Basics, Clicks & Shortcuts, Sessions & Alerts."""

    def __init__(
        self,
        parent,
        ctrl=None,
        *,
        initial_tab: str = "basics",
        on_open_settings: Optional[Callable[[], None]] = None,
        open_folder_fn: Optional[Callable[[str], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
        back_label: str = "← Edit Mode",
        show_header_back: bool = True,
        on_size_change: Optional[Callable[[], None]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self.ctrl = ctrl
        self._on_open_settings = on_open_settings
        self._open_folder_fn = open_folder_fn
        self._on_close = on_close
        self._show_header_back = bool(show_header_back)
        self._on_size_change = on_size_change
        self._ready = False
        self._active_tab = "basics"
        self._last_max_body_h: Optional[int] = None
        self._wrap_labels: list[tuple[tk.Label, int]] = []
        self._tab_btns: dict[str, tk.Button] = {}
        self._tab_frames: dict[str, tk.Frame] = {}
        self.btn_back: Optional[tk.Button] = None
        self._icon_refs: list[tk.PhotoImage] = []

        self._ico_back = get_icon("arrow_left", tone="secondary", size=12, master=self)
        self._ico_help = get_icon("help", tone="accent_fg", size=14, master=self)
        self._ico_settings = get_icon("settings", tone="secondary", size=12, master=self)
        self._ico_folder = get_icon("folder_open", tone="secondary", size=12, master=self)
        self._icon_refs.extend([self._ico_back, self._ico_help, self._ico_settings, self._ico_folder])

        # ---- Header Dock ----
        hdr = tk.Frame(self, bg=SURFACE_DOCK, padx=14, pady=6)
        hdr.pack(fill="x")
        hdr_row = tk.Frame(hdr, bg=SURFACE_DOCK)
        hdr_row.pack(fill="x")
        if self._show_header_back:
            self.btn_back = pill_button(
                hdr_row,
                _strip_back_arrow(back_label),
                self._close,
                image=self._ico_back,
                padx=8,
                pady=2,
                font=FONT_SM_B,
            )
            self.btn_back.pack(side="left", padx=(0, 10))
        ico_lbl = tk.Label(hdr_row, image=self._ico_help, bg=SURFACE_DOCK, bd=0)
        ico_lbl._icon_ref = self._ico_help
        ico_lbl.pack(side="left", padx=(0, 5))
        label(hdr_row, "Help & Quick Guide", fg=FG, bold=True, bg=SURFACE_DOCK, font=FONT_B).pack(side="left")
        tk.Label(
            hdr_row,
            text="Simple guide to using your desktop stock widget.",
            fg=MUTED,
            bg=SURFACE_DOCK,
            font=FONT_XS,
            anchor="e",
        ).pack(side="right")

        divider(self, color=BORDER).pack(fill="x")

        # ---- Segmented 3-Tab Bar ----
        tab_wrap = tk.Frame(self, bg=SURFACE_SHELL)
        tab_wrap.pack(fill="x", padx=14, pady=(6, 5))
        tab_bar = tk.Frame(
            tab_wrap,
            bg=SURFACE_INSET,
            padx=3,
            pady=3,
            highlightthickness=1,
            highlightbackground=BORDER_INSET,
            highlightcolor=BORDER_INSET,
        )
        tab_bar.pack(fill="x")
        for idx, (key, title) in enumerate(_TAB_ORDER):
            btn = pill_button(
                tab_bar,
                title,
                lambda k=key: self.select_tab(k),
                active=(key == initial_tab),
                padx=10,
                pady=3,
                font=FONT_SM_B,
            )
            btn.pack(side="left", fill="x", expand=True, padx=(0 if idx == 0 else 3, 0))
            self._tab_btns[key] = btn

        # ---- Scrollable Body ----
        self._tab_body = tk.Frame(self, bg=SURFACE_SHELL)
        self._tab_body.pack(fill="both", expand=True, padx=14, pady=(0, 4))
        self._tab_canvas = tk.Canvas(self._tab_body, bg=SURFACE_SHELL, highlightthickness=0, bd=0)
        self._tab_sb = tk.Scrollbar(
            self._tab_body,
            orient="vertical",
            command=self._tab_canvas.yview,
            bg=SURFACE_CTRL,
            troughcolor=SURFACE_SHELL,
            activebackground=SURFACE_HOVER,
            highlightthickness=0,
            bd=0,
        )
        self._tab_canvas.configure(yscrollcommand=self._tab_sb.set)
        self._tab_canvas.pack(side="left", fill="both", expand=True)
        self._tab_inner = tk.Frame(self._tab_canvas, bg=SURFACE_SHELL)
        self._tab_win_id = self._tab_canvas.create_window((0, 0), window=self._tab_inner, anchor="nw")
        self._tab_canvas.bind("<Configure>", self._on_canvas_configure)
        self.bind("<MouseWheel>", self.on_mousewheel)
        for key, _title in _TAB_ORDER:
            self._tab_frames[key] = tk.Frame(self._tab_inner, bg=SURFACE_SHELL)

        self._build_basics_tab()
        self._build_controls_tab()
        self._build_sessions_tab()

        self._tab_inner.update_idletasks()
        base_w = max((f.winfo_reqwidth() for f in self._tab_frames.values()), default=580)
        self._tab_base_w = max(560, min(640, base_w))
        self._tab_canvas.config(width=self._tab_base_w)
        self._tab_canvas.itemconfigure(self._tab_win_id, width=self._tab_base_w)

        # ---- Footer Dock ----
        divider(self, color=BORDER).pack(fill="x")
        foot = tk.Frame(self, bg=SURFACE_DOCK, padx=14, pady=6)
        foot.pack(fill="x")
        self.btn_open_settings: Optional[tk.Button] = None
        if callable(self._on_open_settings):
            self.btn_open_settings = pill_button(
                foot,
                "Open Settings",
                self._open_settings,
                image=self._ico_settings,
                padx=9,
                pady=3,
                font=FONT_SM_B,
            )
            self.btn_open_settings.pack(side="left", padx=(0, 6))
        self.btn_open_folder = pill_button(
            foot,
            "Open Data Folder",
            self._open_data_folder,
            image=self._ico_folder,
            padx=9,
            pady=3,
            font=FONT_SM_B,
        )
        self.btn_open_folder.pack(side="left", padx=(0, 8))
        self.lbl_status = tk.Label(
            foot,
            text="",
            fg=MUTED,
            bg=SURFACE_DOCK,
            font=FONT_XS,
            anchor="w",
            wraplength=220,
            justify="left",
        )
        close_txt = "Done" if self._show_header_back else "Close"
        self.btn_close = pill_button(foot, close_txt, self._close, primary=True, padx=12, pady=3, font=FONT_SM_B)
        self.btn_close.pack(side="right")
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.select_tab(initial_tab)
        self.update_idletasks()
        self.sync_scroll_viewport()
        self._ready = True

    # ---- Layout Helpers --------------------------------------------------------------------
    def _card(self, parent: tk.Frame, title: str, *, last: bool = False) -> tk.Frame:
        card = tk.Frame(
            parent,
            bg=SURFACE_CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
        )
        card.pack(fill="x", pady=(0, 2 if last else 5))
        label(card, title, fg=FG, bold=True, bg=SURFACE_CARD, font=_SMALL_BOLD).pack(
            anchor="w", padx=12, pady=(4, 2)
        )
        return card

    def _bullet(self, card: tk.Frame, text: str, *, fg: str = FG_SECONDARY, bottom_pad: int = 2) -> None:
        lbl = tk.Label(
            card,
            text=f"• {text}",
            bg=SURFACE_CARD,
            fg=fg,
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=565,
        )
        lbl.pack(fill="x", padx=12, pady=(0, bottom_pad))
        self._wrap_labels.append((lbl, 28))

    @staticmethod
    def _grid_body(card: tk.Frame, *, stretch_col: int = 1, bottom_pad: int = 4) -> tk.Frame:
        body = tk.Frame(card, bg=SURFACE_CARD)
        body.pack(fill="x", padx=12, pady=(0, bottom_pad))
        body.columnconfigure(stretch_col, weight=1)
        return body

    def _kv_row(
        self,
        body: tk.Frame,
        row_idx: int,
        title: str,
        desc: str,
        *,
        title_fg: str = ACCENT_FG,
        bottom_pad: int = 2,
    ) -> None:
        tk.Label(
            body,
            text=title,
            bg=SURFACE_CARD,
            fg=title_fg,
            font=_SMALL_BOLD,
            anchor="nw",
            justify="left",
        ).grid(row=row_idx, column=0, sticky="nw", padx=(0, 12), pady=(0, bottom_pad))
        lbl = tk.Label(
            body,
            text=desc,
            bg=SURFACE_CARD,
            fg=FG_SECONDARY,
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=430,
        )
        lbl.grid(row=row_idx, column=1, sticky="w", pady=(0, bottom_pad))
        self._wrap_labels.append((lbl, 185))

    def _key_row(self, body: tk.Frame, row_idx: int, keycap: str, desc: str, *, bottom_pad: int = 2) -> None:
        tk.Label(
            body,
            text=keycap,
            bg=SURFACE_CTRL,
            fg=FG,
            font=mono_font(8, bold=True, master=self),
            padx=6,
            pady=1,
            highlightthickness=1,
            highlightbackground=BORDER_CTRL,
            highlightcolor=BORDER_CTRL,
        ).grid(row=row_idx, column=0, sticky="w", padx=(0, 12), pady=(0, bottom_pad))
        lbl = tk.Label(
            body,
            text=desc,
            bg=SURFACE_CARD,
            fg=FG_SECONDARY,
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=410,
        )
        lbl.grid(row=row_idx, column=1, sticky="w", pady=(0, bottom_pad))
        self._wrap_labels.append((lbl, 200))

    def _pill_row(
        self,
        body: tk.Frame,
        row_idx: int,
        badge: str,
        tone: str,
        desc: str,
        *,
        bottom_pad: int = 2,
    ) -> None:
        badge_label(body, badge, tone=tone, font=FONT_XS_B, padx=7, pady=1).grid(
            row=row_idx, column=0, sticky="w", padx=(0, 10), pady=(0, bottom_pad)
        )
        lbl = tk.Label(
            body,
            text=desc,
            bg=SURFACE_CARD,
            fg=FG_SECONDARY,
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=505,
        )
        lbl.grid(row=row_idx, column=1, sticky="w", pady=(0, bottom_pad))
        self._wrap_labels.append((lbl, 110))

    def _dot_row(
        self,
        body: tk.Frame,
        row_idx: int,
        color: str,
        name: str,
        desc: str,
        *,
        bottom_pad: int = 1,
    ) -> None:
        dot = tk.Canvas(body, width=10, height=10, bg=SURFACE_CARD, highlightthickness=0, bd=0)
        dot.create_oval(1, 1, 9, 9, fill=color, outline="")
        dot.grid(row=row_idx, column=0, sticky="w", padx=(0, 6), pady=(0, bottom_pad))
        tk.Label(body, text=name, bg=SURFACE_CARD, fg=FG, font=_SMALL_BOLD, anchor="w").grid(
            row=row_idx, column=1, sticky="w", padx=(0, 10), pady=(0, bottom_pad)
        )
        lbl = tk.Label(
            body,
            text=desc,
            bg=SURFACE_CARD,
            fg=FG_SECONDARY,
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=490,
        )
        lbl.grid(row=row_idx, column=2, sticky="w", pady=(0, bottom_pad))
        self._wrap_labels.append((lbl, 125))

    # ---- Tab 1: Basics ---------------------------------------------------------------------
    def _build_basics_tab(self) -> None:
        tab = self._tab_frames["basics"]

        c1 = self._card(tab, "What This Widget Does")
        self._bullet(c1, "Stays quietly on your desktop behind open windows so it never blocks your work.")
        self._bullet(c1, "Monitors your US stocks in Pre-Market, Regular Hours, and After-Hours.")
        self._bullet(c1, "Alert-only tool: it never connects to a broker and never places trades.", bottom_pad=5)

        c2 = self._card(tab, "Workspace Views")
        g2 = self._grid_body(c2)
        self._kv_row(g2, 0, "Main Widget", "Your full desktop watchlist pinned to your wallpaper.")
        self._kv_row(g2, 1, "Mini Tracker", "A small always-on-top corner strip for quick glances over other apps.")
        self._kv_row(
            g2,
            2,
            "Edit Mode",
            "Add, remove, or reorder stocks, set price alerts, change settings, or move the widget.",
            bottom_pad=0,
        )

        c3 = self._card(tab, "Bottom Dock Icons")
        g3 = self._grid_body(c3, bottom_pad=4)
        self._kv_row(g3, 0, "Calendar", "2-Week Earnings & US/India IPO Calendar (Esc = back, Pop out).", bottom_pad=1)
        self._kv_row(g3, 1, "Filter", "Choose which stocks appear on the Main Widget (hidden stocks still fire alerts).", bottom_pad=1)
        self._kv_row(g3, 2, "Bell", "Opens the Alerts Inbox for alerts triggered while you were away.", bottom_pad=1)
        self._kv_row(g3, 3, "Mini switch", "Turns the floating Mini Tracker on or off.", bottom_pad=1)
        self._kv_row(g3, 4, "Gear", "Opens Edit Mode.", bottom_pad=0)

        c4 = self._card(tab, "API Keys (First-Time Setup)", last=True)
        self._bullet(
            c4,
            "Live quotes use a free Finnhub API key. Add or manage keys anytime in Settings → Live Feed & Keys "
            "(adding more free keys speeds up updates on larger watchlists).",
            bottom_pad=5,
        )

    # ---- Tab 2: Clicks & Shortcuts ---------------------------------------------------------
    def _build_controls_tab(self) -> None:
        tab = self._tab_frames["controls"]

        c1 = self._card(tab, "Mouse Actions")
        g1 = self._grid_body(c1)
        self._kv_row(
            g1,
            0,
            "Right-click a stock",
            "See the Day / Pre-Market Range bar, open a chart, edit alerts, or filter stocks (Main Widget & Mini Tracker).",
        )
        self._kv_row(g1, 1, "Double-click a stock", "Open Edit Mode directly to that stock.")
        self._kv_row(g1, 2, "Drag a row (Edit Mode)", "Reorder your watchlist (press Esc to cancel).")
        self._kv_row(
            g1,
            3,
            "Move (Edit Mode)",
            "Drag the Main Widget anywhere on any monitor (Reset position snaps it back).",
            bottom_pad=0,
        )

        c2 = self._card(tab, "Keyboard Shortcuts (Work Anywhere)", last=True)
        g2 = self._grid_body(c2, bottom_pad=2)
        shortcuts = (
            ("Alt + W (hold)", "Peek the Main Widget over all open windows (works even when hidden)."),
            ("Alt + Shift + H", "Hide or show both widgets for instant privacy (alerts keep running)."),
            ("Alt + Shift + T", "Turn the floating Mini Tracker on or off."),
            ("Alt + Shift + W", "Open or close Edit Mode."),
            ("Alt + A", "Acknowledge the latest alert (stops repeating alarms)."),
            ("Alt + M", "Mute or unmute alert sounds and Windows notifications."),
            ("Ctrl + Alt + Shift + R", "Restart the widget cleanly."),
            ("Ctrl + Alt + Shift + Q", "Quit the widget completely."),
            ("Ctrl + Alt + S", "Launch the widget when it is closed (toggleable in Settings)."),
        )
        for idx, (cap, desc) in enumerate(shortcuts):
            self._key_row(g2, idx, cap, desc, bottom_pad=2)
        tk.Label(
            c2,
            text="Tip: Press Esc inside Edit Mode (or wait 60s) to return to the desktop view.",
            bg=SURFACE_CARD,
            fg=MUTED,
            font=FONT_XS,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(1, 4))

    # ---- Tab 3: Sessions & Alerts ----------------------------------------------------------
    def _build_sessions_tab(self) -> None:
        tab = self._tab_frames["sessions"]

        c1 = self._card(tab, "Market Sessions")
        g1 = self._grid_body(c1, bottom_pad=4)
        self._pill_row(
            g1,
            0,
            "PH",
            "amber",
            "Pre-Market (4:00–9:30 AM ET): Early trading before the bell; right-click shows the Pre-Market (PH) Range.",
        )
        self._pill_row(
            g1,
            1,
            "RH",
            "green",
            "Regular Hours (9:30 AM–4:00 PM ET): Main market with ~1-second live updates and brief green/red price flashes.",
        )
        self._pill_row(
            g1,
            2,
            "AH",
            "accent",
            "After-Hours (4:00–8:00 PM ET): Evening trading after the closing bell.",
        )
        self._pill_row(
            g1,
            3,
            "Closed",
            "neutral",
            "Overnight, weekends & US holidays: Calm silver prices showing the last trading session.",
            bottom_pad=0,
        )

        c2 = self._card(tab, "Status Dot Colors")
        g2 = self._grid_body(c2, stretch_col=2, bottom_pad=4)
        self._dot_row(g2, 0, GREEN, "Green", "Live and updating normally (pulses gently when fresh data arrives).")
        self._dot_row(g2, 1, AMBER, "Amber", "Reconnecting, delayed, or an API key is cooling down.")
        self._dot_row(
            g2,
            2,
            RED,
            "Red",
            "Offline, no API key configured, or server problem (hover the bottom dock for details).",
            bottom_pad=0,
        )

        c3 = self._card(tab, "How Alerts Work", last=True)
        self._bullet(
            c3,
            "Price & % Alerts: Click any stock in Edit Mode to set Crossing, Above/Below, Channel, or Moving alerts (LOW, MEDIUM, HIGH, or CUSTOM).",
            bottom_pad=1,
        )
        self._bullet(
            c3,
            "Approaching Alerts: Optional early heads-up (1%–3%) before your target hits — configure in Settings → Alerts & Sound.",
            bottom_pad=1,
        )
        self._bullet(
            c3,
            "Watchlist Earnings Reminders: Heads-up 1 day before & day of — configurable in Settings → Alerts & Sound.",
            bottom_pad=1,
        )
        self._bullet(
            c3,
            "Alerts Inbox: Missed alerts (including while your PC slept) wait in the Inbox with live price comparison plus 1-click Chart and Re-arm.",
            bottom_pad=4,
        )

    # ---- Tab Switching, Scrolling & Actions ------------------------------------------------
    def _on_canvas_configure(self, e) -> None:
        if hasattr(self, "_tab_canvas") and hasattr(self, "_tab_win_id"):
            cw = max(1, int(e.width))
            self._tab_canvas.itemconfigure(self._tab_win_id, width=cw)
            self._update_wraplengths(cw)

    def _update_wraplengths(self, cw: int) -> None:
        if cw < 240:
            return
        for lbl, sub in getattr(self, "_wrap_labels", ()):
            try:
                if lbl.winfo_exists():
                    target = max(160, int(cw) - int(sub))
                    if int(float(lbl.cget("wraplength"))) != target:
                        lbl.config(wraplength=target)
            except tk.TclError:
                pass

    def on_mousewheel(self, e) -> str:
        if not getattr(e, "delta", 0) or not hasattr(self, "_tab_canvas"):
            return "break"
        try:
            if not self._tab_sb.winfo_manager():
                return "break"
            steps = int(-e.delta / 120) or (-1 if e.delta > 0 else 1)
            self._tab_canvas.yview_scroll(steps, "units")
        except tk.TclError:
            pass
        return "break"

    def _on_mousewheel(self, e) -> str:
        return self.on_mousewheel(e)

    def sync_scroll_viewport(self, max_body_h: Optional[int] = None) -> None:
        if not hasattr(self, "_tab_canvas") or not self._tab_canvas.winfo_exists():
            return
        if max_body_h is not None:
            self._last_max_body_h = max(120, int(max_body_h))
        elif self._last_max_body_h is not None:
            max_body_h = self._last_max_body_h
        try:
            self._tab_inner.update_idletasks()
            active = self._tab_frames.get(self._active_tab)
            alloc_w = int(self._tab_canvas.winfo_width() or 0)
            req_w = alloc_w if alloc_w > 1 else max(getattr(self, "_tab_base_w", 580), self._tab_inner.winfo_reqwidth())
            req_h = max(1, (active.winfo_reqheight() if active is not None else self._tab_inner.winfo_reqheight()))
            if max_body_h is None:
                top = self.winfo_toplevel()
                l, t, r, b = 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()
                if work_area_for_point is not None:
                    try:
                        x = int(top.winfo_x())
                        y = int(top.winfo_y())
                        wl, wt, wr, wb = work_area_for_point(x + req_w // 2, y + 200)
                        if wr > wl and wb > wt:
                            l, t, r, b = wl, wt, wr, wb
                    except Exception:
                        pass
                max_body_h = max(200, (b - t) - 180)
            vis_h = min(req_h, max(120, int(max_body_h)))
            cfg_kw: dict = {"height": vis_h, "scrollregion": (0, 0, req_w, req_h)}
            if alloc_w <= 1:
                cfg_kw["width"] = req_w
            self._tab_canvas.config(**cfg_kw)
            self._tab_canvas.itemconfigure(self._tab_win_id, width=req_w)
            self._update_wraplengths(req_w)
            if req_h > vis_h:
                if not self._tab_sb.winfo_manager():
                    self._tab_sb.pack(side="right", fill="y")
            else:
                if self._tab_sb.winfo_manager():
                    self._tab_sb.pack_forget()
                self._tab_canvas.yview_moveto(0)
        except tk.TclError:
            pass

    def _sync_scroll_viewport(self, max_body_h: Optional[int] = None) -> None:
        self.sync_scroll_viewport(max_body_h=max_body_h)

    def select_tab(self, tab_key: str) -> None:
        key = tab_key if tab_key in self._tab_frames else "basics"
        self._active_tab = key
        for k, frame in self._tab_frames.items():
            btn = self._tab_btns[k]
            if k == key:
                frame.pack(fill="both", expand=True)
                btn.set_active(True)
            else:
                frame.pack_forget()
                btn.set_active(False)
        self.sync_scroll_viewport()
        if getattr(self, "_ready", False) and callable(self._on_size_change):
            try:
                self._on_size_change()
            except Exception:
                pass

    def _open_settings(self) -> None:
        if callable(self._on_open_settings):
            self._on_open_settings()

    def _open_data_folder(self) -> None:
        folder = str(getattr(getattr(self.ctrl, "store", None), "dir", "") or "")
        if not folder:
            self.lbl_status.config(text="Data folder is unavailable.", fg=DIM)
            return
        try:
            if callable(self._open_folder_fn):
                self._open_folder_fn(folder)
            elif os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", folder])
            self.lbl_status.config(text="", fg=MUTED)
        except Exception as exc:
            self.lbl_status.config(text=str(exc) or "Could not open data folder.", fg=RED)

    def cleanup(self) -> None:
        return None

    def _close(self) -> None:
        self.cleanup()
        if callable(self._on_close):
            self._on_close()
            return
        if self.winfo_exists():
            self.destroy()


class HelpDialog(tk.Toplevel):
    """Thin Toplevel wrapper around HelpPanel preserving the original modal API."""

    def __init__(
        self,
        parent,
        ctrl=None,
        *,
        place_anchor=None,
        initial_tab: str = "basics",
        on_open_settings: Optional[Callable[[], None]] = None,
        open_folder_fn: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self._closing = False
        self._ready = False

        self.title("Help & Quick Guide — Stock Alert Widget")
        self.configure(bg=SURFACE_SHELL)
        self.resizable(False, False)
        set_transient_if_mapped(self, parent)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        self.panel = HelpPanel(
            self,
            ctrl,
            initial_tab=initial_tab,
            on_open_settings=on_open_settings,
            open_folder_fn=open_folder_fn,
            on_close=self._close,
            show_header_back=False,
            on_size_change=self._on_panel_size_change,
        )
        self.panel.pack(fill="both", expand=True)
        self.bind("<MouseWheel>", self.panel.on_mousewheel)

        self.update_idletasks()
        place_near_widget(self, place_anchor or parent)
        self.update_idletasks()
        self.panel.sync_scroll_viewport()
        self.update_idletasks()
        self._clamp_to_work_area()
        self._ready = True
        try:
            self.focus_force()
        except tk.TclError:
            pass

    def _on_panel_size_change(self) -> None:
        if getattr(self, "_ready", False):
            self.update_idletasks()
            self._clamp_to_work_area()

    def _clamp_to_work_area(self) -> None:
        if not self.winfo_exists():
            return
        try:
            w, h = self.winfo_reqwidth(), self.winfo_reqheight()
            x, y = int(self.winfo_x()), int(self.winfo_y())
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            rx, ry = int(self.winfo_rootx()), int(self.winfo_rooty())
            border_w = (rx - x) if rx > x else (8 if os.name == "nt" else 4)
            title_h = (ry - y) if ry > y else (32 if os.name == "nt" else 28)
        except Exception:
            return
        tot_w = w + 2 * border_w
        tot_h = h + title_h + border_w
        l, t, r, b = 0, 0, sw, sh
        if work_area_for_point is not None:
            try:
                wl, wt, wr, wb = work_area_for_point(x + tot_w // 2, y + tot_h // 2)
                if wr > wl and wb > wt:
                    l, t, r, b = wl, wt, wr, wb
            except Exception:
                pass
        cx = max(l, min(x, r - tot_w))
        cy = max(t, min(y, b - tot_h))
        if (cx, cy) != (x, y):
            try:
                self.geometry(f"+{cx}+{cy}")
            except tk.TclError:
                pass

    def __getattr__(self, name: str):
        panel = self.__dict__.get("panel")
        if panel is not None:
            return getattr(panel, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def _active_tab(self):
        return self.panel._active_tab

    @property
    def _tab_btns(self):
        return self.panel._tab_btns

    @property
    def _tab_frames(self):
        return self.panel._tab_frames

    @property
    def _tab_canvas(self):
        return self.panel._tab_canvas

    @property
    def _tab_sb(self):
        return self.panel._tab_sb

    @property
    def _tab_inner(self):
        return self.panel._tab_inner

    @property
    def btn_open_settings(self):
        return self.panel.btn_open_settings

    @property
    def btn_open_folder(self):
        return self.panel.btn_open_folder

    @property
    def btn_close(self):
        return self.panel.btn_close

    @property
    def lbl_status(self):
        return self.panel.lbl_status

    def select_tab(self, tab_key: str) -> None:
        self.panel.select_tab(tab_key)

    def sync_scroll_viewport(self, max_body_h: Optional[int] = None) -> None:
        self.panel.sync_scroll_viewport(max_body_h=max_body_h)

    def on_mousewheel(self, e) -> str:
        return self.panel.on_mousewheel(e)

    def _on_mousewheel(self, e) -> str:
        return self.panel.on_mousewheel(e)

    def _open_settings(self) -> None:
        self.panel._open_settings()

    def _open_data_folder(self) -> None:
        self.panel._open_data_folder()

    def cleanup(self) -> None:
        panel = self.__dict__.get("panel")
        if panel is not None:
            panel.cleanup()

    def _close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.cleanup()
        if self.winfo_exists():
            self.destroy()
