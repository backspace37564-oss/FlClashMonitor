"""Isolated Phase 1 regression checks for classic monitoring and shared infrastructure."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch
import threading
import time

import config_store
import egress_probe
import flclash_setup
import main
import monitor
import quality
import quality_feedback
import source_priority
import test_subscription_recovery as recovery_fixture
from subscription_summary import StartupProfile


class SourceProofTests(TestCase):
    def setUp(self):
        fixture = self.fixture = recovery_fixture.ExtraSubscriptionRecovery()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.app, self.group = fixture.app, recovery_fixture.G
        self.app.record = Mock()
        self.rows = fixture.rows(1)
        self.origin = self.rows.origin
        self.scope = self.rows.priority_scope
        self.enterContext(patch("egress_probe.controller_instance", return_value=(5, 1)))
        self.enterContext(patch("source_priority.managed_endpoint", return_value="unmanaged"))

    def test_missing_proof_never_grants_automatic_authority_but_keeps_rows(self):
        a = self.app
        for origin, scope in ((None, None), (None, self.scope), (self.origin, None)):
            rows = self.fixture.rows(1)
            rows.priority_scope = scope
            snapshot = main._authorize_snapshot(a, a.s, rows, origin, a._quality_session())
            self.assertEqual(snapshot.ownership, "unknown")
            self.assertEqual(dict(snapshot), dict(rows))
        self.assertEqual(main._authorize_snapshot(a, a.s, self.rows, self.origin,
                                                  a._quality_session()).ownership, "confirmed")
        generic = NS(independent=False, s=a.s, data={}, _selection_memory_ready=True)
        self.assertEqual(main._authorize_snapshot(generic, a.s, {}, None, ("", 0, 0, None)).ownership, "generic")
        generic.independent = True
        self.assertIs(main._authorize_snapshot(generic, a.s, self.rows, None, ()), self.rows)

    def test_missing_file_preserves_measurements_and_recovers_on_a_real_change(self):
        a, g = self.app, self.group
        a.route_results[g] = recovery_fixture.reading()
        old = a._quality_session()
        for tick in (100., 102., 106., 114., 130., 160.):
            rows = self.fixture.rows(1)
            rows.priority_scope = None
            with patch("main.time.monotonic", return_value=tick):
                a.apply_node_snapshot(rows, quiet=True)
                self.assertLessEqual(a._file_retry_at - tick, 30)
                self.assertTrue(a.route_results[g].values)
                self.assertEqual(old, a._quality_session())
        a.apply_node_snapshot(self.fixture.rows(2), quiet=True)
        self.assertNotEqual(old, a._quality_session())
        self.assertEqual(a._file_misses, 0)

    def test_semantic_runtime_identity_cannot_authorize_a_different_revision(self):
        revision = self.scope.revision
        released = replace(self.scope, revision=(*revision[:3], ("mtime",), *revision[4:]))
        self.assertTrue(source_priority.same_source(self.scope, released))
        self.assertFalse(source_priority.same_source(self.scope, released, authorize=True))
        for changed in (replace(released, runtime_digest=b"new"), replace(released, profile=89),
                        replace(released, sources=(("new", 2, {}),)), self.fixture.proof(2)):
            self.assertFalse(source_priority.same_source(self.scope, changed))

    def test_missing_attachment_only_affects_dependent_group(self):
        partial = replace(self.scope, unavailable=frozenset({"bad"}))
        data = {"A": {"all": ["X"]}, "B": {"all": ["Y"]},
                "X": {"provider-name": "bad"}, "Y": {"provider-name": "ok"}}
        self.assertTrue(source_priority.depends_on_unavailable(partial, data, "A"))
        self.assertFalse(source_priority.depends_on_unavailable(partial, data, "B"))

    def test_full_quality_fences_same_layout_replacement_and_controller_restart(self):
        a = self.app
        with patch("source_priority.classic_scope", return_value=self.scope) as read:
            guard = main._QualityGuard(a, a.s, self.rows, a._quality_session(), a.generation)
            guard.checkpoint()
            self.assertTrue(guard(self.rows))
            read.return_value = self.fixture.proof(2)
            with self.assertRaises(quality.QualitySnapshotChanged):
                guard.checkpoint()
            a._accept_quality_batch(a.quality_signature, {}, 1, 1, "", "", (), session=a._quality_session(),
                                    guard=guard)
            a.quality_store.record.assert_not_called()
            read.return_value = self.scope
            with patch("egress_probe.controller_instance", return_value=(5, 2)):
                self.assertFalse(guard(self.rows))

    def test_late_backoff_is_bounded_and_never_assigns_a_new_group(self):
        a = self.app
        session = a._quality_session()
        guard = main._QualityGuard(a, a.s, self.rows, session, a.generation)
        plan = a._quality_plan(a._quality_groups())
        a._new_probe_session()
        with patch("main.time.monotonic", return_value=100):
            a._quality_backoff(session, plan, 0, 1000000, generation=a.generation - 1, guard=guard)
            self.assertEqual(a._quality_blocked_until, 1000)
            self.assertFalse(a.group_retry_until)
            with patch("egress_probe.controller_instance", return_value=(5, 99)):
                a._expire_controller_limit()
                self.assertEqual(a._quality_blocked_until, 0)
                a._quality_backoff(session, plan, 0, 180, guard=guard)
                self.assertEqual(a._quality_blocked_until, 0)

    def test_repeat_owns_only_started_groups(self):
        a = self.app
        now = time.monotonic()
        a._probe_refresh = task = main._ProbeRefresh(("G", "H"), "", True, 41, now+45, True)
        a.group_retry_until = {"G": now + 8}
        with patch.object(a, "managed_group_names", return_value=("G", "H")), \
             patch.object(a, "launch_multi", side_effect=[(), ("H",), ("G",)]) as launch:
            self.assertFalse(a._resume_probe(now))
            self.assertIs(a._probe_refresh, task)
            self.assertTrue(a._resume_probe(now + 1))
            self.assertEqual(a._probe_refresh.groups, ("G",))
            self.assertFalse(a._resume_probe(now + 2))
            self.assertTrue(a._resume_probe(now + 9))
            self.assertIsNone(a._probe_refresh)
            self.assertEqual([c.kwargs["groups"] for c in launch.call_args_list], [("H",), ("H",), ("G",)])

    def test_quota_then_startup_promotes_once_and_allows_a_later_switch(self):
        import test_profile_switch_boundary as profile
        a = self.app
        a.data = dict(self.rows)
        a._subscription_identity = None
        startup = a._startup_regions = Mock(profile=None)
        startup.record_profile.return_value = ""
        a._subscription_request = ticket = object()
        a._subscription_due = 1
        a._home_subscription = main.Subscriptions()
        generation = a.generation
        emit = a._probe_emitter(generation, a._quality_session(), startup_token=startup)
        emit("startup_profile", StartupProfile(41, (1,), {}))
        event = a.events.get_nowait()
        a._accept_subscriptions(ticket, (generation, a.runtime_revision, a.quality_signature), profile.summary(41))
        self.assertIsNone(a._subscription_identity)
        a.accept(event)
        a.accept(event)
        self.assertEqual(a._subscription_identity, 41)
        startup.record_profile.assert_called_once()
        self.assertIsNone(a._profile_upgrade)
        a._startup_regions = None
        a._subscription_request = ticket = object()
        a._subscription_due = 1
        a._accept_subscriptions(ticket, (generation, a.runtime_revision, a.quality_signature), profile.summary(42))
        self.assertEqual(a._subscription_identity, 42)
        self.assertTrue(a._profile_confirming)

    def test_generation_retirement_keeps_running_owner_and_one_cancellation(self):
        a = self.app
        a.busy = True
        a.pending = ("refresh", None, a.generation)
        a.active_worker_generation = old = a.generation
        a.invalidate()
        a._retire_pending()
        self.assertIsNone(a.pending)
        self.assertEqual(a.active_worker_generation, old)
        self.assertTrue(a.busy)
        self.assertEqual(sum("取消排队" in c.args[0] for c in a.display.call_args_list), 1)


    def test_upgrade_ignores_expired_tickets_and_consumes_first_confirmation(self):
        import test_profile_switch_boundary as profile
        a = self.app
        a.data, a._subscription_identity = dict(self.rows), None
        startup = a._startup_regions = Mock(profile=None)
        startup.record_profile.return_value = ""
        session = a._quality_session()
        a._pending_quota = main._ProfileUpgrade(a.generation - 1, (*session[:2], -1, None), startup, 41)
        emit = a._probe_emitter(a.generation, session, startup_token=startup)
        emit("startup_profile", StartupProfile(41, (1,), {}))
        emit("progress", "new")
        a.accept(a.events.get_nowait())
        self.assertIs(a.events.get_nowait()[-1].startup, startup)
        self.assertEqual(a._subscription_identity, 41)
        self.assertIsNotNone(a._profile_upgrade)
        for identity in (41, 42):
            a._subscription_request = ticket = object()
            a._subscription_due = 1
            a._accept_subscriptions(ticket, (a.generation, a.runtime_revision, a.quality_signature),
                                    profile.summary(identity))
            self.assertIsNone(a._profile_upgrade)
            self.assertEqual(a._subscription_identity, identity)

    def test_conflicting_live_startup_receipt_retires_authority(self):
        import test_profile_switch_boundary as profile
        a = self.app
        a.data, a._subscription_identity = dict(self.rows), None
        startup = a._startup_regions = Mock(profile=None)
        startup.record_profile.return_value = ""
        a.accept(("startup_profile", a.generation, startup, StartupProfile(41, (1,), {})))
        a._subscription_request = ticket = object()
        a._subscription_due = 1
        a._accept_subscriptions(ticket, (a.generation, a.runtime_revision, a.quality_signature), profile.summary(42))
        self.assertIsNone(a._subscription_identity)
        self.assertTrue(a._profile_confirming)

    def test_quality_worker_binds_instance_before_dispatch(self):
        a = self.app
        delayed = []
        with patch("main.start_worker", side_effect=lambda worker: delayed.append(worker) or True):
            a.launch_quality_evaluation()
        self.assertEqual(len(delayed), 1)
        with patch("egress_probe.controller_instance", return_value=(5, 2)), patch("main.probe_shard") as probe:
            delayed[0]()
            probe.assert_not_called()
            self.assertEqual(a.events.get_nowait()[0], "quality_changed")
            self.assertFalse(getattr(a, "_quality_blocked_until", 0))

    def test_missing_and_returning_same_file_do_not_signal_a_change(self):
        a = self.app
        a.apply_node_snapshot(self.fixture.rows(1), quiet=True)
        rows = self.fixture.rows(1)
        rows.priority_scope = None
        self.assertFalse(a.apply_node_snapshot(rows, quiet=True))
        self.assertFalse(a.apply_node_snapshot(self.fixture.rows(1), quiet=True))

    def test_egress_retirement_releases_only_its_own_job(self):
        a = self.app
        a.egress_btn, a.egress_note = Mock(), Mock()
        a.egress_busy, a.egress_cancel = True, threading.Event()
        old = a.egress_cancel
        a._discard_evidence()
        self.assertTrue(old.is_set())
        self.assertFalse(a.egress_busy)
        a.egress_busy, a.egress_cancel = True, threading.Event()
        new = a.egress_cancel
        a._finish_egress(a.generation, a.evidence_revision, {"muse": "late"}, 600, "", old)
        self.assertTrue(a.egress_busy)
        self.assertIs(a.egress_cancel, new)
        a.invalidate()
        self.assertTrue(new.is_set())
        self.assertFalse(a.egress_busy)
        a._finish_egress(a.generation, a.evidence_revision, {}, 0, "", new)
        self.assertFalse(a.egress_busy)

    def test_file_dependency_includes_provider_use_and_nested_groups(self):
        partial = replace(self.scope, unavailable=frozenset({"bad"}))
        rows = {"G": {"all": ["H"]}, "H": {"all": [], "use": ["bad"]}}
        self.assertTrue(source_priority.depends_on_unavailable(partial, rows, "G"))
        rows["H"]["use"] = ["safe"]
        self.assertFalse(source_priority.depends_on_unavailable(partial, rows, "G"))

    def test_verified_single_profile_and_lost_file_have_different_authority(self):
        a = self.app
        a.data = rows = main._SelectionSnapshot(dict(self.rows), self.origin)
        rows.priority_scope = None
        a._last_file_scope = None
        a._hydration.managed = False
        self.assertEqual(main._authorize_snapshot(a, a.s, rows, self.origin, a._quality_session()).ownership,
                         "confirmed")
        other = self.origin._replace(secret_digest=b"different")
        self.assertEqual(main._authorize_snapshot(a, a.s, rows, other, a._quality_session()).ownership, "unknown")
        rows[self.group] = dict(rows[self.group], use=["extra"])
        self.assertEqual(main._authorize_snapshot(a, a.s, rows, self.origin, a._quality_session()).ownership,
                         "unknown")


class PhaseOneBoundaries(TestCase):
    def controller(self):
        g, old, new = "Antigravity 出站", "日本 A", "日本 B"
        rows = {g: {"type": "Selector", "now": old, "all": [old, new]},
                old: {"type": "Vless"}, new: {"type": "Vless"}}
        settings = monitor.Settings(group=g, group_policies={g: {"mode": "速度优先", "regions": ["日本"],
                                    "monitor_enabled": True, "auto_switch_enabled": True}})
        api = NS(s=monitor.settings_for_group(settings, g), delay=Mock(side_effect={old: 700, new: 20}.get),
                 proxies=Mock(return_value=rows), switch=Mock(side_effect=lambda name: rows[g].update(now=name)))
        return api, rows

    def test_generic_controller_with_quota_identity_can_measure_and_switch(self):
        for plain in (True, False):
            api, rows = self.controller()
            a = NS(s=api.s, independent=False, data=rows, _subscription_identity=41,
                   _valid_probe_session=lambda _: True, generation=1)
            session = (api.s.api, hash(api.s.secret), 0, 41)
            with patch("source_priority.managed_endpoint", return_value="unmanaged"), \
                    patch("egress_probe.controller_instance", return_value=(5, 1)):
                self.assertFalse(main._known_client(a, api.s))
                snapshot = main._authorize_snapshot(a, api.s, rows, None, session)
                self.assertEqual(snapshot.ownership, "generic")
                self.assertTrue(main._QualityGuard(a, api.s, snapshot, session, 1)(rows))
                result = monitor.check(api, rows if plain else snapshot, lambda: True, lambda _: None,
                                       probe_all=False)
                self.assertTrue(api.delay.called)
                api.switch.assert_called_once_with("日本 B")
                self.assertIsNotNone(result.switch)

    def test_only_transport_failures_are_adjudicated_by_readback(self):
        for err in (TypeError, KeyError, ValueError):
            api, rows = self.controller()
            api.switch.side_effect = err("bug")
            with self.assertRaises(err):
                monitor.check(api, rows, lambda: True, lambda _: None, probe_all=False)
        api, rows = self.controller()
        def lost_ack(name):
            rows[api.s.group]["now"] = name
            raise TimeoutError
        api.switch.side_effect = lost_ack
        self.assertTrue(monitor.check(api, rows, lambda: True, lambda _: None, probe_all=False).switch)
        api.switch.assert_called_once()

    def test_nested_change_keeps_only_unchanged_direct_siblings(self):
        before = {"G": {"type": "Selector", "now": "S", "all": ["S", "X", "Z"]},
                  "S": {"type": "Selector", "now": "Y", "all": ["Y", "W"]},
                  **{n: {"type": "Vless", "id": n} for n in "XYZW"}}
        row = monitor.GroupCheckResult("G", "S", {"X": 1, "Y": 2, "Z": 3}, None, "")
        for fresh in (dict(before["S"], now="W"), dict(before["S"], all=["Y"])):
            after = {**before, "S": fresh, "Z": dict(before["Z"], id="different")}
            result = monitor.checked_group_results(before, after, {"G": row})["G"]
            self.assertEqual(result.values, {"X": 1})
        result = monitor.checked_group_results(before, before, {"G": row}, snapshot_error=True)["G"]
        self.assertEqual(result.values, {"X": 1, "Z": 3})

    def test_fdopen_failure_preserves_error_and_closes_the_descriptor(self):
        import os
        import file_ops
        with TemporaryDirectory() as folder:
            path = Path(folder) / "target"
            error = OSError("fdopen failed")
            with patch("file_ops.os.fdopen", side_effect=error) as fdopen, self.assertRaises(OSError) as raised:
                file_ops.atomic_write(path, b"new", expected=None, publication=file_ops.Publication(None))
            self.assertIs(raised.exception, error)
            with self.assertRaises(OSError):
                os.fstat(fdopen.call_args.args[0])
            self.assertEqual(list(path.parent.iterdir()), [])

    def test_endpoint_read_failure_never_implies_unmanaged(self):
        with patch("flclash_setup.find_client_root", side_effect=OSError):
            self.assertEqual(source_priority.managed_endpoint(monitor.Settings()), "unknown")

    def test_cancelled_egress_closes_a_late_response_once(self):
        started, ready, closed = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(ready.set)
        session, response = Mock(), Mock(status_code=200)
        def late(*args, **kwargs):
            started.set()
            ready.wait(2)
            return response
        session.get.side_effect = late
        response.close.side_effect = closed.set
        egress_probe.probe_egress(17892, session_factory=lambda: session, cancelled=started.is_set)
        ready.set()
        self.assertTrue(closed.wait(1))
        response.close.assert_called_once()
        response.iter_content.assert_not_called()

    def test_observation_failure_does_not_mask_original_cancellation(self):
        for error in (InterruptedError(), flclash_setup._WaitExpired("late")):
            with self.assertRaises(type(error)) as raised:
                with flclash_setup._wait_window(threading.Event(), 1) as window:
                    window.pending = Mock()
                    window.pending.observe_start.side_effect = flclash_setup.ClientChanged("gone")
                    raise error
            self.assertIs(raised.exception, error)

    def test_start_guard_callbacks_run_outside_profile_gate(self):
        import flclash_tray as tray
        def allowed():
            self.assertFalse(tray._profile_gate.locked())
            return True
        guard = tray.StartGuard(lambda: True, allowed)
        self.assertTrue(guard())
        self.assertTrue(guard.reserve())
        guard.release()


    def test_preferences_failure_and_different_endpoint_have_distinct_results(self):
        settings = monitor.Settings()
        port = monitor.local_controller_port(settings.api)
        with patch("flclash_setup.find_client_root", return_value=Path("fixture")), \
                patch("flclash_setup.read_preferences") as prefs:
            prefs.side_effect = PermissionError
            self.assertEqual(source_priority.managed_endpoint(settings), "unknown")
            prefs.side_effect = None
            patch_config = {"external-controller": f"127.0.0.1:{port}", "secret": settings.secret}
            prefs.return_value = ({}, {"currentProfileId": 41}, patch_config)
            self.assertEqual(source_priority.managed_endpoint(settings), "managed")
            patch_config["external-controller"] = "127.0.0.1:32107"
            self.assertEqual(source_priority.managed_endpoint(settings), "unmanaged")

    def test_cold_start_rechecks_discovered_credentials_and_rejects_foreign_owner(self):
        setup = flclash_setup
        client = setup.ClientStart(Path("client"), 7, time.monotonic() - 5)
        api = "http://127.0.0.1:9090"
        with patch.object(setup, "current_profile_id", return_value=41), \
                patch.object(setup, "_process_path", return_value=client.executable), \
                patch.object(setup, "discovery_endpoints", side_effect=[
                    (api, "one", ()), (api, "two", ()), (api, "two", ())]), \
                patch.object(setup.flclash_tray, "request") as tray:
            with self.assertRaises(setup.ClientChanged):
                client.wake(Path("fixture"), 41, threading.Event(), Mock())
            tray.assert_not_called()
        with patch.object(setup, "find_client_root", return_value=Path("fixture")), \
                patch.object(setup, "read_preferences", return_value=({}, {}, {"mixed-port": 7890})), \
                patch.object(setup, "_listener_owners", return_value={7890: 10}):
            with self.assertRaises(setup.SetupError):
                setup._client_listeners()

    def test_publication_rechecks_an_external_edit_after_the_first_read(self):
        import file_ops
        with TemporaryDirectory() as folder:
            path = Path(folder) / "target"
            path.write_bytes(b"old")
            publication = file_ops.Publication(file_ops.file_revision(path))
            read = file_ops.checked_bytes
            def edit_after_check(target, limit):
                original = read(target, limit)
                if target == path:
                    path.write_bytes(b"external")
                return original
            with patch.object(file_ops, "checked_bytes", side_effect=edit_after_check), self.assertRaises(OSError):
                file_ops.atomic_write(path, b"new", expected=b"old", publication=publication)
            self.assertEqual(path.read_bytes(), b"external")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_incomplete_egress_paths_are_not_approved(self):
        settings = monitor.Settings()
        group = settings.route_bindings["claude"]
        api = Mock()
        api.configs.return_value = {"mode": "rule"}
        check = Mock(mixed=None)
        check.current.return_value = True
        with patch.object(egress_probe, "_loopback_owners",
                          return_value={monitor.local_controller_port(settings.api): 7, 17892: 7}), \
                patch.object(egress_probe, "_read_listeners", return_value=[{}]), \
                patch.object(egress_probe, "listener_matches", return_value=True), \
                patch.object(egress_probe, "route_rule_findings", return_value={"claude": NS(level="ok")}):
            for node, leaf in (("", None), (None, None), ("DIRECT", {"type": "Direct"}),
                               ("missing", None), ("submenu", {"type": "Selector", "all": []})):
                rows = {group: {"type": "Selector", "now": node, "all": [node] if node else []}}
                if leaf:
                    rows[node] = leaf
                api.proxies.return_value = rows
                self.assertFalse(egress_probe.verified_routes(settings, api, check=check)[0])


class BoundaryTests(TestCase):
    def test_managed_with_lost_evidence_does_not_put_even_without_priority_policy(self):
        g, current, new = "Antigravity 出站", "日本 A", "日本 B"
        rows = main._SelectionSnapshot({
            g: {"type": "Selector", "now": current, "all": [current, new]},
            current: {"type": "Vless", "provider-name": "default"},
            new: {"type": "Vless", "provider-name": "default"},
        }, None)
        rows.priority_scope = None
        rows.ownership = "unknown"
        settings = monitor.Settings(group=g, group_policies={g: {"mode": "速度优先", "regions": ["日本"],
                                    "monitor_enabled": True, "auto_switch_enabled": True}})
        api = NS(s=monitor.settings_for_group(settings, g), switch=Mock(),
                 delay={current: 700, new: 20}.get, proxies=Mock(return_value=rows))
        result = monitor.check(api, rows, lambda: True, lambda _: None, probe_all=False)
        api.switch.assert_not_called()
        self.assertIsNone(result.switch)

    def test_pause_protects_a_shared_descendant_but_not_unrelated_routes(self):
        s = monitor.Settings(group="A", route_bindings={"google": "A", "codex": "B", "other": "D"},
                             group_policies={"B": {"monitor_enabled": False, "auto_switch_enabled": False}})
        data = {"A": {"now": "S", "all": ["S"]}, "B": {"now": "T", "all": ["T"]},
                "T": {"now": "S", "all": ["S"]}, "S": {"now": "X", "all": ["X"]},
                "D": {"now": "Y", "all": ["Y"]}, "X": {"type": "Vless"}}
        for item in data.values():
            item.setdefault("type", "Selector")
        self.assertIn("S", monitor._protected_submenus(data, s))
        self.assertNotIn("S", monitor._protected_submenus(data, s, automatic=False))
        self.assertEqual(monitor.submenu_dependents(data, s, "S"), (("codex", "B"),))

    def test_top_level_rotation_filters_before_commit_and_ignores_invalid_now(self):
        before = {"G": {"type": "URLTest", "all": ["X", "Y"], "now": "X"},
                  "X": {"type": "Vless"}, "Y": {"type": "Vless"}}
        after = {**before, "G": dict(before["G"], now="Y")}
        row = monitor.GroupCheckResult("G", "X", {"G": 10, "X": 20}, None, "")
        kept = monitor.checked_group_results(before, after, {"G": row})["G"]
        self.assertNotIn("G", kept.values)
        self.assertEqual(kept.values["X"], 20)
        invalid = {**before, "G": dict(before["G"], all=["Y"])}
        self.assertFalse(monitor._valid_active_path(invalid, "G"))

    def test_dispatch_failure_before_and_after_entry_and_late_start(self):
        target = Mock()
        class Late:
            def __init__(self, target, daemon):
                self.target = target
            def start(self):
                self.target()
                raise RuntimeError("after")
        with patch("main.threading.Thread", Late):
            self.assertTrue(main.start_worker(target))
        target.assert_called_once()
        with patch("main.threading.Thread", side_effect=OSError("before")):
            self.assertFalse(main.start_worker(target))
        delayed = []
        class Unstarted(Late):
            def start(self):
                delayed.append(self.target)
                raise RuntimeError("not admitted")
        with patch("main.threading.Thread", Unstarted):
            self.assertFalse(main.start_worker(target))
        delayed[0]()
        target.assert_called_once()

    def test_restore_uses_disk_and_original_revision_even_for_corruption(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "monitor.json"
            disk = monitor.Settings(extra={"future_setting": "keep"})
            config_store.write_config_json(path, disk)
            path.with_suffix(".backup.json").write_bytes(path.read_bytes())
            app = main.App.__new__(main.App)
            app.s = monitor.Settings()
            app.root, app.display = Mock(), Mock()
            app._activate_preferences = Mock(return_value=True)
            app._restore_blocked = Mock(return_value=False)
            with patch.object(main, "CONFIG", path), patch("main.messagebox.askyesno", return_value=True):
                app.restore_config(automatic=True)
            self.assertEqual(config_store.read_config_snapshot(path).settings.extra["future_setting"], "keep")
            self.assertTrue(app._activate_preferences.called)
            path.write_bytes(b"not json")
            with self.assertRaises(ValueError) as failed:
                config_store.read_config_snapshot(path)
            path.write_bytes(b'{"future_setting":"other"}')
            with self.assertRaises(config_store.ConfigConflictError):
                config_store.install_backup(path, app.s, disk, expected=failed.exception.revision)
            self.assertIn(b"other", path.read_bytes())

    def test_unknown_coverage_never_means_complete_outage(self):
        partial = quality_feedback.Batch(("google",), 0, 2, 3, 47)
        self.assertEqual((partial.tested, partial.total), (5, 52))
        self.assertTrue(partial.observed_outage)
        self.assertFalse(partial.none_reachable)
        scan = quality_feedback.Scan()
        scan.batches = [partial, quality_feedback.Batch(("codex",), 0, 0, 0, 52)]
        self.assertFalse(scan.review_slot({"google", "codex"}, {}))

    def test_pure_nested_policy_rejects_duplicate_leaf_ownership(self):
        data = {"A": {"type": "Selector", "all": ["B", "C"], "now": "B"},
                "B": {"type": "Selector", "all": ["X"], "now": "X"},
                "C": {"type": "Selector", "all": ["X"], "now": "X"}, "X": {"type": "Vless"}}
        self.assertFalse(flclash_setup._route_selectable(data, "A", "google", {"google": "A"}))

    def test_selection_restore_has_three_real_states(self):
        result = flclash_setup.SelectionRestore
        self.assertEqual({m.value for m in result}, {"no_backup", "restored", "unverified"})
        self.assertFalse(result.UNVERIFIED)
        self.assertIsNot(result.NO_BACKUP, result.RESTORED)

    def test_deadline_bounds_connection_and_cancellation_closes_a_blocking_read(self):
        wait = threading.Event()
        self.addCleanup(wait.set)
        session = Mock()
        def blocked(*args, **kwargs):
            wait.wait(1)
            return Mock(status_code=503)
        session.get.side_effect = blocked
        start = time.monotonic()
        self.assertIsNone(egress_probe.probe_egress(17892, session_factory=lambda: session, timeout=.06))
        self.assertLess(time.monotonic() - start, .7)
        wait.set()
        cancelled, closed = threading.Event(), threading.Event()
        def chunks(**_):
            cancelled.set()
            closed.wait(1)
            yield b'{"ip":"1.1.1.1"}'
        response = Mock(status_code=200)
        response.iter_content.side_effect = chunks
        response.close.side_effect = closed.set
        active = Mock()
        active.get.return_value = response
        self.assertIsNone(egress_probe.probe_egress(17892, session_factory=lambda: active,
                                                  timeout=2, cancelled=cancelled.is_set))
        self.assertTrue(closed.wait(.6))
