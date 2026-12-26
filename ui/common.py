"""Small Tk helpers shared by the widget, editor and pop-up (dark palette, no ttk theming)."""
from __future__ import annotations

import ctypes
import math
import time
import tkinter as tk
import tkinter.font as tkfont
from decimal import Decimal
from typing import Callable, Optional

from models import ValidationError

# ---------------------------------------------------------------------------
# Command Bento Design Tokens (locked from Stitch DESIGN.md)
# ---------------------------------------------------------------------------
SURFACE_SHELL = "#0D0F12"       # borderless window shell
SURFACE_CARD = "#14171E"        # elevated Bento ticker card & section card
SURFACE_QUIET = "#101218"       # quiet WATCH ticker card & weekend tile
SURFACE_INSET = "#0E1015"       # inset readout well (PH/AH), inputs, context strip
SURFACE_DOCK = "#111319"        # pinned bottom utility dock & header/footer strip
SURFACE_CTRL = "#191D26"        # interactive buttons, pills & dropdowns
SURFACE_HOVER = "#222734"       # interactive hover fill

BORDER = "#232730"              # primary 1px structural border
BORDER_CTRL = "#2B3140"         # interactive button/pill border
BORDER_QUIET = "#1C2028"        # subdued WATCH card & weekend tile border
BORDER_INSET = "#1E222C"        # inset well & input border

# Indigo-Cobalt brand accent
ACCENT = "#5E6AD2"              # left rail (HOLD), Day Range bar, active tab/ring, toggle ON
ACCENT_FG = "#8E96FF"           # accent labels, links, active tab text
ACCENT_BTN = "#4B55BE"          # primary action button fill
ACCENT_BTN_HOVER = "#5E6AD2"    # primary action button hover fill
ACCENT_PILL_BG = "#181E38"      # HOLD pill & badge fill
ACCENT_PILL_BORDER = "#2E3866"  # HOLD pill & badge border
ACCENT_ACTIVE_BG = "#1D2342"    # active/selected row or highlighted button bg

# Semantic & text palette
GREEN_SOLID = "#22C55E"         # rail / live dot / live border
GREEN = "#4ADE80"               # up / buy / ok text
GREEN_TICK_BG = "#111E19"       # live tick-up card background
GREEN_PILL_BG = "#112A1F"       # BUY pill bg
GREEN_PILL_BORDER = "#1D4734"   # BUY pill border

RED_SOLID = "#EF4444"           # rail / alert bar
RED = "#F87171"                 # down / sell / error text
RED_PILL_BG = "#32181C"         # SELL & HIGH pill bg
RED_PILL_BORDER = "#5B2930"     # SELL & HIGH pill border

AMBER_SOLID = "#F59E0B"         # unread badge / dot
AMBER = "#FBBF24"               # alert / warning / pending text
AMBER_PILL_BG = "#2E2009"       # alert count pill bg
AMBER_PILL_BORDER = "#543B12"   # alert count pill border

CLOSED_SILVER = "#B8BFC9"       # closed market session status & calm neutral indicators

FG = "#F8FAFC"                  # primary text: symbols, active prices, headings
FG_WHITE = "#FFFFFF"            # high-contrast white text on accent buttons / hover
FG_SECONDARY = "#E2E8F0"        # body labels, control labels
FG_SUBTLE = "#CBD5E1"           # secondary readable labels
MUTED = "#8E96A8"               # company names, PH/AH labels, WATCH tags
DIM = "#7C8496"                 # subdued metadata & timestamps
GREY = MUTED

# Backwards-compatible aliases
BG = SURFACE_SHELL
BG2 = SURFACE_CARD
BTN = SURFACE_CTRL
PRIO_COLORS = {
    "HIGH": RED_PILL_BG,
    "MEDIUM": AMBER_PILL_BG,
    "LOW": SURFACE_CTRL,
    "CUSTOM": ACCENT_PILL_BG,
}
TRANSPARENT_KEY = "#010203"     # colour made fully transparent on Windows (never used for text)

# ---------------------------------------------------------------------------
# Windows 11 Native Typography
# ---------------------------------------------------------------------------
UI_FONT = "Segoe UI"
MONO_FONT = "Cascadia Mono"
MONO_FONT_FALLBACK = "Consolas"

FONT = (UI_FONT, 10)
FONT_B = (UI_FONT, 10, "bold")
FONT_SM = (UI_FONT, 9)
FONT_SM_B = (UI_FONT, 9, "bold")
FONT_XS = (UI_FONT, 8)
FONT_XS_B = (UI_FONT, 8, "bold")
FONT_TITLE = (UI_FONT, 11, "bold")

