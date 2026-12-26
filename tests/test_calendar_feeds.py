"""Unit tests for the unified 2-week Earnings & US/India IPO calendar data layer."""
from __future__ import annotations

import json
import logging
import threading
import webbrowser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_core import AppController, DEFAULT_CALENDAR_PREFS
from charts import open_external_url
from config import Config
from models import StockConfig, Watchlist
from providers.calendar_feeds import (
    CalendarDayEvent,
    CalendarFeedService,
    CalendarSnapshot,
    EARNINGS_TTL_S,
    ERROR_RETRY_S,
    FINNHUB_EARNINGS_URL,
    FINNHUB_IPO_URL,
    INDIA_IPO_TTL_S,
    IPOS_MARKETS_URL,
    IpoItem,
    MAJOR_REVENUE_THRESHOLD_USD,
    THEIPOLIST_URL,
    US_IPO_TTL_S,
    EarningsItem,
    _parse_finnhub_earnings,
    _parse_finnhub_ipos,
    _parse_ipos_markets_ipos,
    _parse_theipolist_ipos,
    build_demo_calendar,
    calendar_badge_summary,
    collect_calendar_events,
    format_compact_money,
    format_next_earnings_line,
    india_ipo_bidding_days,
    india_ipo_day_progress,
    next_earnings_for_symbol,
    two_week_bounds,
    two_week_grid_dates,
)
from providers.mock import MockProvider
from store import Store, setup_logging


class _FakeNotifier:
    def __init__(self):
        self.muted = False

    def add_ack_listener(self, fn):
        pass


class _FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _make_ctrl(tmp_path: Path, *, provider=None, api_keys=None, env_keys=None, is_demo: bool = False):
    cfg = Config(api_keys=list(api_keys or []))
    store = Store(tmp_path)
    wl = Watchlist(1, [StockConfig("NVDA", "HOLD"), StockConfig("TTWO", "WATCH")])
    store.save_watchlist(wl, cfg)
    prov = provider if provider is not None else MockProvider({})
    fixed_now = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)  # Wed Dec 23 2026 10:00 ET
    ctrl = AppController(
        cfg,
        store,
        prov,
        _FakeNotifier(),
        now_fn=lambda: fixed_now,
        polling_enabled=True,
    )
    ctrl.env_keys = list(env_keys or [])
    ctrl.is_demo = is_demo
    return ctrl, fixed_now


# ---------------------------------------------------------------------------
# URL safety
# ---------------------------------------------------------------------------

def test_open_external_url_strict_https_validation(monkeypatch):
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: opened.append((url, new)) or True)

    assert open_external_url("https://theipolist.in/ipo/abc-tech") is None
    assert opened == [("https://theipolist.in/ipo/abc-tech", 2)]

    for bad in [
        "",
        "   ",
        "http://example.com",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "data:text/html,hi",
        "https://",
        "https:///no-host",
        "https://example.com/has space",
        "https://example.com/\nbad",
        "https://example.com:notaport",
        None,
    ]:
        err = open_external_url(bad)
        assert isinstance(err, str) and err, f"Expected rejection for {bad!r}"

    # Only the single valid HTTPS link was passed to webbrowser.open.
    assert len(opened) == 1

    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: False)
    assert open_external_url("https://example.com") is not None

    def _boom(url, new=0):
        raise RuntimeError("no browser")

    monkeypatch.setattr(webbrowser, "open", _boom)
    assert "RuntimeError" in open_external_url("https://example.com")


# ---------------------------------------------------------------------------
# Parsing & classification
# ---------------------------------------------------------------------------

def test_parse_finnhub_earnings_normalization_and_is_major():
    payload = {
        "earningsCalendar": [
            {
                "symbol": "brk-b",
                "date": "2026-12-24",
                "hour": "BMO",
                "quarter": 4,
                "year": 2026,
                "epsEstimate": 5.12,
                "epsActual": None,
                "revenueEstimate": 90_000_000.0,
            },
            {
                "symbol": "BIGCO",
                "date": "2026-12-25",
                "hour": "amc",
                "quarter": 4,
                "year": 2026,
                "epsEstimate": 1.25,
                "revenueEstimate": MAJOR_REVENUE_THRESHOLD_USD,
            },
            {
                "symbol": "TINY",
                "date": "2026-12-25",
                "hour": "dmh",
                "epsEstimate": 0.05,
                "revenueEstimate": 10_000_000.0,
            },
            # Duplicate should be deduped.
            {
                "symbol": "BIGCO",
                "date": "2026-12-25",
                "hour": "amc",
            },
            # Missing date / symbol ignored.
            {"symbol": "", "date": "2026-12-25"},
            {"symbol": "NODATE", "date": ""},
        ]
    }
    items = _parse_finnhub_earnings(payload)
    assert [i.symbol for i in items] == ["BRK.B", "BIGCO", "TINY"]
    brk = items[0]
    assert brk.is_major is True
    assert "Berkshire" in brk.company_name
    assert brk.hour == "bmo"

    big = items[1]
    assert big.is_major is True
    assert big.company_name == ""
    assert big.eps_estimate == 1.25

    tiny = items[2]
    assert tiny.is_major is False
    assert tiny.hour == "dmh"


