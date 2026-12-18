"""Regression tests for Wave 1 (P0) fixes: C1-C4, H1-H8, M1-M8, M13."""
from __future__ import annotations

import json
import logging
import queue
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dc

import pytest

from app_core import AppController
from config import Config, save_config
from engine import AlertEngine, Notification
from market_clock import ET, MarketCalendar, Session, resolve_session
from models import (
    ARMED,
    DISARMED,
    CustomNotification,
    OHLCBar,
    PriceTick,
    StockConfig,
    Watchlist,
)
from notifier import Notifier, NullBackends
from positions import pct_distance, price_from_pct, resolve_pct_base
from providers.base import NetworkFailure, ProviderError, RateLimited
from providers.finnhub import FinnhubProvider
from providers.finnhub_ws import FinnhubWebSocketStream
from providers.mock import MockProvider
from scheduler import CLOSED_POLL_S, Scheduler
from store import (
    PrivacyLogFilter,
    Store,
    atomic_write_json,
    redact,
    register_keys_for_redaction,
)
from conftest import T0, al, tick, watch


class _FakeTimers:
    def __init__(self):
        self._next_id = 1
        self._jobs: dict[int, tuple[int, object]] = {}

    def schedule(self, ms: int, fn):
        hid = self._next_id
        self._next_id += 1
        self._jobs[hid] = (ms, fn)
        return hid

    def cancel(self, handle):
        if handle is not None:
            self._jobs.pop(handle, None)


class _Rec(NullBackends):
    def __init__(self):
        self.toasts = []
        self.beeps = []
        self.popups = []
        self.flashes = []
        self.popup_closed = 0

    def toast(self, text: str, stay: bool, silent: bool):
        self.toasts.append((text, stay, silent))

    def beep(self, kind: str):
        self.beeps.append(kind)

    def popup_show(self, text: str, priority: str, seconds: int, on_ack):
        self.popups.append((text, priority, seconds, on_ack))

    def popup_close(self):
        self.popup_closed += 1

    def flash(self, symbol: str, ms: int):
        self.flashes.append((symbol, ms))


# --------------------------------------------------------------------------- C1
def test_c1_scope_isolated_prev_price_and_extended_hours_off():
    # Case 1: extended_hours=True, regular-scoped crossing_up must survive a PRE spike above target
    eng = AlertEngine(Config(extended_hours=True))
    stock = StockConfig("AAPL", "WATCH", alerts=[
        al("cu_reg", "crossing_up", "100", trigger="once", session_scope="regular"),
        al("mov_reg", "moving_up", "5", window_min=30, trigger="once", session_scope="regular"),
    ])
    t1 = datetime(2026, 10, 14, 15, 55, tzinfo=ET).astimezone(timezone.utc)
    t2 = datetime(2026, 10, 15, 8, 30, tzinfo=ET).astimezone(timezone.utc)
    t3 = datetime(2026, 10, 15, 9, 31, tzinfo=ET).astimezone(timezone.utc)

    assert eng.process_tick(stock, tick("98", "AAPL", t1), t1, Session.REGULAR) == []
    # PRE spike to 104 must NOT move regular's prev_price or contaminate mov_reg history
    assert eng.process_tick(stock, tick("104", "AAPL", t2), t2, Session.PRE) == []
    assert eng.process_tick(stock, tick("97", "AAPL", t2 + timedelta(minutes=1)), t2 + timedelta(minutes=1), Session.PRE) == []
    # Regular open at 102 crosses up from previous RH 98 -> 102 (only +4 from 98, not +5 from PRE 97!)
    evs = eng.process_tick(stock, tick("102", "AAPL", t3), t3, Session.REGULAR)
    assert [e.alert_id for e in evs] == ["cu_reg"]

    # Case 2: extended_hours=False, session_scope="all" must ignore PH/AH prices cleanly
    eng2 = AlertEngine(Config(extended_hours=False))
    stock2 = StockConfig("AAPL", "WATCH", alerts=[al("cu_all", "crossing_up", "100", trigger="once", session_scope="all")])
    assert eng2.process_tick(stock2, tick("98", "AAPL", t1), t1, Session.REGULAR) == []
    assert eng2.process_tick(stock2, tick("105", "AAPL", t2), t2, Session.PRE) == []
    evs2 = eng2.process_tick(stock2, tick("102", "AAPL", t3), t3, Session.REGULAR)
    assert [e.alert_id for e in evs2] == ["cu_all"]


