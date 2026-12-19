import copy
import json
import queue
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dc

import pytest

from app_core import AppController
from config import Config
from market_clock import ET, Session
from models import Alert, StockConfig, TradeInfo, ValidationError
from providers.mock import ZERO, MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from conftest import al, tick

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)  # regular session


class Rec:
    muted = False

    def __init__(self, store=None):
        self.notes, self.store, self.log_len_at_notify = [], store, []

    def notify(self, note):
        if self.store:
            self.log_len_at_notify.append(len(self.store.read_alert_log()))
        self.notes.append(note)


def make(tmp_path, example=EXAMPLE, provider=None, **kw):
    st = Store(tmp_path)
    if example is not None:
        write(st.watchlist_path, example)
    rec = Rec(st)
    c = AppController(Config(), st, provider or MockProvider({}), rec, now_fn=lambda: T0, **kw)
    return c, rec, st


def feed(c, now, **prices):
    ticks = [tick(p, sym, now, prev_close=pc) for sym, (p, pc) in prices.items()]
    c.on_ticks(ticks, now)


def test_loads_example_and_shows_rows(tmp_path):
    c, rec, st = make(tmp_path)
    assert c.symbols() == ["AAPL", "TTWO"]
    feed(c, T0, AAPL=("200.00", "198.00"), TTWO=("205", "206"))
    rows = {r.symbol: r for r in c.row_views(T0)}
    assert rows["AAPL"].price_text == "200.00" and rows["AAPL"].arrow == "▲" and rows["AAPL"].color == "up"
    assert rows["AAPL"].change_text == "+2.00 (+1.01%)" and rows["AAPL"].alerts == 1
    assert rows["TTWO"].color == "down" and not hasattr(rows["TTWO"], "zone_tag")


