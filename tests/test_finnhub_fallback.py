"""Tests for Finnhub ReadTimeout/connectivity classification and automatic Yahoo live fallback."""
from __future__ import annotations

import json
import queue
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import requests

from app_core import AppController
from config import Config
from market_clock import ET, Session
from models import PriceTick, StockConfig, Watchlist
from notifier import Notifier, NullBackends
from providers.base import NetworkFailure
from providers.finnhub import FINNHUB_OUTAGE_COOLDOWN_S, YAHOO_EXT_TTL_S, FinnhubProvider
from scheduler import Scheduler
from store import Store

T_PRE = datetime(2026, 10, 21, 8, 25, 0, tzinfo=ET).astimezone(timezone.utc)
T_REG = datetime(2026, 10, 21, 10, 30, 0, tzinfo=ET).astimezone(timezone.utc)


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self.text = json.dumps(payload) if isinstance(payload, dict) else (payload or "")


def _yahoo_chart_payload(
    sym: str,
    *,
    pre_price: float = 104.5,
    reg_price: float = 102.0,
    prev_close: float = 100.0,
    pre_low: float = 103.0,
    pre_high: float = 105.0,
    reg_low: float = 101.0,
    reg_high: float = 103.5,
):
    pre_s = int(datetime(2026, 10, 21, 4, 0, tzinfo=ET).timestamp())
    pre_e = int(datetime(2026, 10, 21, 9, 30, tzinfo=ET).timestamp())
    reg_s = pre_e
    reg_e = int(datetime(2026, 10, 21, 16, 0, tzinfo=ET).timestamp())
    post_s = reg_e
    post_e = int(datetime(2026, 10, 21, 20, 0, tzinfo=ET).timestamp())
    return {
        "chart": {
            "result": [{
                "meta": {
                    "symbol": sym,
                    "shortName": f"{sym} Corp.",
                    "chartPreviousClose": prev_close,
                    "preMarketPrice": pre_price,
                    "preMarketTime": pre_s + 3600,
                    "regularMarketPrice": reg_price,
                    "regularMarketTime": reg_s + 1800,
                    "regularMarketDayLow": reg_low,
                    "regularMarketDayHigh": reg_high,
                    "currentTradingPeriod": {
                        "pre": {"start": pre_s, "end": pre_e},
                        "regular": {"start": reg_s, "end": reg_e},
                        "post": {"start": post_s, "end": post_e},
                    },
                },
                "timestamp": [pre_s + 600, pre_s + 1200],
                "indicators": {
                    "quote": [{
                        "low": [pre_low, pre_low + 0.5],
                        "high": [pre_high - 0.5, pre_high],
                        "close": [pre_low + 0.2, pre_price],
                    }]
                },
            }]
        }
    }


def _make_controller(tmp_path, symbols, provider, *, now_ref):
    class _Timers:
        def schedule(self, _ms, _fn):
            return None

        def cancel(self, _h):
            return None

    st = Store(tmp_path)
    cfg = Config(poll_seconds=15, adaptive_polling=True, num_keys=max(1, provider.key_count))
    wl = Watchlist(symbols=[StockConfig(s, "WATCH", alerts=[]) for s in symbols])
    st.save_watchlist(wl, cfg)
    notifier = Notifier(cfg, NullBackends(), _Timers(), lambda: now_ref[0])
    ctrl = AppController(cfg, st, provider, notifier, now_fn=lambda: now_ref[0])
    q = queue.Queue()
    sched = Scheduler(provider, ctrl.symbols, q, cfg, now_fn=lambda: now_ref[0], jitter_fn=lambda: 0.0)
    return ctrl, sched, q