_MONO_FAMILY_CACHE: Optional[str] = None


def resolve_mono_family(master: Optional[tk.Misc] = None) -> str:
    """Lazily resolve 'Cascadia Mono' with a safe 'Consolas' fallback (never creates a hidden Tk root)."""
    global _MONO_FAMILY_CACHE
    if _MONO_FAMILY_CACHE is not None:
        return _MONO_FAMILY_CACHE
    target = master if master is not None else getattr(tk, "_default_root", None)
    if target is None:
        return MONO_FONT
    try:
        families = {str(f).lower() for f in tkfont.families(target)}
    except tk.TclError:
        return MONO_FONT_FALLBACK
    if not families:
        return MONO_FONT
    _MONO_FAMILY_CACHE = MONO_FONT if MONO_FONT.lower() in families else MONO_FONT_FALLBACK
    return _MONO_FAMILY_CACHE


def ui_font(size: int = 10, bold: bool = False) -> tuple:
    return (UI_FONT, int(size), "bold") if bold else (UI_FONT, int(size))


def mono_font(size: int = 10, bold: bool = False, master: Optional[tk.Misc] = None) -> tuple:
    fam = resolve_mono_family(master)
    return (fam, int(size), "bold") if bold else (fam, int(size))


# ---------------------------------------------------------------------------
# Reusable Command Bento Primitives
# ---------------------------------------------------------------------------
BADGE_TONES: dict[str, tuple[str, str, str]] = {
    "hold": (ACCENT_PILL_BG, ACCENT_FG, ACCENT_PILL_BORDER),
    "accent": (ACCENT_PILL_BG, ACCENT_FG, ACCENT_PILL_BORDER),
    "buy": (GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER),
    "green": (GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER),
    "ok": (GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER),
    "sell": (RED_PILL_BG, RED, RED_PILL_BORDER),
    "high": (RED_PILL_BG, RED, RED_PILL_BORDER),
    "red": (RED_PILL_BG, RED, RED_PILL_BORDER),
    "error": (RED_PILL_BG, RED, RED_PILL_BORDER),
    "amber": (AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER),
    "warn": (AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER),
    "alert": (AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER),
    "medium": (AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER),
    "watch": (SURFACE_CTRL, MUTED, BORDER_CTRL),
    "neutral": (SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL),
    "low": (SURFACE_CTRL, MUTED, BORDER_CTRL),
}


def label(parent, text="", fg=FG, bold=False, **kw):
    return tk.Label(
        parent,
        text=text,
        bg=kw.pop("bg", BG),
        fg=fg,
        font=kw.pop("font", FONT_B if bold else FONT),
        anchor=kw.pop("anchor", "w"),
        **kw,
    )


def button(parent, text, cmd: Callable, **kw):
    bg = kw.pop("bg", BTN)
    fg = kw.pop("fg", FG)
    activebackground = kw.pop(
        "activebackground",
        ACCENT_BTN_HOVER if bg == ACCENT_BTN else SURFACE_HOVER,
    )
    activeforeground = kw.pop("activeforeground", FG_WHITE)
    padx = kw.pop("padx", 10)
    pady = kw.pop("pady", 4)
    font = kw.pop("font", FONT)
    image = kw.pop("image", None)
    compound = kw.pop("compound", None)
    extra = dict(kw)
    if image is not None:
        extra["image"] = image
        if compound is not None:
            extra["compound"] = compound
        elif text:
            extra["compound"] = "left"
    btn = tk.Button(
        parent,
        text=text,
        command=cmd,
        bg=bg,
        fg=fg,
        activebackground=activebackground,
        activeforeground=activeforeground,
        relief=extra.pop("relief", "flat"),
        bd=extra.pop("bd", 0),
        padx=padx,
        pady=pady,
        font=font,
        cursor=extra.pop("cursor", "hand2"),
        **extra,
    )
    if image is not None:
        btn._icon_ref = image
    return btn


def entry(parent, var: tk.StringVar, width=10, **kw):
    return tk.Entry(
        parent,
        textvariable=var,
        width=width,
        bg=kw.pop("bg", SURFACE_INSET),
        fg=kw.pop("fg", FG),
        insertbackground=kw.pop("insertbackground", FG),
        disabledbackground=kw.pop("disabledbackground", SURFACE_INSET),
        disabledforeground=kw.pop("disabledforeground", DIM),
        readonlybackground=kw.pop("readonlybackground", SURFACE_INSET),
        selectbackground=kw.pop("selectbackground", ACCENT_ACTIVE_BG),
        selectforeground=kw.pop("selectforeground", FG_WHITE),
        relief=kw.pop("relief", "flat"),
        bd=kw.pop("bd", 0),
        highlightthickness=kw.pop("highlightthickness", 1),
        highlightbackground=kw.pop("highlightbackground", BORDER_INSET),
        highlightcolor=kw.pop("highlightcolor", ACCENT),
        font=kw.pop("font", FONT),
        **kw,
    )


