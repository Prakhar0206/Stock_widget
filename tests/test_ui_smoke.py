"""Drives the real Tk widgets (needs a display: run under xvfb-run on Linux, or on Windows).
The Win32 layer is replaced by a fake that records what the UI asks of it."""
import json
import os
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal as Dc

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DISPLAY") and os.name != "nt", reason="needs a display (xvfb-run)")

from app_core import AppController
from config import Config
from market_clock import IST
from models import Alert
from notifier import Notifier, NullBackends
from providers.mock import MockProvider
from store import Store
from test_config_store import EXAMPLE, write
from conftest import tick
from ui.common import TkTimers
from ui.editor import AddStockDialog, AlertDialog, AlertEditorPanel, ChoiceDialog, StockEditor
from ui.widget import EditPanel, WidgetView

T0 = datetime(2026, 10, 14, 15, 0, tzinfo=timezone.utc)


class FakeLayer:
    def __init__(self):
        self.fits, self.interactive_calls = [], []

    def fit(self, w, h): self.fits.append((w, h))
    def set_interactive(self, on): self.interactive_calls.append(on)


@pytest.fixture
def app(tmp_path):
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
    st = Store(tmp_path)
    write(st.watchlist_path, EXAMPLE)
    notifier = Notifier(Config(), NullBackends(), TkTimers(root), lambda: T0)
    mp = MockProvider({"MSFT": [410]})
    ctrl = AppController(Config(), st, mp, notifier, now_fn=lambda: T0)
    ctrl.on_ticks([tick("207.50", "AAPL", T0, 200), tick("201.90", "TTWO", T0, 206)], T0)
    layer = FakeLayer()
    quits = []
    view = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0, request_quit=lambda: quits.append(1))
    view.render()
    yield root, ctrl, view, layer, st, quits
    try:
        root.destroy()
    except tk.TclError:
        pass


def texts(canvas):
    return [canvas.itemcget(i, "text") for i in canvas.find_all() if canvas.type(i) == "text"]


def test_normal_view_draws_header_rows_and_fits(app):
    root, ctrl, view, layer, st, quits = app
    t = texts(view.canvas)
    assert view.canvas.find_withtag("status_sun_moon")
    assert any("IST" in s for s in t)
    assert "AAPL" in t and "TTWO" in t and any("207.50" in s for s in t)
    assert layer.fits and layer.fits[-1][0] == 680 and layer.fits[-1][1] > 60


def test_flash_highlights_row_then_clears(app):
    root, ctrl, view, layer, st, quits = app
    view.flash("AAPL", 80)
    assert "AAPL" in view.flashing()
    assert len(view.canvas.find_withtag("alert_flash_card")) == 1
    root.update(); root.after(200, root.quit); root.mainloop()
    assert "AAPL" not in view.flashing()


def test_edit_mode_enter_exit_esc_and_idle(app):
    root, ctrl, view, layer, st, quits = app
    view.enter_edit()
    assert view.editing and layer.interactive_calls == [True]
    root.update()
    ev = tk.Event(); ev.widget = root
    view._escape(ev)
    assert not view.editing and layer.interactive_calls == [True, False]
    view.enter_edit()
    import ui.widget as w
    view._last_activity -= w.IDLE_EDIT_S + 1
    root.after(1300, root.quit); root.mainloop()
    assert not view.editing                                   # idle timeout left edit mode
    view.toggle_edit(); assert view.editing
    view.panel.winfo_children()[0].winfo_children()[-1].invoke()        # "Exit edit mode"
    assert not view.editing


def test_quit_button_calls_request_quit(app):
    root, ctrl, view, layer, st, quits = app
    view.enter_edit()
    top = view.panel.winfo_children()[0]
    quit_btn = [b for b in top.winfo_children() if b.cget("text") == "Quit"][0]
    quit_btn.invoke()
    assert quits == [1]


def open_editor(view, sym):
    view.enter_edit()
    view.panel.toggle(sym)
    view.root.update()
    return view.panel.editor


def test_expanded_section_shows_trade_summary_and_live_line(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "AAPL")
    assert "Current price" in ed.lbl_live.cget("text") and "207.50" in ed.lbl_live.cget("text")
    assert Dc(ed.v_buy.get()) == Dc("200.00")
    assert Dc(ed.v_shares.get()) == Dc("10")
    assert ed.lbl_info.cget("text")


def test_editing_trade_fields_updates_summary_and_saves(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "AAPL")
    ed.v_buy.set("201.00")
    ed.v_fees.set("4.00")
    ed._save()
    assert ctrl.stock("AAPL").trade.buy_price == Dc("201.00")
    assert ctrl.stock("AAPL").trade.fees == Dc("4.00")
    data = json.loads(st.watchlist_path.read_text())
    assert data["symbols"][0]["trade"]["buy_price"] == 201.0


def test_bad_trade_numbers_blocked(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "AAPL")
    ed.v_shares.set("0")
    ed._save()
    assert ed.err.cget("text")
    ed.v_shares.set("abc")
    ed._save()
    assert ed.err.cget("text")
    assert ctrl.stock("AAPL").trade.shares == 10


def test_category_change_keeps_trade_numbers(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "AAPL")
    ed.v_cat.set("BUY")
    ed._save()
    s = ctrl.stock("AAPL")
    assert s.category == "BUY" and s.trade.shares == 10 and s.trade.buy_price == Dc("200.00")
    ed2 = view.panel.editor
    ed2.v_cat.set("WATCH")
    ed2._save()
    assert ctrl.stock("AAPL").category == "WATCH" and ctrl.stock("AAPL").trade.shares == 10


def test_alert_dialog_create_persists_immediately_even_when_closing_edit_mode(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "AAPL")
    ed._open_alert(None)
    d = ed._alert_dlg
    assert isinstance(d, AlertEditorPanel) and d.winfo_exists()
    d.v_op.set("Greater Than")
    d._on_op_changed()
    d.v_val.set("220.00")
    d._on_value_edited()
    d.v_prio.set("HIGH (Popup + 2m repeat alarm)")
    d.v_label.set("SELL")
    d._save()
    root.update()
    # Alert must already be persisted in controller & watchlist.json WITHOUT clicking StockEditor._save()
    assert any(a.value == Dc("220.00") for a in ctrl.stock("AAPL").alerts)
    disk_alerts = json.loads(st.watchlist_path.read_text())["symbols"][0]["alerts"]
    assert any(a["value"] == 220.0 for a in disk_alerts)

    # Exit edit mode without clicking StockEditor.Save -> alert must still survive!
    view.exit_edit()
    assert any(a.value == Dc("220.00") for a in ctrl.stock("AAPL").alerts)
    disk_alerts_after = json.loads(st.watchlist_path.read_text())["symbols"][0]["alerts"]
    assert any(a["value"] == 220.0 for a in disk_alerts_after)


