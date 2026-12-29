"""Cross the actual startup and daily dispatcher with an in-memory controller."""
from copy import deepcopy
from dataclasses import replace
from queue import Queue
import threading
import time
import unittest
from unittest.mock import Mock, patch

import main
import monitor as m
from flclash_setup import _SelectionOrigin, current_selection_choices
from recovery import StartupRegions
from subscription_summary import StartupProfile
from test_regressions import selector
from test_startup_regions import ControllerFixture, GB, GB2, US, US2, fixture


class SwitchingCross(unittest.TestCase):
    def prepare(self, slot="codex", **options):
        s, data = fixture(slot=slot, enabled=True, auto=True, **options)
        app = self.app = main.App.__new__(main.App)
        self.backend = ControllerFixture(s, data)
        app.s, app.data = s, deepcopy(data)
        app.runtime, app.live_rules = {"mode": "rule"}, self.backend.routes
        app.live_other_target = s.route_bindings["other"]
        app.runtime_loading = app.runtime_busy = app.busy = app.config_read_failed = False
        app.diagnostic_busy = app.diagnostic_repairing = app.egress_busy = False
        app.override_cancel = app._startup_regions = app.pending = None
        app.diagnostic_waiting = False
        app.generation, app.cancel, app.switch_lock = 1, threading.Event(), threading.Lock()
        app.events, app.probe_coordinator = Queue(), m.ProbeCoordinator()
        app.group_retry_until, app.route_next_due = {}, {}
        app.domestic_next_due, app.domestic_retry_until = float("inf"), 0
        app.display, app.summary, app._set_rail_state, app._refresh_home = Mock(), Mock(), Mock(), Mock()
        app.record = Mock()
        app.update_domain_status = Mock()
        app.update_live_route_conflicts()
        self.assertEqual(app.route_evidence[slot].level, "ok")
        self.assertIn(s.group, app.due_groups())
        app.next_node_sync = float("inf")
        app.root, app.group, app.active_page = Mock(), {}, 0
        app.sync_focused_node, app.render = Mock(), Mock()
        app._observe_evidence, app.prune_quality_history = Mock(), Mock()
        app.initial_pools, app.route_results = {}, {}
        app.connection_stale = app._selection_memory_ready = False
        app._selection_authorized = Mock(return_value=True)
        app._remembered_selection_signature = None
        app.quality_signature = ""
        return s.group, data

    def startup(self, saved):
        app = self.app
        group = app.s.group
        profile = StartupProfile(41, (1,), {group: saved})
        app._selection_memory_ready = True
        origin = _SelectionOrigin(None, 41, (1,), app.s.api, b"", profile.selected)
        app.data = main._SelectionSnapshot(deepcopy(self.backend.data), origin)
        now = time.monotonic()
        window = app._startup_regions = StartupRegions(app.s, now - 3, require_profile=True)
        window.record_profile(profile, now - 3)
        for point in (now - 3, now - 2, now):
            window.observe(app.s, app.data, point, app.route_evidence)
        self.assertEqual(window.take(app.s, now, app.route_evidence, {}), (group,))
        return self.tick(startup=True)

    def tick(self, *, preempt=False, **options):
        app = self.app
        group = app.s.group
        if not app.quality_signature:
            app._quality_layout = main.subscription_layout(self.backend.data, app.s.route_bindings)
            app.quality_signature = main.layout_signature(app._quality_layout)
            if not app._selection_memory_ready:
                app.data = deepcopy(self.backend.data)
        origin = getattr(app.data, "origin", None)
        from resident_priority import ClassicScope, endpoint
        scope = (ClassicScope(origin[1], endpoint(app.s), (None, None, (0, *origin[2]), (0,), ()),
                              runtime_digest=b"fixture")
                 if origin else None)
        with patch.object(main, "Controller", self.backend.connect), \
                patch.object(m, "Controller", self.backend.connect), \
                patch.object(main, "selection_origin", return_value=origin), \
                patch("flclash_setup.selection_origin", return_value=origin), \
                patch("source_priority.classic_scope", return_value=scope), \
                patch.object(main, "read_startup_profile", return_value=getattr(app._startup_regions, "profile", None)), \
                patch.object(main, "start_worker", side_effect=lambda fn: fn() or True):
            app.launch_multi(probe_all=False, groups=(group,), **options)
        result = None
        while not app.events.empty():
            event = app.events.get_nowait()
            self.assertNotEqual(event[0], "error", event)
            if event[0] == "multi_result":
                result = event[3][group]
            if event[0] in ("multi_result", "done"):
                with patch.object(main, "remember_current_selections", return_value=True):
                    app.accept(event)
        if preempt:
            self.assertIsNone(result)
        else:
            self.assertIsNotNone(result)
        return result

    def test_healthy_in_region_fallback_survives_first_daily_tick(self):
        for mode in ("稳住 IP", "速度优先", "阈值切换"):
            with self.subTest(mode=mode):
                group, data = self.prepare("other", mode=mode)
                data[group] = selector("自动备用", US2)
                data["自动备用"] = dict(selector(US, GB), type="Fallback")
                self.backend.delays.update({"自动备用": 25, US: 25})
                window = StartupRegions(self.app.s, 0)
                for point in (0, 1, 3, 7, 15, 19):
                    window.observe(self.app.s, data, point, self.app.route_evidence)
                    self.assertNotIn(group, window.pending)
                self.assertFalse(window.active(19))
                result = self.tick()
                self.assertFalse(result.error)
                self.assertEqual(self.backend.writes, [], result)

    def test_fallback_uses_terminal_region_and_speed_margin_without_writing_child(self):
        for leaf, delay, mode, target in (
                (US, 202, "速度优先", None), (US, 203, "速度优先", US2),
                (US, None, "稳住 IP", US2), (GB, 1, "稳住 IP", US2)):
            with self.subTest(leaf=leaf, delay=delay, mode=mode):
                group, data = self.prepare("other", mode=mode)
                data[group] = selector("自动备用", US2)
                data["自动备用"] = dict(selector(US, GB), type="Fallback", now=leaf)
                self.backend.delays["自动备用"] = delay
                result = self.tick()
                self.assertFalse(result.error)
                self.assertEqual(self.backend.writes, [(group, target)] if target else [])
                self.assertEqual(data["自动备用"]["now"], leaf)
                self.assertEqual(self.backend.queries.count((group, "自动备用")), 2 if delay is None else 1)

    def test_fallback_rotation_or_partial_chain_never_authorizes_a_stale_write(self):
        for initial in (GB, "尚未加载", "自动备用"):
            with self.subTest(initial=initial):
                group, data = self.prepare("other", mode="稳住 IP")
                data[group] = selector("自动备用", US2)
                data["自动备用"] = dict(selector(GB, US, "尚未加载", "自动备用"), type="Fallback", now=initial)
                if initial == GB:
                    self.backend.on_probe = lambda: data["自动备用"].update(now=US)
                result = self.tick()
                self.assertIsNone(result.switch)
                self.assertFalse(self.backend.writes)

    def test_failed_fallback_prefers_same_region_even_when_foreign_node_is_faster(self):
        group, data = self.prepare("other", mode="稳住 IP", areas=("美国", "英国"))
        data[group] = selector("自动备用", US2, GB2)
        data["自动备用"] = dict(selector(US, GB), type="Fallback")
        self.backend.delays["自动备用"] = None
        self.assertEqual(self.tick().switch.new, US2)
        self.assertEqual(self.backend.writes, [(group, US2)])

    def test_locked_shared_child_does_not_block_safe_same_region_rescue(self):
        group, data = self.prepare(mode="稳住 IP")
        other = self.app.s.route_bindings["other"]
        data[group] = selector("当前", "共享", "其他节点")
        data[other] = selector("共享")
        data.update({"当前": selector(US), "共享": selector(GB, US2), "其他节点": selector(GB2, "美国 03"),
                     "美国 03": {"type": "Vless"}})
        other_policy = self.app.s.group_policies[other]
        self.app.s = replace(self.app.s, group_policies={
            **self.app.s.group_policies, other: {**other_policy, "pinned_node": GB},
        })
        self.assertEqual(m.nested_node(data, other, self.app.s), GB)
        self.backend.delays.update({US: None, US2: 30, "美国 03": 90})
        result = self.tick()
        self.assertEqual(self.backend.queries.count((group, US)), 2)
        self.assertIn((group, "美国 03"), self.backend.queries)
        self.assertEqual(data["共享"]["now"], GB)
        self.assertEqual(self.backend.writes, [("其他节点", "美国 03"), (group, "其他节点")], result)

    def test_cooled_shared_child_is_skipped_even_in_first_startup_batch(self):
        group, data = self.prepare()
        other = self.app.s.route_bindings["claude"]
        data[group] = selector("当前", "共享", "安全")
        data[other] = selector("共享")
        data.update({"当前": selector(GB), "共享": selector(GB2, US), "安全": selector(US2)})
        self.app.s = replace(self.app.s, route_cooldowns={"claude": time.time() + 120})
        result = self.startup("当前")
        self.assertFalse(result.error)
        self.assertNotIn((group, US), self.backend.queries)
        self.assertEqual(self.backend.writes, [(group, "安全")])
        self.assertEqual(data["共享"]["now"], GB2)

    def test_shared_pin_allows_parent_only_pick_but_never_a_change_under_the_pin(self):
        for selected in (US2, GB):
            with self.subTest(selected=selected):
                group, data = self.prepare(mode="稳住 IP")
                other = self.app.s.route_bindings["other"]
                data[group] = selector("当前", "共享")
                data[other] = selector("共享")
                data.update({"当前": selector(US), "共享": dict(selector(GB, US2), now=selected)})
                self.app.s.group_policies[other]["pinned_node"] = selected
                self.backend.delays[US] = None
                result = self.tick()
                self.assertEqual(self.backend.writes, [(group, "共享")] if selected == US2 else [])
                self.assertEqual(data["共享"]["now"], selected)
                if selected == GB:
                    self.assertIsNone(result.switch)
                    self.assertEqual(result.values, {US: None})
                    self.assertNotIn((group, US2), self.backend.queries)

    def test_late_use_of_shared_child_by_pinned_route_stops_child_write(self):
        group, data = self.prepare()
        other = self.app.s.route_bindings["other"]
        data[group] = selector("当前", "共享")
        data[other] = selector("独立", "共享")
        data.update({"独立": selector(GB), "当前": selector(US), "共享": selector(GB, US2)})
        self.app.s.group_policies[other]["pinned_node"] = GB
        self.backend.delays[US] = None
        self.backend.on_probe = lambda: data[other].update(now="共享")
        result = self.tick()
        self.assertIn("锁定", result.error)
        self.assertFalse(self.backend.writes)

    def test_restart_prefers_verified_manual_branch_when_its_leaf_still_qualifies(self):
        group, data = self.prepare()
        data[group] = selector("临时", "线路一", "其他节点")
        data.update({"临时": selector(GB), "线路一": selector(US), "其他节点": selector(US2)})
        prior = deepcopy(data)
        prior[group]["now"] = "其他节点"
        remembered = current_selection_choices(self.app.s, prior, manual={group: "其他节点"})
        self.assertEqual(remembered[group], "其他节点")
        result = self.startup(remembered[group])
        self.assertFalse(result.error)
        self.assertIn((group, US2), self.backend.queries)
        self.assertEqual(self.backend.writes, [(group, "其他节点")], result)

    def test_inside_restores_only_saved_child_and_never_races_another_branch(self):
        for delay in (120, None):
            with self.subTest(delay=delay):
                group, data = self.prepare()
                data[group] = selector("临时", "记忆", "另一组")
                data.update({"临时": selector(US), "记忆": selector(US2), "另一组": selector("美国 03"),
                             "美国 03": {"type": "Vless"}})
                self.backend.delays.update({US2: delay, "美国 03": 1})
                result = self.startup("记忆")
                self.assertFalse(result.error)
                self.assertEqual(self.backend.queries, [(group, US2)])
                self.assertEqual(self.backend.writes, [(group, "记忆")] if delay else [])
                self.assertEqual(group in self.app.due_groups(), delay is None)

    def test_saved_branch_changed_at_dispatch_is_never_rewritten_from_old_snapshot(self):
        group, data = self.prepare()
        data[group] = selector("临时", "记忆")
        data.update({"临时": selector(GB), "记忆": selector(US2, US)})
        self.backend.on_read = lambda: data["记忆"].update(now=US)
        result = self.startup("记忆")
        self.assertIsNone(result.switch)
        self.assertFalse(self.backend.writes)
        self.assertEqual(data["记忆"]["now"], US)

    def test_saved_branch_cannot_override_measured_region_or_stable_mode(self):
        group, data = self.prepare()
        data[group] = selector("临时", "记忆", "另一组")
        data.update({"临时": selector(GB), "记忆": selector(US2), "另一组": selector(US)})
        data[US2]["_exit"] = ("英国", time.time() + 300)
        self.assertEqual(self.startup("记忆").switch.new, US)
        self.assertNotIn((group, US2), self.backend.queries)
        data[group]["now"] = "另一组"
        data[US2].pop("_exit")
        pool = m.candidate_pool(data, group, m.group_policy(self.app.s, group))
        self.assertEqual(m.startup_pool_state(data, group, pool, "codex", preferred="记忆", mode="稳住 IP"),
                         "inside")

    def test_failed_saved_exit_does_not_postpone_first_current_check(self):
        group, data = self.prepare(now=US, interval=3600)
        data[group]["all"].append("美国 03")
        data["美国 03"] = {"type": "Vless"}
        self.backend.delays.update({US: None, US2: None, "美国 03": 70})
        started = time.monotonic()
        result = self.startup(US2)
        self.assertFalse(result.error)
        self.assertEqual(self.backend.writes, [])
        self.assertEqual(data[group]["now"], US)
        self.assertIn((group, US2), self.backend.queries)
        if (group, US) not in self.backend.queries:
            due = self.app._next_group_due(group)
            self.assertIn(group, self.app.due_groups())
            self.assertEqual(self.tick().switch.new, "美国 03")
            self.assertLess(due - started, 3600, "只测了上次选点，当前出口仍需首次巡检")

    def test_restore_cannot_shorten_controller_backoff_or_existing_daily_deadline(self):
        for limited in (True, False):
            with self.subTest(limited=limited):
                group, _ = self.prepare(now=US, interval=10)
                prior = time.monotonic() + 90
                if not limited:
                    self.app.route_next_due[group] = prior
                self.backend.delays[US2] = m.ProbeUnavailable("限流", 120) if limited else None
                self.startup(US2)
                self.assertFalse(self.backend.writes)
                self.assertGreaterEqual(self.app._next_group_due(group), prior)
                self.assertNotIn(group, self.app.due_groups())

    def test_direct_saved_choice_wins_over_faster_peer(self):
        group, _ = self.prepare()
        result = self.startup(US2)
        self.assertFalse(result.error)
        self.assertEqual(self.backend.writes, [(group, US2)])
        self.assertNotIn((group, GB), self.backend.queries)

    def test_manual_pick_during_probe_reclaims_nested_selector(self):
        group, data = self.prepare(mode="速度优先")
        data[group] = selector("当前", "其他节点")
        data.update({"当前": selector(US), "其他节点": selector(GB, US2)})
        self.backend.delays.update({US: 250, US2: None})
        self.app._leaf_owners = m.nested_leaf_owners(data, group, self.app.s)
        self.app.values = {}
        self.backend.on_probe = lambda: self.app.manual_node(US2)
        self.tick(preempt=True)
        self.assertEqual(self.backend.queries, [(group, US)])
        self.assertEqual(self.backend.writes, [("其他节点", US2), (group, "其他节点")])
        self.assertEqual(self.app.last_launch_kind, "manual")

    def test_single_route_retest_never_probes_or_activates_a_nested_standby(self):
        group, data = self.prepare(mode="速度优先")
        data[group] = selector("当前", "其他节点")
        data.update({"当前": selector(US), "其他节点": selector(GB, US2)})
        self.backend.delays[US] = None
        result = self.tick(allow_switch=False, only_slot="codex")
        self.assertEqual(result.values, {US: None})
        self.assertEqual(self.backend.queries, [(group, US)])
        self.assertFalse(self.backend.writes)
        self.assertIn(group, self.app.due_groups())

    def test_region_edit_does_not_restore_the_old_branch_over_new_candidates(self):
        group, data = self.prepare()
        data[group] = selector("临时", "记忆", "另一组")
        data.update({"临时": selector(GB), "记忆": selector(US2), "另一组": selector(US)})
        profile = StartupProfile(41, (1,), {group: "记忆"})
        origin = _SelectionOrigin(None, 41, (1,), self.app.s.api, b"", profile.selected)
        self.app.data = main._SelectionSnapshot(deepcopy(data), origin)
        self.app._selection_memory_ready = True
        now = time.monotonic()
        window = self.app._startup_regions = StartupRegions(self.app.s, now - 5, on_connect=False)
        window.region_edit(self.app.s, group, now - 5)
        window.record_profile(profile, now - 5)
        for point in (now - 3, now - 2, now):
            window.observe(self.app.s, self.app.data, point, self.app.route_evidence)
        result = self.tick(startup=True)
        self.assertEqual(result.switch.new, US)
        self.assertEqual(self.backend.writes, [(group, "另一组")])

    def test_recovered_speed_candidate_must_meet_margin_on_second_probe(self):
        group, _ = self.prepare(now=US, mode="速度优先")
        self.backend.delays.update({US: 200, US2: None})
        self.assertIsNone(self.tick().values[US2])
        self.backend.queries.clear()

        def readings():
            count = self.backend.queries.count((group, US2))
            self.backend.delays[US2] = 81 if count == 1 else 160

        self.backend.on_probe = readings
        self.assertIsNone(self.tick().switch)
        self.assertEqual(self.backend.queries.count((group, US2)), 2)
        self.assertFalse(self.backend.writes)

    def test_deferred_leaf_is_retried_after_failure_but_pin_and_cooldown_win(self):
        group, data = self.prepare(mode="速度优先")
        data[group] = selector("当前", "其他节点")
        data.update({"当前": selector(US), "其他节点": selector(GB, US2)})
        self.backend.delays.update({US: 250, US2: None})
        for _ in range(2):
            self.assertIsNone(self.tick().values[US2])
        self.backend.delays[US2] = 40
        self.assertNotIn(US2, self.tick().values)
        self.backend.delays[US] = None
        s = self.app.s
        policy = s.group_policies[group]
        for guarded in (replace(s, route_cooldowns={"codex": time.time() + 60}),
                        replace(s, group_policies={**s.group_policies, group: {**policy, "pinned_node": US}})):
            self.app.s = guarded
            self.assertIsNone(self.tick().switch)
            self.assertFalse(self.backend.writes)
        self.app.s = s
        self.assertEqual(self.tick().switch.new, US2)
        self.assertEqual(self.backend.writes, [("其他节点", US2), (group, "其他节点")])
