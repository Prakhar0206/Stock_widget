import json
import queue
from datetime import datetime, timezone
from decimal import Decimal as Dc

import pytest

from config import Config
from market_clock import Session
from providers.base import MalformedResponse, NetworkFailure, ProviderError, RateLimited
from providers.finnhub import FinnhubProvider
from providers.mock import MockProvider, NETWORK, RATE_LIMIT
from scheduler import Scheduler, next_delay

KEY = "SECRETKEY_123"
NOW = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)


class Resp:
    def __init__(self, code=200, body=None, text=None):
        self.status_code = code
        self.text = text if text is not None else json.dumps(body)


class FakeSession:
    def __init__(self, responses):
        self.headers, self.responses, self.calls = {}, list(responses), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def provider(responses, **kw):
    s = FakeSession(responses)
    return FinnhubProvider(KEY, session=s, now_fn=lambda: NOW, sleep_fn=lambda x: None, **kw), s


QUOTE = {"c": 261.74, "d": 1.2, "dp": 0.46, "h": 263.31, "l": 260.68, "o": 261.07, "pc": 259.45, "t": 1_780_000_000}


def test_quote_parsing_and_key_in_header_only():
    p, s = provider([Resp(200, QUOTE)])
    t = p.fetch_quotes(["AAPL"])[0]
    assert (t.symbol, t.price, t.prev_close, t.change_pct, t.source) == ("AAPL", Dc("261.74"), Dc("259.45"), Dc("0.46"), "finnhub")
    assert t.provider_time.tzinfo is not None and t.fetched_at == NOW
    assert s.headers["X-Finnhub-Token"] == KEY
    assert all(KEY not in str(c[0]) and KEY not in str(c[1]) for c in s.calls)   # never in URL or params
    assert s.calls[0][0].endswith("/quote") and s.calls[0][1] == {"symbol": "AAPL"}


def test_zero_price_passes_through_for_the_filter_to_ignore():
    p, _ = provider([Resp(200, {"c": 0, "d": None, "dp": None, "h": 0, "l": 0, "o": 0, "pc": 0, "t": 0})])
    t = p.fetch_quotes(["NOPE"])[0]
    assert t.price == 0 and t.provider_time is None and t.prev_close is None


@pytest.mark.parametrize("resp,exc", [
    (Resp(429), RateLimited), (Resp(503), RateLimited), (Resp(401), ProviderError),
    (Resp(200, text="<html>"), None), (Resp(404), None)])
def test_http_errors(resp, exc):
    p, _ = provider([resp])
    if exc is None:                         # malformed: skipped, counted, not raised
        assert p.fetch_quotes(["AAPL"]) == [] and p.bad_symbols == 1
    else:
        with pytest.raises(exc) as e:
            p.fetch_quotes(["AAPL"])
        assert KEY not in str(e.value)


def test_network_failure_hides_details():
    p, _ = provider([ConnectionError(f"boom https://x?token={KEY}")])
    with pytest.raises(NetworkFailure) as e:
        p.fetch_quotes(["AAPL"])
    assert KEY not in str(e.value)


def test_requests_are_spaced_100ms():
    sleeps, clock = [], [0.0]
    p = FinnhubProvider(KEY, session=FakeSession([Resp(200, QUOTE)] * 3), now_fn=lambda: NOW,
                        sleep_fn=lambda x: (sleeps.append(round(x, 3)), clock.__setitem__(0, clock[0] + x)),
                        clock_fn=lambda: clock[0])
    p.fetch_quotes(["A", "B", "C"])
    assert sleeps == [0.1, 0.1]


def test_market_status():
    p, s = provider([Resp(200, {"exchange": "US", "holiday": None, "isOpen": True, "session": "regular", "t": 1})])
    assert p.fetch_market_status() == {"isOpen": True, "holiday": None, "session": "regular"}
    assert s.calls[0][1] == {"exchange": "US"}
    p, _ = provider([Resp(200, {"x": 1})])
    with pytest.raises(MalformedResponse):
        p.fetch_market_status()


# ---- scheduler ---------------------------------------------------------------------------------
def make(paths, now=NOW, symbols=("AAPL",), cfg=None):
    q = queue.Queue()
    mp = MockProvider(paths, now_fn=lambda: now)
    sc = Scheduler(mp, lambda: list(symbols), q, cfg or Config(), now_fn=lambda: now,
                   jitter_fn=lambda: 1.0, epoch_fn=lambda: 1000.0 * 60 + 10)
    return sc, mp, q


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get())
    return out