# --------------------------------------------------------------------------- C2 & M8
def test_c2_m8_pre_rejects_prior_day_stale_bars_and_uses_half_open_and_tz_guard():
    now_clock = [datetime(2026, 10, 15, 11, 0, tzinfo=timezone.utc)]  # 07:00 ET
    mono = [100.0]

    pre_s = int(datetime(2026, 10, 15, 4, 0, tzinfo=ET).timestamp())
    pre_e = int(datetime(2026, 10, 15, 9, 30, tzinfo=ET).timestamp())
    reg_s = pre_e
    reg_e = int(datetime(2026, 10, 15, 16, 0, tzinfo=ET).timestamp())
    prev_pre_ts = int(datetime(2026, 10, 14, 8, 0, tzinfo=ET).timestamp())

    payloads: list[tuple[int, dict]] = []

    class _Resp:
        def __init__(self, code, data):
            self.status_code = code
            self.text = json.dumps(data)

    class _Yahoo:
        def get(self, url, params=None, timeout=3.0):
            return _Resp(payloads[0][0], payloads[0][1])

    fp = FinnhubProvider("k1", now_fn=lambda: now_clock[0], clock_fn=lambda: mono[0])
    try:
        fp._uses_real_http = True
        fp._yahoo_s = _Yahoo()
        fp._default_yahoo_s = None
        fp._default_yahoo_get = None

        # 1. During PRE, stale prior-day preMarketTime outside [pre_s, pre_e) and has_reg_bars must NOT leak
        payloads.append((200, {
            "chart": {"result": [{
                "meta": {
                    "exchangeTimezoneName": "Europe/London",  # non-US tz must not clobber trading_periods
                    "preMarketPrice": 199.0,
                    "preMarketTime": prev_pre_ts,
                    "regularMarketPrice": 200.0,
                    "regularMarketTime": reg_s - 60,
                    "currentTradingPeriod": {
                        "pre": {"start": pre_s, "end": pre_e},
                        "regular": {"start": reg_s, "end": reg_e},
                    },
                },
                "timestamp": [reg_s + 60],
                "indicators": {"quote": [{"close": [200.0], "high": [201.0], "low": [199.0]}]},
            }]}
        }))
        fp.current_session = "PRE"
        t = fp._apply_yahoo_extended("VOD.L", tick("200", "VOD.L", now_clock[0], "195"))
        assert t.pre_price is None
        assert fp.trading_periods is None

        # 2. Cached stale_ext must NOT survive across ET midnight or past 300s cap, and 429 triggers global cooldown
        fp._ext_session_cache[("AAPL", "PRE")] = (
            100.0,
            "2026-10-14",
            {"pre_price": Dc("188"), "pre_ts": prev_pre_ts, "reg_price": None, "reg_ts": None,
             "ah_price": None, "ah_ts": None, "pre_low": None, "pre_high": None,
             "reg_low": None, "reg_high": None, "prev_close": None, "company_name": None},
        )
        payloads[0] = (429, {})
        mono[0] = 200.0
        assert fp._get_yahoo_extended("AAPL", session="PRE") is None
        assert fp._yahoo_429_until == 260.0
        called = [0]

        def _count_get(*a, **kw):
            called[0] += 1
            return _Resp(200, {})

        fp._yahoo_s.get = _count_get
        assert fp._get_yahoo_extended("NVDA", session="PRE") is None
        assert called[0] == 0
    finally:
        fp.close()


