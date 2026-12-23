"""Unified 4-tab Settings dialog and First-Run Finnhub API Key setup modal."""
from __future__ import annotations

import os
import subprocess
import tkinter as tk
from typing import Callable, Optional

from charts import (CHART_PROVIDERS, CHART_PROVIDER_ORDER, DEFAULT_CHART_PROVIDER,
                    open_chart_url)
from config import combine_api_keys
from ui.common import (ACCENT, AMBER, BG, BG2, BTN, DIM, FG, FONT, FONT_B, GREEN,
                       MUTED, RED, button, entry, label, menu,
                       set_transient_if_mapped)
from ui.editor import place_near_widget

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

_KEY_SOURCE_BADGES = {
    "both": ("Env + Saved", ACCENT),
    "environment": ("Env var", "#64748B"),
    "config.json": ("Saved in app", "#1E3A8A"),
}

_TAB_ORDER = (
    ("general", "General"),
    ("alerts", "Alerts & Sound"),
    ("feed", "Live Feed & Keys"),
    ("appearance", "Appearance"),
)


def _format_cadence_text(cadence: dict | None, total_keys: int) -> str:
    if isinstance(cadence, dict) and cadence.get("is_demo"):
        return "Poll cadence: Demo mode (simulated prices every 2s)"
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


