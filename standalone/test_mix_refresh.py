"""Isolated Windows catalog. No controller, traffic or system proxy."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desk_preferences import Preferences, capture, restore, star_key
from .poolset import outline, prepare, propose
from .sources import Problem, Sources


class MixRefresh(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.s = Sources(self.home)
        self.a, self.b = [self.save(None, ['X', 'Y', 'Z']) for _ in range(2)]
        self.ids = [self.a['id'], self.b['id']]
        self.key = str(self.b['id'])

    def save(self, old, names, install=None):
        raw = ('fixture-' + ','.join(names)).encode()
        return self.s.save('Same', '', raw, '', lambda _: names, old=old,
                           activate=False, install=install)

    def mix(self, skip):
        m = propose(self.s, self.ids, skip, None)
        self.s.commit(self.s.items, self.ids[0], mix=m)

    def origins(self):
        return outline(self.s.items, self.s.selected, self.s.mix['excluded'])[1]

    def files(self):
        return {p.name: p.read_bytes() for p in self.s.folder.iterdir() if p.is_file()}

    def test_filtered_refresh_and_returning_member_survive_restart(self):
        self.mix({self.key: ['Y']})
        self.s.remember({'g': 'X 〔2〕', 'h': 'X'})
        self.save(self.b, ['X', 'Y', 'New'])
        self.s = Sources(self.home)
        self.assertNotIn('New 〔2〕', self.origins())
        self.mix({str(self.a['id']): ['Z'], self.key: ['Y', 'New']})
        self.save(self.s.items[1], ['Z', 'New', 'X', 'Y'])
        self.s = Sources(self.home)
        self.assertEqual(self.origins()['Z 〔2〕'], (self.b['id'], 'Z'))
        self.assertNotIn('Y 〔2〕', self.origins())
        self.assertNotIn('New 〔2〕', self.origins())
        self.assertEqual(self.s.picks, {'g': 'X 〔2〕', 'h': 'X'})
        self.assertNotIn('missing_selected', self.s.mix)

    def test_revising_same_subset_does_not_revive_absent_members(self):
        self.mix({self.key: ['Y']})
        self.save(self.b, ['X', 'Y', 'New'])
        self.mix({self.key: ['Y']})
        self.save(self.s.items[1], ['X', 'Y', 'New', 'Z'])
        self.assertIn('New 〔2〕', self.origins())
        self.assertNotIn('Z 〔2〕', self.origins())

    def test_entire_source_follows_additions(self):
        self.mix({self.key: ['Y']})
        self.save(self.a, ['X', 'Y', 'Z', 'New'])
        self.assertEqual(self.origins()['New'], (self.a['id'], 'New'))
        self.assertNotIn('Y 〔2〕', self.origins())

    def test_no_silent_substitute_or_active_pick_loss(self):
        self.mix({self.key: ['Y', 'Z']})
        before = self.files()
        install = Mock()
        with self.assertRaisesRegex(Problem, '至少选一个'):
            self.save(self.b, ['Y', 'New'], install)
        install.assert_not_called()
        self.assertEqual(self.files(), before)
        self.s.select(self.a)
        self.s.remember({'g': 'X'})
        before = self.files()
        with self.assertRaises(Problem):
            self.save(self.s.active, ['Y', 'New'])
        self.assertEqual(self.files(), before)

    def test_staging_matches_commit_and_failure_keeps_old_files(self):
        self.mix({self.key: ['Y']})
        self.s.remember({'g': 'X 〔2〕'})
        before = self.files()

        def install(item, raw, publish):
            target, packets = prepare(self.s, self.s.mix, replacement=item)
            self.assertEqual(packets[1][1], {'X 〔2〕': 'X'})
            self.assertEqual(packets[1][2], raw)
            self.assertEqual(target['picks'], {'g': 'X 〔2〕'})
            publish(target['picks'])

        with patch.object(self.s, 'commit', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                self.save(self.b, ['X', 'Y', 'New'], install)
        self.assertEqual(self.files(), before)
        self.save(self.b, ['X', 'Y', 'New'], install)
        reopened = Sources(self.home)
        _, packets = prepare(reopened, reopened.mix)
        self.assertEqual(packets[1][1], {'X 〔2〕': 'X'})

    def test_inactive_refresh_keeps_identity_stars_and_valid_history(self):
        self.s.select(self.b)
        self.s.remember({'g': 'X', 'h': 'Y'})
        old = self.s.active
        prefs = Preferences(self.home)
        prefs.toggle_star(star_key(old['id'], 'Y'))
        self.s.select(self.a)
        self.s.remember({'g': 'X'})
        current = self.s.active
        fresh = self.save(old, ['Y', 'New'])
        self.assertEqual((fresh['id'], fresh['number']), (old['id'], old['number']))
        self.assertEqual(fresh['picks'], {'h': 'Y'})
        reopened = Sources(self.home)
        self.assertEqual(reopened.active, current)
        self.assertEqual(reopened.items[1], fresh)
        stars = Preferences(self.home).stars
        self.assertIn(star_key(fresh['id'], 'Y'), stars)
        self.assertNotIn(star_key(current['id'], 'Y'), stars)

    def test_dormant_exclusion_does_not_make_identical_plan_dirty(self):
        from all_nodes import AllNodes
        self.mix({self.key: ['Y']})
        self.save(self.b, ['X', 'Z'])
        groups = [(p['id'], p['name'], p['names']) for p in self.s.items]
        baseline = {k: set(v) for k, v in self.s.mix['excluded'].items()}
        ids, skip = restore(groups, capture(groups, self.ids, baseline))
        pane = SimpleNamespace(groups=groups, ids=ids, skip=skip, baseline_skip=baseline,
                               app=SimpleNamespace(backend=SimpleNamespace(sources=self.s)),
                               render=Mock())
        AllNodes.normalize(pane)
        self.assertFalse(pane.dirty)
        skip[self.key].add('X')
        AllNodes.normalize(pane)
        self.assertTrue(pane.dirty)
        self.assertEqual(self.s.mix['excluded'][self.key], ['Y'])
