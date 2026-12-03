"""Test 15: scan every file the app writes. The API key must appear nowhere. Position numbers
(shares, average price, fees, P/L) may appear only in watchlist.json and its last-good copy,
which are the user's own position store."""
import os
from datetime import timedelta
from decimal import Decimal as Dc
from pathlib import Path

from config import Config
from engine import AlertEngine
from market_clock import Session
from messages import format_message
from models import Alert, StockConfig, TradeInfo, Watchlist
from store import Store, setup_logging
from conftest import Feed, al

KEY = "TESTKEY_9f8e7d6c5b4a"
POSITION_FILES = {"watchlist.json", "watchlist.last_good.json"}


import logging as _logging
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _cleanup_privacy_globals():
    """Ensure saw logger handlers and redaction key globals never leak across tests."""
    import store as _store
    saved_keys = set(_store._EXTRA_KEYS_TO_REDACT)
    root_log = _logging.getLogger("saw")
    try:
        yield
    finally:
        for h in list(root_log.handlers):
            root_log.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        _store._EXTRA_KEYS_TO_REDACT.clear()
        _store._EXTRA_KEYS_TO_REDACT.update(saved_keys)


def test_15_no_key_no_position_data_in_written_files(tmp_path, monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", KEY)
    cfg = Config()
    st = Store(tmp_path)
    setup_logging(tmp_path)
    s = StockConfig(
        "AAPL",
        "SELL",
        "Apple",
        False,
        TradeInfo(buy_price=Dc("123.456"), shares=Dc("7.31"), sell_price=Dc("155.89"), fees=Dc("4.77")),
        [al("t", "greater_than", "130", trigger="once", label="SELL")],
    )
    st.save_watchlist(Watchlist(1, [s]), cfg)
    e = AlertEngine(cfg, st.load_state())
    f = Feed(e, s)
    for price in ["125", "131", "128", "133"]:
        for ev in f.push(price):
            st.log_alert(ev)                                    # logged first ...
            format_message(ev, f.t)                             # ... then notified
    st.save_state(e.state)
    import logging
    logging.getLogger("saw.test").info("polled AAPL price 131 ok")

    secrets = ["7.31", "123.456", "155.89", "4.77", "123.46", "TESTKEY"]
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert {p.name for p in files} >= {"watchlist.json", "state.json", "alerts_log.jsonl", "app.log"}
    assert st.read_alert_log(), "the scenario should have fired alerts"
    for p in files:
        text = p.read_text(encoding="utf-8", errors="ignore")
        assert KEY not in text, p.name
        if p.name not in POSITION_FILES:
            for sec in secrets:
                assert sec not in text, f"{sec} found in {p.name}"
            assert '"shares"' not in text and "avg_price" not in text and "buy_price" not in text and "sell_price" not in text, p.name


# ---- logging redaction filter (defence in depth) ----------------------------------------------------
def _fresh_logger(tmp_path):
    import logging
    for h in list(logging.getLogger("saw").handlers):
        logging.getLogger("saw").removeHandler(h)
        h.close()
    setup_logging(tmp_path)
    return logging.getLogger("saw.redact_test")


def _flush_and_read(tmp_path):
    import logging
    for h in logging.getLogger("saw").handlers:
        h.flush()
    return (tmp_path / "app.log").read_text(encoding="utf-8")


def test_log_filter_masks_key_and_position_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", KEY)
    log = _fresh_logger(tmp_path)
    log.info("request failed for %s with header X-Finnhub-Token: %s", "AAPL", KEY)
    log.info("debug position avg_price=123.456 shares: 7.31 actual_buy_fee = 4.77 {'avg_price': 99.5}")
    log.info("plain message about AAPL at 207.50")
    text = _flush_and_read(tmp_path)
    for secret in (KEY, "123.456", "7.31", "4.77", "99.5"):
        assert secret not in text, secret
    assert "[REDACTED_KEY]" in text and "avg_price=[REDACTED]" in text
    assert "plain message about AAPL at 207.50" in text                 # normal lines are untouched


def test_log_filter_masks_secrets_inside_tracebacks(tmp_path, monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", KEY)
    log = _fresh_logger(tmp_path)
    try:
        raise RuntimeError(f"connection error for token {KEY} avg_price=88.88")
    except RuntimeError:
        log.exception("poll crashed")
    text = _flush_and_read(tmp_path)
    assert "poll crashed" in text and "RuntimeError" in text
    assert KEY not in text and "88.88" not in text


def test_redact_is_a_noop_without_secrets_and_never_raises(monkeypatch):
    from store import redact
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.delenv("FINNHUB_API_KEYS", raising=False)
    assert redact("AAPL zone sell price 207.50 source finnhub") == "AAPL zone sell price 207.50 source finnhub"
    assert redact("") == ""


def test_redact_masks_multiple_comma_separated_keys(monkeypatch):
    from store import redact
    monkeypatch.setenv("FINNHUB_API_KEY", "pool_key_alpha, pool_key_beta; pool_key_gamma")
    sample = "failed key pool_key_alpha and pool_key_gamma with code 429"
    redacted = redact(sample)
    assert "pool_key_alpha" not in redacted
    assert "pool_key_gamma" not in redacted
    assert "failed key [REDACTED_KEY] and [REDACTED_KEY] with code 429" in redacted


def test_redact_masks_keys_from_finnhub_api_keys_and_registered(monkeypatch):
    from store import redact, register_keys_for_redaction
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.setenv("FINNHUB_API_KEYS", "env_secret_key_1, env_secret_key_2")
    register_keys_for_redaction(["config_secret_key_99"])
    sample = "request error env_secret_key_1 alongside config_secret_key_99"
    redacted = redact(sample)
    assert "env_secret_key_1" not in redacted
    assert "config_secret_key_99" not in redacted
    assert "request error [REDACTED_KEY] alongside [REDACTED_KEY]" in redacted


def test_h14_redact_masks_v2_trade_and_pnl_fields(tmp_path, monkeypatch):
    from store import redact

    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.delenv("FINNHUB_API_KEYS", raising=False)
    raw = (
        "TradeInfo(buy_price=123.45, shares=10, sell_price=155.89, fees=4.77) "
        "{'live_pnl': 324.40, 'target_pnl': 400.00, 'cost_total': 1239.27, 'cost_per_share': 123.93}"
    )
    redacted = redact(raw)
    for secret in ("123.45", "10", "155.89", "4.77", "324.40", "400.00", "1239.27", "123.93"):
        assert secret not in redacted, secret

    log = _fresh_logger(tmp_path)
    log.info("trade dump buy_price=222.22 sell_price=333.33 fees=5.55")
    text = _flush_and_read(tmp_path)
    for secret in ("222.22", "333.33", "5.55"):
        assert secret not in text, secret



def test_l6_setup_logging_no_fd_leak_on_repeat_calls_and_redact_ignores_short_keys(tmp_path, monkeypatch):
    import logging
    import logging.handlers
    import store as store_mod
    from store import redact

    opened = []
    real_rfh = logging.handlers.RotatingFileHandler

    class _SpyRFH(real_rfh):
        def __init__(self, *a, **kw):
            opened.append(a[0])
            super().__init__(*a, **kw)

    monkeypatch.setattr(store_mod.logging.handlers, "RotatingFileHandler", _SpyRFH)
    setup_logging(tmp_path)
    setup_logging(tmp_path)
    setup_logging(tmp_path)
    assert len(opened) == 1
    rfhs = [h for h in logging.getLogger("saw").handlers if isinstance(h, real_rfh)]
    assert len(rfhs) == 1

    # Short keys from get_api_keys() (< 4 chars) must not corrupt words like "apple"
    import config as config_mod
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.delenv("FINNHUB_API_KEYS", raising=False)
    monkeypatch.setattr(config_mod, "get_api_keys", lambda: ["a", "ab", "abc", "real_secret_key_99"])
    out = redact("apple abc failed with real_secret_key_99")
    assert out == "apple abc failed with [REDACTED_KEY]"