def test_parse_finnhub_ipos_formatting():
    payload = {
        "ipoCalendar": [
            {
                "name": "Acme AI Inc",
                "symbol": "ACME",
                "exchange": "NASDAQ",
                "status": "expected",
                "date": "2026-12-29",
                "price": "18-20",
                "numberOfShares": 16_000_000,
                "totalSharesValue": 320_000_000,
            },
            {
                "name": "Fixed Price Corp",
                "symbol": "FIXP",
                "exchange": "NYSE",
                "status": "priced",
                "date": "2026-12-30",
                "price": "24.5",
                "totalSharesValue": 1_200_000_000,
            },
        ]
    }
    items = _parse_finnhub_ipos(payload)
    assert len(items) == 2
    assert items[0].price_range == "$18–$20"
    assert items[0].issue_size_text == "$320M"
    assert items[0].country == "US"
    assert items[1].price_range == "$24.50"
    assert items[1].issue_size_text == "$1.2B"


def test_parse_theipolist_primary_list_and_wrapped_dict():
    today = date(2026, 12, 23)
    raw_rows = [
        {
            "name": "Bharat Grid Ltd",
            "slug": "bharat-grid",
            "url": "/ipo/bharat-grid",
            "symbol": "BHARAT",
            "board": "Main Board",
            "status": "open",
            "open_date": "2026-12-22",
            "close_date": "2026-12-24",
            "allotment_date": "2026-12-25",
            "listing_date": "2026-12-29",
            "price_band_min_inr": 140,
            "price_band_max_inr": 148,
            "lot_size_shares": 100,
            "issue_size_cr": 1250,
            "subscription_times": 4.2,
            "listing_gain_percent": None,
        },
        {
            "name": "Old Listed Co",
            "slug": "old-listed",
            "board": "SME",
            "status": "listed",
            "open_date": "2026-10-01",
            "close_date": "2026-10-03",
            "listing_date": "2026-10-08",
        },
        {
            "name": "Bad URL SME",
            "slug": "bad-url-sme",
            "url": "javascript:alert(1)",
            "board": "NSE SME",
            "status": "upcoming",
            "open_date": "2026-12-28",
            "close_date": "2026-12-30",
            "price_band_min_inr": 90,
            "price_band_max_inr": 90,
            "lot_size_shares": 1600,
        },
    ]
    from_list = _parse_theipolist_ipos(raw_rows, today)
    from_dict = _parse_theipolist_ipos({"ipos": raw_rows}, today)
    assert len(from_list) == 2
    assert len(from_dict) == 2

    bharat = from_list[0]
    assert bharat.board == "Mainboard"
    assert bharat.status == "open"
    assert bharat.price_range == "₹140–₹148"
    assert bharat.min_investment == 14800.0
    assert bharat.issue_size_text == "₹1250 Cr"
    assert bharat.url == "https://theipolist.in/ipo/bharat-grid"
    assert bharat.subscription_times == 4.2

    sme = from_list[1]
    assert sme.board == "SME"
    assert sme.price_range == "₹90"
    assert sme.min_investment == 144000.0
    assert sme.url == ""  # rejected javascript: URL


def test_parse_ipos_markets_fallback_and_service_fallback(tmp_path: Path):
    today = date(2026, 12, 23)
    fb_payload = [
        {
            "slug": "deccan-bio",
            "name": "Deccan BioLabs",
            "board": "mainboard",
            "offer_type": "ipo",
            "stage": "upcoming",
            "symbol": "DECCAN",
            "open": "2026-12-28",
            "close": "2026-12-30",
            "listing": "2027-01-02",
            "band": "310-326",
            "price": None,
            "size": "680 Cr",
            "sub": 1.4,
            "gain": None,
            "sector": "Pharma",
        }
    ]
    parsed = _parse_ipos_markets_ipos(fb_payload, today)
    assert len(parsed) == 1
    assert parsed[0].url == "https://ipos.markets/ipo/deccan-bio"
    assert parsed[0].price_range == "₹310–₹326"
    assert parsed[0].source == "ipos.markets"

    called_urls = []

    def fetcher(url, params=None, headers=None, timeout=None):
        called_urls.append(url)
        if url == THEIPOLIST_URL:
            return _FakeResponse(503)
        if url == IPOS_MARKETS_URL:
            return _FakeResponse(200, fb_payload)
        return _FakeResponse(404)

    svc = CalendarFeedService(tmp_path / "calendar_cache.json", get_api_key=lambda: None, fetcher=fetcher)
    snap = svc.refresh(today, force=True, allow_network=True)
    assert THEIPOLIST_URL in called_urls
    assert IPOS_MARKETS_URL in called_urls
    assert len(snap.in_ipos) == 1
    assert snap.in_ipos[0].name == "Deccan BioLabs"
    assert snap.in_ipos_error == ""
    assert "Finnhub API key" in snap.earnings_error
    svc.close()


# ---------------------------------------------------------------------------
# Grid, multi-day placement, filters, sorting, helpers
# ---------------------------------------------------------------------------

