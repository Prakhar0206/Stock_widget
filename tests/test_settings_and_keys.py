"""Tests for Milestone 3: #5 Full 4-tab Settings, Combined Key Pool, Hot-Reload, Appearance & Onboarding."""
from __future__ import annotations

import json
import os
import tkinter as tk
from datetime import datetime, time as dtime, timezone

import pytest

from app_core import AppController
from config import Config, combine_api_keys, dump_config, load_config, mask_api_key, save_config
from notifier import Notifier, NullBackends
from providers.finnhub import FinnhubProvider, validate_api_key
from store import Store
from test_config_store import EXAMPLE, write
from ui.common import TkTimers
from ui.settings import FirstRunKeyDialog, SettingsDialog
from ui.widget import WidgetView

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)
_NEED_DISPLAY = pytest.mark.skipif(
    not os.environ.get("DISPLAY") and os.name != "nt",
    reason="needs a display (xvfb-run)",
)


class _FakeLayer:
    def __init__(self):
        self.fits = []
        self.interactive_calls = []
        self.look = {}
        self.look_calls = []

    def fit(self, w, h):
        self.fits.append((w, h))

    def set_interactive(self, on):
        self.interactive_calls.append(on)

    def apply_look(self, look):
        self.look.update(look)
        self.look_calls.append(dict(look))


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


# ---------------------------------------------------------------------------
# 1. config.py helpers: combine_api_keys, mask_api_key, dump_config & save_config
# ---------------------------------------------------------------------------
def test_config_combine_mask_dump_and_save_roundtrip(tmp_path):
    assert combine_api_keys([" k1 ", "k2", "k1"], ["k2", "k3"]) == ["k1", "k2", "k3"]
    assert mask_api_key("demo_secret_a9f2") == "••••a9f2"
    assert mask_api_key("tiny") == "••••"

    cfg_path = tmp_path / "config.json"
    cfg = Config(
        poll_seconds=15,
        default_priority="HIGH",
        sound=False,
        toast=True,
        quiet_hours_ist=(dtime(23, 0), dtime(7, 30)),
        extended_hours=False,
        look={"opacity": 0.85, "background_mode": "transparent", "size": 13},
        api_keys=["c1", "c2", "c3", "c4"],
        num_keys=4,
    )
    save_config(cfg_path, cfg, env_keys=["e1"])
    loaded, warns = load_config(cfg_path, env_keys=["e1"])
    assert warns == []
    assert loaded.poll_seconds == 15
    assert loaded.num_keys == 5
    assert loaded.quiet_hours_ist == (dtime(23, 0), dtime(7, 30))
    assert float(loaded.look["opacity"]) == 0.85
    assert loaded.look["background_mode"] == "transparent"
    assert loaded.look["size"] == 13
    assert loaded.api_keys == ["c1", "c2", "c3", "c4"]


# ---------------------------------------------------------------------------
# 2. providers/finnhub.py: validate_api_key & set_keys
# ---------------------------------------------------------------------------
def test_finnhub_validate_api_key_and_set_keys():
    class _Resp:
        def __init__(self, code, data=None):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    class _Sess:
        def __init__(self, resp_or_exc):
            self.headers = {}
            self._r = resp_or_exc
            self.last_headers = None

        def get(self, url, params=None, headers=None, timeout=8.0):
            self.last_headers = dict(headers or {})
            if isinstance(self._r, Exception):
                raise self._r
            return self._r

    ok_sess = _Sess(_Resp(200, {"c": 210.5, "pc": 208.0}))
    assert validate_api_key("  VALID_KEY_1234  ", session=ok_sess)[0] is True
    assert ok_sess.last_headers["X-Finnhub-Token"] == "VALID_KEY_1234"

    assert validate_api_key("BAD_KEY_1234", session=_Sess(_Resp(401, {})))[0] is False
    assert validate_api_key("ERR_KEY_1234", session=_Sess(_Resp(200, {"error": "Invalid"})))[0] is False
    assert validate_api_key("RL_KEY_12345", session=_Sess(_Resp(429, {})))[0] is True
    ok, msg = validate_api_key("NET_KEY_1234", session=_Sess(OSError("offline")))
    assert ok is False and "NET_KEY_1234" not in msg

    fp = FinnhubProvider(["k1", "k2"])
    fp._calls = [7, 3]
    fp.rejected_until["k2"] = 999999.0
    assert fp.set_keys(["k2", "k3", "k4"]) == 3
    st = fp.pool_status()
    assert [k["calls"] for k in st] == [3, 0, 0]
    assert fp._s.headers["X-Finnhub-Token"] == "k2"
    assert fp.set_keys([]) == 0
    assert "X-Finnhub-Token" not in fp._s.headers


