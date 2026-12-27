"""In-memory catalog transitions and the production startup selector. No running core."""
from copy import deepcopy
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from monitor import Settings
from .backend import Backend
from .engine import startup_preference
from .policy_scope import GROUPS, connection_policy, selection_paused
from .poolset import outline
from .resident import can_use
from .sources import Problem
from .test_resident import Catalog


GROUP = GROUPS[0]


class ResidentBoundary(unittest.TestCase):
    def setUp(self):
        self.store = Catalog()
        self.backend = Backend.__new__(Backend)
        self.backend.sources = self.store
        self.backend.core = None
        self.settings = Settings()

    def mark(self, key, enabled=True):
        self.backend.set_resident(self.store.row(key), enabled, self.settings,
                                  expected=self.store.revision)

    def use(self, key, *, solo=False):
        self.backend.use(self.store.row(key), self.settings, keep_residents=not solo)

    def filtered(self, key):
        self.backend.mix_sources([1, key], {str(key): ['Tokyo-A', 'US']}, self.settings)
        self.mark(key)

    def reload(self):
        fresh = Catalog()
        fresh.data = fresh.parse(self.store.data)
        self.backend.sources = self.store = fresh

    def origins(self):
        return outline(self.store.items, self.store.selected, self.store.mix.get('excluded', {}))[1]

    def startup_origin(self):
        origins = self.origins()
        names = tuple(origins)
        saved = self.store.picks.get(GROUP)
        groups = self.store.source_groups
        policy = connection_policy(self.settings, GROUP, saved, names, {}, groups=groups)
        name = startup_preference(policy, names, saved, names[0], {},
                                  paused=selection_paused(self.settings, GROUP, groups))
        return origins[name]

    def test_delete_active_solo_must_not_expand_next_filtered_resident(self):
        self.filtered(2)
        self.store.remember({GROUP: 'Tokyo-B 〔2〕'})
        self.use(1, solo=True)
        self.reload()
        with patch.object(self.store, '_cleanup_blob'):
            self.backend.delete(self.store.row(1), settings=self.settings)
        self.reload()
        self.assertEqual(self.store.resident_ids, (2,))
        self.assertEqual(self.store.selected, (2,))
        self.assertEqual(self.origins(), {'Tokyo-B': (2, 'Tokyo-B')})
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B'})

    def test_delete_skips_resident_if_all_checked_nodes_are_gone(self):
        self.filtered(2)
        self.use(1, solo=True)
        self.store.refresh(2, ['US', 'New'])
        with patch.object(self.store, '_cleanup_blob'):
            self.backend.delete(self.store.row(1), settings=self.settings)
        self.assertEqual(self.store.selected, (3,))
        self.assertEqual(self.store.resident_ids, (2,))
        self.assertEqual(self.store.data['resident_filters']['2']['chosen'], ['Tokyo-B'])

    def test_paused_delete_cannot_displace_active_pick(self):
        self.filtered(2)
        self.use(1, solo=True)
        self.store.remember({GROUP: 'Tokyo-A'})
        before = deepcopy(self.store.data)
        with patch.object(self.store, '_cleanup_blob') as cleanup, self.assertRaisesRegex(Problem, '暂停'):
            self.backend.delete(self.store.row(1), settings=Settings(paused=True))
        cleanup.assert_not_called()
        self.assertEqual(self.store.data, before)

    def test_same_resident_id_can_restore_filtered_plan_after_temporary_solo(self):
        self.filtered(3)
        self.use(3)
        self.assertEqual(set(self.origins()), {'Tokyo-B'})
        self.use(3, solo=True)
        self.assertEqual(set(self.origins()), {'Tokyo-A', 'Tokyo-B', 'US'})
        self.reload()
        self.assertTrue(can_use(self.store, self.store.row(3)))
        self.assertFalse(can_use(self.store, self.store.row(3), False))
        self.use(3)
        self.assertEqual(set(self.origins()), {'Tokyo-B'})
        self.assertFalse(can_use(self.store, self.store.row(3)))
        self.assertNotIn('resident_filters', self.store.data)

    def test_temporary_pick_outside_scope_restores_previous_in_scope_choice(self):
        self.backend.mix_sources([1, 3], {'3': ['US']}, self.settings)
        self.mark(3)
        self.store.remember({GROUP: 'Tokyo-B 〔3〕'})
        self.use(3, solo=True)
        self.store.remember({GROUP: 'US'})
        self.reload()
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '暂停'):
            self.backend.use(self.store.row(3), Settings(paused=True))
        self.assertEqual(self.store.data, before)
        self.use(3)
        self.assertEqual(self.startup_origin(), (3, 'Tokyo-B'))
        self.assertNotIn('US', self.origins())

    def test_temporary_pick_within_scope_wins_over_prior_history(self):
        self.backend.mix_sources([1, 3], {'3': ['US']}, self.settings)
        self.mark(3)
        self.store.remember({GROUP: 'Tokyo-A 〔3〕'})
        self.use(3, solo=True)
        self.store.remember({GROUP: 'Tokyo-B'})
        self.reload()
        self.use(3)
        self.assertEqual(self.startup_origin(), (3, 'Tokyo-B'))

    def test_legacy_filter_loads_but_cannot_restore_an_excluded_pick(self):
        self.filtered(3)
        self.use(3, solo=True)
        self.reload()
        legacy = self.store.data['resident_filters']['3']
        self.assertNotIn('picks', legacy)
        invalid = deepcopy(self.store.data)
        invalid['resident_filters']['3']['picks'] = {GROUP: 'US'}
        with self.assertRaisesRegex(Problem, '勾选范围'):
            self.store.parse(invalid)
        self.use(3)
        self.assertEqual(self.origins(), {'Tokyo-B': (3, 'Tokyo-B')})

    def test_paused_single_resident_does_not_turn_solo_switch_into_first_node_on_restart(self):
        self.mark(1)
        self.store.remember({GROUP: 'Tokyo-B'})
        self.settings = Settings(paused=True)
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '暂停'):
            self.use(2, solo=True)
        self.reload()
        self.assertEqual(self.store.data, before)
        self.assertEqual(self.store.resident_ids, (1,))
        self.assertEqual(self.startup_origin(), (1, 'Tokyo-B'))

    def test_primary_round_trip_remembers_latest_pick_from_same_physical_source(self):
        self.store.remember({GROUP: 'Tokyo-A'})
        self.mark(3)
        self.store.remember({GROUP: 'Tokyo-B'})
        self.use(2)
        self.assertNotIn(GROUP, self.store.picks)
        self.reload()
        self.use(1)
        self.assertEqual(self.startup_origin(), (1, 'Tokyo-B'))

    def test_failed_switch_does_not_write_history_into_old_rows(self):
        self.store.remember({GROUP: 'Tokyo-A'})
        self.mark(3)
        self.store.remember({GROUP: 'Tokyo-B', GROUPS[1]: 'Tokyo-A 〔3〕'})
        before = deepcopy(self.store.data)
        with patch.object(self.store, '_publish', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                self.use(2)
        self.assertEqual(self.store.data, before)
        self.use(2)
        self.assertEqual(self.store.row(1)['picks'], {GROUP: 'Tokyo-B'})
        self.assertEqual(self.store.picks, {GROUPS[1]: 'Tokyo-A 〔3〕'})

    def test_failed_restore_does_not_consume_dormant_filter(self):
        self.filtered(3)
        self.use(2, solo=True)
        before = deepcopy(self.store.data)
        with patch.object(self.store, '_publish', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                self.use(2)
        self.assertEqual(self.store.data, before)
        self.reload()
        self.use(2)
        self.assertEqual(self.store.selected, (2, 3))
        self.assertEqual({n for i, n in self.origins().values() if i == 3}, {'Tokyo-B'})

    def test_alias_collision_does_not_change_residency_or_primary(self):
        self.mark(3)
        self.store.refresh(2, ['Tokyo-A 〔3〕'])
        self.store.remember({GROUP: 'Tokyo-A 〔3〕'})
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '冲突'):
            self.use(2)
        self.assertEqual(self.store.data, before)

    def test_cooldown_rejects_same_name_substitution_but_allows_same_physical_pick(self):
        self.mark(3)
        self.store.remember({GROUP: 'Tokyo-A'})
        self.settings = Settings(route_cooldowns={'google': time.time() + 300})
        before = deepcopy(self.store.data)
        with self.assertRaises(Problem):
            self.use(2)
        self.assertEqual(self.store.data, before)
        self.store.remember({GROUP: 'Tokyo-A 〔3〕'})
        self.use(2)
        self.reload()
        self.assertEqual(self.startup_origin(), (3, 'Tokyo-A'))

    def test_delete_unselected_parent_does_not_reassign_resident_to_sibling(self):
        self.store.row(4)['display_parent'] = 3
        self.mark(4)
        with patch.object(self.store, '_cleanup_blob'):
            self.backend.delete(self.store.row(3), settings=self.settings)
        self.reload()
        self.assertNotIn('display_parent', self.store.row(4))
        with patch.object(Path, 'exists', return_value=False):
            self.use(2)
        self.assertEqual(self.store.selected, (2, 4))
        self.assertEqual(self.store.resident_ids, (4,))
