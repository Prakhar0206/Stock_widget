"""Tests for the hidden Windows virtual desktop pytest runner (tools/run_tests_hidden.py)."""
from __future__ import annotations

import io
import os
import subprocess
import sys

import pytest

from tools import run_tests_hidden as rth


def test_build_pytest_args_defaults_and_passthrough():
    assert rth.build_pytest_args(None) == ["-p", "no:cacheprovider", "-q"]
    assert rth.build_pytest_args([]) == ["-p", "no:cacheprovider", "-q"]
    assert rth.build_pytest_args(["--"]) == ["-p", "no:cacheprovider", "-q"]
    assert rth.build_pytest_args(["--", "tests/x.py", "-k", "foo"]) == ["tests/x.py", "-k", "foo"]
    assert rth.build_pytest_args(["tests/y.py", "-v"]) == ["tests/y.py", "-v"]


def test_build_env_block_encodes_utf16le_with_double_nul():
    buf = rth._build_env_block({"b_key": "two", rth.HIDDEN_DESKTOP_ENV: "1", "A_KEY": "one"})
    raw = buf.raw
    assert raw.endswith(b"\x00\x00\x00\x00")
    decoded = raw.decode("utf-16-le")
    assert decoded.endswith("\0\0")
    parts = [p for p in decoded[:-2].split("\0") if p]
    assert parts == ["A_KEY=one", "b_key=two", f"{rth.HIDDEN_DESKTOP_ENV}=1"]


def test_run_on_hidden_desktop_skips_nesting_when_already_hidden(monkeypatch):
    seen = {}

    def fake_call(cmd, cwd=None, env=None):
        seen["cmd"] = cmd
        seen["cwd"] = cwd
        seen["env"] = env
        return 42

    monkeypatch.setenv(rth.HIDDEN_DESKTOP_ENV, "1")
    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setattr(
        rth,
        "_run_on_hidden_desktop_win32",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not nest hidden desktops")),
    )

    rc = rth.run_on_hidden_desktop(["python", "-m", "pytest"], cwd=".")
    assert rc == 42
    assert seen["cmd"] == ["python", "-m", "pytest"]
    assert seen["env"][rth.HIDDEN_DESKTOP_ENV] == "1"
    assert seen["env"]["PYTHONUNBUFFERED"] == "1"


@pytest.mark.skipif(os.name != "nt", reason="Windows-only hidden virtual desktop test")
def test_win32_hidden_desktop_runs_tk_and_propagates_exit_codes():
    out1, err1 = io.BytesIO(), io.BytesIO()
    env_map = dict(os.environ)
    env_map[rth.HIDDEN_DESKTOP_ENV] = "1"
    env_map["PYTHONUNBUFFERED"] = "1"

    code1, closed1 = rth._run_on_hidden_desktop_win32(
        [sys.executable, "-c", "import tkinter as tk; r=tk.Tk(); r.update(); r.destroy(); print('HIDDEN_TK_OK')"],
        cwd=os.getcwd(),
        env_map=env_map,
        desktop_prefix="StockWidgetRunnerTest",
        stdout_stream=out1,
        stderr_stream=err1,
    )
    assert code1 == 0
    assert closed1 is True
    assert b"HIDDEN_TK_OK" in out1.getvalue()

    out2, err2 = io.BytesIO(), io.BytesIO()
    code2, closed2 = rth._run_on_hidden_desktop_win32(
        [sys.executable, "-c", "import sys; sys.stderr.write('BOOM\\n'); raise SystemExit(7)"],
        cwd=os.getcwd(),
        env_map=env_map,
        desktop_prefix="StockWidgetRunnerTest",
        stdout_stream=out2,
        stderr_stream=err2,
    )
    assert code2 == 7
    assert closed2 is True
    assert b"BOOM" in err2.getvalue()