# ---------------------------------------------------------------------------
# 3. AppController: update_config, combined key management & redaction
# ---------------------------------------------------------------------------
def test_controller_update_config_and_combined_key_management(tmp_path):
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    notifier = Notifier(Config(adaptive_polling=True), NullBackends(), TkTimers, lambda: T0)
    fp = FinnhubProvider(["ENV_KEY_0001"])
    fp.key_source = "environment"
    ctrl = AppController(Config(adaptive_polling=True, num_keys=1), st, fp, notifier, now_fn=lambda: T0)
    ctrl.env_keys = ["ENV_KEY_0001"]

    key_updates = []
    look_updates = []
    ctrl.on_keys_updated = key_updates.append
    ctrl.on_look_changed = look_updates.append

    # Managed keys show env key as non-removable
    info0 = ctrl.managed_api_keys_info()
    assert len(info0) == 1
    assert info0[0]["masked"] == "••••0001"
    assert info0[0]["source"] == "environment"
    assert info0[0]["removable"] is False

    # Bad key rejected without mutating config.json and raw key never in error message
    with pytest.raises(ValueError) as exc_bad:
        ctrl.test_and_add_api_keys(
            "SECRET_RAW_BAD_9999",
            validator=lambda _k: (False, "Invalid API key (HTTP 401)."),
        )
    assert "SECRET_RAW_BAD_9999" not in str(exc_bad.value)
    assert "••••9999" in str(exc_bad.value)

    # Valid keys added & combined with env key cleanly (duplicates skipped)
    res = ctrl.test_and_add_api_keys(
        "ENV_KEY_0001, APP_KEY_1111, APP_KEY_2222, APP_KEY_3333",
        validator=lambda _k: (True, "Key valid"),
    )
    assert res == {"added": 3, "skipped_duplicates": 1, "total": 4}
    assert key_updates[-1] == ["ENV_KEY_0001", "APP_KEY_1111", "APP_KEY_2222", "APP_KEY_3333"]
    assert ctrl.cfg.poll_seconds == 15  # upgraded automatically at 4 combined keys

    # Remove 1 app-saved key
    info1 = ctrl.managed_api_keys_info()
    assert [i["source"] for i in info1] == ["environment", "config.json", "config.json", "config.json"]
    rm_res = ctrl.remove_saved_api_key(info1[1]["config_index"])
    assert rm_res["total"] == 3
    assert ctrl.cfg.api_keys == ["APP_KEY_2222", "APP_KEY_3333"]

    # Update Quiet Hours + Appearance -> persists to config.json & fires look callback
    ctrl.update_config(
        quiet_hours_ist=("22:30", "06:45"),
        sound=False,
        extended_hours=False,
        look={"opacity": 0.78, "background_mode": "transparent", "size": 13},
    )
    assert ctrl.cfg.quiet_hours_ist == (dtime(22, 30), dtime(6, 45))
    assert ctrl.notifier.cfg.sound is False
    assert look_updates[-1]["opacity"] == 0.78
    saved_cfg = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved_cfg["quiet_hours_ist"] == {"start": "22:30", "end": "06:45"}
    assert saved_cfg["look"]["size"] == 13