def test_alert_dialog_subviews_pct_preview_and_watch_fallback(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "AAPL")
    got = []
    d = AlertDialog(root, ctrl, "AAPL", None, lambda sym, a, c: got.append((sym, a, c)))
    d.v_cmode.set("Percent (%)")
    d._on_cmode_changed()
    d.v_val.set("4")
    d._on_value_edited()
    root.update()
    assert "208" in d.lbl_preview.cget("text") or "207" in d.lbl_preview.cget("text")

    # Show more operators toggle
    d._toggle_more_ops()
    assert d._show_more is True

    # < Edit message sub-view + placeholder insertion
    d._open_msg_subview()
    d.v_name.set("Breakout")
    d._insert_placeholder("{{ticker}}")
    d._apply_msg_subview()

    # < Notifications custom sub-view
    d.v_prio.set("CUSTOM...")
    d._open_notif_subview()
    d.v_notif_popup.set(False)
    d.v_notif_toast.set(True)
    d.v_notif_tone.set("bell")
    d._apply_notif_subview()

    # Invalid extreme % blocked
    d.v_val.set("900")
    d._save()
    assert d.err.cget("text") and not got

    d.v_val.set("4")
    d._save()
    root.update()
    assert got and got[0][1].condition_mode == "pct" and got[0][1].priority == "CUSTOM"
    assert got[0][1].custom_notification is not None and got[0][1].custom_notification.popup is False

    # WATCH stock without Buy/Sell price still supports Percent (%) cleanly via Previous Close fallback
    ed.v_cat.set("WATCH")
    ed.v_buy.set("")
    ed.v_shares.set("")
    ed._save()
    d2 = AlertDialog(root, ctrl, "AAPL", None, lambda sym, a, c: got.append((sym, a, c)))
    d2.v_cmode.set("Percent (%)")
    d2._on_cmode_changed()
    d2.v_val.set("5")
    d2._on_value_edited()
    root.update()
    assert "210" in d2.lbl_preview.cget("text") or "close" in d2.lbl_preview.cget("text").lower()
    d2._save()
    root.update()
    assert len(got) == 2


def test_add_stock_dialog_flow(app):
    root, ctrl, view, layer, st, quits = app
    view.enter_edit()
    added = []
    d = AddStockDialog(root, ctrl, added.append)
    d.v_sym.set("msft")
    d._check()
    root.update()
    assert d.btn_add.cget("state") == "normal" and "410.00" in d.lbl_status.cget("text")
    d.v_cat.set("HOLD")
    d.v_nick.set("Microsoft")
    d.v_shares.set("2")
    d.v_buy.set("400")
    d._add()
    root.update()
    assert added == ["MSFT"] and ctrl.symbols() == ["AAPL", "TTWO", "MSFT"]
    assert json.loads(st.watchlist_path.read_text())["symbols"][2]["trade"]["shares"] == 2


def test_add_stock_rejects_zero_price_and_duplicates_and_allows_optional_trade(app):
    root, ctrl, view, layer, st, quits = app
    view.enter_edit()
    d = AddStockDialog(root, ctrl, lambda s: None)
    d.v_sym.set("nope")
    d._check()
    root.update()
    assert d.btn_add.cget("state") == "disabled" and "No price data" in d.lbl_status.cget("text")
    d.v_sym.set("AAPL")
    d._check()
    assert "already" in d.lbl_status.cget("text")
    # Blank trade fields are now valid on SELL/HOLD/BUY
    d.v_sym.set("MSFT")
    d._check()
    d.v_cat.set("SELL")
    d.v_sym.set("MSFTX")
    d._invalidate()
    assert d.btn_add.cget("state") == "disabled"
    d.v_sym.set("MSFT")
    d._check()
    d.v_cat.set("SELL")
    d._add()
    root.update()
    assert "MSFT" in ctrl.symbols()


def test_remove_stock_with_confirmation(app, monkeypatch):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "TTWO")
    from tkinter import messagebox
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    ed._remove()
    assert ctrl.symbols() == ["AAPL", "TTWO"]
    seen = []
    monkeypatch.setattr(messagebox, "askyesno", lambda title, msg, **k: seen.append(msg) or True)
    ed._remove()
    root.update()
    assert ctrl.symbols() == ["AAPL"] and seen
    assert "TTWO" not in ctrl.engine.state["symbols"]


def test_edit_panel_resizes_window_within_screen(app):
    root, ctrl, view, layer, st, quits = app
    view.enter_edit()
    root.update()
    view.panel._resize()
    w, h = layer.fits[-1]
    assert h <= root.winfo_screenheight() and w >= 660


def test_add_dialog_refuses_when_the_watchlist_is_full(app, monkeypatch):
    root, ctrl, view, layer, st, quits = app
    from dataclasses import replace
    from tkinter import messagebox
    import ui.editor as ed_mod
    ctrl.cfg = replace(ctrl.cfg, max_symbols=2)
    seen = []
    monkeypatch.setattr(messagebox, "showerror", lambda title, msg, **k: seen.append((title, msg)))
    view.enter_edit()
    d = AddStockDialog(root, ctrl, lambda s: None)
    assert d._closed and not d.winfo_exists()
    assert seen and seen[0][0] == "Watchlist full"
    assert "max_symbols = 2" in seen[0][1] and "48 calls per minute" in seen[0][1] and "config.json" in seen[0][1]
    assert ed_mod.watchlist_full_message(30, 30).startswith("The watchlist already has 30 stocks")


def test_hold_stock_alert_dialog_defaults_label_to_hold_and_saves(app):
    root, ctrl, view, layer, st, quits = app
    ed = open_editor(view, "TTWO")
    ed.v_cat.set("HOLD")
    ed._save()
    root.update()
    ed = view.panel.editor
    ed._open_alert(None)
    d = ed._alert_dlg
    assert d.v_label.get() == "HOLD"
    d.v_op.set("Greater Than")
    d._on_op_changed()
    d.v_val.set("215.00")
    d._on_value_edited()
    d._save()
    root.update()
    assert not d.winfo_exists()
    assert any(a.label == "HOLD" and a.value == Dc("215.00") for a in ctrl.stock("TTWO").alerts)
    disk_alerts = json.loads(st.watchlist_path.read_text())["symbols"][1]["alerts"]
    assert any(a["label"] == "HOLD" and a["value"] == 215.0 for a in disk_alerts)


def test_heartbeat_pulse_animation_runs_smoothly(app):
    root, ctrl, view, layer, st, quits = app
    # Canvas should have both core and ring items
    assert view._hb_core_id is not None
    assert view._hb_ring_id is not None
    # Trigger pulse animation
    view.pulse_heartbeat()
    assert view._pulse_job is not None
    # Step through animation frames
    for _ in range(12):
        root.after(40)
        root.update()
    # At completion of sequence, pulse job clears cleanly
    assert view._pulse_job is None


