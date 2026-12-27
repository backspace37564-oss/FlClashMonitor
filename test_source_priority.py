"""Offline source routing and editor tests. Never construct a window or a core."""
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import main
import monitor
import source_priority as priority
from config_store import _encode, restore_candidate
from standalone import engine, policy_scope, poolset
from standalone.backend import Backend
from standalone.source_groups import SourceGroups, group_sources
from standalone.sources import Problem
from subscription_summary import StartupProfile
from test_regressions import selector
from test_startup_regions import ControllerFixture, fixture, US, US2, GB, GB2


class RoutingFixture(ControllerFixture):
    def connect(self, s):
        api = super().connect(s)
        api.independent_controller = self.independent
        api.owner = SimpleNamespace(source_groups=self.groups)
        return api


def controller(*, independent=True, **kwargs):
    settings, data = fixture(**{"enabled": True, "auto": True, **kwargs})
    settings.group_policies[settings.group][priority.FIELD] = [22, 11]
    for name, key in ((US, 11), (US2, 22), (GB, 11), (GB2, 22)):
        data[name][priority.LOCAL_ID] = key
    api = RoutingFixture(settings, data)
    api.independent, api.groups = independent, SourceGroups()
    return api


def catalog():
    rows = [dict(id=key, name="同名来源", number=i, names=[US, GB], blob=str(key))
            for i, key in enumerate((11, 22, 33), start=1)]
    return SimpleNamespace(items=rows, selected=(11, 22, 33), recovery_required=False, revision=7,
                           read=lambda row: (None, b"fixture"), source_groups=SourceGroups(),
                           mix={"ids": [11, 22, 33], "excluded": {"11": [GB]}})


