"""config.py: get_api_keys, Config.api_keys, key-aware check_budget / parse_config / load_config."""
import json
from decimal import Decimal

import pytest

from config import (BudgetError, Config, adaptive_poll_seconds, check_budget, get_api_key, get_api_keys,
                    load_config, min_poll_seconds, parse_config)


def test_get_api_keys_comma_separated_with_quotes_and_spaces():
    env = {"FINNHUB_API_KEY": ' "key1, key2 ", \'key3\' ,key4 '}
    assert get_api_keys(env) == ["key1", "key2", "key3", "key4"]


def test_get_api_keys_reads_both_variables_dedupes_and_orders():
    env = {"FINNHUB_API_KEY": "a,b", "FINNHUB_API_KEYS": "b, c ,,d"}
    assert get_api_keys(env) == ["a", "b", "c", "d"]


def test_get_api_keys_reads_numbered_variables():
    env = {"FINNHUB_API_KEY_1": "k1", "FINNHUB_API_KEY_2": "k2", "FINNHUB_API_KEY_3": "k3", "FINNHUB_API_KEY_4": "k4"}
    assert get_api_keys(env) == ["k1", "k2", "k3", "k4"]


def test_get_api_keys_empty_cases():
    assert get_api_keys({}) == []
    assert get_api_keys({"FINNHUB_API_KEY": '  "" ', "FINNHUB_API_KEYS": " , ; "}) == []


def test_get_api_keys_defaults_to_os_environ(monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "x1,x2")
    monkeypatch.delenv("FINNHUB_API_KEYS", raising=False)
    assert get_api_keys() == ["x1", "x2"]


def test_get_api_key_unchanged():
    assert get_api_key({"FINNHUB_API_KEY": ' "abc " '}) == "abc"
    assert get_api_key({}) is None


def test_check_budget_scales_with_keys():
    assert check_budget(30, 60) == Decimal(31)
    with pytest.raises(BudgetError, match="the limit is 48."):
        check_budget(30, 30)
    with pytest.raises(BudgetError):
        check_budget(30, 15)                          # 124 > 48
    assert check_budget(30, 15, num_keys=4) == Decimal(124)
    assert check_budget(30, 15, num_keys=4) <= 48 * 4
    with pytest.raises(BudgetError, match=r"limit is 192 \(4 keys x 48\)"):
        check_budget(30, 5, num_keys=4)               # 372 > 192
    

def test_check_budget_edges():
    with pytest.raises(BudgetError):
        check_budget(30, 15, num_keys=0)              # 0 keys counts as 1
    with pytest.raises(BudgetError):
        check_budget(5, 0, num_keys=4)


def test_min_poll_seconds():
    assert min_poll_seconds(30) == 39
    assert min_poll_seconds(30, 4) == 10
    assert min_poll_seconds(0, 1) == 2


def test_config_api_keys_default_and_not_in_repr():
    assert Config().api_keys == []
    assert "SECRET" not in repr(Config(api_keys=["SECRET"]))


def test_parse_config_api_keys_list_and_string():
    assert parse_config({"api_keys": [' "a" ', "b, c", "a"]}).api_keys == ["a", "b", "c"]
    assert parse_config({"api_keys": "a, b"}).api_keys == ["a", "b"]
    assert parse_config({}).api_keys == []


@pytest.mark.parametrize("bad", [123, {"k": "v"}, ["ok", 5], [None]])
def test_parse_config_api_keys_invalid(bad):
    with pytest.raises(ValueError, match="api_keys must be a list of strings"):
        parse_config({"api_keys": bad})


def test_parse_config_budget_counts_json_keys():
    d = {"poll_seconds": 15, "api_keys": ["a", "b", "c", "d"]}
    assert parse_config(d).poll_seconds == 15
    with pytest.raises(BudgetError):
        parse_config({"poll_seconds": 15, "api_keys": ["a"]})
    with pytest.raises(BudgetError):
        parse_config({"poll_seconds": 15})