def test_privacy_hide_and_show_keeps_background_alerts_running(app):
    root, ctrl, view, layer, st, quits = app

    # Spy on set_hidden calls on layer and record alerts in memory/log while hidden
    layer_hidden_calls = []
    layer.set_hidden = lambda on: layer_hidden_calls.append(on)
    fired = []
    orig_notify = ctrl.notifier.notify
    ctrl.notifier.notify = lambda note, now=None: (fired.append(note), orig_notify(note))

    # Add a Greater Than alert that triggers above 210
    a = Alert(id="priv-1", operator="greater_than", value=Dc("210.00"), label="SELL", priority="HIGH")
    ctrl.save_alert("AAPL", a, choice="wait_cross")

    # Toggle hidden via EditPanel "Hide" button (exits edit mode cleanly with zero desktop flash)
    view.enter_edit()
    assert view.editing is True
    calls_before_hide = len(layer.interactive_calls)
    top = view.panel.winfo_children()[0]
    hide_btn = [b for b in top.winfo_children() if b.cget("text") == "Hide"][0]
    assert top.winfo_children()[-1].cget("text") == "Exit edit mode"
    hide_btn.invoke()
    assert view.hidden is True
    assert view.editing is False
    assert len(layer.interactive_calls) == calls_before_hide
    assert layer_hidden_calls == [True]

    # While hidden: background ticks and alerts continue firing; refresh() stays a no-op
    before_items = list(view.canvas.find_all())
    ctrl.on_ticks([tick("215.00", "AAPL", T0, 200)], T0)
    view.refresh()
    assert view.hidden is True
    assert len(fired) == 1 and fired[0].events[0].symbol == "AAPL"
    assert list(view.canvas.find_all()) == before_items

    # Toggle back to visible: renders latest price & restores layer
    view.toggle_hidden()
    assert view.hidden is False
    assert layer_hidden_calls == [True, False]
    assert any("215.00" in s for s in texts(view.canvas))

    # Entering edit mode while hidden automatically unhides first
    view.set_hidden(True)
    assert view.hidden is True
    view.enter_edit()
    assert view.hidden is False
    assert view.editing is True
    assert layer_hidden_calls == [True, False, True, False]
    view.exit_edit()


def test_peek_while_hidden_refreshes_prices_and_hides_again_on_release(app):
    root, ctrl, view, layer, st, quits = app
    layer.peeking = False
    layer.set_hidden = lambda on: None

    # Open Mini Tracker first, then hide everything
    view.toggle_mini()
    assert view.mini_open is True
    view.set_hidden(True)
    assert view.hidden is True
    assert view.mini.state() == "withdrawn"

    # Tick arrives while hidden -> canvas is stale until peek starts
    ctrl.on_ticks([tick("222.50", "AAPL", T0, 200)], T0)
    view.refresh()
    assert not any("222.50" in s for s in texts(view.canvas))

    # Hold Alt+W -> renders fresh 222.50, live ticks update to 224.00, while hidden stays True and Mini Tracker stays withdrawn
    layer.peeking = True
    layer.on_peek_change(True)
    assert any("222.50" in s for s in texts(view.canvas))
    assert view.hidden is True
    assert view.mini.state() == "withdrawn"

    ctrl.on_ticks([tick("224.00", "AAPL", T0, 200)], T0)
    view.refresh()
    assert any("224.00" in s for s in texts(view.canvas))
    assert view.mini.state() == "withdrawn"

    # Release Alt+W -> clears tooltip/pulse, stays hidden
    view.show_tooltip("status_clocks")
    layer.peeking = False
    layer.on_peek_change(False)
    assert view.hidden is True
    assert view._active_tooltip_tag is None
    assert view._pulse_job is None

    ctrl.on_ticks([tick("226.00", "AAPL", T0, 200)], T0)
    view.refresh()
    assert not any("226.00" in s for s in texts(view.canvas))


def test_h12_alert_dialog_choice_cancel_never_saves_after_price_move(app):
    from datetime import timedelta
    from conftest import al

    root, ctrl, _view, _layer, _st, _quits = app
    ctrl.on_ticks([tick("215.00", "AAPL", T0, 200)], T0)
    saved = []
    dlg = AlertDialog(root, ctrl, "AAPL", None, lambda sym, al_obj, ch: saved.append((sym, al_obj.id, ch)))
    cand = al("aapl-cond", "greater_than", "210.00", trigger="once")
    # Even if live price drops back below 210 while ChoiceDialog was open, Cancel (None) must NOT save
    ctrl.on_ticks([tick("205.00", "AAPL", T0 + timedelta(seconds=10), 200)], T0 + timedelta(seconds=10))
    dlg._on_choice("AAPL", cand, None)
    assert dlg.winfo_exists()
    assert saved == []
    dlg.destroy()


def test_h15_render_50_times_constant_tcl_commands(app):
    from app_core import ProblemIconView

    root, ctrl, view, layer, st, quits = app
    ctrl.extra_problems = [
        ProblemIconView("custom1", "⚠", "amber", "1", "Extra 1"),
        ProblemIconView("custom2", "⚠", "amber", "2", "Extra 2"),
        ProblemIconView("custom3", "⚠", "amber", "3", "Extra 3"),
        ProblemIconView("custom4", "⚠", "amber", "4", "Extra 4"),
    ]
    ctrl.notifier.muted = True
    view.render()
    baseline = len(view.canvas._tclCommands)
    for idx in range(50):
        ctrl.on_ticks([tick(f"{207.50 + idx * 0.01:.2f}", "AAPL", T0, 200)], T0)
        view.render()
    assert len(view.canvas._tclCommands) == baseline

    # Static tags still resolve live tooltips and bindings
    for tag in (
        "status_sun_moon",
        "status_heartbeat",
        "status_clocks",
        "status_problem_0",
        "status_problem_overflow",
        "status_muted",
        "status_inbox_badge",
        "status_mini_tracker",
        "status_settings_gear",
    ):
        assert view.canvas.tag_bind(tag, "<Enter>")
        assert view.canvas.tag_bind(tag, "<Leave>")
        assert tag in view.tooltips


