"""Tkinter UI tests for Unified 2-Week CalendarPanel, CalendarPopoutWindow, and StockRowPopover earnings line."""
from __future__ import annotations

import os
import time
import tkinter as tk
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)

from providers.calendar_feeds import (
    CalendarSnapshot,
    EarningsItem,
    IpoItem,
    two_week_bounds,
    two_week_grid_dates,
)
from ui.calendar_panel import CalendarPanel, CalendarPopoutWindow
from ui.common import StockRowPopover

# Wednesday, Dec 23, 2026 -> 2-week grid covers Mon Dec 21 .. Fri Jan 1 (includes Dec 25 US holiday & Jan 1 US holiday)
T0 = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 23)


def _new_tk_root():
    root = None
    for _ in range(5):
        try:
            root = tk.Tk()
            break
        except tk.TclError:
            time.sleep(0.05)
    if root is None:
        root = tk.Tk()
    root.withdraw()
    return root


def _all_texts(widget: tk.Misc) -> list[str]:
    out: list[str] = []
    try:
        if isinstance(widget, (tk.Label, tk.Button)):
            txt = str(widget.cget("text") or "")
            if txt:
                out.append(txt)
    except tk.TclError:
        return out
    for ch in widget.winfo_children():
        out.extend(_all_texts(ch))
    return out


def _find_buttons(widget: tk.Misc, text: str) -> list[tk.Button]:
    found: list[tk.Button] = []
    try:
        if isinstance(widget, tk.Button) and str(widget.cget("text")) == text:
            found.append(widget)
    except tk.TclError:
        return found
    for ch in widget.winfo_children():
        found.extend(_find_buttons(ch, text))
    return found


def _make_snapshot(*, is_demo: bool = False) -> CalendarSnapshot:
    return CalendarSnapshot(
        earnings=[
            EarningsItem(
                symbol="NVDA",
                company_name="NVIDIA",
                report_date="2026-12-22",
                hour="amc",
                quarter=4,
                year=2026,
                eps_estimate=0.89,
                revenue_estimate=38_200_000_000.0,
                is_major=True,
                source="finnhub",
            ),
            EarningsItem(
                symbol="ORCL",
                company_name="Oracle",
                report_date="2026-12-23",
                hour="bmo",
                quarter=2,
                year=2027,
                eps_estimate=1.42,
                eps_actual=1.55,
                revenue_estimate=14_100_000_000.0,
                revenue_actual=14_400_000_000.0,
                is_major=True,
                source="finnhub",
            ),
            EarningsItem(
                symbol="SMLL",
                company_name="Small Cap Co",
                report_date="2026-12-23",
                hour="dmh",
                quarter=3,
                year=2026,
                eps_estimate=0.10,
                revenue_estimate=50_000_000.0,
                is_major=False,
                source="finnhub",
            ),
            EarningsItem(
                symbol="WKND",
                company_name="Weekend Reporter",
                report_date="2026-12-26",  # Saturday
                hour="amc",
                quarter=4,
                year=2026,
                eps_estimate=0.50,
                is_major=True,
                source="finnhub",
            ),
        ],
        us_ipos=[
            IpoItem(
                id="us-acme",
                country="US",
                name="Acme AI",
                symbol="ACME",
                exchange="NASDAQ",
                status="expected",
                open_date="2026-12-22",
                listing_date="2026-12-22",
                price_range="$18–$20",
                shares=16_000_000.0,
                deal_value=320_000_000.0,
                issue_size_text="$320M",
                url="https://example.com/acme-ipo",
                source="finnhub",
            ),
        ],
        in_ipos=[
            IpoItem(
                id="in-abc",
                country="IN",
                name="ABC Tech",
                board="Mainboard",
                status="open",
                open_date="2026-12-22",
                close_date="2026-12-24",
                allotment_date="2026-12-28",
                listing_date="2026-12-30",
                price_range="₹140–₹148",
                lot_size=100,
                min_investment=14800.0,
                issue_size_text="₹420 Cr",
                subscription_times=4.2,
                url="https://example.com/abc-tech",
                source="theipolist",
            ),
            IpoItem(
                id="in-sme",
                country="IN",
                name="Beta SME Labs",
                board="SME",
                status="open",
                open_date="2026-12-23",
                close_date="2026-12-25",  # US holiday! India IPO still shows
                allotment_date="2026-12-29",
                listing_date="2026-12-31",
                price_range="₹90–₹95",
                lot_size=1200,
                min_investment=114000.0,
                issue_size_text="₹42 Cr",
                subscription_times=1.8,
                listing_gain_pct=12.5,
                url="https://example.com/beta-sme",
                source="theipolist",
            ),
        ],
        is_demo=is_demo,
    )