def test_parse_config_combines_env_and_config_keys_deduped_for_budget():
    assert parse_config({"poll_seconds": 15}, num_env_keys=4).poll_seconds == 15
    # Combined env (1) + distinct config keys (3) = 4 keys -> allows 15 s
    assert parse_config({"poll_seconds": 15, "api_keys": list("bcd")}, env_keys=["a"]).poll_seconds == 15
    # Deduplicated overlap: env=["a"] + config=["a", "b"] = 2 keys -> refuses 15 s
    with pytest.raises(BudgetError):
        parse_config({"poll_seconds": 15, "api_keys": ["a", "b"]}, env_keys=["a"])


def test_load_config_roundtrip_and_invalid_message_has_no_key(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"poll_seconds": 15, "api_keys": ["a", "b", "c", "d"]}))
    cfg, warns = load_config(p)
    assert cfg.poll_seconds == 15 and cfg.api_keys == list("abcd") and warns == []
    p.write_text(json.dumps({"poll_seconds": 15, "api_keys": ["SECRETKEY"]}))
    cfg, warns = load_config(p)
    assert cfg.poll_seconds == 60 and "SECRETKEY" not in warns[0] and "invalid" in warns[0]
    cfg, warns = load_config(p, num_env_keys=4)       # same file is fine when the env brings 4 keys
    assert warns == [] and cfg.poll_seconds == 15
    p.write_text(json.dumps({"api_keys": [12345678]}))
    assert "12345678" not in load_config(p)[1][0]


def test_m9_int_rejects_non_finite_and_huge_decimals():
    for bad in (Decimal("Infinity"), Decimal("-Infinity"), Decimal("NaN"), Decimal("1e99999999"), Decimal("2.5")):
        with pytest.raises(ValueError, match="whole number"):
            parse_config({"pop_seconds": bad})


def test_m9_does_not_auto_upgrade_60s_when_max_symbols_exceeds_15s_budget():
    # 60 symbols @ 15s = 244 calls/min > 192 (4 keys * 48) -> must keep 60s
    cfg = parse_config({"max_symbols": 60, "poll_seconds": 60, "api_keys": ["a", "b", "c", "d"]})
    assert cfg.poll_seconds == 60 and cfg.max_symbols == 60
    # Omitted poll_seconds with max_symbols=60 also stays at 60s
    cfg2 = parse_config({"max_symbols": 60, "api_keys": ["a", "b", "c", "d"]})
    assert cfg2.poll_seconds == 60


def test_m9_load_config_partial_field_recovery_preserves_api_keys_and_look(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({
        "api_keys": ["k1", "k2"],
        "look": {"opacity": 0.85, "bg": "#111111"},
        "pop_seconds": -5,
    }))
    cfg, warns = load_config(p)
    assert len(warns) == 1 and "config.json is invalid" in warns[0]
    assert cfg.api_keys == ["k1", "k2"]
    assert cfg.look == {"opacity": Decimal("0.85"), "bg": "#111111"}
    assert cfg.pop_seconds == 10


def test_adaptive_poll_seconds_formula_and_config_defaults(tmp_path):
    from config import MAX_CALLS_PER_MIN

    assert adaptive_poll_seconds(11, 4) == 4
    assert adaptive_poll_seconds(11, 4, session="PRE") == 12
    assert adaptive_poll_seconds(11, 4, session="AFTER") == 12
    assert adaptive_poll_seconds(11, 3) == 5
    assert adaptive_poll_seconds(11, 2) == 8
    assert adaptive_poll_seconds(11, 1) == 15
    assert adaptive_poll_seconds(3, 4) == 3
    assert adaptive_poll_seconds(30, 4) == 10
    assert adaptive_poll_seconds(30, 1) == 40

    # Budget safety invariant: quote calls/min + 1 status call/min <= 48 * keys
    for stocks, keys in [(1, 1), (5, 1), (11, 1), (11, 2), (11, 3), (11, 4), (30, 1), (30, 4)]:
        interval = adaptive_poll_seconds(stocks, keys, session="REGULAR")
        assert (Decimal(stocks) * 60 / Decimal(interval)) + 1 <= MAX_CALLS_PER_MIN * keys

    # Real configs enable adaptive_polling by default unless opted out
    assert load_config(tmp_path / "missing.json")[0].adaptive_polling is True
    assert parse_config({}).adaptive_polling is True
    assert parse_config({"adaptive_polling": False}).adaptive_polling is False
