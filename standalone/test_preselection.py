"""Temporary Windows catalog. Never acquire a system proxy lease."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitor import Settings
from .backend import Backend
from .engine import BINARY, Core, GROUPS, startup_preference
from .policy_scope import tag_changes
from .sources import Problem, Sources
from .test_independent import Registry

G, H = GROUPS[:2]
US, UK = 'US-test', 'UK-test'


class Preselection(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reg = Registry()
        self.b = Backend(self.home, self.reg)
        self.addCleanup(self.b.disconnect)
        self.store = self.b.sources
        self.s = Settings()
        self.a, self.b2 = [self.add(n) for n in (1, 2)]

    def add(self, n):
        raw = ('proxies:\n' + ''.join(
            f' - {{name: {name}, type: http, server: 127.0.0.1, port: {n}}}\n'
            for name in (US, UK))).encode()
        return self.store.save(f'Test {n}', '', raw, '', lambda _: [US, UK], activate=False)

    def choose(self, row, name, group=G, *, settings=None, stamp=None):
        s = settings or self.s
        if stamp is None:
            stamp = self.b.preselection_stamp(s, group)
        return self.b.preselect(s, group, row['id'], name, expected=stamp)

    def snapshot(self):
        return self.store.index.read_bytes(), self.store.backup.read_bytes()

    @patch('standalone.backend.inspect', return_value=(US, UK))
    def test_mix_keeps_origins_and_dormant_picks(self, probe):
        self.choose(self.a, UK)
        ids = [self.a['id'], self.b2['id']]
        self.b.mix_sources(ids, {}, self.s)
        answer = self.choose(self.b2, US)
        self.assertEqual(answer['previous'], UK)
        self.assertEqual(answer['label'], 'US-test 〔2〕')
        self.choose(self.a, US, H)
        before = self.snapshot()
        self.assertFalse(self.choose(self.b2, US)['changed'])
        self.assertEqual(self.snapshot(), before)
        reopened = Sources(self.home)
        self.assertEqual(reopened.picks, {G: 'US-test 〔2〕', H: US})
        self.assertEqual(reopened.active['picks'], {G: UK})
        self.assertEqual(self.reg.values, self.reg.original)

    def test_stale_excluded_wrong_source_and_policy(self):
        ids = [self.a['id'], self.b2['id']]
        stale = self.b.preselection_stamp(self.s, G)
        self.b.mix_sources(ids, {str(ids[1]): [US]}, self.s)
        current = self.b.preselection_stamp(self.s, G)
        restricted = replace(self.s, group_regions={G: ['英国']})
        before = self.snapshot()
        with self.assertRaisesRegex(Problem, '变化'):
            self.choose(self.a, US, stamp=stale)
        with self.assertRaisesRegex(Problem, '未启用'):
            self.choose(self.b2, US)
        with self.assertRaisesRegex(Problem, '未启用'):
            self.choose(dict(id=-1), UK)
        with self.assertRaisesRegex(Problem, '变化'):
            self.choose(self.a, US, settings=restricted, stamp=current)
        with self.assertRaisesRegex(Problem, '直连'):
            self.choose(self.a, US, 'DIRECT')
        self.assertEqual(self.snapshot(), before)

    def test_pin_and_explicit_regions(self):
        self.b.mix_sources([self.a['id'], self.b2['id']], {}, self.s)
        policies = tag_changes(self.s, {G: dict(pinned_node=US)}, self.store)
        locked = replace(self.s, group_policies=policies)
        before = self.snapshot()
        with self.assertRaisesRegex(Problem, '锁定'):
            self.choose(self.b2, US, settings=locked)
        for areas in ([], ['英国'], ['英国', '日本']):
            policy = {G: dict(mode='稳住 IP', regions=areas)}
            with self.assertRaisesRegex(Problem, '候选地区'):
                self.choose(self.a, US, settings=replace(self.s, group_policies=policy))
        self.assertEqual(self.snapshot(), before)
        policy = {G: dict(mode='稳住 IP', regions=['英国', '美国'])}
        with patch('standalone.backend.inspect', return_value=(US, UK)):
            self.choose(self.a, US, settings=replace(self.s, group_policies=policy))
        self.assertEqual(Sources(self.home).picks[G], US)

    def test_file_identity_and_actual_membership(self):
        before = self.snapshot()
        with patch('standalone.backend.inspect', return_value=(UK,)):
            with self.assertRaisesRegex(Problem, '实际节点'):
                self.choose(self.a, US)
        self.store.file(self.a).write_bytes(self.store.file(self.b2).read_bytes())
        with self.assertRaisesRegex(Problem, '不匹配'):
            self.choose(self.a, US)
        self.assertEqual(self.snapshot(), before)

    def test_probe_cannot_overwrite_newer_choice_or_run_during_start(self):
        with self.b._connection_lock:
            with self.assertRaisesRegex(Problem, '正在连接'):
                self.choose(self.a, US)

        def change(*args):
            self.store.remember({G: UK})
            return US, UK

        with patch('standalone.backend.inspect', side_effect=change):
            with self.assertRaisesRegex(Problem, '变化'):
                self.choose(self.a, US)
        self.assertEqual(Sources(self.home).picks, {G: UK})

    def test_startup_uses_all_regions_and_never_treats_stale_picks_as_locks(self):
        policy = dict(mode='稳住 IP', regions=['美国', '英国'])
        self.assertEqual(startup_preference(policy, (UK, US), 'missing', UK), UK)
        self.assertEqual(startup_preference(policy, (UK, US), UK, US), UK)
        self.assertEqual(startup_preference(policy, (UK,), UK, UK), UK)
        with self.assertRaisesRegex(Problem, '调整地区'):
            startup_preference(policy, ('日本 1',), UK, UK)
        self.assertEqual(startup_preference(dict(policy, pinned_node=UK), (UK, US), US, US), UK)
        with self.assertRaisesRegex(Problem, '锁定'):
            startup_preference(dict(policy, pinned_node=UK), (US,), US, US)

    @unittest.skipUnless(BINARY.is_file(), 'Requires the bundled Windows core')
    def test_local_only_and_checked_connections_share_the_offline_preference_rules(self):
        self.choose(self.a, UK)
        settings = replace(self.s, group_policies={G:dict(mode='稳住 IP', regions=['美国','英国'])})
        for checked in (False, True):
            with patch.object(Core, 'delay_map', return_value={UK: 2, US: 41}):
                self.b.connect(settings, dedicated=checked)
            self.assertEqual(self.b.core.picks()[G], UK)
            self.b.disconnect()
        before = self.snapshot()
        bad = replace(settings, group_policies={G:dict(mode='稳住 IP', regions=['日本','德国'])})
        with self.assertRaisesRegex(Problem, '调整地区'):
            self.b.connect(bad, dedicated=False)
        self.assertIsNone(self.b.core)
        self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(BINARY.is_file(), 'Requires the bundled Windows core')
    def test_real_core_prefers_healthy_pick_then_live_choice_wins(self):
        self.choose(self.a, UK)
        self.b.sources = Sources(self.home)
        with patch.object(Core, 'delay_map', return_value={US: 5, UK: 80}):
            self.b.connect(self.s)
            self.assertEqual(self.b.core.picks()[G], UK)
            self.assertEqual(self.b.core.picks()[H], US)
            with self.assertRaisesRegex(Problem, '断开'):
                self.choose(self.a, US)
            self.b.core.choose(G, US)
            self.b.disconnect()
            self.assertEqual(Sources(self.home).picks[G], US)
            stale = self.b.preselection_stamp(self.s, G)
            before = self.snapshot()
            self.b.connect(self.s)
            self.assertEqual(self.b.core.picks()[G], US)
            self.b.disconnect()
            self.assertEqual(self.snapshot(), before)
            with self.assertRaisesRegex(Problem, '变化'):
                self.choose(self.a, UK, stamp=stale)
        self.assertEqual(self.reg.values, self.reg.original)