def test_alert_is_logged_before_notification_and_merged(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"), TTWO=("205", "206"))
    feed(c, T0 + timedelta(minutes=1), AAPL=("212", "198"), TTWO=("194", "206"))
    assert len(rec.notes) == 1
    assert rec.log_len_at_notify == [len(rec.notes[0].events)]
    ids = {e["alert_id"] for e in st.read_alert_log()}
    assert {"aapl-target", "ttwo-danger"} <= ids
    assert rec.notes[0].priority == "HIGH"
    log_text = st.alert_log_path.read_text()
    assert "shares" not in log_text and "buy_price" not in log_text


def test_zero_price_keeps_last_good_and_dispatches_nothing(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"))
    feed(c, T0 + timedelta(minutes=1), AAPL=("0", "198"))
    r = c.row_views(T0 + timedelta(minutes=1))[0]
    assert r.price_text == "200.00" and r.age_s == 60 and not rec.notes


def test_header_feed_states(tmp_path):
    c, rec, st = make(tmp_path)
    assert c.status_strip(T0).heartbeat_color == "green" and c.header(T0).market == "OPEN"
    c.on_error("network", "x", T0)
    s = c.status_strip(T0)
    assert c.feed_kind == "offline"
    assert s.heartbeat_color == "amber" and s.problems[0].kind == "offline"
    c.on_error("rate", "HTTP 429", T0)
    assert c.feed_kind == "degraded" and c.status_strip(T0).heartbeat_color == "amber"
    feed(c, T0, AAPL=("200", "198"))
    assert c.feed_kind == "ok" and c.status_strip(T0).heartbeat_color == "green"
    assert c.header(T0).ist == "20:30 IST" and c.header(T0).ny == "11:00 ET"


def test_rows_amber_when_offline_dim_when_closed(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"))
    c.on_error("network", "x", T0)
    assert c.row_views(T0)[0].color == "amber"
    c.on_error("rate", "", T0)
    feed(c, T0, AAPL=("200", "198"))
    sat = datetime(2026, 10, 17, 15, 0, tzinfo=timezone.utc)
    assert c.row_views(sat)[0].color == "dim" and c.header(sat).market == "CLOSED"


def test_stale_feed_alert_once_per_outage(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"))
    c.housekeeping(T0 + timedelta(seconds=100))
    assert not rec.notes
    c.housekeeping(T0 + timedelta(seconds=181))
    assert len(rec.notes) == 1 and rec.notes[0].headline.kind == "feed_stale" and rec.notes[0].priority == "MEDIUM"
    c.housekeeping(T0 + timedelta(seconds=300))
    assert len(rec.notes) == 1
    assert c.feed.stale is True and c.status_strip(T0 + timedelta(seconds=300)).heartbeat_color == "red"
    feed(c, T0 + timedelta(seconds=310), AAPL=("200", "198"))
    c.housekeeping(T0 + timedelta(seconds=311))
    assert c.feed.stale is False and c.status_strip(T0 + timedelta(seconds=311)).heartbeat_color == "green"


def test_provider_market_status_overrides_calendar_for_a_holiday(tmp_path):
    c, rec, st = make(tmp_path)
    c.provider_status, c.provider_status_at = {"isOpen": False, "holiday": "Special closure", "session": None}, T0
    assert c.session(T0) == Session.CLOSED
    c.provider_status_at = T0 - timedelta(hours=2)
    assert c.session(T0) == Session.REGULAR


def test_add_stock_flow(tmp_path):
    mp = MockProvider({"MSFT": [410], "DEAD": [ZERO]})
    c, rec, st = make(tmp_path, provider=mp)
    woke = []
    c.poll_now = lambda: woke.append(1)
    got = []
    c.check_symbol("msft", lambda t, e: got.append((t, e)))
    assert got[0][0].price == 410 and got[0][1] is None
    c.check_symbol("DEAD", lambda t, e: got.append((t, e)))
    assert isinstance(got[1][1], ValidationError)
    c.check_symbol("AAPL", lambda t, e: got.append((t, e)))
    assert "already" in str(got[2][1])
    s = StockConfig("MSFT", "HOLD", "Microsoft", False, TradeInfo(buy_price=Dc("400"), shares=Dc(3)))
    c.add_stock(s)
    assert woke == [1]
    data = json.loads(st.watchlist_path.read_text())
    assert [x["symbol"] for x in data["symbols"]] == ["AAPL", "TTWO", "MSFT"]
    with pytest.raises(ValidationError):
        c.add_stock(s)


def test_add_stock_respects_cap_and_failed_save_changes_nothing(tmp_path):
    c, rec, st = make(tmp_path, example={"version": 1, "symbols": []})
    for i in range(30):
        c.add_stock(StockConfig(f"S{i}", "WATCH"))
    with pytest.raises(ValidationError):
        c.add_stock(StockConfig("EXTRA", "WATCH"))
    assert len(c.wl.symbols) == 30
    before = st.watchlist_path.read_text()
    bad = StockConfig("BAD", "HOLD", "", False, TradeInfo(buy_price=Dc(5), shares=Dc(-1)))
    c2, *_ = make(tmp_path / "b", example={"version": 1, "symbols": []})
    with pytest.raises(ValidationError):
        c2.add_stock(bad)
    assert c2.wl.symbols == [] and st.watchlist_path.read_text() == before


def test_update_stock_registers_new_alert_with_choice(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"), TTWO=("201.9", "206"))
    stock = copy.deepcopy(c.stock("TTWO"))
    stock.alerts.append(al("fresh", "less_than", "202.73", trigger="once", prio="HIGH", label="RISK"))
    c.update_stock(stock, {"fresh": "fire_now"})
    assert len(rec.notes) == 1 and rec.notes[0].headline.alert_id == "fresh"

    stock2 = copy.deepcopy(c.stock("TTWO"))
    stock2.alerts.append(al("w", "less_than", "202.73", trigger="once", prio="HIGH", label="RISK"))
    c.update_stock(stock2, {"w": "wait_cross"})
    assert c.engine.alert_state("TTWO", "w")["state"] == "WAIT_CROSS"
    assert len(rec.notes) == 1


def test_save_toggle_and_delete_alert_persist_immediately(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"), TTWO=("205", "206"))

    new_alert = al("aapl-imm", "crossing_up", "208.50", trigger="once", prio="HIGH", label="SELL")
    c.save_alert("AAPL", new_alert)

    # Reload from disk immediately to prove zero 2-step save bug
    wl_disk, warns = st.load_watchlist(Config())
    assert not warns and [a.id for a in wl_disk.get("AAPL").alerts] == ["aapl-target", "aapl-imm"]
    assert c.alert_status_label("AAPL", new_alert)

    c.toggle_alert("AAPL", "aapl-imm", False)
    wl_disk2, _ = st.load_watchlist(Config())
    assert [a for a in wl_disk2.get("AAPL").alerts if a.id == "aapl-imm"][0].enabled is False
    assert "Paused" in c.alert_status_label("AAPL", [a for a in c.stock("AAPL").alerts if a.id == "aapl-imm"][0])

    c.delete_alert("AAPL", "aapl-imm")
    wl_disk3, _ = st.load_watchlist(Config())
    assert [a.id for a in wl_disk3.get("AAPL").alerts] == ["aapl-target"]
    assert "aapl-imm" not in c.engine.state["symbols"]["AAPL"]["alerts"]


def test_update_removing_alert_and_remove_stock_clean_state(tmp_path):
    c, rec, st = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"), TTWO=("205", "206"))
    s = copy.deepcopy(c.stock("AAPL"))
    s.alerts = []
    c.update_stock(s)
    assert "aapl-target" not in c.engine.state["symbols"]["AAPL"]["alerts"]
    c.remove_stock("TTWO")
    assert "TTWO" not in c.engine.state["symbols"]
    assert "TTWO" not in json.loads(st.state_path.read_text())["symbols"]
    assert c.symbols() == ["AAPL"]
    assert "ttwo" not in st.watchlist_path.read_text().lower()


def test_missing_api_key_message_and_header(tmp_path):
    c, rec, st = make(tmp_path, polling_enabled=False)
    assert any("FINNHUB_API_KEY" in w for w in c.all_warnings())
    assert c.feed_kind == "nokey" and c.status_strip(T0).heartbeat_color == "red"


def test_drain_queue_and_callbacks(tmp_path):
    c, rec, st = make(tmp_path)
    q = queue.Queue()
    got = []
    q.put(("ticks", [tick("200", "AAPL", T0, 198)], T0))
    q.put(("status", {"isOpen": True, "session": "regular"}, T0))
    q.put(("error", "rate", "HTTP 429", T0))
    q.put(("call", lambda r, e: got.append((r, e)), 7, None))
    c.drain(q)
    assert c.rows["AAPL"].tick.price == 200 and got == [(7, None)] and c.feed_kind == "degraded"
    assert c.provider_status["isOpen"] is True


def test_moving_pct_limit_and_demo_session_override(tmp_path):
    from models import ValidationError as VE
    from watchlist import parse_alert

    s = StockConfig("X", "WATCH")
    ok = parse_alert({"id": "m", "operator": "moving_up_pct", "value": 500}, s, Config())
    assert ok.value == 500
    for bad in (501, 0, -3):
        with pytest.raises(VE):
            parse_alert({"id": "m", "operator": "moving_up_pct", "value": bad}, s, Config())

    c, rec, st = make(tmp_path, session_override=Session.REGULAR)
    sat = datetime(2026, 10, 17, 15, 0, tzinfo=timezone.utc)
    assert c.session(sat) == Session.REGULAR and c.header(sat).market == "OPEN"
    feed(c, sat, AAPL=("207.50", "200"), TTWO=("205", "206"))
    c.housekeeping(datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc))


def test_session_transition_triggers_instant_poll(tmp_path):
    c, rec, st = make(tmp_path)
    woke = []
    c.poll_now = lambda: woke.append(1)

    t_pre = datetime(2026, 10, 26, 9, 29, tzinfo=ET)
    c.status_strip(t_pre)
    assert woke == []

    t_open = datetime(2026, 10, 26, 9, 30, tzinfo=ET)
    c.status_strip(t_open)
    assert woke == [1]

    c.status_strip(datetime(2026, 10, 26, 9, 31, tzinfo=ET))
    assert woke == [1]


def test_black_friday_early_close_ignores_false_finnhub_regular_status(tmp_path):
    c, rec, st = make(tmp_path)
    bf_after = datetime(2026, 11, 27, 13, 8, tzinfo=ET)
    c.provider_status = {"isOpen": True, "holiday": None, "session": "regular"}
    c.provider_status_at = bf_after

    assert c.session(bf_after) == Session.AFTER
    strip = c.status_strip(bf_after)
    assert strip.session == "AFTER"
    assert strip.session_icon == "🌇"

    # Normal day 16:05 ET with stale Finnhub regular status also resolves to AFTER
    norm_after = datetime(2026, 10, 26, 16, 5, tzinfo=ET)
    c.provider_status_at = norm_after
    assert c.session(norm_after) == Session.AFTER


def test_surprise_early_close_via_yahoo_trading_periods_syncs_ctrl_and_scheduler(tmp_path):
    from providers.finnhub import FinnhubProvider
    from scheduler import Scheduler

    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    cfg = Config()
    c = AppController(cfg, st, MockProvider({}), Rec(st), now_fn=lambda: T0)

    # Normal Monday 13:05 ET overridden by live Yahoo regular_end=13:00 ET
    surprise = datetime(2026, 10, 26, 13, 5, tzinfo=ET)
    reg_s = int(datetime(2026, 10, 26, 9, 30, tzinfo=ET).timestamp())
    reg_e = int(datetime(2026, 10, 26, 13, 0, tzinfo=ET).timestamp())
    post_e = int(datetime(2026, 10, 26, 17, 0, tzinfo=ET).timestamp())
    c.provider.trading_periods = {"regular_start": reg_s, "regular_end": reg_e, "post_end": post_e}
    c.provider_status = {"isOpen": True, "holiday": None, "session": "regular"}
    c.provider_status_at = surprise
    assert c.session(surprise) == Session.AFTER

    q = queue.Queue()
    mp = MockProvider({"AAPL": [200], "TTWO": [205]})
    mp.trading_periods = dict(c.provider.trading_periods)
    sched = Scheduler(mp, lambda: ["AAPL"], q, cfg, now_fn=lambda: surprise)
    sched.poll_once()
    assert mp.current_session == "AFTER"

    # Weekend _last_bar fallback after Black Friday places 13:30 ET bar into ah_price, not reg_price
    prov = FinnhubProvider(api_key="k", now_fn=lambda: surprise)
    t_reg = int(datetime(2026, 11, 27, 12, 55, tzinfo=ET).timestamp())
    t_ah = int(datetime(2026, 11, 27, 13, 30, tzinfo=ET).timestamp())

    class _Resp:
        status_code = 200
        text = json.dumps({
            "chart": {
                "result": [{
                    "meta": {"chartPreviousClose": 100.0},
                    "timestamp": [t_reg, t_ah],
                    "indicators": {"quote": [{"close": [101.0, 102.5]}]},
                }]
            }
        })

    class _YahooSess:
        def get(self, *a, **kw):
            return _Resp()

        def close(self):
            pass

    prov._yahoo_s = _YahooSess()
    prov._uses_real_http = True
    ext = prov._fetch_yahoo_extended("AAPL")
    assert ext is not None
    assert float(ext["reg_price"]) == 101.0
    assert float(ext["ah_price"]) == 102.5


# ---- Wave 1 P0 Regressions (H8-H13) ------------------------------------------------------------
def test_h8_scheduler_emits_status_before_ticks_and_holiday_does_not_bleed_across_et_midnight(tmp_path):
    from providers.finnhub import FinnhubProvider
    from scheduler import Scheduler
    from market_clock import MarketCalendar, resolve_session

    # 1. Holiday status from 23:55 ET must NOT bleed into 00:05 ET next ET day (<30m gap)
    class _OpenCal:
        def session_at(self, _when):
            return Session.REGULAR

    t_prev = datetime(2026, 10, 26, 23, 55, tzinfo=ET)
    t_next = datetime(2026, 10, 27, 0, 5, tzinfo=ET)
    st_hol = {"isOpen": False, "holiday": "Yesterday", "session": None}
    assert resolve_session(_OpenCal(), t_prev, provider_status=st_hol, provider_status_at=t_prev) == Session.CLOSED
    assert resolve_session(_OpenCal(), t_next, provider_status=st_hol, provider_status_at=t_prev) == Session.REGULAR
    assert resolve_session(MarketCalendar(), t_prev, provider_status=st_hol, provider_status_at=t_prev) == Session.CLOSED

    # Regular session boundaries (04:00, 09:30, 16:00, 20:00 ET) ignore stale isOpen/session
    cal = MarketCalendar()
    st_pre = {"isOpen": False, "holiday": None, "session": None}
    assert resolve_session(cal, datetime(2026, 10, 26, 3, 55, tzinfo=ET), st_pre, datetime(2026, 10, 26, 3, 55, tzinfo=ET)) == Session.CLOSED
    assert resolve_session(cal, datetime(2026, 10, 26, 4, 1, tzinfo=ET), st_pre, datetime(2026, 10, 26, 3, 55, tzinfo=ET)) == Session.PRE

    st_open = {"isOpen": False, "holiday": None, "session": "pre-market"}
    assert resolve_session(cal, datetime(2026, 10, 26, 9, 29, tzinfo=ET), st_open, datetime(2026, 10, 26, 9, 29, tzinfo=ET)) == Session.PRE
    assert resolve_session(cal, datetime(2026, 10, 26, 9, 31, tzinfo=ET), st_open, datetime(2026, 10, 26, 9, 29, tzinfo=ET)) == Session.REGULAR

    st_after = {"isOpen": True, "holiday": None, "session": "regular"}
    assert resolve_session(cal, datetime(2026, 10, 26, 15, 59, tzinfo=ET), st_after, datetime(2026, 10, 26, 15, 59, tzinfo=ET)) == Session.REGULAR
    assert resolve_session(cal, datetime(2026, 10, 26, 16, 1, tzinfo=ET), st_after, datetime(2026, 10, 26, 15, 59, tzinfo=ET)) == Session.AFTER

    st_closed = {"isOpen": False, "holiday": None, "session": "post-market"}
    assert resolve_session(cal, datetime(2026, 10, 26, 19, 59, tzinfo=ET), st_closed, datetime(2026, 10, 26, 19, 59, tzinfo=ET)) == Session.AFTER
    assert resolve_session(cal, datetime(2026, 10, 26, 20, 1, tzinfo=ET), st_closed, datetime(2026, 10, 26, 19, 59, tzinfo=ET)) == Session.CLOSED

    # 2. Scheduler queues ("status", ...) BEFORE ("ticks", ...) so surprise holiday applies on same drain
    class _HolidayProv(MockProvider):
        def fetch_market_status(self):
            return {"isOpen": False, "holiday": "Surprise Closure", "session": None}

    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    cfg = Config()
    rec = Rec(st)
    c = AppController(cfg, st, _HolidayProv({"AAPL": [220]}), rec, now_fn=lambda: T0)
    q = queue.Queue()
    sched = Scheduler(c.provider, lambda: ["AAPL"], q, cfg, now_fn=lambda: T0)
    sched.poll_once()
    kinds = [m[0] for m in list(q.queue)]
    assert kinds == ["status", "ticks"]
    c.drain(q)
    assert c.session(T0) == Session.CLOSED
    assert rec.notes == []


def test_h9_parse_quote_rejects_nan_and_row_views_handles_missing_pct(tmp_path):
    from providers.finnhub import FinnhubProvider
    from providers.base import MalformedResponse

    class _DummySess:
        headers = {}

    fp = FinnhubProvider("k1", session=_DummySess())
    with pytest.raises(MalformedResponse):
        fp._parse_quote("AAPL", {"c": Dc("NaN"), "pc": Dc("100")})

    t_partial = fp._parse_quote("AAPL", {"c": Dc("100"), "pc": Dc("NaN"), "d": Dc("1.25"), "dp": None})
    assert t_partial.prev_close is None
    assert t_partial.change == Dc("1.25") and t_partial.change_pct is None

    c, _, _ = make(tmp_path)
    c.rows["AAPL"] = type(c.rows.setdefault("AAPL", __import__("app_core").RowState()))(tick=t_partial, last_ok=T0)
    rows = {r.symbol: r for r in c.row_views(T0)}
    assert rows["AAPL"].change_text == "+1.25"


def test_h10_price_filter_rejected_spike_not_stored_as_live_tick(tmp_path):
    c, _, _ = make(tmp_path)
    feed(c, T0, AAPL=("100.00", "98.00"))
    feed(c, T0 + timedelta(seconds=15), AAPL=("250.00", "98.00"))  # +150% spike -> paused

    assert c.rows["AAPL"].paused is True
    assert c.rows["AAPL"].tick.price == Dc("100.00")
    rv = {r.symbol: r for r in c.row_views(T0 + timedelta(seconds=15))}["AAPL"]
    assert rv.price_text == "100.00"
    assert rv.warning == "price jump paused"


def test_h11_save_alert_validates_choice_before_committing_to_disk(tmp_path):
    c, _, st = make(tmp_path)
    feed(c, T0, AAPL=("215.00", "200.00"))
    before_disk = st.watchlist_path.read_text(encoding="utf-8")
    met = al("aapl-bad", "greater_than", "210.00", trigger="once")

    with pytest.raises(ValueError, match="already met"):
        c.save_alert("AAPL", met, choice=None)

    assert all(a.id != "aapl-bad" for a in c.stock("AAPL").alerts)
    assert st.watchlist_path.read_text(encoding="utf-8") == before_disk


def test_h13_yahoo_extended_cache_backoff_locking_and_check_symbol_session(tmp_path):
    import threading
    from providers.finnhub import FinnhubProvider

    fri = datetime(2026, 11, 13, 0, 0, tzinfo=ET)
    ts_post = int(fri.replace(hour=17, minute=15).timestamp())
    ah_prices = ["212.00", "215.00", "218.00"]
    price_idx = [0]

    def make_payload():
        px = float(ah_prices[min(price_idx[0], len(ah_prices) - 1)])
        return {
            "chart": {
                "result": [{
                    "meta": {
                        "previousClose": 195.0,
                        "regularMarketPrice": 200.0,
                        "regularMarketTime": int(fri.replace(hour=15, minute=59).timestamp()),
                        "postMarketPrice": px,
                        "postMarketTime": ts_post,
                        "currentTradingPeriod": {
                            "pre": {"start": int(fri.replace(hour=4, minute=0).timestamp()),
                                    "end": int(fri.replace(hour=9, minute=30).timestamp())},
                            "regular": {"start": int(fri.replace(hour=9, minute=30).timestamp()),
                                        "end": int(fri.replace(hour=16, minute=0).timestamp())},
                            "post": {"start": int(fri.replace(hour=16, minute=0).timestamp()),
                                     "end": int(fri.replace(hour=20, minute=0).timestamp())},
                        },
                    },
                    "timestamp": [ts_post],
                    "indicators": {"quote": [{"close": [px]}]},
                }]
            }
        }

    class _Resp:
        def __init__(self, code=200):
            self.status_code = code
            self.text = json.dumps(make_payload()) if code == 200 else "{}"

    calls = []
    fail_mode = [False]

    class _YahooStub:
        def get(self, url, params=None, timeout=None):
            calls.append(url)
            if fail_mode[0]:
                return _Resp(500)
            return _Resp(200)

        def close(self):
            pass

    clock = [100.0]
    fp = FinnhubProvider("k1", sleep_fn=lambda _s: None, clock_fn=lambda: clock[0])
    try:
        fp._uses_real_http = True
        fp._yahoo_s = _YahooStub()
        fp.current_session = "AFTER"

        # 1. AFTER uses 12s TTL so 15s polls fetch fresh AH prices, while <12s reuses cache
        t1 = fp._apply_yahoo_extended("AAPL", tick("200.00", "AAPL", T0, "195.00"))
        clock[0] = 105.0
        t2 = fp._apply_yahoo_extended("AAPL", tick("200.00", "AAPL", T0, "195.00"))
        assert len(calls) == 1 and t1.ah_price == Dc("212.00") and t2.price == Dc("212.00")

        clock[0] = 115.0
        price_idx[0] = 1
        t3 = fp._apply_yahoo_extended("AAPL", tick("200.00", "AAPL", T0, "195.00"))
        assert len(calls) == 2 and t3.ah_price == Dc("215.00") and t3.price == Dc("215.00")

        # 2. Failure preserves last good AH price ($215.00, NEVER Finnhub $200.00 RH close) for 15s backoff
        clock[0] = 130.0
        fail_mode[0] = True
        t_err1 = fp._apply_yahoo_extended("AAPL", tick("200.00", "AAPL", T0, "195.00"))
        assert len(calls) == 3
        assert t_err1.ah_price == Dc("215.00") and t_err1.price == Dc("215.00")

        clock[0] = 140.0  # inside 15s error backoff
        t_err2 = fp._apply_yahoo_extended("AAPL", tick("200.00", "AAPL", T0, "195.00"))
        assert len(calls) == 3
        assert t_err2.ah_price == Dc("215.00") and t_err2.price == Dc("215.00")

        # Past 15s error backoff recovers cleanly to fresh $218.00
        clock[0] = 146.0
        fail_mode[0] = False
        price_idx[0] = 2
        t_rec = fp._apply_yahoo_extended("AAPL", tick("200.00", "AAPL", T0, "195.00"))
        assert len(calls) == 4
        assert t_rec.ah_price == Dc("218.00") and t_rec.price == Dc("218.00")

        # 3. Concurrent _apply_yahoo_extended + _enrich_ticks_yahoo serialize state cleanly & keep order
        clock[0] = 500.0
        errs = []

        def worker(idx):
            try:
                fp._apply_yahoo_extended(f"SYM{idx}", tick("100.00", f"SYM{idx}", T0, "99.00"))
            except Exception as exc:
                errs.append(exc)

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for th in ts:
            th.start()
        for th in ts:
            th.join()
        assert errs == []

        batch = [tick("100.00", s, T0, "99.00") for s in ("MSFT", "NVDA", "TSLA", "META")]
        enriched = fp._enrich_ticks_yahoo(batch)
        assert [t.symbol for t in enriched] == ["MSFT", "NVDA", "TSLA", "META"]
        assert all(t.ah_price == Dc("218.00") for t in enriched)
    finally:
        fp.close()

    # 4. check_symbol sets provider.current_session
    seen_sess = []

    class _SessProv(MockProvider):
        def fetch_quotes(self, symbols):
            seen_sess.append(getattr(self, "current_session", None))
            return super().fetch_quotes(symbols)

    c, _, _ = make(tmp_path, provider=_SessProv({"MSFT": [410]}))
    c.now_fn = lambda: datetime(2026, 10, 26, 8, 30, tzinfo=ET).astimezone(timezone.utc)  # PRE
    got = []
    c.check_symbol("MSFT", lambda t, e: got.append((t, e)))
    assert seen_sess == ["PRE"] and got and got[0][1] is None



def test_m11_offline_dedup_keeps_more_extreme_peak_and_rearms_expired(tmp_path):
    from models import AlertEvent, DONE, EXPIRED

    c, _, _ = make(tmp_path)
    # Upward alert: keep higher peak_price (125 > 115)
    ev_up_high = AlertEvent(
        "AAPL", "aapl-target", "crossing_up", "SELL", "HIGH",
        Dc("210"), T0, "yahoo_1m", condition="Crossing Up 208",
        peak_price=Dc("225"), offline=True,
    )
    ev_up_low = AlertEvent(
        "AAPL", "aapl-target", "crossing_up", "SELL", "HIGH",
        Dc("211"), T0 + timedelta(minutes=1), "yahoo_1m", condition="Crossing Up 208",
        peak_price=Dc("215"), offline=True,
    )
    assert c._record_unacked_event(ev_up_high) is True
    assert c._record_unacked_event(ev_up_low) is True

    # Downward alert: keep lower trough peak_price (180 < 190)
    ev_dn_low = AlertEvent(
        "TTWO", "ttwo-danger", "less_than", "RISK", "HIGH",
        Dc("194"), T0, "yahoo_1m", condition="Less Than 195",
        peak_price=Dc("180"), offline=True,
    )
    ev_dn_high = AlertEvent(
        "TTWO", "ttwo-danger", "less_than", "RISK", "HIGH",
        Dc("193"), T0 + timedelta(minutes=1), "yahoo_1m", condition="Less Than 195",
        peak_price=Dc("190"), offline=True,
    )
    assert c._record_unacked_event(ev_dn_low) is True
    assert c._record_unacked_event(ev_dn_high) is True

    by_id = {r["alert_id"]: r for r in c.unacked_alerts("offline")}
    assert by_id["aapl-target"]["peak_price"] == "225"
    assert by_id["ttwo-danger"]["peak_price"] == "180"

    # EXPIRED alert is eligible for can_rearm() and rearm_alert() just like DONE
    c.engine.alert_state("AAPL", "aapl-target")["state"] = EXPIRED
    assert c.can_rearm("AAPL", "aapl-target") is True
    assert c.rearm_alert("AAPL", "aapl-target", now=T0) is True
    assert c.engine.alert_state("AAPL", "aapl-target")["state"] == "ARMED"
    assert c.can_rearm("AAPL", "aapl-target") is False

    c.engine.alert_state("AAPL", "aapl-target")["state"] = DONE
    assert c.can_rearm("AAPL", "aapl-target") is True


def test_m12_preserve_future_custom_expiry_and_update_stock_tick_none_and_pct_reregister(tmp_path):
    from models import DONE, EXPIRED, WAIT_CROSS

    c, _, _ = make(tmp_path)
    future_iso = (T0 + timedelta(days=5)).isoformat()
    past_iso = (T0 - timedelta(days=1)).isoformat()

    # 1. Still-valid future custom expiration is preserved by rearm_alert() and toggle_alert()
    fut_alert = al("fut", "greater_than", "205", trigger="once", expiration="custom", expires_at=future_iso)
    past_alert = al("past", "greater_than", "205", trigger="once", expiration="custom", expires_at=past_iso)
    s = copy.deepcopy(c.stock("AAPL"))
    s.alerts.extend([fut_alert, past_alert])
    c.update_stock(s)

    assert c.engine.alert_state("AAPL", "fut")["state"] == "ARMED"
    assert c.engine.alert_state("AAPL", "past")["state"] == EXPIRED  # tick is None still ran expiry check!

    c.engine.alert_state("AAPL", "fut")["state"] = DONE
    assert c.rearm_alert("AAPL", "fut", now=T0) is True
    rearmed_fut = next(a for a in c.stock("AAPL").alerts if a.id == "fut")
    assert rearmed_fut.expiration == "custom" and rearmed_fut.expires_at == future_iso

    c.engine.alert_state("AAPL", "fut")["state"] = DONE
    c.toggle_alert("AAPL", "fut", True)
    toggled_fut = next(a for a in c.stock("AAPL").alerts if a.id == "fut")
    assert toggled_fut.expiration == "custom" and toggled_fut.expires_at == future_iso

    # Expired custom expiration resets to open_ended on rearm
    assert c.rearm_alert("AAPL", "past", now=T0) is True
    rearmed_past = next(a for a in c.stock("AAPL").alerts if a.id == "past")
    assert rearmed_past.expiration == "open_ended" and rearmed_past.expires_at is None

    # 2. Unchanged % alert is re-registered when stock.trade or stock.category changes
    c2, _, _ = make(tmp_path / "pct_rereg")
    feed(c2, T0, AAPL=("205.00", "198.00"))
    s2 = copy.deepcopy(c2.stock("AAPL"))
    # buy_price=200 -> +5% target is 210 (not met at 205)
    s2.alerts = [al("pct1", "greater_than", "5", condition_mode="pct", trigger="once")]
    c2.update_stock(s2)
    assert c2.engine.alert_state("AAPL", "pct1")["state"] == "ARMED"

    # Lower buy_price to 190 -> +5% target is 199.50 (already met by tick=205)
    s2_edit = copy.deepcopy(c2.stock("AAPL"))
    s2_edit.trade = TradeInfo(buy_price=Dc("190.00"), shares=Dc("10"))
    c2.update_stock(s2_edit, {"pct1": "wait_cross"})
    assert c2.engine.alert_state("AAPL", "pct1")["state"] == WAIT_CROSS


def test_l3_zero_price_ticks_do_not_update_heartbeat_and_stale_source_generic(tmp_path):
    c, rec, _ = make(tmp_path)
    feed(c, T0, AAPL=("200", "198"))
    assert c.last_heartbeat_at == T0
    assert c.feed.last_success == T0

    t1 = T0 + timedelta(seconds=30)
    feed(c, t1, AAPL=("0", "198"))
    assert c.last_heartbeat_at == T0
    assert c.feed.last_success == T0

    # Generic provider without .name attribute falls back to "feed" (not "finnhub")
    class _NamelessProvider:
        pass

    c_gen, rec_gen, _ = make(tmp_path / "gen", provider=_NamelessProvider())
    feed(c_gen, T0, AAPL=("200", "198"))
    c_gen.housekeeping(T0 + timedelta(seconds=181))
    assert len(rec_gen.notes) == 1
    assert rec_gen.notes[0].headline.source == "feed"


def test_l16_controller_has_no_notices_and_row_view_has_no_zone_tag(tmp_path):
    c, _, _ = make(tmp_path)
    assert not hasattr(c, "notices")
    c.on_invalid_key(1, 401, T0)
    c.on_error("auth", "bad key", T0)
    assert not hasattr(c, "notices")
    rv = c.row_views(T0)[0]
    assert not hasattr(rv, "zone_tag")


def test_c1_poll_jitter_does_not_trigger_spurious_offline_catchup(tmp_path):
    from models import Watchlist

    class _CountingProv(MockProvider):
        def __init__(self):
            super().__init__({"AAPL": [200, 201, 202]})
            self.bar_calls = 0

        def fetch_intraday_bars(self, symbols, since, until):
            self.bar_calls += 1
            return {}

    st = Store(tmp_path)
    st.save_watchlist(Watchlist(symbols=[StockConfig("AAPL", "BUY", alerts=[al("a1", "greater_than", "250")])]), Config())
    prov = _CountingProv()
    cfg = Config(poll_seconds=60)
    c = AppController(cfg, st, prov, Rec(), now_fn=lambda: T0)

    # Initial poll sets last_active_at via housekeeping
    c.on_ticks([tick("200", "AAPL", T0, "198")], T0)
    c.housekeeping(T0)
    # 25s housekeeping keeps last_active_at fresh; even a +62s poll (without housekeeping) must NOT catch up
    t_jitter = T0 + timedelta(seconds=62)
    c.on_ticks([tick("201", "AAPL", t_jitter, "198")], t_jitter)
    assert prov.bar_calls == 0

    # Housekeeping at +25s updates last_active_at
    c.housekeeping(t_jitter + timedelta(seconds=26))
    assert c.engine.state["last_active_at"] == (t_jitter + timedelta(seconds=26)).astimezone(timezone.utc).isoformat()

    # Genuine >90s gap triggers catch-up on on_ticks
    t_wake = t_jitter + timedelta(seconds=125)
    c.on_ticks([tick("202", "AAPL", t_wake, "198")], t_wake)
    assert prov.bar_calls == 1


def test_session_alert_settings_persistence_and_transitions(tmp_path):
    from market_clock import ET
    from models import Watchlist

    # Fake notifier capturing notify_session_transition calls without Inbox/log side effects
    class _BellNotifier(Rec):
        def __init__(self):
            super().__init__()
            self.bells = []

        def notify_session_transition(self, title, body, *, chime=False, toast=False, now=None):
            self.bells.append((title, body, chime, toast, now))
            return True

    st = Store(tmp_path)
    cfg = Config()
    st.save_watchlist(Watchlist(symbols=[StockConfig("AAPL", "BUY", alerts=[al("a1", "greater_than", "250")])]), cfg)
    bell = _BellNotifier()
    c = AppController(cfg, st, MockProvider({"AAPL": [200]}), bell, polling_enabled=False, now_fn=lambda: T0)

    # Defaults: off, scope='rh', chime=True, notification=True
    assert c.get_session_alert_settings() == {
        "enabled": False, "scope": "rh", "chime": True, "notification": True
    }

    # Normal trading day timestamps (Monday 2026-03-02 ET)
    t_closed = datetime(2026, 3, 2, 3, 55, tzinfo=ET).astimezone(timezone.utc)
    t_pre = datetime(2026, 3, 2, 4, 5, tzinfo=ET).astimezone(timezone.utc)
    t_reg = datetime(2026, 3, 2, 9, 31, tzinfo=ET).astimezone(timezone.utc)
    t_aft = datetime(2026, 3, 2, 16, 1, tzinfo=ET).astimezone(timezone.utc)
    t_end = datetime(2026, 3, 2, 20, 1, tzinfo=ET).astimezone(timezone.utc)

    # When disabled, zero bells fire across full day transitions
    for ts in (t_closed, t_pre, t_reg, t_aft, t_end):
        c.housekeeping(ts)
    assert bell.bells == []

    # Enable rh scope with chime only, verify persistence across restart
    saved = c.set_session_alert_settings(enabled=True, scope="rh", chime=True, notification=False)
    assert saved == {"enabled": True, "scope": "rh", "chime": True, "notification": False}

    st2 = Store(tmp_path)
    bell2 = _BellNotifier()
    c2 = AppController(cfg, st2, MockProvider({"AAPL": [200]}), bell2, polling_enabled=False, now_fn=lambda: t_closed)
    assert c2.get_session_alert_settings() == saved

    # First housekeeping establishes initial session (no alert on startup)
    c2.housekeeping(t_closed)
    assert bell2.bells == []
    # PH open is skipped under scope='rh'
    c2.housekeeping(t_pre)
    assert bell2.bells == []
    # RH open and RH close (REGULAR -> AFTER) fire
    c2.housekeeping(t_reg)
    c2.housekeeping(t_aft)
    # Final CLOSED after AH is skipped under scope='rh'
    c2.housekeeping(t_end)
    assert [b[0] for b in bell2.bells] == ["US Regular Market Open (RH)", "US Regular Market Closed"]
    assert all(b[2] is True and b[3] is False for b in bell2.bells)

    # Verify early close REGULAR -> CLOSED also triggers RH close under scope='rh'
    t_bf_reg = datetime(2026, 11, 27, 12, 59, tzinfo=ET).astimezone(timezone.utc)
    c2._last_session = None
    c2.housekeeping(t_bf_reg)
    c2._maybe_notify_session_transition(c2._last_session, Session.CLOSED, t_bf_reg)
    assert bell2.bells[-1][0] == "US Regular Market Closed"

    # Enable scope='all' -> all 4 transitions fire
    c2.set_session_alert_settings(enabled=True, scope="all", chime=True, notification=True)
    bell2.bells.clear()
    c2._last_session = None
    c2.housekeeping(t_closed)
    c2.housekeeping(t_pre)
    c2.housekeeping(t_reg)
    c2.housekeeping(t_aft)
    c2.housekeeping(t_end)
    assert [b[0] for b in bell2.bells] == [
        "US Pre-Market Open (PH)",
        "US Regular Market Open (RH)",
        "US After-Hours Started (AH)",
        "US Market Closed",
    ]
    assert c2.unacked_summary() == {"total": 0, "offline": 0, "live": 0}
    assert st2.read_alert_log() == []

    # on_wake syncs _last_session so sleeping from RH to CLOSED does not fire a stale bell
    bell2.bells.clear()
    c2._last_session = Session.REGULAR
    c2.on_wake(t_end)
    c2.housekeeping(t_end)
    assert bell2.bells == []


def test_bootstrap_windows_shortcuts_skips_demo_and_datadir_and_runs_once(tmp_path, monkeypatch):
    import main
    from models import Watchlist
    from types import SimpleNamespace
    from tools import startup_shortcut

    calls = []
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(startup_shortcut, "ensure_default_shortcuts", lambda: (calls.append(1), {"startup": True, "launch_hotkey": True})[1])

    st = Store(tmp_path)
    cfg = Config()
    st.save_watchlist(Watchlist(symbols=[]), cfg)
    c = AppController(cfg, st, MockProvider({}), Rec(), run_call=lambda w, cb: cb(w(), None), now_fn=lambda: T0)

    # Skips demo and --data-dir
    main._bootstrap_windows_shortcuts(c, SimpleNamespace(demo=True), SimpleNamespace(data_dir=None))
    main._bootstrap_windows_shortcuts(c, SimpleNamespace(demo=False), SimpleNamespace(data_dir=str(tmp_path)))
    assert calls == [] and not c.shortcuts_bootstrapped()

    # Runs once on live first run and marks shortcuts_bootstrapped in state.json
    main._bootstrap_windows_shortcuts(c, SimpleNamespace(demo=False), SimpleNamespace(data_dir=None))
    assert calls == [1] and c.shortcuts_bootstrapped() is True
    assert Store(tmp_path).load_state()["shortcuts_bootstrapped"] is True

    # Does not run again once bootstrapped
    main._bootstrap_windows_shortcuts(c, SimpleNamespace(demo=False), SimpleNamespace(data_dir=None))
    assert calls == [1]


def test_widget_position_persistence_and_reset(tmp_path):
    from models import Watchlist

    st = Store(tmp_path)
    cfg = Config()
    st.save_watchlist(Watchlist(symbols=[]), cfg)
    c1 = AppController(cfg, st, MockProvider({}), Rec(), now_fn=lambda: T0)
    assert c1.get_widget_position() is None

    assert c1.set_widget_position(-1200, 140) == (-1200, 140)
    assert st.load_state()["widget_position"] == {"pos_x": -1200, "pos_y": 140}

    c2 = AppController(cfg, Store(tmp_path), MockProvider({}), Rec(), now_fn=lambda: T0)
    assert c2.get_widget_position() == (-1200, 140)

    c2.reset_widget_position()
    assert c2.get_widget_position() is None
    assert "widget_position" not in Store(tmp_path).load_state()
    c3 = AppController(cfg, Store(tmp_path), MockProvider({}), Rec(), now_fn=lambda: T0)
    assert c3.get_widget_position() is None


def test_throttled_state_saves_flush_on_alerts_interval_and_shutdown(tmp_path, monkeypatch):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    save_calls = []
    orig_save = st.save_state
    monkeypatch.setattr(st, "save_state", lambda state: (save_calls.append(len(save_calls) + 1), orig_save(state))[1])

    c = AppController(Config(), st, MockProvider({}), Rec(st), now_fn=lambda: T0)

    # First tick at T0 saves initial session/state
    feed(c, T0, AAPL=("200.00", "198.00"))
    assert len(save_calls) == 1 and c._state_dirty is False

    # 5 routine price ticks within 30s (no alert) -> 0 SSD writes
    for sec, px in ((4, "200.50"), (8, "201.00"), (12, "201.25"), (16, "201.50"), (20, "201.75")):
        feed(c, T0 + timedelta(seconds=sec), AAPL=(px, "198.00"))
    assert len(save_calls) == 1 and c._state_dirty is True

    # Alert trigger at +24s writes state.json immediately
    feed(c, T0 + timedelta(seconds=24), AAPL=("212.00", "198.00"))
    assert len(save_calls) == 2 and c._state_dirty is False

    # Routine tick at +28s is skipped, then +60s (>= 30s elapsed) flushes periodically
    feed(c, T0 + timedelta(seconds=28), AAPL=("212.50", "198.00"))
    assert len(save_calls) == 2 and c._state_dirty is True
    feed(c, T0 + timedelta(seconds=60), AAPL=("213.00", "198.00"))
    assert len(save_calls) == 3 and c._state_dirty is False

    # Routine tick at +64s is buffered in memory, then mark_shutdown flushes it unconditionally
    feed(c, T0 + timedelta(seconds=64), AAPL=("213.75", "198.00"))
    assert len(save_calls) == 3 and c._state_dirty is True
    c.mark_shutdown(T0 + timedelta(seconds=65))
    assert len(save_calls) == 4 and c._state_dirty is False
    assert Store(tmp_path).load_state()["last_regular"]["AAPL"]["price"] == "213.75"


def test_ws_streaming_preference_seed_tick_and_live_ws_tooltip(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    c = AppController(Config(), st, MockProvider({}), Rec(st), now_fn=lambda: T0)

    # Default enabled is True; toggles persist and fire callback
    assert c.get_ws_streaming_enabled() is True
    cb_calls = []
    sym_calls = []
    c.on_ws_setting_changed = cb_calls.append
    c.on_symbols_changed = lambda: sym_calls.append(1)

    assert c.set_ws_streaming_enabled(False) is False
    assert st.load_state()["ws_streaming"] is False
    assert cb_calls == [False]

    c2 = AppController(Config(), Store(tmp_path), MockProvider({}), Rec(st), now_fn=lambda: T0)
    assert c2.get_ws_streaming_enabled() is False

    from dataclasses import replace

    # Seed tick builds from state on cold start (same ET day) & never bleeds prior-day AH/PH/prev_close
    c.on_ticks([replace(tick("205.00", "AAPL", T0, prev_close="198.00"), pre_price=Dc("201.00"), ah_price=Dc("206.50"))], T0)
    c.mark_shutdown(T0 + timedelta(seconds=5))
    c3 = AppController(Config(), Store(tmp_path), MockProvider({}), Rec(st), now_fn=lambda: T0)
    seed_same = c3.seed_tick_for("AAPL")
    assert seed_same is not None and seed_same.price == Dc("205.00")
    assert seed_same.prev_close == Dc("198.00") and seed_same.pre_price == Dc("201.00") and seed_same.ah_price is None

    c_next_day = AppController(
        Config(), Store(tmp_path), MockProvider({}), Rec(st),
        now_fn=lambda: T0 + timedelta(days=1),
    )
    seed_next = c_next_day.seed_tick_for("AAPL")
    assert seed_next is not None and seed_next.price == Dc("205.00")
    assert seed_next.prev_close is None and seed_next.pre_price is None and seed_next.ah_price is None

    # Alert edits do NOT invoke on_symbols_changed; only add_stock / remove_stock do
    c.save_alert("AAPL", al("ws-extra", "greater_than", "250.00"))
    c.toggle_alert("AAPL", "ws-extra", False)
    c.delete_alert("AAPL", "ws-extra")
    assert sym_calls == []
    c.add_stock(StockConfig("MSFT", "WATCH"))
    c.remove_stock("MSFT")
    assert sym_calls == [1, 1]

    # Status strip tooltip reports "Live (WS)" when live WebSocket streaming is active
    class _WsStub:
        def status(self):
            return {"available": True, "enabled": True, "connected": True, "streaming_live": True, "subscribed": 2, "active_key_num": 1}
    c.ws_stream = _WsStub()
    assert c.is_ws_streaming_live() is True
    strip = c.status_strip(T0)
    assert strip.heartbeat_tooltip == "Live (WS), updated 0s ago"
