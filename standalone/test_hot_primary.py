"""Run Backend.use and its staged publication against in-memory selector readbacks."""
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import PurePath
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from monitor import DEFAULT_ROUTE_BINDINGS, Settings, route_cooldown_remaining
from . import backend
from .policy_scope import GROUPS, selection_paused, target_sources
from .poolset import prepare
from .preflight import ManualSwitchRequired
from .resident import plan_key
from .session_pairs import discover
from .sources import Problem
from .test_resident import Catalog, VPS


CLAUDE = DEFAULT_ROUTE_BINDINGS['claude']
CODEX = DEFAULT_ROUTE_BINDINGS['codex']
CHECK = 'https://check.invalid/204'
LIMIT = {'claude': 4102444800, 'claude:kind': 'rate_limit'}


class HotPrimary(unittest.TestCase):
    def setUp(self):
        self.store = Catalog()
        self.app = app = backend.Backend.__new__(backend.Backend)
        app.sources, app.core, app.root = self.store, None, PurePath('memory')
        app.engine_root = app.root/'sessions'/'1'/'engine'
        self.settings = Settings(url=CHECK, route_cooldowns=dict(LIMIT))
        self.delays = {'Tokyo-A': 10, 'Tokyo-B': 70, VPS: 45}
        self.probes = []
        self.writes = []

    def attach(self, *, resident=True, chosen='Tokyo-B', pair=False):
        if resident:
            self.app.set_resident(self.store.row(3), True, self.settings, expected=self.store.revision)
        active = dict.fromkeys(GROUPS, 'Tokyo-B')
        active[CLAUDE] = chosen
        pairs = {}
        if pair:
            active[CODEX] = VPS
            item, packets = prepare(self.store, self.store.mix)
            pairs = discover(item, packets, target_sources(self.store, item, packets), self.store.items)
            policy = dict(ssh_pair=pairs[VPS].tag, regions=['日本'], monitor_enabled=True,
                          auto_switch_enabled=True, probe_url='https://api.anthropic.com/check')
            self.settings = replace(self.settings, group_policies={CODEX: policy})
        self.store.remember(active)
        self.before = deepcopy(self.store.data)
        self.selected = active.copy()

        def select(raw, group, name):
            self.writes.append((group, name))
            self.selected[group] = name

        def measure(url, *, names, bank):
            self.probes.append(url)
            return {n: self.delays[n] for n in names if n in self.delays}

        pools = SimpleNamespace(bank='old', revision='old', staged=nullcontext,
                                stage=lambda raw, names: ('new', tuple(names)),
                                wire=lambda bank, name: (bank, name), raw_picks=self.selected.copy)
        live = SimpleNamespace(settings=self.settings, failed=False, lock=RLock(), files=(),
                               raw=SimpleNamespace(configs=lambda: {'mode': 'rule'}),
                               activate=lambda path, app: None, make_rules=lambda settings, app: ((), ()))
        self.app.core = SimpleNamespace(live=live, pools=pools, settings=self.settings, api=object(),
                                        state=dict, owned=lambda: True, picks=self.selected.copy,
                                        nodes=tuple(active.values()), expected=(), delay_map=measure,
                                        session_pairs=pairs, health_unreported=(), health_summary=None)
        self.enterContext(patch.object(backend, 'prepare_registry', return_value={}))
        self.enterContext(patch.object(backend.app_rules, 'load_registry', return_value={}))
        self.enterContext(patch.object(backend.app_routes, 'inspect_live'))
        self.enterContext(patch.object(backend, 'select', select))

    def switch(self, **options):
        self.app.use(self.store.row(2), self.settings, **options)

    def temporary_resident(self):
        self.settings = Settings(url=CHECK)
        self.app.mix_sources([1, 3], {'3': ['US']}, self.settings)
        self.app.set_resident(self.store.row(3), True, self.settings, expected=self.store.revision)
        self.store.remember({CLAUDE: 'Tokyo-B 〔3〕'})
        self.app.use(self.store.row(3), self.settings, keep_residents=False)
        self.app.engine_root = self.app.root/'sessions'/'3'/'engine'
        self.attach(resident=False, chosen='US')

    def test_restore_same_primary_keeps_core_and_prefers_in_scope_manual_pick(self):
        self.temporary_resident()
        core = self.app.core
        self.app.use(self.store.row(3), self.settings)
        self.assertIs(self.app.core, core)
        self.assertEqual(self.store.selected, (3,))
        self.assertEqual(self.store.mix['excluded'], {'3': ['US']})
        self.assertEqual(self.store.picks[CLAUDE], 'Tokyo-B')
        self.assertEqual(self.selected, self.store.picks)
        self.assertNotIn('US', core.nodes)

    def test_failed_same_source_restore_rolls_back_to_temporary_pick_and_can_retry(self):
        self.temporary_resident()
        with patch.object(self.store, '_publish', side_effect=OSError('full')):
            with self.assertRaisesRegex(Problem, '恢复'):
                self.app.use(self.store.row(3), self.settings)
        self.assertEqual(self.app.core.pools.bank, 'old')
        self.assertEqual(self.store.data, self.before)
        self.assertEqual(self.selected[CLAUDE], 'US')
        self.app.use(self.store.row(3), self.settings)
        self.assertEqual(self.selected[CLAUDE], 'Tokyo-B')

    def test_same_primary_restore_cannot_drop_cooled_pick(self):
        self.temporary_resident()
        with self.assertRaises(Problem):
            self.app.use(self.store.row(3), replace(self.settings, route_cooldowns=dict(LIMIT)))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.data, self.before)

    def test_new_primary_prefers_its_own_saved_pick_over_faster_candidate(self):
        self.store.row(2)['picks'][CLAUDE] = 'Tokyo-B'
        self.attach(chosen='Tokyo-A')
        self.switch()
        self.assertEqual(self.store.selected, (2, 3))
        self.assertEqual(self.store.picks[CLAUDE], 'Tokyo-B')
        self.assertEqual(self.selected, self.store.picks)
        self.assertEqual(self.probes, [CHECK])
        self.assertEqual(self.app.core.selection_settings.route_cooldowns, LIMIT)
        self.assertTrue(selection_paused(self.app.core.selection_settings, CLAUDE))
        self.assertGreater(route_cooldown_remaining(self.settings, 'claude'), 0)

    def test_no_saved_pick_can_choose_from_target_during_manual_switch(self):
        self.attach()
        self.switch()
        self.assertEqual(self.store.picks[CLAUDE], 'Tokyo-A')
        self.assertEqual(self.probes, [CHECK])

    def test_plain_primary_switch_also_works(self):
        self.attach(resident=False)
        self.switch()
        self.assertEqual(self.store.selected, (2,))
        self.assertEqual(self.store.picks[CLAUDE], 'Tokyo-A')

    def filtered_primary(self):
        self.settings = Settings(url=CHECK)
        self.app.mix_sources([1, 3], {'1': ['Tokyo-A', 'US'], '3': ['US']}, self.settings)
        self.attach()

    def test_filtered_primary_round_trip_stages_only_checked_nodes(self):
        self.filtered_primary()
        core = self.app.core
        self.switch()
        self.assertEqual(self.store.selected, (2, 3))
        self.assertIn('Tokyo-A', core.nodes)
        self.app.use(self.store.row(1), self.settings)
        self.assertIs(self.app.core, core)
        self.assertEqual(self.store.selected, (1, 3))
        self.assertEqual(set(core.nodes), {'Tokyo-B', VPS, 'Tokyo-B 〔3〕'})
        self.assertEqual(self.store.picks, self.selected)

    def test_filtered_primary_temporary_single_retries_after_failed_publish(self):
        self.filtered_primary()
        self.app.use(self.store.row(1), self.settings, keep_residents=False)
        self.assertEqual(set(self.app.core.nodes), {'Tokyo-A', 'Tokyo-B', 'US'})
        self.selected[CLAUDE] = 'Tokyo-A'
        self.store.remember(self.selected)
        before = deepcopy(self.store.data)
        with patch.object(self.store, '_publish', side_effect=OSError('full')):
            with self.assertRaisesRegex(Problem, '恢复'):
                self.app.use(self.store.row(1), self.settings)
        self.assertEqual(self.store.data, before)
        self.assertEqual(self.selected[CLAUDE], 'Tokyo-A')
        self.app.use(self.store.row(1), self.settings)
        self.assertEqual(set(self.app.core.nodes), {'Tokyo-B', VPS, 'Tokyo-B 〔3〕'})
        self.assertEqual(self.selected[CLAUDE], 'Tokyo-B')

    def test_previous_plan_hot_restore_checks_cooldown_and_rolls_back_for_retry(self):
        self.filtered_primary()
        self.app.use(self.store.row(1), self.settings, keep_residents=False)
        self.selected[CLAUDE] = 'Tokyo-A'
        self.store.remember(self.selected)
        before = deepcopy(self.store.data)
        stamp = plan_key(self.store)
        core = self.app.core
        self.probes.clear()
        self.writes.clear()
        with self.assertRaisesRegex(Problem, '暂停'):
            self.app.restore_previous(replace(self.settings, route_cooldowns=LIMIT), expected=stamp)
        self.assertEqual((self.probes, self.writes), ([], []))
        with patch.object(self.store, '_publish', side_effect=OSError('full')):
            with self.assertRaisesRegex(Problem, '恢复'):
                self.app.restore_previous(self.settings, expected=stamp)
        self.assertEqual(self.store.data, before)
        self.assertEqual(self.selected, before['items'][0]['picks'])
        self.app.restore_previous(self.settings, expected=stamp)
        self.assertIs(self.app.core, core)
        self.assertEqual(set(core.nodes), {'Tokyo-B', VPS, 'Tokyo-B 〔3〕'})
        self.assertEqual(self.selected[CLAUDE], 'Tokyo-B')
        self.assertNotIn('previous_mix', self.store.data)

    def test_explicit_solo_switch_does_not_erase_residency(self):
        self.attach()
        self.switch(keep_residents=False)
        self.assertEqual(self.store.selected, (2,))
        self.assertEqual(self.store.resident_ids, (3,))
        self.assertEqual(self.store.picks[CLAUDE], 'Tokyo-A')

    def test_surviving_resident_beats_dormant_choice(self):
        self.store.row(2)['picks'][CLAUDE] = 'Tokyo-B'
        self.attach(chosen=VPS)
        self.switch()
        self.assertEqual(self.store.picks[CLAUDE], VPS)

    def test_failed_resident_cannot_rotate_while_cooling(self):
        self.attach(chosen=VPS)
        del self.delays[VPS]
        with self.assertRaises(Problem):
            self.switch()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.data, self.before)

    def test_paused_same_named_dormant_pick_is_not_proof_of_survival(self):
        self.store.row(2)['picks'][CLAUDE] = 'Tokyo-B'
        self.settings = replace(self.settings, paused=True)
        self.attach()
        with self.assertRaisesRegex(Problem, '暂停'):
            self.switch()
        self.assertEqual(self.probes, [])
        self.assertEqual(self.store.data, self.before)

    def test_paused_switch_is_explicit_scoped_and_reversible_without_resuming_background_changes(self):
        self.settings = Settings(url=CHECK, paused=True)
        self.attach(chosen=VPS)
        with self.assertRaises(ManualSwitchRequired) as request:
            self.switch()
        proposal = request.exception.proposal
        self.assertNotIn(CLAUDE, proposal.affected)
        self.assertIn(CODEX, proposal.affected)
        self.assertEqual((self.probes, self.writes, self.store.data), ([], [], self.before))
        self.switch(approval=proposal)
        self.assertTrue(self.app.core.selection_settings.paused)
        self.assertEqual(self.selected[CLAUDE], VPS)
        self.assertEqual(self.selected[CODEX], 'Tokyo-A')
        self.assertEqual(self.store.selected, (2, 3))
        self.assertTrue(selection_paused(self.app.core.selection_settings, CODEX))

    def test_manual_solo_and_restore_both_require_separate_fresh_decisions(self):
        self.settings = Settings(url=CHECK, paused=True)
        self.attach()
        core = self.app.core
        with self.assertRaises(ManualSwitchRequired) as first:
            self.switch(keep_residents=False)
        self.switch(keep_residents=False, approval=first.exception.proposal)
        self.assertEqual(self.store.selected, (2,))
        stamp = plan_key(self.store)
        with self.assertRaises(Problem):
            self.app.restore_previous(self.settings, expected=stamp, approval=first.exception.proposal)
        with self.assertRaises(ManualSwitchRequired) as second:
            self.app.restore_previous(self.settings, expected=stamp)
        self.assertTrue(second.exception.proposal.restoring)
        self.app.restore_previous(self.settings, expected=stamp, approval=second.exception.proposal)
        self.assertIs(core, self.app.core)
        self.assertEqual(self.store.selected, (1, 3))
        self.assertTrue(self.app.core.selection_settings.paused)

    def test_manual_consent_does_not_transfer_to_another_target_or_a_different_selection(self):
        self.settings = Settings(url=CHECK, paused=True)
        self.attach()
        with self.assertRaises(ManualSwitchRequired) as first:
            self.switch()
        approved = first.exception.proposal
        with self.assertRaises(Problem):
            self.switch(keep_residents=False, approval=approved)
        self.selected[CLAUDE] = VPS
        with self.assertRaises(Problem):
            self.switch(approval=approved)
        self.assertFalse(self.probes or self.writes)
        self.assertEqual(self.store.selected, (1, 3))

    def test_manual_consent_never_replaces_a_retained_unreachable_pick_or_uses_another_region(self):
        self.settings = Settings(url=CHECK, paused=True, group_policies={CODEX: {'regions': ['美国']}})
        self.attach(chosen=VPS)
        with self.assertRaises(ManualSwitchRequired) as first:
            self.switch()
        self.delays = {'Tokyo-A': 1, VPS: 14}
        with self.assertRaisesRegex(Problem, '指定范围'):
            self.switch(approval=first.exception.proposal)
        self.delays = {'Tokyo-A': 1, 'US': 3}
        with self.assertRaisesRegex(Problem, '暂停'):
            self.switch(approval=first.exception.proposal)
        self.assertFalse(self.writes)
        self.assertEqual(self.store.data, self.before)

    def test_manual_prompt_is_not_offered_for_a_cooled_service(self):
        self.settings = replace(self.settings, paused=True)
        self.attach()
        with self.assertRaisesRegex(Problem,'冷却') as failure:
            self.switch()
        self.assertNotIsInstance(failure.exception, ManualSwitchRequired)
        self.assertFalse(self.probes or self.writes)
        self.assertEqual(self.store.data, self.before)

    def test_pin_cannot_cross_physical_sources(self):
        self.settings = replace(self.settings, group_policies={CLAUDE: {'pinned_node': 'Tokyo-B'}})
        self.attach()
        with self.assertRaisesRegex(Problem, '锁定'):
            self.switch()
        self.assertEqual(self.probes, [])
        self.assertEqual(self.store.data, self.before)

    def test_stale_fold_still_requires_confirmation(self):
        policy = {'source_priority': [3], 'source_priority_folds': [[4, 3]]}
        self.settings = replace(self.settings, group_policies={CLAUDE: policy})
        self.attach()
        with self.assertRaises(Problem):
            self.switch()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.data, self.before)

    def test_manual_target_must_be_in_the_selected_area(self):
        self.settings = replace(self.settings, group_policies={CLAUDE: {'regions': ['日本']}})
        self.store.row(2)['picks'][CLAUDE] = 'US'
        self.delays['US'] = 1
        self.attach()
        self.switch()
        self.assertEqual(self.store.picks[CLAUDE], 'Tokyo-A')

    def test_controller_429_is_not_a_service_cooldown_exception(self):
        self.attach()
        with patch.object(self.app.core, 'delay_map', side_effect=Problem('限流', status=429)):
            with self.assertRaises(Problem) as caught:
                self.switch()
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.data, self.before)

    def test_dormant_same_name_does_not_replace_user_choice_on_disk_failure(self):
        self.store.row(2)['picks'][CLAUDE] = 'Tokyo-A'
        self.attach()
        with patch.object(self.store, '_publish', side_effect=OSError('full')):
            with self.assertRaisesRegex(Problem, '恢复'):
                self.switch()
        self.assertEqual(self.selected, self.before['mix']['picks'])
        self.assertEqual(self.store.data, self.before)
        self.assertEqual(self.app.core.pools.bank, 'old')
        self.assertEqual(self.app.core.settings.route_cooldowns, LIMIT)

    def test_checkbox_edit_is_not_a_manual_primary_switch(self):
        self.attach()
        with self.assertRaises(Problem):
            self.app.mix_sources([2, 3], {}, self.settings)
        self.assertEqual(self.store.data, self.before)
        self.assertEqual(self.writes, [])

    def test_toggle_does_not_displace_cooled_resident(self):
        self.attach(chosen=VPS)
        with self.assertRaises(Problem):
            self.app.set_resident(self.store.row(3), False, self.settings, expected=self.store.revision)
        self.assertEqual(self.store.data, self.before)

    def test_shared_target_must_not_probe_cooled_domain(self):
        self.settings = replace(self.settings, url='https://API.Anthropic.Com.:443/check')
        self.attach()
        with self.assertRaisesRegex(Problem, '测速网址'):
            self.switch()
        self.assertEqual(self.probes, [])
        self.assertEqual(self.store.data, self.before)

    def test_pair_cannot_reprobe_another_cooled_service(self):
        self.attach(pair=True)
        self.switch()
        self.assertEqual(self.probes, [CHECK])
        self.assertEqual(self.store.picks[CODEX], VPS)

    def test_no_candidate_leaves_old_provider_and_cooldown(self):
        self.attach()
        self.delays.clear()
        with self.assertRaises(Problem):
            self.switch()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.data, self.before)
        self.assertEqual(self.settings.route_cooldowns, LIMIT)