def styled_entry(
    parent,
    var: tk.StringVar,
    width: int = 16,
    *,
    mono: bool = False,
    font=None,
    **kw,
) -> tk.Entry:
    use_font = font if font is not None else (mono_font(10, master=parent) if mono else FONT)
    return tk.Entry(
        parent,
        textvariable=var,
        width=width,
        bg=kw.pop("bg", SURFACE_INSET),
        fg=kw.pop("fg", FG),
        insertbackground=kw.pop("insertbackground", FG),
        disabledbackground=kw.pop("disabledbackground", SURFACE_INSET),
        disabledforeground=kw.pop("disabledforeground", DIM),
        readonlybackground=kw.pop("readonlybackground", SURFACE_INSET),
        selectbackground=kw.pop("selectbackground", ACCENT_ACTIVE_BG),
        selectforeground=kw.pop("selectforeground", FG_WHITE),
        relief=kw.pop("relief", "flat"),
        bd=kw.pop("bd", 3),
        highlightthickness=kw.pop("highlightthickness", 1),
        highlightbackground=kw.pop("highlightbackground", BORDER_INSET),
        highlightcolor=kw.pop("highlightcolor", ACCENT),
        font=use_font,
        **kw,
    )


def check(parent, text, var: tk.BooleanVar, cmd: Optional[Callable] = None, **kw):
    bg = kw.pop("bg", BG)
    fg = kw.pop("fg", FG)
    return tk.Checkbutton(
        parent,
        text=text,
        variable=var,
        command=cmd,
        bg=bg,
        fg=fg,
        selectcolor=kw.pop("selectcolor", SURFACE_INSET),
        activebackground=kw.pop("activebackground", bg),
        activeforeground=kw.pop("activeforeground", fg),
        font=kw.pop("font", FONT),
        anchor=kw.pop("anchor", "w"),
        **kw,
    )


def menu(parent, var: tk.StringVar, values, cmd: Optional[Callable] = None, width=9):
    m = tk.OptionMenu(parent, var, *values, command=(lambda _v: cmd()) if cmd else None)
    m.config(
        bg=BTN,
        fg=FG,
        activebackground=SURFACE_HOVER,
        activeforeground=FG_WHITE,
        relief="flat",
        bd=0,
        highlightthickness=1,
        highlightbackground=BORDER_CTRL,
        highlightcolor=ACCENT,
        font=FONT,
        width=width,
    )
    m["menu"].config(
        bg=SURFACE_CARD,
        fg=FG,
        activebackground=ACCENT_ACTIVE_BG,
        activeforeground=FG_WHITE,
        font=FONT,
    )
    return m


def card_frame(
    parent,
    *,
    bg: Optional[str] = None,
    border: Optional[str] = None,
    padx: int = 12,
    pady: int = 10,
    quiet: bool = False,
    inset: bool = False,
    **kw,
) -> tk.Frame:
    if inset:
        def_bg, def_border = SURFACE_INSET, BORDER_INSET
    elif quiet:
        def_bg, def_border = SURFACE_QUIET, BORDER_QUIET
    else:
        def_bg, def_border = SURFACE_CARD, BORDER
    use_bg = bg if bg is not None else def_bg
    use_border = border if border is not None else def_border
    return tk.Frame(
        parent,
        bg=use_bg,
        padx=padx,
        pady=pady,
        highlightthickness=kw.pop("highlightthickness", 1),
        highlightbackground=kw.pop("highlightbackground", use_border),
        highlightcolor=kw.pop("highlightcolor", use_border),
        bd=kw.pop("bd", 0),
        **kw,
    )


def badge_label(
    parent,
    text: str,
    *,
    tone: str = "neutral",
    bg: Optional[str] = None,
    fg: Optional[str] = None,
    border: Optional[str] = None,
    font=None,
    padx: int = 6,
    pady: int = 1,
    **kw,
) -> tk.Label:
    t_bg, t_fg, t_border = BADGE_TONES.get(str(tone or "neutral").lower(), BADGE_TONES["neutral"])
    use_bg = bg if bg is not None else t_bg
    use_fg = fg if fg is not None else t_fg
    use_border = border if border is not None else t_border
    return tk.Label(
        parent,
        text=text,
        bg=use_bg,
        fg=use_fg,
        font=font if font is not None else FONT_XS_B,
        padx=padx,
        pady=pady,
        highlightthickness=kw.pop("highlightthickness", 1),
        highlightbackground=kw.pop("highlightbackground", use_border),
        highlightcolor=kw.pop("highlightcolor", use_border),
        bd=kw.pop("bd", 0),
        **kw,
    )