# --------------------------------------------------------------------------- C3
def test_c3_hot_swap_keys_generation_safety_and_callback_order(tmp_path):
    # 1. In-flight failure captured with old gen/key must not quarantine new healthy key or raise IndexError
    fp = FinnhubProvider(["old1", "old2"])
    try:
        idx, key, gen = fp._acquire_slot_entry(set())
        assert fp.set_keys(["brand_new"]) == 1
        err = fp._on_rejected(idx, 401, key=key, gen=gen)
        assert isinstance(err, ProviderError)
        st = fp.pool_status()
        assert len(st) == 1 and st[0]["state"] == "ok" and st[0]["calls"] == 0
        assert fp.pop_invalid_key_events() == []
    finally:
        fp.close()

    # 2. update_config invokes on_keys_updated BEFORE on_config_changed
    store = Store(tmp_path)
    cfg = Config(api_keys=["k1"])
    save_config(tmp_path / "config.json", cfg)
    store.save_watchlist(Watchlist(), cfg)
    ctrl = AppController(cfg, store, MockProvider({}), Notifier(cfg, NullBackends(), _FakeTimers(), lambda: T0), now_fn=lambda: T0)
    order = []
    ctrl.on_keys_updated = lambda keys: order.append(("keys", list(keys)))
    ctrl.on_config_changed = lambda _c: order.append(("cfg", list(_c.api_keys)))
    ctrl.update_config(api_keys=["k1", "k2"])
    assert order == [("keys", ["k1", "k2"]), ("cfg", ["k1", "k2"])]


# --------------------------------------------------------------------------- C4
def test_c4_seed_strips_closed_and_older_rest_does_not_regress_ws_price(tmp_path):
    store = Store(tmp_path)
    cfg = Config()
    stock = StockConfig("AAPL", "WATCH", alerts=[al("cd", "crossing_down", "101", trigger="once", session_scope="regular")])
    store.save_watchlist(Watchlist(symbols=[stock]), cfg)
    t_reg = datetime(2026, 10, 14, 14, 0, tzinfo=timezone.utc)
    clock = [t_reg]
    ctrl = AppController(cfg, store, MockProvider({}), Notifier(cfg, NullBackends(), _FakeTimers(), lambda: clock[0]), now_fn=lambda: clock[0])

    # Prior-day CLOSED tick must strip stale prev_close/PH/AH/day range in seed_tick_for()
    ctrl.on_ticks([
        PriceTick("AAPL", Dc("99"), Dc("95"), Dc("4"), Dc("4.2"), Dc("100"), Dc("96"),
                  t_reg - timedelta(days=1), t_reg - timedelta(days=1), "finnhub",
                  pre_price=Dc("97"), reg_price=Dc("99"), ah_price=Dc("98"), session_kind="CLOSED")
    ], t_reg - timedelta(days=1))
    seed = ctrl.seed_tick_for("AAPL")
    assert seed is not None and seed.prev_close is None and seed.pre_price is None and seed.ah_price is None and seed.day_high is None

    # Newer WS tick ($102 at t_reg+10s) followed by older REST tick ($100 at t_reg) must NOT regress price or trigger crossing_down
    ws_t = PriceTick("AAPL", Dc("102"), None, None, None, Dc("102"), Dc("101"), t_reg + timedelta(seconds=10), t_reg + timedelta(seconds=10), "finnhub_ws", reg_price=Dc("102"), session_kind="REGULAR")
    ctrl.on_ticks([ws_t], t_reg + timedelta(seconds=10))
    rest_t = PriceTick("AAPL", Dc("100"), Dc("99"), Dc("1"), Dc("1"), Dc("101"), Dc("98"), t_reg, t_reg + timedelta(seconds=11), "finnhub", reg_price=Dc("100"), session_kind="REGULAR", company_name="Apple Inc.")
    ctrl.on_ticks([rest_t], t_reg + timedelta(seconds=11))
    assert ctrl.rows["AAPL"].tick.price == Dc("102")
    assert ctrl.rows["AAPL"].tick.prev_close == Dc("99")
    assert ctrl.rows["AAPL"].company_name == "Apple Inc."
    assert ctrl.engine.alert_state("AAPL", "cd")["state"] == ARMED


# --------------------------------------------------------------------------- H1
def test_h1_early_close_holiday_is_open_and_after_post_end_is_closed():
    cal = MarketCalendar()
    t_open = datetime(2026, 12, 24, 10, 0, tzinfo=ET).astimezone(timezone.utc)
    st_eve = {"isOpen": True, "holiday": "Christmas Eve", "session": "regular"}
    assert resolve_session(cal, t_open, provider_status=st_eve, provider_status_at=t_open) == Session.REGULAR

    # Early close post_end (e.g., 17:00 ET) must close AFTER at 17:30 ET
    bf_d = datetime(2026, 11, 27, 9, 30, tzinfo=ET)
    reg_s = int(bf_d.timestamp())
    reg_e = int(bf_d.replace(hour=13, minute=0).timestamp())
    post_e = int(bf_d.replace(hour=17, minute=0).timestamp())
    t_1730 = bf_d.replace(hour=17, minute=30).astimezone(timezone.utc)
    assert resolve_session(cal, t_1730, trading_periods={"regular_start": reg_s, "regular_end": reg_e, "post_end": post_e}) == Session.CLOSED


