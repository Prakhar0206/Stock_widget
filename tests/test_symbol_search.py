"""Tests for hybrid US stock/ETF ticker & company-name search and AddStockDialog autocomplete."""
from __future__ import annotations

import json
import os
import string
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app_core import AppController
from config import Config
from models import PriceTick
from notifier import Notifier, NullBackends
from providers.finnhub import FinnhubProvider
from providers.mock import DemoProvider, MockProvider
from store import Store
from symbol_search import (
    SymbolSuggestion,
    clear_search_cache,
    merge_suggestions,
    normalize_us_symbol,
    search_local,
    search_yahoo_symbols,
)
from test_config_store import EXAMPLE, write
from ui.common import TkTimers
from ui.editor import AddStockDialog

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)
_NEED_DISPLAY = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)


class _FakeResp:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params, headers, timeout))
        return self.handler(url, params)

    def close(self):
        pass


def _make_tk_root():
    root = tk.Tk()
    root.withdraw()
    return root


def test_normalize_us_symbol():
    assert normalize_us_symbol("aapl") == "AAPL"
    assert normalize_us_symbol("brk-b") == "BRK.B"
    assert normalize_us_symbol("BF-B") == "BF.B"
    assert normalize_us_symbol("BRK.A") == "BRK.A"
    assert normalize_us_symbol("O") == "O"
    assert normalize_us_symbol("TTWO.VI") == ""
    assert normalize_us_symbol("TKE.DE") == ""
    assert normalize_us_symbol("4716.T") == ""
    assert normalize_us_symbol("ORCL-PD") == ""
    assert normalize_us_symbol("TTWO.MX") == ""
    assert normalize_us_symbol("") == ""


def test_search_local_single_letter_company_names_and_full_alphabet():
    o_hits = search_local("O", limit=8)
    o_syms = [h.symbol for h in o_hits]
    assert o_syms[0] == "O"
    assert "ORCL" in o_syms
    assert "OXY" in o_syms
    assert "ON" in o_syms
    assert "OKTA" in o_syms
    # Single-letter search stays focused on symbols/names starting with O
    assert all(s.startswith("O") for s in o_syms)

    # Every letter A-Z has at least one local match
    for ch in string.ascii_uppercase:
        assert search_local(ch, limit=1), f"no local match for letter {ch}"

    assert search_local("take two", limit=3)[0].symbol == "TTWO"
    assert search_local("oracle", limit=3)[0].symbol == "ORCL"
    assert search_local("berkshire", limit=3)[0].symbol == "BRK.B"
    assert search_local("interactive", limit=5)[0].symbol == "TTWO"
    assert search_local("brk-b", limit=2)[0].symbol == "BRK.B"


def test_search_yahoo_symbols_filters_caches_and_handles_errors():
    clear_search_cache()
    payload = {
        "quotes": [
            {"symbol": "BRK-B", "shortname": "Berkshire Hathaway Inc. New", "exchange": "NYQ", "quoteType": "EQUITY"},
            {"symbol": "BRKB.VI", "shortname": "BERKSHIRE HATHAWAY INC", "exchange": "VIE", "quoteType": "EQUITY"},
            {"symbol": "4716.T", "shortname": "ORACLE CORP JAPAN", "exchange": "JPX", "quoteType": "EQUITY"},
            {"symbol": "ORCL-PD", "shortname": "Oracle Preferred", "exchange": "NYQ", "quoteType": "EQUITY"},
            {"symbol": "QQQ", "shortname": "Invesco QQQ Trust", "exchange": "NMS", "quoteType": "ETF"},
            {"symbol": "^GSPC", "shortname": "S&P 500", "exchange": "SNP", "quoteType": "INDEX"},
        ]
    }
    sess = _FakeSession(lambda _u, _p: _FakeResp(200, payload))
    res1 = search_yahoo_symbols("berkshire", session=sess, limit=8)
    assert [(r.symbol, r.exchange, r.source) for r in res1] == [
        ("BRK.B", "NYSE", "yahoo"),
        ("QQQ", "NASDAQ", "yahoo"),
    ]
    assert len(sess.calls) == 1

    # Cache hit avoids duplicate HTTP call
    res2 = search_yahoo_symbols("BERKSHIRE", session=sess, limit=8)
    assert res2 == res1
    assert len(sess.calls) == 1

    # Single character never hits Yahoo network
    assert search_yahoo_symbols("O", session=sess) == []
    assert len(sess.calls) == 1

    # Network errors return [] cleanly without raising
    clear_search_cache()
    def _boom(_u, _p):
        raise RuntimeError("network down")
    err_sess = _FakeSession(_boom)
    assert search_yahoo_symbols("palantir", session=err_sess) == []

    # HTTP 500 returns []
    assert search_yahoo_symbols("palantir", session=_FakeSession(lambda _u, _p: _FakeResp(500, {}))) == []


