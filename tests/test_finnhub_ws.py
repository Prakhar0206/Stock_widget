"""Unit & lifecycle tests for FinnhubWebSocketStream (no live network)."""
import json
import queue
import threading
from datetime import datetime, timezone
from decimal import Decimal as Dc

from models import PriceTick
from providers.finnhub_ws import FinnhubWebSocketStream, WS_MAX_SYMBOLS, is_valid_ws_trade

NOW = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)


def _seed(sym: str, price: str = "200.00", pc: str = "195.00", pre: str = "197.00", ah: str = "201.00") -> PriceTick:
    return PriceTick(
        symbol=sym,
        price=Dc(price),
        prev_close=Dc(pc),
        change=Dc(price) - Dc(pc),
        change_pct=None,
        day_high=Dc("202.00"),
        day_low=Dc("194.00"),
        provider_time=NOW,
        fetched_at=NOW,
        source="finnhub",
        pre_price=Dc(pre),
        reg_price=Dc(price),
        ah_price=Dc(ah),
    )


def test_ws_condition_filter_blocks_form_t_stale_and_extreme_odd_lots_but_allows_normal_trades():
    # Normal trades & ordinary condition codes accepted
    assert is_valid_ws_trade(Dc("200.50"), [], Dc("200.00")) is True
    assert is_valid_ws_trade(Dc("200.50"), ["1"], Dc("200.00")) is True
    assert is_valid_ws_trade(Dc("202.00"), ["37"], Dc("200.00")) is True   # 1% odd-lot ok

    # Form T (12), Extended/Out-of-seq (29/32), VWAP (10), Prior ref (22) rejected
    for code in ("2", "7", "10", "12", "13", "20", "21", "22", "29", "32", "33", "38", "41"):
        assert is_valid_ws_trade(Dc("200.50"), [code], Dc("200.00")) is False

    # Extreme odd-lot spike (>5% jump on condition '37') rejected
    assert is_valid_ws_trade(Dc("220.00"), ["37"], Dc("200.00")) is False
    assert is_valid_ws_trade(Dc("185.00"), ["37"], Dc("200.00")) is False


def test_ws_coalescing_preserves_seed_prev_close_ph_ah_and_day_extremes():
    q = queue.Queue()
    seeds = {"AAPL": _seed("AAPL")}
    ws = FinnhubWebSocketStream(
        lambda: ["SECRET_KEY_1"],
        lambda: ["AAPL"],
        lambda s: seeds.get(s),
        lambda: True,
        q,
        now_fn=lambda: NOW,
    )

    msg = json.dumps({
        "type": "trade",
        "data": [
            {"s": "AAPL", "p": 203.50, "t": 1760454001000, "v": 100, "c": ["1"]},
            {"s": "AAPL", "p": 260.00, "t": 1760454001100, "v": 10, "c": ["12"]},    # Form T ignored
            {"s": "AAPL", "p": 190.00, "t": 1760454001200, "v": 5, "c": ["37"]},     # extreme odd-lot ignored
            {"s": "AAPL", "p": 205.25, "t": 1760454001500, "v": 50, "c": []},        # new day high
            {"s": "AAPL", "p": 204.00, "t": 1760454001900, "v": 75, "c": None},      # closing print of 1s batch
            {"s": "MSFT", "p": 410.00, "t": 1760454001900, "v": 10, "c": []},        # unsubscribed ignored
        ],
    })
    assert ws.ingest_raw_message(msg) == 3

    batch = ws.flush_once()
    assert len(batch) == 1
    t = batch[0]
    assert t.symbol == "AAPL"
    assert t.price == Dc("204.00")
    assert t.prev_close == Dc("195.00")
    assert t.pre_price == Dc("197.00")
    assert t.ah_price == Dc("201.00")
    assert t.reg_price == Dc("204.00")
    assert t.day_high == Dc("205.25")
    assert t.day_low == Dc("194.00")
    assert t.source == "finnhub_ws"
    assert t.change == Dc("9.00")

    queued = q.get_nowait()
    assert queued[0] == "ticks" and queued[1][0].price == Dc("204.00")
    assert ws.flush_once() == []


