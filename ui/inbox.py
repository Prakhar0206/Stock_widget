"""Unacknowledged Alerts Inbox UI (Item 6.1): clean dark-card panel and dialog wrapper."""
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
    AMBER,
    BG,
    BG2,
    BTN,
    DIM,
    FG,
    FONT,
    GREEN,
    MUTED,
    PRIO_COLORS,
    RED,
    button,
    label,
    set_transient_if_mapped,
)
from ui.editor import place_near_widget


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
    """Compact, scrollable dark-themed Inbox panel showing unacknowledged live & offline alerts."""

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
        super().__init__(parent, bg=BG)
        self.ctrl = ctrl
        self._on_edit_rule = on_edit_rule
        self._on_change = on_change
        self._on_open_chart = on_open_chart or getattr(ctrl, "open_chart", None)
        self._on_close = on_close
        self._show_header_back = bool(show_header_back)
        self.cards: list[dict] = []
        self._price_refresh_job: Optional[str] = None
        self._refresh_target: Optional[Callable[[], None]] = None
        self.btn_back: Optional[tk.Button] = None

        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=12, pady=(12, 8))
        if self._show_header_back:
            self.btn_back = button(top, back_label, self._close, bg=BTN)
            self.btn_back.pack(side="left", padx=(0, 8))
            label(top, "🔔 Alerts Inbox", fg=FG, bold=True, bg=BG).pack(side="left")
            self.lbl_summary = label(top, "", fg=MUTED, bg=BG)
            self.lbl_summary.pack(side="left", padx=(10, 0))
            self.btn_ack_all = button(top, "✓ Acknowledge All", self._ack_all, bg="#166534")
            self.btn_ack_all.pack(side="right")
        else:
            label(top, "🔔 Alerts Inbox", fg=FG, bold=True, bg=BG).pack(side="left")
            self.lbl_summary = label(top, "", fg=MUTED, bg=BG)
            self.lbl_summary.pack(side="left", padx=(10, 0))
            button(top, "Close", self._close, bg=BTN).pack(side="right")
            self.btn_ack_all = button(top, "✓ Acknowledge All", self._ack_all, bg="#166534")
            self.btn_ack_all.pack(side="right", padx=(0, 8))

        self.wrap = tk.Frame(self, bg=BG)
        self.wrap.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.canvas = tk.Canvas(self.wrap, bg=BG, highlightthickness=0, bd=0, width=540, height=300)
        self.sb = tk.Scrollbar(self.wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner.bind("<Configure>", lambda _e: self._sync_scrollregion())
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Destroy>", self._on_destroy, add="+")

        self.refresh()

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
        wrap = max(240, int(cw) - 36)
        for card_info in self.cards:
            lbl = card_info.get("cond_lbl")
            if lbl is not None:
                try:
                    if lbl.winfo_exists() and int(float(lbl.cget("wraplength"))) != wrap:
                        lbl.config(wraplength=wrap)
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

    def _ack_one(self, event_id: str) -> None:
        if self.ctrl.acknowledge_alert(event_id):
            self._do_refresh()
            self._notify_parent()

    def _ack_all(self) -> None:
        if self.ctrl.acknowledge_all_alerts("all"):
            self._do_refresh()
            self._notify_parent()

    def _rearm(self, symbol: str, alert_id: str) -> None:
        try:
            self.ctrl.rearm_alert(symbol, alert_id)
        except (ValidationError, ValueError, OSError) as exc:
            if self.winfo_exists():
                self.lbl_summary.config(text=str(exc) or "Could not re-arm alert.", fg=RED)
            return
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

        self.lbl_summary.config(
            text=f"{total} unacknowledged" if total > 0 else "All caught up",
            fg=AMBER if total > 0 else GREEN,
        )
        if total > 0:
            self.btn_ack_all.config(state="normal", bg="#166534", fg=FG)
        else:
            self.btn_ack_all.config(state="disabled", bg=BG2, fg=DIM)

        for child in list(self.inner.winfo_children()):
            child.destroy()
        self.cards.clear()

        if not records:
            empty = tk.Frame(self.inner, bg=BG2, highlightbackground="#383838", highlightthickness=1)
            empty.pack(fill="x", padx=2, pady=8)
            label(
                empty,
                "✓ All caught up — no unacknowledged alerts.",
                fg=GREEN,
                bold=True,
                bg=BG2,
            ).pack(anchor="w", padx=14, pady=(12, 4))
            label(
                empty,
                "Missed live pop-ups and offline laptop-closed alerts appear here.",
                fg=MUTED,
                bg=BG2,
                wraplength=490,
                justify="left",
            ).pack(anchor="w", padx=14, pady=(0, 12))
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
        prio = rec.get("priority", "MEDIUM")
        is_off = bool(rec.get("offline"))
        sym = rec.get("symbol", "")
        aid = rec.get("alert_id", "")
        eid = rec.get("event_id", "")

        card = tk.Frame(
            self.inner,
            bg=BG2,
            highlightbackground="#444444",
            highlightthickness=1,
        )
        card.pack(fill="x", padx=2, pady=4)

        head = tk.Frame(card, bg=BG2)
        head.pack(fill="x", padx=10, pady=(8, 4))

        prio_bg = PRIO_COLORS.get(prio, "#374151")
        tk.Label(
            head,
            text=f" {prio} ",
            bg=prio_bg,
            fg=FG,
            font=("Segoe UI", 8, "bold"),
            padx=4,
            pady=1,
        ).pack(side="left")

        title = sym if not rec.get("name") else f"{sym} · {rec['name']}"
        sess = f" · {rec['session']}" if rec.get("session") else ""
        t_lbl = _fmt_trigger_time(rec.get("trigger_time", "")) + sess
        tk.Label(head, text=t_lbl, bg=BG2, fg=MUTED, font=FONT).pack(side="right", padx=(8, 0))

        if is_off:
            tk.Label(
                head,
                text=" Offline ",
                bg="#1E3A8A",
                fg="#93C5FD",
                font=("Segoe UI", 8, "bold"),
                padx=4,
                pady=1,
            ).pack(side="right", padx=(6, 0))

        title_lbl = label(head, title, fg=FG, bold=True, bg=BG2)
        title_lbl.pack(side="left", fill="x", expand=True, padx=(8, 6))

        cond = rec.get("condition") or rec.get("operator") or ""
        status_txt = rec.get("alert_status", "")
        cond_line = f"{cond}   [{status_txt}]" if status_txt and status_txt != "Active" else cond
        cond_lbl = label(card, cond_line, fg=FG, bg=BG2, wraplength=500, justify="left")
        cond_lbl.pack(fill="x", padx=10, pady=(0, 4))

        prow = tk.Frame(card, bg=BG2)
        prow.pack(fill="x", padx=10, pady=(0, 4))
        price_lbl = label(prow, _format_price_line(rec), fg=MUTED, bg=BG2)
        price_lbl.pack(side="left", fill="x", expand=True)

        foot = tk.Frame(card, bg=BG2)
        foot.pack(fill="x", padx=10, pady=(0, 8))

        btns: dict[str, tk.Button] = {}
        b_ack = button(foot, "✓ Ack", lambda e=eid: self._ack_one(e), bg=BTN)
        b_ack.pack(side="right")
        btns["ack"] = b_ack

        if rec.get("rule_exists") and callable(self._on_edit_rule):
            b_edit = button(foot, "Edit", lambda s=sym, a=aid: self._edit_rule(s, a), bg=BTN)
            b_edit.pack(side="right", padx=(0, 6))
            btns["edit"] = b_edit

        if rec.get("can_rearm"):
            b_rearm = button(foot, "↻ Re-arm", lambda s=sym, a=aid: self._rearm(s, a), bg=ACCENT)
            b_rearm.pack(side="right", padx=(0, 6))
            btns["rearm"] = b_rearm

        if sym and callable(self._on_open_chart):
            b_chart = button(foot, "Chart ↗", lambda s=sym: self._open_chart(s), bg=BTN)
            b_chart.pack(side="right", padx=(0, 6))
            btns["chart"] = b_chart

        self.cards.append({
            "event_id": eid,
            "frame": card,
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
        super().__init__(parent, bg=BG)
        self._closing = False
        self.title("Alerts Inbox — Unacknowledged")
        self.configure(bg=BG)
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
