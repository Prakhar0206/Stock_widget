"""Targeted regression tests for Wave 1 (P0) audit fixes:
C1, C2, H1-H16, H25, H26.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tkinter as tk
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_core import AppController
from config import Config, parse_config
from data_checks import FeedHealth
from engine import AlertEngine, Notification
from market_clock import ET, MarketCalendar, Session
from models import (
    ARMED,
    COOLDOWN,
    DISARMED,
    DONE,
    EXPIRED,
    WAIT_CROSS,
    Alert,
    AlertEvent,
    OHLCBar,
    PriceTick,
    StockConfig,
    TradeInfo,
    Watchlist,
    resolve_notification_spec,
)
from notifier import Notifier, NullBackends
from providers.base import NetworkFailure
from providers.calendar_feeds import CalendarFeedService, CalendarSnapshot, EarningsItem
from providers.finnhub import FinnhubProvider
from scheduler import Scheduler
from store import Store

T_REG = datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc)   # Tue 11:00 ET (REGULAR)
T_PRE = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)   # Tue 08:00 ET (PRE)
T_AFT = datetime(2026, 10, 13, 21, 0, tzinfo=timezone.utc)   # Tue 17:00 ET (AFTER)


class _FakeClock:
    def __init__(self, t: datetime):
        self.now = t

    def __call__(self) -> datetime:
        return self.now


class _FakeTimers:
    def __init__(self):
        self._seq = 0
        self.jobs: dict[int, tuple[int, object]] = {}

    def schedule(self, ms: int, fn):
        self._seq += 1
        self.jobs[self._seq] = (ms, fn)
        return self._seq

    def cancel(self, handle) -> None:
        self.jobs.pop(handle, None)


class _RecBackends:
    def __init__(self):
        self.toasts: list[tuple] = []
        self.popups: list[tuple] = []
        self.beeps: list[str] = []
        self.flashes: list[tuple] = []
        self.closed = 0

    def toast(self, text, stay=False, silent=True):
        self.toasts.append((text, stay, silent))

    def popup_show(self, text, priority, seconds, on_ack):
        self.popups.append((text, priority, seconds, on_ack))

    def popup_close(self):
        self.closed += 1

    def beep(self, kind):
        self.beeps.append(kind)

    def flash(self, symbol, ms):
        self.flashes.append((symbol, ms))


class _FakeResp:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload

    def json(self):
        return self._payload


class _FakeYahoo:
    def __init__(self, mapping: dict[str, _FakeResp]):
        self.mapping = mapping
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        for sym, resp in self.mapping.items():
            if sym in url:
                return resp
        return _FakeResp(404, {"chart": {"error": {"code": "Not Found"}}})

    def close(self):
        pass


class _DeferredCatchupProvider:
    name = "mock"
    key_count = 1
    server_down = False
    using_yahoo_fallback = False

    def __init__(self):
        self.calls: list[tuple[list[str], datetime, datetime]] = []
        self.bars_by_sym: dict[str, list[OHLCBar]] = {}
        self.failed_syms: list[str] = []

    def fetch_intraday_bars(self, symbols, since, until):
        self.calls.append((list(symbols), since, until))
        return {s: list(self.bars_by_sym.get(s, [])) for s in symbols if s in self.bars_by_sym}

    def get_last_intraday_failed_symbols(self):
        return list(self.failed_syms)


def _tick(sym: str, price: str, when: datetime, prev_close: str | None = "100", source: str = "finnhub") -> PriceTick:
    return PriceTick(
        symbol=sym,
        price=D(price),
        prev_close=(D(prev_close) if prev_close is not None else None),
        change=None,
        change_pct=None,
        day_high=None,
        day_low=None,
        provider_time=when,
        fetched_at=when,
        source=source,
    )


def _bar(when: datetime, op: str, hi: str, lo: str, cl: str, sym: str = "AAPL") -> OHLCBar:
    return OHLCBar(symbol=sym, time=when, open=D(op), high=D(hi), low=D(lo), close=D(cl), prev_close=None, source="yahoo_1m")


def _make_ctrl(tmp_path: Path, stocks: list[StockConfig], *, now: datetime = T_REG, cfg: Config | None = None, prov=None, polling_enabled: bool = True):
    cfg = cfg or Config(extended_hours=True, poll_seconds=60)
    st = Store(tmp_path)
    st.save_watchlist(Watchlist(symbols=stocks), cfg)
    clock = _FakeClock(now)
    timers = _FakeTimers()
    backends = _RecBackends()
    notifier = Notifier(cfg, backends, timers, clock)
    prov = prov or _DeferredCatchupProvider()
    pending_calls: list[tuple] = []

    def _run_call(work, cb):
        pending_calls.append((work, cb))

    ctrl = AppController(cfg, st, prov, notifier, now_fn=clock, polling_enabled=polling_enabled, run_call=_run_call)
    return ctrl, st, notifier, backends, timers, clock, prov, pending_calls


def _flush_one(pending_calls):
    work, cb = pending_calls.pop(0)
    try:
        res = work()
    except Exception as exc:
        cb(None, exc)
    else:
        cb(res, None)


# ------------------------------------------------------------------ C1
def test_c1_slow_catchup_advances_last_active_at_no_infinite_loop(tmp_path):
    aapl = StockConfig("AAPL", "HOLD", "Apple", False, None, [Alert("a1", "greater_than", value=D("200"))])
    ctrl, _st, _n, _b, _t, clock, prov, calls = _make_ctrl(tmp_path, [aapl], now=T_REG)
    t_start = T_REG
    ctrl._touch_active(t_start - timedelta(minutes=10))
    assert ctrl.start_offline_catchup(t_start, since=t_start - timedelta(minutes=10)) is True
    # Live tick arrives 115s into a slow 120s catch-up (> gap_s=90s)
    t_buf = t_start + timedelta(seconds=115)
    clock.now = t_buf
    ctrl.on_ticks([_tick("AAPL", "150", t_buf)], t_buf)
    clock.now = t_start + timedelta(seconds=120)
    _flush_one(calls)
    saved = ctrl.engine.state["last_active_at"]
    # Must NOT rewind back to t_start — covered_until must include buffered live tick t_buf
    assert saved == t_buf.isoformat(timespec="seconds")
    # Next live tick 5s later must NOT re-trigger catch-up
    clock.now = clock.now + timedelta(seconds=5)
    ctrl.on_ticks([_tick("AAPL", "150", clock.now)], clock.now)
    assert calls == []


# ------------------------------------------------------------------ C2
def test_c2_partial_retry_deleted_sym_empty_bars_live_rewind_and_new_alert(tmp_path):
    aapl = StockConfig("AAPL", "HOLD", "Apple", False, None, [Alert("a1", "crossing_up", value=D("120"), trigger="once")])
    msft = StockConfig("MSFT", "HOLD", "Microsoft", False, None, [Alert("m1", "greater_than", value=D("500"), trigger="once")])
    ctrl, _st, _n, _b, _t, clock, prov, calls = _make_ctrl(tmp_path, [aapl, msft], now=T_REG)
    t_prev = T_REG - timedelta(minutes=10)
    ctrl._touch_active(t_prev)
    ctrl.on_ticks([_tick("AAPL", "100", t_prev), _tick("MSFT", "400", t_prev)], t_prev)
    ctrl.engine.state["last_active_at"] = t_prev.isoformat(timespec="seconds")

    # Start catch-up; AAPL fails, MSFT succeeds (empty bars)
    t0 = T_REG
    clock.now = t0
    prov.failed_syms = ["AAPL"]
    prov.bars_by_sym = {}
    ctrl.on_ticks([_tick("AAPL", "100", t0), _tick("MSFT", "400", t0)], t0)
    assert len(calls) == 1
    _flush_one(calls)
    assert "AAPL" in ctrl._pending_catchup_symbols
    assert "MSFT" not in ctrl._pending_catchup_symbols

    # Advance past retry backoff and receive live tick for AAPL -> retries ONLY AAPL (since=None)
    # Use 111 (+11% < 25% PriceFilter threshold and < new_mid 113) so live tick is accepted as trusted
    # while historical bar 115/116 (>113) would have fired new_mid retroactively if not excluded.
    t1 = t0 + timedelta(seconds=20)
    clock.now = t1
    ctrl.on_ticks([_tick("AAPL", "111", t1), _tick("MSFT", "410", t1)], t1)
    assert len(calls) == 1
    # Create a brand-new alert mid-catch-up (>113): must NOT retroactively fire on historical bars
    ctrl.save_alert("AAPL", Alert("new_mid", "greater_than", value=D("113"), trigger="once"), choice="wait_cross")
    # First verify MSFT was NOT re-fetched
    prov.failed_syms = []
    prov.bars_by_sym = {"AAPL": [_bar(t0 - timedelta(minutes=3), "105", "116", "104", "115", sym="AAPL")]}
    _flush_one(calls)
    assert calls == []
    assert prov.calls[-1][0] == ["AAPL"]
    assert ctrl.engine.alert_state("AAPL", "new_mid")["state"] != DONE
    # Older historical bar (115) must NOT rewind/overwrite live price 111 -> 115
    assert ctrl.engine.runtime("AAPL").filter.last_trusted == D("111")
    assert ctrl.engine.sym_state("AAPL")["last_price"] == "111"

    # Now test deleting a failing symbol mid-catch-up does NOT re-insert it forever
    t2 = t1 + timedelta(minutes=10)
    clock.now = t2
    prov.failed_syms = ["AAPL"]
    ctrl.on_ticks([_tick("AAPL", "111", t2), _tick("MSFT", "410", t2)], t2)
    assert len(calls) == 1
    ctrl.remove_stock("AAPL")
    _flush_one(calls)
    assert "AAPL" not in ctrl._pending_catchup_symbols
    assert ctrl._pending_catchup_symbols == {}


# ------------------------------------------------------------------ H1
def test_h1_cross_restart_session_scope_isolation():
    cfg = Config(extended_hours=True)
    eng1 = AlertEngine(cfg)
    s_reg = StockConfig("AAPL", "HOLD", "Apple", False, None, [
        Alert("reg_dn", "crossing_down", value=D("102"), session_scope="regular", trigger="once"),
        Alert("ext_up", "crossing_up", value=D("104"), session_scope="extended", trigger="once"),
    ])
    # Regular tick at 105, then After-Hours tick at 101
    eng1.process_tick(s_reg, _tick("AAPL", "105", T_REG), T_REG, Session.REGULAR)
    eng1.process_tick(s_reg, _tick("AAPL", "101", T_AFT), T_AFT, Session.AFTER)
    saved_state = copy.deepcopy(eng1.state)
    assert saved_state["symbols"]["AAPL"]["last_price_by_scope"]["regular"] == "105"
    assert saved_state["symbols"]["AAPL"]["last_price_by_scope"]["extended"] == "101"

    # Restart: next morning REGULAR tick at 101 must cross down from persisted regular=105
    eng2 = AlertEngine(cfg, saved_state)
    evs = eng2.process_tick(s_reg, _tick("AAPL", "101", T_REG + timedelta(days=1)), T_REG + timedelta(days=1), Session.REGULAR)
    assert [e.alert_id for e in evs] == ["reg_dn"]

    # extended_hours=False: PRE tick before restart must NOT swallow REGULAR open crossing
    cfg_no_ext = Config(extended_hours=False)
    eng3 = AlertEngine(cfg_no_ext)
    s_up = StockConfig("MSFT", "HOLD", "MS", False, None, [Alert("cu", "crossing_up", value=D("100"), trigger="once")])
    eng3.process_tick(s_up, _tick("MSFT", "95", T_REG), T_REG, Session.REGULAR)
    eng3.process_tick(s_up, _tick("MSFT", "102", T_PRE + timedelta(days=1)), T_PRE + timedelta(days=1), Session.PRE)
    eng4 = AlertEngine(cfg_no_ext, copy.deepcopy(eng3.state))
    evs4 = eng4.process_tick(s_up, _tick("MSFT", "102", T_REG + timedelta(days=1)), T_REG + timedelta(days=1), Session.REGULAR)
    assert [e.alert_id for e in evs4] == ["cu"]


# ------------------------------------------------------------------ H2
def test_h2_update_stock_preserves_done_cooldown_and_proximity(tmp_path):
    s = StockConfig(
        "AAPL", "HOLD", "Apple", False,
        TradeInfo(buy_price=D("100"), shares=D("10")),
        [
            Alert("pc1", "greater_than", condition_mode="pct", pct_base="prev_close", value=D("2"), trigger="once"),
            Alert("cu1", "greater_than", condition_mode="pct", pct_base="custom", ref_price=D("100"), value=D("2"), trigger="rearm"),
            Alert("bp1", "greater_than", condition_mode="pct", pct_base="buy_price", value=D("5"), trigger="once"),
        ],
    )
    ctrl, _st, _n, _b, _t, clock, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    ctrl.engine.alert_state("AAPL", "pc1")["state"] = DONE
    ctrl.engine.alert_state("AAPL", "cu1")["state"] = COOLDOWN
    ctrl.engine.alert_state("AAPL", "bp1")["state"] = DONE
    ctrl._proximity_notified.add(("AAPL", "pc1"))

    # Nickname-only edit keeps proximity state
    s_nick = copy.deepcopy(ctrl.stock("AAPL"))
    s_nick.nickname = "Apple Inc."
    ctrl.update_stock(s_nick)
    assert ("AAPL", "pc1") in ctrl._proximity_notified

    # Shares edit keeps DONE/COOLDOWN on pc1, cu1, and bp1 (buy_price unchanged)
    s_trade = copy.deepcopy(ctrl.stock("AAPL"))
    s_trade.trade = TradeInfo(buy_price=D("100"), shares=D("20"))
    ctrl.update_stock(s_trade)
    assert ctrl.engine.alert_state("AAPL", "pc1")["state"] == DONE
    assert ctrl.engine.alert_state("AAPL", "cu1")["state"] == COOLDOWN
    assert ctrl.engine.alert_state("AAPL", "bp1")["state"] == DONE


# ------------------------------------------------------------------ H3
def test_h3_moving_alert_not_dropped_on_over_24h_retried_catchup():
    cfg = Config(extended_hours=True)
    eng = AlertEngine(cfg)
    cal = MarketCalendar()
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [
        Alert("mu", "moving_up", value=D("5"), window_min=10, trigger="once"),
    ])
    t_fri = datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc)
    t_mon = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)
    # Live Monday tick arrives FIRST (>24h after Friday)
    eng.process_tick(s, _tick("AAPL", "120", t_mon), t_mon, Session.REGULAR)
    # Retried Friday offline bars replay a +6 move in 2 minutes
    fri_bars = [
        _bar(t_fri, "100", "100", "100", "100"),
        _bar(t_fri + timedelta(minutes=2), "100", "106", "100", "106"),
    ]
    evs = eng.evaluate_offline_bars(s, fri_bars, cal, t_mon)
    assert [e.alert_id for e in evs] == ["mu"]
    # Live Monday tick remains in history tail
    assert eng.runtime("AAPL").history[-1][1] == D("120")


# ------------------------------------------------------------------ H5
def test_h5_pre_market_avoids_2_day_old_finnhub_prev_close():
    t_mon_close = datetime(2026, 10, 12, 20, 0, tzinfo=timezone.utc)   # Mon 16:00 ET
    t_tue_pre = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)     # Tue 08:00 ET
    pre_ts = int(t_tue_pre.timestamp())
    prov = FinnhubProvider("k1", now_fn=lambda: t_tue_pre)
    try:
        prov._uses_real_http = True
        prov._yahoo_s = _FakeYahoo({
            "AAPL": _FakeResp(200, {
                "chart": {
                    "result": [{
                        "meta": {
                            "exchangeTimezoneName": "America/New_York",
                            "regularMarketPrice": 110.0,
                            "regularMarketTime": int(t_mon_close.timestamp()),
                            "previousClose": 100.0,
                            "chartPreviousClose": 110.0,
                            "currentTradingPeriod": {
                                "pre": {"start": pre_ts - 3600, "end": pre_ts + 5400},
                                "regular": {"start": int(t_mon_close.timestamp()) - 23400, "end": int(t_mon_close.timestamp())},
                                "post": {"start": int(t_mon_close.timestamp()), "end": int(t_mon_close.timestamp()) + 14400},
                            },
                        },
                        "timestamp": [pre_ts],
                        "indicators": {"quote": [{"close": [112.0], "high": [112.0], "low": [111.0]}]},
                    }]
                }
            })
        })
        # Finnhub /quote still dated Monday: price=110 (Mon close), pc=100 (Fri close — 2 days old!)
        stale_fh = _tick("AAPL", "110.00", t_mon_close, prev_close="100.00")
        out = prov._apply_yahoo_extended("AAPL", stale_fh, session="PRE")
        assert out.prev_close == D("110.00")
        assert out.change == D("2.0")
    finally:
        prov.close()


# ------------------------------------------------------------------ H6
def test_h6_yahoo_1m_404_returns_empty_and_429_sets_cooldown():
    t0 = T_REG - timedelta(minutes=15)
    prov = FinnhubProvider("k1", now_fn=lambda: T_REG, clock_fn=lambda: 100.0)
    try:
        prov._uses_real_http = True
        prov._yahoo_s = _FakeYahoo({
            "DELISTED": _FakeResp(404, {"chart": {"error": {"code": "Not Found"}}}),
            "LIMIT": _FakeResp(429, {"chart": {"error": {"code": "Too Many Requests"}}}),
        })
        assert prov.fetch_intraday_bars(["DELISTED"], t0, T_REG) == {}
        assert prov.get_last_intraday_failed_symbols() == []

        with pytest.raises(NetworkFailure):
            prov.fetch_intraday_bars(["LIMIT"], t0, T_REG)
        assert prov._yahoo_429_until >= 160.0
        # Subsequent call during cooldown fails fast without extra HTTP request
        calls_before = len(prov._yahoo_s.calls)
        with pytest.raises(NetworkFailure):
            prov.fetch_intraday_bars(["DELISTED"], t0, T_REG)
        assert len(prov._yahoo_s.calls) == calls_before
    finally:
        prov.close()


# ------------------------------------------------------------------ H7
def test_h7_send_test_alert_does_not_wipe_real_unacked_alerts(tmp_path):
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [Alert("a1", "greater_than", value=D("100"), trigger="once")])
    ctrl, _st, notifier, backends, _t, _clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG)
    ctrl.on_ticks([_tick("AAPL", "105", T_REG)], T_REG)
    assert ctrl.unacked_summary()["total"] == 1
    assert len(notifier._latest["live_event_ids"]) == 1

    ctrl.send_test_alert(T_REG)
    assert notifier._test_preview is not None
    # Acking the test popup closes preview WITHOUT deleting the real alert!
    assert notifier.acknowledge_latest() is True
    assert notifier._test_preview is None
    assert ctrl.unacked_summary()["total"] == 1


# ------------------------------------------------------------------ H8
def test_h8_offline_summary_preserves_unacked_medium_and_feed_stale():
    cfg = Config()
    backends = _RecBackends()
    timers = _FakeTimers()
    n = Notifier(cfg, backends, timers, lambda: T_REG)
    ev_med = AlertEvent("AAPL", "a1", "crossing_up", "HOLD", "MEDIUM", D("150"), T_REG, "finnhub", event_id="m1")
    ev_sys = AlertEvent("FEED", "feed-stale", "feed_stale", "RISK", "MEDIUM", D(0), T_REG, "finnhub", event_id="s1")
    ev_off = AlertEvent("OFFLINE", "offline-summary", "offline_summary", "RISK", "LOW", D(0), T_REG, "yahoo_1m", event_id="o1")

    n.notify(Notification([ev_med, ev_sys]), now=T_REG)
    beep_h = n._beep_h
    assert beep_h is not None
    n.notify(Notification([ev_off]), now=T_REG)

    assert n._latest["live_event_ids"] == ["m1"]
    assert n._latest["has_system_events"] is True
    assert n._latest["priority"] == "MEDIUM"
    assert n._latest["count"] == 3
    assert n._latest["is_offline_summary"] is True
    assert n._beep_h == beep_h  # active MEDIUM beep was NOT killed


# ------------------------------------------------------------------ H9
def test_h9_keyless_housekeeping_does_not_arm_stale_alarm(tmp_path):
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    ctrl, _st, _n, _b, _t, clock, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG, polling_enabled=False)
    ctrl.housekeeping(T_REG)
    clock.now = T_REG + timedelta(minutes=5)
    ctrl.housekeeping(clock.now)
    assert ctrl.feed.regular_since is None
    assert ctrl.feed.stale is False
    # Transitioning keyless -> keyed resets clock cleanly
    ctrl.polling_enabled = True
    ctrl.feed.reset_clock(clock.now)
    ctrl.housekeeping(clock.now)
    assert ctrl.feed.stale is False


# ------------------------------------------------------------------ H10
def test_h10_demo_mode_update_config_keeps_poll_rate_and_num_keys(tmp_path):
    s = StockConfig("AAPL", "HOLD", "Apple", False, None, [])
    cfg = Config(poll_seconds=15, num_keys=4, adaptive_polling=False)
    ctrl, _st, _n, _b, _t, _clk, _p, _c = _make_ctrl(tmp_path, [s], now=T_REG, cfg=cfg)
    ctrl.is_demo = True
    ctrl.env_keys = []
    new_cfg = ctrl.update_config(sound=False)
    assert new_cfg.poll_seconds == 15
    assert new_cfg.num_keys == 4
    explicit_cfg = ctrl.update_config(poll_seconds=15)
    assert explicit_cfg.poll_seconds == 15


# ------------------------------------------------------------------ H11
def test_h11_calendar_http_200_error_preserves_cache(tmp_path):
    cache_path = tmp_path / "calendar_cache.json"
    svc = CalendarFeedService(cache_path, get_api_key=lambda: "k1")
    seeded = CalendarSnapshot(
        earnings=[EarningsItem(symbol="AAPL", report_date="2026-10-15", hour="amc", eps_estimate=1.5)],
        earnings_fetched_at=(T_REG - timedelta(hours=1)).isoformat(),
    )
    svc._snapshot = seeded
    svc._fetcher = lambda url, params=None, headers=None, timeout=None: _FakeResp(200, {"error": "API limit reached"})
    snap = svc.refresh(T_REG.date(), force=True, allow_network=True)
    assert len(snap.earnings) == 1
    assert "error" in snap.earnings_error.lower() or "API limit" in snap.earnings_error


# ------------------------------------------------------------------ H12
def test_h12_single_key_429_respects_quarantine_in_scheduler():
    import queue

    class _Sess429:
        headers = {}
        def get(self, url, params=None, headers=None, timeout=None):
            return _FakeResp(429, {})
        def close(self):
            pass

    prov = FinnhubProvider(["k1"], session=_Sess429(), now_fn=lambda: T_REG, sleep_fn=lambda _s: None, clock_fn=lambda: 100.0)
    q = queue.Queue()
    sc = Scheduler(prov, lambda: ["AAPL"], q, Config(poll_seconds=60), now_fn=lambda: T_REG, jitter_fn=lambda: 0.0, epoch_fn=lambda: 100.0)
    sc.provider_session = Session.REGULAR
    delay = sc.poll_once()
    assert delay >= 60.0


# ------------------------------------------------------------------ H25
def test_h25_inner_gitignore_protects_secrets_and_watchlist():
    repo_root = Path(__file__).resolve().parent.parent
    for name in (".env", "config.json", "watchlist.json", "watchlist.last_good.json", "alerts_archive/2026-01.jsonl", "calendar_cache.json"):
        r = subprocess.run(["git", "check-ignore", name], cwd=str(repo_root), capture_output=True)
        assert r.returncode == 0, f"{name} is NOT ignored by stock_alert_widget/.gitignore"


# ------------------------------------------------------------------ H26
def test_h26_zero_length_post_period_does_not_close_after_hours():
    from market_clock import resolve_session
    cal = MarketCalendar()
    reg_s = int(datetime(2026, 10, 13, 13, 30, tzinfo=timezone.utc).timestamp())
    reg_e = int(datetime(2026, 10, 13, 20, 0, tzinfo=timezone.utc).timestamp())
    assert resolve_session(cal, T_AFT, trading_periods={"regular_start": reg_s, "regular_end": reg_e, "post_end": reg_e}) == Session.AFTER

    # Provider preserves valid post_end when another symbol reports post_end == reg_e
    prov = FinnhubProvider("k1", now_fn=lambda: T_AFT)
    try:
        valid_post_e = reg_e + 14400
        prov._uses_real_http = True
        prov._yahoo_s = _FakeYahoo({
            "EXT": _FakeResp(200, {
                "chart": {"result": [{"meta": {"exchangeTimezoneName": "America/New_York", "currentTradingPeriod": {"regular": {"start": reg_s, "end": reg_e}, "post": {"start": reg_e, "end": valid_post_e}}}, "timestamp": [], "indicators": {"quote": [{}]}}]}
            }),
            "NOEXT": _FakeResp(200, {
                "chart": {"result": [{"meta": {"exchangeTimezoneName": "America/New_York", "currentTradingPeriod": {"regular": {"start": reg_s, "end": reg_e}, "post": {"start": reg_e, "end": reg_e}}}, "timestamp": [], "indicators": {"quote": [{}]}}]}
            }),
        })
        prov._fetch_yahoo_extended("EXT", session="AFTER")
        assert prov.trading_periods["post_end"] == valid_post_e
        prov._fetch_yahoo_extended("NOEXT", session="AFTER")
        assert prov.trading_periods["post_end"] == valid_post_e
    finally:
        prov.close()


# ------------------------------------------------------------------ H13, H14, H15, H16 (UI)
@pytest.mark.skipif(not os.environ.get("DISPLAY") and os.name != "nt", reason="no display")
def test_h13_h14_h15_h16_widget_view_wave1(tmp_path, monkeypatch):
    from ui.widget import TRANSPARENT_HIT_BG, TRANSPARENT_KEY, WidgetView

    class _FakeLayer:
        def __init__(self, work_area=(0, 0, 1280, 680)):
            self.work_area = work_area
            self.interactive_calls: list[bool] = []
            self.fits: list[tuple[int, int]] = []
            self.hidden = False
            self.interactive = False
            self.look = {}

        def fit(self, w, h):
            self.fits.append((w, h))

        def set_interactive(self, on):
            self.interactive = bool(on)
            self.interactive_calls.append(bool(on))

        def set_hidden(self, on):
            self.hidden = bool(on)

        def set_alpha(self, _a):
            pass

        def set_click_through(self, _on):
            pass

        def apply_look(self, _lk):
            pass

        def target_work_area(self):
            return self.work_area

        def monitor_work_area(self):
            return self.work_area

        def work_area_for(self, *_a):
            return self.work_area

    stocks = [StockConfig(f"S{i}", "HOLD", f"Stock {i}", False, None, [Alert(f"a{i}", "greater_than", value=D("999"))]) for i in range(6)]
    ctrl, _st, _n, _b, _t, clock, _p, _c = _make_ctrl(tmp_path, stocks, now=T_REG, polling_enabled=False)
    root = tk.Tk()
    root.withdraw()
    try:
        layer = _FakeLayer(work_area=(0, 0, 1280, 345))
        look = {
            "anchor": "top-right", "margin_x": 16, "margin_y": 16,
            "pos_x": None, "pos_y": None, "monitor": None, "click_through": False,
            "font": "Segoe UI", "size": 11, "text_color": "#FFFFFF", "shadow_color": "#000000",
            "shadow_offset": 0, "background_mode": "transparent", "panel_color": "#0E1015",
            "opacity": 0.92, "padding": 12,
        }
        view = WidgetView(root, ctrl, layer, look, now_fn=clock)

        # H13: Onboarding deferred during Move Mode; exiting Move Mode does not wedge
        view.enter_move_mode()
        view.open_api_key_onboarding()
        assert view._pending_onboarding is True
        assert view._onboarding_dlg is None
        view.exit_move_mode()
        assert view.moving is False
        assert view._onboarding_dlg is None or view.layer.interactive is True
        if view._onboarding_dlg is not None:
            view._pop_view("onboarding")

        # H14: Clickable transparent mode paints non-colorkey hit backing on cards & dock pills
        view.render()
        fills = [view.canvas.itemcget(i, "fill") for i in view.canvas.find_withtag("bento_card")]
        assert fills and all(f and f != TRANSPARENT_KEY for f in fills)
        dock_fills = [view.canvas.itemcget(i, "fill") for i in view.canvas.find_withtag("bento_dock")]
        assert dock_fills and all(f == TRANSPARENT_HIT_BG for f in dock_fills)

        # H16: Very long wrapped warning must NOT push dock_y2 past max_h
        ctrl.warnings = ["W " + "very_long_warning_segment " * 20]
        view.render()
        dock_bb = view.canvas.bbox("bento_dock")
        max_h = 345 - 24
        assert dock_bb is not None
        assert dock_bb[3] <= max_h

        # H15: open_stock_editor confirms BEFORE draining stacked subviews
        ctrl.warnings = []
        view.enter_edit()
        view.panel.toggle("S0")
        view.panel.editor.v_nick.set("Dirty S0")
        view.panel.btn_settings.invoke()
        root.update_idletasks()
        assert len(view._view_stack) >= 2
        prompts = []
        monkeypatch.setattr("ui.widget.messagebox.askyesno", lambda *_a, **_kw: (prompts.append(1) or False))
        view.open_stock_editor("S1")
        assert len(prompts) == 1
        assert any(e["kind"] == "settings" for e in view._view_stack)  # NOT drained!

        # H15: open_new_alert_for_stock prompts ONCE (not twice)
        prompts.clear()
        monkeypatch.setattr("ui.widget.messagebox.askyesno", lambda *_a, **_kw: (prompts.append(1) or True))
        view.open_new_alert_for_stock("S2")
        assert len(prompts) == 1
        view.cleanup()
    finally:
        root.destroy()


# ------------------------------------------------------------------ Part A Regressions
def test_c2_partial_catchup_sibling_live_tick_does_not_block_next_wake_catchup(tmp_path):
    """Part A (C2): when AAPL fails partial catch-up while MSFT succeeded, live ticks
    for MSFT must NOT pin MSFT in _first_post_wake_live_ts and drop future wake bars."""
    t_wake1 = T_REG
    t_since1 = t_wake1 - timedelta(minutes=30)
    t_wake2 = t_wake1 + timedelta(hours=2)
    t_bar_msft_2 = t_wake2 - timedelta(minutes=15)

    s_aapl = StockConfig("AAPL", "HOLD", "Apple", False, None, [Alert("a1", "greater_than", value=D("200"), trigger="once")])
    s_msft = StockConfig("MSFT", "HOLD", "Microsoft", False, None, [Alert("m1", "greater_than", value=D("400"), trigger="once")])
    ctrl, _st, _n, _b, _t, clock, prov, calls = _make_ctrl(tmp_path, [s_aapl, s_msft], now=t_wake1)
    # Seed initial prices below alert thresholds
    ctrl.on_ticks([_tick("AAPL", "190", t_since1), _tick("MSFT", "390", t_since1)], t_since1)

    # First catch-up: AAPL fails, MSFT succeeds with no crossing bars
    prov.failed_syms = ["AAPL"]
    prov.bars_by_sym = {}
    assert ctrl.start_offline_catchup(t_wake1, since=t_since1) is True
    _flush_one(calls)
    assert set(ctrl._pending_catchup_symbols.keys()) == {"AAPL"}

    # Live ticks arrive for BOTH AAPL and MSFT during AAPL retry backoff (15s)
    t_live = t_wake1 + timedelta(seconds=5)
    clock.now = t_live
    ctrl.on_ticks([_tick("AAPL", "192", t_live), _tick("MSFT", "392", t_live)], t_live)
    assert "MSFT" not in ctrl._first_post_wake_live_ts

    # AAPL retry succeeds after backoff; all catch-up state maps must clear completely
    prov.failed_syms = []
    t_retry = t_wake1 + timedelta(seconds=20)
    clock.now = t_retry
    assert ctrl.start_offline_catchup(t_retry) is True
    _flush_one(calls)
    assert not ctrl._pending_catchup_symbols
    assert not ctrl._first_post_wake_live_ts
    assert not ctrl._catchup_eligible_alerts

    # Second sleep/wake cycle 2 hours later: MSFT's offline bar MUST be evaluated and fire!
    clock.now = t_wake2
    prov.bars_by_sym = {
        "MSFT": [_bar(t_bar_msft_2, "395", "410", "395", "405", sym="MSFT")],
    }
    assert ctrl.start_offline_catchup(t_wake2, since=t_wake2 - timedelta(minutes=30)) is True
    _flush_one(calls)
    assert ctrl.engine.alert_state("MSFT", "m1")["state"] == "DONE"


def test_h7_test_preview_superseded_or_autoclosed_and_stops_test_beep_over_medium(tmp_path):
    """Part A (H7): auto-closing or superseding _test_preview lets first ack clear a real HIGH alert,
    and acking a test preview over an unacked real MEDIUM alert stops the test beep."""
    cfg = Config(sound=True, toast=True)
    backends = _RecBackends()
    timers = _FakeTimers()
    n = Notifier(cfg, backends, timers, lambda: T_REG)

    ev_test = AlertEvent("TEST", "test-preview", "test_alert", "HOLD", "HIGH", D("100"), T_REG, "test", event_id="tp1")
    ev_high = AlertEvent("AAPL", "h1", "crossing_up", "HOLD", "HIGH", D("150"), T_REG, "finnhub", event_id="rh1")
    ev_med = AlertEvent("MSFT", "m1", "crossing_up", "HOLD", "MEDIUM", D("400"), T_REG, "finnhub", event_id="rm1")

    # (a1) Real HIGH arrives while test preview is active -> supersedes test preview
    n.notify_test_preview(Notification([ev_test]), now=T_REG)
    assert n._test_preview is not None
    n.notify(Notification([ev_high]), now=T_REG)
    assert n._test_preview is None
    assert n.acknowledge_latest() is True
    assert n._latest["acked"] is True

    # (a2) Test preview auto-closes via _end_popup -> clears preview and notifies listeners
    listener_calls = []
    n.add_listener(lambda: listener_calls.append(1))
    n.notify_test_preview(Notification([ev_test]), now=T_REG)
    assert n._test_preview is not None
    listener_calls.clear()
    n._end_popup()
    assert n._test_preview is None
    assert n.active_alert_entry() is None
    assert listener_calls

    # (b) Test preview started over an unacked real MEDIUM alert -> ack stops test beep only
    n.notify(Notification([ev_med]), now=T_REG)
    # Simulate MEDIUM sound already finished
    n._stop_beep()
    assert n._beep_h is None
    n.notify_test_preview(Notification([ev_test]), now=T_REG)
    assert n._test_preview["started_beep"] is True
    assert n._beep_h is not None
    assert n.acknowledge_latest() is True
    assert n._beep_h is None
    assert n._beep_stop_h is None
    assert n._latest["acked"] is False  # real MEDIUM alert untouched