class MonitorPriority(unittest.TestCase):
    def test_unreadable_profile_before_or_after_probes_never_falls_through(self):
        for scopes in ([None, None], [41, None]):
            with self.subTest(scopes=scopes):
                api = controller(independent=False)
                api.data[US2]["provider-name"] = "primary"
                g = api.settings.group
                api.settings.group_policies[g][priority.FIELD] = [priority.provider_key(41, "primary")]
                with patch.object(priority, "classic_scope", side_effect=scopes):
                    api.check(startup=False)
                self.assertFalse(api.writes)

    def test_unidentified_candidate_is_not_a_backup(self):
        for local in (False, True):
            api = controller(independent=local)
            if not local:
                api.settings.group_policies[api.settings.group][priority.FIELD] = [priority.provider_key(41, "demo")]
            del api.data[US][priority.LOCAL_ID if local else "provider-name"]
            api.delays[US2] = None
            with patch.object(priority, "classic_scope", return_value=41):
                api.check(startup=False)
            self.assertFalse(api.writes)
            self.assertNotIn((api.settings.group, US), api.queries)

    def test_foreign_order_does_not_read_classic_profile_in_independent_mode(self):
        api = controller()
        group = api.settings.group
        api.settings.group_policies[group][priority.FIELD] = [priority.provider_key(41, "demo")]
        with patch.object(priority, "classic_scope") as scope:
            api.check(startup=False)
        scope.assert_not_called()
        self.assertEqual(api.writes, [(group, US)])

    def test_fold_migrates_before_poll_and_split_blocks_only_affected_group(self):
        api = controller()
        group, other = api.settings.group, api.settings.known_bindings["google"]
        api.groups.owners = {22: 33}
        api.data[US2][priority.LOCAL_OWNER] = 33
        api.check(startup=False)
        self.assertEqual(api.writes, [(group, US2)])
        raw = api.settings.group_policies[group]
        api.settings.group_policies[group] = priority.migrate(raw, api.groups.owners)
        api.settings.group_policies[other] = dict(raw, source_priority=[11])
        api.data[other] = selector(GB, US, US2)
        api.groups.owners.clear()
        api.data[US2][priority.LOCAL_OWNER] = 22
        api.data[group]["now"] = GB
        api.writes.clear()
        api.check(group, other, startup=False)
        self.assertEqual(api.writes, [(other, US)])
        with self.assertRaisesRegex(Problem, "重新确认"):
            policy_scope.connection_policy(api.settings, group, None, [US, US2], groups=api.groups)
        self.assertTrue(policy_scope.selection_paused(api.settings, group, api.groups))
        self.assertTrue(policy_scope.connection_policy(api.settings, group, US, [US], groups=api.groups))

    def test_priority_threshold_and_unlisted_fallback(self):
        for primary, second, wanted in ((470, 60, US2), (501, 60, US), (None, 60, US), (None, 0, "美国 03")):
            with self.subTest(primary=primary, second=second):
                api = controller()
                group = api.settings.group
                api.data[group]["all"].append("美国 03")
                api.data["美国 03"] = {"type": "Vless", priority.LOCAL_ID: 33}
                api.delays.update({US: second, US2: primary, "美国 03": 2})
                api.check(startup=False)
                self.assertEqual(api.writes, [(group, wanted)])
                self.assertNotIn((group, GB2), api.queries)

    def test_separate_orders_for_shared_nodes(self):
        api = controller()
        a, b = api.settings.group, api.settings.known_bindings["google"]
        api.settings.group_policies[b] = dict(api.settings.group_policies[a], source_priority=[11, 22])
        api.data[b] = selector(GB, US, US2)
        api.check(a, b, startup=False)
        self.assertCountEqual(api.writes, [(a, US2), (b, US)])

    def test_no_failback_even_in_speed_mode(self):
        for mode in monitor.MODES:
            with self.subTest(mode=mode):
                api = controller(now=US, mode=mode)
                api.delays.update({US: 420, US2: 5})
                api.check(startup=False)
                self.assertFalse(api.writes)
                api.delays[US] = None
                api.check(startup=False)
                self.assertEqual(api.writes, [(api.settings.group, US2)])

    def test_measured_area_before_priority_then_fallback(self):
        for startup, ms, wanted in ((True, 310, US), (False, 310, US), (False, 501, US2),
                                    (True, None, US2), (False, None, US2)):
            with self.subTest(startup=startup, ms=ms):
                api = controller()
                api.data[US]["_exit"] = ("美国", time.time() + 300)
                api.delays.update({US: ms, US2: 50})
                api.check(startup=startup)
                self.assertEqual(api.writes, [(api.settings.group, wanted)])

    def test_startup_uses_order_without_enabling_daily_auto(self):
        api = controller(enabled=False, auto=False)
        api.check()
        self.assertEqual(api.writes, [(api.settings.group, US2)])
        api.data[api.settings.group]["now"] = GB
        api.check(startup=False)
        self.assertEqual(len(api.writes), 1)

    def test_pin_pause_manual_cooldown_and_blocked_writes(self):
        for case in ("pinned", "paused", "manual", "cooldown", "blocked", "changed", "failed"):
            with self.subTest(case=case):
                api = controller(pinned=GB if case == "pinned" else "", paused=case == "paused",
                                 auto=case != "manual")
                if case == "cooldown":
                    api.settings = replace(api.settings, route_cooldowns={"codex": time.time() + 60})
                if case == "changed":
                    api.on_probe = lambda: api.data[api.settings.group].update(now=US)
                if case == "failed":
                    api.delays.update({US: 0, US2: None})
                api.check(startup=False, allowed=case != "blocked")
                self.assertFalse(api.writes)

    def test_discard_on_stale_source_or_edited_startup_order(self):
        for case in ("changed", "folded", "reordered"):
            with self.subTest(case=case):
                api = controller()
                if case == "reordered":
                    api.on_probe = lambda: api.settings.group_policies[api.settings.group].update(
                        source_priority=[11, 22])
                else:
                    key = priority.LOCAL_ID if case == "changed" else priority.LOCAL_OWNER
                    api.on_probe = lambda: api.data[US2].update({key: 33})
                api.check(startup=case == "reordered")
                self.assertFalse(api.writes)

    def test_provider_scope_and_profile_change(self):
        for changed in (False, True):
            api = controller(independent=False)
            group = api.settings.group
            api.data[US2]["provider-name"] = "backup"
            api.settings.group_policies[group][priority.FIELD] = [priority.provider_key(41, "backup")]
            with patch.object(priority, "classic_scope", side_effect=[41, 42 if changed else 41]):
                api.check(startup=False)
            self.assertEqual(api.writes, [] if changed else [(group, US2)])

    def test_profile_changed_on_first_second_or_candidate_probe_never_switches(self):
        for phase in (1, 2, 3):
            with self.subTest(phase=phase):
                api = controller(independent=False)
                group = api.settings.group
                api.settings.group_policies[group][priority.FIELD] = [priority.provider_key(41, "backup")]
                api.data[US2]["provider-name"] = "backup"
                api.delays[GB] = None
                active = [41]
                def probe():
                    if len(api.queries) >= phase:
                        active[0] = 42
                api.on_probe = probe
                with patch.object(priority, "classic_scope", side_effect=lambda _: active[0]):
                    api.check(startup=False)
                self.assertEqual(active, [42])
                self.assertFalse(api.writes)

    def test_verified_startup_memory_wins_within_region_tier(self):
        for now, saved_ms, wanted in ((GB, 350, US), (US2, 350, US), (US2, None, None)):
            with self.subTest(now=now, saved_ms=saved_ms):
                api = controller(now=now, auto=False, independent=False)
                group = api.settings.group
                api.data[US2]["provider-name"] = "first"
                api.settings.group_policies[group][priority.FIELD] = [priority.provider_key(41, "first")]
                api.delays[US] = saved_ms
                profile = StartupProfile(41, (1,), {group: US})
                observed = main._SelectionSnapshot(deepcopy(api.data), ("test", 41, (1,)))
                guard = monitor.StartupCheck(observed, time.monotonic() + 15, [group],
                                             lambda: api.settings, profile=profile,
                                             read_profile=lambda: profile, classic_groups=[group])
                with patch.object(priority, "classic_scope", return_value=41):
                    api.check(startup=guard)
                self.assertEqual(api.writes, [(group, wanted)] if wanted else [])