class _FakeCtrl:
    def __init__(self, snapshot: CalendarSnapshot | None = None):
        self.snapshot = snapshot or _make_snapshot()
        self.prefs = {
            "type_filter": "all",
            "earnings_scope": "major",
            "ipo_region": "all",
            "india_board": "all",
            "view_mode": "day",
        }
        self.prefs_patches: list[dict] = []
        self.opened_urls: list[str] = []
        self.refresh_calls: list[dict] = []
        self.wl = SimpleNamespace(symbols=[SimpleNamespace(symbol="NVDA")])
        self.calendar = SimpleNamespace(holidays=frozenset())

    def get_calendar_snapshot(self):
        return self.snapshot

    def get_calendar_prefs(self):
        return dict(self.prefs)

    def set_calendar_prefs(self, patch: dict):
        self.prefs_patches.append(dict(patch))
        self.prefs.update(patch)
        return dict(self.prefs)

    def open_external_url(self, url: str):
        self.opened_urls.append(url)
        return None

    def refresh_calendar(self, callback=None, *, force: bool = False):
        self.refresh_calls.append({"callback": callback, "force": force})


@pytest.fixture
def tk_root():
    root = _new_tk_root()
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass


def test_grid_renders_14_weekday_and_weekend_tiles_and_week_stepping(tk_root):
    ctrl = _FakeCtrl()
    panel = CalendarPanel(tk_root, ctrl, on_back=lambda: None, now_fn=lambda: T0)
    panel.pack(fill="both", expand=True)
    tk_root.update_idletasks()

    # 14 Mon-Sun tiles
    grid = two_week_grid_dates(TODAY, 0)
    expected_isos = [d.isoformat() for week in grid for d in week]
    assert len(panel.day_tiles) == 14
    assert list(panel.day_tiles.keys()) == expected_isos

    # Today (Dec 23) selected initially; Today button disabled at offset 0
    assert panel.selected_date == "2026-12-23"
    assert str(panel.btn_today.cget("state")) == "disabled"
    assert "Dec 21" in panel.lbl_range.cget("text")

    # Step forward 1 week
    panel.btn_next.invoke()
    tk_root.update_idletasks()
    assert panel.week_offset == 1
    assert str(panel.btn_today.cget("state")) == "normal"
    s1, _e1 = two_week_bounds(TODAY, 1)
    assert s1.strftime("%b") in panel.lbl_range.cget("text")

    # Step back 2 weeks -> offset -1
    panel.btn_prev.invoke()
    panel.btn_prev.invoke()
    tk_root.update_idletasks()
    assert panel.week_offset == -1

    # Today button returns to offset 0 & selects Dec 23
    panel.btn_today.invoke()
    tk_root.update_idletasks()
    assert panel.week_offset == 0
    assert panel.selected_date == "2026-12-23"
    assert str(panel.btn_today.cget("state")) == "disabled"

    # US Holiday badge shown on Dec 25 while India IPO still visible on that tile (not "Last Day!" since Dec 25 > Dec 23)
    dec25_texts = _all_texts(panel.day_tiles["2026-12-25"])
    assert "US Hol" in dec25_texts
    assert any("IN 1 Closes" in t for t in dec25_texts)
    assert not any("Last Day" in t for t in dec25_texts)

    # Sat Dec 26 tile is directly in the grid and displays weekend earnings (no Sat/Sun pill workaround)
    assert "2026-12-26" in panel.day_tiles
    assert not hasattr(panel, "btn_weekend_pill")
    dec26_texts = _all_texts(panel.day_tiles["2026-12-26"])
    assert any("1E" in t for t in dec26_texts)
    panel.select_date("2026-12-26")
    tk_root.update_idletasks()
    assert any("WKND" in " ".join(_all_texts(c)) for c in panel.event_cards.values())

    panel.cleanup()