def test_h16_inbox_inplace_tick_refresh_listeners_and_rearm_false(app):
    from datetime import timedelta

    root, ctrl, view, layer, st, quits = app
    a1 = Alert(id="a1", operator="greater_than", value=Dc("210"), trigger="once", priority="MEDIUM")
    a2 = Alert(id="a2", operator="greater_than", value=Dc("211"), trigger="once", priority="MEDIUM")
    a3 = Alert(id="a3", operator="greater_than", value=Dc("212"), trigger="once", priority="MEDIUM")
    a4 = Alert(id="a4", operator="greater_than", value=Dc("213"), trigger="once", priority="MEDIUM")
    a5 = Alert(id="a5", operator="greater_than", value=Dc("214"), trigger="once", priority="MEDIUM")
    for al_obj in (a1, a2, a3, a4, a5):
        ctrl.save_alert("AAPL", al_obj, choice="wait_cross")

    t1 = T0 + timedelta(seconds=5)
    ctrl.on_ticks([tick("215.00", "AAPL", t1, 200)], t1)
    expected_total = ctrl.unacked_summary()["total"]
    assert expected_total >= 5

    view.open_alert_inbox()
    root.update()
    dlg = view.inbox_dlg
    assert dlg is not None and len(dlg.cards) == expected_total

    # Scroll down so yview()[0] > 0
    dlg.canvas.yview_moveto(0.4)
    dlg.update_idletasks()
    y_before = dlg.canvas.yview()
    assert y_before[0] > 0.0
    ids_before = [(id(c["frame"]), id(c["price_lbl"])) for c in dlg.cards]

    # Live tick updates "Now $..." in-place without rebuilding widgets or resetting scroll
    t2 = T0 + timedelta(seconds=10)
    ctrl.on_ticks([tick("218.75", "AAPL", t2, 200)], t2)
    root.update()
    assert [(id(c["frame"]), id(c["price_lbl"])) for c in dlg.cards] == ids_before
    assert dlg.canvas.yview() == y_before
    assert all("Now $218.75" in c["price_lbl"].cget("text") for c in dlg.cards)

    # _notify_inbox_listeners() fires on save_alert, toggle_alert, delete_alert, update_stock, remove_stock
    inbox_hits = []
    ctrl.add_inbox_listener(lambda: inbox_hits.append(1))
    ctrl.save_alert("AAPL", Alert(id="a6", operator="less_than", value=Dc("190"), trigger="once"))
    ctrl.toggle_alert("AAPL", "a1", False)
    ctrl.delete_alert("AAPL", "a6")
    stk = ctrl.stock("AAPL")
    ctrl.update_stock(stk)
    assert len(inbox_hits) == 4

    # rearm_alert returning False still refreshes the card
    ctrl.toggle_alert("AAPL", "a2", True)  # re-armed behind the dialog's back -> rearm_alert returns False
    assert len(inbox_hits) == 5
    root.update()
    # Force a stale rearm invocation on a non-DONE alert
    orig_rearm = ctrl.rearm_alert
    rearm_calls = []
    ctrl.rearm_alert = lambda sym, aid: (rearm_calls.append((sym, aid)), False)[1]
    try:
        dlg._rearm("AAPL", "a2")
    finally:
        ctrl.rearm_alert = orig_rearm
    assert rearm_calls == [("AAPL", "a2")]
    # After refresh, card a2 no longer offers Re-arm because alert is already Active
    refreshed_a2 = next(c for c in dlg.cards if c["rec"]["alert_id"] == "a2")
    assert "rearm" not in refreshed_a2["buttons"]

    ctrl.remove_stock("TTWO")
    assert len(inbox_hits) == 6
    dlg.destroy()


def test_m16_edit_panel_refreshes_stock_editor_alerts_only_when_changed(app):
    from datetime import timedelta

    root, ctrl, view, layer, st, quits = app
    ctrl.save_alert(
        "AAPL",
        Alert(id="m16-1", operator="greater_than", value=Dc("215"), trigger="once", priority="MEDIUM"),
        choice="wait_cross",
    )
    ed = open_editor(view, "AAPL")
    alert_children_before = [id(w) for w in ed.f_alerts.winfo_children()]

    # Price tick that does not fire alert -> price line updates, alert rows are NOT rebuilt
    t1 = T0 + timedelta(seconds=5)
    ctrl.on_ticks([tick("210.00", "AAPL", t1, 200)], t1)
    view.panel.refresh()
    assert [id(w) for w in ed.f_alerts.winfo_children()] == alert_children_before
    assert "210.00" in ed.lbl_live.cget("text")

    # Price tick that fires alert (ARMED -> DONE) -> alert rows ARE rebuilt with [Triggered]
    t2 = T0 + timedelta(seconds=10)
    ctrl.on_ticks([tick("220.00", "AAPL", t2, 200)], t2)
    view.panel.refresh()
    assert [id(w) for w in ed.f_alerts.winfo_children()] != alert_children_before
    row_labels = [
        ch.cget("text")
        for row in ed.f_alerts.winfo_children()
        if isinstance(row, tk.Frame)
        for ch in row.winfo_children()
        if isinstance(ch, tk.Label)
    ]
    assert "Triggered" in row_labels
    view.exit_edit(force=True)


def test_m17_editor_int_bounds_show_less_subview_restore_and_open_alert_editor(app):
    root, ctrl, view, layer, st, quits = app
    ctrl.save_alert(
        "AAPL",
        Alert(id="m17-a1", operator="greater_than", value=Dc("230"), trigger="once", priority="LOW"),
        choice="wait_cross",
    )
    dlg = AlertDialog(root, ctrl, "AAPL", None, lambda *_a: None)
    try:
        # 1. Extreme exponent and fractional Window/Cooldown rejected immediately without hang/truncation
        dlg.v_op.set("Moving Up %")
        dlg._on_op_changed()
        for bad_win in ("1e99999999", "2.5", "0", "1441"):
            dlg.v_window.set(bad_win)
            dlg._save()
            assert dlg.winfo_exists() and dlg.err.cget("text")

        dlg.v_window.set("5")
        dlg.v_op.set("Greater Than")
        dlg._on_op_changed()
        dlg.v_val.set("240")
        dlg.v_trigger.set("Every time")
        dlg._refresh_layout()
        for bad_cd in ("1e99999999", "2.5", "0", "10081"):
            dlg.v_cd.set(bad_cd)
            dlg._save()
            assert dlg.winfo_exists() and dlg.err.cget("text")

        # 2. Show less resets hidden operator AND calls _on_op_changed()
        dlg._show_more = True
        dlg._rebuild_op_menu()
        dlg.v_op.set("Moving Up %")
        dlg._on_op_changed()
        assert str(dlg.m_cmode.cget("state")) == "disabled"
        dlg._toggle_more_ops()  # Show less
        assert dlg._op_key() == "crossing"
        assert str(dlg.m_cmode.cget("state")) == "normal"
        assert "Crossing" in dlg.lbl_msg_sum.cget("text")

        # 3. Sub-view Cancel / < Back restores v_name, v_prio, and v_notif_*
        dlg.v_name.set("OrigName")
        dlg._open_msg_subview()
        dlg.v_name.set("EditedTempName")
        dlg._cancel_msg_subview()
        assert dlg.v_name.get() == "OrigName"

        dlg.v_prio.set("LOW (Toast + chime)")
        dlg._on_prio_changed()
        orig_popup = dlg.v_notif_popup.get()
        orig_tone = dlg.v_notif_tone.get()
        dlg.v_prio.set("CUSTOM...")
        dlg._on_prio_changed()
        dlg.v_notif_popup.set(not orig_popup)
        dlg.v_notif_tone.set("alarm")
        dlg._cancel_notif_subview()
        assert dlg.v_prio.get() == "LOW (Toast + chime)"
        assert dlg.v_notif_popup.get() == orig_popup
        assert dlg.v_notif_tone.get() == orig_tone
    finally:
        if dlg.winfo_exists():
            dlg.destroy()

    # 4. open_alert_editor(symbol, alert_id) opens Edit Mode + StockEditor + non-blocking AlertDialog
    view.open_alert_editor("AAPL", "m17-a1")
    root.update_idletasks()
    assert view.editing and view.panel.open_symbol == "AAPL"
    assert view.panel.editor is not None
    adlg = view.panel.editor._alert_dlg
    assert isinstance(adlg, AlertEditorPanel) and adlg.winfo_exists()
    assert adlg.existing is not None and adlg.existing.id == "m17-a1"
    view.exit_edit(force=True)


