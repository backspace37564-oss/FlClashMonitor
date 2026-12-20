"""Windows DPAPI in a temporary catalog. No live core or system proxy."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitor import Settings
from .backend import Backend, GROUPS
from .sources import Problem, Sources
from .test_independent import Registry


class CatalogContract(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.b = Backend(self.home, Registry())
        self.s = self.b.sources
        self.names = ['US-test', 'UK-test']
        self.inspect = self.enterContext(patch('standalone.backend.inspect', return_value=self.names))
        self.core = self.enterContext(patch('standalone.backend.Core')).return_value

    def add(self, name):
        return self.s.save(name, '', b'fixture-' + name.encode(), '', self.inspect, activate=False)

    def snapshot(self):
        return self.s.index.read_bytes(), self.s.backup.read_bytes()

    def test_bad_offline_target_preserves_mix(self):
        a, b, c = map(self.add, 'ABC')
        mix = dict(ids=[a['id'], b['id']], excluded={str(b['id']): ['UK-test']},
                   picks={GROUPS[0]: 'US-test'})
        self.s.commit(self.s.items, a['id'], mix=mix)
        before = self.snapshot()
        path = self.s.file(c)
        path.unlink()
        for bad in (None, b'bad', self.s.file(a).read_bytes()):
            with self.subTest(missing=bad is None):
                if bad is not None:
                    path.write_bytes(bad)
                with self.assertRaises(Problem):
                    self.b.use(c, Settings())
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.s.mix, mix)
                self.assertEqual(Sources(self.home).mix, mix)

    def test_wrong_valid_ciphertext_blocks_connect_and_mirror(self):
        a, b = map(self.add, 'AB')
        self.s.file(a).write_bytes(self.s.file(b).read_bytes())
        with self.assertRaisesRegex(Problem, '不匹配'):
            self.b.connect(Settings())
        self.core.start.assert_not_called()
        self.s.index.write_bytes(b'broken')
        before = self.snapshot()
        locked = Sources(self.home)
        with self.assertRaisesRegex(Problem, '不匹配'):
            locked.restore_index(locked.recovery_plan())
        self.assertEqual(self.snapshot(), before)

    def test_empty_then_recover_with_unrelated_file(self):
        old = self.s.file(self.add('A'))
        self.s.index.unlink()
        self.s = Sources(self.home)
        self.s.restore_index(self.s.recovery_plan(), empty=True)
        old.write_bytes(b'unreadable')
        b = self.add('B')
        picks = {GROUPS[0]: 'UK-test'}
        self.s.remember(picks)
        self.s.index.unlink()
        locked = Sources(self.home)
        plan = locked.recovery_plan()
        self.assertEqual((plan[0], plan[3]), ('mirror', 1))
        locked.restore_index(plan)
        restored = Sources(self.home)
        self.assertEqual(restored.selected, (b['id'],))
        self.assertEqual(restored.picks, picks)
        self.assertEqual(old.read_bytes(), b'unreadable')

    def test_legacy_select_checks_names_before_binding(self):
        a, b = map(self.add, 'AB')
        rows = [dict(p) for p in self.s.items]
        for row in rows:
            row.pop('blob_sha256')
        self.s.commit(rows, a['id'])
        before = self.snapshot()
        self.inspect.return_value = ['different']
        with self.assertRaises(Problem):
            self.b.use(rows[1], Settings())
        self.assertEqual(self.snapshot(), before)
        self.inspect.return_value = self.names
        self.b.use(rows[1], Settings())
        self.s.file(b).write_bytes(self.s.file(a).read_bytes())
        reopened = Sources(self.home)
        self.assertEqual(reopened.active['id'], b['id'])
        with self.assertRaisesRegex(Problem, '不匹配'):
            reopened.read(reopened.active)

    def test_legacy_mix_binds_on_confirmation_even_if_picks_unchanged(self):
        a, b = map(self.add, 'AB')
        rows = [dict(p) for p in self.s.items]
        for row in rows:
            row.pop('blob_sha256')
        picks = {GROUPS[0]: 'US-test'}
        mix = dict(ids=[a['id'], b['id']], excluded={}, picks=picks)
        self.s.commit(rows, a['id'], mix=mix)
        before = self.snapshot()
        for row in rows:
            self.s.read(row)
        self.assertEqual(self.snapshot(), before)
        self.s.remember(picks)
        reopened = Sources(self.home)
        self.assertEqual(reopened.mix, mix)
        self.assertTrue(all('blob_sha256' in row for row in reopened.items))

    def test_unhealthy_pin_fails_before_remember(self):
        self.add('A')
        picks = {g: 'UK-test' for g in GROUPS}
        picks[GROUPS[0]] = 'US-test'
        self.s.remember(picks)
        before = self.snapshot()
        self.core.nodes = self.names
        self.core.picks.return_value = picks
        self.core.delay_map.return_value = {'UK-test': 10}
        self.core.api.proxies.return_value = {g: dict(now=n, all=self.names) for g, n in picks.items()}
        policy = {GROUPS[0]: dict(pinned_node='US-test')}
        with self.assertRaisesRegex(Problem, '锁定节点') as caught:
            self.b.connect(replace(Settings(), group_policies=policy))
        self.assertIn(GROUPS[0], str(caught.exception))
        self.core.close.assert_called_once()
        self.assertIsNone(self.b.core)
        self.assertEqual(self.snapshot(), before)
