"""desktop_layer.py is Windows-only. Here ctypes is stubbed so its message handling and z-order
locking LOGIC can run on any machine. This proves the code imports and branches correctly; it does
NOT prove Windows behaves as expected (that is the manual Windows checklist)."""
import ctypes
import importlib
import sys
from unittest import mock

import pytest


@pytest.fixture
def dl(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: mock.MagicMock(), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)
    sys.modules.pop("desktop_layer", None)
    mod = importlib.import_module("desktop_layer")
    yield mod
    sys.modules.pop("desktop_layer", None)


class Root:
    def __init__(self):
        self.geo = []
        self.withdrawn = 0
        self.deiconified = 0
        self.attrs = []

    def geometry(self, g): self.geo.append(g)
    def update_idletasks(self): pass
    def withdraw(self): self.withdrawn += 1
    def deiconify(self): self.deiconified += 1
    def attributes(self, *a): self.attrs.append(a)
    def focus_force(self): pass


def make(dl, look=None):
    root = Root()
    layer = dl.DesktopLayer(root, look or {"anchor": "top-right", "margin_x": 24, "margin_y": 24})
    layer.hwnd = 1234
    layer._old_wndproc = 1
    return layer, root


def test_import_and_new_constants(dl):
    assert dl.WM_HOTKEY == 0x0312 and dl.MOD_ALT | dl.MOD_SHIFT == 5 and dl.PEEK_KEY == "W" and dl.QUIT_KEY == "Q"


def test_anchor_positions_use_primary_work_area(dl, monkeypatch):
    monkeypatch.setattr(dl, "work_area", lambda: (0, 0, 1920, 1040))
    layer, root = make(dl)
    layer.width, layer.height = 500, 200
    assert layer._target_position() == (1920 - 500 - 24, 24)
    layer.look["anchor"] = "bottom-left"
    assert layer._target_position() == (24, 1040 - 200 - 24)
    layer.look.update(pos_x=10, pos_y=20)
    assert layer._target_position() == (10, 20)


def test_fit_before_attach_only_remembers_and_after_attach_allows_geometry(dl, monkeypatch):
    monkeypatch.setattr(dl, "work_area", lambda: (0, 0, 1920, 1040))
    layer, root = make(dl)
    layer.hwnd = None
    layer.fit(300, 100)
    assert (layer.width, layer.height) == (300, 100) and root.geo == []
    layer.hwnd = 5
    layer.allow_geometry = False
    seen = []
    root.geometry = lambda g: seen.append((g, layer.allow_geometry))      # geometry must be allowed during fit
    layer.fit(400, 150)
    assert seen == [("400x150+1496+24", True)] and layer.allow_geometry is False


def test_wndproc_hotkey_wake_and_display_messages(dl, monkeypatch):
    monkeypatch.setattr(dl, "CallWindowProcW", lambda *a: 99)
    layer, _ = make(dl)
    assert layer._wndproc(1, dl.WM_HOTKEY, 1, 0) == 0 and layer.pop_hotkeys() == [1] and layer.pop_hotkeys() == []
    layer._wndproc(1, dl.WM_WTSSESSION_CHANGE, dl.WTS_SESSION_UNLOCK, 0)
    assert layer.wake_pending and layer.reposition_pending
    layer.wake_pending = layer.reposition_pending = False
    layer._wndproc(1, dl.WM_POWERBROADCAST, dl.PBT_APMRESUMEAUTOMATIC, 0)
    assert layer.wake_pending
    layer.wake_pending = layer.reposition_pending = False
    layer._wndproc(1, dl.WM_WTSSESSION_CHANGE, 7, 0)                      # session lock itself: nothing to do
    assert not layer.wake_pending
    layer._wndproc(1, dl.WM_DISPLAYCHANGE, 0, 0)
    assert layer.reposition_pending
    assert layer._wndproc(1, dl.WM_CLOSE, 0, 0) == 0                      # close requests are ignored
    assert layer._wndproc(1, dl.WM_SYSCOMMAND, dl.SC_MOVE, 0) == 0
    assert layer._wndproc(1, dl.WM_NCHITTEST, 0, 0) == dl.HTCLIENT