def test_day_selection_and_click_to_expand_earnings_and_ipos(tk_root):
    ctrl = _FakeCtrl()
    charts: list[str] = []
    edits: list[str] = []
    adds: list[str] = []
    panel = CalendarPanel(
        tk_root,
        ctrl,
        on_back=lambda: None,
        on_open_chart=charts.append,
        on_edit_stock=edits.append,
        on_add_stock=adds.append,
        now_fn=lambda: T0,
    )
    panel.pack(fill="both", expand=True)
    tk_root.update_idletasks()

    # Select Dec 22 via tile
    panel.select_date("2026-12-22")
    tk_root.update_idletasks()
    assert "Tue Dec 22" in panel.lbl_drawer_title.cget("text")
    assert len(panel.event_cards) == 3  # NVDA earnings, Acme US IPO, ABC Tech India IPO

    # Find event IDs
    nvda_id = next(eid for eid in panel.event_cards if "NVDA" in " ".join(_all_texts(panel.event_cards[eid])))
    acme_id = next(eid for eid in panel.event_cards if "Acme AI" in " ".join(_all_texts(panel.event_cards[eid])))
    abc_id = next(eid for eid in panel.event_cards if "ABC Tech" in " ".join(_all_texts(panel.event_cards[eid])))

    # Expand NVDA (in watchlist) -> shows full details + Edit Stock + Open Chart
    panel.toggle_expand(nvda_id)
    tk_root.update_idletasks()
    assert nvda_id in panel.expanded_ids
    nvda_texts = " ".join(_all_texts(panel.event_cards[nvda_id]))
    assert "After Market Close (AMC)" in nvda_texts
    assert "Q4 2026" in nvda_texts
    assert "$38.2B" in nvda_texts
    assert "In Watchlist" in nvda_texts
    _find_buttons(panel.event_cards[nvda_id], "Open Chart ↗")[0].invoke()
    _find_buttons(panel.event_cards[nvda_id], "Edit Stock")[0].invoke()
    assert charts == ["NVDA"]
    assert edits == ["NVDA"]

    # Collapse NVDA again
    panel.toggle_expand(nvda_id)
    tk_root.update_idletasks()
    assert nvda_id not in panel.expanded_ids
    assert not _find_buttons(panel.event_cards[nvda_id], "Edit Stock")

    # Expand US IPO (Acme AI) -> Open Chart fires
    panel.toggle_expand(acme_id)
    tk_root.update_idletasks()
    acme_texts = " ".join(_all_texts(panel.event_cards[acme_id]))
    assert "$18–$20" in acme_texts
    assert "$320M" in acme_texts
    assert "16M" in acme_texts
    _find_buttons(panel.event_cards[acme_id], "Open Chart ↗")[0].invoke()
    assert charts[-1] == "ACME"

    # Expand India IPO (ABC Tech) -> Open IPO Page fires ctrl.open_external_url
    panel.toggle_expand(abc_id)
    tk_root.update_idletasks()
    abc_texts = " ".join(_all_texts(panel.event_cards[abc_id]))
    assert "Mainboard" in abc_texts
    assert "₹140–₹148" in abc_texts
    assert "₹14,800" in abc_texts
    assert "4.2x" in abc_texts
    _find_buttons(panel.event_cards[abc_id], "Open IPO Page ↗")[0].invoke()
    assert ctrl.opened_urls == ["https://example.com/abc-tech"]

    # Switch to Dec 23 -> ORCL (not in watchlist) shows + Add to Watchlist and Beat
    panel.select_date("2026-12-23")
    tk_root.update_idletasks()
    orcl_id = next(eid for eid in panel.event_cards if "ORCL" in " ".join(_all_texts(panel.event_cards[eid])))
    panel.toggle_expand(orcl_id)
    tk_root.update_idletasks()
    orcl_texts = " ".join(_all_texts(panel.event_cards[orcl_id]))
    assert "Beat" in orcl_texts
    _find_buttons(panel.event_cards[orcl_id], "+ Add to Watchlist")[0].invoke()
    assert adds == ["ORCL"]

    panel.cleanup()


