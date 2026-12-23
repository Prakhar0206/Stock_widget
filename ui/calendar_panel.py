"""Unified 2-Week Earnings & US/India IPO Calendar panel and pop-out window."""
from __future__ import annotations

import tkinter as tk
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from market_clock import ET, holidays_for_year, utcnow
from providers.calendar_feeds import (
    CalendarDayEvent,
    CalendarSnapshot,
    EarningsItem,
    IpoItem,
    collect_calendar_events,
    format_compact_money,
    india_ipo_day_progress,
    two_week_bounds,
    two_week_grid_dates,
)
from ui.common import (
    ACCENT,
    AMBER,
    BG,
    BG2,
    BTN,
    DIM,
    FG,
    FONT,
    FONT_B,
    GREEN,
    GREY,
    MUTED,
    RED,
    button,
    set_transient_if_mapped,
)

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

# Surface & border palette layered cleanly over ui.common dark theme
_BAR_BG = "#242428"
_TILE_BG = "#27272B"
_TILE_HOVER = "#30343C"
_TILE_SEL_BG = "#1E3A5F"
_TILE_HOL_BG = "#212125"
_TILE_WKND_BG = "#1D1D21"
_TILE_BORDER = "#3A3A42"
_TILE_SEL_BORDER = "#60A5FA"
_CARD_BG = "#2A2A2F"
_CARD_HOVER = "#32333A"
_CARD_EXP_BG = "#232A34"
_CARD_EXP_BORDER = "#3B82F6"
_CARD_BORDER = "#383840"
_PILL_OFF_BG = "#2F2F35"
_PILL_OFF_HOVER = "#3C3C44"
_BLUE_SOFT = "#60A5FA"
_BLUE_BADGE_BG = "#172F4F"
_GREEN_BADGE_BG = "#123822"
_AMBER_BADGE_BG = "#452A06"
_RED_BADGE_BG = "#3D1D1D"
_NEUTRAL_BADGE_BG = "#313640"

_FONT_SM = ("Segoe UI", 8)
_FONT_SM_B = ("Segoe UI", 8, "bold")
_FONT_XS = ("Segoe UI", 7)
_FONT_XS_B = ("Segoe UI", 7, "bold")
_FONT_TITLE = ("Segoe UI", 10, "bold")
_FONT_CARD = ("Segoe UI", 9)
_FONT_CARD_B = ("Segoe UI", 9, "bold")
_FONT_MONO_SM = ("Consolas", 8)

_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_HOUR_SHORT = {"bmo": "BMO", "amc": "AMC", "dmh": "DMH"}
_HOUR_LONG = {
    "bmo": "Before Market Open (BMO)",
    "amc": "After Market Close (AMC)",
    "dmh": "During Market Hours (DMH)",
}
_DEFAULT_PREFS = {
    "type_filter": "all",
    "earnings_scope": "major",
    "ipo_region": "all",
    "india_board": "all",
    "view_mode": "day",
}


def _to_date_et(raw) -> date:
    if isinstance(raw, datetime):
        dt = raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw
        return dt.astimezone(ET).date()
    if isinstance(raw, date):
        return raw
    return utcnow().astimezone(ET).date()


def _default_weekday(d: date) -> date:
    """Return `d` if Mon-Fri, otherwise the upcoming Monday."""
    if d.weekday() >= 5:
        return d + timedelta(days=7 - d.weekday())
    return d


def _parse_iso_date(iso: str) -> Optional[date]:
    s = str(iso or "").strip()[:10]
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _fmt_short_date(d: date, with_month: bool = True) -> str:
    if with_month:
        return f"{d.strftime('%b')} {d.day}"
    return str(d.day)


def _fmt_day_header(d: date) -> str:
    return f"{d.strftime('%a')} {d.strftime('%b')} {d.day}"


def _fmt_full_date(iso: str) -> str:
    d = _parse_iso_date(iso)
    if d is None:
        return "—"
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}, {d.year}"


def _fmt_range_label(start: date, end: date) -> str:
    if start.year == end.year and start.month == end.month:
        return f"{start.strftime('%b')} {start.day} – {end.day}"
    return f"{start.strftime('%b')} {start.day} – {end.strftime('%b')} {end.day}"


def _fmt_eps(val: Optional[float]) -> str:
    if val is None:
        return ""
    sign = "-" if val < 0 else ""
    return f"{sign}${abs(val):.2f}"


def _fmt_shares_clean(val: Optional[float]) -> str:
    if val is None or val <= 0:
        return "—"
    if val >= 1_000_000:
        s = f"{val / 1_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{s}M"
    if val >= 1000:
        return f"{int(round(val)):,}"
    return f"{val:g}"


def _fmt_inr(val: Optional[float]) -> str:
    if val is None or val <= 0:
        return "—"
    if val >= 1000:
        return f"₹{int(round(val)):,}"
    return f"₹{val:g}"


def _fmt_sub_times(val: Optional[float]) -> str:
    if val is None or val <= 0:
        return ""
    if val >= 100:
        return f"{val:.0f}x"
    s = f"{val:.2f}".rstrip("0").rstrip(".")
    return f"{s}x"


def _bind_click_recursive(widget: tk.Misc, handler: Callable, *, skip: Optional[set] = None) -> None:
    if skip and widget in skip:
        return
    widget.bind("<Button-1>", handler, add="+")
    try:
        widget.configure(cursor="hand2")
    except tk.TclError:
        pass
    for ch in widget.winfo_children():
        _bind_click_recursive(ch, handler, skip=skip)


def _bind_wheel_recursive(widget: tk.Misc, handler: Callable) -> None:
    widget.bind("<MouseWheel>", handler, add="+")
    widget.bind("<Button-4>", handler, add="+")
    widget.bind("<Button-5>", handler, add="+")
    for ch in widget.winfo_children():
        _bind_wheel_recursive(ch, handler)


def _wheel_delta(event) -> int:
    num = getattr(event, "num", None)
    if num == 4:
        return -1
    if num == 5:
        return 1
    delta = int(getattr(event, "delta", 0) or 0)
    if delta == 0:
        return 0
    return -1 if delta > 0 else 1


def _pill_button(
    parent: tk.Misc,
    text: str,
    command: Callable,
    *,
    active: bool = False,
    active_bg: str = ACCENT,
    active_fg: str = "#FFFFFF",
    bg: str = _PILL_OFF_BG,
    fg: str = MUTED,
    font=_FONT_SM,
    padx: int = 7,
    pady: int = 2,
) -> tk.Button:
    use_bg = active_bg if active else bg
    use_fg = active_fg if active else fg
    use_font = _FONT_SM_B if active else font
    hover_bg = "#2563EB" if (active and active_bg == ACCENT) else (_PILL_OFF_HOVER if not active else active_bg)
    return tk.Button(
        parent,
        text=text,
        command=command,
        bg=use_bg,
        fg=use_fg,
        activebackground=hover_bg,
        activeforeground="#FFFFFF",
        relief="flat",
        bd=0,
        highlightthickness=0,
        padx=padx,
        pady=pady,
        font=use_font,
        cursor="hand2",
    )


def _badge_label(
    parent: tk.Misc,
    text: str,
    *,
    bg: str = _NEUTRAL_BADGE_BG,
    fg: str = FG,
    font=_FONT_XS_B,
    padx: int = 5,
    pady: int = 1,
) -> tk.Label:
    return tk.Label(parent, text=text, bg=bg, fg=fg, font=font, padx=padx, pady=pady)


def _us_holidays_for_dates(dates: list[date], ctrl) -> set[date]:
    years = {d.year for d in dates}
    hols: set[date] = set()
    for y in years:
        hols.update(holidays_for_year(y))
    extra = getattr(getattr(ctrl, "calendar", None), "holidays", None)
    if extra:
        hols.update(extra)
    return hols


