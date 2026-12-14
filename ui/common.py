"""Small Tk helpers shared by the widget, editor and pop-up (dark palette, no ttk theming)."""
from __future__ import annotations

import ctypes
import math
import time
import tkinter as tk
from decimal import Decimal
from typing import Callable, Optional

from models import ValidationError

BG, BG2, FG, MUTED = "#202020", "#2D2D2D", "#EEEEEE", "#A3A3A3"
BTN, ACCENT = "#3A3A3A", "#3B82F6"
GREEN, RED, AMBER, GREY, DIM = "#4ADE80", "#F87171", "#FBBF24", "#A3A3A3", "#6B7280"
FONT = ("Segoe UI", 10)
FONT_B = ("Segoe UI", 10, "bold")
PRIO_COLORS = {"HIGH": "#7F1D1D", "MEDIUM": "#78350F", "LOW": "#1F2937", "CUSTOM": "#1E293B"}
TRANSPARENT_KEY = "#010203"    # colour made fully transparent on Windows (never used for text)


def label(parent, text="", fg=FG, bold=False, **kw):
    return tk.Label(parent, text=text, bg=kw.pop("bg", BG), fg=fg, font=FONT_B if bold else FONT, anchor="w", **kw)


def button(parent, text, cmd: Callable, **kw):
    return tk.Button(parent, text=text, command=cmd, bg=kw.pop("bg", BTN), fg=FG, activebackground="#4B4B4B",
                     activeforeground=FG, relief="flat", bd=0, padx=10, pady=4, font=FONT, cursor="hand2", **kw)


def entry(parent, var: tk.StringVar, width=10, **kw):
    return tk.Entry(parent, textvariable=var, width=width, bg=BG2, fg=FG, insertbackground=FG,
                    relief="flat", font=FONT, **kw)


def check(parent, text, var: tk.BooleanVar, cmd: Optional[Callable] = None):
    return tk.Checkbutton(parent, text=text, variable=var, command=cmd, bg=BG, fg=FG, selectcolor=BG2,
                          activebackground=BG, activeforeground=FG, font=FONT, anchor="w")


def menu(parent, var: tk.StringVar, values, cmd: Optional[Callable] = None, width=9):
    m = tk.OptionMenu(parent, var, *values, command=(lambda _v: cmd()) if cmd else None)
    m.config(bg=BTN, fg=FG, activebackground="#4B4B4B", activeforeground=FG, relief="flat", bd=0,
             highlightthickness=0, font=FONT, width=width)
    m["menu"].config(bg=BG2, fg=FG, font=FONT)
    return m


def set_transient_if_mapped(win: tk.Misc, parent: Optional[tk.Misc]) -> None:
    """Attach `win` transiently to `parent` only when its toplevel is mapped/viewable."""
    if parent is None:
        return
    try:
        top = parent.winfo_toplevel()
        if top.winfo_exists() and top.winfo_viewable():
            win.transient(top)
    except tk.TclError:
        pass


def parse_dec(text: str, what: str, *, blank_ok=False) -> Optional[Decimal]:
    t = (text or "").strip().replace(",", "")
    if not t:
        if blank_ok:
            return None
        raise ValidationError(f"{what}: enter a number.")
    try:
        d = Decimal(t)
    except Exception:
        raise ValidationError(f"{what}: '{text}' is not a number.")
    if not d.is_finite():
        raise ValidationError(f"{what}: '{text}' is not a valid number.")
    return d


def fmt_pct(p: Decimal) -> str:
    return f"{'+' if p >= 0 else '-'}{abs(p).normalize():f}%".replace("+0%", "0%")


class TkTimers:
    """Adapter for the notifier: schedule(ms, fn) / cancel(handle) on the Tk loop."""
    def __init__(self, root):
        self.root = root

    def schedule(self, ms, fn):
        return self.root.after(int(ms), fn)

    def cancel(self, handle):
        try:
            self.root.after_cancel(handle)
        except Exception:
            pass