def test_delay_alignment_and_closed_polling():
    assert next_delay(True, 600.0 + 10, 60, 1.5) == 51.5          # aligned to the next minute + jitter
    assert next_delay(True, 600.0 + 59.9, 60, 0.0) > 60            # too close to the boundary: skip one
    assert next_delay(False, 123.0, 60, 1.0) == 900


def test_poll_once_puts_ticks_and_returns_aligned_delay():
    sc, mp, q = make({"AAPL": [100]})
    d = sc.poll_once()
    msgs = drain(q)
    assert [m[0] for m in msgs] == ["ticks"] and msgs[0][1][0].price == 100
    assert d == 50 + 1.0


def test_429_backoff_then_reset():
    sc, mp, q = make({"AAPL": [RATE_LIMIT, RATE_LIMIT, RATE_LIMIT, 100]})
    delays = []
    for _ in range(3):
        delays.append(sc.poll_once()); mp.advance()
    assert delays == [2, 4, 8]
    assert [m[:2] for m in drain(q)] == [("error", "rate")] * 3
    sc.poll_once()
    assert sc.backoff.next_delay() == 2                            # success reset it


def test_network_failure_retries_quickly_and_reports_offline():
    sc, mp, q = make({"AAPL": [NETWORK, 100]})
    assert sc.poll_once() == 2
    assert drain(q)[0][1] == "network"


def test_outside_session_polls_every_15_minutes():
    closed = datetime(2026, 10, 17, 15, 0, tzinfo=timezone.utc)    # Saturday
    sc, mp, q = make({"AAPL": [100]}, now=closed)
    assert sc.poll_once() == 900 and drain(q)[0][0] == "ticks"


def test_outside_session_wakes_at_market_open():
    from dataclasses import replace
    from market_clock import ET

    # Default extended_hours=True: Monday Oct 26 at 03:56 ET (4 min = 240 s before 04:00 ET pre-market open)
    closed_pre = datetime(2026, 10, 26, 3, 56, tzinfo=ET)
    sc, mp, q = make({"AAPL": [100]}, now=closed_pre)
    assert sc.poll_once() == 240.0 and drain(q)[0][0] == "ticks"

    # At 09:26 ET (PRE session): polls on active cadence with extended_hours=True
    pre_open = datetime(2026, 10, 26, 9, 26, tzinfo=ET)
    sc_pre, _, q_pre = make({"AAPL": [100]}, now=pre_open)
    assert sc_pre.poll_once() < 240.0 and drain(q_pre)[0][0] == "ticks"

    # With extended_hours=False, 09:26 ET wakes in 240 s at 09:30 ET regular open
    sc_reg, _, q_reg = make({"AAPL": [100]}, now=pre_open)
    sc_reg.cfg = replace(sc_reg.cfg, extended_hours=False)
    assert sc_reg.poll_once() == 240.0 and drain(q_reg)[0][0] == "ticks"


def test_budget_refusal_blocks_polling():
    from dataclasses import replace
    sc, mp, q = make({}, symbols=[f"S{i}" for i in range(30)])
    sc.cfg = replace(Config(), poll_seconds=30)                    # 30 symbols at 30 s = 62 calls/min
    sc.poll_once()
    assert drain(q)[0][:2] == ("error", "budget")


def test_no_symbols_no_calls():
    sc, mp, q = make({}, symbols=())
    sc.poll_once()
    assert q.empty()


def test_run_call_returns_result_and_exception_on_queue():
    sc, mp, q = make({"AAPL": [100]})
    sc.run_call(lambda: 42, "cb1")
    sc.run_call(lambda: 1 / 0, "cb2")
    got = {}
    for _ in range(2):
        m = q.get(timeout=2)
        got[m[1]] = m
    assert got["cb1"][2] == 42 and isinstance(got["cb2"][3], ZeroDivisionError)


