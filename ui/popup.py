"""Centered desktop overlay alert pop-up styled with Command Bento.
The Notifier decides when it closes (10 s) and when it repeats."""
from __future__ import annotations

import re
import tkinter as tk
from typing import Callable, Optional

from ui.common import (
    ACCENT,
    ACCENT_BTN,
    ACCENT_BTN_HOVER,
    AMBER_SOLID,
    BORDER,
    DIM,
    FG_SECONDARY,
    FG_SUBTLE,
    FG_WHITE,
    GREEN,
    MUTED,
    RED,
    RED_SOLID,
    SURFACE_CARD,
    SURFACE_DOCK,
    SURFACE_HOVER,
    SURFACE_SHELL,
    badge_label,
    divider,
    mono_font,
    ui_font,
)
from ui.icons import get_icon

try:
    from desktop_layer import (show_popup_noactivate, work_area_for_cursor,
                               work_area_for_point)
except ImportError:
    show_popup_noactivate = None
    work_area_for_cursor = None
    work_area_for_point = None

_STOCK_HEAD_RE = re.compile(
    r"^\[([A-Z]+)\]\s+([A-Z0-9.\-]+)(?:\s+·\s+(.+?))?\s+·\s+(\$[0-9,]+(?:\.[0-9]+)?)\s+·\s+(.+?)$"
)
_SESS_TAIL_RE = re.compile(r"^(.*?)\s*\((PH|RH|AH)\)$")
_BADGE_PREFIX_RE = re.compile(r"^\[(HIGH|MEDIUM|CUSTOM|LOW|INFO)\]\s+")
_MORE_LINE_RE = re.compile(r"^\.\.\.\s+and\s+\d+\s+more\b.*$")
_ALSO_LINE_RE = re.compile(r"^Also\s+(?:\[[A-Z]+\]\s+[A-Z0-9.\-]+:|.+?\bRule\s+#\d+)\s*.*$")
_SOURCE_LINE_RE = re.compile(
    r"^Source\s+.+?(?:,\s*data age\s+\d+\s*s\.|\.\s*Open Alerts Inbox to review\.|\.)\s*$"
)
_DOWN_DIR_RE = re.compile(r"\b(below|less[\s_]than|crossing_down|moving_down|dropped|down|falling)\b", re.IGNORECASE)
_UP_DIR_RE = re.compile(r"\b(above|greater[\s_]than|crossing_up|moving_up|rose|risen|up|rising|jumped|surged)\b", re.IGNORECASE)

_POPUP_THEMES = {
    "HIGH": {
        "bg": SURFACE_SHELL,
        "footer": SURFACE_DOCK,
        "divider": BORDER,
        "accent": RED_SOLID,
        "border": BORDER,
        "badge": "HIGH",
        "badge_tone": "high",
    },
    "MEDIUM": {
        "bg": SURFACE_SHELL,
        "footer": SURFACE_DOCK,
        "divider": BORDER,
        "accent": AMBER_SOLID,
        "border": BORDER,
        "badge": "MEDIUM",
        "badge_tone": "medium",
    },
    "CUSTOM": {
        "bg": SURFACE_SHELL,
        "footer": SURFACE_DOCK,
        "divider": BORDER,
        "accent": ACCENT,
        "border": BORDER,
        "badge": "CUSTOM",
        "badge_tone": "accent",
    },
    "LOW": {
        "bg": SURFACE_SHELL,
        "footer": SURFACE_DOCK,
        "divider": BORDER,
        "accent": ACCENT,
        "border": BORDER,
        "badge": "INFO",
        "badge_tone": "neutral",
    },
}