def test_read_timeout_shows_server_down_cloud_not_offline_wifi(tmp_path, monkeypatch):
    now_ref = [T_PRE]
    clock_ref = [100.0]
    fp = FinnhubProvider(
        ["k1", "k2"],
        now_fn=lambda: now_ref[0],
        clock_fn=lambda: clock_ref[0],
        sleep_fn=lambda _s: None,
    )
    try:
        monkeypatch.setattr(fp._s, "get", lambda *a, **kw: (_ for _ in ()).throw(requests.exceptions.ReadTimeout("timed out")))
        monkeypatch.setattr(fp._yahoo_s, "get", lambda *a, **kw: _Resp(500, {}))
        monkeypatch.setattr(FinnhubProvider, "_probe_internet", staticmethod(lambda: True))

        with pytest.raises(NetworkFailure) as ei:
            fp.fetch_quotes(["TTWO", "HOOD", "NVDA", "SPCX"])
        assert getattr(ei.value, "server_timeout", False) is True
        assert fp.is_offline is False
        assert fp.server_down is True

        ctrl, sched, q = _make_controller(tmp_path, ["TTWO", "HOOD", "NVDA", "SPCX"], fp, now_ref=now_ref)
        sched.poll_once()
        ctrl.drain(q)

        strip = ctrl.status_strip(now_ref[0])
        assert strip.heartbeat_color == "amber"
        assert len(strip.problems) == 1
        assert strip.problems[0].kind == "server_down"
        assert strip.problems[0].glyph == "☁️❌"
        assert strip.problems[0].tooltip == "Finnhub not responding, retrying"
    finally:
        fp.close()


def test_connection_error_when_internet_online_vs_offline(tmp_path, monkeypatch):
    now_ref = [T_PRE]
    probe_state = {"online": True}
    fp = FinnhubProvider(
        "k1",
        now_fn=lambda: now_ref[0],
        clock_fn=lambda: 100.0,
        sleep_fn=lambda _s: None,
    )
    try:
        monkeypatch.setattr(fp._s, "get", lambda *a, **kw: (_ for _ in ()).throw(requests.exceptions.ConnectionError("reset")))
        monkeypatch.setattr(fp._yahoo_s, "get", lambda *a, **kw: _Resp(500, {}))
        monkeypatch.setattr(FinnhubProvider, "_probe_internet", staticmethod(lambda: probe_state["online"]))

        ctrl, sched, q = _make_controller(tmp_path, ["TTWO", "HOOD", "NVDA"], fp, now_ref=now_ref)

        # Internet online -> Finnhub unreachable => server_down cloud icon (NOT offline Wi-Fi)
        sched.poll_once()
        ctrl.drain(q)
        assert fp.is_offline is False and fp.server_down is True
        strip_srv = ctrl.status_strip(now_ref[0])
        assert [p.glyph for p in strip_srv.problems] == ["☁️❌"]

        # Internet truly offline => offline No-WiFi icon
        probe_state["online"] = False
        now_ref[0] = now_ref[0] + timedelta(seconds=20)
        fp._yahoo_err_until.clear()
        sched.poll_once()
        ctrl.drain(q)
        assert fp.is_offline is True
        strip_off = ctrl.status_strip(now_ref[0])
        assert [p.glyph for p in strip_off.problems] == ["🚫📶"]
    finally:
        fp.close()