def test_mouse_never_activates_in_normal_mode_but_may_in_edit_mode(dl, monkeypatch):
    monkeypatch.setattr(dl, "CallWindowProcW", lambda *a: 99)
    layer, _ = make(dl)
    assert layer._wndproc(1, dl.WM_MOUSEACTIVATE, 0, 0) == dl.MA_NOACTIVATE
    layer.interactive = True
    assert layer._wndproc(1, dl.WM_MOUSEACTIVATE, 0, 0) == 99


def _wp(dl, flags=0):
    wp = dl.WINDOWPOS(hwnd=1234, hwndInsertAfter=0, x=1, y=2, cx=3, cy=4, flags=flags)
    return wp, ctypes.addressof(wp)


def test_geometry_is_locked_and_z_order_rewritten_to_desktop_layer(dl, monkeypatch):
    layer, _ = make(dl)
    monkeypatch.setattr(layer, "_zorder_target", lambda: 777)
    wp, addr = _wp(dl)
    layer.allow_geometry = False
    layer._on_windowpos_changing(addr)
    assert wp.flags & dl.SWP_NOMOVE and wp.flags & dl.SWP_NOSIZE and wp.hwndInsertAfter == 777
    wp, addr = _wp(dl, dl.SWP_HIDEWINDOW)
    layer._on_windowpos_changing(addr)
    assert not wp.flags & dl.SWP_HIDEWINDOW                               # nothing may hide the widget
    wp, addr = _wp(dl)
    layer.allow_geometry = True
    layer._on_windowpos_changing(addr)
    assert not wp.flags & dl.SWP_NOMOVE                                   # our own fit() may move/resize


def test_edit_mode_and_peek_bypass_z_order_rewriting(dl, monkeypatch):
    layer, _ = make(dl)
    monkeypatch.setattr(layer, "_zorder_target", lambda: 777)
    for attr in ("interactive", "peeking", "raw_zorder"):
        setattr(layer, attr, True)
        wp, addr = _wp(dl)
        layer._on_windowpos_changing(addr)
        assert wp.hwndInsertAfter == 0, attr
        setattr(layer, attr, False)


def test_set_interactive_toggles_styles_and_returns_to_desktop_layer(dl, monkeypatch):
    layer, _ = make(dl)
    calls = []
    monkeypatch.setattr(layer, "_apply_window_styles", lambda: calls.append(("styles", layer.interactive)))
    monkeypatch.setattr(layer, "enforce_zorder", lambda: calls.append("enforce"))
    monkeypatch.setattr(dl, "SetWindowPos", lambda *a: calls.append(("pos", a[1])))
    monkeypatch.setattr(dl, "SetForegroundWindow", lambda h: calls.append("fg"))
    layer.root.focus_force = lambda: calls.append("focus")
    layer.set_interactive(True)
    assert ("styles", True) in calls and ("pos", dl.HWND_TOPMOST) in calls and "fg" in calls and "focus" in calls
    calls.clear()
    layer.set_interactive(False)
    assert calls == [("styles", False), "enforce"]                        # leaving: back to the desktop layer
    calls.clear(); layer.set_interactive(False); assert calls == []


def test_register_hotkeys_reports_failures_and_uses_norepeat(dl, monkeypatch):
    layer, _ = make(dl)
    got = []
    monkeypatch.setattr(dl, "RegisterHotKey", lambda h, i, m, vk: got.append((i, m, vk)) or i != 2)
    failed = layer.register_hotkeys({1: (dl.MOD_ALT | dl.MOD_SHIFT, "W"), 2: (dl.MOD_ALT, "A"),
                                     4: (dl.MOD_ALT | dl.MOD_SHIFT, "H")})
    assert failed == [2]
    assert got[0] == (1, dl.MOD_ALT | dl.MOD_SHIFT | dl.MOD_NOREPEAT, 0x57)
    assert dl.VK_BY_NAME["H"] == 0x48
    assert got[2] == (4, dl.MOD_ALT | dl.MOD_SHIFT | dl.MOD_NOREPEAT, 0x48)


