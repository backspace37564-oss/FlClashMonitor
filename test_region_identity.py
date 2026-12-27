"""Classic region identity and refresh, without starting a client, GUI or network."""
from contextlib import closing
from copy import deepcopy
import json
from queue import SimpleQueue
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

import classic_region_sources as sources
import exit_regions as geo
import monitor
from source_priority import classic_scope
import test_accepted_provider as accepted
from test_classic_multisub import MAIN, EXTRA
import test_managed_regions as fixtures


class Inventory(dict):
    pass


class RegionIdentity(unittest.TestCase):
    def install(self, *, legacy=False):
        fixture = fixtures.ManagedRegions()
        self.addCleanup(fixture.doCleanups)
        self.store = fixture.install(legacy=legacy)
        self.groups = fixture.groups
        self.book = fixture.book
        self.rows = Inventory(fixture.rows)
        self.rows.priority_scope = fixture.scope
        return self.groups['default'][0]

    def scan(self, groups, change=None):
        self.sent = []
        self.resolved = {}

        def capture(folder, raw, names, flag, report):
            configured = {r['name'] for r in yaml.safe_load(raw)['proxies']}
            for name in names:
                self.sent.append((name, name in configured))
                report(name, 'GB')
            if change:
                change()

        scope = self.rows.priority_scope
        with patch.object(geo, 'scan_raw', capture):
            outcomes = geo._scan_sources(self.store.root, self.store.settings, groups, threading.Event(),
                                         SimpleQueue(), rows=self.rows, profile=scope.profile,
                                         scope=scope, resolved=self.resolved)
        self.assertTrue(all(present for _, present in self.sent))
        self.book.entries.update({key: (code, int(time.time())) for key, code in outcomes.items()})
        self.book.apply(self.store.settings, self.rows)
        return outcomes

    def test_profile_update_before_core_reload_cannot_measure_a_different_server(self):
        name = self.install()
        self.rows[name].update(server='example.invalid', port=443)
        changed = deepcopy(self.store.config)
        changed['proxies'][0]['server'] = 'changed.invalid'
        self.store.profile(MAIN).write_bytes(yaml.safe_dump(changed).encode())
        self.rows.priority_scope = classic_scope(self.store.settings)
        # The same mismatch must also be caught when the controller omits its server.
        other = self.groups['default'][1]
        for exposed in (True, False):
            if not exposed:
                del self.rows[name]['server']
            self.assertEqual(len(self.scan({'default': [name, other]})), 1)
            self.assertEqual(self.sent, [(other, True)])
            self.assertIsNone(monitor.measured_area(name, self.rows))

    def test_pending_profile_switch_cannot_assign_b_to_a_even_before_scope_is_attached(self):
        name = self.install()
        self.assertTrue(self.scan({'default': [name]}))
        self.store.activate(EXTRA)
        self.rows.priority_scope = classic_scope(self.store.settings)
        self.assertFalse(self.scan({'default': [name]}))
        self.assertFalse(self.sent)
        self.assertIsNone(monitor.measured_area(name, self.rows))
        self.book.apply(self.store.settings, dict(self.rows))
        self.assertIsNone(monitor.measured_area(name, self.rows))

    def test_old_export_with_missing_fields_accepts_same_node_but_not_contradictions(self):
        name = self.install(legacy=True)
        self.rows[name] = {}
        self.assertTrue(self.scan({'default': [name]}))
        self.assertEqual(monitor.region(name, self.rows), '英国')
        for fields in ({'type': 'Vless'}, {'port': 8443}, {'server': 'other.invalid'}):
            self.rows[name] = fields.copy()
            self.book.apply(self.store.settings, self.rows)
            self.assertIsNone(monitor.measured_area(name, self.rows))
            self.assertFalse(self.scan({'default': [name]}))
            self.assertFalse(self.sent)

    def test_ordinary_file_same_name_needs_matching_endpoint_and_runtime_id(self):
        name = self.install()
        store = self.store
        cache = store.caches['AMAZON'].parent / ('d' * 32)
        node = dict(store.config['proxies'][0], server='file.invalid')
        cache.write_bytes(yaml.safe_dump({'proxies': [node]}).encode())
        store.config097['proxy-providers']['Ordinary'] = {'type': 'file', 'path': str(cache)}
        store.publish('c' * 32)
        self.rows.priority_scope = classic_scope(store.settings)
        self.rows[name].update({'provider-name': 'Ordinary', 'id': 'A', 'server': 'example.invalid'})
        self.assertFalse(self.scan({'Ordinary': [name]}))
        self.assertFalse(self.sent)
        self.rows[name]['server'] = 'file.invalid'
        self.assertTrue(self.scan({'Ordinary': [name]}))
        self.assertEqual(monitor.region(name, self.rows), '英国')
        self.rows[name]['id'] = 'B'
        self.book.apply(store.settings, self.rows)
        self.assertIsNone(monitor.measured_area(name, self.rows))
        self.rows[name] = {'provider-name': '', 'type': 'Trojan', 'id': 'A'}
        self.book.apply(store.settings, self.rows)
        self.assertIsNone(monitor.measured_area(name, self.rows))

    def test_quota_update_does_not_erase_main_or_attachment_results(self):
        name = self.install()
        other = self.groups['AMAZON'][0]
        def quota():
            with closing(sqlite3.connect(self.store.db)) as db, db:
                db.execute('UPDATE profiles SET subscription_info=? WHERE id=?',
                           (json.dumps({'upload': 100, 'download': 200}), MAIN))
        self.assertEqual(len(self.scan({'default': [name], 'AMAZON': [other]}, quota)), 2)
        self.assertEqual(set(self.resolved), {name, other})
        with patch.object(sources, 'local_index') as parse:
            self.book.apply(self.store.settings, self.rows)
            parse.assert_not_called()

    def test_changed_attachment_only_revokes_its_own_result(self):
        name = self.install()
        other = self.groups['AMAZON'][0]
        def change():
            self.store.caches['AMAZON'].write_bytes(self.store.sources['一毛机场'].read_bytes())
        self.assertEqual(len(self.scan({'AMAZON': [other], 'default': [name]}, change)), 1)
        self.assertEqual(set(self.resolved), {name})
        self.assertEqual(monitor.measured_area(name, self.rows), '英国')
        self.assertIsNone(monitor.measured_area(other, self.rows))

    def test_generated_prefix_only_is_ignored_before_measurement_and_after_expiry(self):
        store = accepted.AcceptedProvider()
        self.addCleanup(store.doCleanups)
        store.setUp()
        with closing(sqlite3.connect(store.db)) as db, db:
            db.execute('UPDATE profiles SET label=? WHERE id=?', ('香港备用', EXTRA))
        raw = yaml.safe_load(store.profile(EXTRA).read_bytes())
        native = '[香港备用] 东京原生'
        raw['proxies'][1]['name'] = native
        store.profile(EXTRA).write_bytes(yaml.safe_dump(raw).encode())
        store.install()
        self.assertEqual(store.hydrate(profile_id=MAIN).hydrated['香港备用'], 22)
        name = store.live['香港备用']['proxies'][0]['name']
        self.assertEqual(name, '[香港备用] 东京 0')
        rows = {n: {'type': 'Trojan', 'provider-name': '香港备用'} for n in (name, native)}
        rows['G'] = {'type': 'Selector', 'now': name, 'all': [name, native]}
        book = geo.ClassicBook(store.root)
        book.apply(store.settings, rows)
        self.assertEqual(monitor.region_label(name, rows), '≈日本')
        self.assertEqual(monitor.region_label(native, rows), '≈香港')
        self.assertEqual(monitor.candidate_pool(rows, 'G', {'regions': ['日本']}).nodes, (name,))
        rows[name]['_exit'] = ('英国', time.time() + 60)
        self.assertEqual(monitor.region(name, rows), '英国')
        with patch('time.time', return_value=time.time() + 120):
            self.assertEqual(monitor.region_details(name, rows), ('日本', '≈日本'))
        self.assertEqual(monitor.region(name, json.loads(json.dumps(rows))), '香港')

    def test_scan_receipt_uses_worker_results_without_parsing_again(self):
        name = self.install()
        results = self.scan({'default': [name]})
        self.rows[name].pop('_exit')
        app = SimpleNamespace(data=self.rows, s=self.store.settings, active_page=1,
                              connection_stale=False, status=Mock())
        scan = geo.Scan.__new__(geo.Scan)
        scan.pane = SimpleNamespace(app=app, local=False, geo_btn=Mock(), refresh=Mock())
        scan.stop, scan.book = threading.Event(), self.book
        with patch.object(self.book, 'put'), patch.object(self.book, 'apply') as parse:
            scan.finish(scan.stop, 'done', scan.context(), results, 1, self.resolved)
            parse.assert_not_called()
        self.assertEqual(monitor.measured_area(name, self.rows), '英国')

    def test_quiet_refresh_repaints_once_when_a_measurement_expires(self):
        import test_home_exit as home
        view = home.HomeExit()
        self.addCleanup(view.doCleanups)
        view.setUp()
        app = view.app
        view.data[home.A]['_exit'] = ('英国', home.NOW + 1)
        app.apply_node_snapshot(deepcopy(view.data))
        app.render.reset_mock()
        self.assertFalse(app.apply_node_snapshot(deepcopy(view.data), quiet=True))
        view.wall.return_value += 2
        self.assertTrue(app.apply_node_snapshot(deepcopy(view.data), quiet=True))
        self.assertFalse(app.apply_node_snapshot(deepcopy(view.data), quiet=True))
        app.render.assert_called_once()
