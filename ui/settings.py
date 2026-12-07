"""Unified Settings dialog: Windows startup/launch shortcuts and Market Session Alerts."""
from __future__ import annotations

import tkinter as tk

from charts import CHART_PROVIDERS, CHART_PROVIDER_ORDER, DEFAULT_CHART_PROVIDER
from ui.common import BG, BG2, BTN, DIM, FG, FONT, GREEN, MUTED, RED, button, entry, label, menu
from ui.editor import place_near_widget


class SettingsDialog(tk.Toplevel):
    """Settings modal for Windows launch shortcuts and optional live Market Session Alerts."""

    def __init__(self, parent, ctrl, *, place_anchor=None, shortcut_ops=None):
        super().__init__(parent, bg=BG)
        self.ctrl = ctrl
        if shortcut_ops is None:
            from tools import startup_shortcut as _sc
            shortcut_ops = _sc
        self._ops = shortcut_ops

        self.title("Settings — Stock Alert Widget")
        self.configure(bg=BG)
        self.resizable(False, False)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=14, pady=(12, 8))
        label(top, "⚙ Settings", fg=FG, bold=True, bg=BG).pack(side="left")

        hotkey_lbl = getattr(self._ops, "LAUNCH_HOTKEY", "Ctrl+Alt+S")

        # ---- Section 1: Startup & Launch (Windows) ----
        sec1 = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec1.pack(fill="x", padx=14, pady=(0, 10))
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
            wraplength=420,
        ).pack(fill="x", padx=12, pady=(0, 10))

        # ---- Section 2: Market Session Alerts ----
        sec2 = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec2.pack(fill="x", padx=14, pady=(0, 10))
        label(sec2, "Market Session Alerts", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(10, 4)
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
        self.cb_sess_enabled.pack(fill="x", padx=10, pady=(2, 4))

        sub = tk.Frame(sec2, bg=BG2)
        sub.pack(fill="x", padx=(24, 12), pady=(0, 4))

        rb_kw = dict(
            bg=BG2,
            fg=FG,
            selectcolor=BG,
            activebackground=BG2,
            activeforeground=FG,
            disabledforeground=DIM,
            font=FONT,
            anchor="w",
        )
        self.rb_rh = tk.Radiobutton(
            sub,
            text="Regular Hours only (RH Open & Close)",
            variable=self.v_scope,
            value="rh",
            command=self._on_session_pref_changed,
            **rb_kw,
        )
        self.rb_rh.pack(fill="x", pady=1)

        self.rb_all = tk.Radiobutton(
            sub,
            text="All sessions (PH, RH, AH & Market Closed)",
            variable=self.v_scope,
            value="all",
            command=self._on_session_pref_changed,
            **rb_kw,
        )
        self.rb_all.pack(fill="x", pady=(1, 6))

        self.cb_chime = tk.Checkbutton(
            sub,
            text="Play chime",
            variable=self.v_chime,
            command=self._on_session_pref_changed,
            **cb_kw,
        )
        self.cb_chime.pack(fill="x", pady=1)

        self.cb_notif = tk.Checkbutton(
            sub,
            text="Show Windows notification",
            variable=self.v_notif,
            command=self._on_session_pref_changed,
            **cb_kw,
        )
        self.cb_notif.pack(fill="x", pady=1)

        tk.Label(
            sec2,
            text="Live alerts only — respects Mute & Quiet Hours, never clogs Alerts Inbox.",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=420,
        ).pack(fill="x", padx=12, pady=(4, 10))

        # ---- Section 2b: Approaching Alert Notifications ----
        sec2b = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec2b.pack(fill="x", padx=14, pady=(0, 10))
        label(sec2b, "Approaching Alert Notifications", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(10, 4)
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
        self.cb_prox_enabled.pack(fill="x", padx=10, pady=(2, 4))

        prox_sub = tk.Frame(sec2b, bg=BG2)
        prox_sub.pack(fill="x", padx=(24, 12), pady=(0, 4))

        thresh_row = tk.Frame(prox_sub, bg=BG2)
        thresh_row.pack(fill="x", pady=(0, 3))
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

        tk.Label(
            sec2b,
            text="Fires once per approach (resets past 2x band) — respects Mute & Quiet Hours, never clogs Inbox.",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=420,
        ).pack(fill="x", padx=12, pady=(2, 10))

        # ---- Section 3: Live Price Feed ----
        sec3 = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec3.pack(fill="x", padx=14, pady=(0, 10))
        label(sec3, "Live Price Feed", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(10, 4)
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
        self.cb_ws.pack(fill="x", padx=10, pady=(2, 2))

        tf_fn = getattr(self.ctrl, "get_tick_flash_enabled", None)
        tf_on = bool(tf_fn()) if callable(tf_fn) else True
        self.v_tick_flash = tk.BooleanVar(value=tf_on)
        self.cb_tick_flash = tk.Checkbutton(
            sec3,
            text="Flash price briefly on live ticks (green / red)",
            variable=self.v_tick_flash,
            command=self._on_toggle_tick_flash,
            **cb_kw,
        )
        self.cb_tick_flash.pack(fill="x", padx=10, pady=(0, 4))
        tk.Label(
            sec3,
            text="Streams live RH trades on 1 key (up to 50 stocks); falls back to adaptive REST automatically and uses Yahoo/REST for PH & AH.",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=420,
        ).pack(fill="x", padx=12, pady=(0, 10))

        # ---- Section 4: Chart Provider ----
        sec4 = tk.Frame(self, bg=BG2, highlightthickness=1, highlightbackground="#383838")
        sec4.pack(fill="x", padx=14, pady=(0, 10))
        label(sec4, "Chart Provider", fg=FG, bold=True, bg=BG2).pack(
            anchor="w", padx=12, pady=(10, 4)
        )

        get_chart_fn = getattr(self.ctrl, "get_chart_settings", None)
        chart_prefs = get_chart_fn() if callable(get_chart_fn) else {"provider": DEFAULT_CHART_PROVIDER, "custom_url": ""}
        cur_prov = str((chart_prefs or {}).get("provider", DEFAULT_CHART_PROVIDER)).lower()
        if cur_prov not in CHART_PROVIDERS:
            cur_prov = DEFAULT_CHART_PROVIDER

        self._chart_label_to_key = {
            CHART_PROVIDERS[k][0]: k for k in CHART_PROVIDER_ORDER
        }
        self._chart_key_to_label = {v: k for k, v in self._chart_label_to_key.items()}
        chart_labels = [CHART_PROVIDERS[k][0] for k in CHART_PROVIDER_ORDER]

        self.v_chart_provider = tk.StringVar(value=self._chart_key_to_label[cur_prov])
        self.v_chart_custom = tk.StringVar(value=str((chart_prefs or {}).get("custom_url") or ""))

        row1 = tk.Frame(sec4, bg=BG2)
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

        row2 = tk.Frame(sec4, bg=BG2)
        row2.pack(fill="x", padx=12, pady=(2, 4))
        label(row2, "Custom URL", fg=MUTED, bg=BG2).pack(side="left", padx=(0, 8))
        self.ent_chart_custom = entry(row2, self.v_chart_custom, 30)
        self.ent_chart_custom.pack(side="left", fill="x", expand=True)
        self.ent_chart_custom.bind("<Return>", self._on_save_custom_chart)
        self.btn_save_custom = button(row2, "Save", self._on_save_custom_chart, bg=BTN)
        self.btn_save_custom.pack(side="left", padx=(6, 0))

        tk.Label(
            sec4,
            text="Use {SYMBOL} as placeholder, e.g. https://stockanalysis.com/stocks/{SYMBOL}/",
            bg=BG2,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=420,
        ).pack(fill="x", padx=12, pady=(0, 10))

        # ---- Footer ----
        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=14, pady=(0, 12))
        self.lbl_status = label(foot, "", fg=GREEN, bg=BG)
        self.lbl_status.pack(side="left")
        self.btn_close = button(foot, "Close", self._close, bg=BTN)
        self.btn_close.pack(side="right")

        self._sync_session_controls()
        self._sync_proximity_controls()
        self._sync_chart_controls()
        place_near_widget(self, place_anchor or parent)
        try:
            self.focus_force()
        except tk.TclError:
            pass

    def _sync_session_controls(self) -> None:
        st = "normal" if self.v_sess_enabled.get() else "disabled"
        for w in (self.rb_rh, self.rb_all, self.cb_chime, self.cb_notif):
            w.config(state=st)

    def _sync_proximity_controls(self) -> None:
        st = "normal" if self.v_prox_enabled.get() else "disabled"
        for w in (self.rb_prox_1, self.rb_prox_2, self.rb_prox_3, self.cb_prox_chime, self.cb_prox_notif):
            w.config(state=st)

    def _on_proximity_pref_changed(self) -> None:
        self._sync_proximity_controls()
        fn = getattr(self.ctrl, "set_proximity_alert_settings", None)
        if callable(fn):
            fn(
                enabled=bool(self.v_prox_enabled.get()),
                threshold_pct=int(self.v_prox_thresh.get()),
                chime=bool(self.v_prox_chime.get()),
                notification=bool(self.v_prox_notif.get()),
            )
        self.lbl_status.config(text="Saved", fg=GREEN)

    def _on_toggle_startup(self) -> None:
        want = bool(self.v_startup.get())
        try:
            if want:
                self._ops.create_startup_shortcut()
            else:
                self._ops.remove()
            mark_fn = getattr(self.ctrl, "mark_shortcuts_bootstrapped", None)
            if callable(mark_fn):
                mark_fn()
            self.lbl_status.config(text="Saved", fg=GREEN)
        except Exception as exc:
            self.v_startup.set(not want)
            self.lbl_status.config(text=str(exc) or "Could not update startup shortcut.", fg=RED)

    def _on_toggle_hotkey(self) -> None:
        want = bool(self.v_hotkey.get())
        try:
            if want:
                hotkey = getattr(self._ops, "LAUNCH_HOTKEY", "Ctrl+Alt+S")
                self._ops.create_launch_shortcut(hotkey=hotkey)
            else:
                self._ops.remove_launch_shortcut()
            mark_fn = getattr(self.ctrl, "mark_shortcuts_bootstrapped", None)
            if callable(mark_fn):
                mark_fn()
            self.lbl_status.config(text="Saved", fg=GREEN)
        except Exception as exc:
            self.v_hotkey.set(not want)
            self.lbl_status.config(text=str(exc) or "Could not update launch shortcut.", fg=RED)

    def _on_session_pref_changed(self) -> None:
        self._sync_session_controls()
        self.ctrl.set_session_alert_settings(
            enabled=bool(self.v_sess_enabled.get()),
            scope=self.v_scope.get(),
            chime=bool(self.v_chime.get()),
            notification=bool(self.v_notif.get()),
        )
        self.lbl_status.config(text="Saved", fg=GREEN)

    def _on_toggle_ws(self) -> None:
        fn = getattr(self.ctrl, "set_ws_streaming_enabled", None)
        if callable(fn):
            fn(bool(self.v_ws.get()))
        self.lbl_status.config(text="Saved", fg=GREEN)

    def _on_toggle_tick_flash(self) -> None:
        fn = getattr(self.ctrl, "set_tick_flash_enabled", None)
        if callable(fn):
            fn(bool(self.v_tick_flash.get()))
        self.lbl_status.config(text="Saved", fg=GREEN)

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
                self.lbl_status.config(text=str(exc), fg=RED)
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
        if self.winfo_exists():
            self.destroy()