def test_privacy_hide_and_restore_preserves_window_state(dl, monkeypatch):
    layer, root = make(dl)
    events = []
    swp_calls = []
    desk_calls = []
    reposition_calls = []
    peek_events = []
    monkeypatch.setattr(dl, "SetWindowPos", lambda *a: (swp_calls.append(a), events.append(("swp", a[1], a[6]))))
    monkeypatch.setattr(dl, "work_area", lambda: (0, 0, 1920, 1040))
    monkeypatch.setattr(dl, "find_desktop_window", lambda: (desk_calls.append(1), 999)[1])
    monkeypatch.setattr(dl, "is_topmost", lambda h: False)
    monkeypatch.setattr(layer, "_zorder_ok", lambda desk: False)
    monkeypatch.setattr(layer, "_apply_window_styles", lambda: None)
    monkeypatch.setattr(layer, "_zorder_target", lambda: 777)
    monkeypatch.setattr(layer, "_reposition", lambda: reposition_calls.append(1))
    orig_deiconify = root.deiconify
    monkeypatch.setattr(root, "deiconify", lambda: (orig_deiconify(), events.append(("deiconify",))))
    layer.on_peek_change = lambda on: peek_events.append(on)

    layer.width, layer.height = 400, 150
    layer.peeking = True
    layer.interactive = True
    layer.set_hidden(True)
    assert layer.hidden is True
    assert layer.peeking is False
    assert layer.interactive is False
    assert root.withdrawn == 1
    assert any(c[6] & dl.SWP_HIDEWINDOW for c in swp_calls)

    # While hidden & not peeking, _on_windowpos_changing strips SWP_SHOWWINDOW, and enforce/poll do nothing
    swp_calls.clear()
    desk_calls.clear()
    wp, addr = _wp(dl, dl.SWP_SHOWWINDOW)
    layer._on_windowpos_changing(addr)
    assert not (wp.flags & dl.SWP_SHOWWINDOW)
    layer.fit(520, 210)
    assert (layer.width, layer.height) == (520, 210)
    assert layer.reposition_pending is True
    layer.enforce_zorder()
    assert desk_calls == [] and swp_calls == []
    monkeypatch.setattr(dl, "key_down", lambda vk: False)
    layer._poll_elapsed = dl.ZORDER_CHECK_MS
    layer.poll()
    assert reposition_calls == [] and desk_calls == []

    # Holding Alt+W (peek) while hidden temporarily shows HWND_TOPMOST and hides again on release
    swp_calls.clear()
    events.clear()
    layer.hotkeys.peek_key_down = True
    monkeypatch.setattr(dl, "key_down", lambda vk: vk == dl.VK_MENU)
    layer._poll_elapsed = 0
    layer.poll()
    assert layer.hidden is True and layer.peeking is True
    assert peek_events == [True]
    assert any(c[1] == dl.HWND_TOPMOST and (c[6] & dl.SWP_SHOWWINDOW) for c in swp_calls)
    wp2, addr2 = _wp(dl, dl.SWP_SHOWWINDOW)
    layer._on_windowpos_changing(addr2)
    assert wp2.flags & dl.SWP_SHOWWINDOW
    layer.fit(540, 220)
    assert (layer.width, layer.height) == (540, 220)
    layer.enforce_zorder()
    assert any(c[1] == dl.HWND_TOPMOST for c in swp_calls)

    # Releasing Alt+W immediately hides the widget again while keeping layer.hidden == True
    swp_calls.clear()
    layer.hotkeys.peek_key_down = False
    monkeypatch.setattr(dl, "key_down", lambda vk: False)
    layer.poll()
    assert layer.hidden is True and layer.peeking is False
    assert peek_events == [True, False]
    assert root.withdrawn == 2
    assert any(c[6] & dl.SWP_HIDEWINDOW for c in swp_calls)

    # Unhiding positions onto target z-order (777) BEFORE deiconify (no flash on top of other windows)
    swp_calls.clear()
    events.clear()
    desk_calls.clear()
    layer.set_hidden(False)
    assert layer.hidden is False and layer.peeking is False
    assert layer.reposition_pending is False
    assert root.deiconified == 2
    show_idx = next(i for i, e in enumerate(events) if e[0] == "swp" and e[1] == 777 and (e[2] & dl.SWP_SHOWWINDOW))
    deic_idx = next(i for i, e in enumerate(events) if e[0] == "deiconify")
    assert show_idx < deic_idx
    assert len(desk_calls) >= 1

    # Entering interactive mode while hidden automatically unhides first
    layer.set_hidden(True)
    assert layer.hidden is True
    layer.set_interactive(True)
    assert layer.hidden is False
    assert layer.interactive is True