def test_m18_m19_unsaved_confirm_restart_tooltip_and_independent_inbox(app, monkeypatch):
    from tkinter import messagebox

    root, ctrl, view, layer, st, quits = app
    restarts = []
    view.request_restart = lambda: restarts.append(1)

    # M19: AlertInboxDialog is NOT in _EDIT_DIALOG_TYPES so exit_edit() keeps independent Inbox alive
    view.open_alert_inbox()
    root.update()
    assert view.inbox_dlg is not None and view.inbox_dlg.winfo_exists()
    view.enter_edit()
    view.exit_edit()
    assert view.inbox_dlg is not None and view.inbox_dlg.winfo_exists()
    view.inbox_dlg.destroy()
    view.inbox_dlg = None

    # M18: btn_restart floating tooltip does not overwrite lbl_head
    ed = open_editor(view, "AAPL")
    orig_head = view.panel.lbl_head.cget("text")
    view.panel._show_restart_tip()
    root.update_idletasks()
    assert view.panel.lbl_head.cget("text") == orig_head
    assert view.panel._restart_tip_win is not None and view.panel._restart_tip_lbl.cget("text") == "Restart widget"
    view.panel._hide_restart_tip()

    # M18: unsaved StockEditor edits prompt before discarding on Exit edit mode, <Escape>, and btn_restart
    ed.v_nick.set("Unsaved Apple")
    assert view._has_unsaved_editor_changes() is True

    prompts = []
    monkeypatch.setattr(messagebox, "askyesno", lambda title, msg, **kw: (prompts.append((title, msg)), False)[1])
    view.exit_edit()
    assert view.editing is True and ed.v_nick.get() == "Unsaved Apple"
    ev = tk.Event()
    ev.widget = root
    view._escape(ev)
    assert view.editing is True
    view.panel.btn_restart.invoke()
    assert restarts == []
    assert len(prompts) == 3

    monkeypatch.setattr(messagebox, "askyesno", lambda title, msg, **kw: (prompts.append((title, msg)), True)[1])
    view.panel.btn_restart.invoke()
    assert restarts == [1]
    view.exit_edit()
    assert view.editing is False

    # force=True never prompts
    ed2 = open_editor(view, "AAPL")
    ed2.v_nick.set("Unsaved Again")
    calls_before = len(prompts)
    view.exit_edit(force=True)
    assert view.editing is False and len(prompts) == calls_before


def test_m20_refresh_skips_redundant_redraw_preserves_pulse_and_caps_height_and_nick(app, monkeypatch):
    from datetime import timedelta
    from models import StockConfig

    root, ctrl, view, layer, st, quits = app
    view.render()
    orig_delete = view.canvas.delete
    deletes = []
    monkeypatch.setattr(view.canvas, "delete", lambda *a: (deletes.append(a), orig_delete(*a))[1])

    # Unchanged refresh(force=False) skips full c.delete("all")
    view.refresh(force=False)
    assert deletes == []

    # Active sonar pulse is NOT interrupted by refresh(force=False) even if clock ticks
    view.pulse_heartbeat()
    assert view._pulse_job is not None
    t_next = T0 + timedelta(minutes=1)
    view.now_fn = lambda: t_next
    view.refresh(force=False)
    assert deletes == []
    assert view._pulse_job is not None
    # Wait for pulse to finish cleanly
    for _ in range(12):
        root.after(40)
        root.update()
    assert view._pulse_job is None

    # Minute rollover with identical rows updates clock text in-place without c.delete("all")
    t_next2 = T0 + timedelta(minutes=2)
    view.now_fn = lambda: t_next2
    view.refresh(force=False)
    assert deletes == []
    assert any("09:32 ET" in txt or "15:02" in txt or "20:32 IST" in txt for txt in texts(view.canvas))

    # Long nicknames are ellipsized cleanly in the Bento card and capped in right-click popover
    stk = ctrl.stock("AAPL")
    stk.nickname = "VeryLongAppleCorporationNicknameThatWouldOverflow"
    ctrl.update_stock(stk)
    view.render()
    rendered_texts = texts(view.canvas)
    assert not any(t == stk.nickname for t in rendered_texts)
    rx1, ry1, rx2, ry2, sym = view._row_hitboxes[0]
    assert sym == "AAPL"
    view._on_canvas_right_click(type("E", (), {"x": (rx1 + rx2) / 2, "y": (ry1 + ry2) / 2, "x_root": 100, "y_root": 100})())
    pop_title = view._row_popover._lbl_title.cget("text")
    assert pop_title.startswith("AAPL · ") and pop_title.endswith("…") and len(pop_title) <= 35
    view._hide_row_popover()

    # Main-widget height is capped to target monitor work area height
    for i in range(15):
        ctrl.add_stock(StockConfig(f"S{i:02d}", "WATCH", f"Stock {i}"))
    layer.work_area_size = lambda: (800, 220)
    w, h = view.render()
    assert h <= 220
    more_items = [
        item for item in view.canvas.find_all()
        if view.canvas.type(item) == "text" and "more" in view.canvas.itemcget(item, "text")
    ]
    assert more_items and view.canvas.itemcget(more_items[0], "anchor") == "nw"