class SettingsDialog(tk.Toplevel):
    """4-tab Settings modal: General, Alerts & Sound, Live Feed & Keys, and Appearance."""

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
        super().__init__(parent, bg=BG)
        self.ctrl = ctrl
        if shortcut_ops is None:
            from tools import startup_shortcut as _sc
            shortcut_ops = _sc
        self._ops = shortcut_ops
        self._on_test_alert_cb = on_test_alert
        self._key_validator = key_validator
        self._adding_keys = False
        self._shortcut_busy = False
        self._custom_font_size: Optional[int] = None
        self._ready = False
        self._opacity_dirty = False
        self._keys_poll_job: Optional[str] = None
        self._active_tab = "general"
        self._tab_btns: dict[str, tuple[tk.Button, tk.Frame]] = {}
        self._tab_frames: dict[str, tk.Frame] = {}

        self.title("Settings — Stock Alert Widget")
        self.configure(bg=BG)
        self.resizable(False, False)
        set_transient_if_mapped(self, parent)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=14, pady=(12, 6))
        label(top, "⚙ Settings", fg=FG, bold=True, bg=BG).pack(side="left")

        # ---- 4-Tab Bar ----
        tab_bar = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        tab_bar.pack(fill="x", padx=14, pady=(0, 10))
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
                pady=6,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
            )
            btn.pack(fill="x")
            bar = tk.Frame(cell, bg=BG2, height=2)
            bar.pack(fill="x")
            self._tab_btns[key] = (btn, bar)

        self._tab_body = tk.Frame(self, bg=BG)
        self._tab_body.pack(fill="both", expand=True, padx=14, pady=(0, 8))

        for key, _title in _TAB_ORDER:
            self._tab_frames[key] = tk.Frame(self._tab_body, bg=BG)

        cb_kw = dict(
            bg=BG2,
            fg=FG,
            selectcolor=BG,
            activebackground=BG2,
            activeforeground=FG,
            disabledforeground=DIM,
            font=FONT,
            anchor="w",
        )
        rb_kw = dict(cb_kw)

        self._build_general_tab(cb_kw)
        self._build_alerts_tab(cb_kw, rb_kw)
        self._build_feed_keys_tab(cb_kw)
        self._build_appearance_tab(cb_kw, rb_kw)

        # ---- Footer ----
        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=14, pady=(0, 12))
        self.btn_close = button(foot, "Close", self._close, bg=BTN)
        self.btn_close.pack(side="right")
        self.lbl_status = label(foot, "", fg=GREEN, bg=BG, wraplength=360, justify="left")
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self._sync_session_controls()
        self._sync_proximity_controls()
        self._sync_earnings_controls()
        self._sync_quiet_controls()
        self._sync_chart_controls()
        self.refresh_keys_list()
        self.select_tab(initial_tab)
        self.update_idletasks()
        place_near_widget(self, place_anchor or parent)
        self._ready = True
        try:
            self.focus_force()
        except tk.TclError:
            pass

    # ---- Tab switching & positioning ---------------------------------------------------------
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

    def select_tab(self, tab_key: str) -> None:
        key = tab_key if tab_key in self._tab_frames else "general"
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
        if key == "feed":
            self.refresh_keys_list()
            self._schedule_keys_refresh()
        else:
            self._cancel_keys_refresh()
        if getattr(self, "_ready", False):
            self.update_idletasks()
            self._clamp_to_work_area()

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
        if not self.winfo_exists() or self._active_tab != "feed":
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

        sec1 = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec1.pack(fill="x", pady=(0, 10))
        label(sec1, "Startup & Launch (Windows)", fg=FG, bold=True, bg=BG2).pack(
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

        tk.Label(
            sec1,
            text="Works even when the widget is closed — no Windows settings needed.",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=440,
        ).pack(fill="x", padx=12, pady=(0, 10))

        # Chart Provider
        sec_chart = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec_chart.pack(fill="x", pady=(0, 10))
        label(sec_chart, "Chart Provider", fg=FG, bold=True, bg=BG2).pack(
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

        row1 = tk.Frame(sec_chart, bg=BG2)
        row1.pack(fill="x", padx=12, pady=(2, 4))
        label(row1, "Default chart site", fg=FG, bg=BG2).pack(side="left", padx=(0, 8))
        self.opt_chart_provider = menu(
            row1,
            self.v_chart_provider,
            chart_labels,
            self._on_chart_provider_changed,
            width=16,
        )
        self.opt_chart_provider.pack(side="left")

        row2 = tk.Frame(sec_chart, bg=BG2)
        row2.pack(fill="x", padx=12, pady=(2, 4))
        label(row2, "Custom URL", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 8))
        self.ent_chart_custom = entry(row2, self.v_chart_custom, 30)
        self.ent_chart_custom.pack(side="left", fill="x", expand=True)
        self.ent_chart_custom.bind("<Return>", self._on_save_custom_chart)
        self.btn_save_custom = button(row2, "Save", self._on_save_custom_chart, bg=BTN)
        self.btn_save_custom.pack(side="left", padx=(6, 0))

        tk.Label(
            sec_chart,
            text="Use {SYMBOL} as placeholder, e.g. https://stockanalysis.com/stocks/{SYMBOL}/",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=440,
        ).pack(fill="x", padx=12, pady=(0, 10))

        # Data folder utility
        sec_data = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec_data.pack(fill="x", pady=(0, 2))
        row_d = tk.Frame(sec_data, bg=BG2)
        row_d.pack(fill="x", padx=12, pady=8)
        label(row_d, "Local data & logs", fg=FG, bold=True, bg=BG2).pack(side="left")
        button(row_d, "Open Data Folder", self._open_data_folder, bg=BTN).pack(side="right")

    # ---- Tab 2: Alerts & Sound ---------------------------------------------------------------
    def _build_alerts_tab(self, cb_kw: dict, rb_kw: dict) -> None:
        tab = self._tab_frames["alerts"]
        cfg = self.ctrl.cfg

        # Card 1: Quiet Hours & Delivery Defaults
        sec_q = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec_q.pack(fill="x", pady=(0, 5))
        hdr_q = tk.Frame(sec_q, bg=BG2)
        hdr_q.pack(fill="x", padx=12, pady=(5, 2))
        label(hdr_q, "Delivery & Quiet Hours (IST)", fg=FG, bold=True, bg=BG2).pack(side="left")
        self.btn_test_alert = button(hdr_q, "Test Alert", self._on_test_alert, bg=BTN)
        self.btn_test_alert.pack(side="right")

        qh = getattr(cfg, "quiet_hours_ist", None)
        self.v_quiet_enabled = tk.BooleanVar(value=qh is not None)
        self.v_quiet_start = tk.StringVar(value=qh[0].strftime("%H:%M") if qh else "23:00")
        self.v_quiet_end = tk.StringVar(value=qh[1].strftime("%H:%M") if qh else "07:00")

        self.cb_quiet = tk.Checkbutton(
            sec_q,
            text="Silence chimes, alarms & approaching alerts during Quiet Hours (IST)",
            variable=self.v_quiet_enabled,
            command=self._on_toggle_quiet_hours,
            **cb_kw,
        )
        self.cb_quiet.pack(fill="x", padx=10, pady=(0, 1))

        qh_row = tk.Frame(sec_q, bg=BG2)
        qh_row.pack(fill="x", padx=(26, 12), pady=(0, 3))
        label(qh_row, "From", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 6))
        self.ent_quiet_start = entry(qh_row, self.v_quiet_start, 6)
        self.ent_quiet_start.pack(side="left")
        self.ent_quiet_start.bind("<Return>", self._on_save_quiet_hours)
        label(qh_row, "to", fg=MUTED, bg=BG2).pack(side="left", padx=6)
        self.ent_quiet_end = entry(qh_row, self.v_quiet_end, 6)
        self.ent_quiet_end.pack(side="left")
        self.ent_quiet_end.bind("<Return>", self._on_save_quiet_hours)
        self.btn_save_quiet = button(qh_row, "Save", self._on_save_quiet_hours, bg=BTN)
        self.btn_save_quiet.pack(side="left", padx=(8, 0))

        master_row = tk.Frame(sec_q, bg=BG2)
        master_row.pack(fill="x", padx=10, pady=(0, 2))
        self.v_master_sound = tk.BooleanVar(value=bool(getattr(cfg, "sound", True)))
        self.v_master_toast = tk.BooleanVar(value=bool(getattr(cfg, "toast", True)))
        self.cb_master_sound = tk.Checkbutton(
            master_row, text="Enable sound alarms", variable=self.v_master_sound,
            command=self._on_delivery_defaults_changed, **cb_kw,
        )
        self.cb_master_toast = tk.Checkbutton(
            master_row, text="Enable Windows toasts", variable=self.v_master_toast,
            command=self._on_delivery_defaults_changed, **cb_kw,
        )
        self.cb_master_sound.pack(side="left", padx=(0, 12))
        self.cb_master_toast.pack(side="left")

        opts_row = tk.Frame(sec_q, bg=BG2)
        opts_row.pack(fill="x", padx=12, pady=(1, 5))
        cur_prio = str(getattr(cfg, "default_priority", "MEDIUM")).upper()
        prio_opts = ("LOW", "MEDIUM", "HIGH", "CUSTOM") if cur_prio == "CUSTOM" else ("LOW", "MEDIUM", "HIGH")
        if cur_prio not in prio_opts:
            cur_prio = "MEDIUM"
        self.v_default_prio = tk.StringVar(value=cur_prio)
        label(opts_row, "Default priority", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 4))
        menu(opts_row, self.v_default_prio, prio_opts, self._on_delivery_defaults_changed, width=8).pack(side="left", padx=(0, 10))

        pop_s = int(getattr(cfg, "pop_seconds", 10) or 10)
        pop_opts = ["5s", "10s", "15s", "20s"]
        pop_lbl = f"{pop_s}s" if pop_s > 0 else "10s"
        if pop_s > 0 and pop_lbl not in pop_opts:
            pop_opts.append(pop_lbl)
            pop_opts.sort(key=lambda s: int(s.rstrip("s")))
        self.v_pop_sec = tk.StringVar(value=pop_lbl)
        label(opts_row, "Popup", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 4))
        menu(opts_row, self.v_pop_sec, pop_opts, self._on_delivery_defaults_changed, width=5).pack(side="left", padx=(0, 10))

        esc_s = int(getattr(cfg, "escalation_seconds", 120) or 120)
        self._esc_map: dict[str, int] = {"1m": 60, "2m": 120, "5m": 300}
        if esc_s > 0 and esc_s not in self._esc_map.values():
            custom_esc_lbl = f"{esc_s // 60}m" if esc_s % 60 == 0 else f"{esc_s}s"
            self._esc_map[custom_esc_lbl] = esc_s
        esc_items = sorted(self._esc_map.items(), key=lambda kv: kv[1])
        esc_opts = [k for k, _ in esc_items]
        esc_lbl = next((k for k, v in esc_items if v == esc_s), "2m")
        self.v_esc_min = tk.StringVar(value=esc_lbl)
        label(opts_row, "HIGH repeat", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 4))
        menu(opts_row, self.v_esc_min, esc_opts, self._on_delivery_defaults_changed, width=5).pack(side="left")

        # Card 2: Market Session Alerts
        sec2 = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec2.pack(fill="x", pady=(0, 5))
        label(sec2, "Market Session Alerts", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(5, 1)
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

        sub = tk.Frame(sec2, bg=BG2)
        sub.pack(fill="x", padx=(24, 12), pady=(0, 4))
        self.rb_rh = tk.Radiobutton(
            sub, text="Regular Hours only (RH Open & Close)", variable=self.v_scope,
            value="rh", command=self._on_session_pref_changed, **rb_kw,
        )
        self.rb_rh.pack(fill="x", pady=0)
        self.rb_all = tk.Radiobutton(
            sub, text="All sessions (PH, RH, AH & Market Closed)", variable=self.v_scope,
            value="all", command=self._on_session_pref_changed, **rb_kw,
        )
        self.rb_all.pack(fill="x", pady=(0, 1))

        sess_deliv = tk.Frame(sub, bg=BG2)
        sess_deliv.pack(fill="x")
        self.cb_chime = tk.Checkbutton(
            sess_deliv, text="Play chime", variable=self.v_chime,
            command=self._on_session_pref_changed, **cb_kw,
        )
        self.cb_notif = tk.Checkbutton(
            sess_deliv, text="Show Windows notification", variable=self.v_notif,
            command=self._on_session_pref_changed, **cb_kw,
        )
        self.cb_chime.pack(side="left", padx=(0, 12))
        self.cb_notif.pack(side="left")

        # Card 3: Approaching Alert Notifications
        sec2b = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec2b.pack(fill="x", pady=(0, 5))
        label(sec2b, "Approaching Alert Notifications", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(5, 1)
        )

        get_prox_fn = getattr(self.ctrl, "get_proximity_alert_settings", None)
        prox_prefs = get_prox_fn() if callable(get_prox_fn) else {
            "enabled": False, "threshold_pct": 1, "chime": True, "notification": True,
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

        prox_sub = tk.Frame(sec2b, bg=BG2)
        prox_sub.pack(fill="x", padx=(24, 12), pady=(0, 4))

        thresh_row = tk.Frame(prox_sub, bg=BG2)
        thresh_row.pack(fill="x", pady=(0, 1))
        label(thresh_row, "Threshold:", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 8))
        self.rb_prox_1 = tk.Radiobutton(
            thresh_row, text="1%", variable=self.v_prox_thresh, value=1,
            command=self._on_proximity_pref_changed, **rb_kw,
        )
        self.rb_prox_2 = tk.Radiobutton(
            thresh_row, text="2%", variable=self.v_prox_thresh, value=2,
            command=self._on_proximity_pref_changed, **rb_kw,
        )
        self.rb_prox_3 = tk.Radiobutton(
            thresh_row, text="3%", variable=self.v_prox_thresh, value=3,
            command=self._on_proximity_pref_changed, **rb_kw,
        )
        self.rb_prox_1.pack(side="left", padx=(0, 8))
        self.rb_prox_2.pack(side="left", padx=(0, 8))
        self.rb_prox_3.pack(side="left")

        deliv_row = tk.Frame(prox_sub, bg=BG2)
        deliv_row.pack(fill="x")
        self.cb_prox_chime = tk.Checkbutton(
            deliv_row, text="Play chime", variable=self.v_prox_chime,
            command=self._on_proximity_pref_changed, **cb_kw,
        )
        self.cb_prox_notif = tk.Checkbutton(
            deliv_row, text="Show Windows notification", variable=self.v_prox_notif,
            command=self._on_proximity_pref_changed, **cb_kw,
        )
        self.cb_prox_chime.pack(side="left", padx=(0, 12))
        self.cb_prox_notif.pack(side="left")

        # Card 4: Watchlist Earnings Reminders
        sec2c = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec2c.pack(fill="x", pady=(0, 2))
        label(sec2c, "Watchlist Earnings Reminders", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(5, 1)
        )
        get_earn_fn = getattr(self.ctrl, "get_earnings_reminder_settings", None)
        earn_prefs = get_earn_fn() if callable(get_earn_fn) else {
            "enabled": True, "chime": True, "notification": True,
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

        earn_sub = tk.Frame(sec2c, bg=BG2)
        earn_sub.pack(fill="x", padx=(24, 12), pady=(0, 4))
        self.cb_earn_chime = tk.Checkbutton(
            earn_sub, text="Play chime", variable=self.v_earn_chime,
            command=self._on_earnings_pref_changed, **cb_kw,
        )
        self.cb_earn_notif = tk.Checkbutton(
            earn_sub, text="Show Windows notification", variable=self.v_earn_notif,
            command=self._on_earnings_pref_changed, **cb_kw,
        )
        self.cb_earn_chime.pack(side="left", padx=(0, 12))
        self.cb_earn_notif.pack(side="left")

    # ---- Tab 3: Live Feed & Keys -------------------------------------------------------------
    def _build_feed_keys_tab(self, cb_kw: dict) -> None:
        tab = self._tab_frames["feed"]

        # Card 1: Live Price Feed
        sec3 = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec3.pack(fill="x", pady=(0, 8))
        label(sec3, "Live Price Feed", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(8, 4)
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

        self.lbl_cadence = label(sec3, "", fg=MUTED, bg=BG2)
        self.lbl_cadence.pack(fill="x", padx=12, pady=(0, 8))

        # Card 2: Finnhub API Keys
        sec_k = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec_k.pack(fill="x", pady=(0, 2))
        hdr_k = tk.Frame(sec_k, bg=BG2)
        hdr_k.pack(fill="x", padx=12, pady=(8, 4))
        label(hdr_k, "Finnhub API Keys", fg=FG, bold=True, bg=BG2).pack(side="left")
        self.lbl_keys_summary = label(hdr_k, "", fg=MUTED, bg=BG2)
        self.lbl_keys_summary.pack(side="right")

        keys_wrap = tk.Frame(sec_k, bg=BG2)
        keys_wrap.pack(fill="x", padx=12, pady=(0, 6))
        self._keys_canvas = tk.Canvas(keys_wrap, bg=BG2, highlightthickness=0, bd=0, height=30)
        self._keys_sb = tk.Scrollbar(keys_wrap, orient="vertical", command=self._keys_canvas.yview)
        self._keys_canvas.configure(yscrollcommand=self._keys_sb.set)
        self.keys_list_frame = tk.Frame(self._keys_canvas, bg=BG2)
        self._keys_win_id = self._keys_canvas.create_window((0, 0), window=self.keys_list_frame, anchor="nw")
        self._keys_canvas.pack(side="left", fill="x", expand=True)
        self.keys_list_frame.bind("<Configure>", lambda _e: self._sync_keys_scrollregion())
        self._keys_canvas.bind("<Configure>", self._on_keys_canvas_configure)

        add_row = tk.Frame(sec_k, bg=BG2)
        add_row.pack(fill="x", padx=12, pady=(2, 4))
        label(add_row, "Add Key(s)", fg=FG, bg=BG2).pack(side="left", padx=(0, 6))
        self.v_new_keys = tk.StringVar(value="")
        self.ent_new_keys = entry(add_row, self.v_new_keys, 28, show="*")
        self.ent_new_keys.pack(side="left", fill="x", expand=True)
        self.ent_new_keys.bind("<Return>", self._on_test_add_keys)
        self.btn_add_keys = button(add_row, "Test & Save", self._on_test_add_keys, bg=ACCENT)
        self.btn_add_keys.pack(side="left", padx=(6, 0))

        tk.Label(
            sec_k,
            text="Combines env var keys and app-saved keys (paste comma-separated keys). Saved keys live only in config.json and are never logged.",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=440,
        ).pack(fill="x", padx=12, pady=(0, 8))

    # ---- Tab 4: Appearance -------------------------------------------------------------------
    def _build_appearance_tab(self, cb_kw: dict, rb_kw: dict) -> None:
        tab = self._tab_frames["appearance"]
        look = dict(getattr(self.ctrl.cfg, "look", None) or {})

        sec_a = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec_a.pack(fill="x", pady=(0, 8))
        label(sec_a, "Desktop HUD Style (Opacity & Text size also apply to Mini Tracker)", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(10, 6)
        )

        try:
            op_pct = int(round(float(look.get("opacity", 0.92)) * 100))
        except (TypeError, ValueError):
            op_pct = 92
        op_pct = max(50, min(100, op_pct))
        self.v_opacity = tk.IntVar(value=op_pct)

        op_row = tk.Frame(sec_a, bg=BG2)
        op_row.pack(fill="x", padx=12, pady=(0, 6))
        label(op_row, "Opacity", fg=FG, bg=BG2).pack(side="left", padx=(0, 8))
        self.scale_opacity = tk.Scale(
            op_row,
            from_=50,
            to=100,
            orient="horizontal",
            variable=self.v_opacity,
            showvalue=False,
            bg=BG2,
            fg=FG,
            troughcolor=BG,
            activebackground=ACCENT,
            highlightthickness=0,
            bd=0,
            length=220,
            command=self._on_opacity_slide,
        )
        self.scale_opacity.pack(side="left", fill="x", expand=True)
        self.scale_opacity.bind("<ButtonRelease-1>", self._on_appearance_commit)
        self.scale_opacity.bind("<KeyRelease>", self._on_appearance_commit)
        self.lbl_opacity_val = label(op_row, f"{op_pct}%", fg=FG, bold=True, bg=BG2)
        self.lbl_opacity_val.pack(side="right", padx=(8, 0))

        bg_mode = str(look.get("background_mode", "panel"))
        if bg_mode not in ("panel", "transparent"):
            bg_mode = "panel"
        self.v_bg_mode = tk.StringVar(value=bg_mode)
        bg_row = tk.Frame(sec_a, bg=BG2)
        bg_row.pack(fill="x", padx=12, pady=(0, 6))
        label(bg_row, "Background", fg=FG, bg=BG2).pack(side="left", padx=(0, 8))
        self.rb_bg_panel = tk.Radiobutton(
            bg_row, text="Dark Panel", variable=self.v_bg_mode, value="panel",
            command=self._on_appearance_commit, **rb_kw,
        )
        self.rb_bg_transparent = tk.Radiobutton(
            bg_row, text="Transparent", variable=self.v_bg_mode, value="transparent",
            command=self._on_appearance_commit, **rb_kw,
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
        sz_row = tk.Frame(sec_a, bg=BG2)
        sz_row.pack(fill="x", padx=12, pady=(0, 8))
        label(sz_row, "Text size", fg=FG, bg=BG2).pack(side="left", padx=(0, 14))
        self.rb_size_9 = tk.Radiobutton(
            sz_row, text="Compact", variable=self.v_font_size, value=9,
            command=self._on_appearance_commit, **rb_kw,
        )
        self.rb_size_11 = tk.Radiobutton(
            sz_row, text="Standard", variable=self.v_font_size, value=11,
            command=self._on_appearance_commit, **rb_kw,
        )
        self.rb_size_13 = tk.Radiobutton(
            sz_row, text="Large", variable=self.v_font_size, value=13,
            command=self._on_appearance_commit, **rb_kw,
        )
        self.rb_size_9.pack(side="left", padx=(0, 10))
        self.rb_size_11.pack(side="left", padx=(0, 10))
        self.rb_size_13.pack(side="left")

        sec_b = tk.Frame(tab, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec_b.pack(fill="x", pady=(0, 2))
        label(sec_b, "Price Display", fg=FG, bold=True, bg=BG2).pack(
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
            if not self.winfo_exists():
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
        try:
            folder = str(self.ctrl.store.dir)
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
        fn = getattr(self.ctrl, "on_look_changed", None)
        if callable(fn):
            try:
                fn({"opacity": round(pct / 100.0, 2)})
            except Exception:
                pass

    def _on_appearance_commit(self, _event=None) -> None:
        pct = max(50, min(100, int(self.v_opacity.get())))
        self.lbl_opacity_val.config(text=f"{pct}%")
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
                self.lbl_status.config(text="Saved", fg=GREEN)
            except Exception as exc:
                look = dict(getattr(self.ctrl.cfg, "look", None) or {})
                try:
                    old_pct = max(50, min(100, int(round(float(look.get("opacity", 0.92)) * 100))))
                except (TypeError, ValueError):
                    old_pct = 92
                self.v_opacity.set(old_pct)
                self.lbl_opacity_val.config(text=f"{old_pct}%")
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
                fn = getattr(self.ctrl, "on_look_changed", None)
                if callable(fn):
                    try:
                        fn(look)
                    except Exception:
                        pass
                self.lbl_status.config(text=str(exc) or "Could not save appearance.", fg=RED)

    def refresh_keys_list(self) -> None:
        if not hasattr(self, "keys_list_frame") or not self.keys_list_frame.winfo_exists():
            return
        for child in list(self.keys_list_frame.winfo_children()):
            child.destroy()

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
            msg = "Running Demo mode with scripted prices." if is_demo else "No Finnhub API keys yet. Paste a key below to start live prices."
            tk.Label(
                self.keys_list_frame, text=msg, bg=BG2, fg=MUTED, font=("Segoe UI", 9), anchor="w"
            ).pack(fill="x", pady=2)
            self._sync_keys_scrollregion()
            if getattr(self, "_ready", False):
                self.update_idletasks()
                self._clamp_to_work_area()
            return

        for item in items:
            row = tk.Frame(self.keys_list_frame, bg=BG, padx=8, pady=4)
            row.pack(fill="x", pady=1)
            label(row, f"Key #{item['num']}", fg=FG, bold=True, bg=BG).pack(side="left", padx=(0, 6))
            tk.Label(row, text=item.get("masked", "••••"), bg=BG, fg=MUTED, font=("Consolas", 9)).pack(side="left", padx=(0, 6))
            src_txt, src_bg = _KEY_SOURCE_BADGES.get(item.get("source", "config.json"), ("Key", "#374151"))
            tk.Label(row, text=f" {src_txt} ", bg=src_bg, fg="#F8FAFC", font=("Segoe UI", 7, "bold"), padx=3).pack(side="left", padx=(0, 8))

            st = item.get("state", "ok")
            if st == "ok":
                st_txt, st_fg = "OK", GREEN
            elif st == "rate_limited":
                st_txt, st_fg = f"429 ({item.get('retry_in_s', 0):.0f}s)", AMBER
            elif st == "rejected":
                st_txt, st_fg = "Invalid", RED
            else:
                st_txt, st_fg = str(st), MUTED
            label(row, st_txt, fg=st_fg, bg=BG).pack(side="left", padx=(0, 8))
            calls = int(item.get("calls", 0) or 0)
            tk.Label(row, text=f"{calls} calls", bg=BG, fg=DIM, font=("Segoe UI", 8)).pack(side="left")

            if item.get("removable") and item.get("config_index") is not None:
                cidx = int(item["config_index"])
                button(row, "Remove", lambda idx=cidx: self._on_remove_key(idx), bg="#7F1D1D").pack(side="right")

        self._sync_keys_scrollregion()
        if getattr(self, "_ready", False):
            self.update_idletasks()
            self._clamp_to_work_area()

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
            if not self.winfo_exists():
                return
            self._adding_keys = False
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
        rm_fn = getattr(self.ctrl, "remove_saved_api_key", None)
        if not callable(rm_fn):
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
                    self.v_chart_provider.set(self._chart_key_to_label.get(old_k, self._chart_key_to_label[DEFAULT_CHART_PROVIDER]))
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

    def _close(self) -> None:
        self._cancel_keys_refresh()
        if getattr(self, "_opacity_dirty", False):
            self._on_appearance_commit()
        if self.winfo_exists():
            self.destroy()


class FirstRunKeyDialog(tk.Toplevel):
    """Plug-and-play setup popup shown when live mode launches with zero Finnhub API keys."""

    def __init__(
        self,
        parent,
        ctrl,
        *,
        place_anchor=None,
        validator: Optional[Callable[[str], tuple[bool, str]]] = None,
    ):
        super().__init__(parent, bg=BG)
        self.ctrl = ctrl
        self._validator = validator
        self._busy = False

        self.title("Welcome — Setup Finnhub API Key")
        self.configure(bg=BG, highlightthickness=1, highlightbackground="#444444")
        self.resizable(False, False)
        set_transient_if_mapped(self, parent)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        body = tk.Frame(self, bg=BG, padx=16, pady=14)
        body.pack(fill="both", expand=True)

        label(body, "Connect Live US Stock Prices", fg=FG, bold=True, bg=BG).pack(anchor="w")
        tk.Label(
            body,
            text="Paste one or more free Finnhub API keys below (comma-separated) to start live quotes & alerts automatically — no terminal setup needed.",
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=420,
        ).pack(fill="x", pady=(4, 8))

        link_btn = tk.Button(
            body,
            text="Get a free API key at finnhub.io ↗",
            command=lambda: open_chart_url("https://finnhub.io/register"),
            bg=BG,
            fg=ACCENT,
            activebackground=BG,
            activeforeground="#93C5FD",
            relief="flat",
            bd=0,
            padx=0,
            font=("Segoe UI", 9, "underline"),
            cursor="hand2",
            anchor="w",
        )
        link_btn.pack(anchor="w", pady=(0, 8))

        self.v_keys = tk.StringVar(value="")
        self.ent_keys = entry(body, self.v_keys, 44, show="*")
        self.ent_keys.pack(fill="x", pady=(0, 8))
        self.ent_keys.bind("<Return>", self._on_save)

        self.lbl_status = label(body, "", fg=MUTED, bg=BG, wraplength=420, justify="left")
        self.lbl_status.pack(fill="x", pady=(0, 10))

        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x")
        self.btn_skip = button(foot, "Skip for now", self._close, bg=BTN)
        self.btn_skip.pack(side="left")
        self.btn_save = button(foot, "Test & Save", self._on_save, bg=ACCENT)
        self.btn_save.pack(side="right")

        place_near_widget(self, place_anchor or parent)
        try:
            self.ent_keys.focus_set()
        except tk.TclError:
            pass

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
            if not self.winfo_exists():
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

    def _close(self) -> None:
        if self.winfo_exists():
            self.destroy()
