"""Run pytest on an isolated hidden Windows virtual desktop (zero flashes / focus stealing).

Uses only Python stdlib (`ctypes` with `CreateDesktopW` + `CreateProcessW` and
`STARTUPINFOW.lpDesktop`). Never calls `SwitchDesktop`, so every Tk window, focus
transition, alpha/geometry call, and modal executes on a real Win32 desktop out of sight.
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import BinaryIO, Optional

log = logging.getLogger("saw.run_tests_hidden")

HIDDEN_DESKTOP_ENV = "STOCK_WIDGET_HIDDEN_DESKTOP"
DEFAULT_PYTEST_ARGS: tuple[str, ...] = ("-p", "no:cacheprovider", "-q")

# Win32 constants
_GENERIC_READ = 0x80000000
_GENERIC_ALL = 0x10000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_HANDLE_FLAG_INHERIT = 0x00000001
_STARTF_USESTDHANDLES = 0x00000100
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_WAIT_TIMEOUT = 0x00000102
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_READ_CHUNK_BYTES = 4096
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def build_pytest_args(argv: Optional[list[str]] = None) -> list[str]:
    """Return pytest arguments, applying default flags when none are supplied."""
    if not argv:
        return list(DEFAULT_PYTEST_ARGS)
    args = list(argv)
    if args[0] == "--":
        args = args[1:]
        if not args:
            return list(DEFAULT_PYTEST_ARGS)
    return args


def build_command(pytest_args: list[str], python_exe: Optional[str] = None) -> list[str]:
    """Build the full python -m pytest command line."""
    return [python_exe or sys.executable, "-m", "pytest", *pytest_args]


def _resolve_cwd(cwd: Optional[str] = None) -> str:
    if cwd:
        return str(cwd)
    here = Path(os.getcwd())
    if (here / "tests").is_dir():
        return str(here)
    return str(Path(__file__).resolve().parent.parent)


def _build_env_block(env_map: dict[str, str]) -> ctypes.Array:
    """Build a sorted UTF-16LE double-NUL-terminated Win32 environment block."""
    entries = [
        f"{k}={v}"
        for k, v in sorted(env_map.items(), key=lambda kv: kv[0].upper())
    ]
    payload = ("\0".join(entries) + "\0\0").encode("utf-16-le")
    return ctypes.create_string_buffer(payload, len(payload))


def _is_valid_handle(h) -> bool:
    if not h:
        return False
    val = int(h.value) if hasattr(h, "value") else int(h)
    return val != 0 and val != int(_INVALID_HANDLE_VALUE or -1)


class _TextSinkAdapter:
    """Adapt a text-only stream (no `.buffer`) to accept raw byte chunks."""

    def __init__(self, stream) -> None:
        self._stream = stream

    def write(self, data: bytes) -> int:
        self._stream.write(data.decode("utf-8", errors="replace"))
        return len(data)

    def flush(self) -> None:
        flush_fn = getattr(self._stream, "flush", None)
        if callable(flush_fn):
            flush_fn()


def _resolve_binary_sink(explicit: Optional[BinaryIO], fallback) -> tuple[BinaryIO, Optional[BinaryIO]]:
    """Return `(sink, owned_handle_to_close)` supporting streams without `.buffer` and `None`."""
    if explicit is not None:
        return explicit, None
    buf = getattr(fallback, "buffer", None)
    if buf is not None:
        return buf, None
    if fallback is not None and callable(getattr(fallback, "write", None)):
        return _TextSinkAdapter(fallback), None  # type: ignore[return-value]
    fh = open(os.devnull, "wb")
    return fh, fh


def _run_on_hidden_desktop_win32(
    cmd: list[str],
    *,
    cwd: str,
    env_map: dict[str, str],
    desktop_prefix: str = "StockWidgetTests",
    stdout_stream: Optional[BinaryIO] = None,
    stderr_stream: Optional[BinaryIO] = None,
) -> tuple[int, bool]:
    """Execute `cmd` on a newly created hidden Win32 desktop and return (exit_code, desktop_closed)."""
    from ctypes import wintypes as wt

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wt.DWORD),
            ("lpSecurityDescriptor", wt.LPVOID),
            ("bInheritHandle", wt.BOOL),
        ]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("lpReserved", wt.LPWSTR),
            ("lpDesktop", wt.LPWSTR),
            ("lpTitle", wt.LPWSTR),
            ("dwX", wt.DWORD),
            ("dwY", wt.DWORD),
            ("dwXSize", wt.DWORD),
            ("dwYSize", wt.DWORD),
            ("dwXCountChars", wt.DWORD),
            ("dwYCountChars", wt.DWORD),
            ("dwFillAttribute", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("wShowWindow", wt.WORD),
            ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wt.HANDLE),
            ("hStdOutput", wt.HANDLE),
            ("hStdError", wt.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wt.HANDLE),
            ("hThread", wt.HANDLE),
            ("dwProcessId", wt.DWORD),
            ("dwThreadId", wt.DWORD),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.CreateDesktopW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.LPVOID, wt.DWORD, wt.DWORD, wt.LPVOID]
    user32.CreateDesktopW.restype = wt.HANDLE
    user32.CloseDesktop.argtypes = [wt.HANDLE]
    user32.CloseDesktop.restype = wt.BOOL

    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wt.HANDLE),
        ctypes.POINTER(wt.HANDLE),
        ctypes.POINTER(SECURITY_ATTRIBUTES),
        wt.DWORD,
    ]
    kernel32.CreatePipe.restype = wt.BOOL
    kernel32.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
    kernel32.SetHandleInformation.restype = wt.BOOL
    kernel32.CreateFileW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.POINTER(SECURITY_ATTRIBUTES),
        wt.DWORD,
        wt.DWORD,
        wt.HANDLE,
    ]
    kernel32.CreateFileW.restype = wt.HANDLE
    kernel32.CreateProcessW.argtypes = [
        wt.LPCWSTR,
        wt.LPWSTR,
        wt.LPVOID,
        wt.LPVOID,
        wt.BOOL,
        wt.DWORD,
        wt.LPVOID,
        wt.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW),
        ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wt.BOOL
    kernel32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wt.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
    kernel32.SetInformationJobObject.restype = wt.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wt.BOOL
    kernel32.ResumeThread.argtypes = [wt.HANDLE]
    kernel32.ResumeThread.restype = wt.DWORD
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateProcess.restype = wt.BOOL
    kernel32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
    kernel32.ReadFile.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    def _safe_close(handle) -> None:
        if _is_valid_handle(handle):
            kernel32.CloseHandle(handle)

    out_sink, own_out = _resolve_binary_sink(stdout_stream, sys.stdout)
    err_sink, own_err = _resolve_binary_sink(stderr_stream, sys.stderr)

    desk_name = f"{desktop_prefix}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    h_desk = user32.CreateDesktopW(desk_name, None, None, 0, _GENERIC_ALL, None)
    if not _is_valid_handle(h_desk):
        if own_out is not None:
            own_out.close()
        if own_err is not None:
            own_err.close()
        err = ctypes.get_last_error()
        raise OSError(err, f"CreateDesktopW({desk_name!r}) failed (Win32 error {err})")

    r_out = wt.HANDLE()
    w_out = wt.HANDLE()
    r_err = wt.HANDLE()
    w_err = wt.HANDLE()
    h_in = wt.HANDLE()
    h_job = wt.HANDLE()
    pi = PROCESS_INFORMATION()
    resumed = False
    desktop_closed = False
    exit_code = 1

    try:
        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
        if not kernel32.CreatePipe(ctypes.byref(r_out), ctypes.byref(w_out), ctypes.byref(sa), 0):
            err = ctypes.get_last_error()
            raise OSError(err, f"CreatePipe(stdout) failed (Win32 error {err})")
        if not kernel32.SetHandleInformation(r_out, _HANDLE_FLAG_INHERIT, 0):
            err = ctypes.get_last_error()
            raise OSError(err, f"SetHandleInformation(r_out) failed (Win32 error {err})")

        if not kernel32.CreatePipe(ctypes.byref(r_err), ctypes.byref(w_err), ctypes.byref(sa), 0):
            err = ctypes.get_last_error()
            raise OSError(err, f"CreatePipe(stderr) failed (Win32 error {err})")
        if not kernel32.SetHandleInformation(r_err, _HANDLE_FLAG_INHERIT, 0):
            err = ctypes.get_last_error()
            raise OSError(err, f"SetHandleInformation(r_err) failed (Win32 error {err})")

        h_in = kernel32.CreateFileW(
            "NUL",
            _GENERIC_READ,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            ctypes.byref(sa),
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not _is_valid_handle(h_in):
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateFileW('NUL') failed (Win32 error {err})")

        h_job = kernel32.CreateJobObjectW(None, None)
        if _is_valid_handle(h_job):
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                h_job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                _safe_close(h_job)
                h_job = wt.HANDLE()

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.lpDesktop = f"WinSta0\\{desk_name}"
        si.dwFlags = _STARTF_USESTDHANDLES
        si.hStdInput = h_in
        si.hStdOutput = w_out
        si.hStdError = w_err

        cmd_line = subprocess.list2cmdline(cmd)
        cmd_buf = ctypes.create_unicode_buffer(cmd_line)
        env_buf = _build_env_block(env_map)
        creation_flags = _CREATE_NO_WINDOW | _CREATE_SUSPENDED | _CREATE_UNICODE_ENVIRONMENT

        ok = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            True,
            creation_flags,
            env_buf,
            cwd,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateProcessW failed (Win32 error {err})")

        # Close parent copies of inherited child ends immediately so EOF is observed on exit.
        _safe_close(w_out)
        w_out = wt.HANDLE()
        _safe_close(w_err)
        w_err = wt.HANDLE()
        _safe_close(h_in)
        h_in = wt.HANDLE()

        if _is_valid_handle(h_job):
            if not kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
                err = ctypes.get_last_error()
                log.warning("AssignProcessToJobObject failed (Win32 error %d)", err)
                _safe_close(h_job)
                h_job = wt.HANDLE()
        if kernel32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
            err = ctypes.get_last_error()
            kernel32.TerminateProcess(pi.hProcess, 1)
            kernel32.WaitForSingleObject(pi.hProcess, 3000)
            raise OSError(err, f"ResumeThread failed (Win32 error {err})")
        resumed = True

        def _pump(handle_val, sink: BinaryIO) -> None:
            buf = ctypes.create_string_buffer(_READ_CHUNK_BYTES)
            nread = wt.DWORD()
            while True:
                ok_read = kernel32.ReadFile(handle_val, buf, _READ_CHUNK_BYTES, ctypes.byref(nread), None)
                if not ok_read or nread.value == 0:
                    break
                sink.write(buf.raw[: nread.value])
                sink.flush()

        t_out = threading.Thread(target=_pump, args=(r_out.value, out_sink), daemon=True)
        t_err = threading.Thread(target=_pump, args=(r_err.value, err_sink), daemon=True)
        t_out.start()
        t_err.start()

        interrupted = False
        try:
            while kernel32.WaitForSingleObject(pi.hProcess, 100) == _WAIT_TIMEOUT:
                pass
        except KeyboardInterrupt:
            interrupted = True
            kernel32.TerminateProcess(pi.hProcess, 130)
            kernel32.WaitForSingleObject(pi.hProcess, 3000)

        # Close job object (KILL_ON_JOB_CLOSE) before joining pump threads so stray
        # grandchildren cannot keep stdout/stderr pipes open and hang joins.
        _safe_close(h_job)
        h_job = wt.HANDLE()

        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)

        if interrupted:
            exit_code = 130
        else:
            code = wt.DWORD()
            if kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code)):
                exit_code = int(code.value)
            else:
                exit_code = 1
    finally:
        if not resumed and _is_valid_handle(pi.hProcess):
            kernel32.TerminateProcess(pi.hProcess, 1)
            kernel32.WaitForSingleObject(pi.hProcess, 3000)
        _safe_close(w_out)
        _safe_close(w_err)
        _safe_close(h_in)
        _safe_close(r_out)
        _safe_close(r_err)
        _safe_close(pi.hThread)
        _safe_close(pi.hProcess)
        _safe_close(h_job)
        if own_out is not None:
            try:
                own_out.close()
            except Exception:
                pass
        if own_err is not None:
            try:
                own_err.close()
            except Exception:
                pass
        last_err = 0
        for _ in range(10):
            if user32.CloseDesktop(h_desk):
                desktop_closed = True
                break
            last_err = ctypes.get_last_error()
            time.sleep(0.025)
        if not desktop_closed:
            log.warning(
                "CloseDesktop(%r) failed after retries (Win32 error %d)",
                desk_name,
                last_err,
            )

    return exit_code, desktop_closed


def run_on_hidden_desktop(
    cmd: list[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    desktop_prefix: str = "StockWidgetTests",
) -> int:
    """Run `cmd` on an isolated hidden Windows desktop (falls back to direct call if non-Windows or nested)."""
    resolved_cwd = _resolve_cwd(cwd)
    env_map = dict(os.environ)
    if env:
        env_map.update(env)
    env_map[HIDDEN_DESKTOP_ENV] = "1"
    env_map["PYTHONUNBUFFERED"] = "1"

    if os.name != "nt" or os.environ.get(HIDDEN_DESKTOP_ENV) == "1":
        return int(subprocess.call(cmd, cwd=resolved_cwd, env=env_map))

    exit_code, _closed = _run_on_hidden_desktop_win32(
        cmd,
        cwd=resolved_cwd,
        env_map=env_map,
        desktop_prefix=desktop_prefix,
    )
    return exit_code


def main(argv: Optional[list[str]] = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    pytest_args = build_pytest_args(raw_args)
    cmd = build_command(pytest_args)
    return run_on_hidden_desktop(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
