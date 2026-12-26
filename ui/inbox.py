"""Unacknowledged Alerts Inbox UI (Item 6.1): Command Bento panel and dialog wrapper."""
from __future__ import annotations

import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Optional

from market_clock import IST
from models import ValidationError
from positions import q2
from ui.common import (
    ACCENT,
    ACCENT_PILL_BG,
    ACCENT_PILL_BORDER,
    AMBER,
    AMBER_PILL_BG,
    AMBER_PILL_BORDER,
    AMBER_SOLID,
    BORDER,
    BORDER_CTRL,
    DIM,
    FG,
    FG_SECONDARY,
    FG_WHITE,
    FONT_B,
    FONT_SM,
    FONT_SM_B,
    FONT_XS_B,
    GREEN,
    GREEN_PILL_BG,
    GREEN_PILL_BORDER,
    MUTED,
    RED,
    RED_PILL_BG,
    RED_PILL_BORDER,
    RED_SOLID,
    SURFACE_CARD,
    SURFACE_CTRL,
    SURFACE_DOCK,
    SURFACE_HOVER,
    SURFACE_SHELL,
    badge_label,
    divider,
    label,
    mono_font,
    pill_button,
    set_transient_if_mapped,
)
from ui.editor import place_near_widget
from ui.icons import get_icon

_PRIO_RAIL = {
    "HIGH": RED_SOLID,
    "MEDIUM": AMBER_SOLID,
    "LOW": ACCENT,
    "CUSTOM": ACCENT,
}

_PRIO_TONE = {
    "HIGH": "high",
    "MEDIUM": "medium",
    "LOW": "low",
    "CUSTOM": "accent",
}


def _strip_back_arrow(text: str) -> str:
    cleaned = str(text or "").lstrip("←").strip()
    return cleaned or "Back"


def _fmt_price(raw) -> str:
    if raw is None or raw == "":
        return "—"
    try:
        d = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except Exception:
        return "—"
    if not d.is_finite() or d <= 0:
        return "—"
    return f"${q2(d):.2f}"


def _fmt_trigger_time(iso_raw: str) -> str:
    if not iso_raw:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_raw).strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%d %b %H:%M IST")
    except ValueError:
        return str(iso_raw)


def _format_price_line(rec: dict) -> str:
    is_off = bool(rec.get("offline"))
    trig_p = _fmt_price(rec.get("trigger_price"))
    peak_p = _fmt_price(rec.get("peak_price"))
    live_p = rec.get("live_price_text", "—")
    parts = [f"Triggered {trig_p}"]
    if is_off and peak_p != "—" and peak_p != trig_p:
        parts.append(f"Peak {peak_p}")
    parts.append(f"Now {live_p}")
    return " · ".join(parts)