def test_filters_persist_prefs_and_all_2w_list_toggle(tk_root):
    ctrl = _FakeCtrl()
    panel = CalendarPanel(tk_root, ctrl, on_back=lambda: None, now_fn=lambda: T0)
    panel.pack(fill="both", expand=True)
    tk_root.update_idletasks()

    # Dec 23 under Major: ORCL + ABC Tech (active) + Beta SME (open) = 3 events
    assert len(panel.event_cards) == 3

    # Switch to All Mkt -> includes SMLL too
    _find_buttons(panel, "All Mkt")[0].invoke()
    tk_root.update_idletasks()
    assert ctrl.prefs["earnings_scope"] == "all"
    assert len(panel.event_cards) == 4

    # Switch Earnings scope to Watchlist -> drops ORCL & SMLL on Dec 23
    _find_buttons(panel, "★ Watchlist")[0].invoke()
    tk_root.update_idletasks()
    assert ctrl.prefs["earnings_scope"] == "watchlist"
    assert len(panel.event_cards) == 2  # only India IPOs on Dec 23

    # Switch to IPOs only -> Earnings scope pills disappear, US/IN/Board work
    _find_buttons(panel, "IPOs")[0].invoke()
    tk_root.update_idletasks()
    assert ctrl.prefs["type_filter"] == "ipo"
    _find_buttons(panel, "SME")[0].invoke()
    tk_root.update_idletasks()
    assert ctrl.prefs["india_board"] == "sme"
    assert len(panel.event_cards) == 1
    assert "Beta SME Labs" in " ".join(_all_texts(panel))

    # Filter US only on Dec 23 -> 0 events
    _find_buttons(panel, "US")[0].invoke()
    tk_root.update_idletasks()
    assert ctrl.prefs["ipo_region"] == "us"
    assert len(panel.event_cards) == 0
    assert "No matching events" in " ".join(_all_texts(panel))

    # Switch back to All + Major + All region + All board + All 2w List
    _find_buttons(panel, "All")[0].invoke()
    _find_buttons(panel, "Major")[0].invoke()
    # Select All under IPO row
    all_btns = _find_buttons(panel, "All")
    all_btns[-1].invoke()
    all_btns = _find_buttons(panel, "All")
    all_btns[-1].invoke()
    panel.btn_view_mode.invoke()
    tk_root.update_idletasks()
    assert ctrl.prefs["view_mode"] == "list"
    assert panel.btn_view_mode.cget("text") == "Day View"
    assert "All 2 Weeks" in panel.lbl_drawer_title.cget("text")
    assert len(panel.event_cards) >= 5
    # Weekend event WKND appears in list mode
    assert any("WKND" in " ".join(_all_texts(c)) for c in panel.event_cards.values())

    panel.cleanup()


