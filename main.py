"""Stock Alert Widget: entry point. Start with:  pythonw main.py   (no console window).
Alert-only tool: it never places orders and never tells you to buy or sell.

Options:
  --mock            demo mode: scripted prices, no API key, separate data folder (nothing real is touched)
  --data-dir PATH   use another data folder instead of %APPDATA%\\StockAlertWidget
"""
import argparse
import hashlib
import io
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from config import (BudgetError, Config, check_budget, combine_api_keys, data_dir,
                    get_api_keys, load_config, min_poll_seconds)
from market_clock import Session

log = logging.getLogger("saw.main")
HK_EDIT, HK_ACK, HK_MUTE, HK_HIDE, HK_RESTART, HK_MINI = (
    1, 2, 3, 4, 5, 6
)   # Alt+Shift+W, Alt+A, Alt+M, Alt+Shift+H, Ctrl+Alt+Shift+R, Alt+Shift+T
PUMP_MS, DRAIN_MS, HOUSEKEEP_MS = 40, 250, 5000
WAKE_GAP_S = 30                                # a timer that fires 30 s late means the PC slept
DEMO_POLL_S = 15                               # demo prices move quickly; 15 s keeps the call budget valid
DEMO_BANNER = "DEMO MODE: scripted prices, not real market data. Nothing here is real."


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="main.py", description="Stock Alert Widget (alert-only, not financial advice)")
    p.add_argument("--mock", action="store_true",
                   help="demo mode: scripted prices, no API key, separate demo data folder")
    p.add_argument("--data-dir", default=None, metavar="PATH",
                   help="data folder (default: %%APPDATA%%\\StockAlertWidget, or ...\\StockAlertWidget_demo with --mock)")
    return p.parse_args(argv)


def resolve_data_dir(args, environ=os.environ) -> Path:
    """--data-dir wins. Demo mode gets its own folder so it can never touch your real watchlist."""
    if args.data_dir:
        return data_dir(Path(args.data_dir))
    if args.mock:
        base = environ.get("APPDATA")
        root = Path(base) if base else Path.home()
        return data_dir(root / ("StockAlertWidget_demo" if base else ".StockAlertWidget_demo"))
    return data_dir()


def relaunch_self(argv=None, executable: Optional[str] = None) -> subprocess.Popen:
    """Spawn a detached replacement process using sys.executable and CLI args."""
    exe = executable or sys.executable
    raw_args = list(sys.argv[1:] if argv is None else argv)
    args: list[str] = []
    i = 0
    while i < len(raw_args):
        tok = raw_args[i]
        if tok == "--data-dir" and i + 1 < len(raw_args):
            args.append(tok)
            args.append(str(Path(raw_args[i + 1]).resolve()))
            i += 2
            continue
        if isinstance(tok, str) and tok.startswith("--data-dir="):
            raw_val = tok.split("=", 1)[1]
            args.append(f"--data-dir={Path(raw_val).resolve()}")
            i += 1
            continue
        args.append(tok)
        i += 1
    script = str(Path(__file__).resolve())
    flags = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )
    return subprocess.Popen(
        [exe, script, *args],
        cwd=str(Path(__file__).resolve().parent),
        creationflags=flags,
        close_fds=True,
    )


@dataclass
class Runtime:
    cfg: Config
    folder: Path
    provider: object
    polling: bool
    session_override: Optional[Session]
    warnings: list
    mutex_name: str
    demo: bool
    num_keys: int = 0                             # size of the Finnhub key pool (0 = none / demo)
    env_keys: list = field(default_factory=list, repr=False)