def _ipo_status_style(
    ipo: IpoItem,
    day_role: str = "",
    *,
    event_date: str = "",
    today_iso: str = "",
) -> tuple[str, str, str]:
    """Return (label_text, bg, fg) for an IPO status/role badge."""
    role = (day_role or "").lower()
    st = (ipo.status or "").strip().lower()
    ev_d = str(event_date or "")[:10]
    td_d = str(today_iso or "")[:10]
    if ipo.country == "IN" and role in ("in_open", "in_active", "in_close"):
        prog = india_ipo_day_progress(ipo, ev_d)
        day_prefix = f"DAY {prog[0]}" if prog is not None else ""
        still_open_today = bool(
            td_d and ipo.close_date and ipo.close_date >= td_d and ipo.open_date and ipo.open_date <= td_d
        )
        if role == "in_close":
            if td_d and ev_d != td_d:
                if ev_d and ev_d < td_d:
                    lbl = f"{day_prefix} · CLOSED" if day_prefix else "CLOSED"
                else:
                    lbl = f"{day_prefix} · CLOSES" if day_prefix else "CLOSES"
                return lbl, _AMBER_BADGE_BG, AMBER
            lbl = f"{day_prefix} · LAST DAY" if day_prefix else "CLOSES TODAY"
            return lbl, _AMBER_BADGE_BG, AMBER
        if role == "in_open":
            if td_d and ev_d and ev_d > td_d:
                lbl = f"{day_prefix} · OPENS" if day_prefix else "OPENS"
                return lbl, _GREEN_BADGE_BG, GREEN
            if td_d and ev_d and ev_d < td_d:
                lbl = day_prefix or "OPEN"
                if still_open_today:
                    return lbl, _GREEN_BADGE_BG, GREEN
                return lbl, _NEUTRAL_BADGE_BG, "#CBD5E1"
            lbl = f"{day_prefix} · OPEN" if day_prefix else "OPEN"
            return lbl, _GREEN_BADGE_BG, GREEN
        if role == "in_active":
            if td_d and ev_d == td_d:
                lbl = f"{day_prefix} · OPEN" if day_prefix else "OPEN"
                return lbl, _GREEN_BADGE_BG, GREEN
            if td_d and ev_d and ev_d > td_d:
                lbl = day_prefix or "ONGOING"
                return lbl, _GREEN_BADGE_BG, "#86EFAC"
            lbl = day_prefix or "OPEN"
            if still_open_today:
                return lbl, _GREEN_BADGE_BG, "#86EFAC"
            return lbl, _NEUTRAL_BADGE_BG, "#CBD5E1"
    if role == "in_listing":
        return "LISTING", _BLUE_BADGE_BG, _BLUE_SOFT
    if st == "open":
        return "OPEN", _GREEN_BADGE_BG, GREEN
    if st == "listed":
        return "LISTED", _GREEN_BADGE_BG, GREEN
    if st == "priced":
        return "PRICED", _BLUE_BADGE_BG, "#93C5FD"
    if st in ("withdrawn", "closed"):
        return st.upper(), _RED_BADGE_BG, RED
    if st in ("expected", "upcoming", "filed"):
        return st.upper(), _NEUTRAL_BADGE_BG, "#CBD5E1"
    return (st.upper() or "IPO"), _NEUTRAL_BADGE_BG, "#CBD5E1"


def _collapsed_earnings_text(ev: CalendarDayEvent) -> str:
    item = ev.earnings
    assert item is not None
    parts: list[str] = []
    head = f"★ {item.symbol}" if ev.in_watchlist else item.symbol
    if item.company_name and item.company_name.strip().upper() != item.symbol.upper():
        cname = item.company_name.strip()
        if len(cname) > 22:
            cname = cname[:21] + "…"
        head = f"{head} · {cname}"
    parts.append(head)
    hr = _HOUR_SHORT.get((item.hour or "").lower(), "")
    if hr:
        parts.append(hr)
    if item.eps_actual is not None:
        if item.eps_estimate is not None:
            parts.append(f"Act {_fmt_eps(item.eps_actual)} (Est {_fmt_eps(item.eps_estimate)})")
        else:
            parts.append(f"Act {_fmt_eps(item.eps_actual)}")
    elif item.eps_estimate is not None:
        parts.append(f"Est {_fmt_eps(item.eps_estimate)}")
    return " · ".join(parts)


def _collapsed_ipo_text(ev: CalendarDayEvent, *, today_iso: str = "") -> tuple[str, str, str, str]:
    """Return (prefix_badge_text, badge_bg, badge_fg, rest_text)."""
    ipo = ev.ipo
    assert ipo is not None
    badge_txt, badge_bg, badge_fg = _ipo_status_style(
        ipo, ev.day_role, event_date=ev.event_date, today_iso=today_iso,
    )
    parts: list[str] = []
    name = ipo.name.strip()
    if len(name) > 26:
        name = name[:25] + "…"
    if ipo.country == "US":
        title = f"{name} ({ipo.symbol})" if ipo.symbol else name
        parts.append(title)
        if ipo.price_range:
            parts.append(ipo.price_range)
        size = ipo.issue_size_text or format_compact_money(ipo.deal_value, "$")
        if size:
            parts.append(size)
    else:
        if ipo.board and not name.lower().endswith(ipo.board.lower()):
            title = f"{name} ({ipo.board})"
        else:
            title = name
        parts.append(title)
        if ipo.price_range:
            parts.append(ipo.price_range)
        sub = _fmt_sub_times(ipo.subscription_times)
        if sub:
            parts.append(sub)
        elif ipo.issue_size_text:
            parts.append(ipo.issue_size_text)
    return badge_txt, badge_bg, badge_fg, " · ".join(parts)