def test_two_week_grid_and_bounds_on_weekday_and_weekend():
    wed = date(2026, 12, 23)
    grid = two_week_grid_dates(wed, week_offset=0)
    assert len(grid) == 2 and len(grid[0]) == 7 and len(grid[1]) == 7
    assert grid[0][0] == date(2026, 12, 21)  # Mon
    assert grid[0][4] == date(2026, 12, 25)  # Fri
    assert grid[0][6] == date(2026, 12, 27)  # Sun
    assert grid[1][0] == date(2026, 12, 28)  # Mon next week
    assert grid[1][4] == date(2027, 1, 1)    # Fri next week
    assert grid[1][6] == date(2027, 1, 3)    # Sun next week

    lo, hi = two_week_bounds(wed, week_offset=0)
    assert lo == date(2026, 12, 21)
    assert hi == date(2027, 1, 3)

    grid_next = two_week_grid_dates(wed, week_offset=1)
    assert grid_next[0][0] == date(2026, 12, 28)

    sun = date(2026, 12, 27)
    grid_sun = two_week_grid_dates(sun)
    assert grid_sun[0][0] == date(2026, 12, 21)


def test_collect_events_india_multiday_filters_and_priority_order():
    today = date(2026, 12, 23)
    lo, hi = two_week_bounds(today)
    snap = CalendarSnapshot(
        earnings=[
            EarningsItem("NVDA", "NVIDIA", "2026-12-23", "amc", is_major=True),
            EarningsItem("META", "Meta", "2026-12-23", "amc", is_major=True),
            EarningsItem("TINY", "Tiny Corp", "2026-12-23", "bmo", is_major=False),
            EarningsItem("MYWL", "My Watchlist Small", "2026-12-23", "bmo", is_major=False),
        ],
        us_ipos=[
            IpoItem(id="us:1", country="US", name="Nova AI", symbol="NVAI", open_date="2026-12-23"),
        ],
        in_ipos=[
            IpoItem(
                id="in:active",
                country="IN",
                name="Active Main",
                board="Mainboard",
                status="open",
                open_date="2026-12-22",
                close_date="2026-12-24",
                listing_date="2026-12-29",
            ),
            IpoItem(
                id="in:closing",
                country="IN",
                name="Closing SME",
                board="SME",
                status="open",
                open_date="2026-12-21",
                close_date="2026-12-23",
                listing_date="2026-12-28",
            ),
        ],
    )
    events = collect_calendar_events(
        snap, lo, hi,
        watchlist_symbols={"NVDA", "MYWL"},
        type_filter="all",
        earnings_scope="major",
        ipo_region="all",
        india_board="all",
        today=today,
    )
    # India active IPO emits open on 22, active on 23, close on 24, listing on 29.
    assert any(e.day_role == "in_open" for e in events["2026-12-22"])
    assert any(e.day_role == "in_active" and e.ipo.id == "in:active" for e in events["2026-12-23"])
    assert any(e.day_role == "in_close" and e.ipo.id == "in:active" for e in events["2026-12-24"])
    assert any(e.day_role == "in_listing" and e.ipo.id == "in:active" for e in events["2026-12-29"])

    # Priority order on Dec 23: 0=WL earnings, 1=IN close, 2=IN active, 4=US IPO, 5=Major earnings.
    dec23 = events["2026-12-23"]
    ranks = [e.priority_rank for e in dec23]
    assert ranks == sorted(ranks)
    assert [e.earnings.symbol for e in dec23 if e.priority_rank == 0] == ["MYWL", "NVDA"]
    assert all(not (e.earnings and e.earnings.symbol == "TINY") for e in dec23)

    # earnings_scope="all" includes TINY.
    all_ev = collect_calendar_events(
        snap, lo, hi, watchlist_symbols={"NVDA"}, earnings_scope="all", today=today
    )
    assert any(e.earnings and e.earnings.symbol == "TINY" for e in all_ev["2026-12-23"])

    # earnings_scope="watchlist" drops META and TINY, keeps NVDA.
    wl_ev = collect_calendar_events(
        snap, lo, hi, watchlist_symbols={"NVDA"}, type_filter="earnings", earnings_scope="watchlist", today=today
    )
    assert [e.earnings.symbol for e in wl_ev["2026-12-23"]] == ["NVDA"]

    # india_board="sme" keeps only SME IPOs.
    sme_ev = collect_calendar_events(
        snap, lo, hi, watchlist_symbols=set(), type_filter="ipo", ipo_region="in", india_board="sme", today=today
    )
    assert all(e.ipo.board == "SME" for day in sme_ev.values() for e in day)
    assert any(e.ipo.id == "in:closing" for e in sme_ev["2026-12-23"])


