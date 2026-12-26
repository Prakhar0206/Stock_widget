"""--mock / --data-dir, the demo provider and the demo watchlist (no Windows needed)."""
import json
import math
import queue
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dc

import pytest

import main
from app_core import AppController
from config import Config
from market_clock import Session
from providers.mock import DEMO_SPECS, DEMO_WATCHLIST, DemoProvider
from scheduler import Scheduler
from store import Store
from test_app_core import Rec


def env(tmp_path, **extra):
    return {"APPDATA": str(tmp_path / "appdata"), **extra}


def test_parse_args_defaults_and_flags():
    a = main.parse_args([])
    assert a.mock is False and a.data_dir is None
    a = main.parse_args(["--mock", "--data-dir", r"C:\temp\x"])
    assert a.mock is True and a.data_dir == r"C:\temp\x"
    with pytest.raises(SystemExit):
        main.parse_args(["--nonsense"])


def test_data_dir_resolution_keeps_demo_away_from_real_data(tmp_path):
    e = env(tmp_path)
    real = main.resolve_data_dir(main.parse_args([]), e)
    demo = main.resolve_data_dir(main.parse_args(["--mock"]), e)
    custom = main.resolve_data_dir(main.parse_args(["--data-dir", str(tmp_path / "mine")]), e)
    assert real.name == "StockAlertWidget" or real.name == ".StockAlertWidget"      # APPDATA is read by data_dir()
    assert demo == tmp_path / "appdata" / "StockAlertWidget_demo" and demo.is_dir()
    assert custom == tmp_path / "mine" and custom.is_dir()
    assert demo != real


def test_demo_runtime_seeds_a_valid_watchlist_and_never_needs_a_key(tmp_path):
    e = env(tmp_path)                                       # no FINNHUB_API_KEY at all
    rt = main.build_runtime(main.parse_args(["--mock"]), e)
    assert rt.demo and rt.polling and rt.session_override == Session.REGULAR
    assert type(rt.provider).__name__ == "DemoProvider" and rt.cfg.poll_seconds == main.DEMO_POLL_S
    assert rt.warnings[0] == main.DEMO_BANNER and "DEMO" in rt.warnings[0]
    assert rt.mutex_name.endswith("_DEMO")
    st = Store(rt.folder)
    wl, warns = st.load_watchlist(rt.cfg)
    assert not warns and [s.symbol for s in wl.symbols] == ["AAPL", "TTWO", "MSFT", "NVDA", "VST"]
    assert len(wl.get("AAPL").alerts) >= 1
    # the user's own demo edits are never overwritten on the next start
    data = json.loads(st.watchlist_path.read_text())
    data["symbols"] = data["symbols"][:2]
    st.watchlist_path.write_text(json.dumps(data))
    main.build_runtime(main.parse_args(["--mock"]), e)
    assert len(json.loads(st.watchlist_path.read_text())["symbols"]) == 2


def test_real_runtime_without_and_with_a_key(tmp_path):
    rt = main.build_runtime(main.parse_args(["--data-dir", str(tmp_path / "d")]), env(tmp_path))
    assert not rt.polling and not rt.demo and rt.session_override is None and rt.cfg.poll_seconds == 60
    assert type(rt.provider).__name__ == "MockProvider"      # placeholder only; polling stays off
    rt = main.build_runtime(main.parse_args(["--data-dir", str(tmp_path / "d")]), env(tmp_path, FINNHUB_API_KEY="k-123"))
    assert rt.polling and type(rt.provider).__name__ == "FinnhubProvider" and "k-123" not in repr(rt.warnings)
    assert not rt.mutex_name.endswith("_DEMO")


def test_pythonw_streams_are_repaired(monkeypatch):
    import os
    import sys
    monkeypatch.setattr(sys, "stdout", None); monkeypatch.setattr(sys, "stderr", None)
    buf = main._fix_pythonw_streams()
    assert sys.stdout is not None and sys.stderr is not None
    assert getattr(sys.stderr, "name", None) != os.devnull
    assert buf is sys.stderr
    with pytest.raises(SystemExit):                          # argparse errors no longer crash on a None stderr
        main.parse_args(["--bad"])
    assert "unrecognized arguments" in sys.stderr.getvalue()


