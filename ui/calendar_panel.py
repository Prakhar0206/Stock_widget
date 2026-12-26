"""Unified 2-Week Earnings & US/India IPO Calendar panel and pop-out window (Command Bento)."""
from __future__ import annotations

import logging
import tkinter as tk
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

log = logging.getLogger("saw.calendar_panel")

from market_clock import ET, IST, holidays_for_year, utcnow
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
    ACCENT_ACTIVE_BG,
    ACCENT_FG,
    ACCENT_PILL_BG,
    ACCENT_PILL_BORDER,
    AMBER,
    AMBER_PILL_BG,
    AMBER_PILL_BORDER,
    AMBER_SOLID,
    BORDER,
    BORDER_CTRL,
    BORDER_INSET,
    BORDER_QUIET,
    DIM,
    FG,
    FG_SECONDARY,
    FG_SUBTLE,
    FG_WHITE,
    GREEN,
    GREEN_PILL_BG,
    GREEN_PILL_BORDER,
    GREEN_SOLID,
    MUTED,
    RED,
    RED_PILL_BG,
    RED_PILL_BORDER,
    RED_SOLID,
    SURFACE_CARD,
    SURFACE_CTRL,
    SURFACE_DOCK,
    SURFACE_HOVER,
    SURFACE_INSET,
    SURFACE_QUIET,
    SURFACE_SHELL,
    badge_label,
    card_frame,
    divider,
    mono_font,
    pill_button,
    set_transient_if_mapped,
    ui_font,
)
from ui.icons import get_icon

try:
    from desktop_layer import work_area_for_point
except ImportError:
    work_area_for_point = None

# Expanded card surface tint (subtle indigo lift over SURFACE_CARD)
_CARD_EXP_BG = "#171B26"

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


def _to_date_ist(raw) -> date:
    if isinstance(raw, datetime):
        dt = raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw
        return dt.astimezone(IST).date()
    if isinstance(raw, date):
        return raw
    return utcnow().astimezone(IST).date()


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


def _us_holidays_for_dates(dates: list[date], ctrl) -> set[date]:
    years = {d.year for d in dates}
    hols: set[date] = set()
    for y in years:
        hols.update(holidays_for_year(y))
    extra = getattr(getattr(ctrl, "calendar", None), "holidays", None)
    if extra:
        hols.update(extra)
    return hols


def _draw_chevron(canvas: tk.Canvas, expanded: bool, color: str) -> None:
    canvas.delete("all")
    if expanded:
        canvas.create_line(2, 4, 6, 8, 10, 4, fill=color, width=1.6, capstyle="round", joinstyle="round")
    else:
        canvas.create_line(4, 2, 8, 6, 4, 10, fill=color, width=1.6, capstyle="round", joinstyle="round")


def _ipo_status_style(
    ipo: IpoItem,
    day_role: str = "",
    *,
    event_date: str = "",
    today_iso: str = "",
) -> tuple[str, str, str, str]:
    """Return (label_text, bg, fg, border) for an IPO status/role badge."""
    role = (day_role or "").lower()
    st = (ipo.status or "").strip().lower()
    ev_d = str(event_date or "")[:10]
    td_d = str(today_iso or "")[:10]
    if st == "withdrawn":
        return "WITHDRAWN", RED_PILL_BG, RED, RED_PILL_BORDER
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
                    return lbl, SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL
                lbl = f"{day_prefix} · CLOSES" if day_prefix else "CLOSES"
                return lbl, AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER
            lbl = f"{day_prefix} · LAST DAY" if day_prefix else "CLOSES TODAY"
            return lbl, AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER
        if role == "in_open":
            if td_d and ev_d and ev_d > td_d:
                lbl = f"{day_prefix} · OPENS" if day_prefix else "OPENS"
                return lbl, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
            if td_d and ev_d and ev_d < td_d:
                lbl = day_prefix or "OPEN"
                if still_open_today:
                    return lbl, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
                return lbl, SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL
            lbl = f"{day_prefix} · OPEN" if day_prefix else "OPEN"
            return lbl, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
        if role == "in_active":
            if td_d and ev_d == td_d:
                lbl = f"{day_prefix} · OPEN" if day_prefix else "OPEN"
                return lbl, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
            if td_d and ev_d and ev_d > td_d:
                lbl = day_prefix or "ONGOING"
                return lbl, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
            lbl = day_prefix or "OPEN"
            if still_open_today:
                return lbl, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
            return lbl, SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL
    if role == "in_listing":
        if st == "listed" or (ev_d and td_d and ev_d < td_d):
            return "LISTED", GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
        return "LISTING", ACCENT_PILL_BG, ACCENT_FG, ACCENT_PILL_BORDER
    if st == "open":
        return "OPEN", GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
    if st == "listed":
        return "LISTED", GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER
    if st == "priced":
        return "PRICED", ACCENT_PILL_BG, ACCENT_FG, ACCENT_PILL_BORDER
    if st in ("withdrawn", "closed"):
        return st.upper(), RED_PILL_BG, RED, RED_PILL_BORDER
    if st in ("expected", "upcoming", "filed"):
        return st.upper(), SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL
    return (st.upper() or "IPO"), SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL


def _collapsed_earnings_parts(ev: CalendarDayEvent) -> tuple[str, str, str, str]:
    """Return (symbol, company_short, hour_short, eps_text) for earnings card."""
    item = ev.earnings
    assert item is not None
    cname = ""
    if item.company_name and item.company_name.strip().upper() != item.symbol.upper():
        cname = item.company_name.strip()
        if len(cname) > 22:
            cname = cname[:21] + "…"
    hr = _HOUR_SHORT.get((item.hour or "").lower(), "")
    eps = ""
    if item.eps_actual is not None:
        if item.eps_estimate is not None:
            eps = f"Act {_fmt_eps(item.eps_actual)} (Est {_fmt_eps(item.eps_estimate)})"
        else:
            eps = f"Act {_fmt_eps(item.eps_actual)}"
    elif item.eps_estimate is not None:
        eps = f"Est {_fmt_eps(item.eps_estimate)}"
    return item.symbol, cname, hr, eps