def test_next_earnings_badge_and_money_formatting():
    today = date(2026, 12, 23)
    snap = CalendarSnapshot(
        earnings=[
            EarningsItem("NVDA", "NVIDIA", "2026-12-20", "amc", eps_estimate=0.80),
            EarningsItem("NVDA", "NVIDIA", "2026-12-24", "amc", eps_estimate=1.42),
            EarningsItem("AAPL", "Apple", "2027-01-29", "amc"),
        ],
        in_ipos=[
            IpoItem(id="in:1", country="IN", name="Closing IPO", board="Mainboard", status="open",
                    open_date="2026-12-21", close_date="2026-12-23"),
        ],
    )
    nxt = next_earnings_for_symbol(snap, "nvda", today)
    assert nxt is not None and nxt.report_date == "2026-12-24"
    assert format_next_earnings_line(nxt, today) == "Next Earnings: Thu Dec 24 · AMC · Est $1.42"
    assert format_next_earnings_line(None, today) == ""

    badge = calendar_badge_summary(snap, {"NVDA", "AAPL"}, today)
    assert badge["urgent"] is True
    assert badge["watchlist_soon"] == ["NVDA"]
    assert badge["india_closing_today"] == ["Closing IPO"]
    assert badge["india_open_now"] == 1
    assert "NVDA" in badge["tooltip"] and "Closing IPO" in badge["tooltip"]

    assert format_compact_money(1_250_000_000.0, "$") == "$1.2B" or format_compact_money(1_250_000_000.0, "$") == "$1.3B"
    assert format_compact_money(320_000_000.0, "$") == "$320M"
    assert format_compact_money(15_000_000.0, "₹") == "₹1.5Cr"
    assert format_compact_money(None, "$") == ""


def test_demo_calendar_has_expected_coverage():
    today = date(2026, 12, 23)
    snap = build_demo_calendar(today)
    assert snap.is_demo is True
    syms = {e.symbol for e in snap.earnings}
    assert {"TTWO", "NVDA", "AAPL", "MSFT", "GOOGL", "ORCL"} <= syms
    assert any(not e.is_major for e in snap.earnings)
    assert any(i.board == "Mainboard" for i in snap.in_ipos)
    assert any(i.board == "SME" for i in snap.in_ipos)
    assert any(i.close_date == today.isoformat() for i in snap.in_ipos)
    assert any(i.open_date < today.isoformat() < i.close_date for i in snap.in_ipos)
    assert len(snap.us_ipos) >= 1


# ---------------------------------------------------------------------------
# Caching, TTL, error cooldown, corrupt recovery, privacy
# ---------------------------------------------------------------------------

def test_service_ttl_error_cooldown_force_and_corrupt_recovery(tmp_path: Path, monkeypatch):
    cache_path = tmp_path / "calendar_cache.json"
    cache_path.write_text("{not valid json!!!", encoding="utf-8")

    t_mono = [1000.0]
    monkeypatch.setattr("providers.calendar_feeds.time.monotonic", lambda: t_mono[0])

    calls = []
    key_box = ["SECRET_FINNHUB_TOKEN_XYZ"]
    fail_earnings = [False]

    def fetcher(url, params=None, headers=None, timeout=None):
        calls.append(url)
        if url == FINNHUB_EARNINGS_URL:
            if fail_earnings[0]:
                raise RuntimeError(f"GET {url}?token={key_box[0]} failed")
            return _FakeResponse(200, {"earningsCalendar": [
                {"symbol": "AAPL", "date": "2026-12-24", "hour": "amc", "epsEstimate": 2.35}
            ]})
        if url == FINNHUB_IPO_URL:
            return _FakeResponse(200, {"ipoCalendar": [
                {"name": "Nova AI", "symbol": "NVAI", "date": "2026-12-29", "price": "18-20", "totalSharesValue": 200_000_000}
            ]})
        if url == THEIPOLIST_URL:
            return _FakeResponse(200, [
                {"name": "India Co", "slug": "india-co", "board": "Mainboard", "status": "open",
                 "open_date": "2026-12-22", "close_date": "2026-12-24"}
            ])
        return _FakeResponse(404)

    svc = CalendarFeedService(cache_path, get_api_key=lambda: key_box[0], fetcher=fetcher)
    # Corrupt cache recovered cleanly to empty snapshot.
    assert svc.get_snapshot().earnings == []

    today = date(2026, 12, 23)
    # allow_network=False performs 0 calls.
    svc.refresh(today, allow_network=False)
    assert calls == []

    # demo=True performs 0 calls and does not write cache.
    demo_snap = svc.refresh(today, demo=True)
    assert demo_snap.is_demo is True
    assert calls == []

    # First live refresh fetches all 3 feeds and writes cache.
    snap = svc.refresh(today)
    assert len(calls) == 3
    assert len(snap.earnings) == 1
    assert cache_path.exists()
    cache_text = cache_path.read_text(encoding="utf-8")
    assert key_box[0] not in cache_text

    # Second refresh inside TTL makes 0 calls.
    calls.clear()
    svc.refresh(today)
    assert calls == []

    # Force refresh with failing earnings keeps cached earnings and never leaks secret.
    fail_earnings[0] = True
    snap2 = svc.refresh(today, force=True)
    assert len(snap2.earnings) == 1
    assert snap2.earnings_error
    assert key_box[0] not in snap2.earnings_error
    assert "token=" not in snap2.earnings_error.lower()

    # Inside ERROR_RETRY_S cooldown, non-forced refresh skips failing earnings.
    calls.clear()
    t_mono[0] += ERROR_RETRY_S - 10
    svc.refresh(today)
    assert FINNHUB_EARNINGS_URL not in calls

    # After cooldown expires, non-forced refresh retries earnings.
    calls.clear()
    t_mono[0] += 20
    fail_earnings[0] = False
    snap3 = svc.refresh(today)
    assert FINNHUB_EARNINGS_URL in calls
    assert snap3.earnings_error == ""
    svc.close()