def test_h17_poll_resets_stuck_peek_when_alt_up_or_interactive(dl, monkeypatch):
    layer, _ = make(dl)
    monkeypatch.setattr(dl, "SetWindowPos", lambda *a: None)
    monkeypatch.setattr(dl, "find_desktop_window", lambda: 0)
    monkeypatch.setattr(layer, "_apply_window_styles", lambda: None)

    # Simulate Alt+W peek active, then W key-up dropped by UIPI; once Alt is released,
    # poll() must clear both peek_key_down and _swallowing so plain Alt never re-triggers peek.
    layer.hotkeys.peek_key_down = True
    layer.hotkeys._swallowing = True
    monkeypatch.setattr(dl, "key_down", lambda vk: vk == dl.VK_MENU)
    layer.poll()
    assert layer.peeking is True

    monkeypatch.setattr(dl, "key_down", lambda vk: False)
    layer.poll()
    assert layer.peeking is False
    assert layer.hotkeys.peek_key_down is False
    assert layer.hotkeys._swallowing is False

    # Pressing plain Alt afterwards must not re-enter peek.
    monkeypatch.setattr(dl, "key_down", lambda vk: vk == dl.VK_MENU)
    layer.poll()
    assert layer.peeking is False

    # While interactive, poll() also resets peek_key_down and _swallowing even if Alt is held.
    layer.interactive = True
    layer.hotkeys.peek_key_down = True
    layer.hotkeys._swallowing = True
    layer.poll()
    assert layer.hotkeys.peek_key_down is False
    assert layer.hotkeys._swallowing is False


def test_h18_zorder_skips_invisible_and_cloaked_windows(dl, monkeypatch):
    layer, _ = make(dl)
    desk = 999
    # z-order above desk: 100 (invisible, topmost) -> 101 (visible, DWM-cloaked, topmost) -> 102 (visible normal)
    prev_map = {desk: 100, 100: 101, 101: 102, 102: 0}
    visible_set = {101, 102, layer.hwnd}
    cloaked_set = {101}
    topmost_set = {100, 101}

    monkeypatch.setattr(dl, "find_desktop_window", lambda: desk)
    monkeypatch.setattr(dl, "GetWindow", lambda h, cmd: prev_map.get(h, 0) if cmd == dl.GW_HWNDPREV else 0)
    monkeypatch.setattr(dl, "IsWindowVisible", lambda h: h in visible_set)
    monkeypatch.setattr(dl, "is_topmost", lambda h: h in topmost_set)

    def fake_dwm_attr(hwnd, attr, pv, cb):
        assert attr == dl.DWMWA_CLOAKED == 14
        if hwnd in cloaked_set:
            ctypes.cast(pv, ctypes.POINTER(dl.wintypes.DWORD))[0] = 2
        return 0

    monkeypatch.setattr(dl, "DwmGetWindowAttribute", fake_dwm_attr)
    assert layer._zorder_target() == 102
    assert layer._zorder_ok(desk) is False

    # Once widget sits above the invisible/cloaked windows, both _zorder_target and _zorder_ok agree.
    prev_map[101] = layer.hwnd
    prev_map[layer.hwnd] = 102
    assert layer._zorder_target() is None
    assert layer._zorder_ok(desk) is True

    # Bounded loop terminates even on a cycle of invisible windows, and missing dwmapi is safe.
    prev_map[desk] = 200
    prev_map[200] = 200
    monkeypatch.setattr(dl, "DwmGetWindowAttribute", None)
    assert layer._zorder_target() == dl.HWND_TOP
    assert layer._zorder_ok(desk) is False