def test_merge_suggestions_deduplicates_and_ranks():
    local = [
        SymbolSuggestion("ORCL", "Oracle", "NYSE", "local"),
        SymbolSuggestion("O", "Realty Income", "NYSE", "local"),
    ]
    remote = [
        SymbolSuggestion("ORCL", "Oracle Corporation", "NYSE", "yahoo"),
        SymbolSuggestion("ORC", "Orchid Island Capital", "NYSE", "yahoo"),
        SymbolSuggestion("OXY", "Occidental Petroleum", "NYSE", "yahoo"),
    ]
    merged = merge_suggestions("ORCL", local, remote, limit=5)
    assert [m.symbol for m in merged] == ["ORCL", "O", "ORC", "OXY"]
    assert merged[0].name == "Oracle"


def test_finnhub_search_uses_yahoo_first_and_isolated_finnhub_fallback():
    http_calls = []

    def _handler(url, params):
        http_calls.append((url, params))
        if "/search" in url:
            return _FakeResp(200, {
                "result": [
                    {"symbol": "PLTR", "description": "PALANTIR TECHNOLOGIES INC", "type": "Common Stock"},
                    {"symbol": "PLTR.MX", "description": "Foreign listing", "type": "Common Stock"},
                    {"symbol": "PLTR-W", "description": "Warrant", "type": "Warrant"},
                ]
            })
        return _FakeResp(200, {"c": 100.0, "pc": 99.0})

    fp = FinnhubProvider(["k1"], session=_FakeSession(_handler), sleep_fn=lambda _s: None)
    fp._search_yahoo_fn = lambda q, limit=8: [SymbolSuggestion("TTWO", "Take-Two Interactive", "NASDAQ", "yahoo")]
    hits = fp.search_symbols("take two")
    assert hits[0].symbol == "TTWO"
    assert http_calls == []  # 0 Finnhub calls when Yahoo succeeds

    # When Yahoo returns empty, falls back to ONE isolated Finnhub /search call
    fp._search_yahoo_fn = lambda q, limit=8: []
    hits2 = fp.search_symbols("palantir")
    assert [(h.symbol, h.source) for h in hits2] == [("PLTR", "finnhub")]
    assert len(http_calls) == 1 and "/search" in http_calls[0][0]
    assert fp.server_down is False
    assert fp.is_offline is False