def pill_button(
    parent,
    text: str,
    cmd: Callable,
    *,
    active: bool = False,
    primary: bool = False,
    danger: bool = False,
    image=None,
    compound: Optional[str] = None,
    padx: int = 10,
    pady: int = 4,
    font=None,
    **kw,
) -> tk.Button:
    def _style_for(is_active: bool) -> tuple[str, str, str, str]:
        if primary:
            return ACCENT_BTN, FG_WHITE, ACCENT_BTN_HOVER, ACCENT
        if danger:
            return RED_PILL_BG, RED, "#451F24", RED_PILL_BORDER
        if is_active:
            return ACCENT_ACTIVE_BG, ACCENT_FG, "#242B52", ACCENT
        return SURFACE_CTRL, FG_SECONDARY, SURFACE_HOVER, BORDER_CTRL

    state = {"active": bool(active)}
    base_bg, base_fg, hover_bg, border_col = _style_for(state["active"])
    extra = dict(kw)
    opt_bg = extra.pop("bg", None)
    opt_fg = extra.pop("fg", None)
    use_bg = base_bg if opt_bg is None else opt_bg
    use_fg = base_fg if opt_fg is None else opt_fg
    use_hover_fg = "#FCA5A5" if danger else FG_WHITE
    use_active_fg = extra.pop("activeforeground", use_hover_fg)
    use_disabled_fg = extra.pop("disabledforeground", DIM)
    if image is not None:
        extra["image"] = image
        if compound is not None:
            extra["compound"] = compound
        elif text:
            extra["compound"] = "left"

    btn = tk.Button(
        parent,
        text=text,
        command=cmd,
        bg=use_bg,
        fg=use_fg,
        activebackground=extra.pop("activebackground", hover_bg),
        activeforeground=use_active_fg,
        disabledforeground=use_disabled_fg,
        relief="flat",
        bd=0,
        highlightthickness=extra.pop("highlightthickness", 1),
        highlightbackground=extra.pop("highlightbackground", border_col),
        highlightcolor=extra.pop("highlightcolor", border_col),
        padx=padx,
        pady=pady,
        font=font if font is not None else FONT_SM_B,
        cursor=extra.pop("cursor", "hand2"),
        **extra,
    )
    if image is not None:
        btn._icon_ref = image

    def _on_enter(_e=None):
        try:
            if str(btn.cget("state")) != "disabled":
                _b, _f, h_bg, _br = _style_for(state["active"])
                btn.config(bg=h_bg, fg=use_hover_fg)
        except tk.TclError:
            pass

    def _on_leave(_e=None):
        try:
            if str(btn.cget("state")) == "disabled":
                return
            b_bg, b_fg, _h, b_br = _style_for(state["active"])
            btn.config(bg=b_bg, fg=b_fg, highlightbackground=b_br, highlightcolor=b_br)
        except tk.TclError:
            pass

    def set_active(is_active: bool) -> None:
        state["active"] = bool(is_active)
        b_bg, b_fg, h_bg, b_br = _style_for(state["active"])
        try:
            btn.config(
                bg=b_bg,
                fg=b_fg,
                activebackground=h_bg,
                highlightbackground=b_br,
                highlightcolor=b_br,
            )
        except tk.TclError:
            pass

    btn.bind("<Enter>", _on_enter, add="+")
    btn.bind("<Leave>", _on_leave, add="+")
    btn.set_active = set_active
    return btn


def divider(
    parent,
    *,
    color: str = BORDER,
    orient: str = "horizontal",
    thickness: int = 1,
    **kw,
) -> tk.Frame:
    if str(orient).lower().startswith("v"):
        return tk.Frame(parent, bg=color, width=max(1, int(thickness)), bd=0, highlightthickness=0, **kw)
    return tk.Frame(parent, bg=color, height=max(1, int(thickness)), bd=0, highlightthickness=0, **kw)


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