def test_yahoo_fallback_serves_live_pre_and_regular_quotes_on_finnhub_timeout_with_cooldown_and_recovery(
    tmp_path, monkeypatch
):
    now_ref = [T_PRE]
    clock_ref = [100.0]
    finnhub_calls = []
    yahoo_calls = []
    finnhub_up = {"ok": False}
    yahoo_bump = {"delta": 0.0}

    def fake_fh_get(url, params=None, timeout=None, headers=None):
        if "/stock/market-status" in url:
            if not finnhub_up["ok"]:
                raise requests.exceptions.ReadTimeout("finnhub status slow")
            return _Resp(200, {"isOpen": False, "holiday": None, "session": "pre-market"})
        sym = (params or {}).get("symbol")
        finnhub_calls.append(sym)
        if not finnhub_up["ok"]:
            raise requests.exceptions.ReadTimeout("finnhub slow")
        return _Resp(200, {"c": 110.0, "pc": 100.0, "d": 10.0, "dp": 10.0, "h": 111.0, "l": 108.0, "t": 1792588200})

    def fake_y_get(url, params=None, timeout=None):
        sym = url.rsplit("/", 1)[-1].split("?", 1)[0]
        yahoo_calls.append(sym)
        d = yahoo_bump["delta"]
        return _Resp(
            200,
            _yahoo_chart_payload(
                sym,
                pre_price=104.5 + d,
                reg_price=102.0 + d,
                prev_close=100.0,
                pre_low=103.0,
                pre_high=105.0 + d,
                reg_low=101.0,
                reg_high=103.5 + d,
            ),
        )

    fp = FinnhubProvider(
        ["k1", "k2"],
        now_fn=lambda: now_ref[0],
        clock_fn=lambda: clock_ref[0],
        sleep_fn=lambda _s: None,
    )
    try:
        monkeypatch.setattr(fp._s, "get", fake_fh_get)
        monkeypatch.setattr(fp._yahoo_s, "get", fake_y_get)

        syms = ["TTWO", "HOOD", "NVDA", "SPCX"]
        ctrl, sched, q = _make_controller(tmp_path, syms, fp, now_ref=now_ref)
        ctrl.session_override = Session.PRE
        sched.provider_session = Session.PRE

        # 1. Finnhub ReadTimeout on first 3 symbols -> aborts 4th & serves all 4 via Yahoo backup
        sched.poll_once()
        ctrl.drain(q)
        assert finnhub_calls == ["TTWO", "HOOD", "NVDA"]
        assert fp.server_down is True
        assert fp.is_offline is False
        assert fp.using_yahoo_fallback is True
        rows = ctrl.row_views(now_ref[0])
        assert [r.symbol for r in rows] == syms
        assert all(r.live_price == Decimal("104.5") for r in rows)
        assert all("+4.50%" in r.change_text for r in rows)
        assert all(r.day_low == Decimal("103.0") and r.day_high == Decimal("105.0") for r in rows)
        assert all(r.color in ("up", "down") for r in rows)  # live green, not stale amber

        strip = ctrl.status_strip(now_ref[0])
        assert strip.heartbeat_color == "amber"
        assert "Yahoo backup" in strip.heartbeat_tooltip
        assert [p.glyph for p in strip.problems] == ["☁️❌"]
        assert strip.problems[0].tooltip == "Finnhub not responding, using Yahoo backup"

        # 2. Inside 45s cooldown: Finnhub is skipped completely, Yahoo serves fresh update after TTL
        calls_before = len(finnhub_calls)
        clock_ref[0] += 15.0
        now_ref[0] = now_ref[0] + timedelta(seconds=15)
        yahoo_bump["delta"] = 1.0
        sched.poll_once()
        ctrl.drain(q)
        assert len(finnhub_calls) == calls_before
        assert all(r.live_price == Decimal("105.5") for r in ctrl.row_views(now_ref[0]))

        # 3. Past 45s cooldown while Finnhub still failing -> fast 1-symbol re-probe (not 3)
        calls_before = len(finnhub_calls)
        clock_ref[0] += FINNHUB_OUTAGE_COOLDOWN_S
        now_ref[0] = now_ref[0] + timedelta(seconds=int(FINNHUB_OUTAGE_COOLDOWN_S))
        sched.poll_once()
        ctrl.drain(q)
        assert len(finnhub_calls) - calls_before == 1
        assert fp.using_yahoo_fallback is True

        # 4. Also verify REGULAR session Yahoo fallback uses regularMarketPrice & 12s TTL
        ctrl.session_override = Session.REGULAR
        sched.provider_session = Session.REGULAR
        clock_ref[0] += YAHOO_EXT_TTL_S + 1.0
        now_ref[0] = T_REG
        yahoo_bump["delta"] = 2.0
        sched.poll_once()
        ctrl.drain(q)
        reg_rows = ctrl.row_views(now_ref[0])
        assert all(r.live_price == Decimal("104.0") for r in reg_rows)
        assert all(r.day_low == Decimal("101.0") and r.day_high == Decimal("105.5") for r in reg_rows)
        # Advance past 12s (well under 15m _ext_regular_cache TTL) and verify RH fallback refreshes live
        clock_ref[0] += YAHOO_EXT_TTL_S + 1.0
        now_ref[0] = now_ref[0] + timedelta(seconds=int(YAHOO_EXT_TTL_S) + 1)
        yahoo_bump["delta"] = 3.0
        sched.poll_once()
        ctrl.drain(q)
        assert all(r.live_price == Decimal("105.0") for r in ctrl.row_views(now_ref[0]))

        # 5. Recovery: Finnhub responds HTTP 200 -> clears fallback/server_down and restores green dot
        finnhub_up["ok"] = True
        clock_ref[0] += FINNHUB_OUTAGE_COOLDOWN_S
        now_ref[0] = now_ref[0] + timedelta(seconds=int(FINNHUB_OUTAGE_COOLDOWN_S))
        sched.poll_once()
        ctrl.drain(q)
        assert fp.server_down is False
        assert fp.using_yahoo_fallback is False
        assert ctrl.server_down is False
        strip_ok = ctrl.status_strip(now_ref[0])
        assert strip_ok.heartbeat_color == "green"
        assert strip_ok.problems == []
    finally:
        fp.close()