class CalendarPanel(tk.Frame):
    """Unified 2-Week Earnings & US/India IPO Calendar view (in-place or pop-out)."""

    def __init__(
        self,
        parent: tk.Misc,
        ctrl,
        *,
        on_back: Callable,
        on_popout: Optional[Callable] = None,
        on_open_chart: Optional[Callable[[str], None]] = None,
        on_edit_stock: Optional[Callable[[str], None]] = None,
        on_add_stock: Optional[Callable[[str], None]] = None,
        now_fn: Callable = utcnow,
        is_popout: bool = False,
    ):
        super().__init__(parent, bg=BG)
        self.ctrl = ctrl
        self._on_back = on_back
        self._on_popout = on_popout
        self._on_open_chart = on_open_chart
        self._on_edit_stock = on_edit_stock
        self._on_add_stock = on_add_stock
        self._now_fn = now_fn
        self._is_popout = bool(is_popout)

        today = _to_date_et(self._now_fn())
        self.week_offset: int = 0
        self.selected_date: str = today.isoformat()
        self._expanded_ids: set[str] = set()
        self._refreshing: bool = False
        self._destroyed: bool = False
        self._after_jobs: list[str] = []
        self._url_error: str = ""
        self._snapshot: Optional[CalendarSnapshot] = None
        self._last_rendered_key: Optional[tuple[str, str, int]] = None
        self._last_filter_sig: Optional[tuple] = None

        # Publicly inspectable widget references
        self.day_tiles: dict[str, tk.Frame] = {}
        self._tile_meta: dict[str, dict] = {}
        self.event_cards: dict[str, tk.Frame] = {}
        self._card_handles: dict[str, dict] = {}
        self.tile_summaries: dict[str, list[str]] = {}
        self._events_by_date: dict[str, list[CalendarDayEvent]] = {}

        self._build_shell()
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh()

    @property
    def expanded_ids(self) -> frozenset[str]:
        return frozenset(self._expanded_ids)

    @property
    def view_mode(self) -> str:
        return self._get_prefs().get("view_mode", "day")

    # ------------------------------------------------------------- helpers
    def _today(self) -> date:
        return _to_date_et(self._now_fn())

    def _get_prefs(self) -> dict:
        raw = {}
        getter = getattr(self.ctrl, "get_calendar_prefs", None)
        if callable(getter):
            try:
                raw = dict(getter() or {})
            except Exception:
                raw = {}
        out = dict(_DEFAULT_PREFS)
        for k, v in raw.items():
            if k in out and v is not None:
                out[k] = str(v).strip().lower()
        if out["type_filter"] not in ("all", "earnings", "ipo"):
            out["type_filter"] = "all"
        if out["earnings_scope"] not in ("watchlist", "major", "all"):
            out["earnings_scope"] = "major"
        if out["ipo_region"] not in ("all", "us", "in"):
            out["ipo_region"] = "all"
        if out["india_board"] not in ("all", "mainboard", "sme"):
            out["india_board"] = "all"
        if out["view_mode"] not in ("day", "list"):
            out["view_mode"] = "day"
        return out

    def _update_prefs(self, patch: dict) -> None:
        setter = getattr(self.ctrl, "set_calendar_prefs", None)
        if callable(setter):
            try:
                setter(dict(patch))
            except Exception:
                pass
        self.refresh()

    def _watchlist_symbols(self) -> set[str]:
        wl = getattr(self.ctrl, "wl", None)
        syms = getattr(wl, "symbols", None) or ()
        out: set[str] = set()
        for s in syms:
            sym = getattr(s, "symbol", s)
            if sym:
                out.add(str(sym).strip().upper())
        return out

    def _schedule_after(self, ms: int, fn: Callable) -> None:
        if self._destroyed:
            return
        try:
            job = self.after(int(ms), fn)
            self._after_jobs.append(job)
        except tk.TclError:
            pass

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            self._destroyed = True
            self._cancel_jobs()

    def _cancel_jobs(self) -> None:
        jobs, self._after_jobs = self._after_jobs, []
        for j in jobs:
            try:
                self.after_cancel(j)
            except Exception:
                pass

    def cleanup(self) -> None:
        self._destroyed = True
        self._cancel_jobs()

    # ------------------------------------------------------------ UI shell
    def _build_shell(self) -> None:
        # 1. Top Header Bar
        self._hdr = tk.Frame(self, bg=_BAR_BG, padx=10, pady=7)
        self._hdr.pack(fill="x")

        hdr_left = tk.Frame(self._hdr, bg=_BAR_BG)
        hdr_left.pack(side="left")

        if not self._is_popout:
            self.btn_back = button(
                hdr_left, "← Stocks", self._handle_back, bg=BTN, padx=8, pady=3, font=_FONT_SM_B,
            )
            self.btn_back.pack(side="left", padx=(0, 8))
        else:
            self.btn_back = None

        tk.Label(hdr_left, text="📅 2-Week Calendar", bg=_BAR_BG, fg=FG, font=_FONT_TITLE).pack(side="left")
        self.lbl_demo_badge = _badge_label(hdr_left, "DEMO", bg=_AMBER_BADGE_BG, fg=AMBER, font=_FONT_XS_B)
        # packed dynamically in refresh() when snapshot.is_demo is True

        hdr_right = tk.Frame(self._hdr, bg=_BAR_BG)
        hdr_right.pack(side="right")

        self.btn_prev = button(hdr_right, "◀", lambda: self.step_weeks(-1), bg=_PILL_OFF_BG, padx=6, pady=2, font=_FONT_SM_B)
        self.btn_prev.pack(side="left")

        self.lbl_range = tk.Label(hdr_right, text="", bg=_BAR_BG, fg=FG, font=_FONT_SM_B, padx=6)
        self.lbl_range.pack(side="left")

        self.btn_next = button(hdr_right, "▶", lambda: self.step_weeks(1), bg=_PILL_OFF_BG, padx=6, pady=2, font=_FONT_SM_B)
        self.btn_next.pack(side="left")

        self.btn_today = button(hdr_right, "Today", self.go_today, bg=_PILL_OFF_BG, padx=7, pady=2, font=_FONT_SM)
        self.btn_today.pack(side="left", padx=(6, 0))

        self.btn_refresh = button(hdr_right, "↻", self._force_refresh, bg=_PILL_OFF_BG, padx=7, pady=2, font=_FONT_SM_B)
        self.btn_refresh.pack(side="left", padx=(5, 0))

        if not self._is_popout and callable(self._on_popout):
            self.btn_popout = button(hdr_right, "⤢", self._handle_popout, bg=_PILL_OFF_BG, padx=6, pady=2, font=_FONT_SM_B)
            self.btn_popout.pack(side="left", padx=(5, 0))
        else:
            self.btn_popout = None

        # Hairline divider (only self._hdr stays pinned above the unified scroll canvas)
        tk.Frame(self, bg=_CARD_BORDER, height=1).pack(fill="x")

        # Unified scrollable body: filters + 2x7 grid + drawer header + event cards
        scroll_outer = tk.Frame(self, bg=BG)
        scroll_outer.pack(fill="both", expand=True)

        self._canvas = tk.Canvas(scroll_outer, bg=BG, highlightthickness=0, bd=0, height=540)
        self._sb = tk.Scrollbar(scroll_outer, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=self._sb.set)
        self._scroll_inner = tk.Frame(self._canvas, bg=BG)
        self._canvas_win = self._canvas.create_window((0, 0), window=self._scroll_inner, anchor="nw")
        self._canvas.pack(side="left", fill="both", expand=True)
        self._sb.pack(side="right", fill="y")

        # 2. Compact Filter Bar (inside unified scroll body)
        self._filter_bar = tk.Frame(self._scroll_inner, bg=BG, padx=10, pady=6)
        self._filter_bar.pack(fill="x")

        # 3. 2-Week 7-Day Calendar Grid (Mon-Sun × 2 rows)
        self._grid_wrap = tk.Frame(self._scroll_inner, bg=BG, padx=10, pady=2)
        self._grid_wrap.pack(fill="x")
        for col_idx, wd in enumerate(_WEEKDAYS):
            self._grid_wrap.columnconfigure(col_idx, weight=1, uniform="cal_col")
            tk.Label(
                self._grid_wrap,
                text=wd,
                bg=BG,
                fg=DIM if col_idx < 5 else "#52525B",
                font=_FONT_XS_B,
                anchor="center",
                pady=2,
            ).grid(row=0, column=col_idx, sticky="ew", padx=2)
        self._grid_cells_frame = self._grid_wrap  # grid rows 1..2 hold the 14 day tiles

        # 4. Drawer Header Bar
        tk.Frame(self._scroll_inner, bg=_CARD_BORDER, height=1).pack(fill="x", pady=(6, 0))
        self._drawer_hdr = tk.Frame(self._scroll_inner, bg=_BAR_BG, padx=10, pady=6)
        self._drawer_hdr.pack(fill="x")

        self.lbl_drawer_title = tk.Label(self._drawer_hdr, text="", bg=_BAR_BG, fg=FG, font=_FONT_CARD_B, anchor="w")
        self.lbl_drawer_title.pack(side="left")

        self.btn_view_mode = _pill_button(
            self._drawer_hdr, "All 2w List", self.toggle_view_mode,
            active=False, bg=BTN, fg=FG, padx=8, pady=2,
        )
        self.btn_view_mode.pack(side="right")

        self.lbl_refresh_status = tk.Label(self._drawer_hdr, text="", bg=_BAR_BG, fg=AMBER, font=_FONT_XS)

        # 5. Event Cards Container (inside same unified scroll body)
        self._drawer_inner = tk.Frame(self._scroll_inner, bg=BG, padx=8, pady=6)
        self._drawer_inner.pack(fill="x")

        self._scroll_inner.bind("<Configure>", lambda _e: self._sync_scrollregion())
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.bind("<MouseWheel>", self._on_wheel, add="+")
        self._canvas.bind("<Button-4>", self._on_wheel, add="+")
        self._canvas.bind("<Button-5>", self._on_wheel, add="+")
        _bind_wheel_recursive(self._scroll_inner, self._on_wheel)

    def _on_canvas_configure(self, event) -> None:
        try:
            self._canvas.itemconfigure(self._canvas_win, width=max(1, int(event.width)))
        except tk.TclError:
            pass

    def _sync_scrollregion(self) -> None:
        try:
            self._canvas.update_idletasks()
            bbox = self._canvas.bbox("all")
            if bbox:
                self._canvas.configure(scrollregion=bbox)
        except tk.TclError:
            pass

    def _on_wheel(self, event) -> None:
        step = _wheel_delta(event)
        if not step:
            return
        try:
            first, last = self._canvas.yview()
            if first <= 0.0 and last >= 1.0:
                return
            self._canvas.yview_scroll(step * 2, "units")
        except tk.TclError:
            pass

    # ------------------------------------------------------------ actions
    def _handle_back(self) -> None:
        if callable(self._on_back):
            self._on_back()

    def _handle_popout(self) -> None:
        if callable(self._on_popout):
            self._on_popout()

    def _force_refresh(self) -> None:
        if self._refreshing or self._destroyed:
            return
        refresher = getattr(self.ctrl, "refresh_calendar", None)
        if not callable(refresher):
            self.refresh()
            return
        self._refreshing = True
        self._url_error = ""
        self._sync_refresh_indicator()

        def _done(_snap=None, _err=None):
            if self._destroyed:
                return
            try:
                self.after(0, self._finish_refresh)
            except tk.TclError:
                self._refreshing = False

        try:
            refresher(callback=_done, force=True)
        except Exception:
            self._refreshing = False
            self._sync_refresh_indicator()

    def _finish_refresh(self) -> None:
        self._refreshing = False
        if self._destroyed:
            return
        self._sync_refresh_indicator()
        self.refresh()

    def _sync_refresh_indicator(self) -> None:
        try:
            if self._refreshing:
                self.btn_refresh.config(state="disabled", text="…", fg=MUTED)
                self.lbl_refresh_status.config(text="Refreshing...")
                if not self.lbl_refresh_status.winfo_manager():
                    self.lbl_refresh_status.pack(side="right", padx=(0, 6))
            else:
                self.btn_refresh.config(state="normal", text="↻", fg=FG)
                if self.lbl_refresh_status.winfo_manager():
                    self.lbl_refresh_status.pack_forget()
        except tk.TclError:
            pass

    def step_weeks(self, delta: int) -> None:
        self.week_offset += int(delta)
        today = self._today()
        start, end = two_week_bounds(today, self.week_offset)
        sel = _parse_iso_date(self.selected_date)
        if sel is None or sel < start or sel > end:
            if start <= today <= end:
                self.selected_date = today.isoformat()
            else:
                self.selected_date = start.isoformat()
        self.refresh()

    def go_today(self) -> None:
        self.week_offset = 0
        self.selected_date = self._today().isoformat()
        self.refresh()

    def select_date(self, iso_date: str) -> None:
        parsed = _parse_iso_date(iso_date)
        if parsed is None:
            return
        iso = parsed.isoformat()
        if iso not in self.day_tiles:
            self.selected_date = iso
            self.refresh()
            return
        prev = self.selected_date
        self.selected_date = iso
        if prev != iso:
            self._apply_tile_visual(prev, False)
            self._apply_tile_visual(iso, True)
        prefs = self._get_prefs()
        if prefs.get("view_mode") == "list":
            setter = getattr(self.ctrl, "set_calendar_prefs", None)
            if callable(setter):
                try:
                    setter({"view_mode": "day"})
                except Exception:
                    pass
            prefs["view_mode"] = "day"
        self._render_drawer(prefs)
        if prev != iso:
            try:
                self._canvas.yview_moveto(0.0)
            except tk.TclError:
                pass
        self._last_rendered_key = (self.selected_date, "day", self.week_offset)

    def toggle_expand(self, event_id: str) -> None:
        eid = str(event_id or "")
        if not eid:
            return
        if eid in self._expanded_ids:
            self._expanded_ids.remove(eid)
            is_exp = False
        else:
            self._expanded_ids.add(eid)
            is_exp = True
        handle = self._card_handles.get(eid)
        if handle is None:
            return
        bg = _CARD_EXP_BG if is_exp else _CARD_BG
        border = _CARD_EXP_BORDER if is_exp else _CARD_BORDER
        try:
            handle["card"].config(bg=bg, highlightbackground=border, highlightcolor=border)
            for w in handle["hdr_bg_widgets"]:
                w.config(bg=bg)
            handle["chevron"].config(
                text="▾" if is_exp else "▸",
                fg=ACCENT if is_exp else MUTED,
            )
            if is_exp:
                self._attach_card_detail(handle, bg)
            else:
                dw = handle.get("detail_wrap")
                if dw is not None:
                    dw.destroy()
                    handle["detail_wrap"] = None
        except tk.TclError:
            return
        self._sync_scrollregion()

    def toggle_view_mode(self) -> None:
        next_mode = "day" if self.view_mode == "list" else "list"
        self._update_prefs({"view_mode": next_mode})

    def _show_all_list(self) -> None:
        self._update_prefs({"view_mode": "list"})

    def _open_url(self, url: str) -> None:
        self._url_error = ""
        opener = getattr(self.ctrl, "open_external_url", None)
        if callable(opener):
            err = opener(url)
            if err:
                self._url_error = str(err)
                self._render_drawer(self._get_prefs())

    # ------------------------------------------------------------ rendering
    def refresh(self) -> None:
        if self._destroyed:
            return
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return

        today = self._today()
        prefs = self._get_prefs()
        grid_dates = two_week_grid_dates(today, self.week_offset)
        flat_grid = [d for row in grid_dates for d in row]
        grid_end = grid_dates[-1][-1]
        start, end = two_week_bounds(today, self.week_offset)
        # Ensure end includes the Sunday of week 2 so weekend events are detectable
        cal_end = end if end.weekday() == 6 else (end + timedelta(days=6 - end.weekday()))

        snap = None
        getter = getattr(self.ctrl, "get_calendar_snapshot", None)
        if callable(getter):
            try:
                snap = getter()
            except Exception:
                snap = None
        if snap is None:
            snap = CalendarSnapshot()
        self._snapshot = snap

        # Header range + Today button + DEMO badge
        self.lbl_range.config(text=_fmt_range_label(start, grid_end))
        if self.week_offset != 0:
            self.btn_today.config(state="normal", fg=FG, bg=BTN)
        else:
            self.btn_today.config(state="disabled", fg=DIM, bg=_PILL_OFF_BG)
        if getattr(snap, "is_demo", False):
            if not self.lbl_demo_badge.winfo_manager():
                self.lbl_demo_badge.pack(side="left", padx=(6, 0))
        elif self.lbl_demo_badge.winfo_manager():
            self.lbl_demo_badge.pack_forget()
        self._sync_refresh_indicator()

        # Keep selected_date valid inside current 2-week window
        sel = _parse_iso_date(self.selected_date)
        if sel is None or sel < start or sel > end:
            if start <= today <= end:
                self.selected_date = today.isoformat()
            else:
                self.selected_date = start.isoformat()

        # Collect filtered events
        self._events_by_date = collect_calendar_events(
            snap,
            start,
            cal_end,
            watchlist_symbols=self._watchlist_symbols(),
            type_filter=prefs["type_filter"],
            earnings_scope=prefs["earnings_scope"],
            ipo_region=prefs["ipo_region"],
            india_board=prefs["india_board"],
            today=today,
        )

        self._render_filters(prefs)
        us_hols = _us_holidays_for_dates(flat_grid, self.ctrl)
        self._render_grid(grid_dates, today, us_hols)
        cur_key = (self.selected_date, prefs["view_mode"], self.week_offset)
        try:
            prev_y0 = float(self._canvas.yview()[0])
        except tk.TclError:
            prev_y0 = 0.0
        self._render_drawer(prefs)
        try:
            if self._last_rendered_key == cur_key:
                if prev_y0 > 0.0:
                    self._canvas.yview_moveto(prev_y0)
            else:
                self._canvas.yview_moveto(0.0)
        except tk.TclError:
            pass
        self._last_rendered_key = cur_key

    def _render_filters(self, prefs: dict) -> None:
        tf = prefs["type_filter"]
        es = prefs["earnings_scope"]
        reg = prefs["ipo_region"]
        brd = prefs["india_board"]
        fsig = (tf, es, reg, brd)
        if fsig == self._last_filter_sig and self._filter_bar.winfo_children():
            return
        self._last_filter_sig = fsig

        for ch in list(self._filter_bar.winfo_children()):
            ch.destroy()

        row1 = tk.Frame(self._filter_bar, bg=BG)
        row1.pack(fill="x")

        type_wrap = tk.Frame(row1, bg=BG)
        type_wrap.pack(side="left")
        for val, lbl in (("all", "All"), ("earnings", "Earnings"), ("ipo", "IPOs")):
            _pill_button(
                type_wrap, lbl,
                lambda v=val: self._update_prefs({"type_filter": v}),
                active=(tf == val), padx=8, pady=2,
            ).pack(side="left", padx=(0, 3))

        # Right-aligned scope on Row 1 when Earnings shown or IPO-only
        right_wrap = tk.Frame(row1, bg=BG)
        right_wrap.pack(side="right")
        if tf != "ipo":
            for val, lbl in (("watchlist", "★ Watchlist"), ("major", "Major"), ("all", "All Mkt")):
                _pill_button(
                    right_wrap, lbl,
                    lambda v=val: self._update_prefs({"earnings_scope": v}),
                    active=(es == val), padx=7, pady=2,
                ).pack(side="left", padx=(3, 0))
        else:
            for val, lbl in (("all", "All"), ("us", "US"), ("in", "IN")):
                _pill_button(
                    right_wrap, lbl,
                    lambda v=val: self._update_prefs({"ipo_region": v}),
                    active=(reg == val), padx=8, pady=2,
                ).pack(side="left", padx=(3, 0))

        # Compact Row 2 for IPO region + India board (avoids clipping at 520px!)
        show_ipo_row = (tf == "all") or (tf == "ipo" and reg in ("all", "in"))
        if show_ipo_row:
            row2 = tk.Frame(self._filter_bar, bg=BG)
            row2.pack(fill="x", pady=(4, 0))

            if tf == "all":
                tk.Label(row2, text="IPO:", bg=BG, fg=DIM, font=_FONT_XS_B).pack(side="left", padx=(0, 4))
                for val, lbl in (("all", "All"), ("us", "US"), ("in", "IN")):
                    _pill_button(
                        row2, lbl,
                        lambda v=val: self._update_prefs({"ipo_region": v}),
                        active=(reg == val), padx=7, pady=1, font=_FONT_XS,
                    ).pack(side="left", padx=(0, 3))

            if reg in ("all", "in"):
                if tf == "all":
                    tk.Label(row2, text="·", bg=BG, fg=DIM, font=_FONT_SM).pack(side="left", padx=4)
                tk.Label(row2, text="Board:", bg=BG, fg=DIM, font=_FONT_XS_B).pack(side="left", padx=(0, 4))
                for val, lbl in (("all", "All"), ("mainboard", "Main"), ("sme", "SME")):
                    _pill_button(
                        row2, lbl,
                        lambda v=val: self._update_prefs({"india_board": v}),
                        active=(brd == val), padx=7, pady=1, font=_FONT_XS,
                    ).pack(side="left", padx=(0, 3))

        _bind_wheel_recursive(self._filter_bar, self._on_wheel)

    def _tile_lines_for_events(
        self,
        events: list[CalendarDayEvent],
        *,
        tile_iso: str = "",
        today_iso: str = "",
    ) -> list[tuple[str, str, bool]]:
        """Build up to 3 concise scannable lines: (text, fg, bold)."""
        if not events:
            return []
        wl_syms: list[str] = []
        non_wl_earnings = 0
        us_ipos = 0
        in_close = 0
        in_open = 0
        in_listing = 0
        in_active = 0

        for ev in events:
            if ev.kind == "earnings" and ev.earnings is not None:
                if ev.in_watchlist:
                    if ev.earnings.symbol not in wl_syms:
                        wl_syms.append(ev.earnings.symbol)
                else:
                    non_wl_earnings += 1
            elif ev.kind == "ipo" and ev.ipo is not None:
                role = (ev.day_role or "").lower()
                if ev.ipo.country == "US":
                    us_ipos += 1
                elif role == "in_close":
                    in_close += 1
                elif role == "in_open":
                    in_open += 1
                elif role == "in_listing":
                    in_listing += 1
                else:
                    in_active += 1

        candidates: list[tuple[str, str, bool]] = []
        if wl_syms:
            extra = f" +{len(wl_syms) - 1}" if len(wl_syms) > 1 else ""
            candidates.append((f"★ {wl_syms[0]}{extra}", AMBER, True))
        if in_close:
            if today_iso and tile_iso != today_iso:
                close_txt = f"IN {in_close} Closed" if (tile_iso and tile_iso < today_iso) else f"IN {in_close} Closes"
                candidates.append((close_txt, AMBER, False))
            else:
                candidates.append((f"IN {in_close} Last Day!", AMBER, True))
        open_total = in_open + in_active
        if open_total:
            if today_iso and tile_iso and tile_iso > today_iso and in_open and not in_active:
                open_txt = f"IN {in_open} Opens"
            else:
                open_txt = f"IN {open_total} Open"
            candidates.append((open_txt, GREEN, False))
        if in_listing:
            candidates.append((f"IN {in_listing} List", _BLUE_SOFT, False))

        tail_parts: list[str] = []
        if non_wl_earnings:
            tail_parts.append(f"{non_wl_earnings}E")
        if us_ipos:
            tail_parts.append(f"US {us_ipos}")

        if len(candidates) >= 3:
            # Keep highest-priority lines, collapse overflow gently
            if tail_parts:
                candidates = candidates[:2] + [(" · ".join(tail_parts), MUTED, False)]
            else:
                candidates = candidates[:3]
        elif tail_parts:
            if len(candidates) == 2:
                candidates.append((" · ".join(tail_parts), MUTED, False))
            else:
                if non_wl_earnings:
                    candidates.append((f"{non_wl_earnings}E", MUTED, False))
                if us_ipos:
                    candidates.append((f"US {us_ipos}", "#93C5FD", False))
        return candidates[:3]

    def _tile_visual_params(self, is_sel: bool, is_today: bool, is_hol: bool, is_weekend: bool):
        if is_sel:
            return _TILE_SEL_BG, _TILE_SEL_BORDER, 2, FG, _FONT_SM_B
        if is_today:
            return _TILE_BG, ACCENT, 2, ACCENT, _FONT_SM_B
        if is_hol:
            return _TILE_HOL_BG, _TILE_BORDER, 1, MUTED, _FONT_SM
        if is_weekend:
            return _TILE_WKND_BG, _TILE_BORDER, 1, MUTED, _FONT_SM
        return _TILE_BG, _TILE_BORDER, 1, FG, _FONT_SM

    def _apply_tile_visual(self, iso: str, selected: bool) -> None:
        meta = self._tile_meta.get(iso)
        if not meta:
            return
        tile_bg, border, thick, date_fg, date_font = self._tile_visual_params(
            selected, meta["is_today"], meta["is_hol"], meta["is_weekend"],
        )
        meta["cur_bg"] = tile_bg
        try:
            meta["tile"].config(
                bg=tile_bg,
                highlightthickness=thick,
                highlightbackground=border,
                highlightcolor=border,
            )
            for w in meta["bg_widgets"]:
                w.config(bg=tile_bg)
            meta["date_lbl"].config(fg=date_fg, font=date_font)
        except tk.TclError:
            pass

    def _on_tile_enter(self, iso: str) -> None:
        if self.selected_date == iso:
            return
        meta = self._tile_meta.get(iso)
        if not meta:
            return
        try:
            for w in meta["bg_widgets"]:
                w.config(bg=_TILE_HOVER)
        except tk.TclError:
            pass

    def _on_tile_leave(self, iso: str) -> None:
        if self.selected_date == iso:
            return
        meta = self._tile_meta.get(iso)
        if not meta:
            return
        bg = meta["cur_bg"]
        try:
            for w in meta["bg_widgets"]:
                w.config(bg=bg)
        except tk.TclError:
            pass

    def _render_grid(self, grid_dates: list[list[date]], today: date, us_hols: set[date]) -> None:
        # Remove previous day tile widgets (keep row 0 weekday labels intact)
        for tile in list(self.day_tiles.values()):
            try:
                tile.destroy()
            except tk.TclError:
                pass
        self.day_tiles.clear()
        self._tile_meta.clear()
        self.tile_summaries.clear()

        for r_idx, week in enumerate(grid_dates):
            self._grid_wrap.rowconfigure(r_idx + 1, minsize=68, uniform="cal_row")
            for c_idx, d in enumerate(week):
                iso = d.isoformat()
                is_today = (d == today)
                is_sel = (iso == self.selected_date)
                is_hol = (d in us_hols)
                is_weekend = (d.weekday() >= 5)
                events = self._events_by_date.get(iso, [])

                tile_bg, border, thick, date_fg, date_font = self._tile_visual_params(
                    is_sel, is_today, is_hol, is_weekend,
                )

                tile = tk.Frame(
                    self._grid_wrap,
                    bg=tile_bg,
                    highlightthickness=thick,
                    highlightbackground=border,
                    highlightcolor=border,
                    padx=5,
                    pady=4,
                )
                tile.grid(row=r_idx + 1, column=c_idx, sticky="nsew", padx=2, pady=2)

                # Top line inside tile: date + optional Today / US Hol tag
                top = tk.Frame(tile, bg=tile_bg)
                top.pack(fill="x")

                show_month = (r_idx == 0 and c_idx == 0) or (d.day == 1)
                date_lbl = tk.Label(
                    top,
                    text=_fmt_short_date(d, with_month=show_month),
                    bg=tile_bg,
                    fg=date_fg,
                    font=date_font,
                    anchor="w",
                )
                date_lbl.pack(side="left")

                if is_today:
                    _badge_label(top, "TODAY", bg=ACCENT, fg="#FFFFFF", font=_FONT_XS_B, padx=3, pady=0).pack(side="right")
                elif is_hol:
                    _badge_label(top, "US Hol", bg="#2E2E34", fg=DIM, font=_FONT_XS, padx=3, pady=0).pack(side="right")

                # Summary lines (max 3 tight lines)
                lines = self._tile_lines_for_events(events, tile_iso=iso, today_iso=today.isoformat())
                self.tile_summaries[iso] = [txt for txt, _fg, _b in lines]
                body = tk.Frame(tile, bg=tile_bg)
                body.pack(fill="both", expand=True, pady=(3, 0))
                bg_widgets: list[tk.Misc] = [tile, top, date_lbl, body]
                for txt, fg, bold in lines:
                    lbl = tk.Label(
                        body,
                        text=txt,
                        bg=tile_bg,
                        fg=fg,
                        font=_FONT_XS_B if bold else _FONT_XS,
                        anchor="w",
                    )
                    lbl.pack(fill="x")
                    bg_widgets.append(lbl)

                # Click anywhere inside tile to select
                _bind_click_recursive(tile, lambda _e, target=iso: self.select_date(target))

                tile.bind("<Enter>", lambda _e, target=iso: self._on_tile_enter(target))
                tile.bind("<Leave>", lambda _e, target=iso: self._on_tile_leave(target))

                self.day_tiles[iso] = tile
                self._tile_meta[iso] = {
                    "tile": tile,
                    "date_lbl": date_lbl,
                    "bg_widgets": bg_widgets,
                    "is_today": is_today,
                    "is_hol": is_hol,
                    "is_weekend": is_weekend,
                    "cur_bg": tile_bg,
                }

        _bind_wheel_recursive(self._grid_wrap, self._on_wheel)

    @staticmethod
    def _recolor_frame_bg(widget: tk.Misc, old_bg: str, new_bg: str) -> None:
        try:
            if str(widget.cget("bg")).lower() == old_bg.lower():
                widget.config(bg=new_bg)
        except tk.TclError:
            return
        for ch in widget.winfo_children():
            if isinstance(ch, (tk.Frame, tk.Label)):
                CalendarPanel._recolor_frame_bg(ch, old_bg, new_bg)

    def _render_drawer(self, prefs: dict) -> None:
        for ch in list(self._drawer_inner.winfo_children()):
            ch.destroy()
        self.event_cards.clear()
        self._card_handles.clear()

        mode = prefs.get("view_mode", "day")
        if mode == "list":
            ordered_events = [
                ev
                for _iso, evs in sorted(self._events_by_date.items())
                for ev in evs
            ]
            self.lbl_drawer_title.config(text=f"All 2 Weeks  ({len(ordered_events)} event{'s' if len(ordered_events) != 1 else ''})")
            self.btn_view_mode.config(text="Day View", bg=ACCENT, fg="#FFFFFF", activebackground="#2563EB", font=_FONT_SM_B)
        else:
            sel = _parse_iso_date(self.selected_date) or self._today()
            ordered_events = list(self._events_by_date.get(self.selected_date, []))
            self.lbl_drawer_title.config(
                text=f"{_fmt_day_header(sel)}  ({len(ordered_events)} event{'s' if len(ordered_events) != 1 else ''})"
            )
            self.btn_view_mode.config(text="All 2w List", bg=BTN, fg=FG, activebackground=_PILL_OFF_HOVER, font=_FONT_SM)

        if not ordered_events:
            if mode == "list":
                empty_txt = "No matching events in this 2-week window."
            else:
                sel = _parse_iso_date(self.selected_date) or self._today()
                empty_txt = f"No matching events on {_fmt_day_header(sel)}. Click another day or switch to All 2w List."
            tk.Label(
                self._drawer_inner,
                text=empty_txt,
                bg=BG,
                fg=MUTED,
                font=_FONT_CARD,
                wraplength=480,
                justify="left",
                anchor="w",
                padx=8,
                pady=14,
            ).pack(fill="x")
        else:
            last_date = ""
            for ev in ordered_events:
                if mode == "list" and ev.event_date != last_date:
                    last_date = ev.event_date
                    d_obj = _parse_iso_date(ev.event_date)
                    hdr_txt = _fmt_day_header(d_obj) if d_obj else ev.event_date
                    tk.Label(
                        self._drawer_inner, text=hdr_txt, bg=BG, fg=ACCENT,
                        font=_FONT_SM_B, anchor="w", padx=4,
                    ).pack(fill="x", pady=(6, 2))
                self._build_event_card(self._drawer_inner, ev)

        self._render_error_banners()
        _bind_wheel_recursive(self._drawer_inner, self._on_wheel)
        self._sync_scrollregion()

    def _on_card_enter(self, event_id: str) -> None:
        if event_id in self._expanded_ids:
            return
        handle = self._card_handles.get(event_id)
        if not handle:
            return
        try:
            for w in handle["hdr_bg_widgets"]:
                w.config(bg=_CARD_HOVER)
        except tk.TclError:
            pass

    def _on_card_leave(self, event_id: str) -> None:
        if event_id in self._expanded_ids:
            return
        handle = self._card_handles.get(event_id)
        if not handle:
            return
        try:
            for w in handle["hdr_bg_widgets"]:
                w.config(bg=_CARD_BG)
        except tk.TclError:
            pass

    def _attach_card_detail(self, handle: dict, bg: str) -> None:
        prev = handle.get("detail_wrap")
        if prev is not None:
            try:
                prev.destroy()
            except tk.TclError:
                pass
        ev = handle["ev"]
        wrap = tk.Frame(handle["card"], bg=bg)
        wrap.pack(fill="x")
        tk.Frame(wrap, bg="#324054", height=1).pack(fill="x", padx=8)
        detail = tk.Frame(wrap, bg=bg, padx=12, pady=8)
        detail.pack(fill="x")
        if ev.kind == "earnings" and ev.earnings is not None:
            self._populate_earnings_detail(detail, ev, ev.earnings, bg)
        elif ev.kind == "ipo" and ev.ipo is not None:
            if ev.ipo.country == "US":
                self._populate_us_ipo_detail(detail, ev, ev.ipo, bg)
            else:
                self._populate_in_ipo_detail(detail, ev, ev.ipo, bg)
        _bind_wheel_recursive(wrap, self._on_wheel)
        handle["detail_wrap"] = wrap

    def _build_event_card(self, parent: tk.Misc, ev: CalendarDayEvent) -> tk.Frame:
        is_exp = ev.event_id in self._expanded_ids
        bg = _CARD_EXP_BG if is_exp else _CARD_BG
        border = _CARD_EXP_BORDER if is_exp else _CARD_BORDER

        card = tk.Frame(
            parent, bg=bg, highlightthickness=1, highlightbackground=border, highlightcolor=border,
        )
        card.pack(fill="x", padx=2, pady=2)

        hdr = tk.Frame(card, bg=bg, padx=8, pady=6)
        hdr.pack(fill="x")

        chevron_lbl = tk.Label(
            hdr, text="▾" if is_exp else "▸", bg=bg, fg=ACCENT if is_exp else MUTED,
            font=_FONT_CARD_B, width=2, anchor="w",
        )
        chevron_lbl.pack(side="left")
        hdr_bg_widgets: list[tk.Misc] = [hdr, chevron_lbl]

        if ev.kind == "earnings" and ev.earnings is not None:
            summary = _collapsed_earnings_text(ev)
            fg = AMBER if ev.in_watchlist else FG
            lbl = tk.Label(
                hdr, text=summary, bg=bg, fg=fg,
                font=_FONT_CARD_B if ev.in_watchlist else _FONT_CARD, anchor="w",
            )
            lbl.pack(side="left", fill="x", expand=True)
            hdr_bg_widgets.append(lbl)
        elif ev.kind == "ipo" and ev.ipo is not None:
            country = ev.ipo.country
            badge_txt, badge_bg, badge_fg, rest = _collapsed_ipo_text(ev, today_iso=self._today().isoformat())
            _badge_label(hdr, country, bg=_NEUTRAL_BADGE_BG, fg=FG, font=_FONT_XS_B, padx=4, pady=1).pack(side="left", padx=(0, 4))
            _badge_label(hdr, badge_txt, bg=badge_bg, fg=badge_fg, font=_FONT_XS_B, padx=4, pady=1).pack(side="left", padx=(0, 6))
            lbl = tk.Label(hdr, text=rest, bg=bg, fg=FG, font=_FONT_CARD, anchor="w")
            lbl.pack(side="left", fill="x", expand=True)
            hdr_bg_widgets.append(lbl)

        _bind_click_recursive(hdr, lambda _e, eid=ev.event_id: self.toggle_expand(eid))
        hdr.bind("<Enter>", lambda _e, eid=ev.event_id: self._on_card_enter(eid))
        hdr.bind("<Leave>", lambda _e, eid=ev.event_id: self._on_card_leave(eid))

        handle = {
            "ev": ev,
            "card": card,
            "hdr_bg_widgets": hdr_bg_widgets,
            "chevron": chevron_lbl,
            "detail_wrap": None,
        }
        self._card_handles[ev.event_id] = handle
        if is_exp:
            self._attach_card_detail(handle, bg)

        self.event_cards[ev.event_id] = card
        return card

    def _add_kv_grid(self, parent: tk.Misc, rows: list[tuple[str, str, str]], bg: str) -> None:
        """Render clean 2-column key/value grid from (label, value, value_fg)."""
        grid = tk.Frame(parent, bg=bg)
        grid.pack(fill="x", pady=(4, 6))
        grid.columnconfigure(0, weight=1, uniform="kv_col")
        grid.columnconfigure(1, weight=1, uniform="kv_col")
        for idx, (k, v, fg) in enumerate(rows):
            r, c = divmod(idx, 2)
            cell = tk.Frame(grid, bg=bg)
            cell.grid(row=r, column=c, sticky="ew", padx=(0, 8), pady=1)
            tk.Label(cell, text=f"{k}:", bg=bg, fg=MUTED, font=_FONT_SM, anchor="w").pack(side="left", padx=(0, 4))
            tk.Label(cell, text=v, bg=bg, fg=fg, font=_FONT_SM_B, anchor="w").pack(side="left")

    def _populate_earnings_detail(self, parent: tk.Misc, ev: CalendarDayEvent, item: EarningsItem, bg: str) -> None:
        top = tk.Frame(parent, bg=bg)
        top.pack(fill="x")
        title = item.symbol
        if item.company_name and item.company_name.strip().upper() != item.symbol.upper():
            title = f"{item.company_name.strip()} ({item.symbol})"
        tk.Label(top, text=title, bg=bg, fg=FG, font=_FONT_CARD_B, anchor="w").pack(side="left")
        if ev.in_watchlist:
            _badge_label(top, "★ In Watchlist", bg=_AMBER_BADGE_BG, fg=AMBER, font=_FONT_XS_B).pack(side="left", padx=(6, 0))
        if item.is_major and not ev.in_watchlist:
            _badge_label(top, "MAJOR", bg=_BLUE_BADGE_BG, fg=_BLUE_SOFT, font=_FONT_XS_B).pack(side="left", padx=(6, 0))

        hr_long = _HOUR_LONG.get((item.hour or "").lower(), "Time TBD")
        q_txt = f"Q{item.quarter} {item.year}" if (item.quarter and item.year) else (f"Q{item.quarter}" if item.quarter else "—")
        eps_est_txt = _fmt_eps(item.eps_estimate) or "—"
        if item.eps_actual is not None:
            eps_act_txt = _fmt_eps(item.eps_actual)
            eps_fg = FG
            if item.eps_estimate is not None:
                if item.eps_actual > item.eps_estimate:
                    eps_act_txt += " (Beat)"
                    eps_fg = GREEN
                elif item.eps_actual < item.eps_estimate:
                    eps_act_txt += " (Miss)"
                    eps_fg = RED
                else:
                    eps_act_txt += " (Inline)"
        else:
            eps_act_txt, eps_fg = "Pending", MUTED

        rev_est_txt = format_compact_money(item.revenue_estimate, "$") or "—"
        rev_act_txt = format_compact_money(item.revenue_actual, "$") or "—"

        self._add_kv_grid(parent, [
            ("Date", _fmt_full_date(item.report_date), FG),
            ("Session", hr_long, FG),
            ("Quarter", q_txt, FG),
            ("EPS Est", eps_est_txt, FG),
            ("EPS Actual", eps_act_txt, eps_fg),
            ("Rev Est / Act", f"{rev_est_txt} / {rev_act_txt}", FG),
        ], bg)

        btns = tk.Frame(parent, bg=bg)
        btns.pack(fill="x", pady=(2, 0))
        if callable(self._on_open_chart):
            button(
                btns, "Open Chart ↗",
                lambda s=item.symbol: self._on_open_chart(s),
                bg=BTN, padx=9, pady=3, font=_FONT_SM,
            ).pack(side="left", padx=(0, 6))
        if ev.in_watchlist:
            if callable(self._on_edit_stock):
                button(
                    btns, "Edit Stock",
                    lambda s=item.symbol: self._on_edit_stock(s),
                    bg=BTN, padx=9, pady=3, font=_FONT_SM,
                ).pack(side="left")
        else:
            if callable(self._on_add_stock):
                button(
                    btns, "+ Add to Watchlist",
                    lambda s=item.symbol: self._on_add_stock(s),
                    bg=ACCENT, padx=9, pady=3, font=_FONT_SM_B,
                ).pack(side="left")

    def _populate_us_ipo_detail(self, parent: tk.Misc, ev: CalendarDayEvent, ipo: IpoItem, bg: str) -> None:
        top = tk.Frame(parent, bg=bg)
        top.pack(fill="x")
        title = f"{ipo.name} ({ipo.symbol})" if ipo.symbol else ipo.name
        tk.Label(top, text=title, bg=bg, fg=FG, font=_FONT_CARD_B, anchor="w").pack(side="left")
        badge_txt, badge_bg, badge_fg = _ipo_status_style(
            ipo, ev.day_role, event_date=ev.event_date, today_iso=self._today().isoformat(),
        )
        _badge_label(top, badge_txt, bg=badge_bg, fg=badge_fg, font=_FONT_XS_B).pack(side="left", padx=(6, 0))
        if ipo.exchange:
            _badge_label(top, ipo.exchange, bg=_NEUTRAL_BADGE_BG, fg=MUTED, font=_FONT_XS).pack(side="left", padx=(4, 0))

        deal_txt = ipo.issue_size_text or format_compact_money(ipo.deal_value, "$") or "—"
        self._add_kv_grid(parent, [
            ("Expected Date", _fmt_full_date(ipo.listing_date or ipo.open_date or ev.event_date), FG),
            ("Price Range", ipo.price_range or "—", FG),
            ("Shares", _fmt_shares_clean(ipo.shares), FG),
            ("Deal Size", deal_txt, FG),
        ], bg)

        btns = tk.Frame(parent, bg=bg)
        btns.pack(fill="x", pady=(2, 0))
        if ipo.symbol and callable(self._on_open_chart):
            button(
                btns, "Open Chart ↗",
                lambda s=ipo.symbol: self._on_open_chart(s),
                bg=BTN, padx=9, pady=3, font=_FONT_SM,
            ).pack(side="left", padx=(0, 6))
        if ipo.url:
            button(
                btns, "Open IPO Page ↗",
                lambda u=ipo.url: self._open_url(u),
                bg=BTN, padx=9, pady=3, font=_FONT_SM,
            ).pack(side="left")

    def _populate_in_ipo_detail(self, parent: tk.Misc, ev: CalendarDayEvent, ipo: IpoItem, bg: str) -> None:
        top = tk.Frame(parent, bg=bg)
        top.pack(fill="x")
        tk.Label(top, text=ipo.name, bg=bg, fg=FG, font=_FONT_CARD_B, anchor="w").pack(side="left")
        if ipo.board:
            b_bg = _BLUE_BADGE_BG if ipo.board.lower() == "mainboard" else _NEUTRAL_BADGE_BG
            b_fg = _BLUE_SOFT if ipo.board.lower() == "mainboard" else "#CBD5E1"
            _badge_label(top, ipo.board, bg=b_bg, fg=b_fg, font=_FONT_XS_B).pack(side="left", padx=(6, 0))
        badge_txt, badge_bg, badge_fg = _ipo_status_style(
            ipo, ev.day_role, event_date=ev.event_date, today_iso=self._today().isoformat(),
        )
        _badge_label(top, badge_txt, bg=badge_bg, fg=badge_fg, font=_FONT_XS_B).pack(side="left", padx=(4, 0))

        lot_txt = f"{ipo.lot_size:,} shares" if ipo.lot_size else "—"
        min_inv_txt = _fmt_inr(ipo.min_investment)
        issue_txt = ipo.issue_size_text or format_compact_money(ipo.deal_value, "₹") or "—"
        sub_txt = _fmt_sub_times(ipo.subscription_times) or "—"
        if ipo.listing_gain_pct is not None:
            gain_txt = f"{ipo.listing_gain_pct:+.2f}%"
            gain_fg = GREEN if ipo.listing_gain_pct >= 0 else RED
        else:
            gain_txt, gain_fg = "—", FG

        rows = [
            ("Open Date", _fmt_full_date(ipo.open_date), GREEN if ev.day_role == "in_open" else FG),
            ("Close Date", _fmt_full_date(ipo.close_date), AMBER if ev.day_role == "in_close" else FG),
            ("Allotment", _fmt_full_date(ipo.allotment_date), FG),
            ("Listing Date", _fmt_full_date(ipo.listing_date), _BLUE_SOFT if ev.day_role == "in_listing" else FG),
            ("Price Band", ipo.price_range or "—", FG),
            ("Lot / Min Inv", f"{lot_txt} · {min_inv_txt}" if ipo.lot_size and ipo.min_investment else (lot_txt if ipo.lot_size else min_inv_txt), FG),
            ("Issue Size", issue_txt, FG),
            ("Subscription", sub_txt, AMBER if (ipo.subscription_times and ipo.subscription_times >= 1.0) else FG),
        ]
        if ev.day_role in ("in_open", "in_active", "in_close"):
            prog = india_ipo_day_progress(ipo, ev.event_date)
            if prog is not None:
                bid_txt = f"Day {prog[0]} of {prog[1]}" + (" (Last Day)" if ev.day_role == "in_close" else "")
                bid_fg = AMBER if ev.day_role == "in_close" else GREEN
                rows.insert(0, ("Bidding Day", bid_txt, bid_fg))
        if ipo.listing_gain_pct is not None:
            rows.append(("Listing Gain", gain_txt, gain_fg))
        self._add_kv_grid(parent, rows, bg)

        if ipo.url:
            btns = tk.Frame(parent, bg=bg)
            btns.pack(fill="x", pady=(2, 0))
            button(
                btns, "Open IPO Page ↗",
                lambda u=ipo.url: self._open_url(u),
                bg=BTN, padx=9, pady=3, font=_FONT_SM,
            ).pack(side="left")

    def _render_error_banners(self) -> None:
        snap = self._snapshot
        banners: list[tuple[str, str, str]] = []
        if self._url_error:
            banners.append((self._url_error, _RED_BADGE_BG, RED))
        if snap is not None:
            e_err = (snap.earnings_error or "").strip()
            u_err = (snap.us_ipos_error or "").strip()
            i_err = (snap.in_ipos_error or "").strip()
            if e_err and u_err and "finnhub api key" in e_err.lower() and "finnhub api key" in u_err.lower():
                banners.append((
                    "Add a Finnhub API key in Settings for US earnings & US IPOs — India IPOs shown live.",
                    _AMBER_BADGE_BG, AMBER,
                ))
            else:
                if e_err:
                    banners.append((e_err, _AMBER_BADGE_BG, AMBER))
                if u_err:
                    banners.append((u_err, _AMBER_BADGE_BG, AMBER))
            if i_err:
                banners.append((i_err, _RED_BADGE_BG, RED))

        for msg, bg, fg in banners:
            box = tk.Frame(self._drawer_inner, bg=bg, padx=8, pady=5)
            box.pack(fill="x", padx=2, pady=(6, 0))
            tk.Label(
                box, text=msg, bg=bg, fg=fg, font=_FONT_SM, anchor="w", justify="left", wraplength=480,
            ).pack(fill="x")