class LocalPriority(unittest.TestCase):
    def test_hot_update_uses_prospective_owner_before_select_and_after_commit(self):
        s = controller().settings
        for group in engine.GROUPS:
            s.group_policies[group].update(regions=["美国"], source_priority=[22, 11])
        store = catalog()
        store.picks = {}
        store.items[1]["provider_key"] = "local"
        store.items[2]["web"] = True
        evidence = {US: "signature-a", GB: "signature-b"}
        store._wg_evidence = {"11": {}, "22": evidence, "33": {}}
        new = dict(store.items[2], blob="new")
        app = SimpleNamespace(independent=True, backend=SimpleNamespace(sources=store))
        self.assertEqual(list(priority.source_options(app, s.group)), [11, 22, 33])
        backend = object.__new__(Backend)
        backend.root, backend.sources, backend.selection_cancel = Path("work"), store, None
        backend.engine_root = backend.root / "sessions" / "11" / "engine"
        second, third = US + " 〔2〕", US + " 〔3〕"
        names = [US, second, third, GB + " 〔2〕", GB + " 〔3〕"]
        live = SimpleNamespace(lock=nullcontext(), settings=s, failed=False,
                               raw=SimpleNamespace(configs=lambda: {"mode": "rule"}))
        selections = dict.fromkeys(engine.GROUPS, US)
        pools = SimpleNamespace(bank="old", revision="old", raw_picks=selections.copy, staged=nullcontext,
                                stage=lambda *_: ("new", names), wire=lambda bank, name: (bank, name))
        def probe(_url, **_kwargs):
            self.assertEqual(core.staged_source_groups.owner(22), 33)
            self.assertEqual(core.source_groups.owner(22), 22)
            return {US: 10, second: 220, third: 140}

        core = backend.core = SimpleNamespace(live=live, pools=pools, settings=s, api=Mock(), state=Mock(),
                                              owned=lambda: True, picks=selections.copy, nodes=names,
                                              expected=[], source_groups=store.source_groups,
                                              delay_map=probe)
        def commit(picks):
            self.assertEqual(picks, dict.fromkeys(engine.GROUPS, third))
            store.items[2] = new
            store._wg_evidence["new"] = evidence
            store.source_groups = group_sources(store.items, store._wg_evidence)

        def choose(_raw, group, name):
            selections[group] = name

        with (patch("standalone.backend.prepare_registry", return_value={}),
              patch("standalone.backend.app_rules.load_registry", return_value={}),
              patch("standalone.backend.app_routes.inspect_live"), patch("standalone.backend.select", choose),
              patch("standalone.source_groups.wg_nodes", return_value=evidence)):
            backend._refresh_selected(new, b"fixture", commit, s)
        self.assertEqual(core.source_groups.owners, store.source_groups.owners)
        self.assertIsNone(core.staged_source_groups)
        self.assertEqual(core.source_owners[second], 33)
        self.assertEqual(core.source_ids[second], 22)
        self.assertEqual(list(priority.source_options(app, s.group)), [11, 33])
        self.assertEqual(core.picks(), dict.fromkeys(engine.GROUPS, third))

    def test_staged_identity_from_real_layout_excludes_unchecked(self):
        store = catalog()
        item, packets = poolset.prepare(store, store.mix)
        physical = policy_scope.target_sources(store, item, packets)
        self.assertEqual(physical, {US: 11, US + " 〔2〕": 22, GB + " 〔2〕": 22,
                                    US + " 〔3〕": 33, GB + " 〔3〕": 33})
        store.source_groups.owners[22] = 11
        owners = policy_scope.source_owners(store, physical)
        self.assertEqual(owners[US + " 〔2〕"], 11)
        self.assertEqual(physical[US + " 〔2〕"], 22)
        with self.assertRaises(Problem):
            policy_scope.target_sources(store, item, packets + packets[:1])
        self.assertEqual(policy_scope.target_sources(store, item, b"fixture"), {US: 11, GB: 11})

    def test_initial_probe_saved_choice_and_pause(self):
        nodes = [US, US2, GB]
        owners = {US: 11, US2: 22, GB: 22}
        policy = dict(mode="阈值切换", regions=["美国"], source_priority=[22, 11])
        self.assertEqual(engine.startup_preference(policy, nodes, None, US, sources=owners), US2)
        self.assertEqual(engine.startup_preference(policy, nodes, US, US2, sources=owners), US)
        self.assertEqual(engine.startup_preference(dict(policy, pinned_node=US), nodes, None, US2,
                                                   sources=owners), US)
        def choose(saved, primary=310, paused=False):
            return engine.connection_choice(nodes, ["美国"], {}, saved, paused=paused,
                                            delays={US: 50, US2: primary, GB: 2},
                                            source_order=[22, 11], sources=owners)
        self.assertEqual(choose(None), US2)
        self.assertEqual(choose(US), US)
        self.assertEqual(choose(US2, None), US)
        self.assertIsNone(choose(US2, None, paused=True))

    def test_offline_preselection_invalidated_only_for_changed_group(self):
        backend = object.__new__(Backend)
        backend.sources = catalog()
        backend._selection_epoch = object()
        s = controller().settings
        first, other = s.group, s.known_bindings["google"]
        old = backend.preselection_stamp(s, first), backend.preselection_stamp(s, other)
        s.group_policies[first][priority.FIELD].reverse()
        self.assertNotEqual(old[0], backend.preselection_stamp(s, first))
        self.assertEqual(old[1], backend.preselection_stamp(s, other))

    def test_cooldown_requires_previous_eligible_exit(self):
        s = replace(controller().settings, route_cooldowns={"codex": time.time() + 300})
        self.assertTrue(policy_scope.selection_paused(s, s.group))
        self.assertFalse(policy_scope.selection_paused(s, s.known_bindings["google"]))
        for saved in (None, GB, US2):
            with self.assertRaises(Problem):
                policy_scope.connection_policy(s, s.group, saved, [US, GB])
        self.assertTrue(policy_scope.connection_policy(s, s.group, US, [US]))

    def test_backend_connection_confirms_group_picks_before_remembering(self):
        store = catalog()
        store.active = store.items[0]
        store.remember = Mock()
        s = controller().settings
        other = s.known_bindings["google"]
        for g in engine.GROUPS:
            s.group_policies[g].update(regions=["美国"], source_priority=[22, 11])
        store.mix["picks"] = {other: US}
        backend = object.__new__(Backend)
        backend.sources, backend.core, backend.selection_cancel = store, None, None
        backend.root = Path("work")
        second, third = US + " 〔2〕", US + " 〔3〕"
        names = (US, second, GB + " 〔2〕", third, GB + " 〔3〕")
        picks = {g: US for g in engine.GROUPS}
        core = SimpleNamespace(settings=s, pools=SimpleNamespace(), nodes=names, start=Mock(), close=Mock(),
                               owned=lambda: True, picks=picks.copy, choose=picks.__setitem__,
                               delay_map=lambda _: {US: 52, second: 310, third: 3},
                               api=SimpleNamespace(proxies=lambda: {g: {"now": n, "all": names}
                                                                    for g, n in picks.items()}))
        with patch("standalone.backend.Core", return_value=core), patch("standalone.takeover.Capture"):
            backend._connect(s, dedicated=True)
        self.assertEqual(core.source_ids[second], 22)
        store.remember.assert_called_once_with({g: US if g == other else second for g in engine.GROUPS})