def test_l9_resolve_mutex_name_scopes_by_data_dir(tmp_path):
    assert main.resolve_mutex_name(main.parse_args([])) == "Local\\StockAlertWidget_SingleInstance"
    assert main.resolve_mutex_name(main.parse_args(["--mock"])) == "Local\\StockAlertWidget_SingleInstance_DEMO"

    dir_a = tmp_path / "Alpha"
    dir_b = tmp_path / "Beta"
    m_a = main.resolve_mutex_name(main.parse_args(["--data-dir", str(dir_a)]))
    m_b = main.resolve_mutex_name(main.parse_args(["--data-dir", str(dir_b)]))
    assert m_a != m_b
    assert m_a.startswith("Local\\StockAlertWidget_SingleInstance_")
    assert m_b.startswith("Local\\StockAlertWidget_SingleInstance_")

    # Normalized equivalent paths (case / trailing slash) share the same mutex
    m_a_upper = main.resolve_mutex_name(main.parse_args(["--data-dir", str(dir_a).upper() + "\\"]))
    assert m_a_upper == m_a

    # Demo + --data-dir stays distinct from live --data-dir and plain --mock
    m_a_demo = main.resolve_mutex_name(main.parse_args(["--mock", "--data-dir", str(dir_a)]))
    assert m_a_demo.startswith("Local\\StockAlertWidget_SingleInstance_DEMO_")
    assert m_a_demo != m_a and m_a_demo != "Local\\StockAlertWidget_SingleInstance_DEMO"


def test_m23_early_pythonw_crash_before_setup_logging_is_recorded(tmp_path, monkeypatch):
    import sys
    import desktop_layer as dl

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(dl, "set_dpi_aware", lambda: (_ for _ in ()).throw(RuntimeError("boom-before-log")))

    with pytest.raises(RuntimeError, match="boom-before-log"):
        main.run(["--data-dir", str(tmp_path / "crash_dir")])

    err_log = tmp_path / "StockAlertWidget" / "startup_error.log"
    assert err_log.exists()
    assert "boom-before-log" in err_log.read_text(encoding="utf-8")


def test_m23_early_argparse_failure_under_pythonw_writes_startup_error_log(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setenv("APPDATA", str(tmp_path))

    with pytest.raises(SystemExit) as exc_info:
        main.run(["--unknown-flag-xyz"])
    assert exc_info.value.code == 2

    err_log = tmp_path / "StockAlertWidget" / "startup_error.log"
    assert err_log.exists()
    text = err_log.read_text(encoding="utf-8")
    assert "unrecognized arguments" in text
    assert "--unknown-flag-xyz" in text


# ---- DemoProvider ----------------------------------------------------------------------------
T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)


def test_demo_prices_are_deterministic_positive_and_swing_as_specified():
    clock = [T0]
    dp = DemoProvider(now_fn=lambda: clock[0])
    again = DemoProvider(now_fn=lambda: clock[0])
    prices = {s: [] for s in DEMO_SPECS}
    for i in range(0, 600, 5):
        clock[0] = T0 + timedelta(seconds=i)
        a = {t.symbol: t for t in dp.fetch_quotes(list(DEMO_SPECS))}
        b = {t.symbol: t for t in again.fetch_quotes(list(DEMO_SPECS))}
        for s, t in a.items():
            assert t.price > 0 and t.price == b[s].price and t.source == "mock"
            assert t.prev_close == Dc(str(DEMO_SPECS[s][0]))
            prices[s].append(float(t.price))
    for s, (base, amp, period, _) in DEMO_SPECS.items():
        assert max(prices[s]) > base * (1 + amp / 100 * 0.9) and min(prices[s]) < base * (1 - amp / 100 * 0.9)


def test_demo_accepts_any_ticker_and_nope_is_unknown():
    dp = DemoProvider(now_fn=lambda: T0)
    (t,) = dp.fetch_quotes(["XYZW"])
    assert t.price > 0 and dp.fetch_quotes(["XYZW"])[0].price == t.price
    (z,) = dp.fetch_quotes(["nope"])
    assert z.price == 0 and z.prev_close is None


def test_demo_end_to_end_alerts_fire_in_a_few_minutes(tmp_path):
    """Seeded demo watchlist + DemoProvider + forced open session: zones and alerts all trigger."""
    rt = main.build_runtime(main.parse_args(["--mock"]), env(tmp_path))
    clock = [T0]
    rt.provider.now_fn = lambda: clock[0]
    rec = Rec(Store(rt.folder))
    c = AppController(rt.cfg, Store(rt.folder), rt.provider, rec, now_fn=lambda: clock[0],
                      warnings=rt.warnings, session_override=rt.session_override)
    q = queue.Queue()
    sc = Scheduler(rt.provider, c.symbols, q, rt.cfg, now_fn=lambda: clock[0], jitter_fn=lambda: 0, epoch_fn=lambda: 0.0)
    sc.provider_session = Session.REGULAR
    for i in range(60):                                      # 15 simulated minutes at one poll per 15 s
        clock[0] = T0 + timedelta(seconds=15 * i)
        sc.poll_once()
        c.drain(q)
    fired = {e.alert_id for n in rec.notes for e in n.events}
    prios = {e.priority for n in rec.notes for e in n.events}
    assert fired and {"HIGH", "MEDIUM"} & prios
    assert c.header(clock[0]).market == "OPEN" and "DEMO" in c.all_warnings()[0]