def test_refresh_indicator_and_demo_badge_and_error_banner(tk_root):
    snap = _make_snapshot(is_demo=True)
    snap.earnings_error = "Add a Finnhub API key in Settings for US earnings."
    snap.us_ipos_error = "Add a Finnhub API key in Settings for US IPOs."
    ctrl = _FakeCtrl(snap)
    panel = CalendarPanel(tk_root, ctrl, on_back=lambda: None, now_fn=lambda: T0)
    panel.pack(fill="both", expand=True)
    tk_root.update_idletasks()

    assert panel.lbl_demo_badge.winfo_manager()
    assert "India IPOs shown live" in " ".join(_all_texts(panel._drawer_inner))

    # Manual refresh displays indicator until callback resolves
    panel.btn_refresh.invoke()
    tk_root.update_idletasks()
    assert len(ctrl.refresh_calls) == 1
    assert ctrl.refresh_calls[0]["force"] is True
    assert panel.lbl_refresh_status.winfo_manager()
    assert panel.lbl_refresh_status.cget("text") == "Refreshing..."

    # Resolve async refresh callback
    cb = ctrl.refresh_calls[0]["callback"]
    cb(snap, None)
    tk_root.update()
    assert not panel.lbl_refresh_status.winfo_manager()
    assert str(panel.btn_refresh.cget("state")) == "normal"

    panel.cleanup()


def test_calendar_popout_window_lifecycle(tk_root):
    ctrl = _FakeCtrl()
    closed_calls = []
    pop = CalendarPopoutWindow(
        tk_root,
        ctrl,
        on_closed=lambda: closed_calls.append(1),
        now_fn=lambda: T0,
        alpha=0.90,
    )
    tk_root.update_idletasks()
    assert pop.winfo_exists()
    assert pop.panel.btn_back is None
    assert pop.panel.btn_popout is None

    # Privacy hide / restore
    pop.set_privacy_hidden(True)
    assert pop.state() == "withdrawn"
    pop.set_privacy_hidden(False)
    assert pop.state() == "normal"

    # Close is idempotent and notifies once
    pop.close()
    pop.close()
    assert closed_calls == [1]


def test_stock_row_popover_earnings_line(tk_root):
    pop = StockRowPopover(tk_root)
    pop.show(
        "NVDA", 132.5, 130.0, 134.0, 100, 100,
        actions=[("Open Chart", lambda: None)],
        company_name="NVIDIA",
        earnings_text="Next Earnings: Thu Dec 24 · AMC · Est $0.89",
    )
    tk_root.update_idletasks()
    assert pop.is_open
    assert pop._lbl_earnings.winfo_manager()
    assert "Thu Dec 24" in pop._lbl_earnings.cget("text")

    # Update with blank earnings_text -> hides line cleanly
    pop.update_if_visible("NVDA", 133.0, 130.0, 134.0, company_name="NVIDIA", earnings_text="")
    tk_root.update_idletasks()
    assert not pop._lbl_earnings.winfo_manager()

    # Show again without day range, WITH earnings_text -> still displays earnings_text
    pop.update_if_visible("NVDA", None, None, None, company_name="NVIDIA", earnings_text="Next Earnings: Fri Dec 25")
    tk_root.update_idletasks()
    assert not pop._bar_canvas.winfo_manager()
    assert pop._lbl_earnings.winfo_manager()
    assert "Fri Dec 25" in pop._lbl_earnings.cget("text")

    pop.destroy()