class AlertInboxPanel(tk.Frame):
    """Compact, scrollable Command Bento Inbox panel showing unacknowledged live & offline alerts."""

    def __init__(
        self,
        parent,
        ctrl,
        on_edit_rule: Optional[Callable[[str, str], None]] = None,
        on_change: Optional[Callable[[], None]] = None,
        on_open_chart: Optional[Callable[[str], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
        *,
        back_label: str = "← Stocks",
        show_header_back: bool = True,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self.ctrl = ctrl
        self._on_edit_rule = on_edit_rule
        self._on_change = on_change
        self._on_open_chart = on_open_chart or getattr(ctrl, "open_chart", None)
        self._on_close = on_close
        self._show_header_back = bool(show_header_back)
        self.cards: list[dict] = []
        self._price_refresh_job: Optional[str] = None
        self._refresh_target: Optional[Callable[[], None]] = None
        self._last_render_key: Optional[tuple] = None
        self.btn_back: Optional[tk.Button] = None
        self._icon_refs: list[tk.PhotoImage] = []

        self._ico_back = get_icon("arrow_left", tone="secondary", size=12, master=self)
        self._ico_bell = get_icon("bell", tone="amber", size=14, master=self)
        self._ico_ack_green = get_icon("check", tone="green", size=12, master=self)
        self._ico_ack_dim = get_icon("check", tone="dim", size=12, master=self)
        self._ico_ack_card = get_icon("check", tone="secondary", size=12, master=self)
        self._ico_check_empty = get_icon("check", tone="green", size=14, master=self)
        self._ico_rearm = get_icon("rotate_ccw", tone="white", size=12, master=self)
        self._ico_chart = get_icon("external_link", tone="secondary", size=12, master=self)
        self._ico_edit = get_icon("pencil", tone="secondary", size=12, master=self)
        self._icon_refs.extend([
            self._ico_back,
            self._ico_bell,
            self._ico_ack_green,
            self._ico_ack_dim,
            self._ico_ack_card,
            self._ico_check_empty,
            self._ico_rearm,
            self._ico_chart,
            self._ico_edit,
        ])

        # ---- Header Dock ----
        hdr = tk.Frame(self, bg=SURFACE_DOCK, padx=12, pady=9)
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
            bell_lbl = tk.Label(hdr, image=self._ico_bell, bg=SURFACE_DOCK, bd=0)
            bell_lbl._icon_ref = self._ico_bell
            bell_lbl.pack(side="left", padx=(0, 5))
            label(hdr, "Alerts Inbox", fg=FG, bold=True, bg=SURFACE_DOCK, font=FONT_B).pack(side="left")
            self.lbl_summary = badge_label(hdr, "", tone="amber", font=FONT_XS_B, padx=7, pady=2)
            self.lbl_summary.pack(side="left", padx=(8, 0))
            self.btn_ack_all = pill_button(
                hdr,
                "Acknowledge All",
                self._ack_all,
                image=self._ico_ack_green,
                padx=10,
                pady=3,
                font=FONT_SM_B,
            )
            self.btn_ack_all.pack(side="right")
        else:
            bell_lbl = tk.Label(hdr, image=self._ico_bell, bg=SURFACE_DOCK, bd=0)
            bell_lbl._icon_ref = self._ico_bell
            bell_lbl.pack(side="left", padx=(0, 5))
            label(hdr, "Alerts Inbox", fg=FG, bold=True, bg=SURFACE_DOCK, font=FONT_B).pack(side="left")
            self.lbl_summary = badge_label(hdr, "", tone="amber", font=FONT_XS_B, padx=7, pady=2)
            self.lbl_summary.pack(side="left", padx=(8, 0))
            pill_button(hdr, "Close", self._close, padx=10, pady=3, font=FONT_SM_B).pack(side="right")
            self.btn_ack_all = pill_button(
                hdr,
                "Acknowledge All",
                self._ack_all,
                image=self._ico_ack_green,
                padx=10,
                pady=3,
                font=FONT_SM_B,
            )
            self.btn_ack_all.pack(side="right", padx=(0, 8))

        self._ack_all_enabled = True
        self._bind_ack_all_hover()

        divider(self, color=BORDER).pack(fill="x")

        # ---- Inline Error Strip (hidden unless an action fails) ----
        self.lbl_error = tk.Label(
            self,
            text="",
            bg=RED_PILL_BG,
            fg=RED,
            font=FONT_SM,
            anchor="w",
            justify="left",
            padx=12,
            pady=5,
            wraplength=520,
            highlightthickness=1,
            highlightbackground=RED_PILL_BORDER,
            highlightcolor=RED_PILL_BORDER,
        )

        # ---- Scrollable Body ----
        self.wrap = tk.Frame(self, bg=SURFACE_SHELL)
        self.wrap.pack(fill="both", expand=True, padx=12, pady=10)
        self.canvas = tk.Canvas(self.wrap, bg=SURFACE_SHELL, highlightthickness=0, bd=0, width=540, height=300)
        self.sb = tk.Scrollbar(
            self.wrap,
            orient="vertical",
            command=self.canvas.yview,
            bg=SURFACE_CTRL,
            troughcolor=SURFACE_SHELL,
            activebackground=SURFACE_HOVER,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.inner = tk.Frame(self.canvas, bg=SURFACE_SHELL)
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner.bind("<Configure>", lambda _e: self._sync_scrollregion())
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Destroy>", self._on_destroy, add="+")

        self.refresh()

    def _bind_ack_all_hover(self) -> None:
        btn = self.btn_ack_all

        def _enter(_e=None):
            if self._ack_all_enabled:
                try:
                    btn.config(bg="#17382A", fg=FG_WHITE)
                except tk.TclError:
                    pass

        def _leave(_e=None):
            self._apply_ack_all_style(self._ack_all_enabled)

        btn.bind("<Enter>", _enter)
        btn.bind("<Leave>", _leave)

    def _apply_ack_all_style(self, enabled: bool) -> None:
        self._ack_all_enabled = bool(enabled)
        try:
            if enabled:
                self.btn_ack_all.config(
                    state="normal",
                    bg=GREEN_PILL_BG,
                    fg=GREEN,
                    activebackground="#17382A",
                    activeforeground=FG_WHITE,
                    highlightbackground=GREEN_PILL_BORDER,
                    highlightcolor=GREEN_PILL_BORDER,
                    image=self._ico_ack_green,
                )
                self.btn_ack_all._icon_ref = self._ico_ack_green
            else:
                self.btn_ack_all.config(
                    state="disabled",
                    bg=SURFACE_CTRL,
                    fg=DIM,
                    disabledforeground=DIM,
                    highlightbackground=BORDER_CTRL,
                    highlightcolor=BORDER_CTRL,
                    image=self._ico_ack_dim,
                )
                self.btn_ack_all._icon_ref = self._ico_ack_dim
        except tk.TclError:
            pass

    def _on_destroy(self, e) -> None:
        if e.widget is self:
            self.cleanup()

    def preferred_size(self) -> tuple[int, int]:
        """Return preferred (width, height) for embedding inside WidgetView."""
        try:
            self.inner.update_idletasks()
            req_h = int(self.inner.winfo_reqheight())
        except tk.TclError:
            req_h = 260
        body_h = min(max(req_h, 140), 420)
        return (564, body_h + 72)

    def _on_canvas_configure(self, e) -> None:
        self.canvas.itemconfigure(self._win_id, width=max(320, e.width))
        self._sync_scrollregion()
        self._update_card_wraplengths(cw=e.width)

    def _update_card_wraplengths(self, cw: Optional[int] = None) -> None:
        if cw is None:
            try:
                cw = self.canvas.winfo_width()
                if cw <= 1:
                    cw = int(self.canvas.cget("width"))
            except Exception:
                cw = 540
        wrap = max(240, int(cw) - 44)
        title_wrap = max(140, int(cw) - 210)
        err_lbl = getattr(self, "lbl_error", None)
        if err_lbl is not None:
            try:
                err_wrap = max(220, int(cw) - 24)
                if err_lbl.winfo_exists() and int(float(err_lbl.cget("wraplength"))) != err_wrap:
                    err_lbl.config(wraplength=err_wrap)
            except tk.TclError:
                pass
        for card_info in self.cards:
            for key, target_w in (("cond_lbl", wrap), ("price_lbl", wrap), ("title_lbl", title_wrap)):
                lbl = card_info.get(key)
                if lbl is not None:
                    try:
                        if lbl.winfo_exists() and int(float(lbl.cget("wraplength"))) != target_w:
                            lbl.config(wraplength=target_w)
                    except tk.TclError:
                        pass

    def _sync_scrollregion(self) -> None:
        if not self.winfo_exists():
            return
        try:
            self.inner.update_idletasks()
            cw = max(320, self.canvas.winfo_width() or 540)
            ch = max(1, self.canvas.winfo_height() or 300)
            req_h = max(0, self.inner.winfo_reqheight())
            self.canvas.configure(scrollregion=(0, 0, cw, max(req_h, ch)))
            if req_h <= ch:
                if self.sb.winfo_manager():
                    self.sb.pack_forget()
                self.canvas.yview_moveto(0)
            else:
                if not self.sb.winfo_manager():
                    self.sb.pack(side="right", fill="y")
            self._update_card_wraplengths()
        except tk.TclError:
            pass

    def _on_wheel(self, e) -> str:
        if not getattr(e, "delta", 0):
            return "break"
        try:
            if not self.winfo_exists():
                return "break"
            if self.inner.winfo_reqheight() <= max(1, self.canvas.winfo_height()):
                return "break"
            steps = int(-e.delta / 120) or (-1 if e.delta > 0 else 1)
            self.canvas.yview_scroll(steps, "units")
        except tk.TclError:
            pass
        return "break"

    def on_mousewheel(self, e) -> str:
        return self._on_wheel(e)

    def cleanup(self) -> None:
        if getattr(self, "_price_refresh_job", None) is not None:
            try:
                self.after_cancel(self._price_refresh_job)
            except tk.TclError:
                pass
            self._price_refresh_job = None

    def _close(self) -> None:
        self.cleanup()
        if callable(self._on_close):
            self._on_close()
            return
        try:
            if self.winfo_exists():
                self.destroy()
        except tk.TclError:
            pass

    def schedule_refresh_prices(self) -> None:
        if getattr(self, "_price_refresh_job", None) is not None or not self.winfo_exists():
            return
        try:
            self._price_refresh_job = self.after(0, self._run_scheduled_refresh_prices)
        except tk.TclError:
            self._price_refresh_job = None

    def _run_scheduled_refresh_prices(self) -> None:
        self._price_refresh_job = None
        self.refresh_prices()

    def _notify_parent(self) -> None:
        if callable(self._on_change):
            try:
                self._on_change()
            except Exception:
                pass

    def _do_refresh(self) -> None:
        if callable(self._refresh_target):
            self._refresh_target()
        else:
            self.refresh()

    def _show_error(self, message: str) -> None:
        if not self.winfo_exists():
            return
        try:
            self.lbl_error.config(text=message)
            if not self.lbl_error.winfo_manager():
                self.lbl_error.pack(fill="x", before=self.wrap)
        except tk.TclError:
            pass

    def _clear_error(self) -> None:
        if not self.winfo_exists():
            return
        try:
            self.lbl_error.config(text="")
            if self.lbl_error.winfo_manager():
                self.lbl_error.pack_forget()
        except tk.TclError:
            pass

    def _ack_one(self, event_id: str) -> None:
        if self.ctrl.acknowledge_alert(event_id):
            self._clear_error()
            self._last_render_key = None
            self._do_refresh()
            self._notify_parent()

    def _ack_all(self) -> None:
        if self.ctrl.acknowledge_all_alerts("all"):
            self._clear_error()
            self._last_render_key = None
            self._do_refresh()
            self._notify_parent()

    def _rearm(self, symbol: str, alert_id: str) -> None:
        try:
            self.ctrl.rearm_alert(symbol, alert_id)
        except (ValidationError, ValueError, OSError) as exc:
            self._show_error(str(exc) or "Could not re-arm alert.")
            return
        self._clear_error()
        self._last_render_key = None
        self._do_refresh()
        self._notify_parent()

    def _edit_rule(self, symbol: str, alert_id: str) -> None:
        if callable(self._on_edit_rule):
            self._on_edit_rule(symbol, alert_id)

    def _open_chart(self, symbol: str) -> None:
        if callable(self._on_open_chart):
            self._on_open_chart(symbol)

    def refresh_prices(self) -> None:
        """Update 'Now $...' price labels in-place without rebuilding cards or resetting scroll."""
        if not self.winfo_exists() or not self.cards:
            return
        records = self.ctrl.unacked_alerts("all")
        cur_ids = [c.get("event_id") for c in self.cards]
        new_ids = [r.get("event_id") for r in records]
        if cur_ids != new_ids:
            self._last_render_key = None
            self._do_refresh()
            return
        by_id = {r.get("event_id"): r for r in records if r.get("event_id")}
        for card_info in self.cards:
            eid = card_info.get("event_id")
            old_rec = card_info.get("rec") or {}
            rec = by_id.get(eid)
            if rec is None:
                continue
            if (
                rec.get("alert_status") != old_rec.get("alert_status")
                or bool(rec.get("can_rearm")) != bool(old_rec.get("can_rearm"))
                or bool(rec.get("rule_exists")) != bool(old_rec.get("rule_exists"))
            ):
                self._last_render_key = None
                self._do_refresh()
                return
            card_info["rec"] = rec
            lbl = card_info.get("price_lbl")
            if lbl is not None:
                try:
                    if lbl.winfo_exists():
                        lbl.config(text=_format_price_line(rec))
                except tk.TclError:
                    pass

    def refresh(self) -> None:
        if not self.winfo_exists():
            return
        try:
            prev_y0 = float(self.canvas.yview()[0])
        except (tk.TclError, ValueError, TypeError):
            prev_y0 = 0.0
        records = self.ctrl.unacked_alerts("all")
        total = len(records)

        if total > 0:
            self.lbl_summary.config(
                text=f"{total} unread",
                fg=AMBER,
                bg=AMBER_PILL_BG,
                highlightbackground=AMBER_PILL_BORDER,
                highlightcolor=AMBER_PILL_BORDER,
            )
            self._apply_ack_all_style(True)
        else:
            self.lbl_summary.config(
                text="All caught up",
                fg=GREEN,
                bg=GREEN_PILL_BG,
                highlightbackground=GREEN_PILL_BORDER,
                highlightcolor=GREEN_PILL_BORDER,
            )
            self._apply_ack_all_style(False)

        render_key = tuple(
            (
                r.get("event_id"),
                r.get("alert_status"),
                bool(r.get("can_rearm")),
                bool(r.get("rule_exists")),
                bool(r.get("offline")),
                r.get("priority"),
                r.get("condition") or r.get("operator"),
                str(r.get("trigger_price")),
                str(r.get("peak_price")),
                r.get("name"),
                r.get("session"),
            )
            for r in records
        )
        if (
            self._last_render_key == render_key
            and self.inner.winfo_children()
            and (not records or len(self.cards) == len(records))
        ):
            by_id = {r.get("event_id"): r for r in records if r.get("event_id")}
            for card_info in self.cards:
                rec = by_id.get(card_info.get("event_id"))
                if rec is None:
                    continue
                card_info["rec"] = rec
                lbl = card_info.get("price_lbl")
                if lbl is not None:
                    try:
                        if lbl.winfo_exists():
                            lbl.config(text=_format_price_line(rec))
                    except tk.TclError:
                        pass
            return
        self._last_render_key = render_key

        for child in list(self.inner.winfo_children()):
            child.destroy()
        self.cards.clear()

        if not records:
            empty = tk.Frame(
                self.inner,
                bg=SURFACE_CARD,
                highlightbackground=BORDER,
                highlightthickness=1,
            )
            empty.pack(fill="x", padx=2, pady=12)
            erow = tk.Frame(empty, bg=SURFACE_CARD)
            erow.pack(anchor="w", padx=16, pady=(16, 4))
            chk_lbl = tk.Label(erow, image=self._ico_check_empty, bg=SURFACE_CARD, bd=0)
            chk_lbl._icon_ref = self._ico_check_empty
            chk_lbl.pack(side="left", padx=(0, 7))
            label(
                erow,
                "All caught up — no unacknowledged alerts.",
                fg=GREEN,
                bold=True,
                bg=SURFACE_CARD,
                font=FONT_B,
            ).pack(side="left")
            label(
                empty,
                "Missed live pop-ups and offline laptop-closed alerts appear here.",
                fg=MUTED,
                bg=SURFACE_CARD,
                font=FONT_SM,
                wraplength=490,
                justify="left",
            ).pack(anchor="w", padx=16, pady=(0, 16))
            self._sync_scrollregion()
            return

        for rec in records:
            self._build_card(rec)
        self._sync_scrollregion()
        if prev_y0 > 0.0 and self.sb.winfo_manager():
            try:
                self.canvas.yview_moveto(prev_y0)
            except tk.TclError:
                pass

    def _build_card(self, rec: dict) -> None:
        prio = str(rec.get("priority", "MEDIUM") or "MEDIUM").upper()
        is_off = bool(rec.get("offline"))
        sym = rec.get("symbol", "")
        aid = rec.get("alert_id", "")
        eid = rec.get("event_id", "")

        card = tk.Frame(
            self.inner,
            bg=SURFACE_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        card.pack(fill="x", padx=2, pady=4)

        # 4px semantic left rail (RED_SOLID HIGH, AMBER_SOLID MEDIUM, ACCENT CUSTOM/LOW)
        rail_col = _PRIO_RAIL.get(prio, ACCENT)
        tk.Frame(card, bg=rail_col, width=4, bd=0, highlightthickness=0).pack(side="left", fill="y")

        body = tk.Frame(card, bg=SURFACE_CARD)
        body.pack(side="left", fill="both", expand=True)

        head = tk.Frame(body, bg=SURFACE_CARD)
        head.pack(fill="x", padx=11, pady=(9, 4))

        badge_label(
            head,
            prio,
            tone=_PRIO_TONE.get(prio, "accent"),
            font=FONT_XS_B,
            padx=6,
            pady=1,
        ).pack(side="left")

        title = sym if not rec.get("name") else f"{sym} · {rec['name']}"
        sess = f" · {rec['session']}" if rec.get("session") else ""
        t_lbl = _fmt_trigger_time(rec.get("trigger_time", "")) + sess
        tk.Label(
            head,
            text=t_lbl,
            bg=SURFACE_CARD,
            fg=MUTED,
            font=mono_font(8, master=self),
        ).pack(side="right", padx=(8, 0))

        if is_off:
            badge_label(
                head,
                "Offline",
                tone="accent",
                bg=ACCENT_PILL_BG,
                border=ACCENT_PILL_BORDER,
                font=FONT_XS_B,
                padx=6,
                pady=1,
            ).pack(side="right", padx=(6, 0))

        title_lbl = label(head, title, fg=FG, bold=True, bg=SURFACE_CARD, font=FONT_B, wraplength=320, justify="left")
        title_lbl.pack(side="left", fill="x", expand=True, padx=(8, 6))

        cond = rec.get("condition") or rec.get("operator") or ""
        status_txt = rec.get("alert_status", "")
        cond_line = f"{cond}   [{status_txt}]" if status_txt and status_txt != "Active" else cond
        cond_lbl = label(
            body,
            cond_line,
            fg=FG_SECONDARY,
            bg=SURFACE_CARD,
            font=FONT_SM,
            wraplength=490,
            justify="left",
        )
        cond_lbl.pack(fill="x", padx=11, pady=(0, 4))

        prow = tk.Frame(body, bg=SURFACE_CARD)
        prow.pack(fill="x", padx=11, pady=(0, 6))
        price_lbl = label(
            prow,
            _format_price_line(rec),
            fg=MUTED,
            bg=SURFACE_CARD,
            font=mono_font(9, master=self),
            wraplength=490,
            justify="left",
        )
        price_lbl.pack(side="left", fill="x", expand=True)

        foot = tk.Frame(body, bg=SURFACE_CARD)
        foot.pack(fill="x", padx=11, pady=(0, 9))

        btns: dict[str, tk.Button] = {}
        b_ack = pill_button(
            foot,
            "Ack",
            lambda e=eid: self._ack_one(e),
            image=self._ico_ack_card,
            padx=9,
            pady=3,
            font=FONT_SM_B,
        )
        b_ack.pack(side="right")
        btns["ack"] = b_ack

        if rec.get("rule_exists") and callable(self._on_edit_rule):
            b_edit = pill_button(
                foot,
                "Edit",
                lambda s=sym, a=aid: self._edit_rule(s, a),
                image=self._ico_edit,
                padx=9,
                pady=3,
                font=FONT_SM_B,
            )
            b_edit.pack(side="right", padx=(0, 6))
            btns["edit"] = b_edit

        if rec.get("can_rearm"):
            b_rearm = pill_button(
                foot,
                "Re-arm",
                lambda s=sym, a=aid: self._rearm(s, a),
                primary=True,
                image=self._ico_rearm,
                padx=9,
                pady=3,
                font=FONT_SM_B,
            )
            b_rearm.pack(side="right", padx=(0, 6))
            btns["rearm"] = b_rearm

        if sym and callable(self._on_open_chart):
            b_chart = pill_button(
                foot,
                "Chart",
                lambda s=sym: self._open_chart(s),
                image=self._ico_chart,
                padx=9,
                pady=3,
                font=FONT_SM_B,
            )
            b_chart.pack(side="right", padx=(0, 6))
            btns["chart"] = b_chart

        self.cards.append({
            "event_id": eid,
            "frame": card,
            "title_lbl": title_lbl,
            "cond_lbl": cond_lbl,
            "price_lbl": price_lbl,
            "buttons": btns,
            "rec": rec,
        })


class AlertInboxDialog(tk.Toplevel):
    """Thin Toplevel wrapper around AlertInboxPanel for backwards compatibility."""

    def __init__(
        self,
        parent,
        ctrl,
        on_edit_rule: Optional[Callable[[str, str], None]] = None,
        on_change: Optional[Callable[[], None]] = None,
        place_anchor=None,
        on_open_chart: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(parent, bg=SURFACE_SHELL)
        self._closing = False
        self.title("Alerts Inbox — Unacknowledged")
        self.configure(bg=SURFACE_SHELL)
        set_transient_if_mapped(self, parent)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        self.panel = AlertInboxPanel(
            self,
            ctrl,
            on_edit_rule=on_edit_rule,
            on_change=on_change,
            on_open_chart=on_open_chart,
            on_close=self._close,
            show_header_back=False,
        )
        self.panel._refresh_target = lambda: self.refresh()
        self.panel.pack(fill="both", expand=True)
        self.bind("<MouseWheel>", self.panel._on_wheel)
        self.bind("<Destroy>", self._on_destroy, add="+")

        place_near_widget(self, place_anchor or parent)
        try:
            self.focus_force()
        except tk.TclError:
            pass

    def _on_destroy(self, e) -> None:
        if e.widget is self:
            panel = self.__dict__.get("panel")
            if panel is not None:
                panel.cleanup()

    def __getattr__(self, name: str):
        panel = self.__dict__.get("panel")
        if panel is not None:
            return getattr(panel, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def cards(self):
        return self.panel.cards

    @property
    def lbl_summary(self):
        return self.panel.lbl_summary

    @property
    def lbl_error(self):
        return self.panel.lbl_error

    @property
    def btn_ack_all(self):
        return self.panel.btn_ack_all

    @property
    def canvas(self):
        return self.panel.canvas

    @property
    def sb(self):
        return self.panel.sb

    @property
    def inner(self):
        return self.panel.inner

    @property
    def _price_refresh_job(self):
        return self.panel._price_refresh_job

    def refresh(self) -> None:
        self.panel.refresh()

    def refresh_prices(self) -> None:
        self.panel.refresh_prices()

    def schedule_refresh_prices(self) -> None:
        self.panel.schedule_refresh_prices()

    def _ack_one(self, event_id: str) -> None:
        self.panel._ack_one(event_id)

    def _ack_all(self) -> None:
        self.panel._ack_all()

    def _rearm(self, symbol: str, alert_id: str) -> None:
        self.panel._rearm(symbol, alert_id)

    def _edit_rule(self, symbol: str, alert_id: str) -> None:
        self.panel._edit_rule(symbol, alert_id)

    def _open_chart(self, symbol: str) -> None:
        self.panel._open_chart(symbol)

    def _on_wheel(self, e) -> str:
        return self.panel._on_wheel(e)

    def on_mousewheel(self, e) -> str:
        return self.panel.on_mousewheel(e)

    def cleanup(self) -> None:
        panel = self.__dict__.get("panel")
        if panel is not None:
            panel._refresh_target = None
            panel.cleanup()

    def _close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.cleanup()
        try:
            if self.winfo_exists():
                self.destroy()
        except tk.TclError:
            pass
