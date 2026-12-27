"""Resident selection and publication in memory. No system settings, kernel or network."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from monitor import Settings
from .backend import Backend
from .policy_scope import GROUPS, tag_changes, target_sources, verify_pins
from .poolset import prepare, refreshed_mix, validate_transition
from .resident import plan_key
from .session_pairs import discover
from .source_groups import SourceGroups
from .sources import Problem, Sources


GROUP = GROUPS[0]
VPS = 'Tokyo-A 〔3〕'


class Catalog(Sources):
    """Exercise the real index validation, commit, remember, and selection logic."""
    def __init__(self):
        self._stamp = 0
        self.recovery_required = False
        self.folder = Path('.')
        self.data = dict(active=1, items=[
            dict(id=i, number=i, name='同名来源', web=i != 4, names=['Tokyo-A', 'Tokyo-B', 'US'],
                 blob=f'{i:032x}', count=3, picks={}, usage={}, blob_sha256='0'*64)
            for i in range(1, 6)])
        self.physical = SourceGroups()
        self.read_ids = []

    @property
    def source_groups(self):
        return self.physical

    def read(self, item):
        self.read_ids.append(item['id'])
        rows = [dict(name=name, type='ssh' if item['id'] == 3 else 'http', server='192.0.2.1',
                     port=2222, username='example', password='fixture', **{'host-key': ['example']})
                for name in item['names']]
        return '', json.dumps(dict(proxies=rows)).encode()

    def _read_blob(self, item):
        return *self.read(item), item['blob_sha256']

    def parse(self, data):
        with patch('standalone.sources.seal', side_effect=lambda raw, **kw: raw):
            return self._parse(json.dumps(data).encode())

    def _publish(self, data):
        self.data = self.parse(data)
        self._stamp += 1

    def row(self, key):
        return next(p for p in self.items if p['id'] == key)

    def refresh(self, key, names):
        # Supply a new name index, as the catalog does after parsing a replacement.
        updated = dict(self.row(key), names=names, count=len(names))
        rows = [updated if p['id'] == key else p for p in self.items]
        mix = self.mix
        if mix and key in self.selected:
            mix = refreshed_mix(self, mix, updated)
            validate_transition(self, rows, self.selected, mix['excluded'], None, refresh=True)
        self.commit(rows, self.data['active'], mix=mix, expected=self.revision)


class ResidentTests(unittest.TestCase):
    def setUp(self):
        self.store = Catalog()
        self.backend = Backend.__new__(Backend)
        self.backend.core = None
        self.backend.sources = self.store
        self.s = Settings()

    def mark(self, key, enabled=True):
        self.backend.set_resident(self.store.row(key), enabled, self.s, expected=self.store.revision)

    def use(self, key, **options):
        self.backend.use(self.store.row(key), self.s, **options)

    def test_switch_primary_preserves_multiple_residents_and_origin(self):
        self.mark(3)
        self.mark(4)
        self.store.remember({GROUP: VPS})
        self.use(2)
        self.assertEqual(self.store.selected, (2, 3, 4))
        self.assertEqual(self.store.picks, {GROUP: VPS})
        target, packets = prepare(self.store, self.store.mix)
        self.assertEqual(target['id'], 2)
        self.assertEqual(target_sources(self.store, target, packets)[VPS], 3)
        self.use(3)
        self.assertEqual(self.store.selected, (3, 4))
        self.assertEqual(self.store.picks, {GROUP: 'Tokyo-A'})
        self.use(1)
        self.assertEqual(self.store.selected, (1, 3, 4))
        self.assertEqual(self.store.picks, {GROUP: VPS})
        self.mark(3, False)
        self.assertEqual(self.store.selected, (1, 4))
        self.mark(4, False)
        self.assertEqual(self.store.selected, (1,))
        self.assertNotIn('mix', self.store.data)
        self.assertNotIn('resident_ids', self.store.data)

    def test_mark_existing_manual_and_current_sources_is_metadata_only(self):
        self.backend.mix_sources([1, 3], {'3': ['US']}, self.s)
        before = deepcopy(self.store.mix)
        self.store.read_ids.clear()
        for key in (1, 3):
            self.mark(key)
            stamp = self.store.revision
            self.mark(key)
            self.assertEqual(stamp, self.store.revision)
            self.mark(key, False)
            self.assertEqual(self.store.mix, before)
        self.assertEqual(self.store.read_ids, [])

    def test_cancel_only_removes_auto_added_source(self):
        self.backend.mix_sources([1, 4], {'4': ['US']}, self.s)
        before = deepcopy(self.store.data)
        self.mark(3)
        self.assertEqual(self.store.selected, (1, 4, 3))
        self.mark(3, False)
        self.assertEqual(before, self.store.data)

    def test_cancelling_multiple_residents_restores_manual_single_row_plan(self):
        self.backend.mix_sources([1], {}, self.s)
        self.store.remember({GROUP: 'Tokyo-B'})
        before = deepcopy(self.store.data)
        self.mark(3)
        self.mark(4)
        self.mark(3, False)
        self.mark(4, False)
        self.assertEqual(self.store.data, before)

    def test_manual_override_then_rejoin_keeps_filter_and_missing_members(self):
        self.mark(3)
        self.backend.mix_sources([1, 3], {'3': ['US']}, self.s)
        self.store.refresh(3, ['Tokyo-A', 'US', 'New'])
        self.assertEqual(self.store.mix['missing_selected'], {'3': ['Tokyo-B']})
        self.use(2, keep_residents=False)
        self.assertEqual(self.store.selected, (2,))
        self.assertEqual(self.store.resident_ids, (3,))
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'Later'])
        self.use(2)
        self.assertEqual(self.store.selected, (2, 3))
        self.assertNotIn('resident_filters', self.store.data)
        names = prepare(self.store, self.store.mix)[1][1][1]
        self.assertEqual(set(names.values()), {'Tokyo-A', 'Tokyo-B'})
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'US', 'New'])
        self.assertEqual(set(self.store.mix['excluded']['3']), {'US', 'New', 'Later'})
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'US', 'New', 'Later'])
        names = prepare(self.store, self.store.mix)[1][1][1]
        self.assertEqual(set(names.values()), {'Tokyo-A', 'Tokyo-B'})

    def test_temporary_single_resident_does_not_reset_its_subset(self):
        self.mark(3)
        self.backend.mix_sources([1, 3], {'3': ['US']}, self.s)
        self.use(3, keep_residents=False)
        self.assertFalse(self.store.mix)
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'US', 'New'])
        self.use(2)
        self.assertEqual(self.store.selected, (2, 3))
        self.assertEqual(set(self.store.mix['excluded']['3']), {'US', 'New'})

    def test_resident_primary_is_not_added_twice_or_removed_on_cancel(self):
        self.mark(1)
        self.assertFalse(self.store.mix)
        self.use(2)
        self.assertEqual(self.store.selected, (2, 1))
        self.use(1)
        self.assertFalse(self.store.mix)
        self.mark(1, False)
        self.assertEqual(self.store.selected, (1,))
        self.assertFalse(self.store.resident_ids)

    def test_removed_subset_cannot_expand_to_all_on_return(self):
        self.mark(3)
        self.backend.mix_sources([1, 3], {'3': ['US', 'Tokyo-B']}, self.s)
        self.backend.mix_sources([1, 2], {}, self.s)
        self.store.refresh(3, ['US', 'New'])
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '原勾选'):
            self.use(2)
        self.assertEqual(before, self.store.data)
        self.mark(3, False)
        self.assertNotIn('resident_filters', self.store.data)
        self.assertEqual(self.store.selected, (1, 2))

    def test_whole_source_additions_rename_and_refresh_do_not_change_flags(self):
        self.mark(3)
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'New'])
        self.store.refresh(1, ['Tokyo-A', 'More'])
        self.store.rename(self.store.row(3), '工作')
        self.use(2)
        self.assertEqual(self.store.resident_ids, (3,))
        self.assertIn('New 〔3〕', prepare(self.store, self.store.mix)[1][1][1])
        self.store.refresh(3, ['Tokyo-A', 'Tokyo-B', 'US'])
        self.assertEqual(self.store.mix['resident_added'], [3])

    def test_catalog_save_replaces_blob_without_changing_identity_or_filters(self):
        self.backend.mix_sources([1, 4], {'4': ['US']}, self.s)
        self.mark(4)
        self.use(2)
        old = self.store.row(4)
        updated = dict(old, names=[*old['names'], 'New'])
        raw = self.store.read(updated)[1]
        self.store._wg_evidence = {}
        with (patch.object(self.store, '_unchanged'), patch.object(self.store, '_stage_previous'),
              patch.object(self.store, '_cleanup_blob'), patch('standalone.sources.atomic'),
              patch('standalone.sources.os.path.lexists', return_value=False),
              patch('standalone.sources.secrets.token_hex', return_value='f' * 32),
              patch('standalone.sources.seal', side_effect=lambda data: data)):
            self.store.save('', '', raw, '', lambda data: updated['names'], old, settings=self.s)
        self.assertNotEqual(self.store.row(4)['blob'], old['blob'])
        self.assertEqual(self.store.resident_ids, (4,))
        self.assertEqual(self.store.selected, (2, 4))
        self.assertEqual(set(self.store.mix['excluded']['4']), {'US', 'New'})
        with patch.object(Path, 'exists', return_value=False):
            self.mark(4, False)
        self.assertEqual(self.store.selected, (2,))

    def test_deleting_omitted_resident_drops_only_its_own_preferences(self):
        self.mark(3)
        self.mark(4)
        self.backend.mix_sources([1, 3, 4], {'3': ['US'], '4': ['US']}, self.s)
        self.use(2, keep_residents=False)
        with patch.object(self.store, '_cleanup_blob'):
            self.store.delete(self.store.row(3), settings=self.s)
        self.assertEqual(self.store.resident_ids, (4,))
        self.assertEqual(list(self.store.data['resident_filters']), ['4'])
        with patch.object(Path, 'exists', return_value=False):
            self.use(2)
        self.assertEqual(self.store.selected, (2, 4))
        self.assertEqual(self.store.mix['excluded'], {'4': ['US']})

    def test_verified_pin_survives_primary_switch_but_not_an_alias_change(self):
        self.mark(3)
        self.s = replace(self.s, group_policies=tag_changes(
            self.s, {GROUP: {'pinned_node': VPS}}, self.store))
        self.use(2)
        verify_pins(self.s, self.store)
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '锁定'):
            self.use(3)
        with self.assertRaisesRegex(Problem, '锁定'):
            self.mark(3, False)
        self.assertEqual(before, self.store.data)

    def test_pause_does_not_allow_other_primary_with_the_same_name(self):
        self.mark(3)
        self.store.row(2)['picks'][GROUP] = 'Tokyo-A'
        self.store.remember({GROUP: 'Tokyo-A'})
        self.s = replace(self.s, paused=True)
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '暂停'):
            self.use(2)
        self.assertEqual(before, self.store.data)
        self.store.remember({GROUP: VPS})
        self.use(2)
        self.assertEqual(self.store.picks[GROUP], VPS)

    def test_bound_pair_is_retained_or_the_entire_edit_is_rejected(self):
        self.mark(3)
        self.store.remember({GROUP: VPS})
        item, packets = prepare(self.store, self.store.mix)
        pairs = discover(item, packets, target_sources(self.store, item, packets), self.store.items)
        self.s = replace(self.s, group_policies={GROUP: {'ssh_pair': pairs[VPS].tag}})
        self.use(2)
        before = deepcopy(self.store.data)
        with self.assertRaisesRegex(Problem, '同机主备'):
            self.mark(3, False)
        self.assertEqual(before, self.store.data)

    def test_visual_parent_is_not_a_substitute_for_a_physical_id(self):
        self.store.row(4)['display_parent'] = 3
        self.assertEqual(self.store.display_groups.owner(4), 3)
        self.mark(4)
        self.use(2)
        self.assertEqual(self.store.selected, (2, 4))
        self.assertEqual(self.store.resident_ids, (4,))
        self.assertNotIn(3, self.store.read_ids)

    def test_auto_folded_local_source_does_not_pin_visible_owner(self):
        self.store.physical = SourceGroups(owners={4: 3})
        self.mark(4)
        self.use(2)
        self.assertEqual(self.store.resident_ids, (4,))
        self.assertEqual(self.store.selected, (2, 4))
        self.assertNotIn(3, self.store.read_ids)

    def test_selection_stamp_tracks_filters_but_not_remembered_picks(self):
        self.mark(3)
        self.backend.mix_sources([1, 3], {'3': ['US']}, self.s)
        before = plan_key(self.store)
        self.store.remember({GROUP: VPS})
        self.assertEqual(plan_key(self.store), before)
        self.store.mix['excluded']['3'].append('Tokyo-B')
        self.assertNotEqual(plan_key(self.store), before)

    def test_live_pick_snapshot_can_advance_revision_without_losing_selection(self):
        self.mark(3)
        self.backend.core = SimpleNamespace(settings=self.s)
        self.backend._remember_current = lambda: self.store.remember({GROUP: VPS})
        self.backend._install = lambda target, raw, commit, settings: commit(target['picks'])
        self.use(2)
        self.assertEqual(self.store.selected, (2, 3))
        self.assertEqual(self.store.picks, {GROUP: VPS})

    def test_changed_selection_during_validation_wins_over_old_toggle(self):
        def changed():
            self.store.commit(self.store.items, 2)
            return True

        self.backend.selection_valid = changed
        with self.assertRaisesRegex(Problem, '目录已变化'):
            self.mark(3)
        self.assertEqual(self.store.selected, (2,))
        self.assertFalse(self.store.resident_ids)

    def test_changed_selection_during_live_snapshot_aborts_before_install(self):
        self.backend.core = SimpleNamespace(settings=self.s)
        self.backend._remember_current = lambda: self.store.commit(self.store.items, 2)
        self.backend._install = lambda *args: self.fail('不应安装旧组合')
        with self.assertRaisesRegex(Problem, '目录已变化'):
            self.mark(3)
        self.assertEqual(self.store.selected, (2,))
        self.assertFalse(self.store.resident_ids)

    def test_stale_catalog_and_invalid_flags_never_publish(self):
        old = self.store.revision
        self.mark(3)
        before = deepcopy(self.store.data)
        with self.assertRaises(Problem):
            self.backend.set_resident(self.store.row(4), True, self.s, expected=old)
        for ids in ([3, 3], [True], [9], '3'):
            with self.subTest(ids=ids), self.assertRaises(Problem):
                self.store.parse(dict(self.store.data, resident_ids=ids))
        with self.assertRaises(Problem):
            self.store.parse(dict(self.store.data, mix=dict(self.store.mix, resident_added=[1])))
        self.assertEqual(before, self.store.data)

    def test_failed_install_or_publish_leaves_both_flag_and_membership_unchanged(self):
        before = deepcopy(self.store.data)
        self.backend.core = SimpleNamespace(settings=self.s)
        self.backend._remember_current = lambda: None

        def fail(target, raw, commit, settings):
            self.assertEqual(target['id'], 1)
            self.assertEqual(self.store.data, before)
            raise Problem('未确认切换')

        self.backend._install = fail
        with self.assertRaisesRegex(Problem, '未确认切换'):
            self.mark(3)
        self.assertEqual(self.store.data, before)
        self.backend._install = lambda target, raw, commit, settings: commit({GROUP: VPS})
        with patch.object(self.store, '_publish', side_effect=OSError('full')), self.assertRaises(OSError):
            self.mark(3)
        self.assertEqual(self.store.data, before)
        self.mark(3)
        self.assertEqual(self.store.picks, {GROUP: VPS})
        self.assertEqual(self.store.resident_ids, (3,))