class StockRowPopover:
    """Right-click Command Bento popover card showing Company Name + Day Range + Next Earnings + 2x2 actions."""

    _BAR_W = 220
    _BAR_H = 12
    _PAD_X = 4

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
        self._last_anchor_xy: Optional[tuple[int, int]] = None
        self._last_work_area_fn: Optional[Callable] = None
        self._lbl_title: Optional[tk.Label] = None
        self._lbl_pct: Optional[tk.Label] = None
        self._btn_close: Optional[tk.Button] = None
        self._range_card: Optional[tk.Frame] = None
        self._lbl_range_hdr: Optional[tk.Label] = None
        self._bar_canvas: Optional[tk.Canvas] = None
        self._bounds_row: Optional[tk.Frame] = None
        self._lbl_low: Optional[tk.Label] = None
        self._lbl_cur: Optional[tk.Label] = None
        self._lbl_high: Optional[tk.Label] = None
        self._earnings_box: Optional[tk.Frame] = None
        self._earnings_icon_lbl: Optional[tk.Label] = None
        self._earnings_icon_ref = None
        self._lbl_earnings: Optional[tk.Label] = None
        self._actions_sep: Optional[tk.Frame] = None
        self._actions_frame: Optional[tk.Frame] = None
        self._action_entries: list[tuple[str, Optional[Callable], tk.Misc]] = []
        self._last_range_info: Optional[dict] = None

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
            return bool(
                (user32.GetAsyncKeyState(0x01) & 0x8000)
                or (user32.GetAsyncKeyState(0x02) & 0x8000)
                or (user32.GetAsyncKeyState(0x04) & 0x8000)
            )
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
        from ui.icons import get_icon

        w = self.win = tk.Toplevel(self.master, bg=BORDER)
        w.withdraw()
        w.overrideredirect(True)
        try:
            w.attributes("-topmost", True)
        except tk.TclError:
            pass
        w.bind("<Escape>", lambda _e: self.hide())
        w.bind("<FocusOut>", self._on_focus_out)

        card = tk.Frame(w, bg=SURFACE_SHELL, padx=10, pady=9)
        card.pack(padx=1, pady=1)

        # Enforce crisp ~260px Command Bento popover width
        tk.Frame(card, bg=SURFACE_SHELL, width=238, height=1).pack(fill="x")

        top = tk.Frame(card, bg=SURFACE_SHELL)
        top.pack(fill="x", pady=(0, 6))
        self._lbl_title = tk.Label(top, text="", bg=SURFACE_SHELL, fg=FG, font=FONT_SM_B, anchor="w")
        self._lbl_title.pack(side="left")

        ico_x = get_icon("x", tone="muted", size=12, master=w)
        ico_x_hov = get_icon("x", tone="white", size=12, master=w)
        btn_x = tk.Button(
            top,
            text="",
            image=ico_x,
            command=self.hide,
            bg=SURFACE_SHELL,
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

        def _on_x_leave(_e, b=btn_x):
            try:
                b.config(image=b._icon_ref, bg=SURFACE_SHELL)
            except tk.TclError:
                pass

        btn_x.bind("<Enter>", _on_x_enter)
        btn_x.bind("<Leave>", _on_x_leave)
        btn_x.pack(side="right", padx=(6, 0))
        self._btn_close = btn_x

        self._lbl_pct = tk.Label(
            top,
            text="",
            bg=ACCENT_PILL_BG,
            fg=ACCENT_FG,
            font=mono_font(8, bold=True, master=w),
            padx=5,
            pady=1,
            highlightthickness=1,
            highlightbackground=ACCENT_PILL_BORDER,
            highlightcolor=ACCENT_PILL_BORDER,
        )
        self._lbl_pct.pack(side="right", padx=(8, 0))

        # Day Range / PH Range elevated card
        self._range_card = tk.Frame(
            card,
            bg=SURFACE_CARD,
            padx=9,
            pady=7,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
        )
        self._range_card.pack(fill="x", pady=(0, 6))

        range_top = tk.Frame(self._range_card, bg=SURFACE_CARD)
        range_top.pack(fill="x", pady=(0, 4))
        self._lbl_range_hdr = tk.Label(range_top, text="Day Range", bg=SURFACE_CARD, fg=MUTED, font=FONT_XS, anchor="w")
        self._lbl_range_hdr.pack(side="left")
        self._lbl_cur = tk.Label(
            range_top, text="", bg=SURFACE_CARD, fg=FG_WHITE, font=mono_font(9, bold=True, master=w), anchor="e"
        )
        self._lbl_cur.pack(side="right")

        self._bar_canvas = tk.Canvas(
            self._range_card, width=self._BAR_W, height=self._BAR_H, bg=SURFACE_CARD, highlightthickness=0, bd=0
        )
        self._bar_canvas.pack(fill="x", pady=(0, 3))
        self._bar_canvas.bind("<Configure>", lambda _e: self._redraw_range_bar())

        self._bounds_row = tk.Frame(self._range_card, bg=SURFACE_CARD)
        self._bounds_row.pack(fill="x")
        self._lbl_low = tk.Label(self._bounds_row, text="", bg=SURFACE_CARD, fg=MUTED, font=mono_font(8, master=w), anchor="w")
        self._lbl_low.pack(side="left")
        self._lbl_high = tk.Label(self._bounds_row, text="", bg=SURFACE_CARD, fg=MUTED, font=mono_font(8, master=w), anchor="e")
        self._lbl_high.pack(side="right")

        # Next Earnings inset strip (packed dynamically when earnings_text is present)
        self._earnings_box = tk.Frame(
            card,
            bg=SURFACE_INSET,
            padx=8,
            pady=5,
            highlightthickness=1,
            highlightbackground=BORDER_INSET,
            highlightcolor=BORDER_INSET,
        )
        ico_cal = get_icon("calendar", tone="accent_fg", size=12, master=w)
        self._earnings_icon_ref = ico_cal
        self._earnings_icon_lbl = tk.Label(self._earnings_box, image=ico_cal, bg=SURFACE_INSET, bd=0)
        self._earnings_icon_lbl.pack(side="left", padx=(0, 6))
        self._lbl_earnings = tk.Label(
            self._earnings_box,
            text="",
            bg=SURFACE_INSET,
            fg=FG_SECONDARY,
            font=FONT_XS_B,
            anchor="w",
            justify="left",
        )

        self._actions_sep = tk.Frame(card, bg=BORDER, height=1)
        self._actions_sep.pack(fill="x", pady=(2, 6))

        self._actions_frame = tk.Frame(card, bg=SURFACE_SHELL)
        self._actions_frame.pack(fill="x")

    def _populate_header(
        self,
        symbol: str,
        price,
        day_low,
        day_high,
        company_name: str = "",
        range_label: str = "Day Range",
        earnings_text: str = "",
    ) -> None:
        self._ensure_win()
        cname = " ".join(str(company_name or "").split())
        if cname.upper() == str(symbol or "").strip().upper():
            cname = ""
        title_base = f"{symbol} · {_cap_title_name(cname, 22)}" if cname else ""
        is_ph = str(range_label or "").strip().upper().startswith("PH")
        lbl_txt = str(range_label or "Day Range").strip() or "Day Range"
        info = format_day_range_info(price, day_low, day_high)
        if info is None:
            if title_base:
                self._lbl_title.config(text=title_base, fg=FG)
                self._lbl_pct.config(
                    text="No PH" if is_ph else "—",
                    bg=SURFACE_CTRL,
                    fg=MUTED,
                    highlightbackground=BORDER_CTRL,
                    highlightcolor=BORDER_CTRL,
                )
            else:
                unavail = "PH range unavailable" if is_ph else "Day range unavailable"
                self._lbl_title.config(text=f"{symbol} · {unavail}", fg=MUTED)
                self._lbl_pct.config(
                    text="—",
                    bg=SURFACE_CTRL,
                    fg=MUTED,
                    highlightbackground=BORDER_CTRL,
                    highlightcolor=BORDER_CTRL,
                )
            if self._bar_canvas.winfo_manager():
                self._bar_canvas.pack_forget()
            if self._bounds_row.winfo_manager():
                self._bounds_row.pack_forget()
            if self._range_card.winfo_manager():
                self._range_card.pack_forget()
            self._last_range_info = None
        else:
            before_w = (
                self._earnings_box
                if self._earnings_box.winfo_manager()
                else (self._actions_sep if self._actions_sep.winfo_manager() else None)
            )
            before_kw = {"before": before_w} if before_w is not None else {}
            if not self._range_card.winfo_manager():
                self._range_card.pack(fill="x", pady=(0, 6), **before_kw)
            if not self._bar_canvas.winfo_manager():
                self._bar_canvas.pack(fill="x", pady=(0, 3))
            if not self._bounds_row.winfo_manager():
                self._bounds_row.pack(fill="x")
            self._lbl_title.config(text=title_base or f"{symbol} · {lbl_txt}", fg=FG)
            pct_base = "Flat" if info["pct"] is None else f"{info['pct']}%"
            self._lbl_pct.config(
                text=f"PH · {pct_base}" if (is_ph and title_base) else pct_base,
                bg=ACCENT_PILL_BG,
                fg=ACCENT_FG,
                highlightbackground=ACCENT_PILL_BORDER,
                highlightcolor=ACCENT_PILL_BORDER,
            )
            self._lbl_range_hdr.config(text=lbl_txt)
            self._lbl_low.config(text=f"L ${info['low']:.2f}")
            self._lbl_cur.config(text="" if info["price"] is None else f"${info['price']:.2f}")
            self._lbl_high.config(text=f"H ${info['high']:.2f}")

            self._last_range_info = info
            self._redraw_range_bar()

        e_txt = " ".join(str(earnings_text or "").split())
        if e_txt:
            self._lbl_earnings.config(text=e_txt, fg=FG_SECONDARY)
            e_before_kw = {"before": self._actions_sep} if self._actions_sep.winfo_manager() else {}
            if not self._earnings_box.winfo_manager():
                self._earnings_box.pack(fill="x", pady=(0, 6), **e_before_kw)
            if not self._lbl_earnings.winfo_manager():
                self._lbl_earnings.pack(side="left", fill="x", expand=True)
        else:
            if self._lbl_earnings.winfo_manager():
                self._lbl_earnings.pack_forget()
            if self._earnings_box.winfo_manager():
                self._earnings_box.pack_forget()

    def _populate_actions(self, actions, grid_actions=()) -> None:
        from ui.icons import get_icon

        for ch in list(self._actions_frame.winfo_children()):
            ch.destroy()
        self._action_entries = []
        g_items = list(grid_actions or ())
        items = list(actions or ())
        if not g_items and not items:
            if self._actions_sep.winfo_manager():
                self._actions_sep.pack_forget()
            if self._actions_frame.winfo_manager():
                self._actions_frame.pack_forget()
            return
        if not self._actions_sep.winfo_manager():
            self._actions_sep.pack(fill="x", pady=(2, 6))
        if not self._actions_frame.winfo_manager():
            self._actions_frame.pack(fill="x")

        if g_items:
            grid = tk.Frame(self._actions_frame, bg=SURFACE_SHELL)
            grid.pack(fill="x")
            grid.columnconfigure(0, weight=1, uniform="pop_act")
            grid.columnconfigure(1, weight=1, uniform="pop_act")
            for idx, raw in enumerate(g_items):
                if isinstance(raw, dict):
                    text = str(raw.get("label", ""))
                    cb = raw.get("cmd")
                    icon_name = raw.get("icon")
                    highlight = bool(raw.get("highlight", False))
                else:
                    text = str(raw[0])
                    cb = raw[1]
                    icon_name = raw[2] if len(raw) > 2 else None
                    highlight = bool(raw[3]) if len(raw) > 3 else False

                base_bg = ACCENT_ACTIVE_BG if highlight else SURFACE_CARD
                hover_bg = "#242B52" if highlight else SURFACE_HOVER
                base_fg = FG_WHITE if highlight else FG_SECONDARY
                border_col = ACCENT if highlight else BORDER

                ico = get_icon(icon_name, tone="white" if highlight else "muted", size=12, master=self.win) if icon_name else None
                btn_kw = {"image": ico, "compound": "left"} if ico is not None else {}

                def _on_click(fn=cb):
                    self.hide()
                    if callable(fn):
                        fn()

                tile = tk.Button(
                    grid,
                    text=(f" {text}" if ico is not None else text),
                    command=_on_click,
                    bg=base_bg,
                    fg=base_fg,
                    activebackground=hover_bg,
                    activeforeground=FG_WHITE,
                    relief="flat",
                    bd=0,
                    highlightthickness=1,
                    highlightbackground=border_col,
                    highlightcolor=border_col,
                    anchor="w",
                    padx=8,
                    pady=6,
                    font=FONT_XS_B,
                    cursor="hand2",
                    **btn_kw,
                )
                if ico is not None:
                    tile._icon_ref = ico

                def _on_tile_enter(_e, b=tile, hbg=hover_bg):
                    try:
                        b.config(bg=hbg, fg=FG_WHITE)
                    except tk.TclError:
                        pass

                def _on_tile_leave(_e, b=tile, bbg=base_bg, bfg=base_fg):
                    try:
                        b.config(bg=bbg, fg=bfg)
                    except tk.TclError:
                        pass

                tile.bind("<Enter>", _on_tile_enter)
                tile.bind("<Leave>", _on_tile_leave)
                r_idx, c_idx = divmod(idx, 2)
                tile.grid(
                    row=r_idx,
                    column=c_idx,
                    sticky="ew",
                    padx=(0, 3) if c_idx == 0 else (3, 0),
                    pady=(0, 5) if r_idx == 0 else (0, 0),
                )
                self._action_entries.append((text, cb, tile))

        if g_items and items:
            sep = tk.Frame(self._actions_frame, bg=BORDER, height=1)
            sep.pack(fill="x", pady=(6, 4))

        for item in items:
            if item is None:
                sep = tk.Frame(self._actions_frame, bg=BORDER, height=1)
                sep.pack(fill="x", pady=4)
                self._action_entries.append(("---", None, sep))
                continue
            icon_name = None
            if len(item) >= 3:
                text, cb, icon_name = item[0], item[1], item[2]
            else:
                text, cb = item[0], item[1]
            ico = get_icon(icon_name, tone="muted", size=12, master=self.win) if icon_name else None
            lbl_kw = {"image": ico, "compound": "left"} if ico is not None else {}
            lbl = tk.Label(
                self._actions_frame,
                text=(f"  {text}" if ico is not None else text),
                bg=SURFACE_SHELL,
                fg=FG_SECONDARY,
                font=FONT_SM,
                anchor="w",
                padx=8,
                pady=5,
                cursor="hand2",
                **lbl_kw,
            )
            if ico is not None:
                lbl._icon_ref = ico
            lbl.pack(fill="x")

            def _on_row_enter(_e, w=lbl):
                try:
                    w.config(bg=SURFACE_HOVER, fg=FG_WHITE)
                except tk.TclError:
                    pass

            def _on_row_leave(_e, w=lbl):
                try:
                    w.config(bg=SURFACE_SHELL, fg=FG_SECONDARY)
                except tk.TclError:
                    pass

            lbl.bind("<Enter>", _on_row_enter)
            lbl.bind("<Leave>", _on_row_leave)

            def _on_row_click(_e, fn=cb):
                self.hide()
                if callable(fn):
                    fn()
                return "break"

            lbl.bind("<Button-1>", _on_row_click)
            self._action_entries.append((text, cb, lbl))

    def _position_within_work_area(self, x_root: int, y_root: int, work_area_fn=None) -> None:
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

    def _reset_close_btn(self) -> None:
        btn = self._btn_close
        if btn is not None:
            try:
                if btn.winfo_exists():
                    btn.config(image=btn._icon_ref, bg=SURFACE_SHELL)
            except (tk.TclError, AttributeError):
                pass

    def _redraw_range_bar(self) -> None:
        c = self._bar_canvas
        info = self._last_range_info
        if c is None or info is None:
            return
        try:
            if not c.winfo_exists():
                return
            c.delete("all")
            bar_w = max(self._BAR_W, int(c.winfo_width() or 0))
            r = 4
            pad = max(self._PAD_X, r + 2)
            x1 = pad
            x2 = max(x1 + 1, bar_w - pad)
            mid_y = self._BAR_H // 2
            dot_x = x1 + info["frac"] * (x2 - x1)
            c.create_rectangle(x1, mid_y - 2, x2, mid_y + 2, fill=BORDER, outline="")
            if dot_x > x1:
                c.create_rectangle(x1, mid_y - 2, dot_x, mid_y + 2, fill=ACCENT, outline="")
            c.create_oval(dot_x - r, mid_y - r, dot_x + r, mid_y + r, fill=FG, outline=ACCENT, width=1.5)
        except tk.TclError:
            pass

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
        grid_actions=(),
        work_area_fn=None,
        company_name: str = "",
        range_label: str = "Day Range",
        earnings_text: str = "",
    ) -> None:
        try:
            self._cancel_focus_job()
            self.symbol = symbol
            self._last_anchor_xy = (int(x_root), int(y_root))
            self._last_work_area_fn = work_area_fn
            self._populate_header(
                symbol, price, day_low, day_high,
                company_name=company_name, range_label=range_label,
                earnings_text=earnings_text,
            )
            self._reset_close_btn()
            self._populate_actions(actions, grid_actions=grid_actions)
            self._position_within_work_area(int(x_root), int(y_root), work_area_fn)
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
        earnings_text: str = "",
    ) -> None:
        if not self.is_open or self.symbol != symbol:
            return
        try:
            self._populate_header(
                symbol, price, day_low, day_high,
                company_name=company_name, range_label=range_label,
                earnings_text=earnings_text,
            )
            if self._last_anchor_xy is not None:
                self._position_within_work_area(
                    self._last_anchor_xy[0], self._last_anchor_xy[1], self._last_work_area_fn
                )
        except tk.TclError:
            pass

    def hide(self) -> None:
        self._cancel_focus_job()
        self._cancel_outside_click_job()
        self._reset_close_btn()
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
