"""3-tab Help & Quick Guide panel and thin modal wrapper for Stock Alert Widget."""
from __future__ import annotations

import os
import subprocess
import tkinter as tk
from typing import Callable, Optional

from ui.common import (ACCENT, AMBER, BG, BG2, BTN, DIM, FG, GREEN, MUTED, RED,
                       button, label, set_transient_if_mapped)
from ui.editor import place_near_widget

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

_TAB_ORDER = (
    ("basics", "Basics"),
    ("controls", "Clicks & Shortcuts"),
    ("sessions", "Sessions & Alerts"),
)

_CARD_BORDER = "#383838"
_KEYCAP_BG = "#18181B"
_KEYCAP_BORDER = "#4B5563"
_SMALL_FONT = ("Segoe UI", 9)
_SMALL_BOLD = ("Segoe UI", 9, "bold")
_KEYCAP_FONT = ("Segoe UI", 9, "bold")


class HelpPanel(tk.Frame):
    """3-tab plain-English Quick Guide panel: Basics, Clicks & Shortcuts, Sessions & Alerts."""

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
        super().__init__(parent, bg=BG)
        self.ctrl = ctrl
        self._on_open_settings = on_open_settings
        self._open_folder_fn = open_folder_fn
        self._on_close = on_close
        self._show_header_back = bool(show_header_back)
        self._on_size_change = on_size_change
        self._ready = False
        self._active_tab = "basics"
        self._tab_btns: dict[str, tuple[tk.Button, tk.Frame]] = {}
        self._tab_frames: dict[str, tk.Frame] = {}
        self.btn_back: Optional[tk.Button] = None

        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=14, pady=(6, 3))
        if self._show_header_back:
            hdr_row = tk.Frame(top, bg=BG)
            hdr_row.pack(fill="x")
            self.btn_back = button(hdr_row, back_label, self._close, bg=BTN, pady=2)
            self.btn_back.pack(side="left", padx=(0, 8))
            label(hdr_row, "? Help & Quick Guide", fg=FG, bold=True, bg=BG).pack(side="left")
        else:
            label(top, "? Help & Quick Guide", fg=FG, bold=True, bg=BG).pack(anchor="w")
        tk.Label(
            top,
            text="Simple guide to using your desktop stock widget.",
            fg=MUTED,
            bg=BG,
            font=_SMALL_FONT,
            anchor="w",
        ).pack(anchor="w", pady=(1, 0))

        # ---- 3-Tab Bar ----
        tab_bar = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground=_CARD_BORDER)
        tab_bar.pack(fill="x", padx=14, pady=(0, 5))
        for key, title in _TAB_ORDER:
            cell = tk.Frame(tab_bar, bg=BG2)
            cell.pack(side="left", fill="x", expand=True)
            btn = tk.Button(
                cell,
                text=title,
                command=lambda k=key: self.select_tab(k),
                bg=BG2,
                fg=MUTED,
                activebackground="#35353A",
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=10,
                pady=5,
                font=_SMALL_BOLD,
                cursor="hand2",
            )
            btn.pack(fill="x")
            bar = tk.Frame(cell, bg=BG2, height=2)
            bar.pack(fill="x")
            self._tab_btns[key] = (btn, bar)

        self._tab_body = tk.Frame(self, bg=BG)
        self._tab_body.pack(fill="both", expand=True, padx=14, pady=(0, 4))
        self._tab_canvas = tk.Canvas(self._tab_body, bg=BG, highlightthickness=0, bd=0)
        self._tab_sb = tk.Scrollbar(self._tab_body, orient="vertical", command=self._tab_canvas.yview)
        self._tab_canvas.configure(yscrollcommand=self._tab_sb.set)
        self._tab_canvas.pack(side="left", fill="both", expand=True)
        self._tab_inner = tk.Frame(self._tab_canvas, bg=BG)
        self._tab_win_id = self._tab_canvas.create_window((0, 0), window=self._tab_inner, anchor="nw")
        self._tab_canvas.bind("<Configure>", self._on_canvas_configure)
        self.bind("<MouseWheel>", self.on_mousewheel)
        for key, _title in _TAB_ORDER:
            self._tab_frames[key] = tk.Frame(self._tab_inner, bg=BG)

        self._build_basics_tab()
        self._build_controls_tab()
        self._build_sessions_tab()

        self._tab_inner.update_idletasks()
        base_w = max((f.winfo_reqwidth() for f in self._tab_frames.values()), default=600)
        self._tab_base_w = max(560, base_w)
        self._tab_canvas.config(width=self._tab_base_w)
        self._tab_canvas.itemconfigure(self._tab_win_id, width=self._tab_base_w)

        # ---- Footer ----
        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=14, pady=(2, 6))
        self.btn_open_settings: Optional[tk.Button] = None
        if callable(self._on_open_settings):
            self.btn_open_settings = button(foot, "⚙ Open Settings", self._open_settings, bg=BTN)
            self.btn_open_settings.pack(side="left", padx=(0, 6))
        self.btn_open_folder = button(foot, "Open Data Folder", self._open_data_folder, bg=BTN)
        self.btn_open_folder.pack(side="left", padx=(0, 8))
        self.lbl_status = tk.Label(
            foot, text="", fg=MUTED, bg=BG, font=_SMALL_FONT, anchor="w", wraplength=240, justify="left"
        )
        close_txt = "Done" if self._show_header_back else "Close"
        self.btn_close = button(foot, close_txt, self._close, bg=ACCENT)
        self.btn_close.pack(side="right")
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.select_tab(initial_tab)
        self.update_idletasks()
        self.sync_scroll_viewport()
        self._ready = True

    # ---- Layout Helpers --------------------------------------------------------------------
    def _card(self, parent: tk.Frame, title: str, *, last: bool = False) -> tk.Frame:
        card = tk.Frame(parent, bg=BG2, highlightthickness=1, highlightbackground=_CARD_BORDER)
        card.pack(fill="x", pady=(0, 2 if last else 5))
        label(card, title, fg=FG, bold=True, bg=BG2).pack(anchor="w", padx=12, pady=(5, 2))
        return card

    @staticmethod
    def _bullet(card: tk.Frame, text: str, *, fg: str = "#D4D4D8", bottom_pad: int = 2) -> None:
        tk.Label(
            card,
            text=f"• {text}",
            bg=BG2,
            fg=fg,
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=585,
        ).pack(fill="x", padx=12, pady=(0, bottom_pad))

    @staticmethod
    def _grid_body(card: tk.Frame, *, stretch_col: int = 1, bottom_pad: int = 5) -> tk.Frame:
        body = tk.Frame(card, bg=BG2)
        body.pack(fill="x", padx=12, pady=(0, bottom_pad))
        body.columnconfigure(stretch_col, weight=1)
        return body

    @staticmethod
    def _kv_row(
        body: tk.Frame,
        row_idx: int,
        title: str,
        desc: str,
        *,
        title_fg: str = "#93C5FD",
        bottom_pad: int = 2,
    ) -> None:
        tk.Label(
            body,
            text=title,
            bg=BG2,
            fg=title_fg,
            font=_SMALL_BOLD,
            anchor="nw",
            justify="left",
        ).grid(row=row_idx, column=0, sticky="nw", padx=(0, 12), pady=(0, bottom_pad))
        tk.Label(
            body,
            text=desc,
            bg=BG2,
            fg="#D4D4D8",
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=455,
        ).grid(row=row_idx, column=1, sticky="w", pady=(0, bottom_pad))

    @staticmethod
    def _key_row(body: tk.Frame, row_idx: int, keycap: str, desc: str, *, bottom_pad: int = 2) -> None:
        tk.Label(
            body,
            text=keycap,
            bg=_KEYCAP_BG,
            fg="#F8FAFC",
            font=_KEYCAP_FONT,
            padx=6,
            pady=1,
            highlightthickness=1,
            highlightbackground=_KEYCAP_BORDER,
        ).grid(row=row_idx, column=0, sticky="w", padx=(0, 12), pady=(0, bottom_pad))
        tk.Label(
            body,
            text=desc,
            bg=BG2,
            fg="#D4D4D8",
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=455,
        ).grid(row=row_idx, column=1, sticky="w", pady=(0, bottom_pad))

    @staticmethod
    def _pill_row(
        body: tk.Frame,
        row_idx: int,
        badge: str,
        badge_bg: str,
        badge_fg: str,
        desc: str,
        *,
        bottom_pad: int = 2,
    ) -> None:
        tk.Label(
            body,
            text=badge,
            bg=badge_bg,
            fg=badge_fg,
            font=_SMALL_BOLD,
            padx=8,
            pady=1,
        ).grid(row=row_idx, column=0, sticky="w", padx=(0, 10), pady=(0, bottom_pad))
        tk.Label(
            body,
            text=desc,
            bg=BG2,
            fg="#D4D4D8",
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=515,
        ).grid(row=row_idx, column=1, sticky="w", pady=(0, bottom_pad))

    @staticmethod
    def _dot_row(
        body: tk.Frame,
        row_idx: int,
        color: str,
        name: str,
        desc: str,
        *,
        bottom_pad: int = 1,
    ) -> None:
        tk.Label(body, text="●", bg=BG2, fg=color, font=("Segoe UI", 10, "bold")).grid(
            row=row_idx, column=0, sticky="w", padx=(0, 6), pady=(0, bottom_pad)
        )
        tk.Label(body, text=name, bg=BG2, fg=FG, font=_SMALL_BOLD, anchor="w").grid(
            row=row_idx, column=1, sticky="w", padx=(0, 10), pady=(0, bottom_pad)
        )
        tk.Label(
            body,
            text=desc,
            bg=BG2,
            fg="#D4D4D8",
            font=_SMALL_FONT,
            anchor="w",
            justify="left",
            wraplength=500,
        ).grid(row=row_idx, column=2, sticky="w", pady=(0, bottom_pad))

    # ---- Tab 1: Basics ---------------------------------------------------------------------
    def _build_basics_tab(self) -> None:
        tab = self._tab_frames["basics"]

        c1 = self._card(tab, "What This Widget Does")
        self._bullet(c1, "Stays quietly on your desktop behind open windows so it never blocks your work.")
        self._bullet(c1, "Monitors your US stocks in Pre-Market, Regular Hours, and After-Hours.")
        self._bullet(c1, "Alert-only tool: it never connects to a broker and never places trades.", bottom_pad=6)

        c2 = self._card(tab, "The 3 Views")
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

        c3 = self._card(tab, "Top-Right Header Icons")
        g3 = self._grid_body(c3, bottom_pad=4)
        self._kv_row(g3, 0, "Calendar (📅)", "2-Week Earnings & US/India IPO Calendar (Esc = back, ⤢ = pop out).", bottom_pad=1)
        self._kv_row(g3, 1, "Filter (funnel)", "Choose which stocks appear on the Main Widget (hidden stocks still fire alerts).", bottom_pad=1)
        self._kv_row(g3, 2, "Bell (🔔)", "Opens the Alerts Inbox for alerts triggered while you were away.", bottom_pad=1)
        self._kv_row(g3, 3, "Mini switch", "Turns the floating Mini Tracker on or off.", bottom_pad=1)
        self._kv_row(g3, 4, "Gear (⚙)", "Opens Edit Mode.", bottom_pad=0)

        c4 = self._card(tab, "API Keys (First-Time Setup)", last=True)
        self._bullet(
            c4,
            "Live quotes use a free Finnhub API key. Add or manage keys anytime in Settings → Live Feed & Keys "
            "(adding more free keys speeds up updates on larger watchlists).",
            bottom_pad=6,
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
            "See the Day / Pre-Market Range bar, open a chart, edit alerts, or filter stocks (works on Main Widget & Mini Tracker).",
        )
        self._kv_row(g1, 1, "Double-click a stock", "Open Edit Mode directly to that stock.")
        self._kv_row(g1, 2, "Drag a row (Edit Mode)", "Reorder your watchlist (press Esc to cancel).")
        self._kv_row(
            g1,
            3,
            "✥ Move (Edit Mode)",
            "Drag the Main Widget anywhere on any monitor (Reset position snaps it back).",
            bottom_pad=0,
        )

        c2 = self._card(tab, "Keyboard Shortcuts (Work Anywhere)", last=True)
        g2 = self._grid_body(c2, bottom_pad=3)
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
            bg=BG2,
            fg=MUTED,
            font=_SMALL_FONT,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(1, 5))

    # ---- Tab 3: Sessions & Alerts ----------------------------------------------------------
    def _build_sessions_tab(self) -> None:
        tab = self._tab_frames["sessions"]

        c1 = self._card(tab, "Market Sessions")
        g1 = self._grid_body(c1, bottom_pad=4)
        self._pill_row(
            g1,
            0,
            "PH",
            "#78350F",
            "#FDE68A",
            "Pre-Market (4:00–9:30 AM ET): Early trading before the bell; right-click shows the Pre-Market (PH) Range.",
        )
        self._pill_row(
            g1,
            1,
            "RH",
            "#14532D",
            "#86EFAC",
            "Regular Hours (9:30 AM–4:00 PM ET): Main market with ~1-second live updates and brief green/red price flashes.",
        )
        self._pill_row(
            g1,
            2,
            "AH",
            "#312E81",
            "#C7D2FE",
            "After-Hours (4:00–8:00 PM ET): Evening trading after the closing bell.",
        )
        self._pill_row(
            g1,
            3,
            "Closed",
            "#334155",
            "#E2E8F0",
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
            "Offline, no API key configured, or server problem (hover the top bar for details).",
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
            "Alerts Inbox (🔔): Missed alerts (including while your PC slept) wait in the Inbox with live price comparison plus 1-click Chart and Re-arm.",
            bottom_pad=4,
        )

    # ---- Tab Switching, Scrolling & Actions ------------------------------------------------
    def _on_canvas_configure(self, e) -> None:
        if hasattr(self, "_tab_canvas") and hasattr(self, "_tab_win_id"):
            cw = max(1, int(e.width))
            self._tab_canvas.itemconfigure(self._tab_win_id, width=cw)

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
        try:
            self._tab_inner.update_idletasks()
            active = self._tab_frames.get(self._active_tab)
            req_w = max(getattr(self, "_tab_base_w", 580), self._tab_inner.winfo_reqwidth())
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
            self._tab_canvas.config(width=req_w, height=vis_h, scrollregion=(0, 0, req_w, req_h))
            self._tab_canvas.itemconfigure(self._tab_win_id, width=req_w)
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
            btn, bar = self._tab_btns[k]
            if k == key:
                frame.pack(fill="both", expand=True)
                btn.config(bg="#2B2B30", fg="#FFFFFF")
                bar.config(bg=ACCENT)
            else:
                frame.pack_forget()
                btn.config(bg=BG2, fg=MUTED)
                bar.config(bg=BG2)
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
        super().__init__(parent, bg=BG)
        self._closing = False
        self._ready = False

        self.title("Help & Quick Guide — Stock Alert Widget")
        self.configure(bg=BG)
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
