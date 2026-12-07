"""Tests for dynamic Mini Tracker compact width, ticker-only Main HUD, and auto-fetched company names."""
from __future__ import annotations

import json
import os
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app_core import AppController
from config import Config
from models import PriceTick, StockConfig, clean_company_name
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from providers.finnhub import FinnhubProvider
from store import Store
from test_config_store import EXAMPLE, write
from ui.common import TkTimers
from ui.editor import AddStockDialog
from ui.mini_tracker import MiniTrackerWindow
from ui.widget import WidgetView

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)
_NEED_DISPLAY = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)


class _FakeLayer:
    def __init__(self):
        self.fits = []
        self.look = {}

    def fit(self, w, h):
        self.fits.append((w, h))

    def set_interactive(self, _on):
        pass


def _new_tk_root():
    root = None
    for _ in range(5):
        try:
            root = tk.Tk()
            break
        except tk.TclError:
            import time
            time.sleep(0.05)
    if root is None:
        root = tk.Tk()
    root.withdraw()
    return root


def _canvas_texts(c) -> list[str]:
    return [c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text"]


def test_clean_company_name_strips_legal_suffixes_safely():
    assert clean_company_name("Apple Inc.") == "Apple"
    assert clean_company_name("NVIDIA Corporation") == "NVIDIA"
    assert clean_company_name("Take-Two Interactive Software, Inc.") == "Take-Two Interactive Software"
    assert clean_company_name("Robinhood Markets, Inc.") == "Robinhood Markets"
    assert clean_company_name("Alphabet Inc.") == "Alphabet"
    assert clean_company_name("Holdings") == "Holdings"
    assert clean_company_name("   ") == ""
    assert clean_company_name(None) == ""


def test_finnhub_yahoo_enrichment_populates_clean_company_name():
    class _Resp:
        def __init__(self, payload: dict):
            self.status_code = 200
            self.text = json.dumps(payload)

    class _YahooSess:
        def get(self, _url, params=None, timeout=3.0):
            return _Resp({
                "chart": {
                    "result": [{
                        "meta": {
                            "shortName": "Microsoft Corporation",
                            "regularMarketPrice": 458.50,
                            "regularMarketTime": 1760454000,
                            "chartPreviousClose": 450.00,
                            "currentTradingPeriod": {},
                        },
                        "timestamp": [],
                        "indicators": {"quote": [{"close": []}]},
                    }]
                }
            })

    fp = FinnhubProvider(["K1"], session=None)
    fp._uses_real_http = True
    fp._yahoo_s = _YahooSess()
    fp.current_session = "REGULAR"

    base_tick = PriceTick(
        symbol="MSFT",
        price=Decimal("458.50"),
        prev_close=Decimal("450.00"),
        change=Decimal("8.50"),
        change_pct=Decimal("1.89"),
        day_high=Decimal("460.00"),
        day_low=Decimal("452.00"),
        provider_time=T0,
        fetched_at=T0,
        source="finnhub",
    )
    enriched = fp._apply_yahoo_extended("MSFT", base_tick)
    assert enriched.company_name == "Microsoft"


def test_controller_display_name_resolution_and_persistence(tmp_path):
    st = Store(tmp_path)
    wl = {
        "version": 1,
        "symbols": [
            {"symbol": "MSFT", "category": "WATCH", "nickname": "", "alerts": []},
            {"symbol": "AMZN", "category": "WATCH", "nickname": "AMZN", "alerts": []},
            {"symbol": "TTWO", "category": "BUY", "nickname": "Custom TTWO", "alerts": []},
        ],
    }
    write(st.watchlist_path, wl)
    notifier = Notifier(Config(), NullBackends(), TkTimers, lambda: T0)
    ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)

    ctrl.on_ticks([
        PriceTick("MSFT", Decimal("455.00"), Decimal("450.00"), Decimal("5.00"), Decimal("1.11"),
                  Decimal("456"), Decimal("449"), T0, T0, "finnhub", company_name="Microsoft"),
        PriceTick("AMZN", Decimal("255.00"), Decimal("250.00"), Decimal("5.00"), Decimal("2.00"),
                  Decimal("256"), Decimal("249"), T0, T0, "finnhub", company_name="Amazon.com"),
        PriceTick("TTWO", Decimal("232.00"), Decimal("230.00"), Decimal("2.00"), Decimal("0.87"),
                  Decimal("234"), Decimal("229"), T0, T0, "finnhub", company_name="Take-Two Interactive"),
    ], T0)

    assert ctrl.display_name_for("MSFT") == "Microsoft"
    assert ctrl.display_name_for("AMZN") == "Amazon.com"  # AMZN duplicate nickname yields to company_name
    assert ctrl.display_name_for("TTWO") == "Custom TTWO"  # distinct user nickname preserved

    # Rebuilding controller from persisted state.json retains auto-fetched names without a new tick
    ctrl2 = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
    assert ctrl2.display_name_for("MSFT") == "Microsoft"
    assert ctrl2.display_name_for("AMZN") == "Amazon.com"


