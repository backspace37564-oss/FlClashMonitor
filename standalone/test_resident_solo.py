"""Temporary all-node selections, resident edits and physical pick history in memory."""
from copy import deepcopy
import json
from pathlib import PurePath
import unittest
from unittest.mock import patch

from monitor import Settings
from . import test_hot_primary as hot
from .backend import Backend
from .poolset import outline
from .resident import plan_key, scope_for
from .sources import Problem
from .test_resident import Catalog, GROUP, VPS


class SoloSelection(unittest.TestCase):
    def setUp(self):
        self.store = Catalog()
        self.app = Backend.__new__(Backend)
        self.app.sources, self.app.core = self.store, None
        self.settings = Settings()
        self.app.mix_sources([1, 3], {'1': ['Tokyo-A', 'US'], '3': ['US']}, self.settings)
        self.mark(3)

    def mark(self, key, enabled=True):
        self.app.set_resident(self.store.row(key), enabled, self.settings, expected=self.store.revision)

    def use(self, key, *, solo=False):
        self.app.use(self.store.row(key), self.settings, keep_residents=not solo)

    def restore(self):
        self.app.restore_previous(self.settings, expected=plan_key(self.store))

    def reload(self):
        fresh = Catalog()
        fresh.data = fresh.parse(self.store.data)
        self.store = self.app.sources = fresh

    def names(self, key):
        layout, _ = outline(self.store.items, self.store.selected, self.store.mix.get('excluded', {}))
        return set(layout[key].values())

    def test_add_cancel_while_paused_keeps_temporary_primary_until_explicit_switch(self):
        self.use(1, solo=True)
        self.store.remember({GROUP: 'Tokyo-A'})
        self.settings = Settings(paused=True)
        self.mark(2)
        self.reload()
        self.assertEqual(self.store.selected, (1, 2))
        self.assertNotIn('previous_mix', self.store.data)
        self.assertEqual(self.names(1), {'Tokyo-A', 'Tokyo-B', 'US'})
        self.assertEqual(self.store.picks[GROUP], 'Tokyo-A')
        self.mark(4)
        self.mark(2, False)
        self.mark(4, False)
        self.reload()
        self.assertFalse(self.store.mix)
        self.assertEqual(self.store.picks[GROUP], 'Tokyo-A')
        self.settings = Settings()
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.names(3), {'Tokyo-A', 'Tokyo-B'})

    def test_temporary_resident_then_add_and_switch_primary_restores_both_filters(self):
        self.use(3, solo=True)
        self.store.remember({GROUP: 'US'})
        self.mark(1)
        self.reload()
        self.assertEqual(self.names(3), {'Tokyo-A', 'Tokyo-B', 'US'})
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.store.picks[GROUP], 'US')
        self.store.refresh(3, ['US', 'Tokyo-B', 'New'])
        self.use(2)
        self.assertEqual(self.names(3), {'Tokyo-B'})
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.store.mix['missing_selected']['3'], ['Tokyo-A'])

    def test_another_solo_restores_augmented_plan_then_normal_switch_restores_subset(self):
        self.use(1, solo=True)
        self.store.remember({GROUP: 'Tokyo-A'})
        self.mark(2)
        self.use(4, solo=True)
        self.reload()
        self.restore()
        self.assertEqual(self.store.selected, (1, 2))
        self.assertEqual(self.names(1), {'Tokyo-A', 'Tokyo-B', 'US'})
        self.assertEqual(self.store.picks[GROUP], 'Tokyo-A')
        self.use(2)
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B'})

    def test_manual_subset_replaces_archived_filter(self):
        self.use(1, solo=True)
        self.mark(2)
        self.app.mix_sources([1, 2], {'1': ['Tokyo-B', 'US']}, self.settings)
        self.use(2)
        self.reload()
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-A'})

    def test_editing_another_source_keeps_original_primary_subset(self):
        self.use(1, solo=True)
        self.mark(2)
        self.app.mix_sources([1, 2], {'2': ['US']}, self.settings)
        self.reload()
        self.assertEqual(self.names(1), {'Tokyo-A', 'Tokyo-B', 'US'})
        self.use(1)
        self.assertEqual(self.names(1), {'Tokyo-B'})
        self.assertEqual(self.names(2), {'Tokyo-A', 'Tokyo-B'})

    def test_expired_filter_does_not_prevent_add_or_authorize_wider_normal_switch(self):
        self.use(1, solo=True)
        self.store.refresh(1, ['Tokyo-A', 'New'])
        self.mark(2)
        self.reload()
        self.assertEqual(self.names(1), {'Tokyo-A', 'New'})
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '原勾选'):
            self.use(1)
        self.assertEqual(self.store.data, before)

    def test_ambiguous_or_invalid_solo_history_is_rejected(self):
        self.use(1, solo=True)
        self.mark(2)
        invalid = deepcopy(self.store.data)
        invalid['mix']['excluded'] = {'1': ['US']}
        with self.assertRaises(Problem):
            self.store.parse(invalid)
        self.use(4, solo=True)
        invalid = deepcopy(self.store.data)
        invalid['source_filters'] = {'1': scope_for(self.store, 1)}
        with self.assertRaises(Problem):
            self.store.parse(invalid)
        invalid = deepcopy(self.store.data)
        invalid['previous_mix']['solo_scope']['chosen'] = ['US']
        with self.assertRaises(Problem):
            self.store.parse(invalid)

    def test_two_solos_remember_only_confirmed_in_scope_picks_by_group(self):
        self.store.remember({GROUP: VPS, hot.CLAUDE: VPS})
        self.use(3, solo=True)
        self.store.remember({GROUP: 'Tokyo-B', hot.CLAUDE: 'US'})
        self.use(2, solo=True)
        self.store.remember({GROUP: 'Tokyo-A', hot.CLAUDE: 'Tokyo-B'})
        self.reload()
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B 〔3〕', hot.CLAUDE: VPS})
        self.use(2)
        self.reload()
        self.assertEqual(self.store.picks[GROUP], 'Tokyo-B 〔3〕')

    def test_excluded_new_and_unconfirmed_dormant_picks_do_not_replace_history(self):
        self.store.row(3)['picks'] = {GROUP: 'Tokyo-B'}
        self.store.remember({GROUP: 'Tokyo-B'})
        self.use(3, solo=True)
        self.use(2, solo=True)
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B'})
        self.use(3, solo=True)
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'US', 'New'])
        self.store.remember({GROUP: 'New'})
        self.use(2, solo=True)
        self.reload()
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B'})
        self.assertNotIn('New', self.names(3))

    def test_later_excluded_choice_and_failed_publish_keep_last_valid_choice(self):
        self.store.remember({GROUP: VPS})
        self.use(3, solo=True)
        self.store.remember({GROUP: 'Tokyo-B'})
        before = deepcopy(self.store.data)
        with patch.object(self.store, '_publish', side_effect=OSError('full')), self.assertRaises(OSError):
            self.store.remember({GROUP: 'Tokyo-A'})
        self.assertEqual(self.store.data, before)
        self.store.remember({GROUP: 'US'})
        self.use(2, solo=True)
        self.reload()
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B 〔3〕'})

    def test_reconfirming_dormant_choice_counts_but_metadata_does_not(self):
        self.store.row(3)['picks'] = {GROUP: 'Tokyo-B'}
        self.store.remember({GROUP: 'Tokyo-B'})
        self.use(3, solo=True)
        self.store.remember(self.store.picks)
        self.use(2, solo=True)
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B 〔3〕'})

    def test_offline_preselection_confirms_only_the_clicked_group(self):
        self.store.row(3)['picks'] = {GROUP: 'Tokyo-A', hot.CLAUDE: 'Tokyo-B'}
        self.store.remember({GROUP: 'Tokyo-B', hot.CLAUDE: 'Tokyo-B'})
        self.use(3, solo=True)
        self.app._lease_tag, self.app._selection_epoch = None, 0
        self.app.root = PurePath('memory')
        self.store.backup_warning = ''
        stamp = self.app.preselection_stamp(self.settings, GROUP)

        def inspect(raw, root):
            return [row['name'] for row in json.loads(raw)['proxies']]

        with patch('standalone.backend.inspect', inspect), patch.object(self.store, '_unchanged'):
            self.app.preselect(self.settings, GROUP, 3, 'Tokyo-B', expected=stamp)
        self.use(2, solo=True)
        self.reload()
        self.restore()
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-B 〔3〕', hot.CLAUDE: 'Tokyo-B'})

    def test_removed_physical_pick_cannot_transfer_to_same_name_on_another_source(self):
        self.use(3, solo=True)
        self.store.remember({GROUP: 'Tokyo-B'})
        self.use(2, solo=True)
        self.store.refresh(3, ['Tokyo-A', 'US'])
        self.reload()
        self.restore()
        self.assertNotIn(GROUP, self.store.picks)
        self.assertEqual(self.names(3), {'Tokyo-A'})
        self.assertEqual(self.names(1), {'Tokyo-B'})


