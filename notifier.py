"""Delivery rules for shifted Priority tiers (LOW/MEDIUM/HIGH/CUSTOM).
Backends and timers are injected so rules are testable without Windows.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from config import Config, in_quiet_hours
from messages import format_notification
from models import CustomNotification, resolve_notification_spec

log = logging.getLogger("saw.notifier")
FLASH_MS = 2000
BEEP_EVERY_MS = 1200

_TONE_RANK = {"none": 0, "chime": 1, "beep": 2, "bell": 3, "alarm": 4}


class NullBackends:
    """Used on non-Windows machines and in tests."""
    def toast(self, text: str, stay: bool, silent: bool): ...
    def beep(self, kind: str): ...
    def popup_show(self, text: str, priority: str, seconds: int, on_ack: Callable): ...
    def popup_close(self): ...
    def flash(self, symbol: str, ms: int): ...


class WindowsBackends(NullBackends):
    """Toast via windows-toasts (winotify as fallback), sound via winsound."""

    def __init__(self, popup=None, flash_cb=None):
        self._popup, self._flash = popup, flash_cb
        self._toaster = None
        self._lock = threading.Lock()
        self._q_lock = threading.Lock()
        self._toast_q: Optional[queue.Queue] = None
        self._toast_thread: Optional[threading.Thread] = None
        self._wt_retry_after: float = 0.0
        self._mode = None
        try:
            import windows_toasts  # noqa: F401
            self._mode = "wt"
        except Exception:
            try:
                import winotify  # noqa: F401
                self._mode = "wn"
            except Exception:
                log.warning("no toast library available; toasts disabled")

    def _ensure_toast_worker(self) -> queue.Queue:
        with self._q_lock:
            if self._toast_q is None:
                self._toast_q = queue.Queue(maxsize=32)
            if self._toast_thread is None or not self._toast_thread.is_alive():
                def _run():
                    q_ref = self._toast_q
                    while True:
                        item = q_ref.get()
                        if item is None:
                            return
                        t_txt, t_stay, t_silent = item
                        self._toast_blocking(t_txt, t_stay, t_silent)
                self._toast_thread = threading.Thread(target=_run, daemon=True, name="toast-worker")
                self._toast_thread.start()
            return self._toast_q

    def toast(self, text, stay, silent=True):
        if self._mode is None:
            return
        q_ref = self._ensure_toast_worker()
        try:
            q_ref.put_nowait((text, stay, bool(silent)))
        except queue.Full:
            try:
                q_ref.get_nowait()
            except queue.Empty:
                pass
            try:
                q_ref.put_nowait((text, stay, bool(silent)))
            except queue.Full:
                pass

    def _send_winotify(self, text: str, stay: bool, silent: bool) -> None:
        import winotify
        lines = text.split("\n")
        n = winotify.Notification(
            "Stock Alert Widget",
            lines[0],
            "\n".join(lines[1:]),
            duration="long" if stay else "short",
        )
        audio_mod = getattr(winotify, "audio", None)
        if silent:
            if audio_mod is not None and hasattr(audio_mod, "Silent"):
                n.audio = audio_mod.Silent
        elif hasattr(n, "set_audio") and audio_mod is not None and hasattr(audio_mod, "Default"):
            n.set_audio(audio_mod.Default, loop=False)
        n.show()

    def _toast_blocking(self, text, stay, silent=True):
        with self._lock:
            if self._mode == "wt":
                if time.monotonic() < self._wt_retry_after:
                    try:
                        self._send_winotify(text, bool(stay), bool(silent))
                    except Exception as wn_exc:
                        log.warning("toast failed: %s", type(wn_exc).__name__)
                    return
                try:
                    from windows_toasts import Toast, ToastScenario, WindowsToaster
                    from windows_toasts.toast_audio import ToastAudio
                    if self._toaster is None:
                        self._toaster = WindowsToaster("Stock Alert Widget")
                    lines = text.split("\n")
                    fields = lines if len(lines) <= 3 else lines[:2] + ["\n".join(lines[2:])]
                    kw = {"audio": ToastAudio(silent=bool(silent))}
                    if stay:
                        kw["scenario"] = ToastScenario.Alarm
                    self._toaster.show_toast(Toast(fields, **kw))
                    return
                except Exception as exc:
                    log.warning("windows-toasts failed (%s); falling back to winotify for 5 min", type(exc).__name__)
                    self._toaster = None
                    self._wt_retry_after = time.monotonic() + 300.0
                    try:
                        self._send_winotify(text, bool(stay), bool(silent))
                    except Exception as wn_exc:
                        log.warning("toast failed: %s", type(wn_exc).__name__)
                    return
            if self._mode == "wn":
                try:
                    self._send_winotify(text, bool(stay), bool(silent))
                except Exception as exc:
                    log.warning("toast failed: %s", type(exc).__name__)

    def beep(self, kind):
        if kind == "none":
            return
        try:
            import winsound
            sound_map = {
                "alarm": winsound.MB_ICONHAND,
                "high": winsound.MB_ICONHAND,
                "beep": winsound.MB_ICONEXCLAMATION,
                "medium": winsound.MB_ICONEXCLAMATION,
                "bell": winsound.MB_ICONASTERISK,
                "chime": winsound.MB_ICONASTERISK,
                "low": winsound.MB_ICONASTERISK,
            }
            winsound.MessageBeep(sound_map.get(kind, winsound.MB_ICONASTERISK))
        except Exception as exc:
            log.warning("sound failed: %s", type(exc).__name__)

    def popup_show(self, text, priority, seconds, on_ack):
        if self._popup:
            self._popup.show(text, priority, seconds, on_ack)

    def popup_close(self):
        if self._popup:
            self._popup.close()

    def close(self) -> None:
        """Stop the toast worker thread cleanly on shutdown."""
        with self._q_lock:
            q_ref = self._toast_q
            t_ref = self._toast_thread
            self._toast_q = None
            self._toast_thread = None
        if q_ref is not None:
            try:
                q_ref.put_nowait(None)
            except queue.Full:
                try:
                    q_ref.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q_ref.put_nowait(None)
                except queue.Full:
                    pass
        if t_ref is not None and t_ref.is_alive() and t_ref is not threading.current_thread():
            t_ref.join(timeout=1.5)

    def flash(self, symbol, ms):
        if self._flash:
            self._flash(symbol, ms)


def _merge_specs(events: list) -> CustomNotification:
    specs = [ev.notification or resolve_notification_spec(ev.priority) for ev in events]
    popup = any(s.popup for s in specs)
    toast = any(s.toast for s in specs)
    repeat = any(s.repeat_until_ack for s in specs)
    sound_seconds = max(s.sound_seconds for s in specs)
    best_tone = max((s.sound_tone for s in specs), key=lambda t: _TONE_RANK.get(t, 0))
    return CustomNotification(
        popup=popup,
        toast=toast,
        sound_tone=best_tone,
        sound_seconds=sound_seconds,
        repeat_until_ack=repeat,
    )


class Notifier:
    NOTIFY_SUPPORTS_NOW = True

    def __init__(self, cfg: Config, backends, timers, now_fn: Callable[[], datetime]):
        """timers: object with schedule(ms, fn) -> handle and cancel(handle)."""
        self.cfg, self.b, self.t, self.now_fn = cfg, backends, timers, now_fn
        self.muted = False
        self._latest: Optional[dict] = None      # most recent unacked alert batch, for Alt+A & Mini pill
        self._pending_high: Optional[dict] = None
        self._test_preview: Optional[dict] = None
        self._listeners: list = []
        self._ack_listeners: list = []
        self._beep_h = self._beep_stop_h = self._end_h = self._esc_h = None

    def add_listener(self, fn: Callable[[], None]) -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[], None]) -> None:
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def add_ack_listener(self, fn: Callable[[list[str]], None]) -> None:
        if fn not in self._ack_listeners:
            self._ack_listeners.append(fn)

    def _notify_listeners(self) -> None:
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                log.exception("notifier listener failed")

    def _notify_ack_listeners(self, event_ids: list[str]) -> None:
        if not event_ids:
            return
        for fn in list(self._ack_listeners):
            try:
                fn(event_ids)
            except Exception:
                log.exception("notifier ack listener failed")

    def toggle_mute(self) -> bool:
        self.muted = not self.muted
        if self.muted:
            self._stop_beep()
        self._notify_listeners()
        return self.muted

    def notify_session_transition(
        self,
        title: str,
        body: str,
        *,
        chime: bool = False,
        toast: bool = False,
        now: Optional[datetime] = None,
    ) -> bool:
        """Deliver a live-only market session bell (toast and/or chime) without affecting
        _latest stock alert batches, active popups, escalation alarms, or Alerts Inbox."""
        if not chime and not toast:
            return False
        t_now = now or self.now_fn()
        delivered = False
        if toast and self.cfg.toast and not self.muted:
            text = f"{title}\n{body}" if body else title
            self.b.toast(text, stay=False, silent=True)
            delivered = True
        if chime:
            quiet = self.muted or in_quiet_hours(self.cfg, t_now) or not self.cfg.sound
            if not quiet:
                self.b.beep("chime")
                delivered = True
        return delivered

    def notify_proximity_alert(
        self,
        title: str,
        body: str,
        *,
        chime: bool = False,
        toast: bool = False,
        now: Optional[datetime] = None,
    ) -> bool:
        """Deliver a live-only approaching-alert heads-up (toast and/or chime) without touching
        _latest stock alert batches, popups, escalation alarms, or Alerts Inbox."""
        if not chime and not toast:
            return False
        t_now = now or self.now_fn()
        # Intentional: approaching alerts suppress both chimes and toasts during Quiet Hours
        # (matching the Settings -> Alerts & Sound Quiet Hours checkbox copy).
        if self.muted or in_quiet_hours(self.cfg, t_now):
            return False
        delivered = False
        if toast and self.cfg.toast:
            text = f"{title}\n{body}" if body else title
            self.b.toast(text, stay=False, silent=True)
            delivered = True
        if chime and self.cfg.sound:
            self.b.beep("chime")
            delivered = True
        return delivered

    def notify_earnings_reminder(
        self,
        title: str,
        body: str,
        *,
        chime: bool = False,
        toast: bool = False,
        now: Optional[datetime] = None,
    ) -> bool:
        """Deliver a live-only watchlist earnings reminder (toast and/or chime) without touching
        _latest stock alert batches, popups, escalation alarms, or Alerts Inbox."""
        if not chime and not toast:
            return False
        t_now = now or self.now_fn()
        # Intentional: defer earnings reminders during Quiet Hours (matches Settings copy
        # and locked contract in tests/test_calendar_feeds.py).
        if self.muted or in_quiet_hours(self.cfg, t_now):
            return False
        delivered = False
        if toast and self.cfg.toast:
            text = f"{title}\n{body}" if body else title
            self.b.toast(text, stay=False, silent=True)
            delivered = True
        if chime and self.cfg.sound:
            self.b.beep("chime")
            delivered = True
        return delivered

    def active_alert_entry(self) -> Optional[dict]:
        """Return active unacked alert entry, prioritizing real alerts over a test preview."""
        cur = self._latest
        if isinstance(cur, dict) and not cur.get("acked"):
            return cur
        tp = self._test_preview
        if isinstance(tp, dict) and not tp.get("acked"):
            return tp
        return None

    def notify_test_preview(self, note, now: Optional[datetime] = None) -> None:
        """Display a synthetic test popup/toast/sound and illuminate the Mini Tracker alert pill
        WITHOUT mutating `_latest`, `_pending_high`, or invoking `_ack_listeners`."""
        if now is None:
            now = self.now_fn()
        spec = _merge_specs(note.events)
        text = format_notification(note, now)
        preview = {
            "text": text,
            "priority": "HIGH",
            "popup_priority": "HIGH",
            "acked": False,
            "count": 1,
            "spec": spec,
            "live_event_ids": [],
            "live_event_prios": {},
            "is_offline_summary": False,
            "has_offline_summary": False,
            "offline_count": 0,
            "offline_summary_prio": None,
            "has_system_events": False,
            "system_event_count": 0,
            "system_event_prio": None,
            "is_test_preview": True,
            "started_beep": False,
        }
        self._test_preview = preview
        for ev in note.events:
            self.b.flash(ev.symbol, FLASH_MS)
        self._notify_listeners()
        quiet = self.muted or in_quiet_hours(self.cfg, now) or not self.cfg.sound
        if spec.toast and self.cfg.toast and not self.muted:
            self.b.toast(text, stay=spec.repeat_until_ack, silent=True)
        # Do not disturb an active real alarm escalation timer.
        has_real_high = isinstance(self._pending_high, dict) and not self._pending_high.get("acked")
        if spec.popup:
            if self._end_h is not None:
                self.t.cancel(self._end_h)
                self._end_h = None
            self.b.popup_show(text, "HIGH", self.cfg.pop_seconds, self.acknowledge_latest)
            self._end_h = self.t.schedule(self.cfg.pop_seconds * 1000, self._end_popup)
        if not quiet and spec.sound_tone != "none" and not has_real_high:
            if spec.sound_seconds <= 0:
                self.b.beep(spec.sound_tone)
            else:
                self._stop_beep()
                self._beep_loop(spec.sound_tone)
                self._beep_stop_h = self.t.schedule(spec.sound_seconds * 1000, self._stop_beep)
                preview["started_beep"] = True

    def notify(self, note, now: Optional[datetime] = None) -> None:
        if now is None:
            now = self.now_fn()
        # Any real notification immediately supersedes an active test preview so
        # subsequent Acknowledge / Alt+A operates on the real alert, and a real
        # LOW alert never leaves a stale test popup or test siren running.
        prev_tp = self._test_preview
        if prev_tp is not None:
            was_unacked = isinstance(prev_tp, dict) and not prev_tp.get("acked")
            if was_unacked:
                prev_tp["acked"] = True
            self._test_preview = None
            if was_unacked:
                self.b.popup_close()
                if self._end_h is not None:
                    self.t.cancel(self._end_h)
                    self._end_h = None
                if prev_tp.get("started_beep"):
                    self._stop_beep()
        spec = _merge_specs(note.events)
        eff_prio = "HIGH" if spec.repeat_until_ack else ("MEDIUM" if spec.popup else "LOW")
        text = format_notification(note, now)

        prev = self._latest
        unacked_prev = bool(prev and not prev.get("acked"))
        new_count = len(note.events)
        rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        is_offline_summary = bool(note.events) and all(
            getattr(ev, "kind", None) == "offline_summary" for ev in note.events
        )
        sys_events = [
            ev for ev in note.events if getattr(ev, "kind", None) in ("feed_stale", "key_invalid")
        ]
        has_system_events = bool(sys_events)
        cur_sys_count = len(sys_events)

        def _ev_prio(ev) -> str:
            ev_spec = getattr(ev, "notification", None) or resolve_notification_spec(ev.priority)
            if ev_spec.repeat_until_ack or ev.priority == "HIGH":
                return "HIGH"
            if ev_spec.popup or ev.priority == "MEDIUM":
                return "MEDIUM"
            return "LOW"

        sys_prios = [
            _ev_prio(ev) for ev in note.events if getattr(ev, "kind", None) in ("feed_stale", "key_invalid")
        ]
        cur_sys_prio = max(sys_prios, key=lambda p: rank.get(p, 1)) if sys_prios else None

        live_ids: list[str] = []
        live_prios: dict[str, str] = {}
        for ev in note.events:
            eid = getattr(ev, "event_id", "")
            if (
                eid
                and not getattr(ev, "offline", False)
                and ev.kind not in ("feed_stale", "key_invalid", "offline_summary")
            ):
                live_ids.append(eid)
                live_prios[eid] = _ev_prio(ev)

        if is_offline_summary:
            active_high = (
                self._pending_high
                if (isinstance(self._pending_high, dict) and not self._pending_high.get("acked"))
                else (prev if (unacked_prev and isinstance(prev, dict) and prev.get("priority") == "HIGH") else None)
            )
            prev_sys = bool(unacked_prev and prev and prev.get("has_system_events"))
            prev_sys_prio = (prev.get("system_event_prio") or "MEDIUM") if prev_sys else None

            if active_high is not None and eff_prio != "HIGH":
                base_state = prev if (unacked_prev and isinstance(prev, dict)) else active_high
                hi_live_ids = list(active_high.get("live_event_ids", []))
                prev_live_ids = list(dict.fromkeys(hi_live_ids + list(base_state.get("live_event_ids", []))))
                prev_live_prios = {
                    **dict(active_high.get("live_event_prios", {})),
                    **dict(base_state.get("live_event_prios", {})),
                }
                prev_off_prio = base_state.get("offline_summary_prio") if base_state.get("has_offline_summary") else (
                    active_high.get("offline_summary_prio") if active_high.get("has_offline_summary") else None
                )
                merged_off_prio = max(
                    [p for p in (prev_off_prio, eff_prio) if p], key=lambda p: rank.get(p, 1)
                )
                total_count = (prev.get("count", 1) if unacked_prev and prev else 1) + new_count
                preserved_spec = active_high.get("spec") or spec
                preserved_text = active_high.get("text") or text
                prev_sys_cnt = int(base_state.get("system_event_count", 1 if prev_sys else 0))
                self._latest = {
                    "text": preserved_text,
                    "priority": "HIGH",
                    "acked": False,
                    "count": total_count,
                    "spec": preserved_spec,
                    "live_event_ids": prev_live_ids,
                    "live_event_prios": prev_live_prios,
                    "is_offline_summary": bool(not prev_live_ids and not prev_sys),
                    "has_offline_summary": True,
                    "offline_count": int(base_state.get("offline_count", 0)) + new_count,
                    "offline_summary_prio": merged_off_prio,
                    "has_system_events": prev_sys,
                    "system_event_count": prev_sys_cnt,
                    "system_event_prio": prev_sys_prio,
                }
                self._pending_high = active_high
            elif active_high is not None and eff_prio == "HIGH" and (
                (prev.get("live_event_ids") if (unacked_prev and isinstance(prev, dict)) else None)
                or active_high.get("live_event_ids")
                or prev_sys
            ):
                base_state = prev if (unacked_prev and isinstance(prev, dict)) else active_high
                hi_live_ids = list(active_high.get("live_event_ids", []))
                prev_live_ids = list(dict.fromkeys(hi_live_ids + list(base_state.get("live_event_ids", []))))
                prev_live_prios = {
                    **dict(active_high.get("live_event_prios", {})),
                    **dict(base_state.get("live_event_prios", {})),
                }
                if unacked_prev and prev is not None:
                    prev["acked"] = True
                if active_high is not self._latest:
                    active_high["acked"] = True
                if self._esc_h is not None:
                    self.t.cancel(self._esc_h)
                    self._esc_h = None
                total_count = (prev.get("count", 1) if unacked_prev and prev else 1) + new_count
                prev_sys_cnt = int(base_state.get("system_event_count", 1 if prev_sys else 0))
                self._latest = {
                    "text": text,
                    "priority": "HIGH",
                    "acked": False,
                    "count": total_count,
                    "spec": spec,
                    "live_event_ids": prev_live_ids,
                    "live_event_prios": prev_live_prios,
                    "is_offline_summary": False,
                    "has_offline_summary": True,
                    "offline_count": int(base_state.get("offline_count", 0)) + new_count,
                    "offline_summary_prio": "HIGH",
                    "has_system_events": prev_sys,
                    "system_event_count": prev_sys_cnt,
                    "system_event_prio": prev_sys_prio,
                }
                self._pending_high = self._latest
            else:
                prev_live_ids = list(prev.get("live_event_ids", [])) if (unacked_prev and isinstance(prev, dict)) else []
                prev_live_prios = dict(prev.get("live_event_prios", {})) if (unacked_prev and isinstance(prev, dict)) else {}
                prev_sys_cnt = int(prev.get("system_event_count", 1 if prev_sys else 0)) if (unacked_prev and isinstance(prev, dict)) else 0
                prev_prio = prev.get("priority", "LOW") if (unacked_prev and isinstance(prev, dict)) else "LOW"
                prev_off_prio = prev.get("offline_summary_prio") if (unacked_prev and isinstance(prev, dict) and prev.get("has_offline_summary")) else None
                prev_off_cnt = int(prev.get("offline_count", 0)) if (unacked_prev and isinstance(prev, dict) and prev.get("has_offline_summary")) else 0
                merged_off_prio = max([p for p in (prev_off_prio, eff_prio) if p], key=lambda p: rank.get(p, 0))
                merged_prio = max((prev_prio, eff_prio), key=lambda p: rank.get(p, 0)) if unacked_prev else eff_prio
                total_count = ((prev.get("count", 1) if isinstance(prev, dict) else 1) + new_count) if unacked_prev else new_count
                keep_prev_active = bool(unacked_prev and isinstance(prev, dict) and rank.get(prev_prio, 0) > rank.get(eff_prio, 0))
                preserved_spec = (prev.get("spec") or spec) if keep_prev_active else spec
                preserved_text = (prev.get("text") or text) if keep_prev_active else text
                preserved_popup_prio = (
                    (prev.get("popup_priority") or prev_prio)
                    if keep_prev_active
                    else merged_prio
                )
                if unacked_prev and prev is not None:
                    prev["acked"] = True
                if self._pending_high is not None and self._pending_high is not prev:
                    self._pending_high["acked"] = True
                if not keep_prev_active and self._esc_h is not None:
                    self.t.cancel(self._esc_h)
                    self._esc_h = None
                self._latest = {
                    "text": preserved_text,
                    "priority": merged_prio,
                    "popup_priority": preserved_popup_prio,
                    "acked": False,
                    "count": total_count,
                    "spec": preserved_spec,
                    "live_event_ids": prev_live_ids,
                    "live_event_prios": prev_live_prios,
                    "is_offline_summary": True,
                    "has_offline_summary": True,
                    "offline_count": prev_off_cnt + new_count,
                    "offline_summary_prio": merged_off_prio,
                    "has_system_events": prev_sys,
                    "system_event_count": prev_sys_cnt,
                    "system_event_prio": prev_sys_prio,
                }
                self._pending_high = self._latest if merged_prio == "HIGH" else None
                if keep_prev_active:
                    # Do not abort an active higher-priority (e.g. MEDIUM 5s) beep when a lower offline summary arrives.
                    for ev in note.events:
                        self.b.flash(ev.symbol, FLASH_MS)
                    self._notify_listeners()
                    quiet = self.muted or in_quiet_hours(self.cfg, now) or not self.cfg.sound
                    if spec.toast and self.cfg.toast and not self.muted:
                        self.b.toast(text, stay=spec.repeat_until_ack, silent=True)
                    if not quiet and spec.sound_tone != "none" and self._beep_h is None:
                        self.b.beep(spec.sound_tone)
                    return
        else:
            prev_live_ids = list(prev.get("live_event_ids", [])) if unacked_prev and prev else []
            prev_live_prios = dict(prev.get("live_event_prios", {})) if unacked_prev and prev else {}
            merged_live_ids = list(dict.fromkeys(prev_live_ids + live_ids))
            merged_live_prios = {**prev_live_prios, **live_prios}
            prev_has_summary = bool(
                unacked_prev and prev and (prev.get("is_offline_summary") or prev.get("has_offline_summary"))
            )
            prev_summary_prio = prev.get("offline_summary_prio") if prev_has_summary and prev else None
            prev_sys = bool(unacked_prev and prev and prev.get("has_system_events"))
            prev_sys_prio = (prev.get("system_event_prio") or "MEDIUM") if prev_sys else None
            merged_sys = has_system_events or prev_sys
            merged_sys_prio = (
                max([p for p in (prev_sys_prio, cur_sys_prio) if p], key=lambda p: rank.get(p, 1))
                if merged_sys
                else None
            )

            prev_off_cnt = int(prev.get("offline_count", 0)) if prev_has_summary and prev else 0
            kept_high_active = False
            kept_higher_active = False
            if unacked_prev and prev.get("priority") == "HIGH" and eff_prio != "HIGH":
                kept_high_active = True
                total_count = prev.get("count", 1) + new_count
                active_high_ref = (
                    self._pending_high
                    if (isinstance(self._pending_high, dict) and not self._pending_high.get("acked"))
                    else prev
                )
                preserved_spec = active_high_ref.get("spec") or spec
                preserved_text = active_high_ref.get("text") or text
                prev_sys_cnt = int(prev.get("system_event_count", 1 if prev_sys else 0)) if (unacked_prev and prev) else 0
                merged_sys_cnt = prev_sys_cnt + cur_sys_count
                self._latest = {
                    "text": preserved_text,
                    "priority": "HIGH",
                    "acked": False,
                    "count": total_count,
                    "spec": preserved_spec,
                    "live_event_ids": merged_live_ids,
                    "live_event_prios": merged_live_prios,
                    "is_offline_summary": False,
                    "has_offline_summary": prev_has_summary,
                    "offline_count": prev_off_cnt,
                    "offline_summary_prio": prev_summary_prio,
                    "has_system_events": merged_sys,
                    "system_event_count": merged_sys_cnt,
                    "system_event_prio": merged_sys_prio,
                }
                if self._pending_high is None:
                    self._pending_high = prev
            else:
                prev_prio = prev.get("priority", "LOW") if (unacked_prev and prev) else "LOW"
                prev_popup_prio = prev.get("popup_priority") if (unacked_prev and prev) else None
                merged_prio = max((prev_prio, eff_prio), key=lambda p: rank.get(p, 0)) if unacked_prev else eff_prio
                prev_sys_cnt = int(prev.get("system_event_count", 1 if prev_sys else 0)) if unacked_prev and prev else 0
                merged_sys_cnt = prev_sys_cnt + cur_sys_count
                any_custom = any(getattr(ev, "priority", None) == "CUSTOM" for ev in note.events)
                kept_higher_active = bool(
                    unacked_prev
                    and isinstance(prev, dict)
                    and rank.get(prev_prio, 0) > rank.get(eff_prio, 0)
                )
                if kept_higher_active:
                    popup_prio = prev_popup_prio or prev_prio
                    preserved_spec = prev.get("spec") or spec
                    preserved_text = prev.get("text") or text
                else:
                    is_custom = any_custom or (prev_popup_prio == "CUSTOM")
                    popup_prio = "CUSTOM" if (is_custom and merged_prio != "HIGH" and (spec.popup or prev_popup_prio == "CUSTOM")) else merged_prio
                    preserved_spec = spec
                    preserved_text = text
                total_count = (prev.get("count", 1) + new_count) if unacked_prev else new_count
                self._latest = {
                    "text": preserved_text,
                    "priority": merged_prio,
                    "popup_priority": popup_prio,
                    "acked": False,
                    "count": total_count,
                    "spec": preserved_spec,
                    "live_event_ids": merged_live_ids,
                    "live_event_prios": merged_live_prios,
                    "is_offline_summary": False,
                    "has_offline_summary": prev_has_summary,
                    "offline_count": prev_off_cnt,
                    "offline_summary_prio": prev_summary_prio,
                    "has_system_events": merged_sys,
                    "system_event_count": merged_sys_cnt,
                    "system_event_prio": merged_sys_prio,
                }
                if merged_prio == "HIGH":
                    if self._pending_high is not None and self._pending_high is not prev:
                        self._pending_high["acked"] = True
                    self._pending_high = self._latest
                else:
                    self._pending_high = None

        for ev in note.events:
            self.b.flash(ev.symbol, FLASH_MS)
        self._notify_listeners()

        quiet = self.muted or in_quiet_hours(self.cfg, now) or not self.cfg.sound
        if spec.toast and self.cfg.toast and not self.muted:
            self.b.toast(text, stay=spec.repeat_until_ack, silent=True)

        if is_offline_summary and active_high is not None and eff_prio != "HIGH":
            if not quiet and spec.sound_tone != "none" and self._beep_h is None:
                self.b.beep(spec.sound_tone)
            return
        if not is_offline_summary and (kept_high_active or kept_higher_active):
            if not quiet and spec.sound_tone != "none" and self._beep_h is None:
                self.b.beep(spec.sound_tone)
            return

        self._deliver_active(self._latest, spec, quiet, schedule_repeat=True)

    def _deliver_active(self, cur: dict, spec: CustomNotification, quiet: bool, schedule_repeat: bool) -> None:
        self._stop_beep()
        if spec.popup:
            if self._end_h is not None:
                self.t.cancel(self._end_h)
                self._end_h = None
            self.b.popup_show(cur["text"], cur.get("popup_priority") or cur["priority"], self.cfg.pop_seconds, self.acknowledge_latest)
            self._end_h = self.t.schedule(self.cfg.pop_seconds * 1000, self._end_popup)
        if not quiet and spec.sound_tone != "none":
            if spec.sound_seconds <= 0:
                self.b.beep(spec.sound_tone)
            else:
                self._beep_loop(spec.sound_tone)
                self._beep_stop_h = self.t.schedule(spec.sound_seconds * 1000, self._stop_beep)
        if schedule_repeat and spec.repeat_until_ack:
            if self._esc_h is not None:
                self.t.cancel(self._esc_h)
            self._esc_h = self.t.schedule(
                self.cfg.escalation_seconds * 1000,
                lambda: self._escalate(cur, spec),
            )

    def sync_inbox_ack(
        self,
        removed_live_ids: set[str],
        remaining_live_ids: set[str],
        remaining_offline_count: int,
        remaining_offline_max_prio: Optional[str] = None,
        remaining_offline_text: Optional[str] = None,
        *,
        removed_offline: Optional[bool] = None,
    ) -> bool:
        cur = self._latest
        pending = self._pending_high
        if (not isinstance(cur, dict) or cur.get("acked")) and (not isinstance(pending, dict) or pending.get("acked")):
            return False

        affected = False
        removed_any_live = False
        for entry in (cur, pending):
            if not isinstance(entry, dict) or entry.get("acked"):
                continue
            e_live = set(entry.get("live_event_ids") or ())
            if e_live & removed_live_ids:
                affected = True
                removed_any_live = True
            if entry.get("is_offline_summary") or entry.get("has_offline_summary"):
                if removed_offline is True:
                    affected = True
                elif removed_offline is None and (
                    remaining_offline_count == 0
                    or remaining_offline_count != int(entry.get("offline_count", -1))
                    or remaining_offline_max_prio != entry.get("offline_summary_prio")
                ):
                    affected = True
        if not affected:
            return False

        for entry in (cur, pending):
            if not isinstance(entry, dict) or entry.get("acked"):
                continue
            kept_live = [
                eid
                for eid in (entry.get("live_event_ids") or ())
                if eid not in removed_live_ids and eid in remaining_live_ids
            ]
            entry["live_event_ids"] = kept_live
            prios = entry.get("live_event_prios")
            if isinstance(prios, dict):
                entry["live_event_prios"] = {k: v for k, v in prios.items() if k in kept_live}
            if remaining_offline_count == 0:
                entry["is_offline_summary"] = False
                entry["has_offline_summary"] = False
                entry["offline_count"] = 0
                entry["offline_summary_prio"] = None
            elif entry.get("has_offline_summary"):
                entry["offline_count"] = remaining_offline_count
                if remaining_offline_max_prio:
                    entry["offline_summary_prio"] = remaining_offline_max_prio
                if remaining_offline_text and not kept_live and not entry.get("has_system_events"):
                    entry["text"] = remaining_offline_text
                    entry["is_offline_summary"] = True
                elif remaining_offline_text and entry.get("is_offline_summary") and not kept_live:
                    entry["text"] = remaining_offline_text
            if removed_any_live and not kept_live and not (entry.get("has_offline_summary") and remaining_offline_count > 0):
                if entry.get("has_system_events"):
                    entry["text"] = "System notice active"

        if not isinstance(cur, dict) or cur.get("acked"):
            return self.acknowledge_latest()

        active_live = list(cur.get("live_event_ids") or ())
        active_summary = bool(cur.get("has_offline_summary")) and remaining_offline_count > 0
        active_sys = bool(cur.get("has_system_events"))

        if not active_live and not active_summary and not active_sys:
            return self.acknowledge_latest()

        rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        prio_map = cur.get("live_event_prios") if isinstance(cur.get("live_event_prios"), dict) else {}
        cand_prios = [prio_map.get(eid, "MEDIUM") for eid in active_live]
        if active_summary:
            cand_prios.append(cur.get("offline_summary_prio") or "MEDIUM")
        if active_sys:
            cand_prios.append(cur.get("system_event_prio") or "MEDIUM")
        new_prio = max(cand_prios, key=lambda p: rank.get(p, 1)) if cand_prios else "LOW"
        cur["priority"] = new_prio
        if cur.get("popup_priority") != "CUSTOM" or new_prio == "HIGH":
            cur["popup_priority"] = new_prio
        elif not active_live:
            cur["popup_priority"] = new_prio
        if removed_any_live and active_live == [] and active_summary and remaining_offline_text:
            self.b.popup_close()
            cur["text"] = remaining_offline_text
        sys_cnt = int(cur.get("system_event_count", 1 if active_sys else 0)) if active_sys else 0
        cur["count"] = len(active_live) + (1 if active_summary else 0) + sys_cnt
        if new_prio != "HIGH":
            if self._esc_h is not None:
                self.t.cancel(self._esc_h)
                self._esc_h = None
            if isinstance(pending, dict) and pending is not cur:
                pending["acked"] = True
            self._pending_high = None
            self._stop_beep()
        self._notify_listeners()
        return True

    def acknowledge_latest(self) -> bool:
        tp = self._test_preview
        if isinstance(tp, dict) and not tp.get("acked"):
            tp["acked"] = True
            self._test_preview = None
            has_real = (
                (isinstance(self._latest, dict) and not self._latest.get("acked"))
                or (isinstance(self._pending_high, dict) and not self._pending_high.get("acked"))
            )
            self.b.popup_close()
            if not has_real:
                self._stop_sound()
            else:
                if tp.get("started_beep"):
                    self._stop_beep()
                if self._end_h is not None:
                    self.t.cancel(self._end_h)
                    self._end_h = None
            self._notify_listeners()
            return True
        cur = self._latest
        pending = self._pending_high
        if (not cur or cur.get("acked")) and (not pending or pending.get("acked")):
            return False
        acked_ids: list[str] = []
        if cur and not cur.get("acked"):
            cur["acked"] = True
            if not cur.get("is_offline_summary"):
                acked_ids.extend(cur.get("live_event_ids", []))
        if pending and not pending.get("acked"):
            pending["acked"] = True
            if not pending.get("is_offline_summary"):
                acked_ids.extend(pending.get("live_event_ids", []))
        acked_ids = list(dict.fromkeys(acked_ids))
        self._pending_high = None
        self._stop_sound()
        self.b.popup_close()
        if self._esc_h is not None:
            self.t.cancel(self._esc_h)
            self._esc_h = None
        self._notify_listeners()
        self._notify_ack_listeners(acked_ids)
        return True

    def _beep_loop(self, kind: str) -> None:
        if self.muted:
            return
        self.b.beep(kind)
        self._beep_h = self.t.schedule(BEEP_EVERY_MS, lambda: self._beep_loop(kind))

    def _end_popup(self) -> None:
        self._end_h = None
        self.b.popup_close()
        tp = self._test_preview
        if isinstance(tp, dict) and not tp.get("acked"):
            tp["acked"] = True
            self._test_preview = None
            self._notify_listeners()

    def _stop_beep(self) -> None:
        for name in ("_beep_h", "_beep_stop_h"):
            h = getattr(self, name, None)
            if h is not None:
                self.t.cancel(h)
                setattr(self, name, None)

    def _stop_sound(self) -> None:
        self._stop_beep()
        if self._end_h is not None:
            self.t.cancel(self._end_h)
            self._end_h = None

    def _escalate(self, cur: dict, spec: CustomNotification) -> None:
        """Auto-repeat persistent alarms every `escalation_seconds` (2 min) until acknowledged."""
        self._esc_h = None
        if cur.get("acked"):
            return
        quiet = self.muted or in_quiet_hours(self.cfg, self.now_fn()) or not self.cfg.sound
        self._deliver_active(cur, spec, quiet, schedule_repeat=True)