def test_l11_create_alert_uses_unsaved_stock_editor_draft(app):
    root, ctrl, view, layer, st, quits = app
    # Live price 215.00 already satisfies +4% of persisted 202.73 (= 210.84),
    # while unsaved draft Buy Price = 250.00 puts +4% at 260.00 (not met yet).
    ctrl.on_ticks([tick("215.00", "TTWO", T0, 200)], T0)
    ed = open_editor(view, "TTWO")
    # TTWO starts as BUY @ 202.73; modify unsaved Category -> HOLD and Buy Price -> 250.00
    ed.v_cat.set("HOLD")
    ed.v_buy.set("250.00")
    ed._open_alert(None)
    dlg = ed._alert_dlg
    assert dlg is not None and dlg.winfo_exists()
    assert dlg.v_label.get() == "HOLD"
    dlg.v_cmode.set("Percent (%)")
    dlg._on_cmode_changed()
    dlg.v_val.set("4")
    dlg._on_value_edited()
    root.update_idletasks()
    assert "260.00" in dlg.lbl_preview.cget("text")

    # Saving syncs the dirty stock draft before save_alert(): no ValueError crash, both stock & alert persist!
    dlg._save()
    root.update_idletasks()
    assert ed._alert_dlg is None
    assert ctrl.stock("TTWO").category == "HOLD"
    assert ctrl.stock("TTWO").trade.buy_price == Dc("250.00")
    assert any(a.condition_mode == "pct" and a.value == Dc("4") for a in ctrl.stock("TTWO").alerts)

    # Also verify AlertDialog catches ValueError cleanly if save_alert rejects at commit time
    ed._open_alert(None)
    dlg2 = ed._alert_dlg
    assert dlg2 is not None and dlg2.winfo_exists()
    orig_save = ctrl.save_alert
    ctrl.save_alert = lambda *_a: (_ for _ in ()).throw(ValueError("Already met now"))
    try:
        dlg2.v_val.set("300")
        dlg2._save()
        root.update_idletasks()
        assert dlg2.winfo_exists() == 1
        assert "Already met now" in dlg2.err.cget("text")
    finally:
        ctrl.save_alert = orig_save
    view.exit_edit(force=True)


def test_l12_startup_mini_guard_cleanup_timers_and_place_near_zero(app):
    from ui.editor import place_near_widget
    from ui.widget import EditPanel

    root, ctrl, view, layer, st, quits = app
    # 1. Startup mini timer does not flip mini OFF if user already toggled it ON within 100ms
    ctrl.set_mini_tracker_state({"enabled": True})
    v2 = WidgetView(root, ctrl, layer, {}, now_fn=lambda: T0)
    try:
        assert v2._mini_init_job is not None
        v2.toggle_mini()
        assert v2.mini_open is True
        assert v2._mini_init_job is None
        v2._safe_init_mini()
        assert v2.mini_open is True
    finally:
        if v2.mini is not None:
            v2.mini.destroy()
        v2.cleanup()

    # 2. cleanup() cancels panel._resize_job, _clock_job, and flash timers
    view.enter_edit()
    panel_ref = view.panel
    panel_ref.schedule_resize()
    assert panel_ref._resize_job is not None
    view.flash("AAPL", 500)
    assert len(view._flash_jobs) >= 1
    view.cleanup()
    assert view.panel is None
    assert panel_ref._resize_job is None
    assert len(view._flash_jobs) == 0

    # 3. place_near_widget does not treat (0, 0) anchor as unplaced
    anchor = tk.Toplevel(root)
    anchor.geometry("200x100+0+0")
    anchor.update()
    win = tk.Toplevel(root)
    win.geometry("120x60")
    try:
        place_near_widget(win, anchor)
        win.update_idletasks()
        assert win.winfo_x() < 200 and win.winfo_y() < 200
    finally:
        win.destroy()
        anchor.destroy()


def test_l14_inbox_focus_scroll_preserve_and_dynamic_wraplength(app, monkeypatch):
    from datetime import timedelta

    root, ctrl, view, layer, st, quits = app
    for i in range(6):
        ctrl.save_alert(
            "AAPL",
            Alert(id=f"l14-{i}", operator="greater_than", value=Dc(str(210 + i)), trigger="once"),
            choice="wait_cross",
        )
    t1 = T0 + timedelta(seconds=5)
    ctrl.on_ticks([tick("220.00", "AAPL", t1, 200)], t1)

    from ui.inbox import AlertInboxPanel
    focus_calls = []
    orig_focus = AlertInboxPanel.focus_force
    monkeypatch.setattr(AlertInboxPanel, "focus_force", lambda self: (focus_calls.append(1), orig_focus(self))[1])

    view.open_alert_inbox()
    root.update()
    dlg = view.inbox_dlg
    assert isinstance(dlg, AlertInboxPanel)
    assert len(focus_calls) >= 1

    # Scroll down, then ack a single card -> scroll position stays > 0
    dlg.canvas.yview_moveto(0.4)
    dlg.update_idletasks()
    assert dlg.canvas.yview()[0] > 0.0
    eid = dlg.cards[0]["event_id"]
    dlg._ack_one(eid)
    dlg.update_idletasks()
    assert dlg.canvas.yview()[0] > 0.0

    # Dynamic wraplength tracks canvas width changes (map root so Tk emits <Configure>)
    root.deiconify()
    root.geometry("420x320")
    root.update()
    wraps = [int(float(c["cond_lbl"].cget("wraplength"))) for c in dlg.cards]
    assert all(w < 420 for w in wraps)
    root.withdraw()
    dlg._close()


def test_l16_editor_no_unused_imports_and_widget_no_zone_tag():
    import ast
    from pathlib import Path

    root_dir = Path(__file__).resolve().parent.parent
    ed_src = (root_dir / "ui" / "editor.py").read_text(encoding="utf-8")
    tree = ast.parse(ed_src)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    unused = [
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
        if (alias.asname or alias.name) != "annotations" and (alias.asname or alias.name) not in names
    ]
    assert unused == []
    w_src = (root_dir / "ui" / "widget.py").read_text(encoding="utf-8")
    assert "zone_tag" not in w_src