# --------------------------------------------------------------------------- H2 & M5
def test_h2_m5_offline_readtimeout_multi5xx_yahoo_and_all401_throttle(monkeypatch):
    # 1. ReadTimeout probes internet: transitions online -> offline, sets _offline=True and server_timeout=False (M5)
    class ReadTimeout(Exception):
        pass

    online_calls = []

    def _probe_online_then_offline():
        online_calls.append(True)
        # fetch_quotes() + _request_with_key() check online first; _classify_network_failure() sees offline
        return len(online_calls) <= 2

    fp = FinnhubProvider("k1", sleep_fn=lambda _s: None, internet_check_fn=_probe_online_then_offline)
    s_get_called = []
    try:
        def _raise_read_timeout(*a, **kw):
            s_get_called.append(True)
            raise ReadTimeout("read timed out")

        monkeypatch.setattr(fp._s, "get", _raise_read_timeout)
        with pytest.raises(NetworkFailure) as ei:
            fp.fetch_quotes(["AAPL"])
        assert s_get_called == [True]
        assert len(online_calls) >= 2
        assert getattr(ei.value, "server_timeout", False) is False
        assert fp.is_offline is True
    finally:
        fp.close()

    # 2. Multi-key 5xx backs off in Scheduler (H2)
    class _Srv503:
        key_count = 2
        usable_key_count = lambda self: 2
        server_down = True

        def fetch_quotes(self, syms, session=None):
            raise RateLimited("HTTP 503")

    q = queue.Queue()
    sched = Scheduler(_Srv503(), lambda: ["AAPL"], q, Config(poll_seconds=60, num_keys=2, adaptive_polling=False),
                      now_fn=lambda: T0, jitter_fn=lambda: 0.0, epoch_fn=lambda: 1000.0)
    sched.provider_session = Session.REGULAR
    delays = [sched.poll_once() for _ in range(6)]
    assert delays[0] == 20.0
    assert delays[-1] == 64.0

    # 3. Single-key CLOSED 429 doesn't spin every 2s (uses nominal closed interval)
    class _RlClosed:
        key_count = 1
        server_down = False

        def fetch_quotes(self, syms, session=None):
            raise RateLimited("HTTP 429 on key #1")

    sched2 = Scheduler(_RlClosed(), lambda: ["AAPL"], queue.Queue(), Config(),
                       now_fn=lambda: datetime(2026, 10, 17, 12, 0, tzinfo=ET).astimezone(timezone.utc),
                       jitter_fn=lambda: 0.0, epoch_fn=lambda: 1000.0)
    assert sched2.poll_once() >= float(CLOSED_POLL_S)

    # 4. Multi-key all-401 throttles >= 300s (H2)
    class _AuthAllBad:
        key_count = 2
        usable_key_count = lambda self: 0

        def fetch_quotes(self, syms, session=None):
            raise ProviderError("API key rejected (HTTP 401)")

    sched3 = Scheduler(_AuthAllBad(), lambda: ["AAPL"], queue.Queue(), Config(num_keys=2),
                       now_fn=lambda: T0, jitter_fn=lambda: 0.0, epoch_fn=lambda: 1000.0)
    sched3.provider_session = Session.REGULAR
    assert sched3.poll_once() >= 300.0


