"""Regression tests for queued UI replies that straddle controller or profile changes."""
import queue
import threading
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import main
import source_priority as priority
from classic_multisub import HydrationResult
from flclash_setup import _SelectionOrigin
from monitor import Settings
from resident_priority import ClassicScope, endpoint


class Handoff(unittest.TestCase):
    def setUp(self):
        app = self.app = main.App.__new__(main.App)
        app.s = Settings(api="http://127.0.0.1:19190", secret="test")
        app._probe_epoch, app._subscription_identity = 0, 7
        app.runtime_loading = app.config_read_failed = app.runtime_busy = app.closing = False
        app.connection_stale = app.busy = False
        app.override_cancel, app.quality_signature = None, "layout"
        app.generation, app.runtime_revision, app.active_page = 1, 2, 5
        app.domestic_retry_until = app.domestic_next_due = 0
        app.domestic_health = {"new": {"ok": True}}
        app.runtime, app.route_conflicts = {"mode": "rule"}, {}
        app.events = queue.Queue()
        app.protection = NS(checking=True, render=Mock(), unconfirmed=False)
        for name in ("display", "update_route_cards", "apply_runtime", "_unconfirmed_runtime",
                     "_observe_evidence", "active_other_target", "update_live_route_conflicts",
                     "_refresh_mode_desc"):
            setattr(app, name, Mock())
        self.jobs = []
        self.enterContext(patch.object(main, "start_worker", side_effect=self.queue))
        self.api = self.enterContext(patch.object(main, "Controller")).return_value
        self.api.configs.return_value = dict(mode="rule", tun={"enable": True})
        self.api.rules.return_value = []
        self.enterContext(patch("main.read_strict_route", return_value=None))
        self.enterContext(patch("main.read_windows_proxy_state", return_value={}))

    def queue(self, worker):
        self.jobs.append(worker)
        return True

    def test_stale_runtime_failure_and_duplicate_success_preserve_new_refresh(self):
        app = self.app
        app.refresh_runtime()
        self.api.configs.side_effect = OSError("offline")
        self.jobs.pop()()
        old = app.events.get_nowait()
        app._new_probe_session()
        app._subscription_identity += 1
        self.api.configs.side_effect = None
        app.refresh_runtime()
        app._handle_event(old)
        self.assertTrue(app.runtime_loading)
        self.assertTrue(app.protection.checking)
        app._unconfirmed_runtime.assert_not_called()
        self.jobs.pop()()
        current = app.events.get_nowait()
        app._handle_event(current)
        self.assertFalse(app.runtime_loading or app.protection.checking)
        app.apply_runtime.assert_called_once()
        app.refresh_runtime()
        app._handle_event(current)
        self.assertTrue(app.runtime_loading)
        app.apply_runtime.assert_called_once()

    def test_independent_pool_revision_change_rejects_stale_tun(self):
        app = self.app
        app.independent = True
        app.backend = NS(core=NS(pools=NS(revision=3)), engine_root="test")
        app.refresh_runtime()
        self.jobs.pop()()
        app.backend.core.pools.revision += 1
        app._handle_event(app.events.get_nowait())
        self.assertEqual(app.runtime_next_due, 0)
        app.apply_runtime.assert_not_called()
        self.assertFalse(app.runtime_loading)

    def test_old_domestic_measurement_or_rate_limit_does_not_replace_new_connection(self):
        app = self.app
        stale = app._quality_session()
        app._new_probe_session()
        app.accept(("domestic_result", app.generation, {"old": {"ok": False}}, "", False, stale))
        app.accept(("domestic_error", app.generation, 120, stale))
        self.assertEqual(app.domestic_health, {"new": {"ok": True}})
        self.assertEqual(app.domestic_retry_until, 0)
        app.update_route_cards.assert_not_called()
        app.accept(("domestic_result", app.generation, {"same": {"ok": True}},
                    "", False, app._quality_session()))
        self.assertEqual(app.domestic_health, {"same": {"ok": True}})

    def test_priority_evidence_follows_the_returned_snapshot_and_inline_main(self):
        app = self.app
        app.switch_lock = threading.Lock()
        app._hydration = NS(managed=False, check=lambda *a, **k: None)
        proof = object()
        self.api.proxies.return_value = {"Node": {"type": "Trojan", "provider-name": ""}}
        with patch("source_priority.classic_scope", return_value=proof):
            data = app._connected_proxies(self.api, app.s, lambda: True, Mock())
        self.assertIs(data.priority_scope, proof)
        wrapped = main._SelectionSnapshot(data, ("a", 7, ()))
        self.assertIs(wrapped.priority_scope, proof)
        self.assertFalse(hasattr(app, "_priority_scope"))
        app._priority_scope = proof
        app._new_probe_session()
        self.assertIsNone(app._priority_scope)


