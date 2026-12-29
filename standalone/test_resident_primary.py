"""Ordinary checkbox history and temporary single-source plans, all in memory."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from monitor import Settings
from .backend import Backend
from .poolset import outline
from .resident import plan_key, scope_for
from .sources import Problem
from .test_resident import Catalog, GROUP, VPS


class PrimaryScopes(unittest.TestCase):
    def setUp(self):
        self.store = Catalog()
        self.b = Backend.__new__(Backend)
        self.b.sources, self.b.core = self.store, None
        self.s = Settings()
        self.mix([1, 3], {'1': ['Tokyo-A', 'US'], '3': ['US']})
        self.mark(3)

    def mix(self, ids, excluded):
        self.b.mix_sources(ids, excluded, self.s)

    def mark(self, key, enabled=True):
        self.b.set_resident(self.store.row(key), enabled, self.s, expected=self.store.revision)

    def use(self, key, *, solo=False):
        self.b.use(self.store.row(key), self.s, keep_residents=not solo)

    def restore(self):
        self.b.restore_previous(self.s, expected=plan_key(self.store))

    def reload(self):
        fresh = Catalog()
        fresh.data = fresh.parse(self.store.data)
        self.store = self.b.sources = fresh

    def names(self, key):
        layout, _ = outline(self.store.items, self.store.selected, self.store.mix.get('excluded', {}))
        return set(layout[key].values())

    def test_round_trip_multiple_independent_subsets_and_rename(self):
        self.use(2)
        self.mix([2, 3], {'2': ['Tokyo-B'], '3': ['US']})
        self.store.rename(self.store.row(1), '改名')
        self.store.refresh(1, ['Tokyo-B', 'Tokyo-C', 'US'])
        self.reload()
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.names(3), {'Tokyo-A', 'Tokyo-B'})
        self.use(2)
        self.assertEqual(self.names(2), {'Tokyo-A', 'US'})
        self.assertNotIn('previous_mix', self.store.data)

    def test_missing_names_only_return_if_in_the_last_subset(self):
        self.mix([1, 3], {'1': ['US'], '3': ['US']})
        self.store.refresh(1, ['Tokyo-A', 'New'])
        self.use(2)
        self.store.refresh(1, ['Tokyo-B', 'Other'])
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.store.mix['missing_selected']['1'], ['Tokyo-A'])
        self.store.refresh(1, ['Tokyo-A', 'Tokyo-B', 'US', 'New', 'Other'])
        self.assertEqual(self.names(1), {'Tokyo-A', 'Tokyo-B'})

    def test_expired_subset_never_expands_and_can_be_replaced(self):
        self.use(2)
        self.store.refresh(1, ['Tokyo-A', 'Renamed', 'US'])
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '原勾选'):
            self.use(1)
        self.assertEqual(self.store.data, before)
        self.mix([2, 1, 3], {'1': ['Tokyo-A', 'US'], '3': ['US']})
        self.use(2)
        self.use(1)
        self.assertEqual(self.names(1), {'Renamed'})

    def test_explicit_check_all_clears_dormant_exclusions(self):
        self.store.refresh(1, ['Tokyo-A', 'Tokyo-B'])
        self.mix([1, 3], {'1': ['US'], '3': ['US']})
        self.use(2)
        self.assertIsNone(scope_for(self.store, 1))
        self.store.refresh(1, ['Tokyo-B', 'US', 'New'])
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B', 'US', 'New'})

    def test_explicit_uncheck_entire_primary_drops_old_plan(self):
        self.use(1, solo=True)
        self.mix([2], {'1': self.store.row(1)['names']})
        self.assertNotIn('previous_mix', self.store.data)
        self.assertIsNone(scope_for(self.store, 1))
        self.use(2)
        self.assertEqual(self.store.selected, (2, 3))
        self.assertEqual(self.names(3), {'Tokyo-A', 'Tokyo-B'})

    def test_unchecking_marked_source_does_not_widen_its_next_automatic_return(self):
        self.mix([1], {'1': ['Tokyo-A', 'US'], '3': self.store.row(3)['names']})
        self.assertEqual(self.store.selected, (1,))
        self.use(2)
        self.assertEqual(self.names(3), {'Tokyo-A', 'Tokyo-B'})

    def test_previous_manual_members_survive_repeated_solo_and_restart(self):
        self.mix([1, 3, 4], {'1': ['Tokyo-A', 'US'], '3': ['US'], '4': ['Tokyo-B']})
        self.store.remember({GROUP: VPS})
        self.use(2, solo=True)
        self.use(5, solo=True)
        self.store.remember({GROUP: 'Tokyo-A'})
        self.reload()
        self.restore()
        self.assertEqual(self.store.selected, (1, 3, 4))
        self.assertEqual(self.store.picks, {GROUP: VPS})
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.names(4), {'Tokyo-A', 'US'})
        self.mark(3, False)
        self.assertEqual(self.store.selected, (1, 3, 4))
        self.assertNotIn('previous_mix', self.store.data)

    def test_restore_preserves_newer_in_scope_choice_and_auto_added_flag(self):
        self.use(2)
        self.store.remember({GROUP: VPS})
        self.use(2, solo=True)
        self.store.remember({GROUP: 'Tokyo-B'})
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B'})
        self.mark(3, False)
        self.assertEqual(self.store.selected, (2,))
        self.assertFalse(self.store.mix)
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B'})

    def test_failed_restore_does_not_change_temporary_choice_or_history(self):
        self.store.remember({GROUP: 'Tokyo-B'})
        self.use(1, solo=True)
        self.store.remember({GROUP: 'US'})
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '暂停'):
            self.b.restore_previous(Settings(paused=True), expected=plan_key(self.store))
        with patch.object(self.store, '_publish', side_effect=OSError('full')), self.assertRaises(OSError):
            self.restore()
        self.assertEqual(self.store.data, before)
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B'})

    def test_expired_previous_member_and_stale_record_cannot_be_applied(self):
        self.use(2, solo=True)
        stamp = plan_key(self.store)
        self.store.refresh(1, ['New'])
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '原勾选'):
            self.restore()
        self.assertEqual(self.store.data, before)
        self.mark(3, False)
        self.assertNotIn('previous_mix', self.store.data)
        with self.assertRaisesRegex(Problem, '变化'):
            self.b.restore_previous(self.s, expected=stamp)

    def test_delete_drops_only_that_scope_and_invalidates_previous_mix(self):
        self.use(2, solo=True)
        with patch.object(self.store, '_cleanup_blob'):
            self.b.delete(self.store.row(1), settings=self.s)
        self.reload()
        self.assertNotIn('previous_mix', self.store.data)
        self.assertIsNone(scope_for(self.store, 1))
        self.assertEqual(scope_for(self.store, 3)['chosen'], ['Tokyo-A', 'Tokyo-B'])
        with patch.object(Path, 'exists', return_value=False):
            self.use(2)
        self.assertEqual(self.store.selected, (2, 3))

    def test_delete_fallback_respects_ordinary_subset(self):
        self.use(2, solo=True)
        with patch.object(self.store, '_cleanup_blob'):
            self.b.delete(self.store.row(2), settings=self.s)
        self.assertEqual(self.store.selected, (1,))
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertNotIn('previous_mix', self.store.data)

    def test_legacy_index_has_no_invented_history_and_corrupt_id_is_rejected(self):
        self.use(2, solo=True)
        legacy = deepcopy(self.store.data)
        legacy.pop('source_filters')
        legacy.pop('previous_mix')
        self.store.parse(legacy)
        for old in ({'ids': [True]}, {'ids': [1, 1]}, {'ids': [8]}, {'ids': [1], 'resident_added': [1]},
                    {'ids': [1], 'picks': {GROUP: [3, 'Tokyo-A']}}):
            with self.subTest(old=old), self.assertRaises(Problem):
                self.store.parse(dict(self.store.data, previous_mix=old))
        for key in ('3', '9', '01'):
            with self.subTest(key=key), self.assertRaises(Problem):
                self.store.parse(dict(self.store.data, source_filters={key: scope_for(self.store, 1)}))

    def test_legacy_active_names_indexed_during_temporary_selection(self):
        self.store.remember({GROUP: 'Tokyo-B'})
        # The legacy index is incomplete, not the subscription file. Read the
        # original payload for both validation passes, just like Sources.read.
        payloads = {row['id']: self.store.read(row) for row in self.store.items}
        names = self.store.row(1).pop('names')
        with patch.object(self.store, 'read', side_effect=lambda row: payloads[row['id']]):
            self.store.select(self.store.row(2), inspect=lambda raw: names, settings=self.s, temporary=True)
        self.reload()
        self.restore()
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B'})
