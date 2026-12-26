"""Unified 4-tab Command Bento Settings panel/dialog and First-Run Finnhub API Key setup panel/dialog."""
from __future__ import annotations

import logging
import os
import subprocess
import tkinter as tk
from tkinter import messagebox
from typing import Callable, Optional

log = logging.getLogger("saw.settings")

from charts import (
    CHART_PROVIDER_ORDER,
    CHART_PROVIDERS,
    DEFAULT_CHART_PROVIDER,
    open_chart_url,
)
from config import combine_api_keys
from ui.common import (
    ACCENT,
    ACCENT_FG,
    ACCENT_PILL_BG,
    ACCENT_PILL_BORDER,
    AMBER,
    BORDER,
    BORDER_CTRL,
    BORDER_INSET,
    DIM,
    FG,
    FG_SECONDARY,
    FG_SUBTLE,
    FONT_B,
    FONT_SM,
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
    card_frame,
    divider,
    label,
    menu,
    mono_font,
    pill_button,
    set_transient_if_mapped,
    styled_entry,
    ui_font,
)
from ui.editor import place_near_widget
from ui.icons import get_icon

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

_KEY_SOURCE_TONES = {
    "both": ("Env + Saved", "accent"),
    "environment": ("Env var", "neutral"),
    "config.json": ("Saved in app", "hold"),
}

_TAB_ORDER = (
    ("general", "General"),
    ("alerts", "Alerts & Sound"),
    ("feed", "Live Feed & Keys"),
    ("appearance", "Appearance"),
)


def _strip_back_arrow(text: str) -> str:
    cleaned = str(text or "").lstrip("←").strip()
    return cleaned or "Back"


def _blend_hex(bg_hex: str, fg_hex: str, alpha: float) -> str:
    """Linearly blend fg_hex over bg_hex by alpha in [0, 1]."""
    a = max(0.0, min(1.0, float(alpha)))
    b = bg_hex.lstrip("#")
    f = fg_hex.lstrip("#")
    br, bg_c, bb = int(b[0:2], 16), int(b[2:4], 16), int(b[4:6], 16)
    fr, fg_c, fb = int(f[0:2], 16), int(f[2:4], 16), int(f[4:6], 16)
    r = int(round(br * (1.0 - a) + fr * a))
    g = int(round(bg_c * (1.0 - a) + fg_c * a))
    bl = int(round(bb * (1.0 - a) + fb * a))
    return f"#{r:02X}{g:02X}{bl:02X}"


def _format_cadence_text(cadence: dict | None, total_keys: int) -> str:
    if isinstance(cadence, dict) and cadence.get("is_demo"):
        return "Poll cadence: Demo mode (simulated prices every 15s)"
    if total_keys <= 0 or not isinstance(cadence, dict):
        return "Poll cadence: Waiting for API key"
    rh_s = int(cadence.get("rh_seconds", 15))
    ext_s = int(cadence.get("ext_seconds", rh_s))
    ext_on = bool(cadence.get("extended_hours", True))
    n_stocks = int(cadence.get("stocks", 0))
    stock_lbl = f"{n_stocks} stock{'s' if n_stocks != 1 else ''}"
    if cadence.get("ws_streaming_live"):
        if not ext_on:
            return f"Poll cadence: Live ~1s WebSocket (RH) · Extended Hours off · {rh_s}s REST fallback"
        return f"Poll cadence: Live ~1s WebSocket (RH) · {ext_s}s PH/AH · {rh_s}s REST fallback"
    if cadence.get("ws_enabled") and cadence.get("ws_available"):
        if not ext_on:
            return f"Poll cadence: Hybrid (~1s WS in RH · ~{rh_s}s RH REST · Extended Hours off)"
        return f"Poll cadence: Hybrid (~1s WS in RH · ~{rh_s}s RH / {ext_s}s PH/AH REST)"
    if cadence.get("adaptive"):
        if not ext_on:
            return f"Poll cadence: Adaptive (~{rh_s}s RH · Extended Hours off for {stock_lbl})"
        return f"Poll cadence: Adaptive (~{rh_s}s RH · {ext_s}s PH/AH for {stock_lbl})"
    if not ext_on:
        return f"Poll cadence: Fixed ({rh_s}s · Extended Hours off)"
    return f"Poll cadence: Fixed ({rh_s}s)"


