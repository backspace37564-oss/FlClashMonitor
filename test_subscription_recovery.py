"""Real application event handlers with deterministic controller and UI boundaries."""
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from threading import Thread
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from urllib.parse import quote
import time

import main
import monitor as m
import test_profile_switch_boundary as harness
from classic_multisub import FileLoad, HydrationResult, mount_warning
from resident_priority import ClassicScope, endpoint


G, N = harness.GROUP, harness.NODE


def reading(error="", delay=42):
    return m.GroupCheckResult(G, N, {} if error else {N: delay}, None, error)


class ExtraSubscriptionRecovery(TestCase):
    def setUp(self):
        ui = self.ui = harness.ProfileSwitchBoundary()
        self.addCleanup(ui.doCleanups)
        ui.setUp()
        a = self.app = ui.app
        a.updating = False
        a.last_launch_kind = "measure"
        a._probe_refresh = None
        a._priority_scope = a.data.priority_scope = self.proof(1)
        a.route_next_due[G] = time.monotonic() + 3600
        a.route_results[G] = reading("之前的巡检异常")

    def proof(self, version):
        return ClassicScope(41, endpoint(self.app.s), (7, (1,), (9, 1, 2, 3), (9,), ((8, version, None),)), runtime_digest=b"same runtime")

    def rows(self, version=2):
        result = main._SelectionSnapshot(deepcopy(self.ui.rows), self.ui.origin)
        result.priority_scope = self.proof(version)
        return result

    def accept(self, data, results, *, scheduled=False, repeat=False):
        a = self.app
        a.accept(("multi_result", a.generation, data, results, "", scheduled, 0, 0, "", False, False,
                  a._quality_session(), repeat))

    def test_same_primary_changed_mount_without_new_node_names_retires_failed_poll(self):
        a = self.app
        old = a._quality_session()
        a.apply_node_snapshot(self.rows(), quiet=True)
        self.assertFalse(a._valid_probe_session(old))
        self.assertFalse(a.route_results.get(G) and a.route_results[G].error)
        self.assertIn(G, a.due_groups())
        self.assertEqual(a._subscription_identity, 41)
        self.assertEqual(a.runtime_next_due, 0)

    def test_changed_runtime_id_does_not_wait_an_hour_for_next_poll(self):
        a = self.app
        data = self.rows(1)
        data[N]["id"] = "new-provider-instance"
        a.apply_node_snapshot(data, quiet=True)
        self.assertIn(G, a.due_groups())

    def test_published_change_is_not_an_outage_and_only_retests_the_interrupted_group(self):
        a = self.app
        data = self.rows()
        data[N]["id"] = "replacement"
        checked = m.checked_group_results(a.data, data, {G: reading()})
        self.assertTrue(checked[G].error)  # unsafe for switching or scoring
        self.accept(data, checked)
        self.assertFalse(a.route_results.get(G) and a.route_results[G].error)
        self.assertNotIn(N, a.values)
        self.assertEqual(a.next_node_sync, 0)
        with patch.object(a, "launch_multi") as launch:
            self.assertFalse(a._resume_probe(time.monotonic() + 2))
            a.apply_node_snapshot(self.rows_with_id(), quiet=True)
            self.assertTrue(a._resume_probe(time.monotonic() + 2))
            self.assertFalse(a._resume_probe(time.monotonic() + 2))
            self.assertFalse(launch.call_args.kwargs["allow_switch"])
            self.assertEqual(launch.call_args.kwargs["groups"], (G,))

    def rows_with_id(self):
        data = self.rows()
        data[N]["id"] = "replacement"
        return data

    def test_unstable_reload_is_bounded_and_real_error_is_retained(self):
        a = self.app
        newer = self.rows_with_id()
        self.accept(newer, m.checked_group_results(a.data, newer, {G: reading()}), repeat=True)
        a.apply_node_snapshot(newer, quiet=True)
        self.assertFalse(a._resume_probe(time.monotonic() + 5))
        self.accept(newer, {G: reading("控制器未授权")._replace(retry_after=60)}, scheduled=True)
        self.assertIn("未授权", a.route_results[G].error)
        self.assertGreater(a.group_retry_until[G], time.monotonic() + 55)
        self.assertNotIn(G, a.due_groups())

    def test_changed_group_exit_discards_its_own_error_without_lifting_real_throttle(self):
        a = self.app
        data = self.rows(1)
        data[harness.TARGET] = {"type": "Vless"}
        data[G]["all"].append(harness.TARGET)
        a.data = deepcopy(data)
        a.quality_signature = main.layout_signature(main.subscription_layout(data, a.s.route_bindings))
        deadline = a.group_retry_until[G] = time.monotonic() + 90
        data[G]["now"] = harness.TARGET
        a.apply_node_snapshot(data, quiet=True)
        self.assertFalse(a.route_results.get(G) and a.route_results[G].error)
        self.assertEqual(a.group_retry_until[G], deadline)
        self.assertNotIn(G, a.due_groups())

    def test_same_generation_does_not_publish_old_failure_after_source_change(self):
        a = self.app
        old = a._quality_session()
        data = self.rows()
        a.apply_node_snapshot(data, quiet=True)
        a.route_results[G] = reading()
        a.accept(("multi_result", a.generation, self.rows(1), {G: reading("旧异常")},
                  "", True, 0, 0, "", False, False, old))
        self.assertFalse(a.route_results[G].error)
        self.assertEqual(a.route_results[G].values[N], 42)
        self.assertEqual(a._priority_scope, self.proof(2))

    def test_same_named_node_cannot_receive_manual_click_after_file_replacement(self):
        self.ui.add_target()
        a = self.app
        a.data.priority_scope = self.proof(1)
        self.ui.scope.return_value = self.proof(2)
        a.manual_node(harness.TARGET)
        self.ui.complete()
        self.ui.api.switch.assert_not_called()
        self.assertEqual(self.ui.rows[G]["now"], N)
        self.assertEqual(a.next_node_sync, 0)
        self.assertTrue(a._profile_confirming)

    def test_final_switch_checks_file_even_without_source_preferences(self):
        data = self.rows(1)
        data.origin = None
        target = harness.TARGET
        data[target] = dict(data[N])
        data[G]["all"].append(target)
        selected = deepcopy(data)
        selected[G]["now"] = target
        settings = replace(self.app.s, group_policies={G: {
            "mode": "速度优先", "regions": ["日本"], "monitor_enabled": True,
            "auto_switch_enabled": True}})
        old = self.proof(1)
        refreshed = replace(old, revision=(*old.revision[:3], ("reload",), *old.revision[4:]))
        for latest in (self.proof(2), None, refreshed):
            with self.subTest(latest=latest), patch("main.threading.Thread", Thread):
                self.ui.scope.return_value = latest
                api = NS(s=m.settings_for_group(settings, G), switch=Mock(),
                         delay={N: 500, target: 50}.get, proxies=Mock(side_effect=[data, selected]))
                if latest is refreshed:
                    result = m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                    self.assertEqual(result.current, target)
                    api.switch.assert_called_once_with(target)
                else:
                    with self.assertRaises(m.ProbeScopeChanged):
                        m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                    api.switch.assert_not_called()

    def test_plain_sync_does_not_cancel_a_valid_scan(self):
        a = self.app
        old = a._quality_session()
        self.accept(self.rows(1), {G: reading()})
        a.apply_node_snapshot(self.rows(1), quiet=True)
        self.assertTrue(a._valid_probe_session(old))
        self.assertEqual(a.route_results[G].values[N], 42)

    def test_current_quality_throttle_does_not_cross_sessions_without_instance_proof(self):
        a = self.app
        before = a._quality_session()
        plan = a._quality_plan(a._quality_groups())
        a._quality_backoff(before, plan, 0, 90)
        self.assertGreater(a.group_retry_until[G], time.monotonic() + 85)
        a._new_probe_session()
        deadline = a._quality_blocked_until
        a._quality_backoff(before, plan, 0, 200)
        self.assertEqual(a._quality_blocked_until, deadline)
        self.assertNotIn(G, a.group_retry_until)
        self.assertIsNone(a._quality_retry)
        a._quality_backoff(("http://127.0.0.1:1", *before[1:]), plan, 0, 90)
        self.assertNotIn(G, a.group_retry_until)

    def test_change_region_adopts_new_policy_without_old_failure_or_immediate_write(self):
        a = self.app
        old = a.s
        policy = dict(m.group_policy(old, G), regions=["日本"])
        a.s = replace(old, group_policies={G: policy})
        a._apply_saved_settings(old, {"group_policies": a.s.group_policies}, None)
        self.assertFalse(a.route_results.get(G) and a.route_results[G].error)
        self.assertIn(G, a.due_groups())
        self.ui.api.switch.assert_not_called()

    def test_loading_twice_defers_without_announcing_an_outage(self):
        a = self.app
        result = reading("载入中")._replace(issue="loading")
        self.accept(self.rows(1), {G: result}, scheduled=True, repeat=True)
        self.assertFalse(a.route_results.get(G) and a.route_results[G].error)
        self.assertLessEqual(a.route_next_due[G] - time.monotonic(), 15)
        self.assertIsNone(a._probe_refresh)

    def test_old_progress_audit_failure_and_offer_cannot_cross_new_generation_of_files(self):
        a = self.app
        a.busy, a.active_worker_generation = True, a.generation
        post = a._probe_emitter(a.generation, a._quality_session())
        post("progress", "旧进度")
        post("error", "旧错误")
        post("audit", "旧来源", "旧记录", None)
        post("snapshot_limited", "旧限流")
        post("done", "offer", object(), object())
        a._new_probe_session()
        with patch.object(a, "_offer_recovery_node") as offer:
            self.ui.drain()
            offer.assert_not_called()
        a.record.assert_not_called()
        a.display.assert_not_called()
        self.assertFalse(a.busy)
        self.assertFalse(a.connection_stale)

    def test_followup_never_crosses_another_session_or_new_pause(self):
        a = self.app
        for action in (a._new_probe_session, a.invalidate):
            a._probe_refresh = main._ProbeRefresh((G,), "", True, 41, float("inf"), True)
            action()
            self.assertIsNone(a._probe_refresh)

    def test_explicit_missing_source_proof_cannot_reuse_previous_local_identity(self):
        data = self.rows(1)
        data.priority_scope = None
        self.assertFalse(main._same_selection_read(self.app.s, self.ui.origin, data))
        self.assertTrue(main._same_selection_read(self.app.s, self.ui.origin, data, display_only=True))
        self.app.data = data
        with patch.object(main, "remember_current_selections") as remember:
            self.assertFalse(main.App._remember_node_choices(self.app, data))
            remember.assert_not_called()
        self.assertTrue(main._same_selection_read(self.app.s, self.ui.origin, self.rows(1)))

    def test_same_second_change_cancels_queued_clicks_without_cancelling_a_new_sync(self):
        a = self.app
        with patch("main.time.monotonic", return_value=999.125):
            for action in (("manual", N), ("measure", None), ("sync", None)):
                before = a._quality_session()
                a.pending = (*action, a.generation)
                a._new_probe_session()
                self.assertFalse(a._valid_probe_session(before))
                self.assertEqual(a.pending, (*action, a.generation) if action[0] == "sync" else None)

    def test_sync_can_confirm_a_replacement_without_retaining_old_results(self):
        a = self.app
        self.accept(self.rows(1), {G: reading("载入中")._replace(issue="loading")})
        a.apply_node_snapshot(self.rows_with_id(), quiet=True)
        self.assertTrue(a._probe_refresh.confirmed)
        self.assertFalse(a.route_results.get(G) and a.route_results[G].values)
        with patch.object(a, "launch_multi") as launch:
            self.assertTrue(a._resume_probe(time.monotonic() + 1))
            self.assertFalse(launch.call_args.kwargs["allow_switch"])
        self.accept(self.rows_with_id(), {G: reading("载入中")._replace(issue="loading")})
        self.ui.sync_new_profile()
        self.assertIsNone(a._probe_refresh)

    def test_sync_has_priority_over_due_quality_and_all_group_checks(self):
        a = self.app
        self.accept(self.rows(1), {G: reading("暂不可用")._replace(issue="changed")}, scheduled=True)
        now = time.monotonic() + 1
        a._last_clock_second = int(now)
        a.runtime_next_due, a.quality_next_due, a.domestic_next_due = now + 10, 0, 0
        with patch("main.time.monotonic", return_value=now), patch.object(a, "launch") as launch, \
                patch.object(a, "launch_multi") as multi, patch.object(a, "launch_quality_evaluation") as quality:
            a._schedule_background()
        launch.assert_called_once_with("sync")
        multi.assert_not_called()
        quality.assert_not_called()

    def test_unrelated_startup_region_cannot_starve_a_refresh_or_block_future_quality(self):
        a = self.app
        now = time.monotonic()
        a._last_clock_second = int(now)
        a.runtime_next_due = a.quality_next_due = a.domestic_next_due = a.next_node_sync = now + 300
        a._startup_regions = NS(active=lambda tick: True, pending=(), reserved=("other",),
                                waiting_first_sync=lambda tick: False)
        task = main._ProbeRefresh((G,), "", True, 41, now + 45, True)
        a._probe_refresh = task
        with patch("main.time.monotonic", return_value=now), patch.object(a, "launch_multi") as retest:
            a._schedule_background()
        self.assertIsNone(a._probe_refresh)
        retest.assert_called_once_with(probe_all=False, groups=(G,), allow_switch=False,
                                      only_slot=None, repeat=True)
        a._probe_refresh = replace(task, deadline=now-1, confirmed=False)
        a.quality_next_due = 0
        with patch("main.time.monotonic", return_value=now), patch.object(a, "launch_quality_evaluation") as scan:
            a._schedule_background()
        self.assertIsNone(a._probe_refresh)
        scan.assert_called_once_with(automatic=True)

    def test_only_incomplete_response_during_reconnect_receives_one_immediate_retry(self):
        a = self.app
        pending = reading("未完成")._replace(issue="incomplete", retry_after=15)
        self.accept(self.rows(1), {G: pending}, scheduled=True)
        self.assertIsNone(a._probe_refresh)
        self.assertTrue(a.route_results[G].error)
        a._reload_until = time.monotonic() + 30
        self.accept(self.rows(1), {G: pending}, scheduled=True)
        self.assertTrue(a._probe_refresh)
        a.apply_node_snapshot(self.rows(1), quiet=True)
        with patch.object(a, "launch_multi"):
            self.assertTrue(a._resume_probe(time.monotonic() + 1))
        self.accept(self.rows(1), {G: pending}, repeat=True)
        self.assertIsNone(a._probe_refresh)
        self.assertEqual(a.route_results[G].issue, "incomplete")
        self.assertLessEqual(a.route_next_due[G], time.monotonic() + 15)
        for issue in ("auth", "limited"):
            self.accept(self.rows(1), {G: pending._replace(issue=issue)}, scheduled=True)
            self.assertIsNone(a._probe_refresh)
            self.assertEqual(a.route_results[G].issue, issue)

    def test_external_selector_change_during_measurement_discards_previous_delay(self):
        before = self.rows(1)
        before[G]["all"].append(harness.TARGET)
        before[harness.TARGET] = {"type": "Vless"}
        after = deepcopy(before)
        after[G]["now"] = harness.TARGET
        checked = m.checked_group_results(before, after, {G: reading()})[G]
        self.assertEqual(checked.issue, "changed")
        self.assertFalse(checked.values)
        self.assertFalse(checked.switch)

    def test_same_profile_but_evidence_unavailable_is_not_a_confirmed_match(self):
        unknown, known = self.rows(), self.rows()
        unknown.priority_scope = None
        self.assertEqual(main._mounts_changed(known, unknown), "unknown")
        self.assertEqual(main._mounts_changed(unknown, known), "unknown")
        self.assertEqual(main._mounts_changed(known, self.rows()), "unchanged")
        self.assertEqual(main._mounts_changed(known, self.rows(1)), "changed")
        self.assertEqual(main._mounts_changed(known, dict(known)), "unknown")

    def test_new_collection_has_its_own_quality_schedule(self):
        a = self.app
        deadline = time.monotonic() + 30
        a._quality_blocked_until = deadline
        a.apply_node_snapshot(self.rows(), quiet=True)
        self.assertTrue(a.quality_pending)
        self.assertEqual(a.quality_next_due, deadline)

    def test_single_provider_404_refreshes_with_get_only_no_failover(self):
        self._provider_reload(status=404, change=False)

    def test_during_provider_reload_old_success_with_reused_id_is_rejected_then_remeasured(self):
        self._provider_reload(status=200, change=True)

    def _provider_reload(self, *, status, change):
        """Run both real worker functions, the real provider parser and per-node delay routing."""
        a, events = self.app, []
        a.s = replace(a.s, paused=True, group_policies={G: {
            "regions": ["日本"], "pinned_node": N, "monitor_enabled": True, "auto_switch_enabled": True,
        }})
        original = a.s
        provider = "临时来源 A"
        expected_path = "/providers/proxies/" + quote(provider, safe="") + "/" + quote(N, safe="") + "/healthcheck"
        version, readings = 1, []
        response = lambda data, code=200: NS(json=lambda: data, headers={}, status_code=code)

        class Controller(m.Controller):
            def request(self, method, path, **kw):
                nonlocal version
                events.append((method, path))
                if path == "/proxies":
                    return response({"proxies": {G: dict(type="Selector", all=[N], now=N)}})
                if path == "/providers/proxies":
                    return response({"providers": {provider: {"vehicleType": "File", "proxies": [
                        {"name": N, "type": "Ssh", "id": "same-id", "provider-name": provider}
                    ]}}})
                if path == expected_path:
                    readings.append(path)
                    if len(readings) == 1:
                        if change:
                            version = 2
                        return response({"delay": 950}, status)
                    return response({"delay": 83})
                raise AssertionError("unexpected request")

        def immediate(worker, **_):
            worker()
            return True

        with patch("threading.Thread", Thread), patch.object(main, "Controller", Controller), \
                patch.object(m, "Controller", Controller), patch("main.start_worker", side_effect=immediate), \
                patch("source_priority.classic_scope", side_effect=lambda s: self.proof(version)):
            a.launch_multi(groups=(G,), allow_switch=False)
            self.ui.drain()
            self.assertIsNotNone(a._probe_refresh)
            self.assertFalse(a.route_results.get(G) and a.route_results[G].error)
            a.launch("sync")
            self.ui.drain()
            self.assertTrue(a._resume_probe(time.monotonic() + 2))
            self.ui.drain()
        self.assertEqual(a.route_results[G].values[N], 83)
        self.assertEqual(readings, [expected_path, expected_path])
        self.assertEqual({verb for verb, _ in events}, {"GET"})
        self.assertEqual(a.s, original)
        self.assertTrue(a.s.paused)
        self.assertIsNone(a._probe_refresh)


class MountReview(TestCase):
    def test_mount_receipts_require_exact_ids_positive_counts_and_visibility(self):
        first = FileLoad("附加", 21, 7, 7)
        data = {N: {"type": "Ssh", "provider-name": "附加"}}
        good = HydrationResult(sources=(first,))
        self.assertFalse(mount_warning((21,), good, data))
        self.assertFalse(mount_warning((), None, data))
        self.assertIn("0/1", mount_warning((22,), good, data))
        self.assertIn("1/2", mount_warning((21, 22), good, data))
        self.assertIn("0/1", mount_warning((21,), None, data))
        for count in (0, None):
            result = replace(good, sources=(replace(first, count=count),))
            self.assertIn("0/1", mount_warning((21,), result, data))
        self.assertIn("0/1", mount_warning((21,), replace(good, failed={"附加": "error"}), data))
        self.assertIn("可见", mount_warning((21,), good, {}))
        self.assertIn("不同", mount_warning((21,), replace(good, sources=(replace(first, count=2),)), data))