def test_no_key_to_key_transition_bypasses_cooldown(tmp_path: Path):
    key_box = [""]
    calls = []

    def fetcher(url, params=None, headers=None, timeout=None):
        calls.append(url)
        if url == THEIPOLIST_URL:
            return _FakeResponse(200, [{"name": "IN Co", "slug": "in-co", "board": "Mainboard", "status": "open",
                                        "open_date": "2026-12-22", "close_date": "2026-12-24"}])
        if url == FINNHUB_EARNINGS_URL:
            return _FakeResponse(200, {"earningsCalendar": [{"symbol": "MSFT", "date": "2026-12-29"}]})
        if url == FINNHUB_IPO_URL:
            return _FakeResponse(200, {"ipoCalendar": []})
        return _FakeResponse(404)

    svc = CalendarFeedService(tmp_path / "calendar_cache.json", get_api_key=lambda: key_box[0], fetcher=fetcher)
    today = date(2026, 12, 23)
    s1 = svc.refresh(today)
    assert len(s1.in_ipos) == 1
    assert "Finnhub API key" in s1.earnings_error

    # User adds API key -> immediate non-forced refresh fetches US feeds.
    key_box[0] = "NEW_LIVE_KEY_999"
    s2 = svc.refresh(today)
    assert [e.symbol for e in s2.earnings] == ["MSFT"]
    assert s2.earnings_error == ""
    svc.close()


def test_roundtrip_dataclasses():
    e = EarningsItem("NVDA", "NVIDIA", "2026-12-23", "amc", 4, 2026, 0.89, 0.92, 38e9, 39e9, True, "finnhub")
    assert EarningsItem.from_dict(e.to_dict()) == e
    i = IpoItem(id="in:x", country="IN", name="X Ltd", board="Mainboard", status="open",
                open_date="2026-12-22", close_date="2026-12-24", price_range="₹100–₹110",
                lot_size=100, min_investment=11000.0, url="https://theipolist.in/ipo/x", source="theipolist")
    assert IpoItem.from_dict(i.to_dict()) == i
    ev = CalendarDayEvent("earn:NVDA:2026-12-23:amc", "earnings", "2026-12-23", "earnings", 0, True, earnings=e)
    assert CalendarDayEvent.from_dict(ev.to_dict()) == ev
    snap = CalendarSnapshot(earnings=[e], in_ipos=[i], earnings_fetched_at="2026-12-23T10:00:00+00:00")
    assert CalendarSnapshot.from_dict(snap.to_dict()).earnings == [e]


# ---------------------------------------------------------------------------
# AppController wiring
# ---------------------------------------------------------------------------

def test_controller_mock_provider_zero_network_and_demo(tmp_path: Path):
    ctrl, _now = _make_ctrl(tmp_path, provider=MockProvider({}))
    assert ctrl.supports_live_calendar() is False

    # Fail loudly if calendar_service tries to open a network session.
    called = []
    ctrl.calendar_service._fetcher = lambda *a, **kw: called.append(a)
    notified = []
    ctrl.add_calendar_listener(lambda: notified.append(True))

    res = []
    ctrl.refresh_calendar(lambda snap, err: res.append((snap, err)))
    assert called == []
    assert len(res) == 1 and res[0][1] is None
    assert notified == [True]

    ctrl.remove_calendar_listener(ctrl._calendar_listeners[0])
    assert ctrl._calendar_listeners == []

    # Demo mode returns demo fixtures without network.
    ctrl.is_demo = True
    demo_snap = ctrl.get_calendar_snapshot()
    assert demo_snap.is_demo is True
    assert ctrl.next_earnings_summary("NVDA").startswith("Next Earnings:")
    assert ctrl.calendar_badge_info()["urgent"] is True
    ctrl.mark_shutdown()


def test_controller_calendar_prefs_persistence(tmp_path: Path):
    ctrl, _now = _make_ctrl(tmp_path)
    assert ctrl.get_calendar_prefs() == DEFAULT_CALENDAR_PREFS

    updated = ctrl.set_calendar_prefs({
        "type_filter": "ipo",
        "earnings_scope": "bogus",
        "ipo_region": "IN",
        "india_board": "SME",
        "view_mode": "list",
    })
    assert updated == {
        "type_filter": "ipo",
        "earnings_scope": "major",
        "ipo_region": "in",
        "india_board": "sme",
        "view_mode": "list",
    }

    # Reload from disk.
    ctrl2, _now = _make_ctrl(tmp_path)
    assert ctrl2.get_calendar_prefs() == updated


def test_controller_first_live_api_key_skips_quarantined_without_mutating():
    class _FakeFinnhub:
        name = "finnhub"

        def __init__(self):
            self._pool_lock = threading.RLock()
            self._keys = ["KEY_BAD", "KEY_GOOD"]
            self.quarantined = {"KEY_BAD"}
            self.calls = 0

        def _clock(self):
            return 100.0

        def _usable(self, k, now):
            return k not in self.quarantined

    prov = _FakeFinnhub()
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        ctrl, _now = _make_ctrl(Path(td), provider=prov)
        assert ctrl.supports_live_calendar() is True
        assert ctrl._first_live_api_key() == "KEY_GOOD"
        assert prov.calls == 0
        assert prov._keys == ["KEY_BAD", "KEY_GOOD"]