def test_india_ipo_badges_distinguish_today_future_and_past_dates(tk_root):
    snap = CalendarSnapshot(
        in_ipos=[
            IpoItem(
                id="in-today-close",
                country="IN",
                name="Today Close Co",
                board="Mainboard",
                status="open",
                open_date="2026-12-21",
                close_date="2026-12-23",  # today = DAY 3 · LAST DAY
                price_range="₹100–₹105",
                source="theipolist",
            ),
            IpoItem(
                id="in-today-day2",
                country="IN",
                name="Ongoing Day2 Co",
                board="Mainboard",
                status="open",
                open_date="2026-12-22",
                close_date="2026-12-24",  # today = DAY 2 · OPEN
                price_range="₹120–₹125",
                source="theipolist",
            ),
            IpoItem(
                id="in-wknd-span",
                country="IN",
                name="Weekend Span Co",
                board="SME",
                status="closed",
                open_date="2026-12-18",   # Fri = DAY 1
                close_date="2026-12-22",  # Tue = DAY 3 · CLOSED (Mon Dec 21 = DAY 2)
                price_range="₹80–₹84",
                source="theipolist",
            ),
            IpoItem(
                id="in-future",
                country="IN",
                name="Future IPO Ltd",
                board="Mainboard",
                status="upcoming",
                open_date="2026-12-28",   # future open -> DAY 1 · OPENS
                close_date="2026-12-30",  # future close -> DAY 3 · CLOSES (Dec 29 = DAY 2)
                price_range="₹310–₹326",
                source="theipolist",
            ),
        ],
    )
    ctrl = _FakeCtrl(snap)
    panel = CalendarPanel(tk_root, ctrl, on_back=lambda: None, now_fn=lambda: T0)
    panel.pack(fill="both", expand=True)
    tk_root.update_idletasks()

    # Today (Dec 23): tile says Last Day!, close card says DAY 3 · LAST DAY, ongoing card says DAY 2 · OPEN
    assert any("Last Day!" in t for t in _all_texts(panel.day_tiles["2026-12-23"]))
    close_today_id = next(eid for eid in panel.event_cards if "in-today-close" in eid)
    day2_today_id = next(eid for eid in panel.event_cards if "in-today-day2" in eid)
    assert "DAY 3 · LAST DAY" in _all_texts(panel.event_cards[close_today_id])
    panel.toggle_expand(close_today_id)
    tk_root.update_idletasks()
    close_exp_texts = _all_texts(panel.event_cards[close_today_id])
    assert close_exp_texts.count("DAY 3 · LAST DAY") >= 2
    assert any("Day 3 of 3 (Last Day)" in t for t in close_exp_texts)

    assert "DAY 2 · OPEN" in _all_texts(panel.event_cards[day2_today_id])
    panel.toggle_expand(day2_today_id)
    tk_root.update_idletasks()
    assert any("Day 2 of 3" in t for t in _all_texts(panel.event_cards[day2_today_id]))

    # Weekend-spanning past IPO: Mon Dec 21 = DAY 2, Tue Dec 22 = DAY 3 · CLOSED
    panel.select_date("2026-12-21")
    tk_root.update_idletasks()
    wknd_mon_id = next(eid for eid in panel.event_cards if "in-wknd-span" in eid)
    assert "DAY 2" in _all_texts(panel.event_cards[wknd_mon_id])
    panel.select_date("2026-12-22")
    tk_root.update_idletasks()
    wknd_tue_id = next(eid for eid in panel.event_cards if "in-wknd-span" in eid)
    assert "DAY 3 · CLOSED" in _all_texts(panel.event_cards[wknd_tue_id])

    # Future open (Dec 28): tile says IN 1 Opens, collapsed & expanded card say DAY 1 · OPENS
    assert any("IN 1 Opens" in t for t in _all_texts(panel.day_tiles["2026-12-28"]))
    panel.select_date("2026-12-28")
    tk_root.update_idletasks()
    open_id = next(iter(panel.event_cards))
    assert "DAY 1 · OPENS" in _all_texts(panel.event_cards[open_id])
    panel.toggle_expand(open_id)
    tk_root.update_idletasks()
    assert _all_texts(panel.event_cards[open_id]).count("DAY 1 · OPENS") >= 2

    # Future Day 2 (Dec 29): tile says IN 1 Open (never IN 0 Opens!), card says DAY 2, expanded says Day 2 of 3
    dec29_tile_texts = _all_texts(panel.day_tiles["2026-12-29"])
    assert any("IN 1 Open" in t for t in dec29_tile_texts)
    assert not any("0 Opens" in t for t in dec29_tile_texts)
    panel.select_date("2026-12-29")
    tk_root.update_idletasks()
    day2_future_id = next(iter(panel.event_cards))
    assert "DAY 2" in _all_texts(panel.event_cards[day2_future_id])
    panel.toggle_expand(day2_future_id)
    tk_root.update_idletasks()
    assert any("Day 2 of 3" in t for t in _all_texts(panel.event_cards[day2_future_id]))

    # Future close (Dec 30): tile says IN 1 Closes, collapsed & expanded card say DAY 3 · CLOSES
    assert any("IN 1 Closes" in t for t in _all_texts(panel.day_tiles["2026-12-30"]))
    panel.select_date("2026-12-30")
    tk_root.update_idletasks()
    close_id = next(iter(panel.event_cards))
    card_texts = _all_texts(panel.event_cards[close_id])
    assert "DAY 3 · CLOSES" in card_texts
    assert "CLOSES TODAY" not in card_texts
    panel.toggle_expand(close_id)
    tk_root.update_idletasks()
    exp_texts = _all_texts(panel.event_cards[close_id])
    assert exp_texts.count("DAY 3 · CLOSES") >= 2
    assert "CLOSES TODAY" not in exp_texts

    panel.cleanup()