def test_h22_demo_provider_key_count_is_4_and_scheduler_budget_allows_12_plus_symbols():
    dp = DemoProvider(now_fn=lambda: T0)
    assert dp.key_count == 4
    q = queue.Queue()
    syms = [f"S{i}" for i in range(20)]
    cfg = Config(poll_seconds=15, num_keys=4)
    sc = Scheduler(dp, lambda: syms, q, cfg, now_fn=lambda: T0, jitter_fn=lambda: 0.0, epoch_fn=lambda: 0.0)
    sc.provider_session = Session.REGULAR
    sc.poll_once()
    msg = q.get_nowait()
    assert msg[0] == "ticks" and len(msg[1]) == 20


def test_h23_launcher_bat_copies_identical_and_demo_omits_positional_speed():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    inner_bat = root / "run_stock_alert_widget.bat"
    outer_bat = root.parent / "run_stock_alert_widget.bat"
    assert inner_bat.read_bytes() == outer_bat.read_bytes()
    text = inner_bat.read_text(encoding="utf-8")
    assert ":run_demo" in text
    assert "MOCK_SPEED" in text
    assert "'--mock', *rest" in text
    assert "startswith('-')" in text
    assert "%TAIL_ARGS%" not in text


def test_m23_launcher_bat_keys_quotes_parens_and_arg10_plus(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    inner_bat = root / "run_stock_alert_widget.bat"
    outer_bat = root.parent / "run_stock_alert_widget.bat"
    assert inner_bat.read_bytes() == outer_bat.read_bytes()
    text = inner_bat.read_text(encoding="utf-8")

    for i in range(1, 11):
        assert f"FINNHUB_API_KEY_{i}" in text
    assert "--data-dir" in text
    assert "%9" not in text                     # no 9-arg truncation
    assert '"tools\\startup_shortcut.py" %~2' not in text
    assert "r'tools\\startup_shortcut.py', *args" in text
    assert "%TAIL_ARGS%" not in text

    # Real cmd.exe smoke tests with a path containing ")" and 10+ args
    paren_dir = tmp_path / "dir (with parens)"
    paren_dir.mkdir()
    data_dir = paren_dir / "data (1)"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"api_keys": ["k-from-cfg"]}), encoding="utf-8")

    # Copy .bat into a path containing ")" next to stock_alert_widget? Even simpler: pass --data-dir with ")"
    res_help = subprocess.run(
        ["cmd", "/c", str(inner_bat), "help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_help.returncode == 0
    assert "console [args]" in res_help.stdout
    assert "data [demo]" in res_help.stdout

    # Run `console` with FINNHUB_API_KEY_10 and 10+ args ending with --help via a wrapper check:
    # `console --data-dir "<paren_dir>" --help` verifies both ")" paths and arg forwarding without launching GUI.
    env_clean = dict(os.environ)
    for k in list(env_clean):
        if k.startswith("FINNHUB_API_KEY"):
            env_clean.pop(k)
    env_clean["FINNHUB_API_KEY_10"] = "k10-test"
    res_console = subprocess.run(
        ["cmd", "/c", str(inner_bat), "console", "a2", "a3", "a4", "a5", "a6", "a7", "a8", "a9", "--data-dir", str(data_dir), "--help"],
        capture_output=True,
        text=True,
        env=env_clean,
        timeout=30,
    )
    assert res_console.returncode == 0
    assert "usage: main.py" in res_console.stdout

    # Also test `bat` located inside a directory whose own path contains ")"
    paren_app = paren_dir / "app"
    paren_app.mkdir()
    bat_in_paren = paren_app / "run_stock_alert_widget.bat"
    shutil.copy2(inner_bat, bat_in_paren)
    (paren_app / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (paren_app / "requirements.txt").write_text("", encoding="utf-8")
    res_paren_help = subprocess.run(
        ["cmd", "/c", str(bat_in_paren), "help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_paren_help.returncode == 0
    assert "Stock Alert Widget Launcher" in res_paren_help.stdout


def test_m20_main_calls_non_forcing_refresh_in_drain_and_housekeeping():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert src.count("view.refresh(force=False)") >= 2


def test_h23_demo_provider_honors_mock_speed_env(monkeypatch):
    monkeypatch.delenv("MOCK_SPEED", raising=False)
    epoch0 = datetime(1970, 1, 1, tzinfo=timezone.utc)
    t_5s = epoch0 + timedelta(seconds=5)
    t_25s = epoch0 + timedelta(seconds=25)
    dp_1x = DemoProvider(now_fn=lambda: t_25s)
    p_1x = dp_1x.fetch_quotes(["AAPL"])[0].price

    monkeypatch.setenv("MOCK_SPEED", "5")
    dp_5x = DemoProvider(now_fn=lambda: t_5s)
    p_5x = dp_5x.fetch_quotes(["AAPL"])[0].price
    assert dp_5x.speed == 5.0
    assert p_5x == p_1x

    for bad in ("not-a-number", "-3", "0", "nan"):
        monkeypatch.setenv("MOCK_SPEED", bad)
        assert DemoProvider(now_fn=lambda: epoch0).speed == 1.0