class CalendarPopoutWindow(tk.Toplevel):
    """Standalone resizable dark window hosting CalendarPanel."""

    DEFAULT_W = 720
    DEFAULT_H = 680

    def __init__(
        self,
        parent: tk.Misc,
        ctrl,
        *,
        on_closed: Optional[Callable[[], None]] = None,
        on_open_chart: Optional[Callable[[str], None]] = None,
        on_edit_stock: Optional[Callable[[str], None]] = None,
        on_add_stock: Optional[Callable[[str], None]] = None,
        now_fn: Callable = utcnow,
        alpha: float = 0.96,
        anchor_widget: Optional[tk.Misc] = None,
    ):
        super().__init__(parent, bg=BG)
        self._on_closed = on_closed
        self._closed = False
        self._privacy_hidden = False

        self.title("2-Week Earnings & IPO Calendar")
        self.configure(bg=BG)
        self.minsize(640, 500)
        set_transient_if_mapped(self, parent)
        self.set_opacity(alpha)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())

        self.panel = CalendarPanel(
            self,
            ctrl,
            on_back=self.close,
            on_open_chart=on_open_chart,
            on_edit_stock=on_edit_stock,
            on_add_stock=on_add_stock,
            now_fn=now_fn,
            is_popout=True,
        )
        self.panel.pack(fill="both", expand=True)
        self._place_near(anchor_widget or parent)

    def _place_near(self, anchor: Optional[tk.Misc]) -> None:
        w, h = self.DEFAULT_W, self.DEFAULT_H
        sw = max(w, self.winfo_screenwidth())
        sh = max(h, self.winfo_screenheight())
        ax, ay, aw = (sw - w) // 2, (sh - h) // 2, 0
        if anchor is not None:
            try:
                anchor.update_idletasks()
                ax = int(anchor.winfo_rootx())
                ay = int(anchor.winfo_rooty())
                aw = int(anchor.winfo_width())
            except tk.TclError:
                pass
        l, t, r, b = 0, 0, sw, sh
        if callable(work_area_for_point):
            try:
                wl, wt, wr, wb = work_area_for_point(ax + max(1, aw // 2), ay)
                if wr > wl and wb > wt:
                    l, t, r, b = wl, wt, wr, wb
            except Exception:
                pass
        w = min(w, max(500, r - l - 24))
        h = min(h, max(500, b - t - 24))
        x = ax + aw + 12 if (ax + aw + 12 + w <= r) else (ax - w - 12 if ax - w - 12 >= l else l + (r - l - w) // 2)
        y = max(t + 12, min(ay, b - h - 12))
        self.geometry(f"{w}x{h}+{x}+{y}")

    def set_opacity(self, alpha: float) -> None:
        try:
            a = max(0.35, min(1.0, float(alpha)))
            self.attributes("-alpha", a)
        except (tk.TclError, ValueError, TypeError):
            pass

    def set_privacy_hidden(self, hidden: bool) -> None:
        if self._closed:
            return
        self._privacy_hidden = bool(hidden)
        try:
            if self._privacy_hidden:
                self.withdraw()
            else:
                self.deiconify()
                self.lift()
        except tk.TclError:
            pass

    def refresh(self) -> None:
        if not self._closed:
            self.panel.refresh()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.panel.cleanup()
        except Exception:
            pass
        try:
            if self.winfo_exists():
                self.destroy()
        except tk.TclError:
            pass
        if callable(self._on_closed):
            cb, self._on_closed = self._on_closed, None
            cb()