class PriorityConfiguration(unittest.TestCase):
    def test_owner_collisions_preserve_earliest_rank_and_persist_proof(self):
        for original, expected in (([22, 11], [33, 11]), ([22, 11, 33], [33, 11]),
                                   ([11, 33, 22], [11, 33]), ([22, 44, 11], [33, 11])):
            with self.subTest(order=original):
                policy = {priority.FIELD: original}
                owners = {22: 33, 44: 33}
                revised = priority.migrate(policy, owners)
                self.assertEqual(revised[priority.FIELD], expected)
                self.assertEqual(revised[priority.FOLDS], [[22, 33], [44, 33]])
                self.assertEqual(priority.migrate(revised, owners), revised)
                self.assertTrue(priority.resolve(revised, True, {22: 33}).blocked)
                self.assertTrue(priority.resolve(revised, True, {22: 11, 44: 33}).blocked)

    def test_migration_writes_once_and_skips_busy_and_manual_display_groups(self):
        s = controller().settings
        store = catalog()
        store.items[1]["display_parent"] = 33
        app = SimpleNamespace(s=s, independent=True, backend=SimpleNamespace(sources=store), busy=False)
        def save(**updates):
            app.s = monitor.validated(replace(app.s, **updates))
            return True
        app.save = Mock(side_effect=save)
        self.assertFalse(priority.save_verified_folds(app))
        store.source_groups.owners[22] = 33
        app.busy = True
        self.assertFalse(priority.save_verified_folds(app))
        app.busy = False
        self.assertTrue(priority.save_verified_folds(app))
        self.assertFalse(priority.save_verified_folds(app))
        app.save.assert_called_once()
        restored = restore_candidate(monitor.Settings(), _encode(app.s))
        policy = restored.group_policies[s.group]
        self.assertEqual(policy[priority.FIELD], [33, 11])
        self.assertTrue(priority.resolve(policy, True, {}).blocked)
        self.assertFalse(priority.resolve({**policy, priority.FOLDS: []}, True, {}).blocked)

    def test_separate_mode_round_trips_and_foreign_restore(self):
        s = controller().settings
        key = priority.provider_key(41, "primary")
        other = deepcopy(s)
        other.group_policies[s.group][priority.FIELD] = [key]
        local_bytes, classic_bytes = _encode(s), _encode(other)
        for payload, expected in ((local_bytes, [22, 11]), (classic_bytes, [key]), (local_bytes, [22, 11])):
            restored = restore_candidate(monitor.Settings(), payload)
            self.assertEqual(restored.group_policies[s.group][priority.FIELD], expected)
        revised, note = policy_scope.plan_restore(s, other, catalog())
        self.assertIn(s.group, note)
        self.assertEqual(revised.group_policies[s.group][priority.FIELD], [22, 11])
        self.assertFalse(priority.resolve(s.group_policies[s.group], False).order)

    def test_source_priority_round_trip_and_missing_catalog_entry(self):
        s = controller().settings
        restored = restore_candidate(monitor.Settings(), _encode(s))
        self.assertEqual(restored.group_policies[s.group][priority.FIELD], [22, 11])
        store = catalog()
        store.items.pop(1)
        store.selected = (11, 33)
        revised, note = policy_scope.plan_restore(s, restored, store)
        self.assertEqual(revised.group_policies[s.group][priority.FIELD], [11])
        self.assertIn(s.group, note)
        self.assertEqual(s.group_policies[s.group][priority.FIELD], [22, 11])

    def test_removed_parent_in_backup_cannot_silently_redirect_to_child(self):
        s = controller().settings
        s.group_policies[s.group] = priority.migrate(s.group_policies[s.group], {22: 33})
        store = catalog()
        store.items.pop()
        store.selected = (11, 22)
        restored, note = policy_scope.plan_restore(s, deepcopy(s), store)
        self.assertIn("重新确认", note)
        self.assertTrue(priority.resolve(restored.group_policies[s.group], True, {}).blocked)

    def test_invalid_fold_proof_rejected_at_load(self):
        for pairs in (None, "22", [[22, True]], [[22, 22]], [[22]], [[22, 11], [22, 33]]):
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                monitor.load_settings({"group_policies": {"test": {priority.FOLDS: pairs}}})

    def test_orders_reject_ambiguous_ids_and_secrets(self):
        key = priority.provider_key(41, "test")
        self.assertNotEqual(key, priority.provider_key(42, "test"))
        for bad in (None, 11, [True], [0], [-2], [22, 22], [11, key], ["https://example.invalid/key"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                monitor.load_settings({"group_policies": {"test": {priority.FIELD: bad}}})

    def test_editor_reorders_without_changing_selected_sources(self):
        allowed = (11, 22, 33)
        order = priority.edit_order([11], "append", 22, allowed)
        order = priority.edit_order(order, "first", 33, allowed)
        self.assertEqual(order, [33, 11, 22])
        self.assertEqual(priority.edit_order(order, "up", 22, allowed), [33, 22, 11])
        self.assertEqual(priority.edit_order(order, "remove", 33, (11, 22)), [11, 22])
        self.assertEqual(priority.edit_order(order, "reset", None, ()), [])
        with self.assertRaises(ValueError):
            priority.edit_order(order, "first", 44, allowed)

    def test_folded_ids_and_stale_panel_do_not_retarget_group(self):
        store = catalog()
        store.source_groups.owners[22] = 11
        store.selected = (22, 33)
        s = controller(pinned=US).settings
        app = SimpleNamespace(s=s, independent=True, backend=SimpleNamespace(sources=store),
                              save=Mock(return_value=True), display=Mock())
        self.assertEqual(list(priority.source_options(app, s.group)), [11, 33])
        panel = object.__new__(priority.SourcePriorityPanel)
        panel.app, panel.group, panel.refresh = app, lambda: app.s.group, Mock()
        panel.on_saved = Mock()
        panel.stamp = panel._state()
        panel._keys, panel.combo = (11, 33), Mock()
        panel.combo.current.return_value = 1
        panel._edit("first")
        policies = app.save.call_args.kwargs["group_policies"]
        self.assertEqual(policies[s.group][priority.FIELD], [33, 11])
        self.assertEqual(policies[s.group][priority.FOLDS], [[22, 11]])
        self.assertEqual(policies[s.group]["pinned_node"], US)
        self.assertEqual(s.group_policies[s.group][priority.FIELD], [22, 11])
        app.busy, app.last_launch_kind = True, "manual"
        panel._edit("first")
        app.busy = False
        app.s = replace(s, group=s.known_bindings["google"])
        panel._edit("first")
        app.save.assert_called_once()
        panel.on_saved.assert_called_once()

    def test_classic_provider_display_and_identity_are_scoped(self):
        api = controller()
        api.data[US2]["provider-name"] = "https://example.invalid/token"
        app = SimpleNamespace(s=api.settings, independent=False,
                              data=main._SelectionSnapshot(api.data, ("profile", 41, (1,))))
        options = priority.source_options(app, app.s.group)
        self.assertEqual(set(options), {priority.provider_key(41, "demo"),
                                        priority.provider_key(41, "https://example.invalid/token")})
        self.assertNotIn("token", str(options))
        app.connection_stale = True
        self.assertFalse(priority.source_options(app, app.s.group))


if __name__ == "__main__":
    unittest.main()