class HotSolo(unittest.TestCase):
    def setUp(self):
        self.h = h = hot.HotPrimary()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.app, self.store = h.app, h.store
        h.settings = Settings(url=hot.CHECK)
        h.delays['Tokyo-B 〔3〕'] = 10
        self.app.mix_sources([1, 3], {'1': ['Tokyo-A', 'US'], '3': ['US']}, h.settings)
        h.attach(chosen=VPS)

    def solo(self, key):
        self.app.use(self.store.row(key), self.h.settings, keep_residents=False)

    def test_hot_add_keeps_confirmed_node_after_rollback_and_retry(self):
        self.solo(1)
        self.h.selected[hot.CLAUDE] = 'Tokyo-A'
        self.app._remember_current()
        original = deepcopy(self.store.data)
        with patch.object(self.store, '_publish', side_effect=OSError('full')), self.assertRaises(Problem):
            self.app.set_resident(self.store.row(2), True, self.h.settings)
        self.assertEqual(self.store.data, original)
        self.assertEqual(self.h.selected[hot.CLAUDE], 'Tokyo-A')
        self.app.set_resident(self.store.row(2), True, self.h.settings)
        self.assertEqual(self.h.selected[hot.CLAUDE], 'Tokyo-A')
        self.assertEqual(self.store.parse(self.store.data)['mix']['picks'], self.h.selected)
        self.assertEqual(scope_for(self.store, 1)['chosen'], ['Tokyo-B'])

    def test_hot_second_solo_restore_and_primary_switch_preserve_new_pick(self):
        self.solo(3)
        self.h.selected[hot.CLAUDE] = 'Tokyo-B'
        self.solo(2)
        self.app.restore_previous(self.h.settings, expected=plan_key(self.store))
        self.assertEqual(self.h.selected[hot.CLAUDE], 'Tokyo-B 〔3〕')
        self.app.use(self.store.row(2), self.h.settings)
        self.assertEqual(self.store.parse(self.store.data)['mix']['picks'], self.h.selected)
        self.assertEqual(self.h.selected[hot.CLAUDE], 'Tokyo-B 〔3〕')