def test_ws_dynamic_subscribe_unsubscribe_50_symbol_cap_and_no_key_leak():
    q = queue.Queue()
    syms = ["AAPL", "NVDA"]
    secret = "SUPER_SECRET_WS_KEY"

    class _FakeWS:
        def __init__(self):
            self.sent = []
            self.closed = False

        def send(self, txt):
            self.sent.append(json.loads(txt))

        def close(self):
            self.closed = True

    ws = FinnhubWebSocketStream(
        lambda: [secret],
        lambda: syms,
        lambda _s: None,
        lambda: True,
        q,
    )
    fake = _FakeWS()
    ws._ws = fake
    ws._connected = True

    assert secret not in repr(ws)
    ws.sync_symbols()
    assert fake.sent == [
        {"type": "subscribe", "symbol": "AAPL"},
        {"type": "subscribe", "symbol": "NVDA"},
    ]
    assert ws.is_streaming_live() is True

    # Removing AAPL and adding MSFT sends unsubscribe + subscribe
    fake.sent.clear()
    syms[:] = ["NVDA", "MSFT"]
    ws.sync_symbols()
    assert fake.sent == [
        {"type": "unsubscribe", "symbol": "AAPL"},
        {"type": "subscribe", "symbol": "MSFT"},
    ]

    # Exceeding 50 symbols marks streaming_live False so REST stays at full adaptive speed
    syms[:] = [f"S{i}" for i in range(WS_MAX_SYMBOLS + 1)]
    assert ws.is_streaming_live() is False


def test_ws_lifecycle_connect_disconnect_fallback_and_rh_gate():
    q = queue.Queue()
    rh = [True]
    disconnects = []
    created = []
    ready_evt = threading.Event()
    close_evt = threading.Event()

    class _ManagedFakeWS:
        def __init__(self, url, on_open=None, on_message=None, on_error=None, on_close=None):
            self.url = url
            self.on_open = on_open
            self.on_message = on_message
            self.on_error = on_error
            self.on_close = on_close
            self.sent = []
            self.closed = False
            created.append(self)

        def send(self, txt):
            self.sent.append(json.loads(txt))

        def run_forever(self, **kw):
            if self.on_open:
                self.on_open(self)
            ready_evt.set()
            close_evt.wait(timeout=2.0)
            if self.on_close:
                self.on_close(self, 1000, "bye")

        def close(self):
            self.closed = True
            close_evt.set()

    ws = FinnhubWebSocketStream(
        lambda: ["WS_KEY_1"],
        lambda: ["AAPL"],
        lambda s: _seed(s),
        lambda: rh[0],
        q,
        flush_interval_s=0.05,
        on_disconnect=lambda: disconnects.append(1),
        ws_factory=lambda url, **kw: _ManagedFakeWS(url, **kw),
    )
    ws.start()
    try:
        assert ready_evt.wait(timeout=1.5)
        assert ws.is_streaming_live() is True
        assert created[0].sent == [{"type": "subscribe", "symbol": "AAPL"}]

        # Deliver trade frame -> flushed onto queue within ~0.2s
        created[0].on_message(created[0], json.dumps({
            "type": "trade",
            "data": [{"s": "AAPL", "p": 206.0, "t": 1760454002000, "c": []}],
        }))
        msg = q.get(timeout=1.5)
        assert msg[0] == "ticks" and msg[1][0].price == Dc("206.0")

        # Leaving Regular Hours closes the WebSocket cleanly and notifies fallback callback once
        rh[0] = False
        deadline = threading.Event()
        for _ in range(40):
            if disconnects:
                break
            deadline.wait(0.05)
        assert disconnects == [1]
        assert ws.is_streaming_live() is False
    finally:
        ws.stop()