def test_yahoo_fallback_during_cooldown_detects_real_wifi_drop(tmp_path, monkeypatch):
    now_ref = [T_PRE]
    clock_ref = [100.0]
    yahoo_up = {"ok": True}
    probe_up = {"ok": True}

    def fake_fh_get(*_a, **_kw):
        raise requests.exceptions.ReadTimeout("finnhub timed out")

    def fake_y_get(url, *_a, **_kw):
        if not yahoo_up["ok"]:
            raise requests.exceptions.ConnectionError("wifi cut")
        sym = url.rsplit("/", 1)[-1].split("?", 1)[0]
        return _Resp(200, _yahoo_chart_payload(sym))

    fp = FinnhubProvider(
        "k1",
        now_fn=lambda: now_ref[0],
        clock_fn=lambda: clock_ref[0],
        sleep_fn=lambda _s: None,
    )
    try:
        monkeypatch.setattr(fp._s, "get", fake_fh_get)
        monkeypatch.setattr(fp._yahoo_s, "get", fake_y_get)
        monkeypatch.setattr(FinnhubProvider, "_probe_internet", staticmethod(lambda: probe_up["ok"]))

        ctrl, sched, q = _make_controller(tmp_path, ["TTWO", "HOOD", "NVDA"], fp, now_ref=now_ref)
        ctrl.session_override = Session.PRE

        # First poll enters 45s cooldown using Yahoo backup
        sched.poll_once()
        ctrl.drain(q)
        assert fp.using_yahoo_fallback is True

        # During cooldown, internet truly disconnects (both Yahoo & probe fail)
        clock_ref[0] += YAHOO_EXT_TTL_S + 2.0
        now_ref[0] = now_ref[0] + timedelta(seconds=int(YAHOO_EXT_TTL_S) + 2)
        yahoo_up["ok"] = False
        probe_up["ok"] = False
        sched.poll_once()
        ctrl.drain(q)

        assert fp.is_offline is True
        assert fp.using_yahoo_fallback is False
        assert fp._finnhub_down_until == 0.0
        strip = ctrl.status_strip(now_ref[0])
        assert [p.glyph for p in strip.problems] == ["🚫📶"]
    finally:
        fp.close()


