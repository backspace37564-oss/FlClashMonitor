"""Pure monitor decisions. No Tk root, controller transport, files or live settings."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import monitor as m
from quality import ProbeResult, QualityStore, node_fingerprint, subscription_signature
from switching import SwitchingState


G = m.DEFAULT_ROUTE_BINDINGS["codex"]
E, A, B, C = "日本 E", "日本 A", "日本 B", "美国 C"
URL = "https://probe.invalid/path?q=1"


def selector(*nodes):
    return dict(type="Selector", now=nodes[0], all=list(nodes))


def settings(**options):
    policy = dict(monitor_enabled=True, auto_switch_enabled=True, regions=["日本", "美国"],
                  mode="速度优先", speed_delta=80, threshold=500, probe_url=URL)
    return m.Settings(group=G, group_policies={G: {**policy, **options}})


class AutomaticSwitching(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.state = SwitchingState(lambda: self.now, lambda: 100000 + self.now)
        self.data = {n: {"type": "Vless", "id": n} for n in (E, A, B, C)}
        self.data[G] = selector(E, A, B, C)
        self.owner = None
        self.groups = (G,)
        self.begin = {}

    def tick(self, readings, s=None, *, commit=True, valid=lambda: True, probe_all=False,
             expect_error=False, on_progress=None, **options):
        self.calls = []
        self.writes = []
        self.progress = []
        before = deepcopy(self.data)
        live = deepcopy(before)
        session = self.state.begin(**self.begin)

        def controller(scoped):
            def delay(node):
                self.calls.append(node)
                value = readings.get(node, 400)
                if isinstance(value, list):
                    value = value.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value

            def delay_result(node):
                value = delay(node)
                if isinstance(value, ProbeResult):
                    return value
                return ProbeResult("timeout" if value is None else "success", value, "node", scoped.url)

            def switch(node):
                self.writes.append((scoped.group, node))
                live[scoped.group]["now"] = node

            return SimpleNamespace(s=scoped, owner=self.owner, independent_controller=self.owner is not None,
                                   delay=delay, delay_result=delay_result, switch=switch, proxies=lambda: deepcopy(live))

        with patch.object(m, "Controller", controller):
            raw = m.check_groups(s or settings(), self.groups, before, valid, on_progress or self.progress.append,
                                 probe_all=probe_all, switching=session, **options)
        self.results = m.checked_group_results(before, live, raw)
        self.session = session
        if not expect_error:
            self.assertFalse([r.error for r in self.results.values() if r.error])
        if commit:
            self.assertTrue(session.commit(self.results))
        return self.results[self.groups[0]]

    def park(self, *names, s=None):
        for _ in range(2):
            out = self.tick({E: 200, **dict.fromkeys(names, None)}, s)
            self.assertIsNone(out.switch)
            self.assertTrue(set(names) <= set(self.calls))

    def test_skip_backoff_expiry_then_recover(self):
        self.park(A)
        for delay in (120, 240, 480, 600, 600):
            self.now += delay - 1
            self.assertNotIn(A, self.tick({E: 200, A: 1}).values)
            self.now += 1
            self.assertIsNone(self.tick({E: 200, A: None}).values[A])
        self.now += 600
        self.tick({E: 200, A: 190})
        self.assertEqual(self.calls.count(A), 1)
        self.tick({E: 200, A: 89})
        self.assertEqual(self.calls.count(A), 1)
        self.assertEqual(self.writes, [(G, A)])

    def test_recovery_must_reach_user_margin_twice(self):
        for second, target in ((None, E), (121, E), (120, A), (85, A)):
            with self.subTest(second=second):
                self.state = SwitchingState()
                self.tick({E: 200, A: None})
                out = self.tick({E: 200, A: [81, second]})
                self.assertEqual(out.current, target)
                self.assertEqual(Counter(self.calls), Counter((E, A, A, B, C)))
                if target == A:
                    self.assertEqual(out.switch.new_delay, second)
                    self.assertIn("复测", out.switch.reason)

    def test_rerank_slower_confirmation_and_limit_extra_requests(self):
        self.park(A, B)
        self.now += 120
        out = self.tick({E: 300, A: [10, 130], B: 20, C: 90})
        self.assertEqual(out.current, C)
        self.assertEqual(Counter(self.calls), Counter((E, A, A, B, C)))
        self.assertEqual(self.writes, [(G, C)])

    def test_first_measurement_below_margin_or_tie_needs_no_retry(self):
        self.tick({E: 200, A: None})
        self.assertIsNone(self.tick({E: 200, A: 121}).switch)
        self.assertEqual(self.calls.count(A), 1)
        self.tick({E: 200, A: None})
        self.assertIsNone(self.tick({E: 200, A: 200}, settings(speed_delta=0)).switch)
        self.assertEqual(self.calls.count(A), 1)

    def test_no_healthy_exit_uses_deferred_immediately_even_when_only_one_is_left(self):
        self.park(A, B, C)
        out = self.tick({E: None, A: None, B: 456, C: None})
        self.assertEqual(out.current, B)
        self.assertEqual(Counter(self.calls), Counter((E, E, A, B, C)))
        self.data[G]["now"] = A
        out = self.tick({A: [None, 155], B: 180})
        self.assertEqual(self.calls.count(A), 2)
        self.assertIsNone(out.switch)

    def test_current_retry_counts_as_one_round_and_threshold_is_not_failure(self):
        self.tick({E: None, A: 150})
        self.data[G]["now"] = A
        self.assertIn(E, self.tick({A: 150, E: 200}).values)
        for _ in range(2):
            self.tick({A: None, E: 501, C: 250}, settings(mode="阈值切换"))
        self.assertIn(E, self.tick({A: 180, E: 200}).values)

    def test_fault_uses_healthy_equal_tier_before_deferred(self):
        self.park(A)
        out = self.tick({E: None, A: 11, B: 499, C: 501}, settings(mode="阈值切换"))
        self.assertEqual(out.current, B)
        self.assertNotIn(A, self.calls)

    def test_stable_prefers_deferred_local_before_measured_remote(self):
        self.data[C]["_exit"] = ("美国", time.time() + 600)
        self.park(A)
        out = self.tick({E: None, B: None, A: 388, C: 30}, settings(mode="稳住 IP"))
        self.assertEqual(out.current, A)
        self.assertEqual(self.calls.count(A), 1)
        out = self.tick({E: None, B: None, A: None, C: 30}, settings(mode="稳住 IP"))
        self.assertEqual(out.current, C)

    def test_measured_tier_restored_and_wrong_region_never_returned(self):
        self.data[A]["_exit"] = ("日本", time.time() + 600)
        self.data[B]["_exit"] = ("英国", time.time() + 600)
        self.park(A)
        out = self.tick({E: None, A: 388, B: 1, C: 30})
        self.assertEqual(out.current, A)
        self.assertNotIn(B, self.calls)

    def test_source_tier_precedes_latency_no_failback_while_healthy(self):
        self.owner = SimpleNamespace(source_groups=None)
        for n in (E, A, B, C):
            self.data[n]["rw-source-id"] = 1 if n == A else 2
        s = settings(source_priority=[1, 2])
        self.park(A, s=s)
        out = self.tick({E: None, A: 388, B: 40}, s)
        self.assertEqual(out.current, A)
        out = self.tick({E: 200, A: 1, B: 175}, s)
        self.assertIsNone(out.switch)

    def test_empty_region_and_outside_region(self):
        self.park(A)
        out = self.tick({E: 20, A: 300}, settings(regions=[]))
        self.assertIsNone(out.switch)
        self.assertNotIn(A, self.calls)
        self.data[G]["now"] = C
        out = self.tick({E: None, A: 400, B: None, C: 1}, settings(regions=["日本"]))
        self.assertEqual(out.current, A)
        self.assertEqual(self.calls.count(A), 1)

    def test_nested_leaves_use_parent_scope_and_confirm_both_writes(self):
        self.data.update({G: selector("active", "spare"), "active": selector(E), "spare": selector(B, A)})
        self.park(A)
        self.assertNotIn(A, self.tick({E: 300, A: 20}).values)
        out = self.tick({E: None, A: 190, B: None})
        self.assertEqual(self.writes, [("spare", A), (G, "spare")])
        self.assertEqual((out.current, out.switch.new), ("spare", A))

    def test_retest_manual_pause_pin_and_startup_bypass_deferral(self):
        self.park(A)
        for s, kwargs in ((settings(), dict(allow_switch=False, probe_all=True)),
                          (settings(), dict(allow_switch=False)),
                          (settings(auto_switch_enabled=False), {}),
                          (settings(pinned_node=E), {}), (replace(settings(), paused=True), {})):
            out = self.tick({E: 300, A: 10}, s, **kwargs)
            self.assertEqual(out.values[A], 10)
            self.assertIsNone(out.switch)
            self.assertEqual(self.calls.count(A), 1)
        self.tick({E: None}, current_only=True, allow_switch=False)
        self.assertEqual(self.calls, [E])
        self.assertNotIn(A, self.tick({E: 300, A: 10}).values)
        self.data[G]["now"] = C
        s = settings(regions=["日本"])
        startup = m.StartupCheck(self.data, time.monotonic() + 60, [G], lambda: s)
        self.assertEqual(self.tick({A: 3}, s, startup=startup, before_switch=lambda api: None).current, A)
        self.assertNotIn(C, self.calls)

    def test_reliability_manual_check_still_only_sees_current(self):
        for slot in ("claude", "muse"):
            route = m.DEFAULT_ROUTE_BINDINGS[slot]
            self.groups = (route,)
            self.data[route] = selector(E, A)
            s = m.Settings(group=route, group_policies={route: {"regions": ["日本"], "mode": "速度优先"}})
            self.tick({E: 200, A: 10}, s, probe_all=True, allow_switch=False)
            self.assertEqual(self.calls, [E])
            self.assertFalse(self.writes)

    def test_same_machine_pair_skips_speed_and_never_uses_third_exit(self):
        tag = "a" * 64
        pair = {E: SimpleNamespace(other=A, tag=tag, side="A"), A: SimpleNamespace(other=E, tag=tag, side="B")}
        self.owner = SimpleNamespace(session_pairs=pair, source_groups=None)
        self.park(A)
        s = settings(ssh_pair=tag)
        self.tick({E: 400, A: 1}, s)
        self.assertEqual(self.calls, [E])
        self.assertEqual(self.tick({E: None, A: 350, B: 5}, s).current, A)
        self.assertEqual(self.calls, [E, E, A])

    def test_same_name_new_id_target_threshold_and_usage_have_independent_state(self):
        self.park(A)
        for s in (settings(probe_url=URL + "0"), settings(threshold=550), replace(settings(), secret="new")):
            self.assertEqual(self.tick({E: 200, A: 50}, s).current, A)
            self.assertEqual(self.calls.count(A), 1)
        other = m.DEFAULT_ROUTE_BINDINGS["google"]
        self.data[other] = selector(E, A)
        self.groups = (G, other)
        s = settings()
        s.group_policies[other] = s.group_policies[G].copy()
        self.tick({E: 200, A: 50}, s)
        self.assertNotIn(A, self.results[G].values)
        self.assertEqual(self.results[other].current, A)
        self.groups = (G,)
        self.data[A]["id"] = "replacement"
        self.assertEqual(self.tick({E: 200, A: 50}).current, A)
        self.assertEqual(self.calls.count(A), 1)

    def test_canceled_replaced_or_invalid_results_do_not_accumulate(self):
        active = [True]
        self.tick({E: 200, A: None}, valid=lambda: active[0], commit=False)
        active[0] = False
        self.session.commit(self.results)
        self.tick({E: 200, A: None}, commit=False)
        old, results = self.session, self.results
        self.tick({E: 200, A: None}, commit=False)
        self.assertFalse(old.commit(results))
        self.session.commit({G: self.results[G]._replace(error="过期")})
        self.tick({E: 200, A: m.ProbeUnavailable("限流", 60)}, expect_error=True)
        self.assertEqual(self.results[G].retry_after, 60)
        self.tick({E: 200, A: 30})
        self.assertEqual(self.calls.count(A), 1)
        self.assertEqual(self.writes, [(G, A)])

    def test_verified_copies_retry_once_and_fan_out(self):
        self.owner = SimpleNamespace(source_groups=None)
        with patch.object(m.probe_copies, "runtime_keys", return_value={A: (1, "a"), B: (1, "a")}):
            self.tick({E: 200, A: None})
            out = self.tick({E: 200, A: [20, None]})
            self.assertEqual((out.values[A], out.values[B]), (None, None))
            self.assertEqual(Counter(self.calls), Counter((E, A, A, C)))
            self.assertIsNone(out.switch)
            self.assertNotIn(B, self.tick({E: 200, A: 1}).values)

    def test_cooldown_and_write_fence_still_win_during_recovery(self):
        self.tick({E: 200, A: None})
        cold = replace(settings(), route_cooldowns={"codex": time.time() + 60})
        self.assertIsNone(self.tick({E: 200, A: 10}, cold).switch)
        self.assertEqual(self.calls.count(A), 1)
        out = self.tick({E: 200, A: [80, 90]}, write_valid=lambda: False, expect_error=True)
        self.assertIn("设置", out.error)
        self.assertEqual(self.calls.count(A), 2)
        self.assertFalse(self.writes)
        self.assertEqual(self.tick({E: 200, A: [80, None], B: 100}).current, B)
        self.assertEqual(self.writes, [(G, B)])

    def test_shared_probe_across_routes_counts_one_failure_per_round(self):
        other = m.DEFAULT_ROUTE_BINDINGS["google"]
        self.data[other] = selector(E, A, B)
        self.groups = (G, other)
        self.owner = SimpleNamespace(source_groups=None)
        s = settings()
        s.group_policies[other] = s.group_policies[G].copy()
        with patch.object(m.probe_copies, "runtime_keys", return_value={A: (1, "a"), B: (1, "a")}):
            for _ in range(2):
                self.tick({E: 200, A: None}, s)
                self.assertEqual(self.calls.count(A), 1)
                self.assertTrue(all(r.values[B] is None for r in self.results.values()))
            self.tick({E: 200, A: 50}, s)
            self.assertNotIn(A, self.calls)
            self.now += 120
            self.tick({E: 200, A: [50, 65]}, s)
            self.assertEqual(self.calls.count(A), 2)
            self.assertTrue(all(r.current == A for r in self.results.values()))

    def test_old_failure_is_forgotten_and_changed_subscription_is_independent(self):
        self.park(A)
        self.begin = {"signature": "different"}
        self.assertEqual(self.tick({E: 200, A: 50}).current, A)
        self.assertEqual(self.calls.count(A), 1)
        self.begin = {}
        self.now += 901
        self.assertEqual(self.tick({E: 200, A: 50}).current, A)
        self.assertEqual(self.calls.count(A), 1)

    def test_inconclusive_or_wrong_target_never_counts_as_failure(self):
        for status in ("cancelled", "skipped", "throttled", "unknown", "success", "failed"):
            with self.subTest(status=status):
                sample = ProbeResult(status, None, "node", URL + "x" if status == "failed" else URL)
                out = self.tick({E: 200, A: sample}, expect_error=True)
                self.assertTrue(out.error)
                self.assertFalse(out.values)
                self.assertFalse(self.writes)
        self.assertEqual(self.tick({E: 200, A: 30}).current, A)
        self.assertEqual(self.calls.count(A), 1)

    def test_unmeasured_none_cannot_create_evidence_at_commit(self):
        for _ in range(2):
            out = self.tick({E: 200}, settings(mode="阈值切换"), commit=False)
            self.assertNotIn(A, self.calls)
            self.session.commit({G: out._replace(values={**out.values, A: None})})
        self.assertEqual(self.tick({E: 200, A: 30}).current, A)
        self.assertEqual(self.calls.count(A), 1)

    def test_slow_current_then_timeout_is_not_two_confirmed_failures(self):
        for _ in range(2):
            self.tick({E: [501, None], A: 200}, settings(mode="阈值切换"))
        self.data[G]["now"] = A
        self.assertEqual(self.tick({A: 200, E: 30}).current, E)
        self.assertEqual(self.calls.count(E), 1)

    def test_two_negative_rounds_and_all_deferred_still_probe_entire_pool(self):
        self.park(A, B, C)
        out = self.tick(dict.fromkeys((E, A, B, C), ProbeResult("failed", None, "node", URL)))
        self.assertFalse(self.writes)
        self.assertEqual(out.current, E)
        self.assertEqual(out.values, dict.fromkeys((E, A, B, C)))
        self.assertEqual(Counter(self.calls), Counter((E, E, A, B, C)))
        self.assertIn("均未测通", self.progress[-1])

    def test_late_group_reuses_first_and_distinct_second_request(self):
        other = m.DEFAULT_ROUTE_BINDINGS["google"]
        self.groups = (G, other)
        self.data[other] = selector(E, A)
        s = settings()
        s.group_policies[other] = s.group_policies[G].copy()
        self.tick({E: 200, A: None}, s, max_workers=1)
        coordinator = m.ProbeCoordinator()
        with patch.object(coordinator, "delay", wraps=coordinator.delay) as joined:
            self.tick({E: 200, A: [27, None]}, s, coordinator=coordinator, max_workers=1)
        self.assertEqual(sum(c.args[1] == A for c in joined.call_args_list), 1)
        self.assertEqual(self.calls.count(A), 2)
        self.assertTrue(all(r.values[A] is None and not r.switch for r in self.results.values()))

    def test_cancellation_at_recheck_skips_second_request_and_write(self):
        self.tick({E: 200, A: None})
        active = [True]

        def cancel(message):
            if "复核" in message:
                active[0] = False

        self.tick({E: 200, A: 30}, valid=lambda: active[0], on_progress=cancel)
        self.assertFalse(active[0])
        self.assertEqual(self.calls.count(A), 1)
        self.assertFalse(self.writes)
        self.tick({E: 200, A: [30, None]})
        self.assertEqual(self.calls.count(A), 2)
        self.assertFalse(self.writes)

    def test_relapse_after_rescue_increases_backoff_but_success_clears_it(self):
        self.park(A, B, C)
        self.assertEqual(self.tick({E: None, A: 150, B: None, C: None}).current, A)
        self.data[G]["now"] = A
        self.now += 60
        self.assertEqual(self.tick({A: None, E: 200, B: None, C: None}).current, E)
        self.data[G]["now"] = E
        self.now += 239
        self.assertNotIn(A, self.tick({E: 200, A: 80}).values)
        self.now += 1
        self.assertEqual(self.tick({E: 200, A: [80, 100]}).current, A)
        self.data[G]["now"] = A
        self.tick({A: 100, E: 200})
        self.tick({A: None, E: 200})
        self.data[G]["now"] = E
        self.assertIn(A, self.tick({E: 200, A: 170}).values)

    def test_history_only_confirms_same_identity_target_and_fresh_signature(self):
        store = QualityStore("unused.json")
        s = settings()
        signature = subscription_signature(self.data, s.route_bindings)
        self.begin = dict(history=store, signature=signature)
        for delay in (None, 81):
            with patch("quality.time.time", return_value=99990 if delay else 99980):
                store.record("codex", "", A, URL, ProbeResult("success" if delay else "timeout", delay, "node", URL),
                             signature, node_fingerprint(self.data[A]))
        for change in ("url", "id", "layout", "stale", "same"):
            with self.subTest(change=change):
                self.now = 8000 if change == "stale" else 0
                self.data[A]["id"] = "new" if change == "id" else A
                self.data[G] = selector(E, A, B) if change == "layout" else selector(E, A, B, C)
                out = self.tick({E: 200, A: [81, None]}, settings(probe_url=URL + "x") if change == "url" else s,
                                commit=False)
                self.assertEqual(out.current, E if change == "same" else A)
                self.assertEqual(self.calls.count(A), 2 if change == "same" else 1)


if __name__ == "__main__":
    unittest.main()