def test_mock_and_demo_providers_disable_remote_search(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    notif = Notifier(Config(), NullBackends(), None, lambda: T0)
    ctrl_mock = AppController(Config(), st, MockProvider({"ZXZQ": [42]}), notif, now_fn=lambda: T0)
    assert ctrl_mock.supports_remote_symbol_search() is False
    assert any(s.symbol == "ZXZQ" for s in ctrl_mock.search_symbols_local("ZX"))
    got = []
    ctrl_mock.search_symbols("oracle", lambda items, exc: got.append((items, exc)))
    assert got[0][1] is None and got[0][0][0].symbol == "ORCL"

    ctrl_demo = AppController(Config(), st, DemoProvider(now_fn=lambda: T0), notif, now_fn=lambda: T0)
    assert ctrl_demo.supports_remote_symbol_search() is False


@_NEED_DISPLAY
def test_add_stock_dialog_autocomplete_keyboard_click_and_name_resolution(tmp_path):
    root = _make_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notif = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        mp = MockProvider({"ORCL": [185.50], "TTWO": [205.00], "PLTR": [72.25]})
        ctrl = AppController(Config(), st, mp, notif, now_fn=lambda: T0)

        dlg = AddStockDialog(root, ctrl, lambda _s: None)
        def _all_labels(w):
            out = [w] if isinstance(w, tk.Label) else []
            for ch in w.winfo_children():
                out.extend(_all_labels(ch))
            return out
        assert all(lbl.cget("text") != "Name (auto)" for lbl in _all_labels(dlg))
        # 1. Typing single letter "O" shows inline recommendations including O & ORCL; AAPL shows Added
        dlg.v_sym.set("O")
        dlg._on_sym_key_release(SimpleNamespace(keysym="o"))
        assert dlg._sugg_visible is True
        shown_syms = [s.symbol for s in dlg._suggestions]
        assert shown_syms[0] == "O" and "ORCL" in shown_syms

        # 2. Escape hides dropdown first without destroying dialog
        assert dlg._on_escape() == "break"
        assert dlg._sugg_visible is False
        assert dlg.winfo_exists()

        # 3. Down opens suggestions & navigates; Return selects ORCL, auto-captures name, checks price
        dlg._on_sugg_down()
        assert dlg._sugg_visible is True and dlg._sugg_idx == 0
        orcl_idx = shown_syms.index("ORCL")
        for _ in range(orcl_idx):
            dlg._on_sugg_down()
        assert dlg._sugg_idx == orcl_idx
        dlg._on_sym_return()
        root.update()
        assert dlg.v_sym.get() == "ORCL"
        assert dlg.v_nick.get() == "Oracle"
        assert dlg._sugg_visible is False
        assert "ORCL (Oracle): 185.50" in dlg.lbl_status.cget("text")
        assert str(dlg.btn_add.cget("state")) == "normal"

        # 4. Already-added symbol (AAPL) displays "Added" indicator in suggestion row
        dlg.v_sym.set("AAPL")
        dlg._on_sym_key_release(SimpleNamespace(keysym="l"))
        assert dlg._sugg_visible is True
        row0_texts = [w.cget("text") for w in dlg._sugg_rows[0][1]]
        assert "Added" in row0_texts

        # 5. Stale remote search callback is ignored if input changed
        dlg.v_sym.set("PL")
        dlg._on_query_changed()
        old_seq = dlg._search_seq
        dlg.v_sym.set("NV")
        dlg._on_query_changed()
        dlg._on_remote_search(old_seq, "PL", [SymbolSuggestion("FAKE", "Fake Co", "NYSE", "yahoo")], None)
        assert all(s.symbol != "FAKE" for s in dlg._suggestions)

        # 6. Typing company name directly and calling _check() resolves cleanly
        dlg.v_nick.set("")
        dlg._auto_nick = ""
        dlg.v_sym.set("Palantir")
        dlg._check()
        root.update()
        assert dlg.v_sym.get() == "PLTR"
        assert dlg.v_nick.get() == "Palantir Technologies"
        assert "72.25" in dlg.lbl_status.cget("text")

        dlg.v_nick.set("")
        dlg._auto_nick = ""
        dlg.v_sym.set("Take Two")
        dlg._check()
        root.update()
        assert dlg.v_sym.get() == "TTWO"
        assert dlg.v_nick.get() == "Take-Two Interactive"
        assert "already in the watchlist" in dlg.lbl_status.cget("text")

        # 7. Clicking a suggestion selects it, preserves auto-name, and triggers check
        dlg.v_nick.set("")
        dlg._auto_nick = ""
        dlg._render_suggestions([SymbolSuggestion("ORCL", "Oracle", "NYSE", "local")])
        dlg._select_suggestion_click(dlg._suggestions[0])
        root.update()
        assert dlg.v_sym.get() == "ORCL"
        assert dlg.v_nick.get() == "Oracle"
        assert str(dlg.btn_add.cget("state")) == "normal"

        # 8. Escape with dropdown hidden destroys dialog
        dlg._hide_suggestions()
        dlg._on_escape()
        assert not dlg.winfo_exists()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_add_stock_dialog_async_company_name_resolution_not_in_local(tmp_path):
    root = _make_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notif = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        mp = MockProvider({"ACME": [55.00]})
        mp.search_symbols = lambda q, limit=8: (
            [SymbolSuggestion("ACME", "Acme Robotics", "NYSE", "yahoo")] if "acme" in q.lower() else []
        )
        ctrl = AppController(Config(), st, mp, notif, now_fn=lambda: T0)
        dlg = AddStockDialog(root, ctrl, lambda _s: None)
        dlg.v_sym.set("Acme Robotics")
        dlg._check()
        root.update()
        assert dlg.v_sym.get() == "ACME"
        assert dlg.v_nick.get() == "Acme Robotics"
        assert "55.00" in dlg.lbl_status.cget("text")

        # Unknown company shows clear message
        dlg.v_sym.set("NoSuchCompanyZZZ")
        dlg._check()
        root.update()
        assert "No US stock found" in dlg.lbl_status.cget("text")
        assert str(dlg.btn_add.cget("state")) == "disabled"
        dlg.destroy()
    finally:
        root.destroy()