def watchlist_size(folder: Path) -> Optional[int]:
    """Best-effort symbol count of watchlist.json. None when the file is missing or its layout is not
    recognised: the caller then simply skips the extra budget check."""
    try:
        data = json.loads((Path(folder) / "watchlist.json").read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for name in ("symbols", "watchlist", "items", "stocks"):
            if isinstance(data.get(name), (list, dict)):
                return len(data[name])
    return None


def enforce_budget(cfg: Config, folder: Path, num_keys: int, warnings: list):
    """Check the real watchlist against the key pool's call budget. config.json is validated for
    max_symbols already; this catches a hand-edited watchlist that is longer. Over budget never
    crashes the app: polling is slowed to the fastest safe interval and a warning is shown."""
    n = watchlist_size(folder)
    if not n:
        return cfg, warnings
    try:
        check_budget(n, cfg.poll_seconds, num_keys=num_keys)
        return cfg, warnings
    except BudgetError as exc:
        safe = min_poll_seconds(n, num_keys)
        log.warning("call budget exceeded; polling slowed from %s s to %s s", cfg.poll_seconds, safe)
        return replace(cfg, poll_seconds=safe), warnings + [f"{exc} Polling slowed to every {safe} s."]


def forward_pool_notices(provider, warnings: list) -> None:
    """Move key-pool events ("key #3 was rejected ...") from the provider onto the widget's warnings."""
    pop = getattr(provider, "pop_notices", None)
    if callable(pop):
        for msg in pop():
            if "works again and is back in rotation" in msg:
                # Drop matching stale "was rejected" warning for the same key #N
                prefix = msg.split(" works again", 1)[0]
                warnings[:] = [w for w in warnings if not (prefix in w and "was rejected" in w)]
            if msg not in warnings:
                warnings.append(msg)


def _bootstrap_windows_shortcuts(ctrl, rt: Runtime, args) -> None:
    """Create default Windows Startup and Ctrl+Alt+S launch shortcuts on live first run."""
    if sys.platform != "win32" or rt.demo or getattr(args, "data_dir", None):
        return
    if ctrl.shortcuts_bootstrapped():
        return
    from tools import startup_shortcut

    def on_done(_res, exc):
        if exc is None:
            ctrl.mark_shortcuts_bootstrapped()
        else:
            log.warning("could not create default Windows shortcuts: %s", exc)

    ctrl.run_call(startup_shortcut.ensure_default_shortcuts, on_done)


def resolve_mutex_name(args) -> str:
    base = ("Local\\StockAlertWidget_SingleInstance_DEMO"
            if getattr(args, "mock", False)
            else "Local\\StockAlertWidget_SingleInstance")
    raw_dir = getattr(args, "data_dir", None)
    if not raw_dir:
        return base
    norm = os.path.normcase(str(Path(raw_dir).resolve()))
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"{base}_{digest}"


def build_runtime(args, environ=os.environ) -> Runtime:
    """Everything decided before any window exists (kept separate so it can be tested)."""
    from providers.finnhub import FinnhubProvider
    from providers.mock import DEMO_WATCHLIST, DemoProvider, MockProvider
    from store import atomic_write_json

    folder = resolve_data_dir(args, environ)
    mutex_name = resolve_mutex_name(args)
    env_keys = [] if args.mock else get_api_keys(environ)    # environment only; never logged or written
    cfg, warnings = load_config(folder / "config.json", env_keys=env_keys)
    if args.mock:
        if not (folder / "watchlist.json").exists():
            atomic_write_json(folder / "watchlist.json", DEMO_WATCHLIST)
        provider = DemoProvider()
        provider.key_source = "demo"
        return Runtime(replace(cfg, poll_seconds=DEMO_POLL_S, num_keys=4, adaptive_polling=False), folder, provider, True, Session.REGULAR,
                       [DEMO_BANNER] + warnings, mutex_name, True, num_keys=4, env_keys=[])
    keys = combine_api_keys(env_keys, list(cfg.api_keys))
    if keys:
        from store import register_keys_for_redaction
        register_keys_for_redaction(keys)
    if keys:
        cfg = replace(cfg, num_keys=max(1, len(keys)))
        if len(keys) >= 4 and cfg.poll_seconds == 60:
            try:
                check_budget(cfg.max_symbols, 15, num_keys=len(keys))
            except BudgetError:
                pass
            else:
                cfg = replace(cfg, poll_seconds=15)
        cfg, warnings = enforce_budget(cfg, folder, len(keys), warnings)
    provider = FinnhubProvider(keys) if keys else MockProvider({})
    if env_keys and cfg.api_keys:
        provider.key_source = "both"
    elif env_keys:
        provider.key_source = "environment"
    elif cfg.api_keys:
        provider.key_source = "config.json"
    else:
        provider.key_source = "none"
    return Runtime(cfg, folder, provider, bool(keys), None, warnings, mutex_name, False,
                   len(keys), env_keys=env_keys)


class MutexGuard:
    """Owns the Win32 single-instance mutex handle and releases it with CloseHandle().
    close() is idempotent and never raises, so it is safe in shutdown and error paths."""

    def __init__(self, handle):
        self._h = handle

    def close(self) -> None:
        h, self._h = self._h, None
        if not h:
            return
        try:
            closer = getattr(h, "close", None)              # already a wrapper object
            if callable(closer):
                closer()
                return
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(h)
        except Exception as exc:
            log.info("mutex close failed: %s", type(exc).__name__)

    def __del__(self):
        self.close()


class _LoggingStream(io.TextIOBase):
    """Forwards pythonw stderr writes to saw.main logging once setup_logging() is active."""

    def __init__(self, logger: logging.Logger):
        self._logger = logger
        self._buf = ""

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        if not s:
            return 0
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.rstrip("\r")
            if line:
                self._logger.error("stderr: %s", line)
        return len(s)

    def flush(self) -> None:
        if self._buf:
            line = self._buf.rstrip("\r\n")
            self._buf = ""
            if line:
                self._logger.error("stderr: %s", line)


class _NullStream(io.TextIOBase):
    """Discard writes without opening an OS devnull fd (prevents ResourceWarning leaks)."""
    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        return len(s) if s else 0

    def flush(self) -> None:
        pass


def _win32_event_api():
    """Return kernel32 with explicit 64-bit-safe HANDLE prototypes for event IPC."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenEventW.restype = wintypes.HANDLE
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _fix_pythonw_streams() -> Optional[io.StringIO]:
    """Under pythonw there is no console: sys.stdout/stderr are None and argparse would crash.
    Capture sys.stderr in an in-memory buffer instead of discarding to os.devnull so early
    startup errors before setup_logging() remain visible."""
    if sys.stdout is None:
        sys.stdout = _NullStream()
    if sys.stderr is None:
        buf = io.StringIO()
        sys.stderr = buf
        return buf
    return None


def _record_early_startup_failure(err_buf: Optional[io.StringIO], exc: BaseException,
                                  folder: Optional[Path] = None) -> None:
    """Persist early pythonw startup errors (before setup_logging) to startup_error.log."""
    if isinstance(exc, SystemExit) and exc.code in (None, 0):
        return
    parts = []
    if err_buf is not None:
        captured = err_buf.getvalue().strip()
        if captured:
            parts.append(captured)
    if isinstance(exc, SystemExit):
        parts.append(f"SystemExit: {exc.code}")
    else:
        parts.append("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
    text = "\n".join(p for p in parts if p)
    if not text:
        return
    try:
        target_dir = folder if folder is not None else data_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            from store import redact
            text = redact(text)
        except Exception:
            pass
        with open(target_dir / "startup_error.log", "a", encoding="utf-8", newline="\n") as f:
            f.write(text + "\n")
    except Exception:
        pass


def run(argv=None) -> None:
    early_stderr = _fix_pythonw_streams()
    folder: Optional[Path] = None
    try:
        args = parse_args(argv)
        if sys.platform != "win32":
            sys.exit("The Stock Alert Widget only runs on Windows.")
        import tkinter as tk

        import desktop_layer as dl
        from app_core import AppController
        from notifier import Notifier, WindowsBackends
        from scheduler import Scheduler
        from store import Store, setup_logging
        from ui.common import TkTimers
        from ui.popup import AlertPopup
        from ui.widget import WidgetView, merged_look
        from market_clock import utcnow

        dl.set_dpi_aware()
        folder = resolve_data_dir(args)
        raw_mutex = dl.single_instance(resolve_mutex_name(args))
        if raw_mutex is None:
            # Signal an already-running (possibly privacy-hidden) instance to unhide.
            if sys.platform == "win32":
                try:
                    k32 = _win32_event_api()
                    ev_name = f"{resolve_mutex_name(args)}_Unhide"
                    h_ev = k32.OpenEventW(0x0002, False, ev_name)
                    if h_ev:
                        k32.SetEvent(h_ev)
                        k32.CloseHandle(h_ev)
                except Exception:
                    pass
            return                                  # a second copy exits silently
    except BaseException as exc:
        _record_early_startup_failure(early_stderr, exc, folder)
        raise
    res = {"mutex": MutexGuard(raw_mutex), "unhide_evt": None, "ws": None, "sched": None, "layer": None,
           "ctrl": None, "root": None, "provider": None, "notifier": None, "view": None, "q": None,
           "done": False, "restart": False}

    def step(label, fn):                        # one failing teardown step must not skip the rest
        try:
            fn()
        except Exception as exc:
            log.warning("shutdown step '%s' failed: %s", label, type(exc).__name__)

    def shutdown():                             # idempotent: quit_app() and the finally block both call it
        if res["done"]:
            return
        res["done"] = True

        def _stop_notifier():
            n = res["notifier"]
            if n is None:
                return
            stop_sound = getattr(n, "_stop_sound", None)
            if callable(stop_sound):
                stop_sound()
            esc_h = getattr(n, "_esc_h", None)
            if esc_h is not None and getattr(n, "t", None) is not None:
                n.t.cancel(esc_h)
                n._esc_h = None
            b = getattr(n, "b", None)
            if b is not None and callable(getattr(b, "popup_close", None)):
                b.popup_close()
            if b is not None and callable(getattr(b, "close", None)):
                b.close()

        step("notifier", _stop_notifier)
        if res["view"] is not None:
            step("view cleanup", res["view"].cleanup)
        if res["ws"] is not None:
            step("websocket", res["ws"].close)
        if res["sched"] is not None:
            stop_fn = getattr(res["sched"], "stop", None)
            if callable(stop_fn):
                step("scheduler stop", stop_fn)
            join_fn = getattr(res["sched"], "join", None)
            if callable(join_fn):
                is_alive = getattr(res["sched"], "is_alive", None)
                if not callable(is_alive) or is_alive():
                    step("scheduler join", lambda: join_fn(timeout=2.0))
            step("scheduler", res["sched"].close)          # stops polling and closes the provider session after join
        else:
            closer = getattr(res["provider"], "close", None)
            if callable(closer):
                step("provider", closer)
        if res["q"] is not None:
            def _drain_q():
                while not res["q"].empty():
                    try:
                        res["q"].get_nowait()
                    except queue.Empty:
                        break
            step("drain queue", _drain_q)
        if res["layer"] is not None:
            step("layer", res["layer"].quit)
        if res["ctrl"] is not None:
            step("save state", res["ctrl"].mark_shutdown)
        if res["root"] is not None:
            step("window", res["root"].destroy)
        if res["unhide_evt"]:
            def _close_unhide_evt():
                h = res["unhide_evt"]
                res["unhide_evt"] = None
                if h and sys.platform == "win32":
                    _win32_event_api().CloseHandle(h)
            step("unhide event", _close_unhide_evt)
        step("mutex", res["mutex"].close)

    logging_ready = False
    try:
        setup_logging(folder)
        logging_ready = True
        try:
            from store import register_keys_for_redaction
            from config import _split_keys
            pre_keys = list(get_api_keys())
            cfg_file = Path(folder) / "config.json"
            if cfg_file.exists():
                raw_cfg = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw_cfg, dict):
                    raw_ak = raw_cfg.get("api_keys")
                    if isinstance(raw_ak, str):
                        pre_keys.extend(_split_keys(raw_ak))
                    elif isinstance(raw_ak, list):
                        for item in raw_ak:
                            if isinstance(item, str):
                                pre_keys.extend(_split_keys(item))
            if pre_keys:
                register_keys_for_redaction(pre_keys)
        except Exception:
            pass
        if early_stderr is not None:
            captured = early_stderr.getvalue().strip()
            if captured:
                log.warning("early stderr before logging setup: %s", captured)
            sys.stderr = _LoggingStream(log)
        rt = build_runtime(args)
        res["provider"] = rt.provider
        cfg = rt.cfg
        store = Store(rt.folder)
        try:
            store.prune_alert_log(archive=True)
        except Exception:
            log.exception("alert log prune failed")

        root = tk.Tk()
        res["root"] = root
        root.report_callback_exception = lambda *a: log.error("UI error", exc_info=a)
        layer = dl.DesktopLayer(root, merged_look(cfg.look))
        res["layer"] = layer
        holder = {}
        popup = AlertPopup(
            root,
            make_window=dl.make_popup_window,
            on_open_chart=lambda sym: holder["ctrl"].open_chart(sym) if "ctrl" in holder else None,
        )
        backends = WindowsBackends(
            popup=popup,
            flash_cb=lambda s, ms: holder["view"].flash(s, ms) if "view" in holder else None,
        )
        notifier = Notifier(cfg, backends, TkTimers(root), utcnow)
        res["notifier"] = notifier
        q = queue.Queue()
        res["q"] = q
        ctrl = AppController(cfg, store, rt.provider, notifier, warnings=rt.warnings, polling_enabled=rt.polling,
                             session_override=rt.session_override)
        ctrl.config_path = rt.folder / "config.json"
        ctrl.env_keys = list(rt.env_keys)
        ctrl.is_demo = bool(rt.demo)
        ctrl.allow_live_calendar = (not rt.demo)
        holder["ctrl"] = ctrl
        res["ctrl"] = ctrl
        sched = Scheduler(rt.provider, ctrl.symbols, q, cfg)
        res["sched"] = sched
        sched.provider_session = rt.session_override
        ctrl.run_call, ctrl.poll_now = sched.run_call, sched.request_now

        from providers.finnhub import FinnhubProvider as _FP

        def _start_ws_stream(start_now: bool = False):
            if res["ws"] is not None or rt.demo:
                return
            prov = ctrl.provider
            if not isinstance(prov, _FP) or prov.key_count <= 0:
                return
            from providers.finnhub_ws import FinnhubWebSocketStream

            def _ws_keys():
                snap_fn = getattr(ctrl.provider, "get_healthy_keys_snapshot", None)
                if callable(snap_fn):
                    return list(snap_fn())
                return [(idx, key) for idx, key in enumerate(getattr(ctrl.provider, "_keys", []) or [], start=1)]

            def _is_rh_active():
                return bool(ctrl.session(utcnow()) == Session.REGULAR)

            ws_stream = FinnhubWebSocketStream(
                _ws_keys,
                ctrl.symbols,
                ctrl.seed_tick_for,
                _is_rh_active,
                q,
                enabled=ctrl.get_ws_streaming_enabled(),
                on_disconnect=sched.request_now,
                on_key_rejected=getattr(ctrl.provider, "mark_key_rejected_by_value", None),
            )
            res["ws"] = ws_stream
            ctrl.ws_stream = ws_stream
            sched.ws_live_fn = ws_stream.is_streaming_live
            ctrl.on_ws_setting_changed = lambda on: (ws_stream.set_enabled(on, blocking=False), sched.request_now())
            ctrl.on_symbols_changed = lambda: ws_stream.sync_symbols(blocking=False)
            if start_now:
                ws_stream.start()

        _last_poll_cfg = [(cfg.poll_seconds, cfg.extended_hours, cfg.adaptive_polling, cfg.max_symbols)]

        def _on_config_changed(new_cfg: Config):
            prev_poll = _last_poll_cfg[0]
            cur_poll = (new_cfg.poll_seconds, new_cfg.extended_hours, new_cfg.adaptive_polling, new_cfg.max_symbols)
            _last_poll_cfg[0] = cur_poll
            sched.cfg = new_cfg
            if cur_poll != prev_poll and sched.is_alive() and not getattr(sched, "paused", False):
                sched.request_now()
            v = holder.get("view")
            if v is not None:
                v.refresh(force=False)

        def _on_keys_updated(combined_keys: list[str]):
            from store import register_keys_for_redaction
            if combined_keys:
                register_keys_for_redaction(combined_keys)
            if rt.demo:
                return
            src = (
                "both" if (ctrl.env_keys and ctrl.cfg.api_keys)
                else ("environment" if ctrl.env_keys else ("config.json" if ctrl.cfg.api_keys else "none"))
            )
            if combined_keys:
                if isinstance(ctrl.provider, _FP):
                    ctrl.provider.set_keys(combined_keys)
                    ctrl.provider.key_source = src
                else:
                    old_prov = ctrl.provider
                    fp = _FP(combined_keys)
                    fp.key_source = src
                    res["provider"] = ctrl.provider = sched.provider = fp
                    closer = getattr(old_prov, "close", None)
                    if callable(closer):
                        try:
                            closer()
                        except Exception:
                            pass
                ctrl.server_down = False
                ctrl._notified_invalid_keys.clear()
                ctrl.warnings[:] = [w for w in ctrl.warnings if "was rejected" not in w]
                was_polling = bool(ctrl.polling_enabled)
                ctrl.polling_enabled = True
                if not was_polling:
                    ctrl.feed.reset_clock(utcnow())
                ctrl.feed_kind = "ok"
                sched.cfg = ctrl.cfg
                sched.set_paused(False)
                if not sched.is_alive():
                    sched.start()
                else:
                    sched.request_now()
                if res["ws"] is None:
                    _start_ws_stream(start_now=True)
                else:
                    try:
                        res["ws"].reconnect(blocking=False)
                    except Exception:
                        pass
            else:
                sched.set_paused(True)
                if isinstance(ctrl.provider, _FP):
                    ctrl.provider.set_keys([])
                    ctrl.provider.key_source = "none"
                ctrl.server_down = False
                ctrl._using_yahoo_fallback = False
                ctrl._notified_invalid_keys.clear()
                ctrl.warnings[:] = [w for w in ctrl.warnings if "was rejected" not in w]
                ctrl.polling_enabled = False
                ctrl.feed_kind = "nokey"
                ws = res["ws"]
                if ws is not None:
                    res["ws"] = None
                    ctrl.ws_stream = None
                    sched.ws_live_fn = None
                    ctrl.on_ws_setting_changed = None
                    ctrl.on_symbols_changed = None
                    def _stop_ws_async(target=ws):
                        try:
                            target.close()
                        except Exception:
                            pass
                    threading.Thread(target=_stop_ws_async, name="ws-stop", daemon=True).start()
            if callable(getattr(ctrl, "refresh_calendar", None)):
                try:
                    ctrl.refresh_calendar()
                except Exception:
                    log.exception("calendar refresh on key update failed")
            v = holder.get("view")
            if v is not None:
                v.refresh(force=False)

        ctrl.on_config_changed = _on_config_changed
        ctrl.on_keys_updated = _on_keys_updated
        if not rt.demo and rt.polling and isinstance(rt.provider, _FP) and rt.num_keys > 0:
            _start_ws_stream(start_now=False)

        def quit_app():
            shutdown()

        def restart_app():
            res["restart"] = True
            shutdown()

        view = WidgetView(root, ctrl, layer, cfg.look, request_quit=quit_app, request_restart=restart_app)
        ctrl.on_look_changed = view.apply_look
        holder["view"] = view
        res["view"] = view
        w, h = view.render()
        bw = 0 if view.transparent else 1
        layer.on_session_end = lambda: ctrl.mark_shutdown(fast=True)
        layer.attach(w + 2 * bw, h + 2 * bw, hook=cfg.hotkeys_enabled)
        if cfg.hotkeys_enabled:
            failed = layer.register_hotkeys({
                HK_EDIT: (dl.MOD_ALT | dl.MOD_SHIFT, "W"),
                HK_ACK: (dl.MOD_ALT, "A"),
                HK_MUTE: (dl.MOD_ALT, "M"),
                HK_HIDE: (dl.MOD_ALT | dl.MOD_SHIFT, "H"),
                HK_RESTART: (dl.MOD_CONTROL | dl.MOD_ALT | dl.MOD_SHIFT, "R"),
                HK_MINI: (dl.MOD_ALT | dl.MOD_SHIFT, "T"),
            })
            names = {
                HK_EDIT: "Alt+Shift+W",
                HK_ACK: "Alt+A",
                HK_MUTE: "Alt+M",
                HK_HIDE: "Alt+Shift+H",
                HK_RESTART: "Ctrl+Alt+Shift+R",
                HK_MINI: "Alt+Shift+T",
            }
            for hid in failed:
                ctrl.warnings.append(f"Hotkey {names[hid]} is used by another program and was not registered.")
        ctrl.housekeeping(utcnow())
        _bootstrap_windows_shortcuts(ctrl, rt, args)
        view.start_clock()
        ctrl.start_offline_catchup(utcnow())
        if rt.polling:
            sched.start()
            if res["ws"] is not None:
                res["ws"].start()
        elif not rt.demo and not rt.num_keys:
            root.after(450, view.open_api_key_onboarding)

        last_beat = [time.monotonic()]

        def rearm(ms, fn):                          # a failed tick must never end its own timer chain
            if not res["done"]:
                root.after(ms, fn)

        unhide_evt = None
        k32_evt = None
        if sys.platform == "win32":
            try:
                k32_evt = _win32_event_api()
                unhide_name = f"{resolve_mutex_name(args)}_Unhide"
                unhide_evt = k32_evt.CreateEventW(None, False, False, unhide_name)
                res["unhide_evt"] = unhide_evt
            except Exception:
                unhide_evt = None

        def pump():                                 # hotkeys, peek, z-order
            if res["done"]:
                return
            rearmed = False
            try:
                if unhide_evt and k32_evt is not None:
                    try:
                        if k32_evt.WaitForSingleObject(unhide_evt, 0) == 0:
                            if getattr(view, "hidden", False):
                                view.toggle_hidden()
                    except Exception:
                        pass
                layer.poll()
                hotkeys = layer.pop_hotkeys()
                # Re-arm BEFORE running hotkey handlers so modal confirmations never freeze pump().
                rearm(PUMP_MS, pump)
                rearmed = True
                for hid in hotkeys:
                    if res["done"]:
                        return
                    try:
                        if hid == HK_EDIT:
                            view.toggle_edit()
                        elif hid == HK_ACK:
                            notifier.acknowledge_latest()
                        elif hid == HK_MUTE:
                            notifier.toggle_mute()
                            view.refresh()
                        elif hid == HK_HIDE:
                            view.toggle_hidden()
                        elif hid == HK_RESTART:
                            view._on_restart_click()
                            if res["done"]:
                                return
                        elif hid == HK_MINI:
                            view.toggle_mini()
                    except Exception:
                        log.exception("hotkey %s handler failed", hid)
                if layer.quit_requested:
                    quit_app()
                    return
            except Exception:
                log.exception("pump failure")
            if not rearmed and not res["done"]:
                rearm(PUMP_MS, pump)

        def _handle_wake():
            layer.wake_pending = False
            ctrl.on_wake(utcnow())
            on_wake_fn = getattr(sched, "on_wake", None)
            if callable(on_wake_fn):
                on_wake_fn()
            if res["ws"] is not None:
                res["ws"].on_wake(blocking=False)
            if callable(getattr(ctrl, "supports_live_calendar", None)) and ctrl.supports_live_calendar():
                try:
                    ctrl.refresh_calendar(force=False)
                except Exception:
                    log.exception("calendar wake refresh failure")

        def drain():                                # everything from the poller thread
            try:
                now_m = time.monotonic()
                if layer.wake_pending or now_m - last_beat[0] > WAKE_GAP_S:
                    last_beat[0] = now_m
                    _handle_wake()
                if not q.empty():
                    ctrl.drain(q)
                    view.refresh(force=False)
            except Exception:
                log.exception("drain failure")
            rearm(DRAIN_MS, drain)

        def housekeeping():
            try:
                now = time.monotonic()
                if layer.wake_pending or now - last_beat[0] > WAKE_GAP_S:
                    _handle_wake()
                last_beat[0] = now
                ctrl.housekeeping(utcnow())
                forward_pool_notices(ctrl.provider, ctrl.warnings)
                view.refresh(force=False)
            except Exception:
                log.exception("housekeeping failure")
                last_beat[0] = time.monotonic()
            rearm(HOUSEKEEP_MS, housekeeping)

        pump()
        drain()
        root.after(HOUSEKEEP_MS, housekeeping)

        def _idle_calendar_refresh():
            if not res["done"]:
                ref_fn = getattr(ctrl, "refresh_calendar", None)
                if callable(ref_fn):
                    try:
                        ref_fn()
                    except Exception:
                        log.exception("calendar idle refresh failure")

        root.after(2500, _idle_calendar_refresh)
        root.mainloop()
    except BaseException as exc:
        if not logging_ready:
            _record_early_startup_failure(early_stderr, exc, folder)
        else:
            log.exception("fatal error in main loop")
        raise
    finally:
        if isinstance(sys.stderr, _LoggingStream):
            sys.stderr.flush()
        shutdown()                              # also runs after a crash or an early exit
        if res.get("restart"):
            try:
                import inspect
                if argv is not None and "argv" in inspect.signature(relaunch_self).parameters:
                    relaunch_self(argv=argv)
                else:
                    relaunch_self()
            except Exception as exc:
                log.warning("widget relaunch failed: %s", type(exc).__name__)


if __name__ == "__main__":
    run()