# ---------------------------------------------------------------------------
# 4. UI: 4-tab SettingsDialog, Live Appearance & FirstRunKeyDialog
# ---------------------------------------------------------------------------
@_NEED_DISPLAY
def test_4tab_settings_dialog_and_live_appearance(tmp_path, monkeypatch):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(adaptive_polling=True), NullBackends(), TkTimers(root), lambda: T0)
        fp = FinnhubProvider(["ENV_SECRET_0001"])
        ctrl = AppController(Config(adaptive_polling=True, num_keys=1), st, fp, notifier, now_fn=lambda: T0)
        ctrl.env_keys = ["ENV_SECRET_0001"]
        ctrl.on_keys_updated = lambda keys: fp.set_keys(keys)

        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
        ctrl.on_look_changed = view.apply_look
        view.toggle_mini()
        view.enter_edit()
        root.update()

        dlg = SettingsDialog(
            root,
            ctrl,
            key_validator=lambda k: ("OK" in k, "Key valid" if "OK" in k else "Invalid API key (HTTP 401)."),
        )
        root.update()
        assert list(dlg._tab_btns.keys()) == ["general", "alerts", "feed", "appearance"]
        assert dlg._active_tab == "general"
        assert not hasattr(dlg, "cb_click_through")

        # Tab 2: Quiet hours validation & save
        dlg.select_tab("alerts")
        assert dlg._active_tab == "alerts"
        dlg.cb_quiet.invoke()
        dlg.v_quiet_start.set("22:15")
        dlg.v_quiet_end.set("06:30")
        dlg.btn_save_quiet.invoke()
        assert ctrl.cfg.quiet_hours_ist == (dtime(22, 15), dtime(6, 30))
        dlg.v_quiet_start.set("99:99")
        dlg.btn_save_quiet.invoke()
        assert "HH:MM" in dlg.lbl_status.cget("text")

        # Tab 3: API keys add/remove UI
        dlg.select_tab("feed")
        dlg.v_new_keys.set("BAD_KEY_1234")
        dlg.btn_add_keys.invoke()
        assert "Invalid API key" in dlg.lbl_status.cget("text")

        dlg.v_new_keys.set("OK_KEY_5555")
        dlg.btn_add_keys.invoke()
        root.update()
        assert "Saved 1 key" in dlg.lbl_status.cget("text")
        assert fp.key_count == 2
        assert ctrl.cfg.api_keys == ["OK_KEY_5555"]

        # Remove the saved key via its Remove button
        import ui.settings as settings_mod
        monkeypatch.setattr(settings_mod.messagebox, "askyesno", lambda *_a, **_kw: True)
        rm_btns = [
            w for row in dlg.keys_list_frame.winfo_children()
            for w in row.winfo_children()
            if isinstance(w, tk.Button) and w.cget("text") == "Remove"
        ]
        assert len(rm_btns) == 1  # env key has no Remove button
        rm_btns[0].invoke()
        assert fp.key_count == 1 and ctrl.cfg.api_keys == []

        # Tab 4: Live appearance apply (opacity, transparent mode, text size) + Mini Tracker opacity sync
        dlg.select_tab("appearance")
        dlg.v_opacity.set(75)
        dlg.v_bg_mode.set("transparent")
        dlg.v_font_size.set(13)
        dlg._on_appearance_commit()
        root.update()

        assert layer.look["opacity"] == 0.75
        assert view.transparent is True
        assert int(view.f.cget("size")) == 13
        assert abs(view.mini._alpha - 0.75) < 1e-6

        dlg.destroy()
        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_first_run_key_dialog_saves_valid_key_and_closes(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(), st, FinnhubProvider([]), notifier, now_fn=lambda: T0)

        dlg = FirstRunKeyDialog(
            root,
            ctrl,
            validator=lambda k: (k.startswith("GOOD"), "Key valid" if k.startswith("GOOD") else "Invalid API key (HTTP 401)."),
        )
        root.update()
        dlg.v_keys.set("WRONG_12345")
        dlg.btn_save.invoke()
        assert "Invalid API key" in dlg.lbl_status.cget("text")
        assert ctrl.cfg.api_keys == []
        assert dlg.winfo_exists()

        dlg.v_keys.set("GOOD_KEY_8888")
        dlg.btn_save.invoke()
        root.update()
        assert ctrl.cfg.api_keys == ["GOOD_KEY_8888"]
        assert not dlg.winfo_exists()
    finally:
        root.destroy()


# ---------------------------------------------------------------------------
# 5. Regression tests for audit fixes
# ---------------------------------------------------------------------------
def test_dump_config_json_serializes_decimal_look(tmp_path):
    cfg_path = tmp_path / "config.json"
    save_config(cfg_path, Config(look={"opacity": 0.72, "background_mode": "transparent", "size": 11}))
    loaded, warns = load_config(cfg_path)
    assert warns == []
    dumped = dump_config(loaded)
    encoded = json.dumps(dumped)
    decoded = json.loads(encoded)
    assert decoded["look"]["opacity"] == pytest.approx(0.72)


def test_ws_reconnect_resets_index_backoff_closes_and_wakes():
    import queue as q_mod
    from providers.finnhub_ws import FinnhubWebSocketStream

    closed = []

    class _FakeWS:
        def close(self):
            closed.append(True)

    ws = FinnhubWebSocketStream(
        lambda: ["k1", "k2"],
        lambda: ["AAPL"],
        lambda _s: None,
        lambda: True,
        q_mod.Queue(),
        ws_factory=lambda *a, **kw: _FakeWS(),
    )
    ws._backoff_step = 3
    ws._key_idx = 1
    ws._ws = _FakeWS()
    ws._wake_evt.clear()
    ws.reconnect()
    assert ws._backoff_step == 0
    assert ws._key_idx == 0
    assert closed == [True]
    assert ws._wake_evt.is_set() is True