def test_calendar_api_key_never_logged(tmp_path: Path):
    secret = "FINNHUB_SUPER_SECRET_12345"
    setup_logging(tmp_path)
    root_log = logging.getLogger("saw")
    try:
        def fetcher(url, params=None, headers=None, timeout=None):
            raise RuntimeError(f"Connection broken for {url}?token={secret}")

        svc = CalendarFeedService(tmp_path / "calendar_cache.json", get_api_key=lambda: secret, fetcher=fetcher)
        snap = svc.refresh(date(2026, 12, 23), force=True)
        svc.close()
        for h in root_log.handlers:
            h.flush()
        log_text = (tmp_path / "app.log").read_text(encoding="utf-8") if (tmp_path / "app.log").exists() else ""
        assert secret not in log_text
        assert secret not in snap.earnings_error
        assert secret not in snap.us_ipos_error
        assert "token=" not in log_text.lower()
    finally:
        for h in list(root_log.handlers):
            root_log.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass


def test_replacing_rejected_key_bypasses_cooldown(tmp_path: Path, monkeypatch):
    t_mono = [1000.0]
    monkeypatch.setattr("providers.calendar_feeds.time.monotonic", lambda: t_mono[0])

    key_box = ["BAD_KEY_111111"]
    calls = []

    def fetcher(url, params=None, headers=None, timeout=None):
        assert "token" not in (params or {})
        tok = (headers or {}).get("X-Finnhub-Token")
        calls.append((url, tok))
        if url == THEIPOLIST_URL:
            return _FakeResponse(200, [])
        if tok == "BAD_KEY_111111":
            return _FakeResponse(401)
        if url == FINNHUB_EARNINGS_URL:
            return _FakeResponse(200, {"earningsCalendar": [{"symbol": "NVDA", "date": "2026-12-24"}]})
        if url == FINNHUB_IPO_URL:
            return _FakeResponse(200, {"ipoCalendar": []})
        return _FakeResponse(404)

    svc = CalendarFeedService(tmp_path / "calendar_cache.json", get_api_key=lambda: key_box[0], fetcher=fetcher)
    today = date(2026, 12, 23)
    s1 = svc.refresh(today)
    assert "rejected" in s1.earnings_error.lower()
    assert "rejected" in s1.us_ipos_error.lower()

    # Same bad key within cooldown -> skipped
    calls.clear()
    t_mono[0] += 30
    svc.refresh(today)
    assert all(u != FINNHUB_EARNINGS_URL and u != FINNHUB_IPO_URL for u, _ in calls)

    # Replacing rejected key with new valid key -> retries immediately
    calls.clear()
    key_box[0] = "GOOD_KEY_222222"
    s2 = svc.refresh(today)
    assert [e.symbol for e in s2.earnings] == ["NVDA"]
    assert s2.earnings_error == ""
    assert s2.us_ipos_error == ""
    assert all("BAD_KEY_111111" not in msg for msg in (s2.earnings_error, s2.us_ipos_error))
    svc.close()


def test_india_ipo_parsers_filter_sse_fpo_long_windows_and_ancient_post_listing():
    today = date(2026, 12, 23)
    theipolist_rows = [
        {
            "name": "Real Mainboard",
            "slug": "real-mainboard",
            "board": "Mainboard",
            "status": "open",
            "open_date": "2026-12-22",
            "close_date": "2026-12-24",
            "listing_date": "2026-12-29",
        },
        {
            "name": "Pinkishe Foundation",
            "slug": "pinkishe-sse",
            "board": "sse",
            "status": "open",
            "open_date": "2026-12-16",
            "close_date": "2027-03-12",
        },
        {
            "name": "Endless Mainboard",
            "slug": "endless-main",
            "board": "Mainboard",
            "status": "open",
            "open_date": "2026-11-01",
            "close_date": "2027-02-01",
        },
    ]
    parsed_primary = _parse_theipolist_ipos(theipolist_rows, today)
    assert [i.name for i in parsed_primary] == ["Real Mainboard"]

    fb_rows = [
        {
            "slug": "atul-limited",
            "name": "Atul Limited",
            "board": "mainboard",
            "offer_type": "ipo",
            "stage": "post_listing",
            "open": "2026-11-02",
            "close": "2027-02-08",
            "listing": "1998-05-06",
        },
        {
            "slug": "dcw-limited",
            "name": "DCW Limited",
            "board": "mainboard",
            "offer_type": "ipo",
            "stage": "post_listing",
            "open": "2026-12-20",
            "close": "2026-12-24",
            "listing": "1995-05-25",
        },
        {
            "slug": "some-fpo",
            "name": "Some FPO Ltd",
            "board": "mainboard",
            "offer_type": "fpo",
            "stage": "upcoming",
            "open": "2026-12-28",
            "close": "2026-12-30",
        },
        {
            "slug": "real-sme",
            "name": "Real SME Ltd",
            "board": "sme",
            "offer_type": "ipo",
            "stage": "upcoming",
            "open": "2026-12-28",
            "close": "2026-12-30",
            "listing": "2027-01-04",
        },
    ]
    parsed_fb = _parse_ipos_markets_ipos(fb_rows, today)
    assert [i.name for i in parsed_fb] == ["Real SME Ltd"]


