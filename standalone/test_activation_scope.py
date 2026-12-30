"""Windows temporary catalog, fake registry, loopback fixtures only."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from monitor import Settings
from .backend import Backend
from .engine import BINARY, Core, GROUPS
from .policy_scope import connection_policy, preselection_label, tag_changes
from .preflight import check
from .sources import Problem, Sources
from .test_independent import Registry

G, US, UK = GROUPS[0], 'US-test', 'UK-test'


class ActivationScope(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        reg = Registry()
        self.b = Backend(self.home, reg)
        self.enterContext(patch('flclash_setup.local_backend', self.b))
        self.addCleanup(lambda: self.assertEqual(reg.values, reg.original))
        self.addCleanup(self.b.disconnect)
        self.store = self.b.sources
        self.s = Settings()
        self.a, self.other = [self.add(n) for n in (1, 2)]

    def add(self, port, old=None, names=(US, UK), **options):
        data = 'proxies:\n' + ''.join(
            f' - {{name: {n}, type: http, server: 127.0.0.1, port: {port}}}\n' for n in names)
        return self.store.save('Same', '', data.encode(), '', lambda _: names, old,
                               activate=False, **options)

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.store.folder.iterdir() if p.is_file()}

    def test_persisting_confirmed_picks_preserves_only_live_context(self):
        store = self.store
        origin = store.revision
        for node in (US, UK):
            previous = store.revision
            store.remember({G: node})
            self.assertNotEqual(store.revision, previous)
            self.assertEqual(store.live_revision, origin)
            self.assertEqual(store.picks[G], node)
            with self.assertRaises(Problem):
                store.commit(store.items, store.data['active'], expected=previous)
        store.remember({G: US}, group=G)
        self.assertEqual(store.live_revision, store.revision)
        self.assertNotEqual(store.live_revision, origin)
        offline = store.revision
        store.remember({G: UK})
        self.assertEqual(store.live_revision, offline)
        store.commit(store.items, self.other['id'], expected=store.revision)
        self.assertEqual(store.live_revision, store.revision)
        self.assertNotEqual(store.live_revision, offline)

    def test_known_routes_only(self):
        routes = dict(self.s.route_bindings, other='DIRECT', future=G)
        s = replace(self.s, route_bindings=routes, group_regions={GROUPS[-1]: []})
        self.assertFalse(check(self.b, s))
        self.assertEqual(preselection_label(s, G, self.store, self.a['id'], US), US)
        for change in (dict(codex='DIRECT'), dict(codex=G), dict(domestic=G)):
            bad = replace(s, route_bindings={**routes, **change})
            self.assertEqual([i.code for i in check(self.b, bad)], ['routes.invalid'])
            with patch('standalone.backend.Core') as core, self.assertRaises(Problem):
                self.b.connect(bad)
            core.return_value.start.assert_not_called()

    def test_pin_survives_rename_and_can_return_to_proven_origin(self):
        policies = tag_changes(self.s, {G: dict(pinned_node=US)}, self.store)
        locked = replace(self.s, group_policies=policies)
        a = self.store.rename(self.a, '工作')
        self.assertFalse(check(self.b, locked))
        before = self.snapshot()
        with self.assertRaises(Problem):
            self.store.save('New', '', b'new-data', '', lambda _: [US], settings=locked)
        self.assertEqual(self.snapshot(), before)
        self.store.select(self.other)
        self.assertEqual(check(self.b, locked)[0].code, 'pin.origin')
        before = self.snapshot()
        with self.assertRaises(Problem):
            self.b.mix_sources([self.other['id'], a['id']], {}, locked)
        with self.assertRaises(Problem):
            self.store.delete(a, settings=locked)
        with self.assertRaises(Problem):
            self.add(3, a, (UK,), settings=locked)
        self.assertEqual(self.snapshot(), before)
        self.b.use(a, locked)
        self.assertEqual(Sources(self.home).active, a)
        self.assertFalse(check(self.b, locked))

    def test_secondary_pin_checks_raw_name_not_display_suffix(self):
        ids = [self.a['id'], self.other['id']]
        self.b.mix_sources(ids, {}, self.s)
        pin = {G: dict(pinned_node=US + ' 〔2〕')}
        locked = replace(self.s, group_policies=tag_changes(self.s, pin, self.store))
        self.store.select(self.a)
        before = self.snapshot()
        with self.assertRaises(Problem):
            self.add(3, self.other, (UK,), settings=locked)
        self.assertEqual(self.snapshot(), before)
        self.b.mix_sources(ids, {}, locked)
        self.assertFalse(check(self.b, locked))

    def test_inactive_missing_legacy_row_only_affects_inventory(self):
        row = dict(self.other)
        row.pop('names')
        self.store.commit([self.a, row], self.a['id'])
        self.store.file(row).unlink()
        before = self.snapshot()
        with patch.object(self.store, 'read', side_effect=AssertionError):
            issue, = check(self.b, self.s)
        self.assertEqual((issue.code, issue.level, issue.source_id),
                         ('inventory.legacy', 'warning', row['id']))
        with self.assertRaisesRegex(Problem, '节点列表'):
            self.b.mix_sources([row['id']], {}, self.s)
        self.assertEqual(self.snapshot(), before)
        self.b.mix_sources([self.a['id']], {}, self.s)
        self.assertEqual(self.store.selected, (self.a['id'],))

    def test_cleared_is_not_waiting_or_pinned(self):
        s = replace(self.s, group_regions={G: []})
        self.assertEqual(check(self.b, s)[0].level, 'error')
        with self.assertRaisesRegex(Problem, '清空'):
            connection_policy(s, G, None, [US])
        for extra in (dict(awaiting_initial_regions=True), dict(pinned_node=US)):
            connection_policy(replace(s, group_policies={G: extra}), G, None, [US])
        self.store.remember({G: UK})
        self.assertEqual(check(self.b, s)[0].level, 'warning')
        with self.assertRaisesRegex(Problem, '清空'):
            connection_policy(s, G, UK, {US: 10})

    @unittest.skipUnless(BINARY.is_file(), 'Requires bundled Windows core')
    def test_cold_start_and_live_change_never_widen(self):
        s = replace(self.s, group_policies={G: dict(regions=[])})
        with self.assertRaisesRegex(Problem, '清空'):
            self.b.connect(s, dedicated=False)
        self.store.remember({G: UK})
        before = self.snapshot()
        with patch.object(Core, 'delay_map', return_value={US: 5}):
            with self.assertRaisesRegex(Problem, '清空'):
                self.b.connect(s)
        self.assertEqual(self.snapshot(), before)
        with patch.object(Core, 'delay_map', return_value={US: 5, UK: 80}):
            live, _ = self.b.connect(s)
            before = self.snapshot()
            with self.assertRaisesRegex(Problem, '清空'):
                self.b.use(self.other, live)
            self.assertEqual(self.b.core.picks()[G], UK)
            self.assertEqual(self.snapshot(), before)