def test_scheduler_set_paused_stops_and_resumes_polling():
    import queue as q_mod
    import threading
    from scheduler import Scheduler

    poll_calls = threading.Event()
    count = [0]

    class _CountingProvider:
        name = "mock"
        key_count = 1

        def fetch_quotes(self, symbols):
            count[0] += 1
            poll_calls.set()
            return []

    q = q_mod.Queue()
    sched = Scheduler(_CountingProvider(), lambda: ["AAPL"], q, Config())
    sched.poll_once = lambda: (_ for _ in ()).throw(AssertionError("should not poll while paused")) if sched.paused else (
        poll_calls.set() or 0.05
    )
    sched.set_paused(True)
    sched.start()
    try:
        assert not poll_calls.wait(timeout=0.15)
        assert sched.paused is True
        sched.set_paused(False)
        assert poll_calls.wait(timeout=1.0)
        assert sched.paused is False
    finally:
        sched.stop()
        sched.join(timeout=1.5)


def test_desktop_layer_apply_look_preserves_transparent_colorkey(monkeypatch):
    import desktop_layer as dl_mod

    class _FakeRoot:
        def __init__(self):
            self.attrs = []

        def attributes(self, k, v):
            self.attrs.append((k, v))

    root = _FakeRoot()
    layer = dl_mod.DesktopLayer(root, {"opacity": 0.92, "background_mode": "transparent"})
    layer.hwnd = 12345
    layer.interactive = False
    lwa_calls = []
    monkeypatch.setattr(dl_mod, "SetLayeredWindowAttributes", lambda *a: lwa_calls.append(a))

    layer.apply_look({"opacity": 0.80, "background_mode": "transparent"})
    assert root.attrs[-1] == ("-alpha", 0.80)
    assert lwa_calls == []


@_NEED_DISPLAY
def test_apply_look_preserves_move_position_and_clears_render_sig(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        notifier = Notifier(Config(adaptive_polling=True), NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(Config(adaptive_polling=True), st, FinnhubProvider(["K1"]), notifier, now_fn=lambda: T0)
        ctrl.set_widget_position(140, 260)
        layer = _FakeLayer()
        view = WidgetView(root, ctrl, layer, {"opacity": 0.92}, now_fn=lambda: T0)
        view.render()
        assert view._last_render_sig is not None

        view.apply_look({"opacity": 0.78, "pos_x": None, "pos_y": None})
        assert view.look["pos_x"] == 140
        assert view.look["pos_y"] == 260
        assert view._last_render_sig is not None  # render() rebuilt & set fresh sig
        view.hidden = True
        view._last_render_sig = ("stale",)
        view.apply_look({"opacity": 0.74})
        assert view._last_render_sig is None
        view.cleanup()
    finally:
        root.destroy()


@_NEED_DISPLAY
def test_settings_preserves_custom_delivery_timings_and_commits_dirty_opacity_on_close(tmp_path):
    root = _new_tk_root()
    try:
        st = Store(tmp_path)
        write(st.watchlist_path, EXAMPLE)
        cfg = Config(pop_seconds=12, escalation_seconds=180, default_priority="CUSTOM")
        notifier = Notifier(cfg, NullBackends(), TkTimers(root), lambda: T0)
        ctrl = AppController(cfg, st, FinnhubProvider(["K1"]), notifier, now_fn=lambda: T0)

        dlg = SettingsDialog(root, ctrl)
        root.update()
        # Toggle master sound on Alerts tab -> custom pop_seconds=12, escalation_seconds=180, CUSTOM priority preserved
        dlg.select_tab("alerts")
        dlg.cb_master_sound.invoke()
        assert ctrl.cfg.pop_seconds == 12
        assert ctrl.cfg.escalation_seconds == 180
        assert ctrl.cfg.default_priority == "CUSTOM"

        # Slide opacity without ButtonRelease-1 -> dirty flag commits on _close()
        dlg.select_tab("appearance")
        dlg.v_opacity.set(66)
        dlg._on_opacity_slide(66)
        assert dlg._opacity_dirty is True
        dlg._close()
        assert float(ctrl.cfg.look["opacity"]) == pytest.approx(0.66)
    finally:
        root.destroy()