def test_settings_dialog_earnings_reminders_controls_and_persistence(tk_root, tmp_path):
    from app_core import AppController
    from config import Config
    from providers.mock import MockProvider
    from store import Store
    from ui.settings import SettingsDialog

    class _DummyNotifier:
        muted = False

        def add_ack_listener(self, _fn):
            pass

    store = Store(tmp_path)
    ctrl = AppController(Config(), store, MockProvider({}), _DummyNotifier(), now_fn=lambda: T0)
    dlg = SettingsDialog(tk_root, ctrl, initial_tab="alerts")
    tk_root.update_idletasks()

    assert dlg.v_earn_enabled.get() is True
    assert dlg.v_earn_chime.get() is True
    assert dlg.v_earn_notif.get() is True
    assert str(dlg.cb_earn_chime.cget("state")) == "normal"

    # Toggle off -> disables sub-checkboxes and persists
    dlg.v_earn_enabled.set(False)
    dlg._on_earnings_pref_changed()
    tk_root.update_idletasks()
    assert str(dlg.cb_earn_chime.cget("state")) == "disabled"
    assert str(dlg.cb_earn_notif.cget("state")) == "disabled"
    assert ctrl.get_earnings_reminder_settings()["enabled"] is False
    dlg.destroy()

    # Reopen SettingsDialog -> reflects persisted state
    ctrl2 = AppController(Config(), store, MockProvider({}), _DummyNotifier(), now_fn=lambda: T0)
    dlg2 = SettingsDialog(tk_root, ctrl2, initial_tab="alerts")
    tk_root.update_idletasks()
    assert dlg2.v_earn_enabled.get() is False
    assert str(dlg2.cb_earn_chime.cget("state")) == "disabled"
    dlg2.destroy()
    ctrl2.mark_shutdown()
    ctrl.mark_shutdown()


def test_today_tile_shows_active_open_ipos_alongside_last_day_and_preserves_scroll(tk_root):
    snap = CalendarSnapshot(
        earnings=[
            EarningsItem(
                symbol=f"E{i}",
                company_name=f"Earn Co {i}",
                report_date="2026-12-23",
                hour="amc",
                eps_estimate=1.0 + i * 0.1,
                is_major=True,
                source="finnhub",
            )
            for i in range(10)
        ],
        in_ipos=[
            IpoItem(
                id="in-closing-today",
                country="IN",
                name="Closing Today Co",
                board="Mainboard",
                status="open",
                open_date="2026-12-21",
                close_date="2026-12-23",
                source="theipolist",
            ),
            IpoItem(
                id="in-active-1",
                country="IN",
                name="Active One",
                board="Mainboard",
                status="open",
                open_date="2026-12-22",
                close_date="2026-12-24",
                source="theipolist",
            ),
            IpoItem(
                id="in-active-2",
                country="IN",
                name="Active Two",
                board="SME",
                status="open",
                open_date="2026-12-22",
                close_date="2026-12-24",
                source="theipolist",
            ),
        ],
    )
    ctrl = _FakeCtrl(snap)
    panel = CalendarPanel(tk_root, ctrl, on_back=lambda: None, now_fn=lambda: T0)
    panel.pack(fill="both", expand=True)
    tk_root.geometry("620x680")
    tk_root.update()

    today_texts = _all_texts(panel.day_tiles["2026-12-23"])
    assert any("IN 1 Last Day!" in t for t in today_texts)
    assert any("IN 2 Open" in t for t in today_texts)

    # Scroll drawer down, then refresh on same date/mode/week -> scroll position preserved
    panel._canvas.yview_moveto(0.5)
    tk_root.update()
    y_before = panel._canvas.yview()[0]
    assert y_before > 0.0
    panel.refresh()
    tk_root.update()
    y_after = panel._canvas.yview()[0]
    assert abs(y_after - y_before) < 0.05

    # Changing selected date resets scroll to top
    panel.select_date("2026-12-22")
    tk_root.update()
    assert panel._canvas.yview()[0] == 0.0

    panel.cleanup()