def test_m6_scheduler_widens_delay_when_usable_keys_drop_without_false_budget_error():
    from dataclasses import replace

    class _PoolStub(FakeSession):
        pass

    p = FinnhubProvider(
        ["k1", "k2", "k3", "k4"],
        session=_PoolStub([Resp(200, QUOTE)] * 30),
        now_fn=lambda: NOW,
        sleep_fn=lambda _s: None,
        clock_fn=lambda: 100.0,
    )
    # Quarantine 2 of 4 keys so usable=2 (max 96 calls/min < 124 calls/min for 30 symbols @ 15s)
    p.quarantined_until["k1"] = 200.0
    p.quarantined_until["k2"] = 200.0
    assert p.key_count == 4 and p.usable_key_count() == 2

    q = queue.Queue()
    syms = [f"S{i}" for i in range(30)]
    cfg = replace(Config(), poll_seconds=15, num_keys=4)
    sc = Scheduler(p, lambda: syms, q, cfg, now_fn=lambda: NOW, jitter_fn=lambda: 0.0, epoch_fn=lambda: 1000.0)
    sc.provider_session = Session.REGULAR

    delay = sc.poll_once()
    msgs = drain(q)
    assert [m[0] for m in msgs] == ["ticks"]  # no false budget error
    assert delay >= 20.0                      # widened to min_poll_seconds(30, 2) == 20s



def test_l2_request_now_during_poll_not_lost_before_wait():
    import threading
    import time

    q = queue.Queue()
    mp = MockProvider({"AAPL": [100]}, now_fn=lambda: NOW)
    cfg = Config(poll_seconds=30)
    sc = Scheduler(mp, lambda: ["AAPL"], q, cfg, now_fn=lambda: NOW, jitter_fn=lambda: 0.0, epoch_fn=lambda: 0.0)

    polls = 0
    done = threading.Event()
    orig_poll = sc.poll_once

    def hooked_poll():
        nonlocal polls
        polls += 1
        if polls == 1:
            sc.request_now()   # wake requested during poll_once() must NOT be lost before wait()
            return 10.0        # would sleep 10s if wake were lost
        done.set()
        sc.stop()
        return 10.0

    sc.poll_once = hooked_poll
    sc.start()
    try:
        assert done.wait(timeout=1.5)
        assert polls == 2
    finally:
        sc.stop()
        sc.join(timeout=2.0)
        assert orig_poll is not None


def test_adaptive_scheduler_rh_extended_key_degradation_and_status_throttle():
    from dataclasses import replace
    from datetime import timedelta
    from market_clock import ET

    epoch = [1000.0]
    clock_m = [100.0]
    t_now = [datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)]  # 11:00 ET (REGULAR)
    status_calls = []

    class _Sess(FakeSession):
        def get(self, url, params=None, timeout=None):
            if url.endswith("/stock/market-status"):
                status_calls.append(t_now[0])
                return Resp(200, {"exchange": "US", "holiday": None, "isOpen": True, "session": "regular", "t": 1})
            return Resp(200, QUOTE)

    p = FinnhubProvider(
        ["k1", "k2", "k3", "k4"],
        session=_Sess([]),
        now_fn=lambda: t_now[0],
        sleep_fn=lambda _s: None,
        clock_fn=lambda: clock_m[0],
    )
    orig_fetch = p.fetch_quotes

    def timed_fetch(syms):
        res = orig_fetch(syms)
        epoch[0] += 1.5
        return res

    p.fetch_quotes = timed_fetch

    syms = [f"S{i}" for i in range(11)]
    q = queue.Queue()
    cfg = replace(Config(), poll_seconds=15, num_keys=4, adaptive_polling=True)
    sc = Scheduler(p, lambda: syms, q, cfg, now_fn=lambda: t_now[0],
                   jitter_fn=lambda: 0.0, epoch_fn=lambda: epoch[0])

    # Poll #1 in REGULAR (11 stocks, 4 keys -> 4s target - 1.5s fetch = 2.5s); status fetched once
    d1 = sc.poll_once()
    assert d1 == 2.5 and sc.current_poll_seconds == 4
    assert len(status_calls) == 1
    drain(q)

    # Poll #2 at +4s: /stock/market-status is throttled (skipped)
    t_now[0] += timedelta(seconds=4)
    d2 = sc.poll_once()
    assert d2 == 2.5 and len(status_calls) == 1
    drain(q)

    # Poll #3 at +61s: /stock/market-status runs again after 60s
    t_now[0] += timedelta(seconds=57)
    sc.poll_once()
    assert len(status_calls) == 2
    drain(q)

    # Degrade 1 key -> usable=3 -> target widens dynamically from 4s to 5s (5.0 - 1.5 = 3.5s)
    p.quarantined_until["k1"] = clock_m[0] + 60.0
    d_deg = sc.poll_once()
    assert sc.current_poll_seconds == 5 and d_deg == 3.5
    drain(q)

    # Key recovers -> snaps back to 4s
    p.quarantined_until.clear()
    d_rec = sc.poll_once()
    assert sc.current_poll_seconds == 4 and d_rec == 2.5
    drain(q)

    # PRE and AFTER sessions enforce Yahoo 12s cache floor
    t_pre = datetime(2026, 10, 14, 8, 30, tzinfo=ET).astimezone(timezone.utc)
    t_aft = datetime(2026, 10, 14, 17, 0, tzinfo=ET).astimezone(timezone.utc)
    t_now[0] = t_pre
    d_pre = sc.poll_once()
    assert sc.current_poll_seconds == 12 and d_pre == 10.5
    drain(q)
    t_now[0] = t_aft
    d_aft = sc.poll_once()
    assert sc.current_poll_seconds == 12 and d_aft == 10.5
    drain(q)

    # Shrinking to 3 symbols in RH respects 3s floor (3.0 - 1.5 = 1.5s)
    t_now[0] = datetime(2026, 10, 14, 15, 5, tzinfo=timezone.utc)
    syms[:] = ["AAPL", "MSFT", "NVDA"]
    d_floor = sc.poll_once()
    assert sc.current_poll_seconds == 3 and d_floor == 1.5
    drain(q)

    # NetworkFailure in adaptive mode backs off 2 -> 4 -> 8 -> 15 instead of hammering every 3s
    def fail_fetch(_syms):
        raise NetworkFailure("offline")

    p.fetch_quotes = fail_fetch
    net_delays = [sc.poll_once() for _ in range(4)]
    assert net_delays == [2.0, 4.0, 8.0, 15.0]