def _collapsed_ipo_parts(ev: CalendarDayEvent, *, today_iso: str = "") -> tuple[str, str, str, str, str, str]:
    """Return (badge_txt, badge_bg, badge_fg, badge_border, title_text, metrics_text)."""
    ipo = ev.ipo
    assert ipo is not None
    badge_txt, badge_bg, badge_fg, badge_border = _ipo_status_style(
        ipo, ev.day_role, event_date=ev.event_date, today_iso=today_iso,
    )
    name = ipo.name.strip()
    if len(name) > 24:
        name = name[:23] + "…"
    metrics: list[str] = []
    if ipo.country == "US":
        title = f"{name} ({ipo.symbol})" if ipo.symbol else name
        if ipo.price_range:
            metrics.append(ipo.price_range)
        size = ipo.issue_size_text or format_compact_money(ipo.deal_value, "$")
        if size:
            metrics.append(size)
    else:
        if ipo.board and not name.lower().endswith(ipo.board.lower()):
            title = f"{name} ({ipo.board})"
        else:
            title = name
        if ipo.price_range:
            metrics.append(ipo.price_range)
        sub = _fmt_sub_times(ipo.subscription_times)
        if sub:
            metrics.append(sub)
        elif ipo.issue_size_text:
            metrics.append(ipo.issue_size_text)
    return badge_txt, badge_bg, badge_fg, badge_border, title, " · ".join(metrics)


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
        super().__init__(parent, bg=SURFACE_SHELL)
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
        self._icon_refs: list = []

        # Publicly inspectable widget references
        self.day_tiles: dict[str, tk.Frame] = {}
        self._tile_meta: dict[str, dict] = {}
        self.event_cards: dict[str, tk.Frame] = {}
        self._card_handles: dict[str, dict] = {}
        self.tile_summaries: dict[str, list[str]] = {}
        self._events_by_date: dict[str, list[CalendarDayEvent]] = {}

        # Typography resolved against this Tk root
        self._f_title = ui_font(10, bold=True)
        self._f_hdr_btn = ui_font(8, bold=True)
        self._f_sm = ui_font(8)
        self._f_sm_b = ui_font(8, bold=True)
        self._f_xs = ui_font(7)
        self._f_xs_b = ui_font(7, bold=True)
        self._f_card = ui_font(9)
        self._f_card_b = ui_font(9, bold=True)
        self._f_mono_sm = mono_font(8, master=self)
        self._f_mono_sm_b = mono_font(8, bold=True, master=self)
        self._f_mono_xs = mono_font(7, master=self)
        self._f_mono_xs_b = mono_font(7, bold=True, master=self)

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
    def _icon(self, name: str, *, tone: str = "muted", size: int = 14) -> tk.PhotoImage:
        img = get_icon(name, tone=tone, size=size, master=self)
        self._icon_refs.append(img)
        return img

    def _today(self) -> date:
        return _to_date_et(self._now_fn())

    def _today_ist(self) -> date:
        return _to_date_ist(self._now_fn())

    def _get_prefs(self) -> dict:
        raw = {}
        getter = getattr(self.ctrl, "get_calendar_prefs", None)
        if callable(getter):
            try:
                raw = dict(getter() or {})
            except Exception as exc:
                log.warning("Failed to read calendar prefs: %s", exc)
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
            except Exception as exc:
                log.warning("Failed to save calendar prefs: %s", exc)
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

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            self._destroyed = True
            self._cancel_jobs()
            self._icon_refs.clear()

    def _cancel_jobs(self) -> None:
        jobs, self._after_jobs = self._after_jobs, []
        for j in jobs:
            try:
                self.after_cancel(j)
            except Exception as exc:
                log.debug("Failed to cancel calendar after job: %s", exc)

    def cleanup(self) -> None:
        self._destroyed = True
        self._cancel_jobs()
        self._icon_refs.clear()

    # ------------------------------------------------------------ UI shell
    def _build_shell(self) -> None:
        # 1. Pinned Command Bento header (fits comfortably inside 680 px)
        self._hdr = tk.Frame(self, bg=SURFACE_DOCK, padx=10, pady=7)
        self._hdr.pack(fill="x")

        hdr_left = tk.Frame(self._hdr, bg=SURFACE_DOCK)
        hdr_left.pack(side="left")

        if not self._is_popout:
            ico_back = get_icon("arrow_left", tone="secondary", size=12, master=self)
            self.btn_back = pill_button(
                hdr_left,
                "Stocks",
                self._handle_back,
                image=ico_back,
                compound="left",
                padx=7,
                pady=3,
                font=self._f_hdr_btn,
            )
            self.btn_back.pack(side="left", padx=(0, 8))
        else:
            self.btn_back = None

        ico_cal = self._icon("calendar", tone="accent_fg", size=14)
        lbl_cal_ico = tk.Label(hdr_left, image=ico_cal, bg=SURFACE_DOCK, bd=0)
        lbl_cal_ico._icon_ref = ico_cal
        lbl_cal_ico.pack(side="left", padx=(0, 5))

        self._lbl_hdr_title = tk.Label(
            hdr_left, text="2-Week Calendar", bg=SURFACE_DOCK, fg=FG, font=self._f_title,
        )
        self._lbl_hdr_title.pack(side="left")
        self._hdr.bind("<Configure>", self._on_hdr_configure, add="+")

        self.lbl_demo_badge = badge_label(
            hdr_left, "DEMO", tone="amber", font=self._f_xs_b, padx=4, pady=0,
        )
        # packed dynamically in refresh() when snapshot.is_demo is True

        hdr_right = tk.Frame(self._hdr, bg=SURFACE_DOCK)
        hdr_right.pack(side="right")

        ico_prev = get_icon("chevron_left", tone="secondary", size=12, master=self)
        self.btn_prev = pill_button(
            hdr_right, "", lambda: self.step_weeks(-1), image=ico_prev, padx=4, pady=3,
        )
        self.btn_prev.pack(side="left")

        self.lbl_range = tk.Label(
            hdr_right,
            text="",
            bg=SURFACE_DOCK,
            fg=FG,
            font=self._f_mono_sm_b,
            padx=5,
        )
        self.lbl_range.pack(side="left")

        ico_next = get_icon("chevron_right", tone="secondary", size=12, master=self)
        self.btn_next = pill_button(
            hdr_right, "", lambda: self.step_weeks(1), image=ico_next, padx=4, pady=3,
        )
        self.btn_next.pack(side="left")

        self.btn_today = pill_button(
            hdr_right, "Today", self.go_today, padx=7, pady=3, font=self._f_hdr_btn,
        )
        self.btn_today.pack(side="left", padx=(6, 0))

        self._ico_refresh_normal = self._icon("refresh", tone="secondary", size=12)
        self._ico_refresh_busy = self._icon("refresh", tone="muted", size=12)
        self.btn_refresh = pill_button(
            hdr_right,
            "Refresh",
            self._force_refresh,
            image=self._ico_refresh_normal,
            compound="left",
            padx=6,
            pady=3,
            font=self._f_hdr_btn,
        )
        self.btn_refresh.pack(side="left", padx=(4, 0))

        if not self._is_popout and callable(self._on_popout):
            ico_pop = get_icon("maximize", tone="secondary", size=12, master=self)
            self.btn_popout = pill_button(
                hdr_right,
                "Pop out",
                self._handle_popout,
                image=ico_pop,
                compound="left",
                padx=6,
                pady=3,
                font=self._f_hdr_btn,
            )
            self.btn_popout.pack(side="left", padx=(4, 0))
        else:
            self.btn_popout = None

        # 1px bottom hairline divider under header
        divider(self, color=BORDER).pack(fill="x")

        # Unified scrollable body: filters + 2x7 grid + drawer header + event cards
        scroll_outer = tk.Frame(self, bg=SURFACE_SHELL)
        scroll_outer.pack(fill="both", expand=True)

        self._canvas = tk.Canvas(scroll_outer, bg=SURFACE_SHELL, highlightthickness=0, bd=0, height=520)
        self._sb = tk.Scrollbar(
            scroll_outer,
            orient="vertical",
            command=self._canvas.yview,
            bd=0,
            highlightthickness=0,
            bg=SURFACE_DOCK,
            troughcolor=SURFACE_SHELL,
            activebackground=SURFACE_HOVER,
        )
        self._canvas.configure(yscrollcommand=self._sb.set)
        self._scroll_inner = tk.Frame(self._canvas, bg=SURFACE_SHELL)
        self._canvas_win = self._canvas.create_window((0, 0), window=self._scroll_inner, anchor="nw")
        self._canvas.pack(side="left", fill="both", expand=True)
        self._sb.pack(side="right", fill="y")

        # 2. Compact Command Bento Filter Bar (inside unified scroll body)
        self._filter_bar = tk.Frame(self._scroll_inner, bg=SURFACE_SHELL, padx=10, pady=7)
        self._filter_bar.pack(fill="x")

        # 3. 2-Week 7-Day Calendar Grid (Mon-Sun x 2 rows)
        self._grid_wrap = tk.Frame(self._scroll_inner, bg=SURFACE_SHELL, padx=10, pady=2)
        self._grid_wrap.pack(fill="x")
        for col_idx, wd in enumerate(_WEEKDAYS):
            self._grid_wrap.columnconfigure(col_idx, weight=1, uniform="cal_col")
            tk.Label(
                self._grid_wrap,
                text=wd,
                bg=SURFACE_SHELL,
                fg=DIM if col_idx < 5 else "#5B6273",
                font=self._f_xs_b,
                anchor="center",
                pady=2,
            ).grid(row=0, column=col_idx, sticky="ew", padx=2)
        self._grid_cells_frame = self._grid_wrap

        # 4. Drawer Header Bar
        divider(self._scroll_inner, color=BORDER).pack(fill="x", pady=(8, 0))
        self._drawer_hdr = tk.Frame(self._scroll_inner, bg=SURFACE_DOCK, padx=10, pady=6)
        self._drawer_hdr.pack(fill="x")

        self.lbl_drawer_title = tk.Label(
            self._drawer_hdr, text="", bg=SURFACE_DOCK, fg=FG, font=self._f_card_b, anchor="w",
        )
        self.lbl_drawer_title.pack(side="left")

        self.btn_view_mode = pill_button(
            self._drawer_hdr, "All 2w List", self.toggle_view_mode,
            active=False, padx=8, pady=2, font=self._f_sm_b,
        )
        self.btn_view_mode.pack(side="right")

        self.lbl_refresh_status = tk.Label(
            self._drawer_hdr,
            text="",
            bg=AMBER_PILL_BG,
            fg=AMBER,
            font=self._f_xs_b,
            padx=6,
            pady=1,
            highlightthickness=1,
            highlightbackground=AMBER_PILL_BORDER,
            highlightcolor=AMBER_PILL_BORDER,
        )
        divider(self._scroll_inner, color=BORDER).pack(fill="x")

        # 5. Event Cards Container (inside same unified scroll body)
        self._drawer_inner = tk.Frame(self._scroll_inner, bg=SURFACE_SHELL, padx=10, pady=8)
        self._drawer_inner.pack(fill="x")

        self._scroll_inner.bind("<Configure>", lambda _e: self._sync_scrollregion())
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.bind("<MouseWheel>", self._on_wheel, add="+")
        self._canvas.bind("<Button-4>", self._on_wheel, add="+")
        self._canvas.bind("<Button-5>", self._on_wheel, add="+")
        _bind_wheel_recursive(self._scroll_inner, self._on_wheel)

    def _on_hdr_configure(self, event) -> None:
        title_lbl = getattr(self, "_lbl_hdr_title", None)
        if title_lbl is None:
            return
        try:
            w = int(getattr(event, "width", 0) or 0)
            want = "Calendar" if (w > 0 and w < 620) else "2-Week Calendar"
            if title_lbl.cget("text") != want:
                title_lbl.config(text=want)
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event) -> None:
        try:
            cw = max(1, int(event.width))
            self._canvas.itemconfigure(self._canvas_win, width=cw)
            self._update_drawer_wraplengths(cw)
            self._sync_scrollregion()
        except tk.TclError:
            pass

    def _update_drawer_wraplengths(self, cw: Optional[int] = None) -> None:
        try:
            if cw is None:
                cw = int(self._canvas.winfo_width() or 0)
            if cw <= 1:
                return
            banner_wrap = max(220, cw - 72)
            empty_wrap = max(180, cw - 150)
            for lbl, kind in getattr(self, "_wrap_labels", ()):
                if lbl.winfo_exists():
                    target = empty_wrap if kind == "empty" else banner_wrap
                    if int(float(lbl.cget("wraplength"))) != target:
                        lbl.config(wraplength=target)
        except tk.TclError:
            pass

    def _sync_scrollregion(self) -> None:
        try:
            self._canvas.update_idletasks()
            bbox = self._canvas.bbox("all")
            if bbox:
                self._canvas.configure(scrollregion=bbox)
                content_h = max(0, int(bbox[3] - bbox[1]))
                canvas_h = int(self._canvas.winfo_height() or 0)
                if canvas_h > 1 and content_h <= canvas_h + 1:
                    if self._sb.winfo_manager():
                        self._sb.pack_forget()
                    self._canvas.yview_moveto(0.0)
                elif not self._sb.winfo_manager():
                    self._sb.pack(side="right", fill="y")
        except tk.TclError:
            pass

    def sync_scroll_viewport(self, max_body_h: Optional[int] = None) -> None:
        """Keep the unified canvas scrollregion synchronized with the workspace shell."""
        if self._destroyed:
            return
        self._sync_scrollregion()

    def on_mousewheel(self, event) -> str:
        """Public mousewheel entrypoint used by WidgetView view-stack routing."""
        self._on_wheel(event)
        return "break"

    def _on_wheel(self, event) -> str:
        step = _wheel_delta(event)
        if not step:
            return "break"
        try:
            first, last = self._canvas.yview()
            if first <= 0.0 and last >= 1.0:
                return "break"
            self._canvas.yview_scroll(step * 2, "units")
        except tk.TclError:
            pass
        return "break"

    # ------------------------------------------------------------ actions
    def _handle_back(self) -> None:
        if callable(self._on_back):
            self._on_back()

    def _handle_popout(self) -> None:
        if callable(self._on_popout):
            self._on_popout()

    def refresh_async(self, *, force: bool = False) -> None:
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
            if _err is not None:
                log.warning("Calendar refresh returned error: %s", _err)
            if self._destroyed:
                return
            try:
                self.after(0, self._finish_refresh)
            except tk.TclError:
                self._refreshing = False

        try:
            refresher(callback=_done, force=force)
        except Exception as exc:
            log.warning("Calendar refresh_async failed: %s", exc)
            self._refreshing = False
            self._sync_refresh_indicator()

    def _force_refresh(self) -> None:
        self.refresh_async(force=True)

    def _finish_refresh(self) -> None:
        self._refreshing = False
        if self._destroyed:
            return
        self._sync_refresh_indicator()
        self.refresh()

    def _sync_refresh_indicator(self) -> None:
        try:
            if self._refreshing:
                self.btn_refresh.config(
                    state="disabled",
                    text="…",
                    image=self._ico_refresh_busy,
                    fg=MUTED,
                    disabledforeground=DIM,
                    cursor="arrow",
                    bg=SURFACE_INSET,
                    highlightbackground=BORDER_INSET,
                    highlightcolor=BORDER_INSET,
                )
                self.btn_refresh._icon_ref = self._ico_refresh_busy
                self.lbl_refresh_status.config(text="Refreshing...")
                if not self.lbl_refresh_status.winfo_manager():
                    self.lbl_refresh_status.pack(side="right", padx=(0, 8))
            else:
                self.btn_refresh.config(
                    state="normal",
                    text="Refresh",
                    image=self._ico_refresh_normal,
                    fg=FG_SECONDARY,
                    disabledforeground=DIM,
                    cursor="hand2",
                    bg=SURFACE_CTRL,
                    highlightbackground=BORDER_CTRL,
                    highlightcolor=BORDER_CTRL,
                )
                self.btn_refresh._icon_ref = self._ico_refresh_normal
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
                except Exception as exc:
                    log.warning("Failed to persist view_mode=day: %s", exc)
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
        bg = _CARD_EXP_BG if is_exp else SURFACE_CARD
        border = ACCENT if is_exp else BORDER
        try:
            handle["card"].config(bg=bg, highlightbackground=border, highlightcolor=border)
            for w in handle["hdr_bg_widgets"]:
                w.config(bg=bg)
            _draw_chevron(handle["chevron"], is_exp, ACCENT_FG if is_exp else MUTED)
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
        cal_end = end if end.weekday() == 6 else (end + timedelta(days=6 - end.weekday()))

        snap = None
        getter = getattr(self.ctrl, "get_calendar_snapshot", None)
        if callable(getter):
            try:
                snap = getter()
            except Exception as exc:
                log.warning("Failed to read calendar snapshot: %s", exc)
                snap = None
        if snap is None:
            snap = CalendarSnapshot()
        self._snapshot = snap

        # Header range + Today button + DEMO badge
        self.lbl_range.config(text=_fmt_range_label(start, grid_end))
        if self.week_offset != 0:
            self.btn_today.config(
                state="normal",
                fg=FG_SECONDARY,
                disabledforeground=DIM,
                cursor="hand2",
                bg=SURFACE_CTRL,
                highlightbackground=BORDER_CTRL,
                highlightcolor=BORDER_CTRL,
            )
        else:
            self.btn_today.config(
                state="disabled",
                fg=DIM,
                disabledforeground=DIM,
                cursor="arrow",
                bg=SURFACE_INSET,
                highlightbackground=BORDER_INSET,
                highlightcolor=BORDER_INSET,
            )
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

        row1 = tk.Frame(self._filter_bar, bg=SURFACE_SHELL)
        row1.pack(fill="x")

        # Segmented type pills: All | Earnings | IPOs
        type_wrap = card_frame(row1, inset=True, padx=2, pady=2)
        type_wrap.pack(side="left")
        for idx, (val, lbl) in enumerate((("all", "All"), ("earnings", "Earnings"), ("ipo", "IPOs"))):
            pill_button(
                type_wrap,
                lbl,
                lambda v=val: self._update_prefs({"type_filter": v}),
                active=(tf == val),
                padx=9,
                pady=2,
                font=self._f_sm_b,
            ).pack(side="left", padx=(0 if idx == 0 else 2, 0))

        # Right-aligned segmented scope / region pills
        right_wrap = card_frame(row1, inset=True, padx=2, pady=2)
        right_wrap.pack(side="right")
        if tf != "ipo":
            for idx, (val, lbl) in enumerate((("watchlist", "Watchlist"), ("major", "Major"), ("all", "All Mkt"))):
                pill_button(
                    right_wrap,
                    lbl,
                    lambda v=val: self._update_prefs({"earnings_scope": v}),
                    active=(es == val),
                    padx=8,
                    pady=2,
                    font=self._f_sm_b,
                ).pack(side="left", padx=(0 if idx == 0 else 2, 0))
        else:
            for idx, (val, lbl) in enumerate((("all", "All"), ("us", "US"), ("in", "IN"))):
                pill_button(
                    right_wrap,
                    lbl,
                    lambda v=val: self._update_prefs({"ipo_region": v}),
                    active=(reg == val),
                    padx=9,
                    pady=2,
                    font=self._f_sm_b,
                ).pack(side="left", padx=(0 if idx == 0 else 2, 0))

        # Compact sub-pill strip for IPO region + India board
        show_ipo_row = (tf == "all") or (tf == "ipo" and reg in ("all", "in"))
        if show_ipo_row:
            row2 = card_frame(self._filter_bar, inset=True, padx=6, pady=3)
            row2.pack(fill="x", pady=(5, 0))

            if tf == "all":
                tk.Label(
                    row2, text="IPO", bg=SURFACE_INSET, fg=DIM, font=self._f_xs_b,
                ).pack(side="left", padx=(0, 5))
                for val, lbl in (("all", "All"), ("us", "US"), ("in", "IN")):
                    pill_button(
                        row2,
                        lbl,
                        lambda v=val: self._update_prefs({"ipo_region": v}),
                        active=(reg == val),
                        padx=7,
                        pady=1,
                        font=self._f_xs_b if reg == val else self._f_xs,
                    ).pack(side="left", padx=(0, 3))

            if reg in ("all", "in"):
                if tf == "all":
                    divider(row2, color=BORDER_INSET, orient="vertical").pack(
                        side="left", fill="y", padx=(5, 7), pady=1,
                    )
                tk.Label(
                    row2, text="BOARD", bg=SURFACE_INSET, fg=DIM, font=self._f_xs_b,
                ).pack(side="left", padx=(0, 5))
                for val, lbl in (("all", "All"), ("mainboard", "Main"), ("sme", "SME")):
                    pill_button(
                        row2,
                        lbl,
                        lambda v=val: self._update_prefs({"india_board": v}),
                        active=(brd == val),
                        padx=7,
                        pady=1,
                        font=self._f_xs_b if brd == val else self._f_xs,
                    ).pack(side="left", padx=(0, 3))

        _bind_wheel_recursive(self._filter_bar, self._on_wheel)

    def _tile_lines_for_events(
        self,
        events: list[CalendarDayEvent],
        *,
        tile_iso: str = "",
        today_iso: str = "",
        today_in_iso: str = "",
    ) -> list[tuple[str, str, str, str, bool]]:
        """Build up to 3 concise semantic badge lines: (text, bg, fg, border, bold)."""
        if not events:
            return []
        in_today = today_in_iso or today_iso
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
                elif (ev.ipo.status or "").strip().lower() == "withdrawn":
                    continue
                elif role == "in_close":
                    in_close += 1
                elif role == "in_open":
                    in_open += 1
                elif role == "in_listing":
                    in_listing += 1
                else:
                    in_active += 1

        candidates: list[tuple[str, str, str, str, bool]] = []
        if wl_syms:
            extra = f" +{len(wl_syms) - 1}" if len(wl_syms) > 1 else ""
            candidates.append((f"{wl_syms[0]}{extra}", AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, True))
        if in_close:
            if in_today and tile_iso != in_today:
                if tile_iso and tile_iso < in_today:
                    candidates.append((f"IN {in_close} Closed", SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL, False))
                else:
                    candidates.append((f"IN {in_close} Closes", AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, False))
            else:
                candidates.append((f"IN {in_close} Last Day!", AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, True))
        open_total = in_open + in_active
        if open_total:
            if in_today and tile_iso and tile_iso > in_today and in_open and not in_active:
                open_txt = f"IN {in_open} Opens"
            else:
                open_txt = f"IN {open_total} Open"
            candidates.append((open_txt, GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER, False))
        if in_listing:
            if in_today and tile_iso and tile_iso < in_today:
                candidates.append((f"IN {in_listing} Listed", GREEN_PILL_BG, GREEN, GREEN_PILL_BORDER, False))
            else:
                candidates.append((f"IN {in_listing} List", ACCENT_PILL_BG, ACCENT_FG, ACCENT_PILL_BORDER, False))

        tail_parts: list[str] = []
        if non_wl_earnings:
            tail_parts.append(f"{non_wl_earnings}E")
        if us_ipos:
            tail_parts.append(f"US {us_ipos}")

        if len(candidates) >= 3:
            if tail_parts:
                candidates = candidates[:2] + [(" · ".join(tail_parts), SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL, False)]
            else:
                candidates = candidates[:3]
        elif tail_parts:
            if len(candidates) == 2:
                candidates.append((" · ".join(tail_parts), SURFACE_CTRL, FG_SUBTLE, BORDER_CTRL, False))
            else:
                if non_wl_earnings:
                    candidates.append((f"{non_wl_earnings}E", AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, False))
                if us_ipos:
                    candidates.append((f"US {us_ipos}", ACCENT_PILL_BG, ACCENT_FG, ACCENT_PILL_BORDER, False))
        return candidates[:3]

    def _tile_visual_params(self, is_sel: bool, is_today: bool, is_hol: bool, is_weekend: bool):
        if is_sel and is_today:
            return ACCENT_ACTIVE_BG, ACCENT, 2, FG_WHITE, self._f_sm_b
        if is_sel:
            return ACCENT_ACTIVE_BG, ACCENT_FG, 2, FG_WHITE, self._f_sm_b
        if is_today:
            return SURFACE_CARD, ACCENT, 2, ACCENT_FG, self._f_sm_b
        if is_hol:
            return SURFACE_QUIET, BORDER_QUIET, 1, MUTED, self._f_sm
        if is_weekend:
            return SURFACE_QUIET, BORDER_QUIET, 1, MUTED, self._f_sm
        return SURFACE_CARD, BORDER, 1, FG, self._f_sm

    def _apply_tile_visual(self, iso: str, selected: bool) -> None:
        meta = self._tile_meta.get(iso)
        if not meta:
            return
        tile_bg, border, thick, date_fg, date_font = self._tile_visual_params(
            selected, meta["is_today"], meta["is_hol"], meta["is_weekend"],
        )
        if meta.get("compact_date"):
            date_font = self._f_xs_b if (selected or meta["is_today"]) else self._f_xs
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
            meta["tile"].config(bg=SURFACE_HOVER)
            for w in meta["bg_widgets"]:
                w.config(bg=SURFACE_HOVER)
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
            meta["tile"].config(bg=bg)
            for w in meta["bg_widgets"]:
                w.config(bg=bg)
        except tk.TclError:
            pass

    def _render_grid(self, grid_dates: list[list[date]], today: date, us_hols: set[date]) -> None:
        for tile in list(self.day_tiles.values()):
            try:
                tile.destroy()
            except tk.TclError:
                pass
        self.day_tiles.clear()
        self._tile_meta.clear()
        self.tile_summaries.clear()

        for r_idx, week in enumerate(grid_dates):
            self._grid_wrap.rowconfigure(r_idx + 1, minsize=72, uniform="cal_row")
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
                    padx=3,
                    pady=4,
                )
                tile.grid(row=r_idx + 1, column=c_idx, sticky="nsew", padx=2, pady=2)

                # Top line inside tile: date + optional TODAY / US Hol badge
                top = tk.Frame(tile, bg=tile_bg)
                top.pack(fill="x")

                show_month = (r_idx == 0 and c_idx == 0) or (d.day == 1)
                date_lbl = tk.Label(
                    top,
                    text=_fmt_short_date(d, with_month=show_month),
                    bg=tile_bg,
                    fg=date_fg,
                    font=(self._f_xs_b if (is_today or is_sel) else self._f_xs) if (show_month and (is_today or is_hol)) else date_font,
                    anchor="w",
                )
                date_lbl.pack(side="left")

                if is_today:
                    badge_label(
                        top,
                        "TODAY",
                        bg=ACCENT,
                        fg=FG_WHITE,
                        border=ACCENT,
                        font=self._f_xs_b,
                        padx=2,
                        pady=0,
                        highlightthickness=0,
                    ).pack(side="right")
                elif is_hol:
                    badge_label(
                        top,
                        "US Hol",
                        bg=SURFACE_INSET,
                        fg=DIM,
                        border=BORDER_INSET,
                        font=self._f_xs,
                        padx=2,
                        pady=0,
                        highlightthickness=0,
                    ).pack(side="right")

                # Semantic tinted count pills (max 3 tight rows)
                lines = self._tile_lines_for_events(
                    events,
                    tile_iso=iso,
                    today_iso=today.isoformat(),
                    today_in_iso=self._today_ist().isoformat(),
                )
                self.tile_summaries[iso] = [txt for txt, _bg, _fg, _br, _b in lines]
                body = tk.Frame(tile, bg=tile_bg)
                body.pack(fill="both", expand=True, pady=(3, 0))
                bg_widgets: list[tk.Misc] = [tile, top, date_lbl, body]
                for txt, p_bg, p_fg, p_br, bold in lines:
                    lbl = badge_label(
                        body,
                        txt,
                        bg=p_bg,
                        fg=p_fg,
                        border=p_br,
                        font=self._f_xs_b if bold else self._f_xs,
                        padx=2,
                        pady=0,
                        anchor="w",
                    )
                    lbl.pack(fill="x", pady=(1, 0))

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
                    "compact_date": bool(show_month and (is_today or is_hol)),
                    "cur_bg": tile_bg,
                }

        _bind_wheel_recursive(self._grid_wrap, self._on_wheel)

    def _render_drawer(self, prefs: dict) -> None:
        for ch in list(self._drawer_inner.winfo_children()):
            ch.destroy()
        self.event_cards.clear()
        self._card_handles.clear()
        self._wrap_labels: list[tuple[tk.Label, str]] = []

        mode = prefs.get("view_mode", "day")
        if mode == "list":
            ordered_events = [
                ev
                for _iso, evs in sorted(self._events_by_date.items())
                for ev in evs
            ]
            self.lbl_drawer_title.config(
                text=f"All 2 Weeks  ({len(ordered_events)} event{'s' if len(ordered_events) != 1 else ''})",
            )
            self.btn_view_mode.config(text="Day View")
            self.btn_view_mode.set_active(True)
        else:
            sel = _parse_iso_date(self.selected_date) or self._today()
            ordered_events = list(self._events_by_date.get(self.selected_date, []))
            self.lbl_drawer_title.config(
                text=f"{_fmt_day_header(sel)}  ({len(ordered_events)} event{'s' if len(ordered_events) != 1 else ''})",
            )
            self.btn_view_mode.config(text="All 2w List")
            self.btn_view_mode.set_active(False)

        if not ordered_events:
            self._build_empty_state(mode)
        else:
            last_date = ""
            for ev in ordered_events:
                if mode == "list" and ev.event_date != last_date:
                    last_date = ev.event_date
                    d_obj = _parse_iso_date(ev.event_date)
                    hdr_txt = _fmt_day_header(d_obj) if d_obj else ev.event_date
                    hdr_row = tk.Frame(self._drawer_inner, bg=SURFACE_SHELL)
                    hdr_row.pack(fill="x", pady=(8, 3))
                    tk.Label(
                        hdr_row,
                        text=hdr_txt.upper(),
                        bg=SURFACE_SHELL,
                        fg=ACCENT_FG,
                        font=self._f_mono_xs_b,
                        anchor="w",
                    ).pack(side="left", padx=(2, 8))
                    divider(hdr_row, color=BORDER).pack(side="left", fill="x", expand=True, pady=1)
                self._build_event_card(self._drawer_inner, ev)

        self._render_error_banners()
        _bind_wheel_recursive(self._drawer_inner, self._on_wheel)
        self._update_drawer_wraplengths()
        self._sync_scrollregion()

    def _build_empty_state(self, mode: str) -> None:
        box = card_frame(self._drawer_inner, quiet=True, padx=16, pady=18)
        box.pack(fill="x", pady=4)

        row = tk.Frame(box, bg=SURFACE_QUIET)
        row.pack(fill="x")

        ico = get_icon("calendar", tone="dim", size=16, master=self)
        ico_lbl = tk.Label(row, image=ico, bg=SURFACE_QUIET, bd=0)
        ico_lbl._icon_ref = ico
        ico_lbl.pack(side="left", padx=(0, 10))

        if mode == "list":
            empty_txt = "No matching events in this 2-week window."
        else:
            sel = _parse_iso_date(self.selected_date) or self._today()
            empty_txt = f"No matching events on {_fmt_day_header(sel)}. Click another day or switch to All 2w List."

        empty_lbl = tk.Label(
            row,
            text=empty_txt,
            bg=SURFACE_QUIET,
            fg=MUTED,
            font=self._f_card,
            wraplength=460,
            justify="left",
            anchor="w",
        )
        empty_lbl.pack(side="left", fill="x", expand=True)
        if not hasattr(self, "_wrap_labels"):
            self._wrap_labels = []
        self._wrap_labels.append((empty_lbl, "empty"))

        if mode != "list":
            pill_button(
                row,
                "All 2w List",
                self.toggle_view_mode,
                padx=9,
                pady=3,
                font=self._f_sm_b,
            ).pack(side="right", padx=(10, 0))

    def _on_card_enter(self, event_id: str) -> None:
        if event_id in self._expanded_ids:
            return
        handle = self._card_handles.get(event_id)
        if not handle:
            return
        try:
            for w in handle["hdr_bg_widgets"]:
                w.config(bg=SURFACE_HOVER)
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
                w.config(bg=SURFACE_CARD)
        except tk.TclError:
            pass

    def _card_rail_color(self, ev: CalendarDayEvent) -> str:
        if ev.kind == "earnings" and ev.earnings is not None:
            if ev.in_watchlist:
                return AMBER_SOLID
            return ACCENT if ev.earnings.is_major else BORDER_CTRL
        if ev.kind == "ipo" and ev.ipo is not None:
            role = (ev.day_role or "").lower()
            st = (ev.ipo.status or "").strip().lower()
            if st in ("withdrawn", "closed"):
                return RED_SOLID
            if role == "in_close":
                return AMBER_SOLID
            if role in ("in_open", "in_active") or st in ("open", "listed"):
                return GREEN_SOLID
            return ACCENT
        return BORDER_CTRL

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
        divider(wrap, color=BORDER).pack(fill="x", padx=10)
        detail = tk.Frame(wrap, bg=bg, padx=12, pady=10)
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
        bg = _CARD_EXP_BG if is_exp else SURFACE_CARD
        border = ACCENT if is_exp else BORDER

        card = tk.Frame(
            parent, bg=bg, highlightthickness=1, highlightbackground=border, highlightcolor=border,
        )
        card.pack(fill="x", pady=3)

        top_shell = tk.Frame(card, bg=bg)
        top_shell.pack(fill="x")

        # 3px semantic left rail
        tk.Frame(top_shell, bg=self._card_rail_color(ev), width=3, bd=0).pack(side="left", fill="y")

        hdr = tk.Frame(top_shell, bg=bg, padx=9, pady=7)
        hdr.pack(side="left", fill="x", expand=True)

        chevron = tk.Canvas(hdr, width=12, height=12, bg=bg, highlightthickness=0, bd=0)
        _draw_chevron(chevron, is_exp, ACCENT_FG if is_exp else MUTED)
        chevron.pack(side="left", padx=(0, 7))
        hdr_bg_widgets: list[tk.Misc] = [top_shell, hdr, chevron]

        today_iso = self._today().isoformat()
        today_in_iso = self._today_ist().isoformat()
        if ev.kind == "earnings" and ev.earnings is not None:
            sym, cname, hr, eps = _collapsed_earnings_parts(ev)
            lbl_sym = tk.Label(
                hdr,
                text=sym,
                bg=bg,
                fg=AMBER if ev.in_watchlist else FG,
                font=self._f_mono_sm_b,
                anchor="w",
            )
            lbl_sym.pack(side="left")
            hdr_bg_widgets.append(lbl_sym)

            if eps:
                lbl_eps = tk.Label(
                    hdr, text=eps, bg=bg, fg=FG_SECONDARY, font=self._f_mono_sm, anchor="e",
                )
                lbl_eps.pack(side="right", padx=(8, 0))
                hdr_bg_widgets.append(lbl_eps)

            if cname:
                lbl_name = tk.Label(
                    hdr, text=cname, bg=bg, fg=MUTED, font=self._f_card, anchor="w",
                )
                lbl_name.pack(side="left", padx=(7, 0))
                hdr_bg_widgets.append(lbl_name)

            if ev.in_watchlist:
                badge_label(
                    hdr, "WL", tone="amber", font=self._f_xs_b, padx=4, pady=0,
                ).pack(side="left", padx=(7, 0))

            if hr:
                badge_label(
                    hdr, hr, tone="neutral", font=self._f_mono_xs_b, padx=4, pady=0,
                ).pack(side="left", padx=(6, 0))

        elif ev.kind == "ipo" and ev.ipo is not None:
            country = ev.ipo.country
            ipo_today_iso = today_in_iso if country == "IN" else today_iso
            badge_txt, badge_bg, badge_fg, badge_br, title, metrics = _collapsed_ipo_parts(
                ev, today_iso=ipo_today_iso,
            )
            badge_label(
                hdr, country, tone="neutral", font=self._f_mono_xs_b, padx=4, pady=0,
            ).pack(side="left", padx=(0, 4))
            badge_label(
                hdr, badge_txt, bg=badge_bg, fg=badge_fg, border=badge_br, font=self._f_xs_b, padx=5, pady=0,
            ).pack(side="left", padx=(0, 7))

            if metrics:
                lbl_met = tk.Label(
                    hdr, text=metrics, bg=bg, fg=FG_SECONDARY, font=self._f_mono_sm, anchor="e",
                )
                lbl_met.pack(side="right", padx=(8, 0))
                hdr_bg_widgets.append(lbl_met)

            lbl_title = tk.Label(
                hdr, text=title, bg=bg, fg=FG, font=self._f_card_b if ev.day_role == "in_close" else self._f_card, anchor="w",
            )
            lbl_title.pack(side="left", fill="x", expand=True)
            hdr_bg_widgets.append(lbl_title)

        _bind_click_recursive(top_shell, lambda _e, eid=ev.event_id: self.toggle_expand(eid))
        top_shell.bind("<Enter>", lambda _e, eid=ev.event_id: self._on_card_enter(eid))
        top_shell.bind("<Leave>", lambda _e, eid=ev.event_id: self._on_card_leave(eid))

        handle = {
            "ev": ev,
            "card": card,
            "hdr_bg_widgets": hdr_bg_widgets,
            "chevron": chevron,
            "detail_wrap": None,
        }
        self._card_handles[ev.event_id] = handle
        if is_exp:
            self._attach_card_detail(handle, bg)

        self.event_cards[ev.event_id] = card
        return card

    def _add_kv_grid(self, parent: tk.Misc, rows: list[tuple[str, str, str]], _bg: str) -> None:
        """Render clean 2-column Command Bento inset key/value readout grid."""
        well = card_frame(parent, inset=True, padx=10, pady=8)
        well.pack(fill="x", pady=(6, 8))
        well.columnconfigure(0, weight=1, uniform="kv_col")
        well.columnconfigure(1, weight=1, uniform="kv_col")
        for idx, (k, v, fg) in enumerate(rows):
            r, c = divmod(idx, 2)
            cell = tk.Frame(well, bg=SURFACE_INSET)
            cell.grid(row=r, column=c, sticky="ew", padx=(0, 10), pady=2)
            tk.Label(
                cell, text=f"{k}:", bg=SURFACE_INSET, fg=MUTED, font=self._f_sm, anchor="w",
            ).pack(side="left", padx=(0, 5))
            tk.Label(
                cell, text=v, bg=SURFACE_INSET, fg=fg, font=self._f_mono_sm_b, anchor="w",
            ).pack(side="left")

    def _populate_earnings_detail(self, parent: tk.Misc, ev: CalendarDayEvent, item: EarningsItem, bg: str) -> None:
        top = tk.Frame(parent, bg=bg)
        top.pack(fill="x")
        title = item.symbol
        if item.company_name and item.company_name.strip().upper() != item.symbol.upper():
            title = f"{item.company_name.strip()} ({item.symbol})"
        tk.Label(top, text=title, bg=bg, fg=FG, font=self._f_card_b, anchor="w").pack(side="left")
        if ev.in_watchlist:
            badge_label(top, "In Watchlist", tone="amber", font=self._f_xs_b, padx=5, pady=1).pack(side="left", padx=(7, 0))
        if item.is_major and not ev.in_watchlist:
            badge_label(top, "MAJOR", tone="accent", font=self._f_xs_b, padx=5, pady=1).pack(side="left", padx=(7, 0))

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
            ("Session", hr_long, FG_SECONDARY),
            ("Quarter", q_txt, FG),
            ("EPS Est", eps_est_txt, FG),
            ("EPS Actual", eps_act_txt, eps_fg),
            ("Rev Est / Act", f"{rev_est_txt} / {rev_act_txt}", FG),
        ], bg)

        btns = tk.Frame(parent, bg=bg)
        btns.pack(fill="x", pady=(2, 0))
        if callable(self._on_open_chart):
            ico_ext = get_icon("external_link", tone="secondary", size=12, master=self)
            pill_button(
                btns,
                "Open Chart",
                lambda s=item.symbol: self._on_open_chart(s),
                image=ico_ext,
                compound="left",
                padx=9,
                pady=3,
                font=self._f_sm_b,
            ).pack(side="left", padx=(0, 6))
        if ev.in_watchlist:
            if callable(self._on_edit_stock):
                ico_edit = get_icon("pencil", tone="secondary", size=12, master=self)
                pill_button(
                    btns,
                    "Edit Stock",
                    lambda s=item.symbol: self._on_edit_stock(s),
                    image=ico_edit,
                    compound="left",
                    padx=9,
                    pady=3,
                    font=self._f_sm_b,
                ).pack(side="left")
            else:
                ico_chk = get_icon("check", tone="green", size=12, master=self)
                chk_lbl = tk.Label(
                    btns,
                    text="Tracked",
                    image=ico_chk,
                    compound="left",
                    bg=GREEN_PILL_BG,
                    fg=GREEN,
                    font=self._f_sm_b,
                    padx=8,
                    pady=2,
                    highlightthickness=1,
                    highlightbackground=GREEN_PILL_BORDER,
                    highlightcolor=GREEN_PILL_BORDER,
                )
                chk_lbl._icon_ref = ico_chk
                chk_lbl.pack(side="left")
        else:
            if callable(self._on_add_stock):
                ico_plus = get_icon("plus", tone="white", size=12, master=self)
                pill_button(
                    btns,
                    "Add to Watchlist",
                    lambda s=item.symbol: self._on_add_stock(s),
                    primary=True,
                    image=ico_plus,
                    compound="left",
                    padx=10,
                    pady=3,
                    font=self._f_sm_b,
                ).pack(side="left")

    def _populate_us_ipo_detail(self, parent: tk.Misc, ev: CalendarDayEvent, ipo: IpoItem, bg: str) -> None:
        top = tk.Frame(parent, bg=bg)
        top.pack(fill="x")
        title = f"{ipo.name} ({ipo.symbol})" if ipo.symbol else ipo.name
        tk.Label(top, text=title, bg=bg, fg=FG, font=self._f_card_b, anchor="w").pack(side="left")
        today_in_iso = self._today_ist().isoformat()
        badge_txt, badge_bg, badge_fg, badge_br = _ipo_status_style(
            ipo, ev.day_role, event_date=ev.event_date, today_iso=today_in_iso,
        )
        badge_label(
            top, badge_txt, bg=badge_bg, fg=badge_fg, border=badge_br, font=self._f_xs_b, padx=5, pady=1,
        ).pack(side="left", padx=(7, 0))
        if ipo.exchange:
            badge_label(top, ipo.exchange, tone="neutral", font=self._f_xs, padx=5, pady=1).pack(side="left", padx=(4, 0))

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
            ico_ext = get_icon("external_link", tone="secondary", size=12, master=self)
            pill_button(
                btns,
                "Open Chart",
                lambda s=ipo.symbol: self._on_open_chart(s),
                image=ico_ext,
                compound="left",
                padx=9,
                pady=3,
                font=self._f_sm_b,
            ).pack(side="left", padx=(0, 6))
        if ipo.url:
            ico_ext2 = get_icon("external_link", tone="secondary", size=12, master=self)
            pill_button(
                btns,
                "Open IPO Page",
                lambda u=ipo.url: self._open_url(u),
                image=ico_ext2,
                compound="left",
                padx=9,
                pady=3,
                font=self._f_sm_b,
            ).pack(side="left")

    def _populate_in_ipo_detail(self, parent: tk.Misc, ev: CalendarDayEvent, ipo: IpoItem, bg: str) -> None:
        top = tk.Frame(parent, bg=bg)
        top.pack(fill="x")
        tk.Label(top, text=ipo.name, bg=bg, fg=FG, font=self._f_card_b, anchor="w").pack(side="left")
        if ipo.board:
            tone = "accent" if ipo.board.lower() == "mainboard" else "neutral"
            badge_label(top, ipo.board, tone=tone, font=self._f_xs_b, padx=5, pady=1).pack(side="left", padx=(7, 0))
        today_in_iso = self._today_ist().isoformat()
        badge_txt, badge_bg, badge_fg, badge_br = _ipo_status_style(
            ipo, ev.day_role, event_date=ev.event_date, today_iso=today_in_iso,
        )
        badge_label(
            top, badge_txt, bg=badge_bg, fg=badge_fg, border=badge_br, font=self._f_xs_b, padx=5, pady=1,
        ).pack(side="left", padx=(4, 0))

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
            ("Listing Date", _fmt_full_date(ipo.listing_date), ACCENT_FG if ev.day_role == "in_listing" else FG),
            ("Price Band", ipo.price_range or "—", FG),
            ("Lot / Min Inv", f"{lot_txt} · {min_inv_txt}" if ipo.lot_size and ipo.min_investment else (lot_txt if ipo.lot_size else min_inv_txt), FG),
            ("Issue Size", issue_txt, FG),
            ("Subscription", sub_txt, AMBER if (ipo.subscription_times and ipo.subscription_times >= 1.0) else FG),
        ]
        if ev.day_role in ("in_open", "in_active", "in_close"):
            prog = india_ipo_day_progress(ipo, ev.event_date)
            if prog is not None:
                is_withdrawn = (ipo.status or "").strip().lower() == "withdrawn"
                ev_d = str(ev.event_date or "")[:10]
                is_last_day_live = (ev.day_role == "in_close" and ev_d == today_in_iso and not is_withdrawn)
                is_past_close = (ev.day_role == "in_close" and bool(ev_d) and ev_d < today_in_iso and not is_withdrawn)
                if is_withdrawn:
                    bid_txt, bid_fg = f"Day {prog[0]} of {prog[1]} (Withdrawn)", RED
                elif is_last_day_live:
                    bid_txt, bid_fg = f"Day {prog[0]} of {prog[1]} (Last Day)", AMBER
                elif is_past_close:
                    bid_txt, bid_fg = f"Day {prog[0]} of {prog[1]} (Closed)", FG_SUBTLE
                elif ev.day_role == "in_close":
                    bid_txt, bid_fg = f"Day {prog[0]} of {prog[1]} (Closes)", AMBER
                else:
                    bid_txt, bid_fg = f"Day {prog[0]} of {prog[1]}", GREEN
                rows.insert(0, ("Bidding Day", bid_txt, bid_fg))
        if ipo.listing_gain_pct is not None:
            rows.append(("Listing Gain", gain_txt, gain_fg))
        self._add_kv_grid(parent, rows, bg)

        if ipo.url:
            btns = tk.Frame(parent, bg=bg)
            btns.pack(fill="x", pady=(2, 0))
            ico_ext = get_icon("external_link", tone="secondary", size=12, master=self)
            pill_button(
                btns,
                "Open IPO Page",
                lambda u=ipo.url: self._open_url(u),
                image=ico_ext,
                compound="left",
                padx=9,
                pady=3,
                font=self._f_sm_b,
            ).pack(side="left")

    def _render_error_banners(self) -> None:
        snap = self._snapshot
        banners: list[tuple[str, str, str, str, str]] = []
        if self._url_error:
            banners.append((self._url_error, RED_PILL_BG, RED, RED_PILL_BORDER, "red"))
        if snap is not None:
            e_err = (snap.earnings_error or "").strip()
            u_err = (snap.us_ipos_error or "").strip()
            i_err = (snap.in_ipos_error or "").strip()
            if e_err and u_err and "finnhub api key" in e_err.lower() and "finnhub api key" in u_err.lower():
                banners.append((
                    "Add a Finnhub API key in Settings for US earnings & US IPOs — India IPOs shown live.",
                    AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, "amber",
                ))
            else:
                if e_err:
                    banners.append((e_err, AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, "amber"))
                if u_err:
                    banners.append((u_err, AMBER_PILL_BG, AMBER, AMBER_PILL_BORDER, "amber"))
            if i_err:
                banners.append((i_err, RED_PILL_BG, RED, RED_PILL_BORDER, "red"))

        for msg, bg, fg, br, tone in banners:
            box = card_frame(self._drawer_inner, bg=bg, border=br, padx=9, pady=6)
            box.pack(fill="x", pady=(6, 0))
            ico = get_icon("alert_triangle", tone=tone, size=12, master=self)
            ico_lbl = tk.Label(box, image=ico, bg=bg, bd=0)
            ico_lbl._icon_ref = ico
            ico_lbl.pack(side="left", padx=(0, 7))
            b_lbl = tk.Label(
                box, text=msg, bg=bg, fg=fg, font=self._f_sm, anchor="w", justify="left", wraplength=540,
            )
            b_lbl.pack(side="left", fill="x", expand=True)
            if not hasattr(self, "_wrap_labels"):
                self._wrap_labels = []
            self._wrap_labels.append((b_lbl, "banner"))