def test_partial_finnhub_timeout_backfills_missing_symbols_from_yahoo(tmp_path, monkeypatch):
    seen_timeouts = []
    fp = FinnhubProvider("k1", sleep_fn=lambda _s: None)
    try:
        def fake_fh_get(url, params=None, timeout=None, headers=None):
            seen_timeouts.append(timeout)
            sym = (params or {}).get("symbol")
            if sym == "TTWO":
                raise requests.exceptions.ReadTimeout("single timeout")
            return _Resp(200, {"c": 210.0, "pc": 205.0, "d": 5.0, "dp": 2.44, "h": 212.0, "l": 208.0, "t": 1792588200})

        def fake_y_get(url, params=None, timeout=None):
            sym = url.rsplit("/", 1)[-1].split("?", 1)[0]
            return _Resp(200, _yahoo_chart_payload(sym, pre_price=241.0, prev_close=238.0))

        monkeypatch.setattr(fp._s, "get", fake_fh_get)
        monkeypatch.setattr(fp._yahoo_s, "get", fake_y_get)

        fp.current_session = "PRE"
        ticks = fp.fetch_quotes(["AAPL", "TTWO"])
        assert seen_timeouts and all(t == fp._timeout for t in seen_timeouts)
        assert [t.symbol for t in ticks] == ["AAPL", "TTWO"]
        assert ticks[0].source == "finnhub"
        assert ticks[1].source == "yahoo_fallback"
        assert ticks[1].price == Decimal("241.0")
        assert fp.server_down is False
        assert fp.is_offline is False
        assert fp.using_yahoo_fallback is False
        assert fp._finnhub_down_until == 0.0

        now_ref = [T_PRE]
        ctrl, _sched, _q = _make_controller(tmp_path, ["AAPL", "TTWO"], fp, now_ref=now_ref)
        ctrl.session_override = Session.PRE
        ctrl.on_ticks(ticks, now_ref[0])
        strip = ctrl.status_strip(now_ref[0])
        assert strip.heartbeat_color == "green"
        assert strip.problems == []
    finally:
        fp.close()