def test_unified_scroll_in_place_clicks_and_no_duplicate_sme_suffix(tk_root):
    snap = CalendarSnapshot(
        earnings=[
            EarningsItem(
                symbol="NVDA",
                company_name="NVIDIA",
                report_date="2026-12-22",
                hour="amc",
                eps_estimate=0.89,
                is_major=True,
                source="finnhub",
            ),
        ],
        in_ipos=[
            IpoItem(
                id="in-kaveri",
                country="IN",
                name="Kaveri Precision SME",
                board="SME",
                status="open",
                open_date="2026-12-22",
                close_date="2026-12-24",
                price_range="₹86–₹90",
                source="theipolist",
            ),
        ],
    )
    ctrl = _FakeCtrl(snap)
    snap_calls = []
    orig_get_snap = ctrl.get_calendar_snapshot
    ctrl.get_calendar_snapshot = lambda: (snap_calls.append(1), orig_get_snap())[1]

    panel = CalendarPanel(tk_root, ctrl, on_back=lambda: None, now_fn=lambda: T0)
    panel.pack(fill="both", expand=True)
    tk_root.update_idletasks()

    # Unified scroll hierarchy: _hdr stays pinned outside canvas; everything else is inside _scroll_inner
    assert panel._hdr.master is panel
    for section in (panel._filter_bar, panel._grid_wrap, panel._drawer_hdr, panel._drawer_inner):
        assert section.master is panel._scroll_inner
    assert panel._scroll_inner.master is panel._canvas

    # Zero-lag in-place select_date: same tile widgets kept, zero snapshot re-reads
    tiles_before = dict(panel.day_tiles)
    snap_calls.clear()
    panel.select_date("2026-12-22")
    tk_root.update_idletasks()
    assert len(snap_calls) == 0
    assert panel.day_tiles["2026-12-22"] is tiles_before["2026-12-22"]
    assert panel.day_tiles["2026-12-23"] is tiles_before["2026-12-23"]

    # No duplicate "(SME)" suffix when name already ends in SME
    kaveri_id = next(eid for eid in panel.event_cards if "Kaveri Precision SME" in " ".join(_all_texts(panel.event_cards[eid])))
    nvda_id = next(eid for eid in panel.event_cards if "NVDA" in " ".join(_all_texts(panel.event_cards[eid])))
    kaveri_text = " ".join(_all_texts(panel.event_cards[kaveri_id]))
    assert "Kaveri Precision SME (SME)" not in kaveri_text

    # Zero-lag in-place toggle_expand: sibling card widget instance stays identical
    nvda_card_before = panel.event_cards[nvda_id]
    kaveri_card_before = panel.event_cards[kaveri_id]
    panel.toggle_expand(kaveri_id)
    tk_root.update_idletasks()
    assert panel.event_cards[nvda_id] is nvda_card_before
    assert panel.event_cards[kaveri_id] is kaveri_card_before
    assert panel._card_handles[kaveri_id]["detail_wrap"] is not None

    panel.toggle_expand(kaveri_id)
    tk_root.update_idletasks()
    assert panel.event_cards[nvda_id] is nvda_card_before
    assert panel._card_handles[kaveri_id]["detail_wrap"] is None

    panel.cleanup()