def _parse_popup_text(text: str, priority: str) -> dict:
    """Extract structured display fields from formatted notification text."""
    raw_lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not raw_lines:
        raw_lines = [f"[{priority}] Alert"]

    head = raw_lines[0]
    m = _STOCK_HEAD_RE.match(head)
    is_stock = bool(m)
    symbol = name = price = time_text = headline = ""

    if m:
        _, symbol, opt_name, price, raw_time = m.groups()
        name = (opt_name or "").strip()
        sm = _SESS_TAIL_RE.match(raw_time.strip())
        if sm:
            time_text = f"{sm.group(1).strip()} · {sm.group(2)}"
        else:
            time_text = raw_time.strip()
    else:
        headline = _BADGE_PREFIX_RE.sub("", head)

    rest = list(raw_lines[1:])
    extra_rev: list[str] = []
    source_line = ""

    while rest and (_MORE_LINE_RE.match(rest[-1]) or _ALSO_LINE_RE.match(rest[-1])):
        extra_rev.append(rest.pop())

    if rest and _SOURCE_LINE_RE.match(rest[-1]):
        clean = rest.pop().rstrip(".")
        if clean.startswith("Source "):
            clean = clean[7:]
        source_line = clean.replace(", data age ", " · ")

    body_lines = rest
    extra_lines = list(reversed(extra_rev))

    return {
        "is_stock": is_stock,
        "symbol": symbol,
        "name": name,
        "price": price,
        "time_text": time_text,
        "headline": headline,
        "body_lines": body_lines,
        "extra_lines": extra_lines,
        "source_line": source_line,
    }


def _popup_price_color(body_lines: list[str], priority: str) -> str:
    txt = " ".join(body_lines or ())
    has_down = bool(_DOWN_DIR_RE.search(txt))
    has_up = bool(_UP_DIR_RE.search(txt))
    if has_down and not has_up:
        return RED
    if has_up and not has_down:
        return GREEN
    return FG_WHITE if priority == "HIGH" else FG_WHITE