class CalendarPopoutWindow(tk.Toplevel):
    """Standalone resizable Command Bento window hosting CalendarPanel."""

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
        super().__init__(parent, bg=SURFACE_SHELL)
        self._on_closed = on_closed
        self._closed = False
        self._privacy_hidden = False

        self.title("2-Week Earnings & IPO Calendar")
        self.configure(bg=SURFACE_SHELL)
        self.minsize(640, 500)
        self.set_opacity(alpha)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())

        self._shell = tk.Frame(
            self,
            bg=SURFACE_SHELL,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
            bd=0,
        )
        self._shell.pack(fill="both", expand=True)

        self.panel = CalendarPanel(
            self._shell,
            ctrl,
            on_back=self.close,
            on_open_chart=on_open_chart,
            on_edit_stock=on_edit_stock,
            on_add_stock=on_add_stock,
            now_fn=now_fn,
            is_popout=True,
        )
        self.panel.pack(fill="both", expand=True)
        self.withdraw()
        self._place_near(anchor_widget or parent)
        self.deiconify()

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
            except Exception as exc:
                log.debug("work_area_for_point failed in CalendarPopoutWindow: %s", exc)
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

    def refresh_async(self, *, force: bool = False) -> None:
        if not self._closed:
            try:
                if self.panel.winfo_exists():
                    self.panel.refresh_async(force=force)
            except tk.TclError:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.panel.cleanup()
        except Exception as exc:
            log.debug("CalendarPopoutWindow panel cleanup failed: %s", exc)
        try:
            if self.winfo_exists():
                self.destroy()
        except tk.TclError:
            pass
        if callable(self._on_closed):
            cb, self._on_closed = self._on_closed, None
            cb()