def _to_pos_float(raw) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def format_day_range_info(price, day_low, day_high) -> Optional[dict]:
    """Compute normalized Day Range bar metrics; returns None when bounds are unavailable."""
    lo = _to_pos_float(day_low)
    hi = _to_pos_float(day_high)
    if lo is None or hi is None or hi < lo:
        return None
    px = _to_pos_float(price)
    if hi > lo and px is not None:
        frac = max(0.0, min(1.0, (px - lo) / (hi - lo)))
        pct: Optional[int] = int(round(frac * 100))
    else:
        frac = 0.5
        pct = None
    return {"low": lo, "high": hi, "price": px, "frac": frac, "pct": pct}


def _cap_title_name(name: str, max_len: int = 28) -> str:
    s = " ".join(str(name or "").split())
    if len(s) <= max_len:
        return s
    return s[: max(1, max_len - 1)] + "…"


class DayRangeTooltip:
    """Reusable hover-only Day Range micro-card for Main HUD and Mini Tracker rows."""

    _BAR_W = 186
    _BAR_H = 14
    _PAD_X = 6

    def __init__(self, master):
        self.master = master
        self.win: Optional[tk.Toplevel] = None
        self.symbol: Optional[str] = None
        self._lbl_title: Optional[tk.Label] = None
        self._lbl_pct: Optional[tk.Label] = None
        self._bar_canvas: Optional[tk.Canvas] = None
        self._bounds_row: Optional[tk.Frame] = None
        self._lbl_low: Optional[tk.Label] = None
        self._lbl_cur: Optional[tk.Label] = None
        self._lbl_high: Optional[tk.Label] = None

    def _ensure_win(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            return
        w = self.win = tk.Toplevel(self.master, bg="#383838")
        w.withdraw()
        w.overrideredirect(True)
        try:
            w.attributes("-topmost", True)
        except tk.TclError:
            pass
        card = tk.Frame(w, bg="#18181B", padx=10, pady=7)
        card.pack(padx=1, pady=1)

        top = tk.Frame(card, bg="#18181B")
        top.pack(fill="x")
        self._lbl_title = tk.Label(top, text="", bg="#18181B", fg=FG, font=("Segoe UI", 9, "bold"), anchor="w")
        self._lbl_title.pack(side="left")
        btn_x = tk.Button(
            top, text="✕", command=self.hide, bg="#18181B", fg=MUTED,
            activebackground="#2E2E36", activeforeground=FG,
            relief="flat", bd=0, padx=4, pady=0, font=("Segoe UI", 8), cursor="hand2",
        )
        btn_x.pack(side="right", padx=(6, 0))
        self._lbl_pct = tk.Label(top, text="", bg="#18181B", fg=ACCENT, font=("Segoe UI", 9, "bold"), anchor="e")
        self._lbl_pct.pack(side="right", padx=(10, 0))

        self._bar_canvas = tk.Canvas(
            card, width=self._BAR_W, height=self._BAR_H, bg="#18181B", highlightthickness=0, bd=0
        )
        self._bar_canvas.pack(fill="x", pady=(4, 2))

        self._bounds_row = tk.Frame(card, bg="#18181B")
        self._bounds_row.pack(fill="x")
        self._lbl_low = tk.Label(self._bounds_row, text="", bg="#18181B", fg=MUTED, font=("Consolas", 8), anchor="w")
        self._lbl_low.pack(side="left")
        self._lbl_cur = tk.Label(self._bounds_row, text="", bg="#18181B", fg=FG, font=("Consolas", 8, "bold"), anchor="center")
        self._lbl_cur.pack(side="left", expand=True)
        self._lbl_high = tk.Label(self._bounds_row, text="", bg="#18181B", fg=MUTED, font=("Consolas", 8), anchor="e")
        self._lbl_high.pack(side="right")

    def _populate(self, symbol: str, price, day_low, day_high, company_name: str = "") -> None:
        self._ensure_win()
        cname = " ".join(str(company_name or "").split())
        if cname.upper() == str(symbol or "").strip().upper():
            cname = ""
        title_base = f"{symbol} · {_cap_title_name(cname)}" if cname else ""
        info = format_day_range_info(price, day_low, day_high)
        if info is None:
            if title_base:
                self._lbl_title.config(text=title_base, fg=FG)
                self._lbl_pct.config(text="No day range", fg=MUTED)
            else:
                self._lbl_title.config(text=f"{symbol} · Day range unavailable", fg=MUTED)
                self._lbl_pct.config(text="", fg=ACCENT)
            if self._bar_canvas.winfo_manager():
                self._bar_canvas.pack_forget()
            if self._bounds_row.winfo_manager():
                self._bounds_row.pack_forget()
            return
        if not self._bar_canvas.winfo_manager():
            self._bar_canvas.pack(fill="x", pady=(4, 2))
        if not self._bounds_row.winfo_manager():
            self._bounds_row.pack(fill="x")
        self._lbl_title.config(text=title_base or f"{symbol} · Day Range", fg=FG)
        self._lbl_pct.config(text="Flat" if info["pct"] is None else f"{info['pct']}%", fg=ACCENT)
        self._lbl_low.config(text=f"L ${info['low']:.2f}")
        self._lbl_cur.config(text="" if info["price"] is None else f"${info['price']:.2f}")
        self._lbl_high.config(text=f"H ${info['high']:.2f}")

        c = self._bar_canvas
        c.delete("all")
        x1 = self._PAD_X
        x2 = self._BAR_W - self._PAD_X
        mid_y = self._BAR_H // 2
        dot_x = x1 + info["frac"] * (x2 - x1)
        c.create_rectangle(x1, mid_y - 2, x2, mid_y + 2, fill="#2E3440", outline="")
        if dot_x > x1:
            c.create_rectangle(x1, mid_y - 2, dot_x, mid_y + 2, fill=ACCENT, outline="")
        r = 4
        c.create_oval(dot_x - r, mid_y - r, dot_x + r, mid_y + r, fill="#F8FAFC", outline=ACCENT, width=1.5)

    def show(
        self, symbol: str, price, day_low, day_high, x_root: int, y_root: int,
        *, work_area_fn=None, company_name: str = ""
    ) -> None:
        try:
            self.symbol = symbol
            self._populate(symbol, price, day_low, day_high, company_name=company_name)
            self.win.update_idletasks()
            tw = max(1, self.win.winfo_reqwidth())
            th = max(1, self.win.winfo_reqheight())
            l, t, r, b = 0, 0, max(1, self.master.winfo_screenwidth()), max(1, self.master.winfo_screenheight())
            if callable(work_area_fn):
                try:
                    wl, wt, wr, wb = work_area_fn(int(x_root), int(y_root))
                    if wr > wl and wb > wt:
                        l, t, r, b = wl, wt, wr, wb
                except Exception:
                    pass
            x = int(x_root) + 12
            y = int(y_root) + 16
            if y + th > b:
                y = int(y_root) - th - 10
            x = max(l, min(x, r - tw))
            y = max(t, min(y, b - th))
            self.win.geometry(f"+{x}+{y}")
            self.win.deiconify()
            self.win.lift()
        except tk.TclError:
            pass

    def update_if_visible(self, symbol: str, price, day_low, day_high, company_name: str = "") -> None:
        if self.symbol != symbol or self.win is None:
            return
        try:
            if not self.win.winfo_exists() or not self.win.winfo_viewable():
                return
            self._populate(symbol, price, day_low, day_high, company_name=company_name)
        except tk.TclError:
            pass

    def hide(self) -> None:
        self.symbol = None
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.withdraw()
            except tk.TclError:
                pass

    def destroy(self) -> None:
        self.symbol = None
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.destroy()
            except tk.TclError:
                pass
            self.win = None


class StockRowPopover:
    """Right-click dark popover card showing Company Name + Day Range bar + row actions."""

    _BAR_W = 204
    _BAR_H = 14
    _PAD_X = 6

    def __init__(self, master):
        self.master = master
        self.win: Optional[tk.Toplevel] = None
        self.symbol: Optional[str] = None
        self._visible: bool = False
        self._focus_job: Optional[str] = None
        self._outside_click_job: Optional[str] = None
        self._shown_at: float = 0.0
        self._prev_mouse_down: bool = False
        self._waiting_mouse_release: bool = False
        self._lbl_title: Optional[tk.Label] = None
        self._lbl_pct: Optional[tk.Label] = None
        self._bar_canvas: Optional[tk.Canvas] = None
        self._bounds_row: Optional[tk.Frame] = None
        self._lbl_low: Optional[tk.Label] = None
        self._lbl_cur: Optional[tk.Label] = None
        self._lbl_high: Optional[tk.Label] = None
        self._actions_sep: Optional[tk.Frame] = None
        self._actions_frame: Optional[tk.Frame] = None
        self._action_entries: list[tuple[str, Optional[Callable], tk.Misc]] = []

    @property
    def is_open(self) -> bool:
        if not self._visible or self.win is None:
            return False
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def action_labels(self) -> list[str]:
        return [entry[0] for entry in self._action_entries]

    def invoke(self, index: int) -> None:
        text, cb, _w = self._action_entries[index]
        if cb is None:
            raise IndexError(f"Action at index {index} ({text!r}) is a separator")
        self.hide()
        cb()

    def _cancel_focus_job(self) -> None:
        if self._focus_job is not None and self.win is not None:
            try:
                self.win.after_cancel(self._focus_job)
            except Exception:
                pass
        self._focus_job = None

    def _cancel_outside_click_job(self) -> None:
        if self._outside_click_job is not None and self.win is not None:
            try:
                self.win.after_cancel(self._outside_click_job)
            except Exception:
                pass
        self._outside_click_job = None

    @staticmethod
    def _mouse_buttons_down() -> bool:
        try:
            user32 = ctypes.windll.user32
            return bool((user32.GetAsyncKeyState(0x01) & 0x8000) or (user32.GetAsyncKeyState(0x02) & 0x8000))
        except Exception:
            return False

    @staticmethod
    def _cursor_pos() -> Optional[tuple[int, int]]:
        try:
            class _PT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
            pt = _PT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return int(pt.x), int(pt.y)
        except Exception:
            pass
        return None

    def _schedule_outside_click_watch(self) -> None:
        self._cancel_outside_click_job()
        if not self._visible or self.win is None:
            return
        try:
            if self.win.winfo_exists():
                self._outside_click_job = self.win.after(60, self._poll_outside_click)
        except tk.TclError:
            self._outside_click_job = None

    def _poll_outside_click(self) -> None:
        self._outside_click_job = None
        if not self.is_open or self.win is None:
            return
        down = self._mouse_buttons_down()
        if self._waiting_mouse_release:
            if not down or (time.monotonic() - self._shown_at) >= 0.4:
                self._waiting_mouse_release = False
            self._prev_mouse_down = down
            self._schedule_outside_click_watch()
            return
        if down and not self._prev_mouse_down and (time.monotonic() - self._shown_at) >= 0.12:
            pos = self._cursor_pos()
            if pos is not None:
                px, py = pos
                try:
                    wx = int(self.win.winfo_rootx())
                    wy = int(self.win.winfo_rooty())
                    ww = max(1, int(self.win.winfo_width()))
                    wh = max(1, int(self.win.winfo_height()))
                    if not (wx <= px <= wx + ww and wy <= py <= wy + wh):
                        self.hide()
                        return
                except tk.TclError:
                    pass
        self._prev_mouse_down = down
        self._schedule_outside_click_watch()

    def _on_focus_out(self, _e=None) -> None:
        if not self.is_open or self.win is None:
            return
        self._cancel_focus_job()
        try:
            self._focus_job = self.win.after(20, self._check_focus_out)
        except tk.TclError:
            self._focus_job = None

    def _check_focus_out(self) -> None:
        self._focus_job = None
        if not self.is_open or self.win is None:
            return
        try:
            foc = self.win.focus_displayof()
            if foc is None or foc.winfo_toplevel() is not self.win:
                self.hide()
        except Exception:
            self.hide()

    def _ensure_win(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            return
        w = self.win = tk.Toplevel(self.master, bg="#3F3F46")
        w.withdraw()
        w.overrideredirect(True)
        try:
            w.attributes("-topmost", True)
        except tk.TclError:
            pass
        w.bind("<Escape>", lambda _e: self.hide())
        w.bind("<FocusOut>", self._on_focus_out)

        card = tk.Frame(w, bg="#18181B", padx=10, pady=8)
        card.pack(padx=1, pady=1)

        top = tk.Frame(card, bg="#18181B")
        top.pack(fill="x")
        self._lbl_title = tk.Label(top, text="", bg="#18181B", fg=FG, font=("Segoe UI", 9, "bold"), anchor="w")
        self._lbl_title.pack(side="left")
        btn_x = tk.Button(
            top, text="✕", command=self.hide, bg="#18181B", fg=MUTED,
            activebackground="#2E2E36", activeforeground=FG,
            relief="flat", bd=0, padx=4, pady=0, font=("Segoe UI", 8), cursor="hand2",
        )
        btn_x.pack(side="right", padx=(6, 0))
        self._lbl_pct = tk.Label(top, text="", bg="#18181B", fg=ACCENT, font=("Segoe UI", 9, "bold"), anchor="e")
        self._lbl_pct.pack(side="right", padx=(10, 0))

        self._bar_canvas = tk.Canvas(
            card, width=self._BAR_W, height=self._BAR_H, bg="#18181B", highlightthickness=0, bd=0
        )
        self._bar_canvas.pack(fill="x", pady=(4, 2))

        self._bounds_row = tk.Frame(card, bg="#18181B")
        self._bounds_row.pack(fill="x")
        self._lbl_low = tk.Label(self._bounds_row, text="", bg="#18181B", fg=MUTED, font=("Consolas", 8), anchor="w")
        self._lbl_low.pack(side="left")
        self._lbl_cur = tk.Label(self._bounds_row, text="", bg="#18181B", fg=FG, font=("Consolas", 8, "bold"), anchor="center")
        self._lbl_cur.pack(side="left", expand=True)
        self._lbl_high = tk.Label(self._bounds_row, text="", bg="#18181B", fg=MUTED, font=("Consolas", 8), anchor="e")
        self._lbl_high.pack(side="right")

        self._actions_sep = tk.Frame(card, bg="#2E2E36", height=1)
        self._actions_sep.pack(fill="x", pady=(7, 5))

        self._actions_frame = tk.Frame(card, bg="#18181B")
        self._actions_frame.pack(fill="x")

    def _populate_header(
        self,
        symbol: str,
        price,
        day_low,
        day_high,
        company_name: str = "",
        range_label: str = "Day Range",
    ) -> None:
        self._ensure_win()
        cname = " ".join(str(company_name or "").split())
        if cname.upper() == str(symbol or "").strip().upper():
            cname = ""
        title_base = f"{symbol} · {_cap_title_name(cname)}" if cname else ""
        is_ph = str(range_label or "").strip().upper().startswith("PH")
        info = format_day_range_info(price, day_low, day_high)
        if info is None:
            if title_base:
                self._lbl_title.config(text=title_base, fg=FG)
                self._lbl_pct.config(text="No PH range" if is_ph else "No day range", fg=MUTED)
            else:
                unavail = "PH range unavailable" if is_ph else "Day range unavailable"
                self._lbl_title.config(text=f"{symbol} · {unavail}", fg=MUTED)
                self._lbl_pct.config(text="", fg=ACCENT)
            if self._bar_canvas.winfo_manager():
                self._bar_canvas.pack_forget()
            if self._bounds_row.winfo_manager():
                self._bounds_row.pack_forget()
            return
        before_kw = {"before": self._actions_sep} if self._actions_sep.winfo_manager() else {}
        if not self._bar_canvas.winfo_manager():
            self._bar_canvas.pack(fill="x", pady=(4, 2), **before_kw)
        if not self._bounds_row.winfo_manager():
            self._bounds_row.pack(fill="x", **before_kw)
        lbl_txt = str(range_label or "Day Range").strip() or "Day Range"
        self._lbl_title.config(text=title_base or f"{symbol} · {lbl_txt}", fg=FG)
        pct_base = "Flat" if info["pct"] is None else f"{info['pct']}%"
        self._lbl_pct.config(text=f"PH · {pct_base}" if (is_ph and title_base) else pct_base, fg=ACCENT)
        self._lbl_low.config(text=f"L ${info['low']:.2f}")
        self._lbl_cur.config(text="" if info["price"] is None else f"${info['price']:.2f}")
        self._lbl_high.config(text=f"H ${info['high']:.2f}")

        c = self._bar_canvas
        c.delete("all")
        x1 = self._PAD_X
        x2 = self._BAR_W - self._PAD_X
        mid_y = self._BAR_H // 2
        dot_x = x1 + info["frac"] * (x2 - x1)
        c.create_rectangle(x1, mid_y - 2, x2, mid_y + 2, fill="#2E3440", outline="")
        if dot_x > x1:
            c.create_rectangle(x1, mid_y - 2, dot_x, mid_y + 2, fill=ACCENT, outline="")
        r = 4
        c.create_oval(dot_x - r, mid_y - r, dot_x + r, mid_y + r, fill="#F8FAFC", outline=ACCENT, width=1.5)

    def _populate_actions(self, actions) -> None:
        for ch in list(self._actions_frame.winfo_children()):
            ch.destroy()
        self._action_entries = []
        items = list(actions or ())
        if not items:
            if self._actions_sep.winfo_manager():
                self._actions_sep.pack_forget()
            if self._actions_frame.winfo_manager():
                self._actions_frame.pack_forget()
            return
        if not self._actions_sep.winfo_manager():
            self._actions_sep.pack(fill="x", pady=(7, 5))
        if not self._actions_frame.winfo_manager():
            self._actions_frame.pack(fill="x")
        for item in items:
            if item is None:
                sep = tk.Frame(self._actions_frame, bg="#2E2E36", height=1)
                sep.pack(fill="x", pady=4)
                self._action_entries.append(("---", None, sep))
                continue
            text, cb = item
            lbl = tk.Label(
                self._actions_frame,
                text=text,
                bg="#18181B",
                fg=FG,
                font=("Segoe UI", 9),
                anchor="w",
                padx=8,
                pady=5,
                cursor="hand2",
            )
            lbl.pack(fill="x")
            lbl.bind("<Enter>", lambda _e, w=lbl: w.config(bg="#2A2A32", fg="#FFFFFF"))
            lbl.bind("<Leave>", lambda _e, w=lbl: w.config(bg="#18181B", fg=FG))

            def _on_click(_e, fn=cb):
                self.hide()
                if callable(fn):
                    fn()
                return "break"

            lbl.bind("<Button-1>", _on_click)
            self._action_entries.append((text, cb, lbl))

    def show(
        self,
        symbol: str,
        price,
        day_low,
        day_high,
        x_root: int,
        y_root: int,
        *,
        actions=(),
        work_area_fn=None,
        company_name: str = "",
        range_label: str = "Day Range",
    ) -> None:
        try:
            self._cancel_focus_job()
            self.symbol = symbol
            self._populate_header(
                symbol, price, day_low, day_high,
                company_name=company_name, range_label=range_label,
            )
            self._populate_actions(actions)
            self.win.update_idletasks()
            tw = max(1, self.win.winfo_reqwidth())
            th = max(1, self.win.winfo_reqheight())
            l, t, r, b = 0, 0, max(1, self.master.winfo_screenwidth()), max(1, self.master.winfo_screenheight())
            if callable(work_area_fn):
                try:
                    wl, wt, wr, wb = work_area_fn(int(x_root), int(y_root))
                    if wr > wl and wb > wt:
                        l, t, r, b = wl, wt, wr, wb
                except Exception:
                    pass
            x = int(x_root) + 4
            y = int(y_root) + 4
            if x + tw > r:
                x = int(x_root) - tw - 4
            if y + th > b:
                y = int(y_root) - th - 4
            x = max(l, min(x, r - tw))
            y = max(t, min(y, b - th))
            self.win.geometry(f"+{x}+{y}")
            self._visible = True
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
            self._shown_at = time.monotonic()
            self._prev_mouse_down = self._mouse_buttons_down()
            self._waiting_mouse_release = self._prev_mouse_down
            self._schedule_outside_click_watch()
        except tk.TclError:
            pass

    def update_if_visible(
        self, symbol: str, price, day_low, day_high,
        company_name: str = "", range_label: str = "Day Range",
    ) -> None:
        if not self.is_open or self.symbol != symbol:
            return
        try:
            self._populate_header(
                symbol, price, day_low, day_high,
                company_name=company_name, range_label=range_label,
            )
        except tk.TclError:
            pass

    def hide(self) -> None:
        self._cancel_focus_job()
        self._cancel_outside_click_job()
        self.symbol = None
        self._visible = False
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.withdraw()
            except tk.TclError:
                pass

    def destroy(self) -> None:
        self._cancel_focus_job()
        self._cancel_outside_click_job()
        self.symbol = None
        self._visible = False
        self._action_entries = []
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.destroy()
            except tk.TclError:
                pass
            self.win = None