class AlertPopup:
    def __init__(
        self,
        root,
        make_window: Optional[Callable] = None,
        on_open_chart: Optional[Callable[[str], None]] = None,
    ):
        """make_window(toplevel): optional Windows hook that makes it no-activate / topmost."""
        self.root, self.make_window = root, make_window
        self.on_open_chart = on_open_chart
        self.win: Optional[tk.Toplevel] = None
        self.chart_btn: Optional[tk.Button] = None

    def show(self, text: str, priority: str, seconds: int, on_ack: Callable) -> None:
        self.close()
        theme = _POPUP_THEMES.get(priority, _POPUP_THEMES["HIGH"])
        bg = theme["bg"]
        footer_bg = theme["footer"]
        div_col = theme["divider"]
        parsed = _parse_popup_text(text, priority)

        w = self.win = tk.Toplevel(self.root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(
            bg=bg,
            highlightthickness=1,
            highlightbackground=theme["border"],
            highlightcolor=theme["border"],
        )

        shell = tk.Frame(w, bg=bg)
        shell.pack(fill="both", expand=True)

        # 4px semantic left rail
        tk.Frame(shell, bg=theme["accent"], width=4).pack(side="left", fill="y")

        right_col = tk.Frame(shell, bg=bg)
        right_col.pack(side="left", fill="both", expand=True)

        content = tk.Frame(right_col, bg=bg, padx=14, pady=12)
        content.pack(fill="both", expand=True)

        # Sleek ~378px Command Bento card width (344 content + 28 pad + 4 rail + 2 border)
        content_w = 344
        tk.Frame(content, bg=bg, width=content_w, height=1).pack(fill="x")

        # Header row: pack right cluster first so badge/subtitle never push timestamp/X off-card
        top = tk.Frame(content, bg=bg)
        top.pack(fill="x", pady=(0, 8))

        ico_x = get_icon("x", tone="muted", size=12, master=w)
        ico_x_hov = get_icon("x", tone="white", size=12, master=w)
        btn_x = tk.Button(
            top,
            text="",
            image=ico_x,
            command=lambda: on_ack(),
            bg=bg,
            activebackground=SURFACE_HOVER,
            relief="flat",
            bd=0,
            padx=3,
            pady=2,
            cursor="hand2",
        )
        btn_x._icon_ref = ico_x
        btn_x._icon_hover_ref = ico_x_hov

        def _on_x_enter(_e, b=btn_x):
            try:
                b.config(image=b._icon_hover_ref, bg=SURFACE_HOVER)
            except tk.TclError:
                pass

        def _on_x_leave(_e, b=btn_x, base_bg=bg):
            try:
                b.config(image=b._icon_ref, bg=base_bg)
            except tk.TclError:
                pass

        btn_x.bind("<Enter>", _on_x_enter)
        btn_x.bind("<Leave>", _on_x_leave)
        btn_x.pack(side="right", padx=(6, 0))

        if parsed["time_text"]:
            tk.Label(
                top,
                text=parsed["time_text"],
                bg=bg,
                fg=MUTED,
                font=mono_font(9, master=w),
            ).pack(side="right")

        badge_label(top, theme["badge"], tone=theme["badge_tone"], padx=6, pady=1).pack(side="left")

        subtitle = parsed["name"] if parsed["name"] else ("Price Alert Triggered" if parsed["is_stock"] else "")
        if subtitle:
            disp_name = subtitle if len(subtitle) <= 32 else (subtitle[:29] + "...")
            tk.Label(
                top,
                text=disp_name,
                bg=bg,
                fg=MUTED,
                font=ui_font(9),
                wraplength=148,
                justify="left",
                anchor="w",
            ).pack(side="left", fill="x", expand=True, padx=(7, 6))

        # Hero row or fallback headline
        if parsed["is_stock"]:
            hero = tk.Frame(content, bg=bg)
            hero.pack(fill="x", pady=(0, 4))
            tk.Label(
                hero,
                text=parsed["symbol"],
                bg=bg,
                fg=FG_WHITE,
                font=ui_font(15, bold=True),
                anchor="w",
            ).pack(side="left")
            tk.Label(
                hero,
                text=parsed["price"],
                bg=bg,
                fg=_popup_price_color(parsed["body_lines"], priority),
                font=mono_font(14, bold=True, master=w),
                anchor="e",
            ).pack(side="right")
        else:
            tk.Label(
                content,
                text=parsed["headline"],
                bg=bg,
                fg=FG_WHITE,
                font=ui_font(11, bold=True),
                anchor="w",
                justify="left",
                wraplength=content_w,
            ).pack(fill="x", pady=(0, 4))

        # Scrollable middle container in case of huge offline bursts (keeps Acknowledge/Chart always visible)
        mid_wrap = tk.Frame(content, bg=bg)
        mid_wrap.pack(fill="both", expand=True)
        mid_canvas = tk.Canvas(mid_wrap, bg=bg, highlightthickness=0, bd=0)
        mid_sb = tk.Scrollbar(mid_wrap, orient="vertical", command=mid_canvas.yview)
        mid_canvas.configure(yscrollcommand=mid_sb.set)
        mid_inner = tk.Frame(mid_canvas, bg=bg)
        mid_win_id = mid_canvas.create_window((0, 0), window=mid_inner, anchor="nw")
        mid_canvas.pack(side="left", fill="both", expand=True)

        body_text = "\n".join(parsed["body_lines"])
        if body_text:
            tk.Label(
                mid_inner,
                text=body_text,
                bg=bg,
                fg=FG_SECONDARY,
                font=ui_font(10),
                anchor="w",
                justify="left",
                wraplength=content_w,
            ).pack(fill="x", pady=(0, 3))

        if parsed["extra_lines"]:
            divider(mid_inner, color=div_col).pack(fill="x", pady=(6, 6))
            tk.Label(
                mid_inner,
                text="\n".join(parsed["extra_lines"]),
                bg=bg,
                fg=FG_SUBTLE,
                font=ui_font(9),
                anchor="w",
                justify="left",
                wraplength=content_w,
            ).pack(fill="x")

        # Hairline divider + Command Bento footer bar
        divider(right_col, color=div_col).pack(fill="x")
        foot = tk.Frame(right_col, bg=footer_bg, padx=14, pady=9)
        foot.pack(fill="x")

        meta_parts = []
        if parsed["source_line"]:
            meta_parts.append(parsed["source_line"])
        meta_parts.append("Alt+A")
        tk.Label(
            foot,
            text="  ·  ".join(meta_parts),
            bg=footer_bg,
            fg=DIM,
            font=ui_font(8),
            anchor="w",
        ).pack(side="left", pady=2)

        tk.Button(
            foot,
            text="Acknowledge",
            command=lambda: on_ack(),
            bg=ACCENT_BTN,
            fg=FG_WHITE,
            activebackground=ACCENT_BTN_HOVER,
            activeforeground=FG_WHITE,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=ACCENT,
            highlightcolor=ACCENT,
            padx=14,
            pady=4,
            font=ui_font(9, bold=True),
            cursor="hand2",
        ).pack(side="right")

        sym = parsed.get("symbol", "")
        if (
            parsed["is_stock"]
            and sym
            and sym not in ("FEED", "TEST", "ALERTS")
            and callable(self.on_open_chart)
        ):
            ico_ext = get_icon("external_link", tone="muted", size=12, master=w)
            self.chart_btn = tk.Button(
                foot,
                text="Chart",
                image=ico_ext,
                compound="right",
                command=lambda s=sym: self.on_open_chart(s),
                bg=SURFACE_CARD,
                fg=FG_SECONDARY,
                activebackground=SURFACE_HOVER,
                activeforeground=FG_WHITE,
                relief="flat",
                bd=0,
                highlightthickness=1,
                highlightbackground=BORDER,
                highlightcolor=BORDER,
                padx=10,
                pady=4,
                font=ui_font(9, bold=True),
                cursor="hand2",
            )
            self.chart_btn._icon_ref = ico_ext
            self.chart_btn.pack(side="right", padx=(0, 8))

        mid_inner.update_idletasks()
        mid_w = max(content_w, mid_inner.winfo_reqwidth())
        mid_h = max(1, mid_inner.winfo_reqheight())
        mid_canvas.config(width=mid_w, height=mid_h, scrollregion=(0, 0, mid_w, mid_h))
        mid_canvas.itemconfigure(mid_win_id, width=mid_w)
        w.update_idletasks()

        l, t, r, b = 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        if work_area_for_point is not None:
            try:
                pt_x, pt_y = self.root.winfo_rootx(), self.root.winfo_rooty()
                try:
                    cxy = self.root.winfo_pointerxy()
                    if isinstance(cxy, (tuple, list)) and len(cxy) == 2 and cxy[0] != -1 and cxy[1] != -1:
                        pt_x, pt_y = int(cxy[0]), int(cxy[1])
                except Exception:
                    pass
                wl, wt, wr, wb = work_area_for_point(pt_x, pt_y)
                if wr > wl and wb > wt:
                    l, t, r, b = wl, wt, wr, wb
            except Exception:
                pass
        elif work_area_for_cursor is not None:
            try:
                wl, wt, wr, wb = work_area_for_cursor()
                if wr > wl and wb > wt:
                    l, t, r, b = wl, wt, wr, wb
            except Exception:
                pass

        max_h = max(240, int((b - t) * 0.78))
        chrome_h = max(1, w.winfo_reqheight() - mid_h)
        max_mid_h = max(80, max_h - chrome_h)
        if mid_h > max_mid_h:
            mid_canvas.config(width=mid_w, height=max_mid_h, scrollregion=(0, 0, mid_w, mid_h))
            mid_sb.pack(side="right", fill="y")

            def _on_popup_wheel(e, cv=mid_canvas):
                if getattr(e, "delta", 0):
                    try:
                        cv.yview_scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1), "units")
                    except tk.TclError:
                        pass

            w.bind("<MouseWheel>", _on_popup_wheel)
            w.update_idletasks()

        req_w, req_h = w.winfo_reqwidth(), w.winfo_reqheight()
        x = max(l, min(l + (r - l - req_w) // 2, r - req_w))
        y = max(t, min(t + (b - t - req_h) // 2, b - req_h))

        # Apply tool/no-activate style before mapping, set explicit geometry, then re-enforce topmost without activating
        w.geometry(f"{req_w}x{req_h}+{x}+{y}")
        if self.make_window:
            try:
                self.make_window(w)
            except Exception:
                pass
        w.deiconify()
        w.geometry(f"{req_w}x{req_h}+{x}+{y}")
        w.update_idletasks()
        if self.make_window:
            if callable(show_popup_noactivate):
                try:
                    show_popup_noactivate(w)
                except Exception:
                    pass
            try:
                self.make_window(w)
            except Exception:
                pass
        else:
            w.lift()

    def close(self) -> None:
        self.chart_btn = None
        if self.win is not None:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None