def test_edit_panel_settings_dialog_toggles_shortcuts_and_session_alerts(app, monkeypatch):
    from tools import startup_shortcut
    from ui.settings import SettingsPanel

    root, ctrl, view, layer, st, quits = app

    ops_state = {"startup": True, "hotkey": False, "calls": []}
    monkeypatch.setattr(startup_shortcut, "is_installed", lambda: ops_state["startup"])
    monkeypatch.setattr(startup_shortcut, "create_startup_shortcut", lambda: (ops_state.__setitem__("startup", True), ops_state["calls"].append("create_startup"))[0])
    monkeypatch.setattr(startup_shortcut, "remove", lambda: (ops_state.__setitem__("startup", False), ops_state["calls"].append("remove_startup"))[0])
    monkeypatch.setattr(startup_shortcut, "is_launch_shortcut_installed", lambda: ops_state["hotkey"])
    monkeypatch.setattr(startup_shortcut, "create_launch_shortcut", lambda hotkey="Ctrl+Alt+S": (ops_state.__setitem__("hotkey", True), ops_state["calls"].append(("create_hotkey", hotkey)))[0])
    monkeypatch.setattr(startup_shortcut, "remove_launch_shortcut", lambda: (ops_state.__setitem__("hotkey", False), ops_state["calls"].append("remove_hotkey"))[0])

    view.enter_edit()
    assert view.panel.btn_settings.cget("text") == "Settings"
    assert str(view.panel.btn_settings.cget("image")) != ""
    view.panel.btn_settings.invoke()
    root.update()
    dlg = view.panel._settings_dlg
    assert isinstance(dlg, SettingsPanel) and dlg.winfo_exists()

    # Initial states: shortcuts synced from ops; session alerts disabled by default with sub-controls disabled
    assert dlg.v_startup.get() is True
    assert dlg.v_hotkey.get() is False
    assert dlg.v_sess_enabled.get() is False
    assert str(dlg.rb_rh.cget("state")) == "disabled"
    assert str(dlg.cb_chime.cget("state")) == "disabled"

    # Toggle Ctrl+Alt+S shortcut ON and Startup OFF
    dlg.cb_hotkey.invoke()
    dlg.cb_startup.invoke()
    assert ("create_hotkey", "Ctrl+Alt+S") in ops_state["calls"]
    assert "remove_startup" in ops_state["calls"]
    assert ops_state["hotkey"] is True and ops_state["startup"] is False

    # Enable Market Session Alerts -> All sessions -> chime ON, notif OFF
    dlg.cb_sess_enabled.invoke()
    assert str(dlg.rb_all.cget("state")) == "normal"
    dlg.rb_all.invoke()
    dlg.cb_notif.invoke()
    root.update()

    assert ctrl.get_session_alert_settings() == {
        "enabled": True,
        "scope": "all",
        "chime": True,
        "notification": False,
    }
    assert dlg.lbl_status.cget("text") == "Saved"

    # Close and reopen SettingsDialog -> persisted session alert choices & synced shortcut states reload
    dlg.btn_close.invoke()
    root.update()
    view.panel.btn_settings.invoke()
    root.update()
    dlg2 = view.panel._settings_dlg
    assert dlg2.v_startup.get() is False
    assert dlg2.v_hotkey.get() is True
    assert dlg2.v_sess_enabled.get() is True
    assert dlg2.v_scope.get() == "all"
    assert dlg2.v_chime.get() is True
    assert dlg2.v_notif.get() is False

    # Exiting edit mode destroys SettingsDialog cleanly without breaking Exit edit mode invariant
    view.exit_edit()
    assert not dlg2.winfo_exists()