# --------------------------------------------------------------------------- H3 & M7
def test_h3_m7_failed_catchup_backs_off_preserves_queue_and_retries_failed_symbol(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    stock_a = StockConfig("AAPL", "WATCH", alerts=[al("cu_a", "crossing_up", "100", trigger="once", session_scope="all")])
    stock_b = StockConfig("MSFT", "WATCH", alerts=[al("cu_b", "crossing_up", "200", trigger="once", session_scope="all")])
    st.save_watchlist(Watchlist(symbols=[stock_a, stock_b]), cfg)
    t_old = T0 - timedelta(minutes=20)
    st.save_state({"version": 1, "symbols": {"AAPL": {"last_price": "98", "alerts": {}}, "MSFT": {"last_price": "195", "alerts": {}}},
                   "last_active_at": t_old.isoformat(), "unacked_alerts": []})

    calls = []
    pending_calls = []

    class _PartialProv:
        def fetch_intraday_bars(self, syms, since, until):
            calls.append(list(syms))
            if len(calls) == 1:
                raise NetworkFailure("transient outage")
            return {"AAPL": [OHLCBar("AAPL", T0 - timedelta(minutes=5), Dc("99"), Dc("102"), Dc("98"), Dc("101"), source="yahoo_1m")]}

        def get_last_intraday_failed_symbols(self):
            return ["MSFT"] if len(calls) == 2 else []

    clock = [T0]
    ctrl = AppController(
        cfg,
        st,
        _PartialProv(),
        Notifier(cfg, NullBackends(), _FakeTimers(), lambda: clock[0]),
        run_call=lambda work, cb: pending_calls.append((work, cb)),
        now_fn=lambda: clock[0],
    )

    # 1. Start catch-up, queue an earlier wake while in-flight, and simulate failure later at T0+45s
    ctrl.on_ticks([tick("101", "AAPL", T0)], T0)
    assert len(pending_calls) == 1
    earlier_wake = T0 - timedelta(minutes=40)
    ctrl.start_offline_catchup(T0 + timedelta(seconds=5), since=earlier_wake)
    work1, cb1 = pending_calls.pop(0)
    clock[0] = T0 + timedelta(seconds=45)
    try:
        work1()
    except Exception as exc:
        cb1(None, exc)

    assert len(calls) == 1
    assert ctrl._catchup_retry_after == clock[0] + timedelta(seconds=15)
    assert ctrl._pending_catchup_since == earlier_wake

    # Tick at +2s after failure must NOT retry during cooldown, yet updates display safely
    clock[0] = T0 + timedelta(seconds=47)
    ctrl.on_ticks([tick("101", "AAPL", clock[0])], clock[0])
    assert len(pending_calls) == 0

    # After cooldown (+16s): retries; finishes at wall-clock +5m, yet last_active_at stays at covered_until
    clock[0] = T0 + timedelta(seconds=62)
    t_req = clock[0]
    ctrl.on_ticks([tick("101", "AAPL", t_req)], t_req)
    assert len(pending_calls) == 1
    work2, cb2 = pending_calls.pop(0)
    clock[0] = t_req + timedelta(minutes=5)
    cb2(work2(), None)
    assert len(calls) == 2
    assert "AAPL" not in ctrl._pending_catchup_symbols
    assert "MSFT" in ctrl._pending_catchup_symbols
    # While MSFT is still pending, last_active_at must NOT advance past the failed gap
    assert ctrl.engine.state["last_active_at"] == t_old.isoformat(timespec="seconds")
    # Once cooldown passes and MSFT succeeds, last_active_at advances to the catch-up request timestamp
    clock[0] = t_req + timedelta(minutes=6)
    t_req2 = clock[0]
    ctrl.on_ticks([tick("101", "AAPL", t_req2)], t_req2)
    assert len(pending_calls) == 1
    work3, cb3 = pending_calls.pop(0)
    clock[0] = t_req2 + timedelta(minutes=2)
    cb3(work3(), None)
    assert not ctrl._pending_catchup_symbols
    assert ctrl.engine.state["last_active_at"] == t_req2.isoformat(timespec="seconds")


# --------------------------------------------------------------------------- H4
def test_h4_persisted_same_day_prev_close_used_in_live_pct_alert(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    stock = StockConfig("AAPL", "WATCH", alerts=[al("pct_up", "greater_than", "2", condition_mode="pct", pct_base="prev_close", trigger="once")])
    et_today = T0.astimezone(ET).strftime("%Y-%m-%d")
    st.save_watchlist(Watchlist(symbols=[stock]), cfg)
    st.save_state({"version": 1, "symbols": {"AAPL": {"last_price": "101", "prev_close": "100", "prev_close_date": et_today, "alerts": {}}}})
    ctrl = AppController(cfg, st, MockProvider({}), Notifier(cfg, NullBackends(), _FakeTimers(), lambda: T0), now_fn=lambda: T0)
    ctrl.on_ticks([tick("103", "AAPL", T0, prev_close=None)], T0)
    assert ctrl.unacked_summary()["live"] == 1


# --------------------------------------------------------------------------- H5
def test_h5_narrow_channel_rearm_can_rearm():
    eng = AlertEngine(Config(level_rearm_band_pct=Dc("0.5")))
    stock = watch([al("ch", "exiting_channel", lower="99.80", upper="100.21", trigger="rearm")])
    eng.process_tick(stock, tick("100.00", "TTWO", T0), T0, Session.REGULAR)
    evs = eng.process_tick(stock, tick("101.00", "TTWO", T0 + timedelta(seconds=10)), T0 + timedelta(seconds=10), Session.REGULAR)
    assert len(evs) == 1
    assert eng.alert_state("TTWO", "ch")["state"] == DISARMED
    eng.process_tick(stock, tick("100.00", "TTWO", T0 + timedelta(seconds=20)), T0 + timedelta(seconds=20), Session.REGULAR)
    assert eng.alert_state("TTWO", "ch")["state"] == ARMED


# --------------------------------------------------------------------------- H6
def test_h6_priority_preservation_session_toast_and_custom_offline_inbox_sync(tmp_path):
    rec = _Rec()
    timers = _FakeTimers()
    cfg = Config(sound=True, toast=False, pop_seconds=10)
    notifier = Notifier(cfg, rec, timers, lambda: T0)

    # 1. Session transition respects master toast=False
    assert notifier.notify_session_transition("Open", "Market open", chime=False, toast=True, now=T0) is False
    assert rec.toasts == []

    # 2. Unacked MEDIUM is NOT downgraded to LOW
    eng = AlertEngine(cfg)
    ev_med = eng._make_event(
        watch([al("m1", "greater_than", "100", prio="MEDIUM")]),
        al("m1", "greater_than", "100", prio="MEDIUM"),
        tick("105", "TTWO", T0, "100"), T0, Session.REGULAR, "100.00",
    )
    ev_low = eng._make_event(
        watch([al("l1", "greater_than", "50", prio="LOW")]),
        al("l1", "greater_than", "50", prio="LOW"),
        tick("55", "TTWO", T0, "50"), T0, Session.REGULAR, "50.00",
    )
    notifier.notify(Notification([ev_med]), T0)
    notifier.notify(Notification([ev_low]), T0 + timedelta(seconds=1))
    assert notifier._latest["priority"] == "MEDIUM"
    notifier.acknowledge_latest()

    # 3. Active HIGH alarm must NOT be stopped/overwritten by LOW alert
    ev_high = eng._make_event(
        watch([al("h1", "greater_than", "100", prio="HIGH")]),
        al("h1", "greater_than", "100", prio="HIGH"),
        tick("105", "TTWO", T0, "100"), T0, Session.REGULAR, "100.00",
    )
    notifier.notify(Notification([ev_high]), T0)
    assert notifier._beep_h is not None
    pop_count = len(rec.popups)
    notifier.notify(Notification([ev_low]), T0 + timedelta(seconds=2))
    assert notifier._beep_h is not None
    assert len(rec.popups) == pop_count
    assert "TTWO" in notifier._latest["text"] and notifier._latest["priority"] == "HIGH"

    # 4. Offline catch-up CUSTOM high-priority spec preserved & Inbox partial ack updates summary text
    st = Store(tmp_path)
    custom_spec = CustomNotification(popup=True, toast=True, sound_tone="alarm", sound_seconds=0, repeat_until_ack=True)
    a1 = al("o1", "greater_than", "100", prio="CUSTOM", custom_notification=custom_spec, session_scope="all")
    a2 = al("o2", "greater_than", "150", prio="MEDIUM", session_scope="all")
    st.save_watchlist(Watchlist(symbols=[StockConfig("NVDA", "WATCH", alerts=[a1, a2])]), cfg)
    st.save_state({"version": 1, "symbols": {"NVDA": {"last_price": "99", "alerts": {}}},
                   "last_active_at": (T0 - timedelta(minutes=15)).isoformat(), "unacked_alerts": []})
    n2 = Notifier(cfg, _Rec(), _FakeTimers(), lambda: T0)
    ctrl = AppController(cfg, st, MockProvider({}), n2, now_fn=lambda: T0)
    ctrl._apply_offline_catchup({"NVDA": [OHLCBar("NVDA", T0 - timedelta(minutes=5), Dc("99"), Dc("160"), Dc("98"), Dc("155"))]}, T0)
    assert n2._latest["priority"] == "HIGH"
    recs = ctrl.unacked_alerts("offline")
    assert len(recs) == 2
    high_rec = next(r for r in recs if r["alert_id"] == "o1")
    ctrl.acknowledge_alert(high_rec["event_id"])
    assert n2._latest["priority"] == "MEDIUM"
    assert "1 alert triggered while offline" in n2._latest["text"]


# --------------------------------------------------------------------------- H7
def test_h7_redaction_sell_total_quoted_and_fail_closed(monkeypatch):
    register_keys_for_redaction(["SECRET_K999"])
    txt = 'KEY=SECRET_K999 sell_total="1,234.56" buy_price=\'98.50\''
    out = redact(txt)
    assert "SECRET_K999" not in out and "1,234.56" not in out and "98.50" not in out

    # Fail-closed PrivacyLogFilter when redact throws
    flt = PrivacyLogFilter()
    rec = logging.LogRecord("saw.test", logging.ERROR, "x.py", 1, "raw SECRET_K999 msg", (), None)
    monkeypatch.setattr("store.redact", lambda _s: (_ for _ in ()).throw(RuntimeError("boom")))
    assert flt.filter(rec) is True
    assert rec.msg == "[REDACTION_FAILED]"


# --------------------------------------------------------------------------- H8
def test_h8_corrupt_last_good_does_not_wipe_valid_watchlist_and_null_state_safe(tmp_path):
    st = Store(tmp_path)
    cfg = Config()
    wl = Watchlist(symbols=[StockConfig("AAPL", "BUY", alerts=[])])
    st.save_watchlist(wl, cfg)

    # Corrupt backup with invalid UTF-8 byte -> load_watchlist MUST still return valid watchlist.json!
    st.last_good_path.write_bytes(b"\xff\xfeinvalid")
    loaded, warnings = st.load_watchlist(cfg)
    assert [s.symbol for s in loaded.symbols] == ["AAPL"]
    assert warnings == []

    # save_watchlist succeeds even if watchlist.json has non-UTF-8 bytes
    st.watchlist_path.write_bytes(b"\xff\xfecorrupt")
    st.save_watchlist(wl, cfg)
    assert st.load_watchlist(cfg)[0].symbols[0].symbol == "AAPL"

    # NaN rejected by atomic_write_json
    with pytest.raises(ValueError):
        atomic_write_json(tmp_path / "bad.json", {"x": float("nan")})

    # Null sub-dicts sanitized in load_state
    st.state_path.write_text('{"version": 1, "symbols": {"AAPL": null}, "mini_tracker": null, "unacked_alerts": null}', encoding="utf-8")
    loaded_st = st.load_state()
    assert loaded_st["symbols"]["AAPL"] == {}
    assert "mini_tracker" not in loaded_st
    assert loaded_st["unacked_alerts"] == []

    # Torn UTF-8 line in alerts_log.jsonl skipped gracefully
    st.alert_log_path.write_bytes(b'{"time":"2026-10-14T14:00:00+00:00","symbol":"AAPL"}\n\xffbad\n')
    assert len(st.read_alert_log()) == 1


# --------------------------------------------------------------------------- M1 & M2
def test_m1_m2_ws_subscribe_only_commits_on_send_and_clears_buffers_on_close():
    q = queue.Queue()
    rh = [True]
    ws = FinnhubWebSocketStream(lambda: ["k1"], lambda: ["AAPL", "NVDA"], lambda _s: None, lambda: rh[0], q)

    class _FailSecondWS:
        def __init__(self):
            self.sent = []

        def send(self, raw):
            if "NVDA" in raw:
                raise OSError("send failed")
            self.sent.append(raw)

        def close(self):
            pass

    ws._ws = _FailSecondWS()
    ws._connected = True
    ws.sync_symbols()
    assert ws._subscribed == {"AAPL"}

    # Closing during stop/off-hours clears pending & last_prices
    ws._pending["AAPL"] = {"price": Dc("100")}
    ws._last_prices["AAPL"] = Dc("100")
    ws.set_enabled(False)
    assert ws._pending == {} and ws._last_prices == {}

    # _run_manager skips run_forever if stop event set before run_forever
    called = [0]

    ws_holder = []

    def _ws_factory(url, **kw):
        ws_holder[0]._stop_evt.set()
        class _W:
            def run_forever(self, **k):
                called[0] += 1
            def close(self):
                pass
        return _W()

    ws2 = FinnhubWebSocketStream(lambda: ["k1"], lambda: ["AAPL"], lambda _s: None, lambda: True, q, ws_factory=_ws_factory)
    ws_holder.append(ws2)
    ws2._run_manager()
    assert called[0] == 0


# --------------------------------------------------------------------------- M3 & M4
def test_m3_m4_offline_wick_clamped_midpoint_moving_skip_and_nonfinite_decimals_ignored():
    eng = AlertEngine(Config())
    cal = MarketCalendar()
    stock = watch([
        al("high_gt", "greater_than", "130", trigger="once"),
        al("ent", "entering_channel", lower="99.5", upper="100.5", trigger="once"),
        al("mov", "moving_up", "5", window_min=15, trigger="once"),
    ])
    bar = OHLCBar("TTWO", datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc), Dc("95"), Dc("145"), Dc("94"), Dc("106"))
    evs = eng.evaluate_offline_bars(stock, [bar], cal, datetime(2026, 10, 14, 15, 5, tzinfo=timezone.utc))
    assert {e.alert_id for e in evs} == {"ent", "mov"}

    # M4: NaN/Infinity never crash positions or engine
    assert pct_distance(Dc("NaN"), Dc("100")) is None
    base, _ = resolve_pct_base(stock, "prev_close", prev_close=Dc("Infinity"))
    assert base is None
    with pytest.raises(ValueError):
        price_from_pct(Dc("100"), Dc("NaN"))
    assert eng.process_tick(stock, tick("NaN", "TTWO", T0), T0, Session.REGULAR) == []


# --------------------------------------------------------------------------- M6 & M13
def test_m6_m13_probe_symbol_isolated_zero_tick_and_ws_clears_offline(tmp_path):
    # M6: probe_symbol does not mutate server_down or current_session
    fp = FinnhubProvider("k1", sleep_fn=lambda _s: None)
    try:
        fp._uses_real_http = False

        class _R500:
            status_code = 500
            text = "{}"

        fp._s.get = lambda *a, **kw: _R500()
        with pytest.raises(RateLimited):
            fp.probe_symbol("AAPL", session="REGULAR")
        assert fp.server_down is False
        assert fp.current_session is None
    finally:
        fp.close()

    # M13: update_config syncs feed.stale_after, guards poll_seconds<=0 and api_keys=None, WS clears _offline, zero tick doesn't clear offline
    st = Store(tmp_path)
    cfg = Config()
    st.save_watchlist(Watchlist(symbols=[StockConfig("AAPL", "WATCH", alerts=[])]), cfg)
    fp2 = FinnhubProvider("k1")
    try:
        fp2._offline = True
        clock = [T0]
        ctrl = AppController(cfg, st, fp2, Notifier(cfg, NullBackends(), _FakeTimers(), lambda: clock[0]), now_fn=lambda: clock[0])
        ctrl.update_config(stale_after_seconds=45, api_keys=None)
        assert ctrl.feed.stale_after == timedelta(seconds=45)
        with pytest.raises(ValueError):
            ctrl.update_config(poll_seconds=0)

        ctrl.feed_kind = "offline"
        ctrl.on_ticks([PriceTick("AAPL", Dc("0"), None, None, None, None, None, T0, T0, "finnhub")], T0)
        assert ctrl.feed_kind == "offline"

        ctrl.on_ticks([PriceTick("AAPL", Dc("200"), None, None, None, None, None, T0, T0, "finnhub_ws")], T0)
        assert fp2.is_offline is False and ctrl.feed_kind == "ok"

        ctrl.rows["AAPL"].last_ok = T0 - timedelta(minutes=20)
        ctrl.feed.regular_since = T0
        rv = next(r for r in ctrl.row_views(T0) if r.symbol == "AAPL")
        assert rv.color != "amber"
    finally:
        fp2.close()
