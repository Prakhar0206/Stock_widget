"""Tests for tools/make_sample_day.py and tools/startup_shortcut.py (L15)."""
import importlib.util
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def _load_tool(name: str):
    path = Path(__file__).resolve().parent.parent / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"tool_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_make_sample_day_import_has_no_side_effects_and_matches_fixture(monkeypatch):
    sample_path = Path(__file__).resolve().parent / "data" / "sample_day.json"
    before = sample_path.read_bytes()
    mtime_before = sample_path.stat().st_mtime_ns

    mod = _load_tool("make_sample_day")

    assert sample_path.stat().st_mtime_ns == mtime_before
    assert sample_path.read_bytes() == before
    assert mod.build_sample_day() == json.loads(before.decode("utf-8"))


def test_make_sample_day_ohlc_and_extended_hours_helpers(tmp_path):
    mod = _load_tool("make_sample_day")
    ext = mod.build_extended_hours_day()
    assert {"AAPL", "TTWO", "prev_close", "extended"} <= set(ext)
    for sym in ("AAPL", "TTWO"):
        sdata = ext["extended"][sym]
        assert len(sdata["PH"]) == 330
        assert len(sdata["RH"]) == 390
        assert len(sdata["AH"]) == 240
        bars = sdata["ohlc"]
        assert len(bars) > 900
        for bar in bars:
            assert bar["symbol"] == sym
            assert bar["high"] >= max(bar["open"], bar["close"])
            assert 0 < bar["low"] <= min(bar["open"], bar["close"])
            assert bar["session"] in {"PH", "RH", "AH"}
            datetime.fromisoformat(bar["time"]).astimezone(timezone.utc)

    out_file = tmp_path / "ext_day.json"
    assert mod.main(["--output", str(out_file), "--include-extended"]) == 0
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded == ext


def test_startup_shortcut_create_passes_timeout_and_capture_output(tmp_path, monkeypatch):
    sc = _load_tool("startup_shortcut")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(sc.Path, "exists", lambda self: True)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sc.sys, "platform", "win32")
    monkeypatch.setattr(sc.subprocess, "run", fake_run)
    lnk = sc.create()
    assert lnk == sc.shortcut_path()
    assert len(calls) == 1
    _, kwargs = calls[0]
    assert kwargs["check"] is True
    assert kwargs["timeout"] == 30
    assert kwargs["capture_output"] is True
    assert kwargs["creationflags"] == getattr(sc.subprocess, "CREATE_NO_WINDOW", 0x08000000)


def test_launch_shortcut_and_ensure_defaults(tmp_path, monkeypatch):
    sc = _load_tool("startup_shortcut")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    pyw = sc.Path(sc.sys.executable).with_name("pythonw.exe")
    orig_exists = sc.Path.exists

    def _fake_exists(self):
        if self == pyw:
            return True
        return orig_exists(self)

    monkeypatch.setattr(sc.Path, "exists", _fake_exists)

    runs = []

    def _fake_run(cmd, **kwargs):
        lnk = sc.Path(kwargs["env"]["SAW_LNK"])
        lnk.parent.mkdir(parents=True, exist_ok=True)
        lnk.write_text("lnk")
        runs.append(dict(kwargs["env"]))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sc.subprocess, "run", _fake_run)

    # First run creates BOTH startup and Ctrl+Alt+S launch shortcuts
    res = sc.ensure_default_shortcuts()
    assert res == {"startup": True, "launch_hotkey": True}
    assert sc.is_installed() and sc.is_launch_shortcut_installed()
    assert len(runs) == 2
    by_lnk = {r["SAW_LNK"]: r for r in runs}
    assert by_lnk[str(sc.shortcut_path())]["SAW_HOTKEY"] == ""
    assert by_lnk[str(sc.launch_shortcut_path())]["SAW_HOTKEY"] == "Ctrl+Alt+S"

    # Second run is idempotent with zero PowerShell invocations
    res2 = sc.ensure_default_shortcuts()
    assert res2 == {"startup": True, "launch_hotkey": True}
    assert len(runs) == 2

    # Removal cleans launch shortcut
    assert sc.remove_launch_shortcut() is True
    assert not sc.is_launch_shortcut_installed()
    assert sc.remove_launch_shortcut() is False