class SettingsPanel(tk.Frame):
    """4-tab Command Bento Settings panel: General, Alerts & Sound, Live Feed & Keys, and Appearance."""

    def __init__(
        self,
        parent,
        ctrl,
        *,
        shortcut_ops=None,
        initial_tab: str = "general",
        on_test_alert: Optional[Callable[[], None]] = None,
        key_validator: Optional[Callable[[str], tuple[bool, str]]] = None,
        on_close: Optional[Callable[[], None]] = None,
        back_label: str = "← Edit Mode",
        show_header_back: bool = True,
        on_size_change: Optional[Callable[[], None]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self.ctrl = ctrl
        if shortcut_ops is None:
            from tools import startup_shortcut as _sc
            shortcut_ops = _sc
        self._ops = shortcut_ops
        self._on_test_alert_cb = on_test_alert
        self._key_validator = key_validator
        self._on_close = on_close
        self._show_header_back = bool(show_header_back)
        self._on_size_change = on_size_change
        self._adding_keys = False
        self._shortcut_busy = False
        self._closed = False
        self._custom_font_size: Optional[int] = None
        self._ready = False
        self._opacity_dirty = False
        self._keys_poll_job: Optional[str] = None
        self._last_max_body_h: Optional[int] = None
        self._keys_struct_sig: Optional[tuple] = None
        self._key_row_refs: list[dict] = []
        self._wrap_labels: list[tuple[tk.Label, int]] = []
        self._active_tab = "general"
        self._tab_btns: dict[str, tk.Button] = {}
        self._tab_frames: dict[str, tk.Frame] = {}
        self.btn_back: Optional[tk.Button] = None
        self._icon_refs: list[tk.PhotoImage] = []

        self._ico_back = get_icon("arrow_left", tone="secondary", size=12, master=self)
        self._ico_settings = get_icon("settings", tone="accent_fg", size=14, master=self)
        self._ico_folder = get_icon("folder_open", tone="secondary", size=12, master=self)
        self._ico_bell = get_icon("bell", tone="amber", size=12, master=self)
        self._ico_key = get_icon("key", tone="white", size=12, master=self)
        self._ico_trash = get_icon("trash", tone="red", size=12, master=self)
        self._icon_refs.extend([
            self._ico_back,
            self._ico_settings,
            self._ico_folder,
            self._ico_bell,
            self._ico_key,
            self._ico_trash,
        ])

        # ---- Header Dock ----
        hdr = tk.Frame(self, bg=SURFACE_DOCK, padx=14, pady=9)
        hdr.pack(fill="x")
        if self._show_header_back:
            self.btn_back = pill_button(
                hdr,
                _strip_back_arrow(back_label),
                self._close,
                image=self._ico_back,
                padx=8,
                pady=3,
                font=FONT_SM_B,
            )
            self.btn_back.pack(side="left", padx=(0, 10))
        ico_lbl = tk.Label(hdr, image=self._ico_settings, bg=SURFACE_DOCK, bd=0)
        ico_lbl._icon_ref = self._ico_settings
        ico_lbl.pack(side="left", padx=(0, 5))
        label(hdr, "Settings", fg=FG, bold=True, bg=SURFACE_DOCK, font=FONT_B).pack(side="left")

        divider(self, color=BORDER).pack(fill="x")

        # ---- Segmented 4-Tab Bar ----
        tab_wrap = tk.Frame(self, bg=SURFACE_SHELL)
        tab_wrap.pack(fill="x", padx=14, pady=(10, 8))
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
                padx=8,
                pady=4,
                font=FONT_SM_B,
            )
            btn.pack(side="left", fill="x", expand=True, padx=(0 if idx == 0 else 3, 0))
            self._tab_btns[key] = btn

        # Scrollable tab body so Settings never clips on 720p or 150% DPI screens
        self._tab_body = tk.Frame(self, bg=SURFACE_SHELL)
        self._tab_body.pack(fill="both", expand=True, padx=14, pady=(0, 6))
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
        self._tab_canvas.bind("<Configure>", self._on_tab_canvas_configure)
        self.bind("<MouseWheel>", self.on_mousewheel)
        self.bind("<Destroy>", self._on_destroy, add="+")

        for key, _title in _TAB_ORDER:
            self._tab_frames[key] = tk.Frame(self._tab_inner, bg=SURFACE_SHELL)

        cb_kw = dict(
            bg=SURFACE_CARD,
            fg=FG_SECONDARY,
            selectcolor=SURFACE_INSET,
            activebackground=SURFACE_CARD,
            activeforeground=FG,
            disabledforeground=DIM,
            font=FONT_SM,
            anchor="w",
        )
        rb_kw = dict(cb_kw)

        self._build_general_tab(cb_kw)
        self._build_alerts_tab(cb_kw, rb_kw)
        self._build_feed_keys_tab(cb_kw)
        self._build_appearance_tab(cb_kw, rb_kw)

        self._tab_inner.update_idletasks()
        base_w = max((f.winfo_reqwidth() for f in self._tab_frames.values()), default=520)
        self._tab_base_w = max(500, base_w)
        self._tab_canvas.config(width=self._tab_base_w)
        self._tab_canvas.itemconfigure(self._tab_win_id, width=self._tab_base_w)

        # ---- Footer Status Dock ----
        divider(self, color=BORDER).pack(fill="x")
        foot = tk.Frame(self, bg=SURFACE_DOCK, padx=14, pady=9)
        foot.pack(fill="x")
        close_txt = "Done" if self._show_header_back else "Close"
        self.btn_close = pill_button(foot, close_txt, self._close, padx=12, pady=4, font=FONT_SM_B)
        self.btn_close.pack(side="right")
        self.lbl_status = label(
            foot,
            "",
            fg=GREEN,
            bg=SURFACE_DOCK,
            font=FONT_SM,
            wraplength=390,
            justify="left",
        )
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self._sync_session_controls()
        self._sync_proximity_controls()
        self._sync_earnings_controls()
        self._sync_quiet_controls()
        self._sync_chart_controls()
        self._update_appearance_preview()
        self.refresh_keys_list()
        self.select_tab(initial_tab)
        self.update_idletasks()
        self.sync_scroll_viewport()
        self._ready = True

    # ---- Scrolling & Tab switching -----------------------------------------------------------
    def _on_destroy(self, e) -> None:
        if e.widget is self and not getattr(self, "_closed", False):
            self.cleanup()

    def _on_tab_canvas_configure(self, e) -> None:
        if hasattr(self, "_tab_canvas") and hasattr(self, "_tab_win_id"):
            cw = max(1, int(e.width))
            self._tab_canvas.itemconfigure(self._tab_win_id, width=cw)
            self._update_wraplengths(cw)

    def _update_wraplengths(self, cw: int) -> None:
        for lbl, pad in getattr(self, "_wrap_labels", ()):
            try:
                if lbl.winfo_exists():
                    target = max(180, int(cw) - int(pad))
                    if int(float(lbl.cget("wraplength"))) != target:
                        lbl.config(wraplength=target)
            except tk.TclError:
                pass

    @staticmethod
    def _is_descendant(widget: Optional[tk.Misc], ancestor: Optional[tk.Misc]) -> bool:
        if widget is None or ancestor is None:
            return False
        cur = widget
        while cur is not None:
            if cur is ancestor:
                return True
            cur = getattr(cur, "master", None)
        return False

    def on_mousewheel(self, e) -> str:
        delta = int(getattr(e, "delta", 0) or 0)
        if not delta:
            return "break"
        steps = int(-delta / 120) or (-1 if delta > 0 else 1)
        try:
            # Don't swallow wheel events when cursor is inside _keys_canvas while its scrollbar is mapped
            if hasattr(self, "_keys_canvas") and hasattr(self, "_keys_sb") and self._keys_sb.winfo_manager():
                hit = None
                xr = getattr(e, "x_root", None)
                yr = getattr(e, "y_root", None)
                if xr is not None and yr is not None:
                    try:
                        hit = self.winfo_containing(int(xr), int(yr))
                    except Exception:
                        hit = None
                if self._is_descendant(hit, self._keys_canvas) or self._is_descendant(
                    getattr(e, "widget", None), self._keys_canvas
                ):
                    self._keys_canvas.yview_scroll(steps, "units")
                    return "break"
            if hasattr(self, "_tab_canvas") and self._tab_sb.winfo_manager():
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
            self._last_max_body_h = max(160, int(max_body_h))
        elif self._last_max_body_h is not None:
            max_body_h = self._last_max_body_h
        try:
            self._tab_inner.update_idletasks()
            active = self._tab_frames.get(self._active_tab)
            alloc_w = int(self._tab_canvas.winfo_width() or 0)
            req_w = alloc_w if alloc_w > 1 else max(getattr(self, "_tab_base_w", 500), self._tab_inner.winfo_reqwidth())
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
                max_body_h = max(220, (b - t) - 180)
            vis_h = min(req_h, max(160, int(max_body_h)))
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

    def _notify_size_change(self) -> None:
        if getattr(self, "_ready", False) and callable(self._on_size_change):
            try:
                self._on_size_change()
            except Exception:
                pass

    def select_tab(self, tab_key: str) -> None:
        key = tab_key if tab_key in self._tab_frames else "general"
        self._active_tab = key
        for k, frame in self._tab_frames.items():
            btn = self._tab_btns[k]
            if k == key:
                frame.pack(fill="both", expand=True)
                btn.set_active(True)
            else:
                frame.pack_forget()
                btn.set_active(False)
        if key == "feed":
            self.refresh_keys_list()
            self._schedule_keys_refresh()
        else:
            self._cancel_keys_refresh()
        self.sync_scroll_viewport()
        self._notify_size_change()

    def _cancel_keys_refresh(self) -> None:
        if getattr(self, "_keys_poll_job", None) is not None:
            try:
                self.after_cancel(self._keys_poll_job)
            except tk.TclError:
                pass
            self._keys_poll_job = None

    def _schedule_keys_refresh(self) -> None:
        self._cancel_keys_refresh()
        if not self.winfo_exists() or self._active_tab != "feed":
            return
        try:
            self._keys_poll_job = self.after(2000, self._poll_keys_refresh)
        except tk.TclError:
            self._keys_poll_job = None

    def _poll_keys_refresh(self) -> None:
        self._keys_poll_job = None
        if self._closed or not self.winfo_exists() or self._active_tab != "feed":
            return
        if not self._adding_keys:
            try:
                self.refresh_keys_list()
            except tk.TclError:
                return
        self._schedule_keys_refresh()

    def _on_keys_canvas_configure(self, e) -> None:
        if hasattr(self, "_keys_canvas") and hasattr(self, "_keys_win_id"):
            self._keys_canvas.itemconfigure(self._keys_win_id, width=max(200, int(e.width)))
            self._sync_keys_scrollregion()

    def _sync_keys_scrollregion(self) -> None:
        if not hasattr(self, "_keys_canvas") or not self._keys_canvas.winfo_exists():
            return
        try:
            self.keys_list_frame.update_idletasks()
            req_h = max(28, int(self.keys_list_frame.winfo_reqheight()))
            vis_h = min(140, req_h)
            cw = max(200, int(self._keys_canvas.winfo_width() or 420))
            self._keys_canvas.config(height=vis_h, scrollregion=(0, 0, cw, req_h))
            if req_h > 140:
                if not self._keys_sb.winfo_manager():
                    self._keys_sb.pack(side="right", fill="y")
            else:
                if self._keys_sb.winfo_manager():
                    self._keys_sb.pack_forget()
                self._keys_canvas.yview_moveto(0)
        except tk.TclError:
            pass

    # ---- Tab 1: General ----------------------------------------------------------------------
    def _build_general_tab(self, cb_kw: dict) -> None:
        tab = self._tab_frames["general"]
        hotkey_lbl = getattr(self._ops, "LAUNCH_HOTKEY", "Ctrl+Alt+S")

        sec1 = card_frame(tab, padx=0, pady=0)
        sec1.pack(fill="x", pady=(0, 10))
        label(sec1, "Startup & Launch (Windows)", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(10, 4)
        )

        startup_on = False
        hotkey_on = False
        try:
            startup_on = bool(self._ops.is_installed())
        except Exception:
            startup_on = False
        try:
            hotkey_on = bool(self._ops.is_launch_shortcut_installed())
        except Exception:
            hotkey_on = False

        self.v_startup = tk.BooleanVar(value=startup_on)
        self.v_hotkey = tk.BooleanVar(value=hotkey_on)

        self.cb_startup = tk.Checkbutton(
            sec1,
            text="Start automatically when Windows starts",
            variable=self.v_startup,
            command=self._on_toggle_startup,
            **cb_kw,
        )
        self.cb_startup.pack(fill="x", padx=10, pady=(2, 2))

        self.cb_hotkey = tk.Checkbutton(
            sec1,
            text=f"Global launch shortcut ({hotkey_lbl})",
            variable=self.v_hotkey,
            command=self._on_toggle_hotkey,
            **cb_kw,
        )
        self.cb_hotkey.pack(fill="x", padx=10, pady=(0, 4))

        _h1 = tk.Label(
            sec1,
            text="Works even when the widget is closed — no Windows settings needed.",
            bg=SURFACE_CARD,
            fg=MUTED,
            font=FONT_XS,
            anchor="w",
            justify="left",
            wraplength=460,
        )
        _h1.pack(fill="x", padx=12, pady=(0, 10))
        self._wrap_labels.append((_h1, 36))

        # Chart Provider
        sec_chart = card_frame(tab, padx=0, pady=0)
        sec_chart.pack(fill="x", pady=(0, 10))
        label(sec_chart, "Chart Provider", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(10, 4)
        )

        get_chart_fn = getattr(self.ctrl, "get_chart_settings", None)
        chart_prefs = (
            get_chart_fn() if callable(get_chart_fn) else {"provider": DEFAULT_CHART_PROVIDER, "custom_url": ""}
        )
        cur_prov = str((chart_prefs or {}).get("provider", DEFAULT_CHART_PROVIDER)).lower()
        if cur_prov not in CHART_PROVIDERS:
            cur_prov = DEFAULT_CHART_PROVIDER

        self._chart_label_to_key = {CHART_PROVIDERS[k][0]: k for k in CHART_PROVIDER_ORDER}
        self._chart_key_to_label = {v: k for k, v in self._chart_label_to_key.items()}
        chart_labels = [CHART_PROVIDERS[k][0] for k in CHART_PROVIDER_ORDER]

        self.v_chart_provider = tk.StringVar(value=self._chart_key_to_label[cur_prov])
        self.v_chart_custom = tk.StringVar(value=str((chart_prefs or {}).get("custom_url") or ""))

        row1 = tk.Frame(sec_chart, bg=SURFACE_CARD)
        row1.pack(fill="x", padx=12, pady=(2, 5))
        label(row1, "Default chart site", fg=FG_SECONDARY, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 8))
        self.opt_chart_provider = menu(
            row1,
            self.v_chart_provider,
            chart_labels,
            self._on_chart_provider_changed,
            width=16,
        )
        self.opt_chart_provider.pack(side="left")

        row2 = tk.Frame(sec_chart, bg=SURFACE_CARD)
        row2.pack(fill="x", padx=12, pady=(2, 4))
        label(row2, "Custom URL", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 8))
        self.ent_chart_custom = styled_entry(row2, self.v_chart_custom, width=30, font=FONT_SM)
        self.ent_chart_custom.pack(side="left", fill="x", expand=True)
        self.ent_chart_custom.bind("<Return>", self._on_save_custom_chart)
        self.btn_save_custom = pill_button(row2, "Save", self._on_save_custom_chart, padx=10, pady=3, font=FONT_SM_B)
        self.btn_save_custom.pack(side="left", padx=(6, 0))

        _h2 = tk.Label(
            sec_chart,
            text="Use {SYMBOL} as placeholder, e.g. https://stockanalysis.com/stocks/{SYMBOL}/",
            bg=SURFACE_CARD,
            fg=MUTED,
            font=FONT_XS,
            anchor="w",
            justify="left",
            wraplength=460,
        )
        _h2.pack(fill="x", padx=12, pady=(0, 10))
        self._wrap_labels.append((_h2, 36))

        # Data folder utility
        sec_data = card_frame(tab, padx=0, pady=0)
        sec_data.pack(fill="x", pady=(0, 2))
        row_d = tk.Frame(sec_data, bg=SURFACE_CARD)
        row_d.pack(fill="x", padx=12, pady=9)
        label(row_d, "Local data & logs", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(side="left")
        pill_button(
            row_d,
            "Open Data Folder",
            self._open_data_folder,
            image=self._ico_folder,
            padx=10,
            pady=3,
            font=FONT_SM_B,
        ).pack(side="right")

    # ---- Tab 2: Alerts & Sound ---------------------------------------------------------------
    def _build_alerts_tab(self, cb_kw: dict, rb_kw: dict) -> None:
        tab = self._tab_frames["alerts"]
        cfg = self.ctrl.cfg

        # Card 1: Quiet Hours & Delivery Defaults
        sec_q = card_frame(tab, padx=0, pady=0)
        sec_q.pack(fill="x", pady=(0, 6))
        hdr_q = tk.Frame(sec_q, bg=SURFACE_CARD)
        hdr_q.pack(fill="x", padx=12, pady=(6, 2))
        label(hdr_q, "Delivery & Quiet Hours (IST)", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(side="left")
        self.btn_test_alert = pill_button(
            hdr_q,
            "Test Alert",
            self._on_test_alert,
            image=self._ico_bell,
            padx=9,
            pady=2,
            font=FONT_SM_B,
        )
        self.btn_test_alert.pack(side="right")

        qh = getattr(cfg, "quiet_hours_ist", None)
        self.v_quiet_enabled = tk.BooleanVar(value=qh is not None)
        self.v_quiet_start = tk.StringVar(value=qh[0].strftime("%H:%M") if qh else "23:00")
        self.v_quiet_end = tk.StringVar(value=qh[1].strftime("%H:%M") if qh else "07:00")

        self.cb_quiet = tk.Checkbutton(
            sec_q,
            text="Silence chimes, alarms, approaching alerts & earnings reminders (IST)",
            variable=self.v_quiet_enabled,
            command=self._on_toggle_quiet_hours,
            **cb_kw,
        )
        self.cb_quiet.pack(fill="x", padx=10, pady=(0, 2))

        qh_row = tk.Frame(sec_q, bg=SURFACE_CARD)
        qh_row.pack(fill="x", padx=(26, 12), pady=(0, 4))
        label(qh_row, "From", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 6))
        self.ent_quiet_start = styled_entry(qh_row, self.v_quiet_start, width=6, mono=True, font=mono_font(9, master=self))
        self.ent_quiet_start.pack(side="left")
        self.ent_quiet_start.bind("<Return>", self._on_save_quiet_hours)
        label(qh_row, "to", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=6)
        self.ent_quiet_end = styled_entry(qh_row, self.v_quiet_end, width=6, mono=True, font=mono_font(9, master=self))
        self.ent_quiet_end.pack(side="left")
        self.ent_quiet_end.bind("<Return>", self._on_save_quiet_hours)
        self.btn_save_quiet = pill_button(qh_row, "Save", self._on_save_quiet_hours, padx=9, pady=2, font=FONT_SM_B)
        self.btn_save_quiet.pack(side="left", padx=(8, 0))

        master_row = tk.Frame(sec_q, bg=SURFACE_CARD)
        master_row.pack(fill="x", padx=10, pady=(0, 2))
        self.v_master_sound = tk.BooleanVar(value=bool(getattr(cfg, "sound", True)))
        self.v_master_toast = tk.BooleanVar(value=bool(getattr(cfg, "toast", True)))
        self.cb_master_sound = tk.Checkbutton(
            master_row,
            text="Enable sound alarms",
            variable=self.v_master_sound,
            command=self._on_delivery_defaults_changed,
            **cb_kw,
        )
        self.cb_master_toast = tk.Checkbutton(
            master_row,
            text="Enable Windows toasts",
            variable=self.v_master_toast,
            command=self._on_delivery_defaults_changed,
            **cb_kw,
        )
        self.cb_master_sound.pack(side="left", padx=(0, 12))
        self.cb_master_toast.pack(side="left")

        opts_row = tk.Frame(sec_q, bg=SURFACE_CARD)
        opts_row.pack(fill="x", padx=12, pady=(2, 6))
        cur_prio = str(getattr(cfg, "default_priority", "MEDIUM")).upper()
        prio_opts = ("LOW", "MEDIUM", "HIGH", "CUSTOM") if cur_prio == "CUSTOM" else ("LOW", "MEDIUM", "HIGH")
        if cur_prio not in prio_opts:
            cur_prio = "MEDIUM"
        self.v_default_prio = tk.StringVar(value=cur_prio)
        label(opts_row, "Default priority", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 4))
        menu(opts_row, self.v_default_prio, prio_opts, self._on_delivery_defaults_changed, width=8).pack(
            side="left", padx=(0, 10)
        )

        pop_s = int(getattr(cfg, "pop_seconds", 10) or 10)
        pop_opts = ["5s", "10s", "15s", "20s"]
        pop_lbl = f"{pop_s}s" if pop_s > 0 else "10s"
        if pop_s > 0 and pop_lbl not in pop_opts:
            pop_opts.append(pop_lbl)
            pop_opts.sort(key=lambda s: int(s.rstrip("s")))
        self.v_pop_sec = tk.StringVar(value=pop_lbl)
        label(opts_row, "Popup", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 4))
        menu(opts_row, self.v_pop_sec, pop_opts, self._on_delivery_defaults_changed, width=5).pack(
            side="left", padx=(0, 10)
        )

        esc_s = int(getattr(cfg, "escalation_seconds", 120) or 120)
        self._esc_map: dict[str, int] = {"1m": 60, "2m": 120, "5m": 300}
        if esc_s > 0 and esc_s not in self._esc_map.values():
            custom_esc_lbl = f"{esc_s // 60}m" if esc_s % 60 == 0 else f"{esc_s}s"
            self._esc_map[custom_esc_lbl] = esc_s
        esc_items = sorted(self._esc_map.items(), key=lambda kv: kv[1])
        esc_opts = [k for k, _ in esc_items]
        esc_lbl = next((k for k, v in esc_items if v == esc_s), "2m")
        self.v_esc_min = tk.StringVar(value=esc_lbl)
        label(opts_row, "HIGH repeat", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 4))
        menu(opts_row, self.v_esc_min, esc_opts, self._on_delivery_defaults_changed, width=5).pack(side="left")

        # Card 2: Market Session Alerts
        sec2 = card_frame(tab, padx=0, pady=0)
        sec2.pack(fill="x", pady=(0, 6))
        label(sec2, "Market Session Alerts", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(6, 1)
        )

        prefs = self.ctrl.get_session_alert_settings()
        self.v_sess_enabled = tk.BooleanVar(value=bool(prefs.get("enabled", False)))
        self.v_scope = tk.StringVar(value=prefs.get("scope", "rh"))
        self.v_chime = tk.BooleanVar(value=bool(prefs.get("chime", True)))
        self.v_notif = tk.BooleanVar(value=bool(prefs.get("notification", True)))

        self.cb_sess_enabled = tk.Checkbutton(
            sec2,
            text="Enable market session alerts",
            variable=self.v_sess_enabled,
            command=self._on_session_pref_changed,
            **cb_kw,
        )
        self.cb_sess_enabled.pack(fill="x", padx=10, pady=(0, 1))

        sub = tk.Frame(sec2, bg=SURFACE_CARD)
        sub.pack(fill="x", padx=(24, 12), pady=(0, 5))
        self.rb_rh = tk.Radiobutton(
            sub,
            text="Regular Hours only (RH Open & Close)",
            variable=self.v_scope,
            value="rh",
            command=self._on_session_pref_changed,
            **rb_kw,
        )
        self.rb_rh.pack(fill="x", pady=0)
        self.rb_all = tk.Radiobutton(
            sub,
            text="All sessions (PH, RH, AH & Market Closed)",
            variable=self.v_scope,
            value="all",
            command=self._on_session_pref_changed,
            **rb_kw,
        )
        self.rb_all.pack(fill="x", pady=(0, 1))

        sess_deliv = tk.Frame(sub, bg=SURFACE_CARD)
        sess_deliv.pack(fill="x")
        self.cb_chime = tk.Checkbutton(
            sess_deliv,
            text="Play chime",
            variable=self.v_chime,
            command=self._on_session_pref_changed,
            **cb_kw,
        )
        self.cb_notif = tk.Checkbutton(
            sess_deliv,
            text="Show Windows notification",
            variable=self.v_notif,
            command=self._on_session_pref_changed,
            **cb_kw,
        )
        self.cb_chime.pack(side="left", padx=(0, 12))
        self.cb_notif.pack(side="left")

        # Card 3: Approaching Alert Notifications
        sec2b = card_frame(tab, padx=0, pady=0)
        sec2b.pack(fill="x", pady=(0, 6))
        label(sec2b, "Approaching Alert Notifications", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(6, 1)
        )

        get_prox_fn = getattr(self.ctrl, "get_proximity_alert_settings", None)
        prox_prefs = get_prox_fn() if callable(get_prox_fn) else {
            "enabled": False,
            "threshold_pct": 1,
            "chime": True,
            "notification": True,
        }
        self.v_prox_enabled = tk.BooleanVar(value=bool(prox_prefs.get("enabled", False)))
        try:
            init_thresh = int(prox_prefs.get("threshold_pct", 1))
        except (TypeError, ValueError):
            init_thresh = 1
        if init_thresh not in (1, 2, 3):
            init_thresh = 1
        self.v_prox_thresh = tk.IntVar(value=init_thresh)
        self.v_prox_chime = tk.BooleanVar(value=bool(prox_prefs.get("chime", True)))
        self.v_prox_notif = tk.BooleanVar(value=bool(prox_prefs.get("notification", True)))

        self.cb_prox_enabled = tk.Checkbutton(
            sec2b,
            text="Notify when price approaches an armed alert",
            variable=self.v_prox_enabled,
            command=self._on_proximity_pref_changed,
            **cb_kw,
        )
        self.cb_prox_enabled.pack(fill="x", padx=10, pady=(0, 1))

        prox_sub = tk.Frame(sec2b, bg=SURFACE_CARD)
        prox_sub.pack(fill="x", padx=(24, 12), pady=(0, 5))

        thresh_row = tk.Frame(prox_sub, bg=SURFACE_CARD)
        thresh_row.pack(fill="x", pady=(0, 1))
        label(thresh_row, "Threshold:", fg=MUTED, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 8))
        self.rb_prox_1 = tk.Radiobutton(
            thresh_row,
            text="1%",
            variable=self.v_prox_thresh,
            value=1,
            command=self._on_proximity_pref_changed,
            **rb_kw,
        )
        self.rb_prox_2 = tk.Radiobutton(
            thresh_row,
            text="2%",
            variable=self.v_prox_thresh,
            value=2,
            command=self._on_proximity_pref_changed,
            **rb_kw,
        )
        self.rb_prox_3 = tk.Radiobutton(
            thresh_row,
            text="3%",
            variable=self.v_prox_thresh,
            value=3,
            command=self._on_proximity_pref_changed,
            **rb_kw,
        )
        self.rb_prox_1.pack(side="left", padx=(0, 8))
        self.rb_prox_2.pack(side="left", padx=(0, 8))
        self.rb_prox_3.pack(side="left")

        deliv_row = tk.Frame(prox_sub, bg=SURFACE_CARD)
        deliv_row.pack(fill="x")
        self.cb_prox_chime = tk.Checkbutton(
            deliv_row,
            text="Play chime",
            variable=self.v_prox_chime,
            command=self._on_proximity_pref_changed,
            **cb_kw,
        )
        self.cb_prox_notif = tk.Checkbutton(
            deliv_row,
            text="Show Windows notification",
            variable=self.v_prox_notif,
            command=self._on_proximity_pref_changed,
            **cb_kw,
        )
        self.cb_prox_chime.pack(side="left", padx=(0, 12))
        self.cb_prox_notif.pack(side="left")

        # Card 4: Watchlist Earnings Reminders
        sec2c = card_frame(tab, padx=0, pady=0)
        sec2c.pack(fill="x", pady=(0, 2))
        label(sec2c, "Watchlist Earnings Reminders", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(6, 1)
        )
        get_earn_fn = getattr(self.ctrl, "get_earnings_reminder_settings", None)
        earn_prefs = get_earn_fn() if callable(get_earn_fn) else {
            "enabled": True,
            "chime": True,
            "notification": True,
        }
        self.v_earn_enabled = tk.BooleanVar(value=bool(earn_prefs.get("enabled", True)))
        self.v_earn_chime = tk.BooleanVar(value=bool(earn_prefs.get("chime", True)))
        self.v_earn_notif = tk.BooleanVar(value=bool(earn_prefs.get("notification", True)))

        self.cb_earn_enabled = tk.Checkbutton(
            sec2c,
            text="Notify before watchlist earnings (1 day before & day of)",
            variable=self.v_earn_enabled,
            command=self._on_earnings_pref_changed,
            **cb_kw,
        )
        self.cb_earn_enabled.pack(fill="x", padx=10, pady=(0, 1))

        earn_sub = tk.Frame(sec2c, bg=SURFACE_CARD)
        earn_sub.pack(fill="x", padx=(24, 12), pady=(0, 5))
        self.cb_earn_chime = tk.Checkbutton(
            earn_sub,
            text="Play chime",
            variable=self.v_earn_chime,
            command=self._on_earnings_pref_changed,
            **cb_kw,
        )
        self.cb_earn_notif = tk.Checkbutton(
            earn_sub,
            text="Show Windows notification",
            variable=self.v_earn_notif,
            command=self._on_earnings_pref_changed,
            **cb_kw,
        )
        self.cb_earn_chime.pack(side="left", padx=(0, 12))
        self.cb_earn_notif.pack(side="left")

    # ---- Tab 3: Live Feed & Keys -------------------------------------------------------------
    def _build_feed_keys_tab(self, cb_kw: dict) -> None:
        tab = self._tab_frames["feed"]

        # Card 1: Live Price Feed
        sec3 = card_frame(tab, padx=0, pady=0)
        sec3.pack(fill="x", pady=(0, 8))
        label(sec3, "Live Price Feed", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(9, 4)
        )
        ws_fn = getattr(self.ctrl, "get_ws_streaming_enabled", None)
        ws_on = bool(ws_fn()) if callable(ws_fn) else True
        self.v_ws = tk.BooleanVar(value=ws_on)
        self.cb_ws = tk.Checkbutton(
            sec3,
            text="Live 1-second WebSocket streaming (Regular Hours)",
            variable=self.v_ws,
            command=self._on_toggle_ws,
            **cb_kw,
        )
        self.cb_ws.pack(fill="x", padx=10, pady=(0, 2))

        self.v_ext_hours = tk.BooleanVar(value=bool(getattr(self.ctrl.cfg, "extended_hours", True)))
        self.cb_ext_hours = tk.Checkbutton(
            sec3,
            text="Monitor Extended Hours sessions (PH & AH)",
            variable=self.v_ext_hours,
            command=self._on_toggle_extended_hours,
            **cb_kw,
        )
        self.cb_ext_hours.pack(fill="x", padx=10, pady=(0, 4))

        self.lbl_cadence = label(sec3, "", fg=MUTED, bg=SURFACE_CARD, font=mono_font(8, master=self))
        self.lbl_cadence.pack(fill="x", padx=12, pady=(0, 9))

        # Card 2: Finnhub API Keys
        sec_k = card_frame(tab, padx=0, pady=0)
        sec_k.pack(fill="x", pady=(0, 2))
        hdr_k = tk.Frame(sec_k, bg=SURFACE_CARD)
        hdr_k.pack(fill="x", padx=12, pady=(9, 5))
        label(hdr_k, "Finnhub API Keys", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(side="left")
        self.lbl_keys_summary = label(hdr_k, "", fg=MUTED, bg=SURFACE_CARD, font=FONT_XS_B)
        self.lbl_keys_summary.pack(side="right")

        keys_wrap = tk.Frame(sec_k, bg=SURFACE_CARD)
        keys_wrap.pack(fill="x", padx=12, pady=(0, 6))
        self._keys_canvas = tk.Canvas(keys_wrap, bg=SURFACE_CARD, highlightthickness=0, bd=0, height=30)
        self._keys_sb = tk.Scrollbar(
            keys_wrap,
            orient="vertical",
            command=self._keys_canvas.yview,
            bg=SURFACE_CTRL,
            troughcolor=SURFACE_CARD,
            activebackground=SURFACE_HOVER,
            highlightthickness=0,
            bd=0,
        )
        self._keys_canvas.configure(yscrollcommand=self._keys_sb.set)
        self.keys_list_frame = tk.Frame(self._keys_canvas, bg=SURFACE_CARD)
        self._keys_win_id = self._keys_canvas.create_window((0, 0), window=self.keys_list_frame, anchor="nw")
        self._keys_canvas.pack(side="left", fill="x", expand=True)
        self.keys_list_frame.bind("<Configure>", lambda _e: self._sync_keys_scrollregion())
        self._keys_canvas.bind("<Configure>", self._on_keys_canvas_configure)

        add_row = tk.Frame(sec_k, bg=SURFACE_CARD)
        add_row.pack(fill="x", padx=12, pady=(3, 5))
        label(add_row, "Add Key(s)", fg=FG_SECONDARY, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 6))
        self.v_new_keys = tk.StringVar(value="")
        self.ent_new_keys = styled_entry(
            add_row,
            self.v_new_keys,
            width=28,
            mono=True,
            show="*",
            font=mono_font(9, master=self),
        )
        self.ent_new_keys.pack(side="left", fill="x", expand=True)
        self.ent_new_keys.bind("<Return>", self._on_test_add_keys)
        self.btn_add_keys = pill_button(
            add_row,
            "Test & Save",
            self._on_test_add_keys,
            primary=True,
            image=self._ico_key,
            padx=10,
            pady=3,
            font=FONT_SM_B,
        )
        self.btn_add_keys.pack(side="left", padx=(6, 0))

        _h3 = tk.Label(
            sec_k,
            text="Combines env var keys and app-saved keys (paste comma-separated keys). Saved keys live only in config.json and are never logged.",
            bg=SURFACE_CARD,
            fg=MUTED,
            font=FONT_XS,
            anchor="w",
            justify="left",
            wraplength=460,
        )
        _h3.pack(fill="x", padx=12, pady=(0, 9))
        self._wrap_labels.append((_h3, 36))

    # ---- Tab 4: Appearance -------------------------------------------------------------------
    def _build_appearance_tab(self, cb_kw: dict, rb_kw: dict) -> None:
        tab = self._tab_frames["appearance"]
        look = dict(getattr(self.ctrl.cfg, "look", None) or {})

        sec_a = card_frame(tab, padx=0, pady=0)
        sec_a.pack(fill="x", pady=(0, 8))
        label(
            sec_a,
            "Desktop HUD Style (Opacity & Text size also apply to Mini Tracker)",
            fg=FG,
            bold=True,
            bg=SURFACE_CARD,
            font=FONT_SM_B,
        ).pack(anchor="w", padx=12, pady=(10, 6))

        try:
            op_pct = int(round(float(look.get("opacity", 0.92)) * 100))
        except (TypeError, ValueError):
            op_pct = 92
        op_pct = max(50, min(100, op_pct))
        self.v_opacity = tk.IntVar(value=op_pct)

        op_row = tk.Frame(sec_a, bg=SURFACE_CARD)
        op_row.pack(fill="x", padx=12, pady=(0, 6))
        label(op_row, "Opacity", fg=FG_SECONDARY, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 8))
        self.scale_opacity = tk.Scale(
            op_row,
            from_=50,
            to=100,
            orient="horizontal",
            variable=self.v_opacity,
            showvalue=False,
            bg=SURFACE_CARD,
            fg=FG,
            troughcolor=SURFACE_INSET,
            activebackground=ACCENT,
            highlightthickness=0,
            bd=0,
            length=220,
            command=self._on_opacity_slide,
        )
        self.scale_opacity.pack(side="left", fill="x", expand=True)
        self.scale_opacity.bind("<ButtonRelease-1>", self._on_appearance_commit)
        self.scale_opacity.bind("<KeyRelease>", self._on_appearance_commit)
        self.lbl_opacity_val = label(
            op_row,
            f"{op_pct}%",
            fg=FG,
            bold=True,
            bg=SURFACE_CARD,
            font=mono_font(9, bold=True, master=self),
        )
        self.lbl_opacity_val.pack(side="right", padx=(8, 0))

        bg_mode = str(look.get("background_mode", "panel"))
        if bg_mode not in ("panel", "transparent"):
            bg_mode = "panel"
        self.v_bg_mode = tk.StringVar(value=bg_mode)
        bg_row = tk.Frame(sec_a, bg=SURFACE_CARD)
        bg_row.pack(fill="x", padx=12, pady=(0, 6))
        label(bg_row, "Background", fg=FG_SECONDARY, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 8))
        self.rb_bg_panel = tk.Radiobutton(
            bg_row,
            text="Dark Panel",
            variable=self.v_bg_mode,
            value="panel",
            command=self._on_appearance_commit,
            **rb_kw,
        )
        self.rb_bg_transparent = tk.Radiobutton(
            bg_row,
            text="Transparent",
            variable=self.v_bg_mode,
            value="transparent",
            command=self._on_appearance_commit,
            **rb_kw,
        )
        self.rb_bg_panel.pack(side="left", padx=(0, 12))
        self.rb_bg_transparent.pack(side="left")

        try:
            sz = int(look.get("size", 11))
        except (TypeError, ValueError):
            sz = 11
        if sz in (9, 11, 13):
            self._custom_font_size = None
            self.v_font_size = tk.IntVar(value=sz)
        else:
            self._custom_font_size = max(7, min(20, sz))
            self.v_font_size = tk.IntVar(value=0)
        sz_row = tk.Frame(sec_a, bg=SURFACE_CARD)
        sz_row.pack(fill="x", padx=12, pady=(0, 10))
        label(sz_row, "Text size", fg=FG_SECONDARY, bg=SURFACE_CARD, font=FONT_SM).pack(side="left", padx=(0, 14))
        self.rb_size_9 = tk.Radiobutton(
            sz_row,
            text="Compact",
            variable=self.v_font_size,
            value=9,
            command=self._on_appearance_commit,
            **rb_kw,
        )
        self.rb_size_11 = tk.Radiobutton(
            sz_row,
            text="Standard",
            variable=self.v_font_size,
            value=11,
            command=self._on_appearance_commit,
            **rb_kw,
        )
        self.rb_size_13 = tk.Radiobutton(
            sz_row,
            text="Large",
            variable=self.v_font_size,
            value=13,
            command=self._on_appearance_commit,
            **rb_kw,
        )
        self.rb_size_9.pack(side="left", padx=(0, 10))
        self.rb_size_11.pack(side="left", padx=(0, 10))
        self.rb_size_13.pack(side="left")

        # Live Style Preview card: Command Bento mini ticker card (public sample ticker only)
        self.preview_card = card_frame(tab, padx=0, pady=0)
        self.preview_card.pack(fill="x", pady=(0, 8))
        phdr = tk.Frame(self.preview_card, bg=SURFACE_CARD)
        phdr.pack(fill="x", padx=12, pady=(8, 5))
        label(phdr, "Live Style Preview", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(side="left")
        self.lbl_preview_meta = tk.Label(
            phdr,
            text="",
            fg=MUTED,
            bg=SURFACE_CARD,
            font=mono_font(8, master=self),
            anchor="e",
        )
        self.lbl_preview_meta.pack(side="right")

        backdrop = tk.Frame(
            self.preview_card,
            bg="#0A0F1A",
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=BORDER_INSET,
            highlightcolor=BORDER_INSET,
        )
        backdrop.pack(fill="x", padx=12, pady=(0, 10))

        self.preview_swatch = tk.Frame(
            backdrop,
            bg=SURFACE_CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
            bd=0,
        )
        self.preview_swatch.pack(fill="x")

        # 3px left Command Bento category rail
        self.preview_rail = tk.Frame(self.preview_swatch, bg=ACCENT, width=3, bd=0, highlightthickness=0)
        self.preview_rail.pack(side="left", fill="y")

        self._preview_inner = tk.Frame(self.preview_swatch, bg=SURFACE_CARD, padx=10, pady=7)
        self._preview_inner.pack(side="left", fill="both", expand=True)

        self._preview_top = tk.Frame(self._preview_inner, bg=SURFACE_CARD)
        self._preview_top.pack(fill="x")

        self.preview_sym = tk.Label(
            self._preview_top,
            text="NVDA",
            fg=FG,
            bg=SURFACE_CARD,
            font=ui_font(11, bold=True),
        )
        self.preview_sym.pack(side="left")

        self.preview_cat = tk.Label(
            self._preview_top,
            text="HOLD",
            fg=ACCENT_FG,
            bg=ACCENT_PILL_BG,
            font=FONT_XS_B,
            padx=6,
            pady=1,
            highlightthickness=1,
            highlightbackground=ACCENT_PILL_BORDER,
            highlightcolor=ACCENT_PILL_BORDER,
        )
        self.preview_cat.pack(side="left", padx=(8, 0))

        self.preview_price = tk.Label(
            self._preview_top,
            text="$134.50",
            fg=FG,
            bg=SURFACE_CARD,
            font=mono_font(11, bold=True, master=self),
        )
        self.preview_price.pack(side="right")

        self._preview_bot = tk.Frame(self._preview_inner, bg=SURFACE_CARD)
        self._preview_bot.pack(fill="x", pady=(2, 0))

        self.preview_name = tk.Label(
            self._preview_bot,
            text="NVIDIA Corporation",
            fg=MUTED,
            bg=SURFACE_CARD,
            font=ui_font(8),
        )
        self.preview_name.pack(side="left")

        self.preview_chg = tk.Label(
            self._preview_bot,
            text="▲ +2.75%",
            fg=GREEN,
            bg=SURFACE_CARD,
            font=mono_font(9, bold=True, master=self),
        )
        self.preview_chg.pack(side="right")

        sec_b = card_frame(tab, padx=0, pady=0)
        sec_b.pack(fill="x", pady=(0, 2))
        label(sec_b, "Price Display", fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_SM_B).pack(
            anchor="w", padx=12, pady=(8, 2)
        )
        tf_fn = getattr(self.ctrl, "get_tick_flash_enabled", None)
        tf_on = bool(tf_fn()) if callable(tf_fn) else True
        self.v_tick_flash = tk.BooleanVar(value=tf_on)
        self.cb_tick_flash = tk.Checkbutton(
            sec_b,
            text="Flash price briefly on live ticks (Regular Hours only)",
            variable=self.v_tick_flash,
            command=self._on_toggle_tick_flash,
            **cb_kw,
        )
        self.cb_tick_flash.pack(fill="x", padx=10, pady=(0, 8))

    def _current_font_size(self) -> int:
        raw_sz = int(self.v_font_size.get())
        if raw_sz in (9, 11, 13):
            return raw_sz
        if self._custom_font_size is not None:
            return self._custom_font_size
        return 11

    def _update_appearance_preview(self) -> None:
        if not hasattr(self, "preview_swatch"):
            return
        try:
            if not self.preview_swatch.winfo_exists():
                return
            pct = max(50, min(100, int(self.v_opacity.get())))
            alpha = pct / 100.0
            mode = self.v_bg_mode.get()
            is_trans = mode == "transparent"
            mode_lbl = "Transparent" if is_trans else "Dark Panel"
            self.lbl_preview_meta.config(text=f"{mode_lbl} · {pct}%")

            backdrop_bg = "#0A0F1A"
            if is_trans:
                row_bg = backdrop_bg
                border_col = _blend_hex(backdrop_bg, BORDER_CTRL, 0.35 + 0.65 * alpha)
            else:
                row_bg = _blend_hex(backdrop_bg, SURFACE_CARD, alpha)
                border_col = _blend_hex(backdrop_bg, BORDER, alpha)

            rail_col = _blend_hex(backdrop_bg, ACCENT, 0.4 + 0.6 * alpha)
            fg_col = _blend_hex(row_bg, FG, 0.35 + 0.65 * alpha)
            muted_col = _blend_hex(row_bg, MUTED, 0.35 + 0.65 * alpha)
            green_col = _blend_hex(row_bg, GREEN, 0.35 + 0.65 * alpha)
            cat_bg = _blend_hex(row_bg, ACCENT_PILL_BG, 0.3 + 0.7 * alpha)
            cat_border = _blend_hex(row_bg, ACCENT_PILL_BORDER, 0.3 + 0.7 * alpha)
            cat_fg = _blend_hex(cat_bg, ACCENT_FG, 0.4 + 0.6 * alpha)

            sz = max(8, min(14, self._current_font_size()))
            sub_sz = max(7, sz - 2)
            chg_sz = max(8, sz - 1)
            cat_sz = max(7, sz - 3)

            self.preview_swatch.config(bg=row_bg, highlightbackground=border_col, highlightcolor=border_col)
            self.preview_rail.config(bg=rail_col)
            self._preview_inner.config(bg=row_bg)
            self._preview_top.config(bg=row_bg)
            self._preview_bot.config(bg=row_bg)
            self.preview_sym.config(bg=row_bg, fg=fg_col, font=ui_font(sz, bold=True))
            self.preview_price.config(bg=row_bg, fg=fg_col, font=mono_font(sz, bold=True, master=self))
            self.preview_name.config(bg=row_bg, fg=muted_col, font=ui_font(sub_sz))
            self.preview_chg.config(bg=row_bg, fg=green_col, font=mono_font(chg_sz, bold=True, master=self))
            self.preview_cat.config(
                bg=cat_bg,
                fg=cat_fg,
                highlightbackground=cat_border,
                highlightcolor=cat_border,
                font=ui_font(cat_sz, bold=True),
            )
        except tk.TclError:
            pass

    # ---- Sync & Callbacks --------------------------------------------------------------------
    def _sync_session_controls(self) -> None:
        st = "normal" if self.v_sess_enabled.get() else "disabled"
        for w in (self.rb_rh, self.rb_all, self.cb_chime, self.cb_notif):
            w.config(state=st)

    def _sync_proximity_controls(self) -> None:
        st = "normal" if self.v_prox_enabled.get() else "disabled"
        for w in (self.rb_prox_1, self.rb_prox_2, self.rb_prox_3, self.cb_prox_chime, self.cb_prox_notif):
            w.config(state=st)

    def _sync_earnings_controls(self) -> None:
        st = "normal" if self.v_earn_enabled.get() else "disabled"
        for w in (self.cb_earn_chime, self.cb_earn_notif):
            w.config(state=st)

    def _sync_quiet_controls(self) -> None:
        st = "normal" if self.v_quiet_enabled.get() else "disabled"
        for w in (self.ent_quiet_start, self.ent_quiet_end, self.btn_save_quiet):
            w.config(state=st)

    def _show_state_saved_status(self) -> None:
        if getattr(self.ctrl, "_state_dirty", False):
            self.lbl_status.config(text="Updated in memory (could not write state file).", fg=AMBER)
        else:
            self.lbl_status.config(text="Saved", fg=GREEN)

    def _run_shortcut_toggle(
        self,
        var: tk.BooleanVar,
        want: bool,
        work_fn: Callable[[], None],
        fallback_err: str,
    ) -> None:
        if self._shortcut_busy:
            var.set(not want)
            return
        self._shortcut_busy = True
        for cb in (getattr(self, "cb_startup", None), getattr(self, "cb_hotkey", None)):
            if cb is not None and cb.winfo_exists():
                cb.config(state="disabled")
        self.lbl_status.config(text="Updating Windows shortcut...", fg=MUTED)

        def work():
            work_fn()
            return True

        def done(_res, exc):
            if self._closed or not self.winfo_exists():
                return
            self._shortcut_busy = False
            for cb in (getattr(self, "cb_startup", None), getattr(self, "cb_hotkey", None)):
                if cb is not None and cb.winfo_exists():
                    cb.config(state="normal")
            if exc is not None:
                var.set(not want)
                self.lbl_status.config(text=str(exc) or fallback_err, fg=RED)
                return
            mark_fn = getattr(self.ctrl, "mark_shortcuts_bootstrapped", None)
            if callable(mark_fn):
                mark_fn()
            self.lbl_status.config(text="Saved", fg=GREEN)

        run_call = getattr(self.ctrl, "run_call", None)
        if callable(run_call):
            run_call(work, done)
        else:
            try:
                done(work(), None)
            except Exception as exc:
                done(None, exc)

    def _on_toggle_startup(self) -> None:
        want = bool(self.v_startup.get())

        def _work():
            if want:
                self._ops.create_startup_shortcut()
            else:
                self._ops.remove()

        self._run_shortcut_toggle(self.v_startup, want, _work, "Could not update startup shortcut.")

    def _on_toggle_hotkey(self) -> None:
        want = bool(self.v_hotkey.get())
        hotkey = getattr(self._ops, "LAUNCH_HOTKEY", "Ctrl+Alt+S")

        def _work():
            if want:
                self._ops.create_launch_shortcut(hotkey=hotkey)
            else:
                self._ops.remove_launch_shortcut()

        self._run_shortcut_toggle(self.v_hotkey, want, _work, "Could not update launch shortcut.")

    def _open_data_folder(self) -> None:
        store = getattr(self.ctrl, "store", None)
        folder = str(getattr(store, "dir", "") or "").strip()
        if not folder or not os.path.isdir(folder):
            self.lbl_status.config(text="Data folder not found.", fg=RED)
            return
        try:
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as exc:
            self.lbl_status.config(text=str(exc) or "Could not open data folder.", fg=RED)

    def _on_session_pref_changed(self) -> None:
        self._sync_session_controls()
        try:
            self.ctrl.set_session_alert_settings(
                enabled=bool(self.v_sess_enabled.get()),
                scope=self.v_scope.get(),
                chime=bool(self.v_chime.get()),
                notification=bool(self.v_notif.get()),
            )
            self._show_state_saved_status()
        except Exception as exc:
            prefs = self.ctrl.get_session_alert_settings()
            self.v_sess_enabled.set(bool(prefs.get("enabled", False)))
            self.v_scope.set(prefs.get("scope", "rh"))
            self.v_chime.set(bool(prefs.get("chime", True)))
            self.v_notif.set(bool(prefs.get("notification", True)))
            self._sync_session_controls()
            self.lbl_status.config(text=str(exc) or "Could not save session alert settings.", fg=RED)

    def _on_proximity_pref_changed(self) -> None:
        self._sync_proximity_controls()
        fn = getattr(self.ctrl, "set_proximity_alert_settings", None)
        if callable(fn):
            try:
                fn(
                    enabled=bool(self.v_prox_enabled.get()),
                    threshold_pct=int(self.v_prox_thresh.get()),
                    chime=bool(self.v_prox_chime.get()),
                    notification=bool(self.v_prox_notif.get()),
                )
            except Exception as exc:
                get_fn = getattr(self.ctrl, "get_proximity_alert_settings", None)
                if callable(get_fn):
                    pp = get_fn()
                    self.v_prox_enabled.set(bool(pp.get("enabled", False)))
                    self.v_prox_thresh.set(int(pp.get("threshold_pct", 1)))
                    self.v_prox_chime.set(bool(pp.get("chime", True)))
                    self.v_prox_notif.set(bool(pp.get("notification", True)))
                self._sync_proximity_controls()
                self.lbl_status.config(text=str(exc) or "Could not save proximity settings.", fg=RED)
                return
        self._show_state_saved_status()

    def _on_earnings_pref_changed(self) -> None:
        self._sync_earnings_controls()
        fn = getattr(self.ctrl, "set_earnings_reminder_settings", None)
        if callable(fn):
            try:
                fn(
                    enabled=bool(self.v_earn_enabled.get()),
                    chime=bool(self.v_earn_chime.get()),
                    notification=bool(self.v_earn_notif.get()),
                )
            except Exception as exc:
                get_fn = getattr(self.ctrl, "get_earnings_reminder_settings", None)
                if callable(get_fn):
                    ep = get_fn()
                    self.v_earn_enabled.set(bool(ep.get("enabled", True)))
                    self.v_earn_chime.set(bool(ep.get("chime", True)))
                    self.v_earn_notif.set(bool(ep.get("notification", True)))
                self._sync_earnings_controls()
                self.lbl_status.config(text=str(exc) or "Could not save earnings reminder settings.", fg=RED)
                return
        self._show_state_saved_status()

    def _rollback_quiet_ui(self) -> None:
        qh = getattr(self.ctrl.cfg, "quiet_hours_ist", None)
        self.v_quiet_enabled.set(qh is not None)
        if qh is not None:
            self.v_quiet_start.set(qh[0].strftime("%H:%M"))
            self.v_quiet_end.set(qh[1].strftime("%H:%M"))
        self._sync_quiet_controls()

    def _on_toggle_quiet_hours(self) -> None:
        self._sync_quiet_controls()
        if not self.v_quiet_enabled.get():
            upd = getattr(self.ctrl, "update_config", None)
            if callable(upd):
                try:
                    upd(quiet_hours_ist=None)
                    self.lbl_status.config(text="Saved", fg=GREEN)
                except Exception as exc:
                    self._rollback_quiet_ui()
                    self.lbl_status.config(text=str(exc) or "Could not save Quiet Hours.", fg=RED)
        else:
            self._on_save_quiet_hours()

    def _on_save_quiet_hours(self, _event=None) -> None:
        upd = getattr(self.ctrl, "update_config", None)
        if not callable(upd):
            return
        try:
            upd(quiet_hours_ist=(self.v_quiet_start.get().strip(), self.v_quiet_end.get().strip()))
            self.lbl_status.config(text="Saved", fg=GREEN)
        except ValueError as exc:
            self._rollback_quiet_ui()
            msg = str(exc)
            if "different" in msg:
                self.lbl_status.config(text=msg, fg=RED)
            else:
                self.lbl_status.config(text="Use 24h HH:MM format (e.g. 23:00 to 07:00).", fg=RED)
        except Exception as exc:
            self._rollback_quiet_ui()
            self.lbl_status.config(text=str(exc) or "Could not save Quiet Hours.", fg=RED)

    def _on_delivery_defaults_changed(self, *_args) -> None:
        upd = getattr(self.ctrl, "update_config", None)
        if not callable(upd):
            return
        try:
            pop_s = int(self.v_pop_sec.get().rstrip("s"))
            esc_s = int(self._esc_map.get(self.v_esc_min.get(), 120))
            upd(
                sound=bool(self.v_master_sound.get()),
                toast=bool(self.v_master_toast.get()),
                default_priority=self.v_default_prio.get(),
                pop_seconds=pop_s,
                escalation_seconds=esc_s,
            )
            self.lbl_status.config(text="Saved", fg=GREEN)
        except Exception as exc:
            cfg = self.ctrl.cfg
            self.v_master_sound.set(bool(getattr(cfg, "sound", True)))
            self.v_master_toast.set(bool(getattr(cfg, "toast", True)))
            self.v_default_prio.set(str(getattr(cfg, "default_priority", "MEDIUM")).upper())
            self.v_pop_sec.set(f"{int(getattr(cfg, 'pop_seconds', 10) or 10)}s")
            esc_cur = int(getattr(cfg, "escalation_seconds", 120) or 120)
            esc_lbl = next((k for k, v in self._esc_map.items() if v == esc_cur), "2m")
            self.v_esc_min.set(esc_lbl)
            self.lbl_status.config(text=str(exc) or "Could not save alert settings.", fg=RED)

    def _on_test_alert(self) -> None:
        if callable(self._on_test_alert_cb):
            self._on_test_alert_cb()
        elif callable(getattr(self.ctrl, "send_test_alert", None)):
            self.ctrl.send_test_alert()
        self.lbl_status.config(text="Test alert sent", fg=GREEN)

    def _on_toggle_ws(self) -> None:
        fn = getattr(self.ctrl, "set_ws_streaming_enabled", None)
        if callable(fn):
            try:
                fn(bool(self.v_ws.get()))
            except Exception as exc:
                get_fn = getattr(self.ctrl, "get_ws_streaming_enabled", None)
                self.v_ws.set(bool(get_fn()) if callable(get_fn) else True)
                self.lbl_status.config(text=str(exc) or "Could not update WebSocket setting.", fg=RED)
                return
        self.refresh_keys_list()
        self._show_state_saved_status()

    def _on_toggle_extended_hours(self) -> None:
        upd = getattr(self.ctrl, "update_config", None)
        if callable(upd):
            try:
                upd(extended_hours=bool(self.v_ext_hours.get()))
            except Exception as exc:
                self.v_ext_hours.set(bool(getattr(self.ctrl.cfg, "extended_hours", True)))
                self.lbl_status.config(text=str(exc) or "Could not save Extended Hours setting.", fg=RED)
                return
        self.refresh_keys_list()
        self.lbl_status.config(text="Saved", fg=GREEN)

    def _on_toggle_tick_flash(self) -> None:
        fn = getattr(self.ctrl, "set_tick_flash_enabled", None)
        if callable(fn):
            try:
                fn(bool(self.v_tick_flash.get()))
            except Exception as exc:
                get_fn = getattr(self.ctrl, "get_tick_flash_enabled", None)
                self.v_tick_flash.set(bool(get_fn()) if callable(get_fn) else True)
                self.lbl_status.config(text=str(exc) or "Could not save Tick Flash setting.", fg=RED)
                return
        self._show_state_saved_status()

    def _on_opacity_slide(self, val=None) -> None:
        if not getattr(self, "_ready", False) or not hasattr(self, "lbl_opacity_val"):
            return
        pct = max(50, min(100, int(float(val if val is not None else self.v_opacity.get()))))
        self._opacity_dirty = True
        self.lbl_opacity_val.config(text=f"{pct}%")
        self._update_appearance_preview()
        fn = getattr(self.ctrl, "on_look_changed", None)
        if callable(fn):
            try:
                fn({"opacity": round(pct / 100.0, 2)})
            except Exception:
                pass

    def _on_appearance_commit(self, _event=None) -> None:
        pct = max(50, min(100, int(self.v_opacity.get())))
        try:
            if self.lbl_opacity_val.winfo_exists():
                self.lbl_opacity_val.config(text=f"{pct}%")
        except tk.TclError:
            pass
        raw_sz = int(self.v_font_size.get())
        if raw_sz in (9, 11, 13):
            self._custom_font_size = None
            commit_sz = raw_sz
        elif self._custom_font_size is not None:
            commit_sz = self._custom_font_size
        else:
            commit_sz = 11
        upd = getattr(self.ctrl, "update_config", None)
        if callable(upd):
            try:
                upd(look={
                    "opacity": round(pct / 100.0, 2),
                    "background_mode": self.v_bg_mode.get(),
                    "size": commit_sz,
                })
                self._opacity_dirty = False
                self._update_appearance_preview()
                try:
                    if self.lbl_status.winfo_exists():
                        self.lbl_status.config(text="Saved", fg=GREEN)
                except tk.TclError:
                    pass
            except Exception as exc:
                log.warning("Failed to save appearance settings: %s", exc)
                look = dict(getattr(self.ctrl.cfg, "look", None) or {})
                try:
                    old_pct = max(50, min(100, int(round(float(look.get("opacity", 0.92)) * 100))))
                except (TypeError, ValueError):
                    old_pct = 92
                self.v_opacity.set(old_pct)
                try:
                    if self.lbl_opacity_val.winfo_exists():
                        self.lbl_opacity_val.config(text=f"{old_pct}%")
                except tk.TclError:
                    pass
                old_bg = str(look.get("background_mode", "panel"))
                if old_bg in ("panel", "transparent"):
                    self.v_bg_mode.set(old_bg)
                try:
                    old_sz = int(look.get("size", 11))
                    if old_sz in (9, 11, 13):
                        self._custom_font_size = None
                        self.v_font_size.set(old_sz)
                    else:
                        self._custom_font_size = max(7, min(20, old_sz))
                        self.v_font_size.set(0)
                except (TypeError, ValueError):
                    pass
                self._opacity_dirty = False
                self._update_appearance_preview()
                fn = getattr(self.ctrl, "on_look_changed", None)
                if callable(fn):
                    try:
                        fn(look)
                    except Exception as rb_exc:
                        log.warning("Failed to rollback look after save error: %s", rb_exc)
                try:
                    if self.lbl_status.winfo_exists():
                        self.lbl_status.config(text=str(exc) or "Could not save appearance.", fg=RED)
                except tk.TclError:
                    pass
        else:
            self._opacity_dirty = False
            self._update_appearance_preview()

    @staticmethod
    def _key_state_display(item: dict) -> tuple[str, str]:
        st = item.get("state", "ok")
        if st == "ok":
            return "OK", GREEN
        if st == "rate_limited":
            return f"429 ({item.get('retry_in_s', 0):.0f}s)", AMBER
        if st == "rejected":
            return "Invalid", RED
        return str(st), MUTED

    def _set_remove_buttons_state(self, state: str) -> None:
        for refs in getattr(self, "_key_row_refs", ()):
            btn = refs.get("remove_btn")
            if btn is not None:
                try:
                    if btn.winfo_exists():
                        btn.config(state=state)
                except tk.TclError:
                    pass

    def refresh_keys_list(self) -> None:
        if not hasattr(self, "keys_list_frame") or not self.keys_list_frame.winfo_exists():
            return

        cad_fn = getattr(self.ctrl, "poll_cadence_info", None)
        cad = cad_fn() if callable(cad_fn) else None
        mgr_fn = getattr(self.ctrl, "managed_api_keys_info", None)
        items = mgr_fn() if callable(mgr_fn) else []
        pool_fn = getattr(self.ctrl, "key_pool_info", None)
        pool_info = pool_fn() if callable(pool_fn) else {}
        is_demo = bool(getattr(self.ctrl, "is_demo", False)) or pool_info.get("source") == "demo"

        self.lbl_cadence.config(text=_format_cadence_text(cad, len(items)))
        if hasattr(self, "ent_new_keys") and hasattr(self, "btn_add_keys"):
            if is_demo:
                self.ent_new_keys.config(state="disabled")
                self.btn_add_keys.config(state="disabled")
            elif not self._adding_keys:
                self.ent_new_keys.config(state="normal")
                self.btn_add_keys.config(state="normal")
        if is_demo:
            self.lbl_keys_summary.config(text="Demo mode — API keys unused", fg=AMBER)
        elif not items:
            self.lbl_keys_summary.config(text="0 keys configured", fg=RED)
        else:
            ok_n = sum(1 for k in items if k.get("state") == "ok")
            rej_n = sum(1 for k in items if k.get("state") == "rejected")
            rl_n = sum(1 for k in items if k.get("state") == "rate_limited")
            if ok_n == len(items):
                self.lbl_keys_summary.config(text=f"{len(items)} active · all healthy", fg=GREEN)
            else:
                self.lbl_keys_summary.config(
                    text=f"{ok_n} OK · {rl_n} 429 · {rej_n} rejected",
                    fg=RED if rej_n else AMBER,
                )

        if not items:
            struct_sig: tuple = ("empty", is_demo)
        else:
            struct_sig = tuple(
                (
                    item.get("num"),
                    item.get("masked", "••••"),
                    item.get("source", "config.json"),
                    bool(item.get("removable")),
                    item.get("config_index"),
                )
                for item in items
            )

        if (
            struct_sig == self._keys_struct_sig
            and self.keys_list_frame.winfo_children()
            and (not items or len(self._key_row_refs) == len(items))
        ):
            for refs, item in zip(self._key_row_refs, items):
                st_txt, st_fg = self._key_state_display(item)
                calls = int(item.get("calls", 0) or 0)
                try:
                    if refs["status_lbl"].winfo_exists():
                        refs["status_lbl"].config(text=st_txt, fg=st_fg)
                    if refs["calls_lbl"].winfo_exists():
                        refs["calls_lbl"].config(text=f"{calls} calls")
                except tk.TclError:
                    break
            return

        for child in list(self.keys_list_frame.winfo_children()):
            child.destroy()
        self._key_row_refs = []
        self._keys_struct_sig = struct_sig

        if not items:
            msg = (
                "Running Demo mode with scripted prices."
                if is_demo
                else "No Finnhub API keys yet. Paste a key below to start live prices."
            )
            tk.Label(
                self.keys_list_frame,
                text=msg,
                bg=SURFACE_CARD,
                fg=MUTED,
                font=FONT_SM,
                anchor="w",
            ).pack(fill="x", pady=3)
            self._sync_keys_scrollregion()
            self.sync_scroll_viewport()
            self._notify_size_change()
            return

        for item in items:
            row = tk.Frame(
                self.keys_list_frame,
                bg=SURFACE_INSET,
                padx=9,
                pady=5,
                highlightthickness=1,
                highlightbackground=BORDER_INSET,
                highlightcolor=BORDER_INSET,
            )
            row.pack(fill="x", pady=2)
            rm_btn: Optional[tk.Button] = None
            if item.get("removable") and item.get("config_index") is not None:
                cidx = int(item["config_index"])
                rm_btn = pill_button(
                    row,
                    "Remove",
                    lambda idx=cidx: self._on_remove_key(idx),
                    danger=True,
                    image=self._ico_trash,
                    padx=8,
                    pady=2,
                    font=FONT_XS_B,
                )
                rm_btn.pack(side="right")
                if self._adding_keys:
                    rm_btn.config(state="disabled")

            label(row, f"Key #{item['num']}", fg=FG, bold=True, bg=SURFACE_INSET, font=FONT_SM_B).pack(
                side="left", padx=(0, 6)
            )
            tk.Label(
                row,
                text=item.get("masked", "••••"),
                bg=SURFACE_INSET,
                fg=MUTED,
                font=mono_font(9, master=self),
            ).pack(side="left", padx=(0, 6))
            src_txt, src_tone = _KEY_SOURCE_TONES.get(item.get("source", "config.json"), ("Key", "neutral"))
            badge_label(row, src_txt, tone=src_tone, font=ui_font(7, bold=True), padx=5, pady=1).pack(
                side="left", padx=(0, 8)
            )

            st_txt, st_fg = self._key_state_display(item)
            status_lbl = label(row, st_txt, fg=st_fg, bg=SURFACE_INSET, font=FONT_XS_B)
            status_lbl.pack(side="left", padx=(0, 8))
            calls = int(item.get("calls", 0) or 0)
            calls_lbl = tk.Label(
                row,
                text=f"{calls} calls",
                bg=SURFACE_INSET,
                fg=DIM,
                font=mono_font(8, master=self),
            )
            calls_lbl.pack(side="left")
            self._key_row_refs.append({
                "status_lbl": status_lbl,
                "calls_lbl": calls_lbl,
                "remove_btn": rm_btn,
            })

        self._sync_keys_scrollregion()
        self.sync_scroll_viewport()
        self._notify_size_change()

    def _on_test_add_keys(self, _event=None) -> None:
        if self._adding_keys or bool(getattr(self.ctrl, "is_demo", False)):
            return
        raw = self.v_new_keys.get().strip()
        if not raw:
            self.lbl_status.config(text="Enter at least one Finnhub API key.", fg=RED)
            return
        val_fn = getattr(self.ctrl, "validate_candidate_api_keys", None)
        add_fn = getattr(self.ctrl, "test_and_add_api_keys", None)
        if not callable(add_fn):
            return

        self._adding_keys = True
        self.ent_new_keys.config(state="disabled")
        self.btn_add_keys.config(state="disabled", text="Testing...")
        self._set_remove_buttons_state("disabled")
        self.lbl_status.config(text="Testing Finnhub API key...", fg=MUTED)
        existing = combine_api_keys(
            getattr(self.ctrl, "env_keys", []),
            list(getattr(self.ctrl.cfg, "api_keys", []) or []),
        )

        validated_async = callable(val_fn)

        def work():
            if validated_async:
                return val_fn(raw, existing, validator=self._key_validator)
            return ([], 0)

        def done(val_res, exc):
            if self._closed or not self.winfo_exists():
                return
            self._adding_keys = False
            self._set_remove_buttons_state("normal")
            if not bool(getattr(self.ctrl, "is_demo", False)):
                self.ent_new_keys.config(state="normal")
                self.btn_add_keys.config(state="normal", text="Test & Save")
            else:
                self.btn_add_keys.config(text="Test & Save")
            if exc is not None:
                self.lbl_status.config(text=str(exc) or "Could not validate API key.", fg=RED)
                return
            if validated_async:
                fresh, dups = val_res if isinstance(val_res, tuple) and len(val_res) == 2 else ([], 0)
                if not fresh:
                    if self.v_new_keys.get().strip() == raw:
                        self.v_new_keys.set("")
                    self.refresh_keys_list()
                    if dups > 0:
                        self.lbl_status.config(text="Key already configured.", fg=AMBER)
                    else:
                        self.lbl_status.config(text="No valid new keys found.", fg=MUTED)
                    return
                validated_set = set(fresh)

                def _recheck(k):
                    if k in validated_set:
                        return (True, "ok")
                    if callable(self._key_validator):
                        return self._key_validator(k)
                    from providers.finnhub import validate_api_key
                    return validate_api_key(k)

                add_raw = ",".join(fresh)
                add_validator = _recheck
            else:
                add_raw = raw
                add_validator = self._key_validator
            try:
                res = add_fn(add_raw, validator=add_validator)
            except Exception as save_exc:
                self.lbl_status.config(text=str(save_exc) or "Could not save API key.", fg=RED)
                return
            if self.v_new_keys.get().strip() == raw:
                self.v_new_keys.set("")
            self.refresh_keys_list()
            added = int((res or {}).get("added", 0))
            dups = int((res or {}).get("skipped_duplicates", 0))
            if added > 0:
                self.lbl_status.config(
                    text=f"Saved {added} key{'s' if added != 1 else ''} ({res.get('total', added)} total)",
                    fg=GREEN,
                )
            elif dups > 0:
                self.lbl_status.config(text="Key already configured.", fg=AMBER)
            else:
                self.lbl_status.config(text="Saved", fg=GREEN)

        run_call = getattr(self.ctrl, "run_call", None)
        if callable(run_call):
            run_call(work, done)
        else:
            try:
                r = work()
                done(r, None)
            except Exception as exc:
                done(None, exc)

    def _on_remove_key(self, config_index: int) -> None:
        if self._adding_keys:
            return
        rm_fn = getattr(self.ctrl, "remove_saved_api_key", None)
        if not callable(rm_fn):
            return
        if not messagebox.askyesno(
            "Remove API Key",
            "Permanently remove this Finnhub API key from your saved settings?",
            parent=self.winfo_toplevel(),
        ):
            return
        try:
            res = rm_fn(config_index)
            self.refresh_keys_list()
            self.lbl_status.config(text=f"Removed key ({res.get('total', 0)} active)", fg=GREEN)
        except Exception as exc:
            self.lbl_status.config(text=str(exc) or "Could not remove key.", fg=RED)

    def _sync_chart_controls(self) -> None:
        key = self._chart_label_to_key.get(self.v_chart_provider.get(), DEFAULT_CHART_PROVIDER)
        st = "normal" if key == "custom" else "disabled"
        self.ent_chart_custom.config(state=st)
        self.btn_save_custom.config(state=st)

    def _on_chart_provider_changed(self, *_args) -> None:
        self._sync_chart_controls()
        key = self._chart_label_to_key.get(self.v_chart_provider.get(), DEFAULT_CHART_PROVIDER)
        if key == "custom":
            if self.v_chart_custom.get().strip():
                self._on_save_custom_chart()
            else:
                self.lbl_status.config(
                    text="Enter a custom URL with {SYMBOL} and click Save",
                    fg=MUTED,
                )
                try:
                    self.ent_chart_custom.focus_set()
                except tk.TclError:
                    pass
            return
        fn = getattr(self.ctrl, "set_chart_settings", None)
        if callable(fn):
            try:
                fn(provider=key)
            except Exception as exc:
                get_fn = getattr(self.ctrl, "get_chart_settings", None)
                if callable(get_fn):
                    cp = get_fn() or {}
                    old_k = str(cp.get("provider", DEFAULT_CHART_PROVIDER)).lower()
                    self.v_chart_provider.set(
                        self._chart_key_to_label.get(old_k, self._chart_key_to_label[DEFAULT_CHART_PROVIDER])
                    )
                    self._sync_chart_controls()
                self.lbl_status.config(text=str(exc) or "Could not save chart provider.", fg=RED)
                return
        self.lbl_status.config(text="Saved", fg=GREEN)

    def _on_save_custom_chart(self, _event=None) -> None:
        fn = getattr(self.ctrl, "set_chart_settings", None)
        if not callable(fn):
            return
        try:
            saved = fn(provider="custom", custom_url=self.v_chart_custom.get())
            if isinstance(saved, dict) and "custom_url" in saved:
                self.v_chart_custom.set(saved["custom_url"])
            self.lbl_status.config(text="Saved", fg=GREEN)
        except Exception as exc:
            self.lbl_status.config(text=str(exc) or "Invalid custom URL.", fg=RED)

    def cleanup(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._cancel_keys_refresh()
        if getattr(self, "_opacity_dirty", False):
            self._opacity_dirty = False
            try:
                if self.winfo_exists():
                    self._on_appearance_commit()
            except tk.TclError:
                pass
        self._closed = True

    def _close(self) -> None:
        self.cleanup()
        if callable(self._on_close):
            self._on_close()
            return
        if self.winfo_exists():
            self.destroy()


class SettingsDialog(tk.Toplevel):
    """Thin Toplevel wrapper around SettingsPanel preserving the original modal API."""

    def __init__(
        self,
        parent,
        ctrl,
        *,
        place_anchor=None,
        shortcut_ops=None,
        initial_tab: str = "general",
        on_test_alert: Optional[Callable[[], None]] = None,
        key_validator: Optional[Callable[[str], tuple[bool, str]]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self._closing = False
        self._ready = False

        self.title("Settings — Stock Alert Widget")
        self.configure(bg=SURFACE_SHELL)
        self.resizable(False, False)
        set_transient_if_mapped(self, parent)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        self.panel = SettingsPanel(
            self,
            ctrl,
            shortcut_ops=shortcut_ops,
            initial_tab=initial_tab,
            on_test_alert=on_test_alert,
            key_validator=key_validator,
            on_close=self._close,
            show_header_back=False,
            on_size_change=self._on_panel_size_change,
        )
        self.panel.pack(fill="both", expand=True)
        self.bind("<MouseWheel>", self.panel.on_mousewheel)
        self.bind("<Destroy>", self._on_destroy, add="+")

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

    def _on_destroy(self, e) -> None:
        if e.widget is self:
            panel = self.__dict__.get("panel")
            if panel is not None:
                panel._cancel_keys_refresh()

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
            rx = int(self.winfo_rootx())
            ry = int(self.winfo_rooty())
            border_w = max(0, rx - x) if rx > x else 8
            title_h = max(0, ry - y) if ry > y else 32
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
    def _opacity_dirty(self):
        return self.panel._opacity_dirty

    @_opacity_dirty.setter
    def _opacity_dirty(self, value: bool) -> None:
        self.panel._opacity_dirty = bool(value)

    @property
    def _adding_keys(self):
        return self.panel._adding_keys

    @property
    def _shortcut_busy(self):
        return self.panel._shortcut_busy

    def select_tab(self, tab_key: str) -> None:
        self.panel.select_tab(tab_key)

    def sync_scroll_viewport(self, max_body_h: Optional[int] = None) -> None:
        self.panel.sync_scroll_viewport(max_body_h=max_body_h)

    def on_mousewheel(self, e) -> str:
        return self.panel.on_mousewheel(e)

    def _set_remove_buttons_state(self, state: str) -> None:
        for refs in getattr(self, "_key_row_refs", ()):
            btn = refs.get("remove_btn")
            if btn is not None:
                try:
                    if btn.winfo_exists():
                        btn.config(state=state)
                except tk.TclError:
                    pass

    def refresh_keys_list(self) -> None:
        self.panel.refresh_keys_list()

    def _on_opacity_slide(self, val=None) -> None:
        self.panel._on_opacity_slide(val)

    def _on_appearance_commit(self, _event=None) -> None:
        self.panel._on_appearance_commit(_event)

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


class FirstRunKeyPanel(tk.Frame):
    """Plug-and-play Command Bento onboarding card centered inside the 680x580 shell."""

    def __init__(
        self,
        parent,
        ctrl,
        *,
        validator: Optional[Callable[[str], tuple[bool, str]]] = None,
        on_close: Optional[Callable[[], None]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self.ctrl = ctrl
        self._validator = validator
        self._on_close = on_close
        self._busy = False
        self._closed = False
        self._max_body_h: Optional[int] = None
        self._scroll_needed = False
        self._icon_refs: list[tk.PhotoImage] = []

        self._ico_key = get_icon("key", tone="accent_fg", size=16, master=self)
        self._ico_ext = get_icon("external_link", tone="accent_fg", size=12, master=self)
        self._ico_check = get_icon("check", tone="white", size=12, master=self)
        self._icon_refs.extend([self._ico_key, self._ico_ext, self._ico_check])

        # Center a ~460px Command Bento card both horizontally and vertically inside a scrollable viewport
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self._scroll_canvas = tk.Canvas(self, bg=SURFACE_SHELL, highlightthickness=0, bd=0)
        self._scroll_sb = tk.Scrollbar(
            self,
            orient="vertical",
            command=self._scroll_canvas.yview,
            bg=SURFACE_CTRL,
            troughcolor=SURFACE_SHELL,
            activebackground=SURFACE_HOVER,
            highlightthickness=0,
            bd=0,
        )
        self._scroll_canvas.configure(yscrollcommand=self._scroll_sb.set)
        self._scroll_canvas.grid(row=0, column=0, sticky="nsew")
        self._scroll_sb.grid(row=0, column=1, sticky="ns")
        self._scroll_sb.grid_remove()

        self._scroll_inner = tk.Frame(self._scroll_canvas, bg=SURFACE_SHELL)
        self._scroll_inner.grid_rowconfigure(0, weight=1)
        self._scroll_inner.grid_columnconfigure(0, weight=1)
        self._scroll_win_id = self._scroll_canvas.create_window((0, 0), window=self._scroll_inner, anchor="nw")
        self._scroll_canvas.bind("<Configure>", lambda _e: self.sync_scroll_viewport())
        self.bind("<MouseWheel>", self.on_mousewheel)

        self.card = card_frame(self._scroll_inner, padx=22, pady=20)
        self.card.grid(row=0, column=0, padx=24, pady=24)

        # Lock crisp ~460px outer width (416px inner + 44px padx) without breaking Toplevel reqwidth
        tk.Frame(self.card, bg=SURFACE_CARD, width=416, height=1, bd=0, highlightthickness=0).pack(fill="x")

        hdr = tk.Frame(self.card, bg=SURFACE_CARD)
        hdr.pack(fill="x", pady=(0, 12))

        badge_box = tk.Frame(
            hdr,
            bg=ACCENT_PILL_BG,
            width=36,
            height=36,
            highlightthickness=1,
            highlightbackground=ACCENT_PILL_BORDER,
            highlightcolor=ACCENT_PILL_BORDER,
        )
        badge_box.pack_propagate(False)
        badge_box.pack(side="left", padx=(0, 12))
        key_lbl = tk.Label(badge_box, image=self._ico_key, bg=ACCENT_PILL_BG, bd=0)
        key_lbl._icon_ref = self._ico_key
        key_lbl.place(relx=0.5, rely=0.5, anchor="center")

        title_col = tk.Frame(hdr, bg=SURFACE_CARD)
        title_col.pack(side="left", fill="x", expand=True)
        tk.Label(
            title_col,
            text="FIRST-TIME SETUP",
            bg=SURFACE_CARD,
            fg=ACCENT_FG,
            font=mono_font(7, bold=True, master=self),
            anchor="w",
        ).pack(anchor="w")
        label(
            title_col,
            "Connect Live US Stock Prices",
            fg=FG,
            bold=True,
            bg=SURFACE_CARD,
            font=ui_font(12, bold=True),
        ).pack(anchor="w")

        tk.Label(
            self.card,
            text=(
                "Paste one or more free Finnhub API keys below (comma-separated) "
                "to start live quotes & alerts automatically — no terminal setup needed."
            ),
            bg=SURFACE_CARD,
            fg=FG_SUBTLE,
            font=FONT_SM,
            anchor="w",
            justify="left",
            wraplength=412,
        ).pack(fill="x", pady=(0, 10))

        link_btn = tk.Button(
            self.card,
            text="Get a free API key at finnhub.io ",
            image=self._ico_ext,
            compound="right",
            command=self._open_register_url,
            bg=SURFACE_CARD,
            fg=ACCENT_FG,
            activebackground=SURFACE_CARD,
            activeforeground=FG,
            relief="flat",
            bd=0,
            padx=0,
            pady=2,
            font=FONT_SM_B,
            cursor="hand2",
            anchor="w",
        )
        link_btn._icon_ref = self._ico_ext
        link_btn.pack(anchor="w", pady=(0, 12))

        label(self.card, "FINNHUB API KEY(S)", fg=MUTED, bold=True, bg=SURFACE_CARD, font=FONT_XS_B).pack(
            anchor="w", pady=(0, 4)
        )
        self.v_keys = tk.StringVar(value="")
        self.ent_keys = styled_entry(
            self.card,
            self.v_keys,
            width=44,
            mono=True,
            show="*",
            font=mono_font(10, master=self),
        )
        self.ent_keys.pack(fill="x", pady=(0, 6))
        self.ent_keys.bind("<Return>", self._on_save)

        self.lbl_status = label(
            self.card,
            "",
            fg=MUTED,
            bg=SURFACE_CARD,
            font=FONT_XS,
            wraplength=412,
            justify="left",
        )
        self.lbl_status.pack(fill="x", pady=(0, 12))

        divider(self.card, color=BORDER).pack(fill="x", pady=(0, 12))

        foot = tk.Frame(self.card, bg=SURFACE_CARD)
        foot.pack(fill="x")
        self.btn_skip = pill_button(foot, "Skip for now", self._close, padx=12, pady=5, font=FONT_SM_B)
        self.btn_skip.pack(side="left")
        self.btn_save = pill_button(
            foot,
            "Test & Save",
            self._on_save,
            primary=True,
            image=self._ico_check,
            padx=14,
            pady=5,
            font=FONT_SM_B,
        )
        self.btn_save.pack(side="right")

        self.bind("<Destroy>", self._on_destroy, add="+")
        self.sync_scroll_viewport()
        try:
            self.ent_keys.focus_set()
        except tk.TclError:
            pass

    def _on_destroy(self, e) -> None:
        if e.widget is self:
            self._closed = True

    def _open_register_url(self) -> None:
        try:
            ok = open_chart_url("https://finnhub.io/register")
        except Exception as exc:
            log.warning("Failed to open Finnhub registration URL: %s", exc)
            ok = False
        if not ok and self.winfo_exists():
            self.lbl_status.config(
                text="Could not open browser. Visit https://finnhub.io/register",
                fg=RED,
            )

    def sync_scroll_viewport(self, max_body_h: Optional[int] = None) -> None:
        if max_body_h is not None:
            self._max_body_h = max(120, int(max_body_h))
        if getattr(self, "_closed", False) or not hasattr(self, "_scroll_canvas") or not self._scroll_canvas.winfo_exists():
            return
        try:
            self._scroll_inner.update_idletasks()
            req_w = max(1, int(self.card.winfo_reqwidth()) + 48)
            req_h = max(1, int(self.card.winfo_reqheight()) + 48)
            alloc_w = int(self._scroll_canvas.winfo_width() or 0)
            alloc_h = int(self._scroll_canvas.winfo_height() or 0)
            win_w = alloc_w if alloc_w > 1 else req_w
            vis_h = alloc_h if alloc_h > 1 else (
                min(req_h, self._max_body_h) if self._max_body_h is not None else req_h
            )
            inner_h = max(vis_h, req_h)
            self._scroll_canvas.itemconfigure(self._scroll_win_id, width=win_w, height=inner_h)
            self._scroll_canvas.configure(scrollregion=(0, 0, win_w, inner_h))
            need_sb = (req_h > vis_h + 1) if alloc_h > 1 else (
                self._max_body_h is not None and req_h > self._max_body_h
            )
            if alloc_h <= 1:
                self._scroll_canvas.config(width=win_w, height=vis_h)
            if need_sb:
                if not self._scroll_needed:
                    self._scroll_needed = True
                    self._scroll_sb.grid()
            else:
                if self._scroll_needed:
                    self._scroll_needed = False
                    self._scroll_sb.grid_remove()
                self._scroll_canvas.yview_moveto(0.0)
        except tk.TclError:
            pass

    def on_mousewheel(self, event) -> str:
        delta = int(getattr(event, "delta", 0) or 0)
        if not delta or getattr(self, "_closed", False) or not hasattr(self, "_scroll_canvas"):
            return "break"
        try:
            if not self._scroll_needed or not self._scroll_canvas.winfo_exists():
                return "break"
            steps = int(-delta / 120) or (-1 if delta > 0 else 1)
            self._scroll_canvas.yview_scroll(steps * 2, "units")
        except tk.TclError:
            pass
        return "break"

    def _on_save(self, _event=None) -> None:
        if self._busy:
            return
        raw = self.v_keys.get().strip()
        if not raw:
            self.lbl_status.config(text="Enter a Finnhub API key or click Skip for now.", fg=RED)
            return
        val_fn = getattr(self.ctrl, "validate_candidate_api_keys", None)
        add_fn = getattr(self.ctrl, "test_and_add_api_keys", None)
        if not callable(add_fn):
            return

        self._busy = True
        self.ent_keys.config(state="disabled")
        self.btn_save.config(state="disabled", text="Testing...")
        self.lbl_status.config(text="Testing key with Finnhub...", fg=MUTED)
        existing = combine_api_keys(
            getattr(self.ctrl, "env_keys", []),
            list(getattr(self.ctrl.cfg, "api_keys", []) or []),
        )

        validated_async = callable(val_fn)

        def work():
            if validated_async:
                return val_fn(raw, existing, validator=self._validator)
            return ([], 0)

        def done(val_res, exc):
            if self._closed or not self.winfo_exists():
                return
            self._busy = False
            self.ent_keys.config(state="normal")
            self.btn_save.config(state="normal", text="Test & Save")
            if exc is not None:
                self.lbl_status.config(text=str(exc) or "Could not validate key.", fg=RED)
                return
            if validated_async:
                fresh, dups = val_res if isinstance(val_res, tuple) and len(val_res) == 2 else ([], 0)
                if not fresh:
                    self.lbl_status.config(
                        text="Key already configured." if dups > 0 else "No valid new keys found.",
                        fg=AMBER if dups > 0 else MUTED,
                    )
                    return
                validated_set = set(fresh)

                def _recheck(k):
                    if k in validated_set:
                        return (True, "ok")
                    if callable(self._validator):
                        return self._validator(k)
                    from providers.finnhub import validate_api_key
                    return validate_api_key(k)

                add_raw = ",".join(fresh)
                add_validator = _recheck
            else:
                add_raw = raw
                add_validator = self._validator
            try:
                add_fn(add_raw, validator=add_validator)
            except Exception as save_exc:
                self.lbl_status.config(text=str(save_exc) or "Could not save key.", fg=RED)
                return
            self._close()

        run_call = getattr(self.ctrl, "run_call", None)
        if callable(run_call):
            run_call(work, done)
        else:
            try:
                r = work()
                done(r, None)
            except Exception as exc:
                done(None, exc)

    def cleanup(self) -> None:
        self._closed = True
        return None

    def _close(self) -> None:
        self.cleanup()
        if callable(self._on_close):
            self._on_close()
            return
        if self.winfo_exists():
            self.destroy()


class FirstRunKeyDialog(tk.Toplevel):
    """Thin Toplevel wrapper around FirstRunKeyPanel preserving the original modal API."""

    def __init__(
        self,
        parent,
        ctrl,
        *,
        place_anchor=None,
        validator: Optional[Callable[[str], tuple[bool, str]]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self._closing = False
        self.title("Welcome — Setup Finnhub API Key")
        self.configure(bg=SURFACE_SHELL, highlightthickness=1, highlightbackground=BORDER)
        self.resizable(False, False)
        set_transient_if_mapped(self, parent)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        self.panel = FirstRunKeyPanel(
            self,
            ctrl,
            validator=validator,
            on_close=self._close,
        )
        self.panel.pack(fill="both", expand=True)
        self.bind("<MouseWheel>", self.panel.on_mousewheel)

        place_near_widget(self, place_anchor or parent)
        try:
            self.panel.ent_keys.focus_set()
        except tk.TclError:
            pass

    def __getattr__(self, name: str):
        panel = self.__dict__.get("panel")
        if panel is not None:
            return getattr(panel, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def v_keys(self):
        return self.panel.v_keys

    @property
    def ent_keys(self):
        return self.panel.ent_keys

    @property
    def lbl_status(self):
        return self.panel.lbl_status

    @property
    def btn_skip(self):
        return self.panel.btn_skip

    @property
    def btn_save(self):
        return self.panel.btn_save

    @property
    def _busy(self):
        return self.panel._busy

    def _on_save(self, _event=None) -> None:
        self.panel._on_save(_event)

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