def test_hybrid_ws_relaxes_rest_after_initial_seed_and_falls_back_on_disconnect_and_all_quarantined():
    from dataclasses import replace
    from market_clock import ET

    epoch = [1000.0]
    clock_m = [100.0]
    t_now = [datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)]  # REGULAR
    ws_live = [True]

    class _Sess(FakeSession):
        def get(self, url, params=None, timeout=None):
            if url.endswith("/stock/market-status"):
                return Resp(200, {"exchange": "US", "holiday": None, "isOpen": True, "session": "regular", "t": 1})
            return Resp(200, QUOTE)

    p = FinnhubProvider(
        ["k1", "k2", "k3", "k4"],
        session=_Sess([]),
        now_fn=lambda: t_now[0],
        sleep_fn=lambda _s: None,
        clock_fn=lambda: clock_m[0],
    )
    syms = [f"S{i}" for i in range(11)]
    q = queue.Queue()
    cfg = replace(Config(), poll_seconds=15, num_keys=4, adaptive_polling=True)
    sc = Scheduler(
        p, lambda: syms, q, cfg, now_fn=lambda: t_now[0],
        jitter_fn=lambda: 0.0, epoch_fn=lambda: epoch[0],
        ws_live_fn=lambda: ws_live[0],
    )

    # First poll always completes initial seeding before relaxing REST to 60s
    d1 = sc.poll_once()
    assert d1 == 60.0 and sc.current_poll_seconds == 60
    drain(q)

    # If WebSocket disconnects -> snaps right back to 4s adaptive REST
    ws_live[0] = False
    d2 = sc.poll_once()
    assert sc.current_poll_seconds == 4 and d2 == 4.0
    drain(q)

    # Extended hours stays at 12s even if ws_live_fn returned True
    ws_live[0] = True
    t_now[0] = datetime(2026, 10, 14, 17, 0, tzinfo=ET).astimezone(timezone.utc)
    d3 = sc.poll_once()
    assert sc.current_poll_seconds == 12 and d3 == 12.0
    drain(q)

    # Phase 1 audit fix: when ALL keys are quarantined (usable==0), RateLimited waits >= 15s (not 3-4s)
    t_now[0] = datetime(2026, 10, 14, 15, 5, tzinfo=timezone.utc)
    ws_live[0] = False
    for k in ("k1", "k2", "k3", "k4"):
        p.quarantined_until[k] = clock_m[0] + 60.0
    d_rl = sc.poll_once()
    assert d_rl >= 15.0