def test_h19_set_dpi_aware_typed_wrappers_and_fallbacks(dl, monkeypatch):
    class Fn:
        def __init__(self, impl):
            self.impl = impl
            self.restype = None
            self.argtypes = None
            self.calls = []

        def __call__(self, *args):
            self.calls.append(args)
            return self.impl(*args)

    # 1. Per-monitor v2 via SetProcessDpiAwarenessContext succeeds
    u32 = mock.MagicMock()
    u32.SetProcessDpiAwarenessContext = Fn(lambda ctx: 1)
    u32.SetProcessDPIAware = Fn(lambda: 1)
    shcore = mock.MagicMock()
    shcore.SetProcessDpiAwareness = Fn(lambda lvl: 0)
    monkeypatch.setattr(dl, "user32", u32)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: shcore if name == "shcore" else mock.MagicMock())

    dl.set_dpi_aware()
    assert u32.SetProcessDpiAwarenessContext.restype == dl.wintypes.BOOL
    assert tuple(u32.SetProcessDpiAwarenessContext.argtypes) == (ctypes.c_void_p,)
    assert len(u32.SetProcessDpiAwarenessContext.calls) == 1
    assert u32.SetProcessDpiAwarenessContext.calls[0][0].value == ctypes.c_void_p(-4).value
    assert shcore.SetProcessDpiAwareness.calls == []
    assert u32.SetProcessDPIAware.calls == []

    # 2. Context API fails -> typed shcore.SetProcessDpiAwareness(2) succeeds
    u32.SetProcessDpiAwarenessContext = Fn(lambda ctx: 0)
    shcore.SetProcessDpiAwareness = Fn(lambda lvl: 0)
    dl.set_dpi_aware()
    assert shcore.SetProcessDpiAwareness.restype == ctypes.c_long
    assert tuple(shcore.SetProcessDpiAwareness.argtypes) == (ctypes.c_int,)
    assert shcore.SetProcessDpiAwareness.calls == [(2,)]
    assert u32.SetProcessDPIAware.calls == []

    # 3. Both context and shcore fail -> typed user32.SetProcessDPIAware() fallback
    def fail_shcore(_lvl):
        raise OSError("missing")

    shcore.SetProcessDpiAwareness = Fn(fail_shcore)
    dl.set_dpi_aware()
    assert u32.SetProcessDPIAware.restype == dl.wintypes.BOOL
    assert tuple(u32.SetProcessDPIAware.argtypes) == ()
    assert u32.SetProcessDPIAware.calls == [()]


def test_h20_hotkey_listener_peekmessage_before_ready_and_hook_failure(dl, monkeypatch, caplog):
    events = []
    monkeypatch.setattr(dl, "GetCurrentThreadId", lambda: 4242)
    monkeypatch.setattr(dl, "GetModuleHandleW", lambda name: 7)
    monkeypatch.setattr(
        dl,
        "PeekMessageW",
        lambda msg, hwnd, mn, mx, flags: events.append(("peek", flags, listener._ready.is_set())) or 0,
    )
    monkeypatch.setattr(dl, "SetWindowsHookExW", lambda *a: events.append(("hook",)) or 0)
    monkeypatch.setattr(dl, "GetMessageW", lambda *a: events.append(("getmsg",)) or 0)
    monkeypatch.setattr(dl, "UnhookWindowsHookEx", lambda h: events.append(("unhook", h)) or 1)

    listener = dl.HotkeyListener()
    with caplog.at_level("WARNING", logger="saw.desktop_layer"):
        listener.run()

    assert listener._thread_id == 4242
    assert listener._ready.is_set()
    assert ("peek", dl.PM_NOREMOVE, False) in events
    assert ("getmsg",) not in events
    assert any("SetWindowsHookExW" in rec.message for rec in caplog.records)

    # When hook succeeds, GetMessageW runs and UnhookWindowsHookEx cleans up on exit.
    events.clear()
    listener2 = dl.HotkeyListener()
    monkeypatch.setattr(
        dl,
        "PeekMessageW",
        lambda msg, hwnd, mn, mx, flags: events.append(("peek", flags, listener2._ready.is_set())) or 0,
    )
    monkeypatch.setattr(dl, "SetWindowsHookExW", lambda *a: events.append(("hook",)) or 999)
    listener2.run()
    assert listener2._ready.is_set()
    assert events == [("peek", dl.PM_NOREMOVE, False), ("hook",), ("getmsg",), ("unhook", 999)]


