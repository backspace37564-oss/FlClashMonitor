"""The operation boundary is the worker's controller readback, never its write response."""
import queue
import threading
import time
import unittest
from dataclasses import FrozenInstanceError, asdict, replace
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import main
from monitor import Settings
from ui_kit import SwitchFeedbackView


def snapshot(selected="A", provider="one"):
    return {"G": {"type": "Selector", "all": ["A", "B"], "now": selected},
            "A": {"type": "Shadowsocks", "id": "unchanged"},
            "B": {"type": "Shadowsocks", "id": provider}}


class SwitchFeedbackTests(unittest.TestCase):
    def app(self, independent=False):
        a = main.App.__new__(main.App)
        a.independent = independent
        a.closing = a.busy = False
        a.generation, a._probe_epoch = 7, 2
        a.cancel = threading.Event()
        a.events, a.values = queue.Queue(), {}
        a._startup_regions = a.pending = a.override_cancel = None
        a.s = replace(Settings(), group="G", api="http://127.0.0.1:7123", secret="secret-canary",
                      notify=False, route_bindings={"google": "G"})
        a.data = snapshot()
        a.current = a.data["G"]["now"]
        a._quality_session = lambda: (a.s.api, a.s.secret, a._probe_epoch, None)
        a._selection_authorized = lambda: True
        a.display, a.record, a.toasts = Mock(), Mock(), Mock()
        a.route_cards = {"google": Mock()}
        a.card_grid, a.inventory = Mock(), Mock()
        a.home = NS(surface=Mock(slot="google"))
        a.home.surface.model.line.return_value = NS(group="G")
        a._detail_feedback, a._local_feedback = Mock(), Mock()
        a.observation = NS(slot="google")
        a._switch_views = main._SwitchViews(a)
        a.hero_delay_var, a.summary = Mock(), Mock()
        a.hero_delay_var.get.return_value = "—"
        a.route_results = {}
        a._set_rail_state = Mock()
        def adopt(data):
            a.data, a.current = data, data["G"]["now"]
        a.apply_node_snapshot = Mock(side_effect=adopt)
        a._focused_pool = Mock(return_value=NS(regions=()))
        a.active_page = 0
        a.update_route_cards = Mock()
        return a

    def launch(self, a, *, lost_response=False, unreadable=False):
        api = Mock()
        api.s = a.s
        def read():
            if api.switch.called and unreadable:
                raise OSError("unavailable")
            return snapshot("B" if api.switch.called else "A")
        api.proxies.side_effect = read
        if lost_response:
            api.switch.side_effect = OSError("secret-canary")
        with patch("main.Controller", return_value=api), \
                patch("main._with_source_scope", side_effect=lambda data, *_: data), \
                patch("main.start_worker", side_effect=lambda work: (work(), True)[1]):
            a.launch("manual", "B")
        op = a._probe_action
        events = list(a.events.queue)
        result = next(e for e in events if e[0] == "result")
        self.assertIs(result.job, op)
        self.assertGreaterEqual(api.proxies.call_count, 3)
        api.switch.assert_called_once_with("B")
        return op, result

    def test_success_and_lost_write_reply_have_same_five_read_only_views(self):
        for independent in (False, True):
            for lost in (False, True):
                with self.subTest(independent=independent, lost=lost):
                    a = self.app(independent)
                    op, result = self.launch(a, lost_response=lost)
                    self.assertEqual(a._switch_views.store.view(op.operation_id).phase, "switching")
                    a.last_launch_kind = "refresh"
                    a.accept(result)
                    view = a._switch_views.store.view(op.operation_id)
                    self.assertIsInstance(view, SwitchFeedbackView)
                    self.assertEqual(view.phase, "confirmed")
                    self.assertEqual(view.target.mode, a._ui_mode())
                    for widget in (a.home.surface, a.route_cards["google"], a.card_grid, a.inventory):
                        self.assertIs(widget.set_switch_feedback.call_args.args[0], view)
                    a._detail_feedback.configure.assert_called_with(text="已确认目标节点")
                    if independent:
                        a._local_feedback.configure.assert_called_with(text="已确认目标节点")
                    with self.assertRaises(FrozenInstanceError):
                        view.phase = "failed"
                    receipt = a._switch_views.receipts[op.operation_id][0]
                    for private in ("secret-canary", "http://127.0.0.1", "one-private-source"):
                        self.assertNotIn(private, repr((op, receipt, asdict(view), a.toasts.mock_calls)))
                    self.assertEqual(set(asdict(view)), {"phase", "target", "operation_id"})

    def test_later_read_resolves_unknown_without_reissuing_write(self):
        a = self.app()
        op, result = self.launch(a, unreadable=True)
        a.accept(result)
        self.assertEqual(a._switch_views.store.view(op.operation_id).phase, "pending_verify")
        a._switch_views.pending_read(snapshot("B"), 0)
        self.assertEqual(a._switch_views.store.view(op.operation_id).phase, "pending_verify")
        a._switch_views.pending_read(snapshot("B"), time.monotonic())
        self.assertEqual(a._switch_views.store.view(op.operation_id).phase, "confirmed")

    def test_stale_identity_cannot_publish_success_or_update_pin(self):
        a = self.app()
        op, event = self.launch(a)
        a.save = Mock()
        event[2]["B"]["id"] = "replaced-endpoint"
        a.accept(event)
        a.save.assert_not_called()
        a.apply_node_snapshot.assert_not_called()
        self.assertEqual(a._switch_views.store.view(op.operation_id).phase, "failed")
        self.assertNotIn("replaced-endpoint", repr(event))
        self.assertNotIn("secret-canary", repr(event))

    def test_confirmed_highlight_is_retired_by_fresh_different_exit(self):
        a = self.app()
        op, event = self.launch(a)
        a.accept(event)
        a._switch_views.reconcile(snapshot("A"))
        self.assertIsNone(a._switch_views.store.view(op.operation_id))
        a.card_grid.clear_switch_feedback.assert_called_with(op.operation_id)

    def test_old_response_cannot_retarget_or_release_new_worker(self):
        a = self.app()
        old, event = self.launch(a)
        new = a._begin_probe_action("manual", "G", "A", a._quality_session())
        a.accept(event)
        a.accept(main._JobEvent(old, "done", a.generation))
        self.assertIs(a._probe_action, new)
        self.assertTrue(a.busy)
        self.assertIsNone(a._switch_views.store.view(old.operation_id))
        self.assertEqual(a._switch_views.store.view(new.operation_id).phase, "switching")
        a.apply_node_snapshot.assert_not_called()

    def test_same_name_other_provider_and_other_session_are_isolated(self):
        a = self.app()
        op = a._begin_probe_action("manual", "G", "B", a._quality_session())
        store = a._switch_views.store
        first = store.view(op.operation_id).target
        other = snapshot("B", "one-private-source")
        self.assertNotEqual(first, a._switch_views.target("G", "B", other))
        self.assertNotEqual(first, a._switch_views.target("elsewhere", "B", a.data))
        self.assertIsNone(a._switch_views.resolve(op, other, read_at=time.monotonic(), confirmed=True))
        self.assertIsNone(store.view(op.operation_id))
        self.assertNotIn("one-private-source", repr(a.toasts.mock_calls))
        a._probe_epoch += 1
        self.assertFalse(a._action_current(op))
        self.assertNotEqual(first, a._switch_views.target("G", "B", a.data))

    def test_partial_pin_save_and_rejected_pick_are_distinct(self):
        a = self.app()
        op = a._begin_probe_action("manual", "G", "B", a._quality_session())
        view = a._switch_views.resolve(op, snapshot("B"), read_at=time.monotonic(), confirmed=True, saved=False)
        self.assertEqual(view.phase, "partial_saved")
        self.assertIsNone(a._switch_views.resolve(op, snapshot("B"), read_at=time.monotonic(), confirmed=True))
        next_op = a._begin_probe_action("manual", "G", "A", a._quality_session())
        view = a._switch_views.resolve(next_op, None, read_at=time.monotonic(), failed=True)
        self.assertEqual(view.phase, "failed")
        self.assertFalse(a._switch_views.store.clear(op.operation_id))

    def test_replaced_independent_job_cannot_finish_current_connection(self):
        from standalone.desktop import Desktop
        a = Desktop.__new__(Desktop)
        a.backend = NS(core=None, sources=NS(revision=1))
        first = a._new_action("start")
        a._local_action = a._new_action("stop")
        a.local_task, a.local_kind = "正在断开", "stop"
        a._handle_event(main._JobEvent(first, "independent", "start", None, "late"))
        self.assertEqual((a.local_task, a.local_kind), ("正在断开", "stop"))