def test_ws_live_ticks_preserve_rest_fallback_status_with_clear_tooltip_until_rest_recovers(
    tmp_path, monkeypatch
):
    now_ref = [T_REG]
    ws_state = {"live": True}

    class _StubWs:
        def is_streaming_live(self):
            return ws_state["live"]

        def status(self):
            return {
                "enabled": True,
                "available": True,
                "streaming_live": ws_state["live"],
                "connected": ws_state["live"],
                "subscribed": 1,
                "last_trade_at": now_ref[0],
            }

    class _Prov:
        key_count = 2
        server_down = True
        using_yahoo_fallback = True
        is_offline = False

        def healthy_key_count(self):
            return 2

        def pool_status(self):
            return []

        def fetch_quotes(self, symbols):
            return []

    st = Store(tmp_path)
    cfg = Config(poll_seconds=15, adaptive_polling=True, num_keys=2)
    wl = Watchlist(symbols=[StockConfig("AAPL", "WATCH", alerts=[])])
    st.save_watchlist(wl, cfg)
    notifier = Notifier(
        cfg,
        NullBackends(),
        type("_T", (), {"schedule": lambda *_a: None, "cancel": lambda *_a: None})(),
        lambda: now_ref[0],
    )
    ctrl = AppController(cfg, st, _Prov(), notifier, now_fn=lambda: now_ref[0], session_override=Session.REGULAR)
    ctrl.ws_stream = _StubWs()

    # 1. REST Yahoo backup batch arrives first -> REST fallback state active
    fb_tick = PriceTick(
        symbol="AAPL",
        price=Decimal("350.00"),
        prev_close=Decimal("345.00"),
        change=Decimal("5.00"),
        change_pct=Decimal("1.45"),
        day_high=Decimal("351.00"),
        day_low=Decimal("348.00"),
        provider_time=now_ref[0],
        fetched_at=now_ref[0],
        source="yahoo_fallback",
        pre_price=Decimal("347.00"),
        reg_price=Decimal("350.00"),
        session_kind="REGULAR",
    )
    ctrl.on_ticks([fb_tick], now_ref[0])
    assert ctrl.server_down is True
    assert ctrl._using_yahoo_fallback is True

    # 2. Live WebSocket trade arrives while REST is still slow -> Green WS dot + clear WS+Yahoo problem tooltip
    now_ref[0] = now_ref[0] + timedelta(seconds=2)
    ws_tick = PriceTick(
        symbol="AAPL",
        price=Decimal("351.25"),
        prev_close=Decimal("345.00"),
        change=Decimal("6.25"),
        change_pct=Decimal("1.81"),
        day_high=None,
        day_low=None,
        provider_time=now_ref[0],
        fetched_at=now_ref[0],
        source="finnhub_ws",
        pre_price=Decimal("347.00"),
        reg_price=Decimal("351.25"),
        session_kind="REGULAR",
    )
    ctrl.on_ticks([ws_tick], now_ref[0])
    assert ctrl.server_down is True
    assert ctrl._using_yahoo_fallback is True
    rows = ctrl.row_views(now_ref[0])
    assert len(rows) == 1 and rows[0].color == "up" and rows[0].live_price == Decimal("351.25")
    strip_ws = ctrl.status_strip(now_ref[0])
    assert strip_ws.heartbeat_color == "green"
    assert "Live (WS)" in strip_ws.heartbeat_tooltip
    assert [p.glyph for p in strip_ws.problems] == ["☁️❌"]
    assert strip_ws.problems[0].tooltip == "Finnhub REST slow (WS live + Yahoo backup)"

    # 3. WS disconnects while REST is still down -> switches cleanly to Amber + Yahoo backup tooltip
    ws_state["live"] = False
    strip_down = ctrl.status_strip(now_ref[0])
    assert strip_down.heartbeat_color == "amber"
    assert [p.glyph for p in strip_down.problems] == ["☁️❌"]
    assert strip_down.problems[0].tooltip == "Finnhub not responding, using Yahoo backup"

    # 4. Clean Finnhub REST batch succeeds -> clears fallback/server_down and restores green dot with 0 problems
    _Prov.server_down = False
    _Prov.using_yahoo_fallback = False
    now_ref[0] = now_ref[0] + timedelta(seconds=5)
    fh_tick = PriceTick(
        symbol="AAPL",
        price=Decimal("351.50"),
        prev_close=Decimal("345.00"),
        change=Decimal("6.50"),
        change_pct=Decimal("1.88"),
        day_high=Decimal("352.00"),
        day_low=Decimal("348.00"),
        provider_time=now_ref[0],
        fetched_at=now_ref[0],
        source="finnhub",
        pre_price=Decimal("347.00"),
        reg_price=Decimal("351.50"),
        session_kind="REGULAR",
    )
    ctrl.on_ticks([fh_tick], now_ref[0])
    assert ctrl.server_down is False
    assert ctrl._using_yahoo_fallback is False
    strip_ok = ctrl.status_strip(now_ref[0])
    assert strip_ok.heartbeat_color == "green"
    assert strip_ok.problems == []