def test_controller_allow_live_calendar_override(tmp_path: Path):
    ctrl, _now = _make_ctrl(tmp_path, provider=MockProvider({}))
    assert ctrl.allow_live_calendar is None
    assert ctrl.supports_live_calendar() is False
    ctrl.allow_live_calendar = True
    assert ctrl.supports_live_calendar() is True
    ctrl.allow_live_calendar = False
    assert ctrl.supports_live_calendar() is False
    ctrl.mark_shutdown()


def test_india_ipo_bidding_days_and_day_progress_skip_weekends():
    # Standard Tue-Thu 3-day IPO
    ipo_midweek = IpoItem(
        id="in:midweek",
        country="IN",
        name="Midweek IPO",
        board="Mainboard",
        status="open",
        open_date="2026-12-22",
        close_date="2026-12-24",
        listing_date="2026-12-29",
    )
    assert india_ipo_bidding_days(ipo_midweek) == ["2026-12-22", "2026-12-23", "2026-12-24"]
    assert india_ipo_day_progress(ipo_midweek, "2026-12-22") == (1, 3)
    assert india_ipo_day_progress(ipo_midweek, "2026-12-23") == (2, 3)
    assert india_ipo_day_progress(ipo_midweek, "2026-12-24") == (3, 3)
    assert india_ipo_day_progress(ipo_midweek, "2026-12-29") is None

    # Weekend-spanning Fri-Tue IPO skips Sat/Sun -> Fri=Day 1, Mon=Day 2, Tue=Day 3
    ipo_wknd = IpoItem(
        id="in:wknd",
        country="IN",
        name="Weekend Span IPO",
        board="SME",
        status="closed",
        open_date="2026-12-18",
        close_date="2026-12-22",
        listing_date="2026-12-28",
    )
    assert india_ipo_bidding_days(ipo_wknd) == ["2026-12-18", "2026-12-21", "2026-12-22"]
    assert india_ipo_day_progress(ipo_wknd, "2026-12-18") == (1, 3)
    assert india_ipo_day_progress(ipo_wknd, "2026-12-21") == (2, 3)
    assert india_ipo_day_progress(ipo_wknd, "2026-12-22") == (3, 3)

    # Extended 4-day window
    ipo_ext = IpoItem(
        id="in:ext",
        country="IN",
        name="Extended IPO",
        board="Mainboard",
        status="upcoming",
        open_date="2026-12-28",
        close_date="2026-12-31",
    )
    assert india_ipo_bidding_days(ipo_ext) == ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]
    assert india_ipo_day_progress(ipo_ext, "2026-12-30") == (3, 4)

    # collect_calendar_events emits in_active on past, today, AND future middle days (no Sat/Sun)
    today = date(2026, 12, 23)
    snap = CalendarSnapshot(in_ipos=[ipo_midweek, ipo_wknd, ipo_ext])
    evs = collect_calendar_events(
        snap, date(2026, 12, 14), date(2027, 1, 3),
        watchlist_symbols=set(), type_filter="ipo", ipo_region="in", today=today,
    )
    assert any(e.ipo.id == "in:wknd" and e.day_role == "in_active" for e in evs["2026-12-21"])
    assert "2026-12-19" not in evs and "2026-12-20" not in evs
    assert any(e.ipo.id == "in:midweek" and e.day_role == "in_active" for e in evs["2026-12-23"])
    assert any(e.ipo.id == "in:ext" and e.day_role == "in_active" for e in evs["2026-12-29"])
    assert any(e.ipo.id == "in:ext" and e.day_role == "in_active" for e in evs["2026-12-30"])


def test_notifier_earnings_reminder_respects_mute_quiet_and_flags():
    from datetime import time as dtime
    from notifier import Notifier

    class _RecBackends:
        def __init__(self):
            self.toasts = []
            self.beeps = []

        def toast(self, text, stay=False, silent=False):
            self.toasts.append((text, stay, silent))

        def beep(self, kind):
            self.beeps.append(kind)

    class _Timers:
        def schedule(self, ms, fn):
            return 1

        def cancel(self, handle):
            pass

    rec = _RecBackends()
    cfg = Config(sound=True, toast=True, quiet_hours_ist=(dtime(23, 0), dtime(7, 0)))
    # 15:00 UTC == 20:30 IST (outside quiet hours)
    day_now = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
    # 19:00 UTC == 00:30 IST (inside quiet hours)
    quiet_now = datetime(2026, 12, 23, 19, 0, tzinfo=timezone.utc)

    n = Notifier(cfg, rec, _Timers(), lambda: day_now)
    assert n.notify_earnings_reminder("📅 Earnings Tomorrow: NVDA", "AMC · Est $0.89", chime=True, toast=True, now=day_now) is True
    assert len(rec.toasts) == 1 and "NVDA" in rec.toasts[0][0]
    assert rec.beeps == ["chime"]
    assert n._latest is None  # never touches alert popup state

    # Quiet hours suppresses both
    rec.toasts.clear()
    rec.beeps.clear()
    assert n.notify_earnings_reminder("Title", "Body", chime=True, toast=True, now=quiet_now) is False
    assert rec.toasts == [] and rec.beeps == []

    # Mute suppresses both
    n.muted = True
    assert n.notify_earnings_reminder("Title", "Body", chime=True, toast=True, now=day_now) is False
    assert rec.toasts == [] and rec.beeps == []

    # Master toast=False / sound=False respected
    from dataclasses import replace
    n.muted = False
    n.cfg = replace(cfg, toast=False)
    assert n.notify_earnings_reminder("Title", "Body", chime=True, toast=True, now=day_now) is True
    assert rec.toasts == [] and rec.beeps == ["chime"]
    rec.beeps.clear()
    n.cfg = replace(cfg, toast=False, sound=False)
    assert n.notify_earnings_reminder("Title", "Body", chime=True, toast=True, now=day_now) is False
    assert rec.toasts == [] and rec.beeps == []