def test_m22_enforce_zorder_uses_notopmost_never_bottom(dl, monkeypatch):
    layer, _ = make(dl)
    swp_targets = []
    monkeypatch.setattr(dl, "find_desktop_window", lambda: 999)
    monkeypatch.setattr(layer, "_zorder_ok", lambda _d: False)
    monkeypatch.setattr(dl, "is_topmost", lambda h: h == layer.hwnd)
    monkeypatch.setattr(dl, "SetWindowPos", lambda hwnd, after, *rest: swp_targets.append(after) or 1)

    layer.enforce_zorder()
    assert dl.HWND_BOTTOM not in swp_targets
    assert dl.HWND_NOTOPMOST in swp_targets
    assert swp_targets[-1] == dl.HWND_TOP


def test_l10_click_through_default_false_and_null_hwnd_guards(dl, monkeypatch):
    root = Root()
    root.overrideredirect = lambda *a: None
    root.protocol = lambda *a: None
    layer = dl.DesktopLayer(root, {})
    assert layer.click_through is False

    # attach() returns safely when GetParent returns 0 without applying styles or subclass
    monkeypatch.setattr(dl, "work_area", lambda *a, **kw: (0, 0, 1920, 1040))
    monkeypatch.setattr(dl, "GetParent", lambda _wid: 0)
    styles_called = []
    monkeypatch.setattr(layer, "_apply_window_styles", lambda: styles_called.append(1))
    root.winfo_id = lambda: 1
    layer.attach(300, 100, hook=False)
    assert not layer.hwnd and styles_called == []

    # make_popup_window() returns None safely when GetParent returns 0
    swl_called = []
    monkeypatch.setattr(dl, "SetWindowLongW", lambda *a: swl_called.append(1))
    assert dl.make_popup_window(root) is None
    assert swl_called == []

    # set_interactive() returns safely when hwnd is None
    swp_called = []
    monkeypatch.setattr(dl, "SetWindowPos", lambda *a: swp_called.append(1))
    layer.set_interactive(True)
    assert swp_called == []