@_NEED_DISPLAY
def test_add_stock_dialog_autofills_company_name_and_respects_custom_input(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)

        dlg = AddStockDialog(root, ctrl, lambda _s: None)
        dlg.v_sym.set("MSFT")
        tick = PriceTick(
            "MSFT", Decimal("458.50"), Decimal("450.00"), Decimal("8.50"), Decimal("1.89"),
            Decimal("460"), Decimal("452"), T0, T0, "finnhub", company_name="Microsoft",
        )
        dlg._checked_cb("MSFT", tick, None)
        assert dlg.v_nick.get() == "Microsoft"
        assert "Microsoft" in dlg.lbl_status.cget("text")

        # If user already typed a custom name, auto-fill does not overwrite it
        dlg.v_sym.set("NVDA")
        dlg.v_nick.set("My Nvidia")
        tick2 = PriceTick(
            "NVDA", Decimal("130.00"), Decimal("128.00"), Decimal("2.00"), Decimal("1.56"),
            Decimal("131"), Decimal("127"), T0, T0, "finnhub", company_name="NVIDIA",
        )
        dlg._checked_cb("NVDA", tick2, None)
        assert dlg.v_nick.get() == "My Nvidia"
        dlg.destroy()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_ticker_only_hud_and_hover_company_name(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, MockProvider({}), notifier, now_fn=lambda: T0)
        ctrl.on_ticks([
            PriceTick("AAPL", Decimal("210.00"), Decimal("200.00"), Decimal("10.00"), Decimal("5.00"),
                      Decimal("212.00"), Decimal("201.00"), T0, T0, "mock"),
            PriceTick("TTWO", Decimal("202.00"), Decimal("200.00"), Decimal("2.00"), Decimal("1.00"),
                      Decimal("204.00"), Decimal("199.00"), T0, T0, "mock"),
        ], T0)
        stk = ctrl.stock("AAPL")
        stk.nickname = ""
        ctrl.update_stock(stk)
        # Simulate live Yahoo company_name without overwriting user nickname
        ctrl.rows["AAPL"].company_name = "Apple"

        view = WidgetView(root, ctrl, _FakeLayer(), {}, now_fn=lambda: T0)
        view.render()
        texts = _canvas_texts(view.canvas)
        assert "AAPL" in texts and "TTWO" in texts
        assert "Apple" not in texts
        assert "Take-Two" not in texts

        # Hover shows auto-fetched name on AAPL and falls back cleanly if none exists
        ry1, ry2, sym = view._row_hitboxes[0]
        assert sym == "AAPL"
        view._on_canvas_motion(type("E", (), {"y": (ry1 + ry2) / 2, "x_root": 100, "y_root": 100})())
        assert view._day_range_tip._lbl_title.cget("text") == "AAPL · Apple"
        view._on_canvas_leave()
        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_mini_tracker_dynamic_compact_width_and_alert_expansion():
    root = _new_tk_root()
    try:
        rows = [
            {"symbol": "GOOGL", "company_name": "Alphabet", "price": 288.24, "change_pct": 1.00,
             "category": "WATCH", "alert": None, "flashing": False, "day_low": 285.0, "day_high": 291.0},
            {"symbol": "NVDA", "company_name": "NVIDIA", "price": 130.17, "change_pct": -12.34,
             "category": "WATCH", "alert": None, "flashing": False, "day_low": 128.0, "day_high": 132.0},
        ]
        state = {"pos_x": 100, "pos_y": 100}
        win = MiniTrackerWindow(
            root,
            get_state=lambda: state,
            set_state=lambda patch: state.update(patch),
            get_rows=lambda: rows,
            get_alerts=lambda: (0, "warn"),
            acknowledge=lambda: True,
        )
        win.update()
        idle_w = win._current_width
        assert 235 <= idle_w <= 285

        # Generous column spacing, aligned price edges across different % lengths, balanced right margin
        w0, w1 = win._row_widgets[0], win._row_widgets[1]
        row_w = w0["frame"].winfo_width()
        sym_right = w0["sym_lbl"].winfo_x() + w0["sym_lbl"].winfo_width()
        p0_left = w0["price_lbl"].winfo_x()
        p0_right = p0_left + w0["price_lbl"].winfo_width()
        p1_right = w1["price_lbl"].winfo_x() + w1["price_lbl"].winfo_width()
        pct0_left = w0["pct_lbl"].winfo_x()
        pct0_right = pct0_left + w0["pct_lbl"].winfo_width()
        assert p0_left - sym_right >= 12
        assert pct0_left - p0_right >= 12
        assert abs(p0_right - p1_right) <= 1
        assert row_w - pct0_right <= 18

        # Alert badge expands width without overlapping % and shrinks back once cleared
        rows[0]["alert"] = "SELL"
        win.refresh()
        win.update()
        alert_w = win._current_width
        assert alert_w > idle_w
        w0_alert = win._row_widgets[0]
        assert w0_alert["pct_lbl"].winfo_x() + w0_alert["pct_lbl"].winfo_width() <= w0_alert["badge_lbl"].winfo_x()

        rows[0]["alert"] = None
        win.refresh()
        win.update()
        assert win._current_width == idle_w
        win.destroy()
    finally:
        root.destroy()