def test_weekday_overnight_closed_rollover_clears_stale_ah_in_pre_and_regular(tmp_path):
    class _Prov:
        key_count = 1
        server_down = False
        is_offline = False

        def healthy_key_count(self):
            return 1

        def pool_status(self):
            return []

        def fetch_quotes(self, symbols):
            return []

    wed_after = datetime(2026, 10, 21, 17, 0, tzinfo=ET).astimezone(timezone.utc)
    thu_closed = datetime(2026, 10, 22, 0, 5, tzinfo=ET).astimezone(timezone.utc)
    thu_pre = datetime(2026, 10, 22, 7, 0, tzinfo=ET).astimezone(timezone.utc)
    thu_reg = datetime(2026, 10, 22, 11, 5, tzinfo=ET).astimezone(timezone.utc)
    now_ref = [wed_after]

    ctrl, _sched, _q = _make_controller(tmp_path, ["AAPL"], _Prov(), now_ref=now_ref)
    ctrl.on_ticks([
        PriceTick(
            symbol="AAPL",
            price=Decimal("205.50"),
            prev_close=Decimal("200.00"),
            change=Decimal("5.50"),
            change_pct=Decimal("2.75"),
            day_high=Decimal("206.00"),
            day_low=Decimal("201.00"),
            provider_time=wed_after,
            fetched_at=wed_after,
            source="finnhub",
            pre_price=Decimal("201.00"),
            reg_price=Decimal("204.00"),
            ah_price=Decimal("205.50"),
            session_kind="AFTER",
        )
    ], wed_after)

    # Overnight CLOSED poll preserves Wed AH and keeps Wed session_date
    now_ref[0] = thu_closed
    ctrl.on_ticks([
        PriceTick(
            symbol="AAPL",
            price=Decimal("205.50"),
            prev_close=Decimal("200.00"),
            change=Decimal("5.50"),
            change_pct=Decimal("2.75"),
            day_high=Decimal("206.00"),
            day_low=Decimal("201.00"),
            provider_time=wed_after,
            fetched_at=thu_closed,
            source="finnhub",
            pre_price=Decimal("201.00"),
            reg_price=Decimal("204.00"),
            ah_price=Decimal("205.50"),
            session_kind="CLOSED",
        )
    ], thu_closed)
    ss = ctrl.engine.state["symbols"]["AAPL"]
    assert ss["session_date"] == "2026-10-21"
    assert ss["ah_price"] == "205.50"
    assert ctrl.row_views(thu_closed)[0].ah_price_text == "205.50"

    # Before first Thursday tick arrives, PRE row_views suppresses stale AH immediately
    now_ref[0] = thu_pre
    assert ctrl.row_views(thu_pre)[0].ah_price_text == "—"

    # First Thursday PRE tick advances session_date and purges stale AH cleanly
    ctrl.on_ticks([
        PriceTick(
            symbol="AAPL",
            price=Decimal("207.25"),
            prev_close=Decimal("204.00"),
            change=Decimal("3.25"),
            change_pct=Decimal("1.59"),
            day_high=Decimal("208.00"),
            day_low=Decimal("206.50"),
            provider_time=thu_pre,
            fetched_at=thu_pre,
            source="finnhub",
            pre_price=Decimal("207.25"),
            reg_price=Decimal("204.00"),
            ah_price=None,
            session_kind="PRE",
        )
    ], thu_pre)
    assert ss["session_date"] == "2026-10-22"
    assert "ah_price" not in ss
    assert ctrl.rows["AAPL"].ah_price is None
    assert ctrl.row_views(thu_pre)[0].ah_price_text == "—"

    # Self-heal pre-tainted state.json (session_date == today + stale ah_price) on next live REGULAR tick
    now_ref[0] = thu_reg
    ss["ah_price"] = "240.00"
    ctrl.rows["AAPL"].ah_price = Decimal("240.00")
    ctrl.on_ticks([
        PriceTick(
            symbol="AAPL",
            price=Decimal("209.00"),
            prev_close=Decimal("204.00"),
            change=Decimal("5.00"),
            change_pct=Decimal("2.45"),
            day_high=Decimal("210.00"),
            day_low=Decimal("207.00"),
            provider_time=thu_reg,
            fetched_at=thu_reg,
            source="finnhub",
            pre_price=Decimal("207.25"),
            reg_price=Decimal("209.00"),
            ah_price=None,
            session_kind="REGULAR",
        )
    ], thu_reg)
    assert "ah_price" not in ss
    assert ctrl.rows["AAPL"].ah_price is None
    assert ctrl.row_views(thu_reg)[0].ah_price_text == "—"