def test_controller_earnings_reminders_dedup_tomorrow_today_quiet_and_prune(tmp_path: Path):
    from datetime import time as dtime
    from notifier import Notifier

    class _RecBackends:
        def __init__(self):
            self.toasts = []
            self.beeps = []

        def toast(self, text, stay=False, silent=False):
            self.toasts.append(text)

        def beep(self, kind):
            self.beeps.append(kind)

    class _Timers:
        def schedule(self, ms, fn):
            return 1

        def cancel(self, handle):
            pass

    rec = _RecBackends()
    cfg = Config(sound=True, toast=True, quiet_hours_ist=(dtime(23, 0), dtime(7, 0)))
    store = Store(tmp_path)
    wl = Watchlist(1, [StockConfig("NVDA", "HOLD"), StockConfig("TTWO", "WATCH")])
    store.save_watchlist(wl, cfg)

    now_box = [datetime(2026, 12, 23, 19, 0, tzinfo=timezone.utc)]  # 00:30 IST (quiet), Wed Dec 23 ET
    notifier = Notifier(cfg, rec, _Timers(), lambda: now_box[0])
    ctrl = AppController(cfg, store, MockProvider({}), notifier, now_fn=lambda: now_box[0])
    ctrl.engine.state["earnings_reminders_sent"] = {"OLD|2026-12-01|today": "2026-12-01"}
    ctrl.calendar_service._snapshot = CalendarSnapshot(
        earnings=[
            EarningsItem("NVDA", "NVIDIA", "2026-12-24", "amc", eps_estimate=0.89),   # tomorrow
            EarningsItem("TTWO", "Take-Two", "2026-12-26", "bmo", eps_estimate=0.58), # 3 days away -> skip
            EarningsItem("OTHER", "Other Co", "2026-12-23", "bmo", eps_estimate=1.0), # non-watchlist -> skip
        ]
    )

    # Quiet hours: suppressed and NOT marked sent
    assert ctrl._check_earnings_reminders(now_box[0]) == 0
    assert rec.toasts == []
    assert "NVDA|2026-12-24|tomorrow" not in (ctrl.engine.state.get("earnings_reminders_sent") or {})
    # Old entry >7 days pruned
    assert "OLD|2026-12-01|today" not in (ctrl.engine.state.get("earnings_reminders_sent") or {})

    # Outside quiet hours (20:30 IST Wed Dec 23): fires tomorrow reminder for NVDA once
    now_box[0] = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
    assert ctrl._check_earnings_reminders(now_box[0]) == 1
    assert len(rec.toasts) == 1 and "Earnings Tomorrow: NVDA" in rec.toasts[0]
    assert "Est $0.89" in rec.toasts[0]

    # Duplicate check same day -> 0
    assert ctrl._check_earnings_reminders(now_box[0]) == 0

    # Reload from state.json -> still deduped across restart!
    ctrl2 = AppController(cfg, store, MockProvider({}), notifier, now_fn=lambda: now_box[0])
    ctrl2.calendar_service._snapshot = ctrl.calendar_service._snapshot
    assert ctrl2._check_earnings_reminders(now_box[0]) == 0

    # Advance to Thu Dec 24 -> fires separate "Earnings Today: NVDA" reminder
    now_box[0] = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    assert ctrl2._check_earnings_reminders(now_box[0]) == 1
    assert len(rec.toasts) == 2 and "Earnings Today: NVDA" in rec.toasts[1]

    # Disabled toggle skips reminders and persists
    ctrl2.set_earnings_reminder_settings(enabled=False, chime=False)
    assert ctrl2.get_earnings_reminder_settings() == {"enabled": False, "chime": False, "notification": True}
    ctrl2.calendar_service._snapshot = CalendarSnapshot(
        earnings=[EarningsItem("TTWO", "Take-Two", "2026-12-24", "amc")]
    )
    assert ctrl2._check_earnings_reminders(now_box[0]) == 0

    # Demo mode skips reminders
    ctrl2.set_earnings_reminder_settings(enabled=True)
    ctrl2.is_demo = True
    assert ctrl2._check_earnings_reminders(now_box[0]) == 0
    ctrl2.mark_shutdown()
    ctrl.mark_shutdown()