def test_show_desktop_keeps_widget_above_desktop_without_breaking_h18_m22_l10(dl, monkeypatch):
    layer, _ = make(dl)
    desk = 999
    taskbar = 201  # visible topmost Shell_TrayWnd in a higher Z-order band
    hidden_top = 100
    mini = 301     # same-band topmost companion window above desk
    minimized_app = 401

    prev_map = {desk: hidden_top, hidden_top: taskbar, taskbar: 0}
    visible_set = {desk, taskbar, mini, minimized_app, layer.hwnd}
    topmost_set = {desk, hidden_top, taskbar, mini}
    iconic_set = {minimized_app}
    swp_calls = []

    monkeypatch.setattr(dl, "find_desktop_window", lambda: desk)
    monkeypatch.setattr(dl, "GetWindow", lambda h, cmd: prev_map.get(h, 0) if cmd == dl.GW_HWNDPREV else 0)
    monkeypatch.setattr(dl, "IsWindowVisible", lambda h: h in visible_set)
    monkeypatch.setattr(dl, "IsIconic", lambda h: 1 if h in iconic_set else 0)
    monkeypatch.setattr(dl, "DwmGetWindowAttribute", None)
    monkeypatch.setattr(dl, "is_topmost", lambda h: h in topmost_set)

    # 1. Show Desktop raises desk into topmost band while Taskbar (Shell_TrayWnd) sits above it:
    # widget (not yet topmost) must target HWND_TOPMOST rather than Taskbar so ZBID mismatch
    # cannot leave it stuck below WorkerW.
    assert layer._zorder_target() == dl.HWND_TOPMOST
    assert layer._zorder_ok(desk) is False

    # 2. enforce_zorder() promotes to HWND_TOPMOST even if initial HWND_TOP / prev insertion
    # cannot cross into the higher-ZBID taskbar band until raw HWND_TOPMOST runs.
    def fake_swp(hwnd, after, *rest):
        swp_calls.append(after)
        if after == dl.HWND_TOPMOST:
            topmost_set.add(hwnd)
            prev_map[hidden_top] = hwnd
            prev_map[hwnd] = taskbar
        return 1

    monkeypatch.setattr(dl, "SetWindowPos", fake_swp)
    layer.enforce_zorder()
    assert dl.HWND_BOTTOM not in swp_calls
    assert dl.HWND_TOPMOST in swp_calls
    assert layer.hwnd in topmost_set
    assert layer._zorder_ok(desk) is True

    # 3. Once already topmost, a same-band topmost window (e.g. mini tracker) directly above
    # desk is still returned as target so the widget remains right above desk and below mini.
    prev_map[hidden_top] = mini
    prev_map[mini] = taskbar
    assert layer._zorder_target() == mini

    # 4. Win11 Progman + invisible WorkerW + non-topmost DWM-cloaked shell host + open Browser:
    # _zorder_target must return WorkerW (not Browser or HWND_TOP) so the widget stays tucked
    # below the Explorer divider / cloaked shell hosts in the desktop layer, and _zorder_ok
    # must reject being stranded above the cloaked shell host in the app layer.
    worker_w = 501       # invisible non-topmost Explorer WorkerW divider directly above Progman
    cloaked_shell = 502  # visible non-topmost DWM-cloaked Windows 11 shell host
    browser = 503        # visible non-topmost user app window
    topmost_set.discard(desk)
    topmost_set.discard(layer.hwnd)
    visible_set.update({cloaked_shell, browser})  # worker_w intentionally invisible
    cloaked_set = {cloaked_shell}

    def fake_dwm_get(hwnd, attr, pv, cb):
        if attr == dl.DWMWA_CLOAKED and hwnd in cloaked_set:
            ctypes.cast(pv, ctypes.POINTER(dl.wintypes.DWORD))[0] = 2
        return 0

    monkeypatch.setattr(dl, "DwmGetWindowAttribute", fake_dwm_get)
    prev_map = {desk: worker_w, worker_w: cloaked_shell, cloaked_shell: layer.hwnd, layer.hwnd: browser, browser: 0}
    assert layer._zorder_target() == worker_w
    assert layer._zorder_ok(desk) is False

    # When sitting on empty desktop (desk -> worker_w -> layer.hwnd) with no visible app above,
    # enforce_zorder(force=True) as called by attach() still runs SetWindowPos to tuck below worker_w.
    prev_map = {desk: worker_w, worker_w: layer.hwnd, layer.hwnd: 0}
    swp_calls.clear()
    layer.enforce_zorder(force=True)
    assert dl.HWND_TOP in swp_calls

    # 5. When Show Desktop keeps desk non-topmost with minimized IsIconic apps above desk
    # (and topmost Taskbar above them), _zorder_target returns minimized_app (keeping the
    # widget directly above desk and below normal/minimized apps), and when only phantom
    # topmost windows + Taskbar sit above desk, _zorder_target returns HWND_TOP.
    monkeypatch.setattr(dl, "DwmGetWindowAttribute", None)
    prev_map = {desk: minimized_app, minimized_app: taskbar, taskbar: 0}
    assert layer._zorder_target() == minimized_app
    prev_map = {desk: hidden_top, hidden_top: taskbar, taskbar: 0}
    assert layer._zorder_target() == dl.HWND_TOP

    # 6. If OS minimizes the widget while not privacy-hidden, _zorder_ok detects it and
    # enforce_zorder restores it non-activating via ShowWindow(SW_SHOWNOACTIVATE).
    iconic_set.add(layer.hwnd)
    show_calls = []
    monkeypatch.setattr(dl, "ShowWindow", lambda hwnd, cmd: show_calls.append((hwnd, cmd)) or 1)
    assert layer._zorder_ok(desk) is False
    layer.enforce_zorder()
    assert show_calls == [(layer.hwnd, dl.SW_SHOWNOACTIVATE)]

    # 6b. Symmetric check when OS hides the HWND directly without iconic/cloaked flag
    iconic_set.clear()
    visible_set.discard(layer.hwnd)
    show_calls.clear()
    assert layer._zorder_ok(desk) is False
    layer.enforce_zorder()
    assert show_calls == [(layer.hwnd, dl.SW_SHOWNOACTIVATE)]

    # 7. _apply_window_styles marks widget DWMWA_EXCLUDED_FROM_PEEK so Show Desktop hover
    # cannot fade it out.
    dwm_set = []
    monkeypatch.setattr(dl, "GetWindowLongW", lambda h, idx: 0)
    monkeypatch.setattr(dl, "SetWindowLongW", lambda h, idx, val: 0)
    monkeypatch.setattr(
        dl,
        "DwmSetWindowAttribute",
        lambda hwnd, attr, pv, cb: dwm_set.append((hwnd, attr, ctypes.cast(pv, ctypes.POINTER(dl.wintypes.BOOL))[0])) or 0,
    )
    layer._apply_window_styles()
    assert (layer.hwnd, dl.DWMWA_EXCLUDED_FROM_PEEK, 1) in dwm_set


