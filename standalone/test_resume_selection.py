"""Offline selection only. No files, widgets, controller or core instance."""
from dataclasses import replace
import time
from types import SimpleNamespace
import unittest

from exit_regions import Book, digest, local_key, selection
from monitor import Settings
from .engine import connection_choice, startup_preference
from .group_plan import identities, preferred, rows, uses
from .policy_scope import GROUPS, connection_policy, fingerprint, verify_pins
from .poolset import propose
from .preflight import _policies, verify_mix_resume
from .source_groups import SourceGroups
from .sources import Problem


GROUP = GROUPS[0]
NAME = '美国 01'
SECOND = NAME + ' 〔2〕'


class ResumeSelection(unittest.TestCase):
    def setUp(self):
        items = [dict(id=i, number=i, name=f'来源{i}', names=[NAME], blob=str(i)) for i in (1, 2)]
        book = Book.__new__(Book)
        book.entries = {digest(local_key(items[1]), NAME): ('US', int(time.time()))}
        self.store = SimpleNamespace(items=items, selected=(1,), mix={}, picks={GROUP: NAME},
                                     areas=book, recovery_required=False, source_groups=SourceGroups())
        self.settings = Settings(group_policies={GROUP: dict(regions=['美国'])})
        self.apply_mix([1, 2])

    def apply_mix(self, ids):
        mix = propose(self.store, ids, {}, self.settings)
        self.store.mix, self.store.selected, self.store.picks = mix, tuple(mix['ids']), mix['picks']
        self.origins = identities(self.store)
        self.areas = selection(self.store, self.origins)

    def row(self):
        return next(r for r in rows(self.settings, self.store) if r.group == GROUP)

    def test_saved_name_is_fallback_only_until_measured_exit_fails(self):
        policy = connection_policy(self.settings, GROUP, NAME, self.origins, self.areas)
        nodes = tuple(self.origins)
        self.assertEqual(startup_preference(policy, nodes, NAME, NAME, self.areas), SECOND)
        for delays, expected in (({NAME: 5, SECOND: 80}, SECOND), ({NAME: 5}, NAME)):
            self.assertEqual(connection_choice(nodes, ('美国',), self.areas, NAME,
                                               paused=False, delays=delays), expected)
        self.assertIn('实测优先', self.row().note)
        self.assertIn('来源1', self.row().note)
        self.assertEqual(uses(self.settings, self.store, self.origins), {(1, NAME): ('google',)})
        self.assertEqual(self.store.picks, {GROUP: NAME})

    def test_measured_wrong_region_cannot_fall_back_to_its_name(self):
        key = digest(local_key(self.store.items[0]), NAME)
        self.store.areas.entries[key] = ('GB', int(time.time()))
        areas = selection(self.store, self.origins)
        self.assertIsNone(connection_choice(tuple(self.origins), ('美国',), areas, NAME,
                                            paused=False, delays={NAME: 5}))
        self.assertFalse(preferred(self.settings, self.store, GROUP, self.origins))
        for paused, code in ((False, 'pick.outside'), (True, 'pick.paused')):
            settings = replace(self.settings, paused=paused)
            self.assertEqual([i.code for i in _policies(self.store, settings, self.origins)], [code])

    def test_same_origin_survives_label_change(self):
        self.store.picks[GROUP] = SECOND
        previous = self.store.picks.copy()
        self.apply_mix([2])
        verify_mix_resume(replace(self.settings, paused=True), previous, self.store.picks)
        self.assertEqual(self.store.picks, {GROUP: NAME})
        self.assertEqual(uses(self.settings, self.store, self.origins), {(2, NAME): ('google',)})
        self.assertIn('优先使用', self.row().note)

    def test_paused_mix_cannot_reset_a_removed_pick_to_a_same_named_first_choice(self):
        paused = replace(self.settings, paused=True)
        mix = propose(self.store, [2], {}, paused)
        self.assertNotIn(GROUP, mix['picks'])
        with self.assertRaisesRegex(Problem, '暂停'):
            verify_mix_resume(paused, self.store.picks, mix['picks'])
        verify_mix_resume(self.settings, self.store.picks, mix['picks'])
        verify_mix_resume(paused, {}, mix['picks'])
        self.assertEqual(self.store.picks, {GROUP: NAME})

    def test_paused_or_locked_preference_is_not_demoted(self):
        self.settings = replace(self.settings, paused=True)
        self.assertIn('优先使用', self.row().note)
        self.assertFalse(list(_policies(self.store, self.settings, self.origins)))
        self.assertEqual(connection_choice(tuple(self.origins), ('美国',), self.areas, NAME,
                                           paused=True, delays={NAME: 80, SECOND: 5}), NAME)
        pin = dict(pinned_node=NAME, pinned_origin=fingerprint(NAME, (1, NAME)), regions=['美国'])
        self.settings = Settings(group_policies={GROUP: pin})
        self.assertIn('已锁定', self.row().note)
        with self.assertRaises(Problem):
            self.apply_mix([2])
        self.store.picks[GROUP] = SECOND
        paused = replace(self.settings, paused=True)
        mix = propose(self.store, [1], {}, paused)
        verify_mix_resume(paused, self.store.picks, mix['picks'])

    def test_offline_commit_cannot_swap_origin_behind_pause(self):
        from unittest.mock import Mock
        from .backend import Backend
        backend = Backend.__new__(Backend)
        backend.sources, backend.core = self.store, None
        self.store.commit = Mock()
        self.store.read = lambda item: ('', b'')
        for settings in (replace(self.settings, paused=True),
                         replace(self.settings, route_cooldowns={'google': time.time() + 100})):
            with self.assertRaisesRegex(Problem, '移除上次选点'):
                backend.mix_sources([2], {}, settings)
            self.store.commit.assert_not_called()
        backend.mix_sources([1], {}, self.settings)
        self.assertEqual(self.store.commit.call_args.kwargs['mix']['picks'][GROUP], NAME)

    def test_invalid_origin_proof_cannot_mark_a_same_named_pin(self):
        for proof in ('', None, fingerprint(NAME, (2, NAME))):
            pin = dict(pinned_node=NAME, pinned_origin=proof)
            self.settings = Settings(group_policies={GROUP: pin})
            with self.assertRaises(Problem):
                verify_pins(self.settings, self.store)
            self.assertFalse(preferred(self.settings, self.store, GROUP, self.origins))
            self.assertEqual(self.row().title, '锁定节点待核对')
        legacy = Settings(group_policies={GROUP: dict(pinned_node=NAME)})
        verify_pins(legacy, self.store)
        self.assertEqual(preferred(legacy, self.store, GROUP, self.origins), NAME)

    def test_missing_pick_is_not_a_first_connection_during_pause_with_priority_or_cooldown(self):
        self.apply_mix([2])
        self.assertNotIn(GROUP, self.store.picks)
        for settings in (
            Settings(paused=True, group_policies={GROUP: dict(source_priority=[2])}),
            Settings(route_cooldowns={'google': time.time() + 300}),
        ):
            self.settings = settings
            with self.assertRaises(Problem):
                connection_policy(self.settings, GROUP, None, self.origins, self.areas)
            issues = _policies(self.store, self.settings, self.origins)
            self.assertEqual([(i.code, i.level, i.group) for i in issues], [('pick.paused', 'error', GROUP)])
            self.assertIn('预选', self.row().title)
