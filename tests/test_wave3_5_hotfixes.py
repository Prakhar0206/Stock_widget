"""Regression tests for Wave 3.5 hotfixes (audit regressions, adaptive budget math, launcher & UI)."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_core import AppController
from config import MAX_CALLS_PER_MIN, Config, adaptive_poll_seconds
import engine as engine_mod
import main as main_mod
from market_clock import Session
from models import (
    Alert,
    AlertEvent,
    CustomNotification,
    OHLCBar,
    PriceTick,
    StockConfig,
    TradeInfo,
    ValidationError,
    Watchlist,
)
from notifier import Notifier, NullBackends, WindowsBackends
from providers.base import MalformedResponse, RateLimited
from providers.finnhub import FinnhubProvider
from scheduler import STATUS_POLL_S, WS_REST_RECONCILE_S, Scheduler
from store import Store
from ui.common import StockRowPopover
from ui.editor import AddStockDialog, AlertDialog, _fmt_plain_dec
from ui.help import HelpDialog
from ui.popup import AlertPopup
from ui.settings import SettingsDialog
from ui.widget import WidgetView
from watchlist import parse_alert, parse_watchlist


T_REG = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)      # 10:30 ET (Mon, EDT)
T_PRE = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)       # 08:00 ET
T_AFTER = datetime(2026, 6, 15, 20, 5, tzinfo=timezone.utc)     # 16:05 ET
T_CLOSED_AM = datetime(2026, 6, 16, 6, 0, tzinfo=timezone.utc)  # 02:00 ET (Tue, CLOSED)


class _FakeClock:
    def __init__(self, now: datetime = T_REG):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _FakeTimers:
    def __init__(self):
        self._next = 0
        self.jobs: dict[int, tuple[int, object]] = {}

    def schedule(self, ms: int, fn):
        self._next += 1
        self.jobs[self._next] = (ms, fn)
        return self._next

    def cancel(self, handle) -> None:
        self.jobs.pop(handle, None)


class _FakeBackends(NullBackends):
    def __init__(self):
        self.toasts = []
        self.beeps = []
        self.popups = []

    def toast(self, text, stay, silent=True):
        self.toasts.append((text, stay, silent))

    def beep(self, tone):
        self.beeps.append(tone)

    def popup_show(self, text, priority, seconds, on_ack):
        self.popups.append((text, priority, seconds, on_ack))


class _FakeLayer:
    def __init__(self):
        self.look = {}
        self.interactive = False
        self.hidden = False
        self.peeking = False
        self.positions = []
        self.on_dpi_change = None

    def fit(self, _w, _h):
        pass

    def set_interactive(self, on):
        self.interactive = bool(on)

    def set_hidden(self, on):
        self.hidden = bool(on)

    def set_position(self, x, y):
        self.positions.append(("set", int(x), int(y)))
        self.look["pos_x"], self.look["pos_y"] = int(x), int(y)
        return int(x), int(y)

    def move_to(self, x, y):
        self.positions.append(("move", int(x), int(y)))

    def apply_look(self, look):
        self.look.update(look)


class _DummyProvider:
    name = "finnhub"
    key_count = 1
    trading_periods = None

    def __init__(self):
        self.pruned = []

    def fetch_quotes(self, symbols, session=None):
        return []

    def fetch_market_status(self):
        return {"isOpen": True, "holiday": None, "session": "regular"}

    def prune_caches(self, active_symbols=None):
        self.pruned.append(set(active_symbols or ()))


def _make_ctrl(tmp_path: Path, *, cfg: Config | None = None, wl: Watchlist | None = None, clock=None, provider=None):
    cfg = cfg or Config(extended_hours=True)
    wl = wl or Watchlist(symbols=[StockConfig("AAPL", "HOLD", "Apple", False, None, [])])
    clock = clock or _FakeClock()
    st = Store(tmp_path)
    st.save_watchlist(wl, cfg)
    backends = _FakeBackends()
    timers = _FakeTimers()
    notifier = Notifier(cfg, backends, timers, clock)
    prov = provider or _DummyProvider()
    ctrl = AppController(cfg, st, prov, notifier, now_fn=clock)
    return ctrl, st, notifier, backends, prov


@pytest.fixture
def tk_root():
    if not os.environ.get("DISPLAY") and os.name != "nt":
        pytest.skip("needs a display")
    last_err = None
    root = None
    for _ in range(5):
        try:
            root = tk.Tk()
            root.withdraw()
            break
        except tk.TclError as exc:
            last_err = exc
            time.sleep(0.1)
    if root is None:
        pytest.skip(f"Tk init failed: {last_err}")
    try:
        yield root
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


# ------------------------------------------------------------------ 1. main.py & scheduler.py
def test_main_imports_threading_and_splits_early_redaction_keys():
    assert hasattr(main_mod, "threading")
    src = Path(main_mod.__file__).read_text(encoding="utf-8")
    assert "sched.cfg = ctrl.cfg" in src
    assert "_split_keys(raw_ak)" in src


def test_scheduler_adaptive_budget_math_and_ws_reconcile_floor():
    # Adaptive status polling must throttle to STATUS_POLL_S so all (stocks, keys) stay <= 48 * keys/min
    for keys in (1, 2, 3, 4):
        for stocks in range(1, 51):
            interval = adaptive_poll_seconds(stocks, keys, session="REGULAR")
            status_per_min = 60.0 / STATUS_POLL_S
            total_cpm = (stocks * 60.0 / interval) + status_per_min
            assert total_cpm <= MAX_CALLS_PER_MIN * keys, (
                f"Over budget for stocks={stocks}, keys={keys}: interval={interval}s, cpm={total_cpm:.2f}"
            )

    # Verify scheduler actually skips status call on poll #2 when interval=16s (>=15s) and adaptive=True
    class _CountingProv:
        key_count = 1
        usable_key_count = lambda self: 1
        trading_periods = None
        current_session = "REGULAR"

        def __init__(self):
            self.status_calls = 0

        def fetch_quotes(self, symbols, session=None):
            return [
                PriceTick(s, Decimal("100"), Decimal("99"), None, None, None, None, T_REG, T_REG, "finnhub")
                for s in symbols
            ]

        def fetch_market_status(self):
            self.status_calls += 1
            return {"isOpen": True, "holiday": None, "session": "regular"}

    clock = _FakeClock(T_REG)
    prov = _CountingProv()
    syms = [f"S{i}" for i in range(12)]
    cfg = Config(poll_seconds=60, adaptive_polling=True, extended_hours=True)
    sched = Scheduler(prov, lambda: syms, queue.Queue(), cfg, now_fn=clock, jitter_fn=lambda: 0.0, epoch_fn=lambda: clock.now.timestamp())
    sched.poll_once()
    assert prov.status_calls == 1
    clock.now += timedelta(seconds=16)
    sched.poll_once()
    assert prov.status_calls == 1  # throttled even though interval == 16s (>= 15s)
    clock.now += timedelta(seconds=61)
    sched.poll_once()
    assert prov.status_calls == 2

    # Non-adaptive poll_seconds=90 with 48 stocks on 1 key + live WS must NOT shrink to 60s / BudgetError
    syms48 = [f"T{i}" for i in range(48)]
    q2 = queue.Queue()
    cfg90 = Config(poll_seconds=90, adaptive_polling=False, max_symbols=50, extended_hours=True)
    sched90 = Scheduler(
        _CountingProv(), lambda: syms48, q2, cfg90,
        now_fn=lambda: T_REG, jitter_fn=lambda: 0.0, epoch_fn=lambda: T_REG.timestamp(),
        ws_live_fn=lambda: True,
    )
    sched90.poll_once()
    assert sched90._completed_polls == 1
    assert sched90.effective_poll_seconds(48, Session.REGULAR) == 90
    sched90.poll_once()
    assert sched90.current_poll_seconds == 90
    items = []
    while not q2.empty():
        items.append(q2.get_nowait())
    assert not any(m[0] == "error" and m[1] == "budget" for m in items)
    assert WS_REST_RECONCILE_S == 60


# ------------------------------------------------------------------ 2. engine.py regressions
def test_engine_no_tick2_scope_leak_no_closed_prev_close_date_and_sorted_history():
    cfg = Config(extended_hours=True)
    eng = engine_mod.AlertEngine(cfg, {})
    a_ext = Alert(id="a1", operator="crossing_up", value=Decimal("110"), session_scope="extended", priority="MEDIUM")
    st = StockConfig(symbol="NEW", category="WATCH", alerts=[a_ext])
    t1 = PriceTick("NEW", Decimal("100"), Decimal("100"), None, None, None, None, T_REG, T_REG, "finnhub")
    t2 = PriceTick("NEW", Decimal("105"), Decimal("100"), None, None, None, None, T_REG + timedelta(minutes=1), T_REG + timedelta(minutes=1), "finnhub")
    t3 = PriceTick("NEW", Decimal("120"), Decimal("100"), None, None, None, None, T_AFTER, T_AFTER, "finnhub")

    eng.process_tick(st, t1, t1.fetched_at, Session.REGULAR)
    eng.process_tick(st, t2, t2.fetched_at, Session.REGULAR)
    assert "extended" not in eng.runtime("NEW").prev_price_by_scope
    assert eng.process_tick(st, t3, t3.fetched_at, Session.AFTER) == []

    # Session.CLOSED must NOT stamp Tuesday's prev_close_date on Friday's close
    t_closed = PriceTick("OLD", Decimal("98"), Decimal("95"), None, None, None, None, T_CLOSED_AM, T_CLOSED_AM, "finnhub")
    st_old = StockConfig(symbol="OLD", category="WATCH", alerts=[])
    eng.process_tick(st_old, t_closed, T_CLOSED_AM, Session.CLOSED)
    assert eng.sym_state("OLD").get("prev_close_date") is None

    # Out-of-order older catch-up bar inserted after live ticks must stay sorted so moving_up fires
    a_mov = Alert(id="m1", operator="moving_up", value=Decimal("5"), window_min=5, session_scope="regular", priority="MEDIUM")
    st_mov = StockConfig(symbol="MOV", category="WATCH", alerts=[a_mov])
    rt_m = eng.runtime("MOV")
    eng._record_history(rt_m, T_REG + timedelta(seconds=5), Decimal("100"), Session.REGULAR)
    eng._record_history(rt_m, T_REG + timedelta(seconds=10), Decimal("101"), Session.REGULAR)
    eng._record_history(rt_m, T_REG - timedelta(minutes=5), Decimal("99"), Session.REGULAR)  # out-of-order
    assert [ts for ts, _ in rt_m.history] == sorted(ts for ts, _ in rt_m.history)
    t_jump = PriceTick("MOV", Decimal("110"), Decimal("100"), None, None, None, None, T_REG + timedelta(seconds=30), T_REG + timedelta(seconds=30), "finnhub")
    evs = eng.process_tick(st_mov, t_jump, t_jump.fetched_at, Session.REGULAR)
    assert len(evs) == 1 and evs[0].alert_id == "m1"


# ------------------------------------------------------------------ 3. providers/finnhub.py
def test_finnhub_no_ah_leak_in_pre_5xx_over_429_and_yahoo_pool_close(monkeypatch):
    # 3a. Prior-day AH must NOT leak into PRE even when currentTradingPeriod.post matches Monday
    mon_reg_s = int(datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc).timestamp())
    mon_reg_e = int(datetime(2026, 6, 15, 20, 0, tzinfo=timezone.utc).timestamp())
    mon_post_s = mon_reg_e
    mon_post_e = int(datetime(2026, 6, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    mon_pre_s = int(datetime(2026, 6, 15, 8, 0, tzinfo=timezone.utc).timestamp())
    mon_pre_e = mon_reg_s
    payload = {
        "chart": {
            "result": [{
                "meta": {
                    "exchangeTimezoneName": "America/New_York",
                    "regularMarketPrice": 200.0,
                    "regularMarketTime": mon_reg_e - 60,
                    "preMarketPrice": 199.0,
                    "preMarketTime": mon_pre_s + 60,
                    "postMarketPrice": 201.75,
                    "postMarketTime": mon_post_s + 60,
                    "currentTradingPeriod": {
                        "pre": {"start": mon_pre_s, "end": mon_pre_e},
                        "regular": {"start": mon_reg_s, "end": mon_reg_e},
                        "post": {"start": mon_post_s, "end": mon_post_e},
                    },
                },
                "timestamp": [mon_pre_s + 60, mon_reg_s + 60, mon_post_s + 60],
                "indicators": {
                    "quote": [{
                        "open": [199.0, 200.0, 201.75],
                        "high": [199.5, 200.5, 202.0],
                        "low": [198.5, 199.5, 201.0],
                        "close": [199.0, 200.0, 201.75],
                    }]
                },
            }]
        }
    }

    class _Resp:
        status_code = 200
        text = json.dumps(payload)

    fp = FinnhubProvider(["k1", "k2"], sleep_fn=lambda _s: None, internet_check_fn=lambda: True)
    try:
        fp._uses_real_http = True
        monkeypatch.setattr(fp._yahoo_s, "get", lambda *a, **kw: _Resp())
        ext = fp._fetch_yahoo_extended("AAPL", session="PRE")
        assert ext is not None
        assert ext["pre_price"] is None
        assert ext["ah_price"] is None

        # 3b. _exhausted keeps HTTP 5xx over 429 cooldown so multi-key Yahoo fallback triggers
        fp.quarantined_until["k1"] = fp._clock() + 60.0
        fp._server_down = True
        res_exc = fp._exhausted(RateLimited("HTTP 503"))
        assert "HTTP 503" in str(res_exc)
    finally:
        fp.close()

    # 3c. Post-close _get_yahoo_pool returns None instead of leaking a new pool
    assert fp._get_yahoo_pool() is None
    ticks = [PriceTick("A", Decimal("10"), None, None, None, None, None, T_REG, T_REG, "finnhub"),
             PriceTick("B", Decimal("20"), None, None, None, None, None, T_REG, T_REG, "finnhub")]
    assert fp._enrich_ticks_yahoo(ticks, session="REGULAR") == ticks
    assert fp._fetch_yahoo_fallback_ticks(["A", "B"], session="REGULAR") == []


# ------------------------------------------------------------------ 4. notifier.py
def test_notifier_toast_enqueue_does_not_block_on_io_and_offline_preserves_prev_ids():
    wb = WindowsBackends()
    wb._mode = "wt"
    started = threading.Event()
    release = threading.Event()

    def _slow_block(_t, _s, _sil=True):
        with wb._lock:
            started.set()
            release.wait(2.0)

    wb._toast_blocking = _slow_block
    wb.toast("first", False, True)
    assert started.wait(1.0)
    t0 = time.monotonic()
    wb.toast("second", False, True)
    elapsed = time.monotonic() - t0
    release.set()
    assert elapsed < 0.3

    # Offline summary over active HIGH + later MEDIUM live/system alert keeps live2 and sys count
    cfg = Config()
    n = Notifier(cfg, _FakeBackends(), _FakeTimers(), _FakeClock())
    ev_hi = AlertEvent("AAPL", "a1", "crossing_up", "HOLD", "HIGH", Decimal("200"), T_REG, "finnhub", event_id="live1")
    ev_med = AlertEvent("MSFT", "a2", "crossing_up", "HOLD", "MEDIUM", Decimal("300"), T_REG, "finnhub", event_id="live2")
    ev_sys = AlertEvent("FEED", "feed-stale", "feed_stale", "RISK", "MEDIUM", Decimal(0), T_REG, "finnhub", event_id="sys1")
    ev_off = AlertEvent("OFFLINE", "offline-summary", "offline_summary", "RISK", "LOW", Decimal(0), T_REG, "yahoo_1m", event_id="off1")
    n.notify(engine_mod.Notification([ev_hi]), now=T_REG)
    n.notify(engine_mod.Notification([ev_med, ev_sys]), now=T_REG)
    assert "live2" in n._latest["live_event_ids"]
    assert n._latest["system_event_count"] == 1
    n.notify(engine_mod.Notification([ev_off]), now=T_REG)
    assert "live1" in n._latest["live_event_ids"]
    assert "live2" in n._latest["live_event_ids"]
    assert n._latest["system_event_count"] == 1


# ------------------------------------------------------------------ 5. app_core.py & watchlist/store
def test_app_core_narrow_channel_prox_no_spam_save_alert_eff_pc_ws_rest_guard_catchup_and_naive(tmp_path):
    clock = _FakeClock(T_REG)
    a_chan = Alert(id="c1", operator="exiting_channel", lower=Decimal("100"), upper=Decimal("103"), priority="MEDIUM")
    a_pct = Alert(id="p1", operator="greater_than", condition_mode="pct", pct_base="prev_close", value=Decimal("2"), priority="MEDIUM")
    wl = Watchlist(symbols=[StockConfig("AAPL", "HOLD", "Apple", False, None, [a_chan])])
    cfg = Config(extended_hours=True)
    ctrl, st, _n, backends, prov = _make_ctrl(tmp_path, cfg=cfg, wl=wl, clock=clock)
    ctrl.set_proximity_alert_settings(enabled=True, threshold_pct=2, chime=True, notification=True)

    # Narrow channel $100-$103 @ flat $101.50 (dist=1.5%, thresh=2%) must fire ONCE, never spam
    t_flat = PriceTick("AAPL", Decimal("101.50"), Decimal("100"), None, None, None, None, T_REG, T_REG, "finnhub")
    for i in range(5):
        clock.now = T_REG + timedelta(seconds=i)
        ctrl.on_ticks([t_flat], clock.now)
    assert len(backends.toasts) == 1
    assert len(backends.beeps) == 1

    # save_alert uses effective_prev_close BEFORE _commit (does not write watchlist.json before raising ValueError)
    ss = ctrl.engine.sym_state("AAPL")
    ss["prev_close"] = "100"
    ss["prev_close_date"] = T_REG.astimezone(timezone.utc).strftime("%Y-%m-%d")
    ctrl.rows["AAPL"].tick = PriceTick("AAPL", Decimal("105"), None, None, None, None, None, clock.now, clock.now, "finnhub_ws")
    before_ids = [a.id for a in ctrl.wl.get("AAPL").alerts]
    with pytest.raises(ValueError, match="Fire now or Wait for next cross"):
        ctrl.save_alert("AAPL", a_pct, choice=None)
    assert [a.id for a in ctrl.wl.get("AAPL").alerts] == before_ids

    # WS-vs-REST guard must NOT drop REST official close during AFTER (ms WS vs whole-second REST)
    t_ws = PriceTick("AAPL", Decimal("100.00"), Decimal("99"), None, None, None, None,
                     datetime(2026, 6, 15, 19, 59, 59, 500000, tzinfo=timezone.utc),
                     datetime(2026, 6, 15, 19, 59, 59, 500000, tzinfo=timezone.utc), "finnhub_ws")
    t_rest = PriceTick("AAPL", Decimal("101.20"), Decimal("99"), None, None, None, None,
                       datetime(2026, 6, 15, 19, 59, 59, 0, tzinfo=timezone.utc),
                       datetime(2026, 6, 15, 20, 0, 5, tzinfo=timezone.utc), "finnhub")
    ctrl.rows["AAPL"].tick = t_ws
    ctrl.on_ticks([t_rest], T_AFTER)
    assert ctrl.rows["AAPL"].tick.price == Decimal("101.20")

    # status_strip handles naive datetimes safely
    ctrl.last_heartbeat_at = datetime(2026, 6, 15, 14, 29)
    strip = ctrl.status_strip(datetime(2026, 6, 15, 14, 30))
    assert strip is not None

    # remove_stock calls prune_caches
    ctrl.remove_stock("AAPL")
    assert prov.pruned and prov.pruned[-1] == set()


def test_app_core_catchup_preserves_sleep_during_catchup_and_pending_symbols(tmp_path):
    clock = _FakeClock(T_REG)
    a1 = Alert(id="a1", operator="crossing_up", value=Decimal("200"), priority="MEDIUM")
    a2 = Alert(id="a2", operator="crossing_up", value=Decimal("300"), priority="MEDIUM")
    wl = Watchlist(symbols=[
        StockConfig("AAPL", "HOLD", "Apple", False, None, [a1]),
        StockConfig("MSFT", "HOLD", "Microsoft", False, None, [a2]),
    ])

    class _PartialFailProv(_DummyProvider):
        def fetch_intraday_bars(self, symbols, since, until):
            return {"AAPL": [OHLCBar("AAPL", T_REG - timedelta(minutes=2), Decimal("195"), Decimal("196"), Decimal("194"), Decimal("195"), Decimal("195"), "yahoo_1m")]}

        def get_last_intraday_failed_symbols(self):
            return ["MSFT"]

    ctrl, _st, _n, _b, _p = _make_ctrl(tmp_path, wl=wl, clock=clock, provider=_PartialFailProv())
    callbacks = []
    ctrl.run_call = lambda work, cb: callbacks.append((work, cb))
    ctrl._touch_active(T_REG - timedelta(minutes=10))
    assert ctrl.start_offline_catchup(T_REG, since=T_REG - timedelta(minutes=10)) is True
    # Simulate sleep during in-flight catch-up + buffered wake tick
    clock.now = T_REG + timedelta(minutes=10)
    ctrl.on_wake(clock.now)
    ctrl.on_ticks([PriceTick("AAPL", Decimal("196"), Decimal("195"), None, None, None, None, clock.now, clock.now, "finnhub")], clock.now)
    work1, cb1 = callbacks.pop(0)
    res1 = work1()
    cb1(res1, None)
    # MSFT failed -> must remain pending, and queued sleep gap after T_REG must start catch-up #2
    assert "MSFT" in ctrl._pending_catchup_symbols
    assert len(callbacks) == 1
    ctrl.mark_shutdown(clock.now)
    assert ctrl._pending_catchup_since is not None


def test_legacy_missing_trade_pct_alert_loads_but_ui_save_rejects(tmp_path):
    cfg = Config()
    st = Store(tmp_path)
    legacy = {
        "version": 1,
        "symbols": [{
            "symbol": "AAPL",
            "nickname": "Apple",
            "category": "HOLD",
            "alerts": [{
                "id": "old1",
                "operator": "crossing_up",
                "condition_mode": "pct",
                "pct_base": "buy_price",
                "value": "5",
            }],
        }],
    }
    st.watchlist_path.write_text(json.dumps(legacy), encoding="utf-8")
    wl, warns = st.load_watchlist(cfg)
    assert len(wl.symbols) == 1 and warns == []
    assert wl.symbols[0].alerts[0].pct_base == "buy_price"
    # Adding a separate stock must still succeed
    st.save_watchlist(Watchlist(symbols=wl.symbols + [StockConfig("MSFT", "WATCH", "Microsoft")]), cfg)
    # Strict validation on explicit edit/create rejects missing Buy Price
    with pytest.raises(ValidationError, match="Buy Price"):
        parse_alert(legacy["symbols"][0]["alerts"][0], StockConfig("AAPL", "HOLD"), cfg)
    assert parse_watchlist(legacy, cfg, strict_trade_refs=False).symbols[0].symbol == "AAPL"


# ------------------------------------------------------------------ 6. UI hotfixes
def test_ui_wave3_5_hotfixes(tmp_path, tk_root):
    # _fmt_plain_dec never returns scientific notation
    assert _fmt_plain_dec(Decimal("10.0")) == "10"
    assert _fmt_plain_dec(Decimal("-10.0")) == "-10"
    assert _fmt_plain_dec(Decimal("100.0")) == "100"
    assert _fmt_plain_dec(Decimal("2.50")) == "2.5"
    assert _fmt_plain_dec(Decimal("0.0")) == "0"

    a_msft = Alert(id="m1", operator="crossing_up", value=Decimal("400"), priority="HIGH")
    wl = Watchlist(symbols=[
        StockConfig("AAPL", "HOLD", "Apple", False, None, []),
        StockConfig("MSFT", "WATCH", "Microsoft", False, None, [a_msft]),
    ])
    cfg = Config(look={"size": 12, "opacity": 0.90, "background_mode": "panel"}, escalation_seconds=300)
    ctrl, _st, _n, _b, _p = _make_ctrl(tmp_path, cfg=cfg, wl=wl)
    ctrl.on_ticks([
        PriceTick("AAPL", Decimal("200"), Decimal("198"), None, None, None, None, T_REG, T_REG, "finnhub"),
        PriceTick("MSFT", Decimal("390"), Decimal("388"), None, None, None, None, T_REG, T_REG, "finnhub"),
    ], T_REG)

    # SettingsDialog: custom look.size=12 saves opacity/background cleanly, and failed commit reverts preview opacity
    seen_looks = []
    ctrl.on_look_changed = lambda lk: seen_looks.append(dict(lk))
    sdlg = SettingsDialog(tk_root, ctrl)
    sdlg.v_opacity.set(70)
    sdlg._on_appearance_commit()
    assert ctrl.cfg.look["opacity"] == 0.70 and ctrl.cfg.look["size"] == 12
    # Force commit error -> reverts live HUD via on_look_changed
    orig_upd = ctrl.update_config
    ctrl.update_config = lambda **_kw: (_ for _ in ()).throw(OSError("disk full"))
    sdlg.v_opacity.set(55)
    sdlg._on_opacity_slide("55")
    sdlg._on_appearance_commit()
    assert seen_looks[-1]["opacity"] == 0.70
    ctrl.update_config = orig_upd
    sdlg._close()

    # AlertDialog uses dynamic escalation_seconds in checkbox/summary and plain decimals on nudge
    adlg = AlertDialog(tk_root, ctrl, "MSFT", a_msft, on_done=lambda *_a: True)
    assert "Repeat 5m" in adlg.lbl_notif_sum.cget("text")
    adlg.v_cmode.set("Percent (%)")
    adlg._last_cmode = "pct"
    adlg.v_val.set("9.5")
    adlg._nudge(1)
    assert adlg.v_val.get() == "10"
    adlg.destroy()

    # AddStockDialog clears auto-filled nickname on ticker change and clears stuck Checking...
    add_dlg = AddStockDialog(tk_root, ctrl, on_added=lambda _s: None)
    add_dlg.v_sym.set("AAPL")
    add_dlg._checked_cb("AAPL", PriceTick("AAPL", Decimal("200"), None, None, None, None, None, T_REG, T_REG, "finnhub", company_name="Apple"), None)
    assert add_dlg.v_nick.get() == "Apple"
    add_dlg.v_sym.set("NVDA")
    add_dlg._invalidate()
    assert add_dlg.v_nick.get() == ""
    add_dlg._checking = True
    add_dlg.lbl_status.config(text="Checking…")
    add_dlg._checked_cb("OLD", None, None)
    assert add_dlg.lbl_status.cget("text") == ""
    add_dlg.destroy()

    # StockRowPopover.update_if_visible re-clamps inside work area
    pop = StockRowPopover(tk_root)
    pop.show("AAPL", 200.0, None, None, 1200, 690, work_area_fn=lambda _x, _y: (0, 0, 1280, 720))
    pop.update_if_visible("AAPL", 200.0, 195.0, 205.0, company_name="Apple Inc")
    pop.win.update_idletasks()
    assert pop.win.winfo_x() + pop.win.winfo_reqwidth() <= 1280
    assert pop.win.winfo_y() + pop.win.winfo_reqheight() <= 720
    pop.destroy()

    # AlertPopup binds <MouseWheel> on the Toplevel for long bursts
    popup = AlertPopup(tk_root)
    long_extra = "\n".join(f"Also AAPL Rule #{k}" for k in range(35))
    popup.show(f"[HIGH] AAPL · $200.00 · 11:00 ET (RH)\nCrossed $195\n{long_extra}", "HIGH", 10, lambda: None)
    assert bool(popup.win.bind("<MouseWheel>"))
    popup.close()

    # HelpDialog runs cleanly and resyncs scroll viewport after placement
    hdlg = HelpDialog(tk_root)
    assert hdlg.winfo_exists()
    hdlg._close()

    # WidgetView: toggle_mini applies look, open_alert_editor guards wrong stock, set_hidden clears tick flashes, Move Esc from bar snaps back without persisting anchored coords, cleanup destroys mini & unbinds
    sub = tk.Toplevel(tk_root)
    sub.withdraw()
    layer = _FakeLayer()
    view = WidgetView(sub, ctrl, layer, dict(cfg.look), request_quit=lambda: None, request_restart=lambda: None, now_fn=_FakeClock())
    view.toggle_mini()
    assert int(view.mini._row_font.cget("size")) == 11  # size=12 -> 11pt rows
    # Ensure [ALERT] badge uses _pill_font
    view.flash("AAPL", 1000)
    assert view.mini._badges and str(view.mini._badges[0].cget("font")) == str(view.mini._pill_font)

    # set_hidden(True) clears tick-flash baselines
    view._last_live_prices["AAPL"] = Decimal("200")
    view._tick_flash["AAPL"] = ("up", time.monotonic() + 1.0)
    view.set_hidden(True)
    assert view._last_live_prices == {} and view._tick_flash == {}
    view.set_hidden(False)

    # Move Mode Esc from _move_bar snaps back without saving pos_x/pos_y when anchored
    view.look["pos_x"] = view.look["pos_y"] = None
    view.enter_move_mode()
    view._dragging = True
    view._drag_start_pos = (400, 200)
    view._drag_pos = (800, 500)
    view._escape(SimpleNamespace(widget=view._move_bar))
    assert ("set", 400, 200) in layer.positions
    assert ctrl.get_widget_position() is None
    assert view.look["pos_x"] is None and view.look["pos_y"] is None

    # open_alert_editor aborts cleanly when declining discard on AAPL
    view.enter_edit()
    view.panel.toggle("AAPL")
    view.panel.editor.v_nick.set("Dirty Name")
    orig_confirm = view._confirm_discard_unsaved
    view._confirm_discard_unsaved = lambda: False
    view.open_alert_editor("MSFT", "m1")
    assert view.panel.open_symbol == "AAPL"
    assert view.panel.editor._alert_dlg is None
    view._confirm_discard_unsaved = orig_confirm

    # cleanup destroys mini and clears bind_all ids
    assert view.mini is not None
    view.cleanup()
    assert view.mini is None
    assert view._bind_all_ids == []
    sub.destroy()