def test_move_mode_drag_persist_reset_and_invariants(app, monkeypatch):
    root, ctrl, view, layer, st, quits = app

    # Edit mode bottom bar has Settings, Move, Reset position, Restart; top[-1] stays Exit edit mode
    view.enter_edit()
    top = view.panel.winfo_children()[0]
    assert top.winfo_children()[-1].cget("text") == "Exit edit mode"
    assert view.panel.btn_settings.cget("text") == "Settings"
    assert view.panel.btn_move.cget("text") == "Move"
    assert view.panel.btn_reset_pos.cget("text") == "Reset position"
    assert view.panel.btn_restart.cget("text") == "Restart"
    for _b in (view.panel.btn_settings, view.panel.btn_move, view.panel.btn_reset_pos, view.panel.btn_restart):
        assert str(_b.cget("image")) != ""

    # Clicking Move opens live HUD Move Mode with floating Move bar & outline
    view.panel.btn_move.invoke()
    root.update()
    assert view.moving is True and view.editing is False
    assert view._move_bar is not None and view._move_bar.winfo_exists()
    assert len(view.canvas.find_withtag("move_mode_outline")) == 1

    # Clicking header actions (inbox, mini toggle, gear) during Move Mode must not trigger them
    gear_bbox = view.canvas.bbox("status_settings_gear")
    inbox_bbox = view.canvas.bbox("status_inbox_badge")
    mini_bbox = view.canvas.bbox("status_mini_tracker")
    view._on_gear_release(type("E", (), {"x": (gear_bbox[0] + gear_bbox[2]) // 2, "y": (gear_bbox[1] + gear_bbox[3]) // 2})())
    view._on_inbox_release(type("E", (), {"x": (inbox_bbox[0] + inbox_bbox[2]) // 2, "y": (inbox_bbox[1] + inbox_bbox[3]) // 2})())
    view.on_mini_toggle_click()
    assert view.editing is False and view.inbox_dlg is None and view.mini_open is False

    # Simulate drag start -> move (with deferred refresh check) -> release & clamp/persist
    monkeypatch.setattr(root, "winfo_x", lambda: 100)
    monkeypatch.setattr(root, "winfo_y", lambda: 80)
    monkeypatch.setattr(root, "winfo_width", lambda: 420)
    monkeypatch.setattr(root, "winfo_height", lambda: 180)
    monkeypatch.setattr(view, "_tooltip_work_area", lambda _x, _y: (0, 0, 1200, 800))

    moves = []
    monkeypatch.setattr(view, "_apply_live_move", lambda x, y: moves.append((x, y)))

    view._on_move_drag_start(type("E", (), {"x_root": 150, "y_root": 100})())
    assert view._dragging is True
    # Background tick refresh while dragging must defer cleanly without redrawing mid-drag
    view.refresh(force=True)
    assert view._pending_move_refresh is True

    view._on_move_drag_move(type("E", (), {"x_root": 1150, "y_root": 850})())
    assert moves == [(1100, 830)]

    view._on_move_drag_end(type("E", (), {})())
    assert view._dragging is False and view._pending_move_refresh is False
    # Clamped into (0, 0, 1200, 800) for 420x180 HUD -> (780, 620)
    assert ctrl.get_widget_position() == (780, 620)
    assert st.load_state()["widget_position"] == {"pos_x": 780, "pos_y": 620}

    # Startup hydration loads saved coordinates onto WidgetView & layer.look
    hydrated_layer_look = {"anchor": "top-right", "margin_x": 24, "margin_y": 24}
    hydrated_layer = type("L", (), {"look": hydrated_layer_look, "fit": lambda *a: None, "set_interactive": lambda *a: None})()
    v2 = WidgetView(root, ctrl, hydrated_layer, {}, now_fn=lambda: T0)
    assert (v2.look["pos_x"], v2.look["pos_y"]) == (780, 620)
    assert (hydrated_layer_look["pos_x"], hydrated_layer_look["pos_y"]) == (780, 620)
    v2.cleanup()

    # Reset button in Move Bar clears saved position
    view._move_bar.btn_reset.invoke()
    assert ctrl.get_widget_position() is None
    assert view.look["pos_x"] is None and view.look["pos_y"] is None

    # Done button exits Move Mode, destroys Move bar, clears outline, restores desktop layer
    view._move_bar.btn_done.invoke()
    root.update()
    assert view.moving is False
    assert view._move_bar is None
    assert view.canvas.find_withtag("move_mode_outline") == ()
    assert layer.interactive_calls[-1] is False

    # Escape, toggle_edit, and set_hidden(True) also exit Move Mode cleanly
    view.enter_move_mode(); assert view.moving
    view._escape(type("E", (), {"widget": root})())
    assert view.moving is False and view._move_bar is None

    view.enter_move_mode(); assert view.moving
    view.toggle_edit()
    assert view.moving is False and view._move_bar is None

    view.enter_move_mode(); assert view.moving
    view.set_hidden(True)
    assert view.moving is False and view._move_bar is None and view.hidden is True


def test_move_mode_tooltip_leave_button_bindtags_and_bar_side_lock(app, monkeypatch):
    root, ctrl, view, layer, st, quits = app

    view.enter_move_mode()
    root.update()
    assert view.moving is True
    assert view._move_bar is not None and view._move_bar.winfo_exists()

    # Bug #1: hide_tooltip() on <Leave> during Move Mode must never destroy _move_bar
    view.hide_tooltip("status_clocks")
    view.hide_tooltip()
    assert view._move_bar is not None and view._move_bar.winfo_exists()

    # Bug #2: Toplevel bar must not carry <ButtonPress-1> drag bindings that fire on child buttons
    assert view._move_bar.bind("<ButtonPress-1>") == ""
    assert view._on_move_drag_start(
        type("E", (), {"widget": view._move_bar.btn_reset, "x_root": 10, "y_root": 10})()
    ) is None
    assert view._dragging is False

    # Polish #3: Move bar keeps its docked side while actively dragging, then flips cleanly after release
    monkeypatch.setattr(view, "_tooltip_work_area", lambda _x, _y: (0, 0, 1200, 800))
    monkeypatch.setattr(root, "winfo_width", lambda: 420)
    monkeypatch.setattr(root, "winfo_height", lambda: 180)
    view._position_move_bar(700, 20)
    assert view._move_bar_side == "below"

    view._dragging = True
    view._position_move_bar(700, 120)
    assert view._move_bar_side == "below"

    view._dragging = False
    view._position_move_bar(700, 120)
    assert view._move_bar_side == "above"

    view.exit_move_mode()
    assert view._move_bar is None and view._move_bar_side is None


def test_settings_dialog_displays_adaptive_poll_cadence(app, monkeypatch):
    from dataclasses import replace
    from ui.settings import SettingsDialog

    root, ctrl, view, layer, st, quits = app
    keys = [{"num": i + 1, "label": f"key #{i + 1}", "state": "ok", "retry_in_s": 0.0, "calls": 10} for i in range(4)]
    monkeypatch.setattr(ctrl.provider, "pool_status", lambda: keys, raising=False)
    monkeypatch.setattr(ctrl, "managed_api_keys_info", lambda: keys)
    monkeypatch.setattr(ctrl.provider, "usable_key_count", lambda: 4, raising=False)
    monkeypatch.setattr(ctrl.provider, "key_source", "environment", raising=False)
    monkeypatch.setattr(ctrl.provider, "name", "finnhub", raising=False)

    ctrl.cfg = replace(ctrl.cfg, adaptive_polling=True, poll_seconds=15, num_keys=4)
    d_adapt = SettingsDialog(root, ctrl, initial_tab="feed")
    root.update()
    assert "Adaptive (~" in d_adapt.lbl_cadence.cget("text")
    assert "12s PH/AH for 2 stocks" in d_adapt.lbl_cadence.cget("text")
    d_adapt.destroy()

    ctrl.cfg = replace(ctrl.cfg, adaptive_polling=False, poll_seconds=15, num_keys=4)
    d_fixed = SettingsDialog(root, ctrl, initial_tab="feed")
    root.update()
    assert d_fixed.lbl_cadence.cget("text") == "Poll cadence: Fixed (15s)"
    d_fixed.destroy()


def test_settings_ws_toggle_heartbeat_throttle_and_hybrid_cadence_label(app, monkeypatch):
    from dataclasses import replace
    from ui.settings import SettingsDialog

    root, ctrl, view, layer, st, quits = app

    # Settings dialog exposes Live 1-second WebSocket streaming toggle and persists choice
    view.enter_edit()
    dlg = SettingsDialog(root, ctrl)
    root.update()
    assert dlg.v_ws.get() is True
    dlg.cb_ws.invoke()
    root.update()
    assert ctrl.get_ws_streaming_enabled() is False
    assert dlg.lbl_status.cget("text") == "Saved"
    dlg.destroy()

    dlg2 = SettingsDialog(root, ctrl)
    root.update()
    assert dlg2.v_ws.get() is False
    dlg2.destroy()
    view.exit_edit()

    # Heartbeat sonar pulse throttles rapid 1s automatic calls but manual pulse_heartbeat() always fires
    t_now = [100.0]
    import ui.widget as w_mod
    monkeypatch.setattr(w_mod.time, "monotonic", lambda: t_now[0])
    view.render()
    view._last_pulse_mono = 0.0
    view._trigger_heartbeat_pulse()
    assert view._last_pulse_mono == 100.0
    t_now[0] = 101.0
    view._trigger_heartbeat_pulse()
    assert view._last_pulse_mono == 100.0  # suppressed within 4s window
    t_now[0] = 104.5
    view._trigger_heartbeat_pulse()
    assert view._last_pulse_mono == 104.5  # allowed after >=4s
    t_now[0] = 105.0
    view.pulse_heartbeat()
    assert view._last_pulse_mono == 105.0  # forced manual pulse always runs

    # SettingsDialog displays Live ~1s WebSocket label when ws_streaming_live is True
    one_key = [{"num": 1, "label": "key #1", "state": "ok", "retry_in_s": 0.0, "calls": 5}]
    monkeypatch.setattr(ctrl.provider, "pool_status", lambda: one_key, raising=False)
    monkeypatch.setattr(ctrl, "managed_api_keys_info", lambda: one_key)
    monkeypatch.setattr(ctrl.provider, "usable_key_count", lambda: 1, raising=False)
    monkeypatch.setattr(ctrl.provider, "key_source", "environment", raising=False)
    monkeypatch.setattr(ctrl.provider, "name", "finnhub", raising=False)
    ctrl.cfg = replace(ctrl.cfg, adaptive_polling=True, poll_seconds=15, num_keys=1)
    ctrl.ws_stream = type("WS", (), {"status": lambda self: {
        "available": True, "enabled": True, "connected": True,
        "streaming_live": True, "subscribed": 2, "active_key_num": 1,
    }})()
    d_ws = SettingsDialog(root, ctrl, initial_tab="feed")
    root.update()
    assert "Live ~1s WebSocket (RH)" in d_ws.lbl_cadence.cget("text")
    d_ws.destroy()