class SourceScopeHandoff(unittest.TestCase):
    """Run the worker callbacks synchronously without a controller, files or Tk."""

    def setUp(self):
        app = self.app = main.App.__new__(main.App)
        app.s = Settings(group="Google 出站", api="http://127.0.0.1:19190", secret="fixture")
        app._subscription_identity, app._probe_epoch, app.generation = 7, 1, 2
        app._selection_memory_ready = True
        app.busy = app.closing = app.connection_stale = app.config_read_failed = False
        app.runtime_busy = app.diagnostic_busy = app.diagnostic_repairing = app.egress_busy = False
        app.override_cancel = None
        app.cancel, app.switch_lock, app.events = threading.Event(), threading.Lock(), queue.Queue()
        app._hydration = NS(managed=False, check=Mock(return_value=None))
        self.origin = _SelectionOrigin(Path("fixture"), 7, (10, 20, 30), app.s.api,
                                       sha256(app.s.secret.encode()).digest(), {})
        self.rows = {app.s.group: {"type": "Selector", "now": "Tokyo", "all": ["Tokyo"]},
                     "Tokyo": {"type": "Trojan", "provider-name": ""}}
        inline = {"Tokyo": ("trojan", b"checked", "443")}
        self.proof = ClassicScope(7, endpoint(app.s), (None, None, (1, 10, 20, 30), (1,), ()),
                                  inline=(inline, inline))
        app.data = main._SelectionSnapshot(self.rows, self.origin)
        app.data.priority_scope = app._priority_scope = self.proof
        self.worker = self.enterContext(patch.object(main, "start_worker", return_value=True))
        self.controller = self.enterContext(patch.object(main, "Controller"))
        self.api = self.controller.return_value
        self.api.proxies.return_value = dict(self.rows)
        self.selection = self.enterContext(patch.object(main, "selection_origin", return_value=self.origin))
        self.scope = self.enterContext(patch.object(priority, "classic_scope", return_value=self.proof))
        self.enterContext(patch.object(main, "probe_domains", side_effect=AssertionError("no probes")))
        self.revision = self.enterContext(patch.object(main, "config_revision", return_value="unchanged"))

    def prepare_publication(self):
        app = self.app
        app._quality_layout = main.subscription_layout(app.data, app.s.route_bindings)
        app.quality_signature = main.layout_signature(app._quality_layout)
        app.root, app.group, app.active_page = NS(state=lambda: "normal"), {}, 5
        app.route_results = {}
        for name in ("_remember_node_choices", "sync_focused_node", "render"):
            setattr(app, name, Mock())

    def run_worker(self):
        self.assertEqual(self.worker.call_count, 1)
        self.worker.call_args.args[0]()
        events = []
        while not self.app.events.empty():
            events.append(self.app.events.get_nowait())
        self.assertEqual(events[-1][:2], ("done", self.app.generation))
        self.assertNotIn("error", [item[0] for item in events], events)
        self.api.switch.assert_not_called()
        return events[:-1]

    def test_explicit_failure_replaces_old_proof_through_copy_and_publication(self):
        app = self.app
        old = app.data
        self.scope.return_value = None
        failed = main._with_source_scope(old, app.s, lambda: True)
        self.scope.assert_called_once_with(app.s)
        self.assertIsNot(failed, old)
        self.assertIs(failed.origin, self.origin)
        self.assertIsNone(failed.priority_scope)
        self.assertIs(old.priority_scope, self.proof)
        self.assertIs(app._priority_scope, self.proof)
        self.assertFalse(hasattr(main._SelectionSnapshot(self.rows, self.origin), "priority_scope"))
        copied = main._SelectionSnapshot(failed, self.origin, unverified=[app.s.group])
        self.assertIsNone(copied.priority_scope)
        self.assertEqual(copied.unverified, {app.s.group})

        self.prepare_publication()
        self.assertTrue(app.apply_node_snapshot(copied, quiet=True))
        self.assertIsNone(app._priority_scope)
        self.assertFalse(priority.source_options(app, app.s.group))
        self.scope.return_value = self.proof
        fresh = main._with_source_scope(dict(self.rows), app.s, lambda: True)
        self.assertTrue(app.apply_node_snapshot(main._SelectionSnapshot(fresh, self.origin), quiet=True))
        self.assertIs(app._priority_scope, self.proof)
        self.assertEqual(priority.source_options(app, app.s.group), {priority.provider_key(7, "default"): "配置节点"})

    def test_invalid_or_canceled_read_skips_attribution(self):
        app = self.app
        for data, valid in ((None, True), ([], True), (self.rows, False)):
            self.assertIs(main._with_source_scope(data, app.s, lambda: valid), data)
        raw = self.api.proxies.return_value
        self.assertIs(app._connected_proxies(self.api, app.s, lambda: False, Mock()), raw)
        app.independent = True
        self.assertIs(app._connected_proxies(self.api, app.s, lambda: True, Mock()), raw)
        app._hydration.check.assert_not_called()
        self.scope.assert_not_called()

    def test_auto_bind_uses_discovered_settings_and_only_post_hydration_rows(self):
        app = self.app
        bound = replace(app.s, api="http://127.0.0.1:19191", secret="replacement")
        proof = ClassicScope(8, endpoint(bound))
        first, second = {"before": {"type": "Trojan"}}, dict(self.rows)
        self.api.proxies.side_effect = [first, second]
        app.connection_stale = True
        app._hydration.check.return_value = HydrationResult(hydrated={"Example": 10})

        def lookup(settings):
            self.assertEqual(self.api.proxies.call_count, 2)
            self.assertFalse(app.switch_lock.locked())
            self.assertEqual(settings, bound)
            return proof

        self.scope.side_effect = lookup
        with patch.object(main, "discover_controller", return_value=(bound.api, bound.secret, "fixture")):
            app.launch("auto_bind")
            events = self.run_worker()
        self.assertEqual([event[0] for event in events], ["audit", "auto_bound"])
        self.controller.assert_called_once_with(bound)
        check = app._hydration.check.call_args
        self.assertEqual(check.args, (bound,))
        self.assertIs(check.kwargs["snapshot"], first)
        self.assertIs(check.kwargs["controller"], self.controller)
        self.assertTrue(check.kwargs["force"] and check.kwargs["reconnected"])
        self.scope.assert_called_once_with(bound)
        result = events[-1][5]
        self.assertEqual(result, second)
        self.assertIs(result.priority_scope, proof)
        self.assertIs(app._priority_scope, self.proof)
        self.assertNotEqual(app.s.api, bound.api)

    def test_sync_rejects_profile_change_or_same_id_reload_during_hydration(self):
        app = self.app
        for latest in (self.origin._replace(profile=8), self.origin._replace(revision=(10, 20, 31))):
            with self.subTest(profile=latest.profile):
                app.busy = False
                self.worker.reset_mock()
                self.selection.return_value = self.origin

                def hydrate(*args, **kwargs):
                    self.selection.return_value = latest
                    return HydrationResult(hydrated={"Example": 10})

                app._hydration.check.side_effect = hydrate
                app.launch("sync")
                events = self.run_worker()
                self.assertEqual([e[0] for e in events], ["audit", "selection_stale"])
                self.assertIs(app._priority_scope, self.proof)

    def test_sync_rejects_file_proof_for_another_profile_even_if_origin_returns(self):
        self.scope.return_value = ClassicScope(8, endpoint(self.app.s))
        self.app.launch("sync")
        events = self.run_worker()
        self.assertEqual([e[0] for e in events], ["selection_stale"])
        self.selection.assert_called_once_with(self.app.s)

    def test_sync_failed_evidence_is_explicit_even_after_origin_wrapper(self):
        self.scope.return_value = None
        self.app.launch("sync")
        events = self.run_worker()
        self.assertEqual([e[0] for e in events], ["node_snapshot"])
        data = events[0][2]
        self.assertIs(data.origin, self.origin)
        self.assertIsNone(data.priority_scope)
        self.assertIs(self.app._priority_scope, self.proof)
        self.assertFalse(self.app._hydration.check.call_args.kwargs["force"])

    def test_sync_unreadable_config_must_not_publish_previous_inline_owner(self):
        app = self.app
        self.prepare_publication()
        app._config_revision = "unchanged"
        self.revision.side_effect = OSError("configuration unavailable")
        self.scope.return_value = None
        app.launch("sync")
        events = self.run_worker()
        self.revision.assert_called_once()
        app._hydration.check.assert_not_called()
        if [e[0] for e in events] == ["selection_stale"]:
            return
        self.assertEqual([e[0] for e in events], ["node_snapshot"])
        app.apply_node_snapshot(events[0][2], quiet=True)
        self.assertFalse(priority.source_options(app, app.s.group), "未核验的新快照沿用了旧内联来源")
        self.assertIsNone(app._priority_scope)

    def test_queued_sync_cannot_restore_old_proof_after_generation_change(self):
        app = self.app
        app.launch("sync")
        events = self.run_worker()
        self.assertEqual([e[0] for e in events], ["node_snapshot"])
        self.assertIs(events[0][2].priority_scope, self.proof)
        app._new_probe_session()
        app.generation += 1
        app._subscription_identity = 8
        app.apply_node_snapshot = Mock()
        app.accept(events[0])
        app.apply_node_snapshot.assert_not_called()
        self.assertIsNone(app._priority_scope)

    def prepare_measurement(self):
        app = self.app
        app.group_retry_until, app.domestic_retry_until, app.domestic_next_due = {}, 0, float("inf")
        app.probe_coordinator = Mock()
        app.managed_group_names = Mock(return_value=(app.s.group,))
        self.api.proxies.side_effect = [dict(self.rows), dict(self.rows)]
        self.enterContext(patch.object(main, "domestic_probe_targets", return_value=()))

    def test_automatic_result_is_bound_to_probe_session_even_for_same_profile(self):
        self.prepare_measurement()
        app = self.app
        with patch.object(main, "check_groups", return_value={}) as check:
            app.launch_multi(groups=(app.s.group,))
            events = self.run_worker()
        app._hydration.check.assert_called_once()
        self.assertEqual(check.call_args.args[1], (app.s.group,))
        self.assertIs(check.call_args.args[2].priority_scope, self.proof)
        self.assertEqual([e[0] for e in events], ["multi_result"])
        self.assertIs(events[0][2].priority_scope, self.proof)
        app._new_probe_session()
        app.apply_node_snapshot = Mock()
        app.accept(events[0])
        app.apply_node_snapshot.assert_not_called()
        self.assertIsNone(app._priority_scope)

    def test_read_only_measurement_cannot_stamp_reread_with_pre_reload_scope(self):
        self.prepare_measurement()
        app = self.app
        fresh = replace(self.proof, revision=(*self.proof.revision[:3], (2,), ()),
                        inline=(self.proof.inline[0], {"Tokyo": ("trojan", b"changed", "443")}))
        self.assertTrue(self.proof.is_inline("Tokyo", self.rows["Tokyo"]))
        self.assertFalse(fresh.is_inline("Tokyo", self.rows["Tokyo"]))

        def measure(settings, groups, data, *args, **kwargs):
            self.assertIs(data.priority_scope, self.proof)
            self.assertIs(data.origin, self.origin)
            self.assertFalse(kwargs["allow_switch"])
            # Only the runtime changed. The profile stamp and visible rows are identical.
            self.scope.return_value = fresh
            return {}

        with patch.object(main, "check_groups", side_effect=measure) as check:
            app.launch_multi(groups=(app.s.group,), allow_switch=False)
            events = self.run_worker()
        check.assert_called_once()
        self.assertEqual(self.api.proxies.call_count, 2)
        app._hydration.check.assert_not_called()
        self.assertIs(app._priority_scope, self.proof)
        if [e[0] for e in events] == ["selection_stale"]:
            return
        self.assertEqual([e[0] for e in events], ["multi_result"])
        self.prepare_publication()
        app.apply_node_snapshot(events[0][2], events[0][3], quiet=True, manual=True)
        self.assertFalse(priority.source_options(app, app.s.group), "回读沿用了测速前的旧来源证据")
        self.assertIn(app._priority_scope, (None, fresh))


if __name__ == "__main__":
    unittest.main()