def test_move_to_set_position_multi_monitor_and_reset_to_primary(dl, monkeypatch):
    layer, root = make(dl)
    layer.width, layer.height = 500, 200
    primary = (0, 0, 1920, 1040)
    secondary = (-1920, 0, 0, 1040)
    swp_calls = []
    geo_seen = []

    def fake_work_area(hwnd=None, point=None, index=None):
        if index == 0:
            return primary
        if point is not None:
            return secondary if point[0] < 0 else primary
        if hwnd:
            return secondary  # simulate HWND currently resting on monitor 2
        return primary

    def fake_swp(hwnd, after, x, y, w, h, flags):
        swp_calls.append((x, y, w, h, flags, layer.allow_geometry))
        return 1

    orig_geo = root.geometry
    monkeypatch.setattr(dl, "work_area", fake_work_area)
    monkeypatch.setattr(dl, "SetWindowPos", fake_swp)
    monkeypatch.setattr(root, "geometry", lambda g: (geo_seen.append((g, layer.allow_geometry)), orig_geo(g)))

    # 1. Live move_to allows geometry temporarily, supports negative monitor-2 coords, and does not persist look
    layer.allow_geometry = False
    layer.move_to(-800, 120)
    assert layer.allow_geometry is False
    assert layer.look.get("pos_x") is None and layer.look.get("pos_y") is None
    assert swp_calls[-1] == (-800, 120, 0, 0, dl.SWP_NOSIZE | dl.SWP_NOZORDER | dl.SWP_NOACTIVATE, True)
    assert geo_seen[-1] == ("+-800+120", True)

    # 2. set_position picks monitor 2 via center point, clamps cleanly into secondary work area, and persists
    cx, cy = layer.set_position(-2100, 990)
    assert (cx, cy) == (-1920, 1040 - 200)
    assert layer.look["pos_x"] == -1920 and layer.look["pos_y"] == 840
    assert geo_seen[-1] == ("500x200+-1920+840", True)
    assert layer.allow_geometry is False

    # 3. reset_position clears pos_x/pos_y and snaps back to primary top-right even though hwnd is on monitor 2
    rx, ry = layer.reset_position()
    assert (rx, ry) == (1920 - 500 - 24, 24)
    assert layer.look["pos_x"] is None and layer.look["pos_y"] is None
    assert geo_seen[-1] == (f"500x200+{1920 - 500 - 24}+24", True)
    assert layer.allow_geometry is False
