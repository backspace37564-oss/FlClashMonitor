"""Region input and attribution only. No Tk, network, system key store or probe process."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import classic_multisub as multi
import classic_region_sources as sources
import exit_regions as geo
from monitor import measured_area, region_details
from source_priority import classic_scope
from standalone import flcache
import test_accepted_provider as accepted
from test_classic_multisub import AMAZON, EXTRA, MAIN, nodes
import test_host_controller as host


class ManagedRegions(unittest.TestCase):
    def install(self, *, legacy=False, single=False):
        fixture = self.store = host.HostController() if legacy else accepted.AcceptedProvider()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        if single:
            fixture.profile(AMAZON).write_bytes(yaml.safe_dump({'proxies':nodes(1)}).encode())
        if legacy:
            fixture.split_store()
        else:
            fixture.install()
        result = fixture.hydrate(profile_id=MAIN)
        self.assertEqual(result.hydrated, {**host.COUNTS, 'AMAZON':1 if single else 10})
        self.assertFalse(any(path.exists() for path in fixture.caches.values()))
        self.rows, self.groups = {}, {}
        for label, group in {'default':fixture.config, **fixture.live}.items():
            self.groups[label] = []
            for node in group['proxies']:
                name = node['name']
                self.assertNotIn(name, self.rows)
                self.rows[name] = {'type':'Trojan', 'provider-name':'' if label == 'default' else label}
                self.groups[label].append(name)
        self.book = geo.ClassicBook(fixture.root)
        self.scope = classic_scope(fixture.settings)
        return fixture

    def scan(self, groups, change=None):
        fixture = self.store
        sent = []

        def capture(folder, raw, names, stop, report):
            available = {n['name'] for n in yaml.safe_load(raw)['proxies']}
            for name in names:
                sent.append((name, name in available))
                report(name, 'GB')
            if change:
                change()

        with patch.object(geo, 'scan_raw', capture):
            result = geo._scan_sources(fixture.root, fixture.settings, groups, threading.Event(),
                                       SimpleQueue(), rows=self.rows, scope=self.scope, profile=self.scope.profile)
        self.assertTrue(all(found for _,found in sent))
        self.book.entries.update({k:(code,int(time.time())) for k,code in result.items()})
        self.book.apply(fixture.settings, self.rows)
        return [name for name,_ in sent], len(result)

    def test_accepted_and_legacy_all_85_use_runtime_names_after_cleanup(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                fixture = self.install(legacy=legacy)
                before = fixture.snapshot()
                sent, count = self.scan(self.groups)
                self.assertCountEqual(sent, self.rows)
                self.assertEqual(count, 85)
                self.assertEqual({measured_area(n,self.rows) for n in sent}, {'英国'})
                self.assertEqual(len(flcache.repair_choices()), 3)
                self.assertEqual(fixture.snapshot(), before)

    def test_single_resident_keeps_mounted_alias_when_original_changes(self):
        fixture = self.install(single=True)
        name, = self.groups['AMAZON']
        self.assertNotEqual(name, nodes(1)[0]['name'])
        fixture.profile(AMAZON).write_bytes(yaml.safe_dump({'proxies':nodes(4)}).encode())
        self.assertEqual(self.scan({'AMAZON':[name]}), ([name],1))
        self.assertEqual(region_details(name,self.rows), ('英国','英国'))
        self.assertTrue(all(measured_area(n,self.rows) is None for n in self.rows if n != name))

    def test_partial_scan_does_not_attribute_another_endpoint_or_an_unknown_name(self):
        fixture = self.install()
        good, changed, wrong = self.groups['AMAZON'][:3]
        self.rows[good]['id'] = 'first'
        self.rows[changed]['server'] = 'other.invalid'
        self.rows[wrong]['type'] = 'Vless'
        other = self.groups['default'][0]
        self.assertEqual(self.scan({'AMAZON':[good,changed,wrong,other]}), ([good],1))
        self.assertEqual(measured_area(good,self.rows), '英国')
        self.rows[good]['id'] = 'second'
        self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(good,self.rows))
        self.assertTrue(region_details(good,self.rows)[1].startswith('≈'))

    def test_same_name_new_snapshot_invalidates_even_same_size_and_timestamp(self):
        fixture = self.install()
        name = self.groups['AMAZON'][0]
        self.assertEqual(self.scan({'AMAZON':[name]}), ([name],1))
        cached = geo.classic_catalog(fixture.settings)['AMAZON']
        path = fixture.sources['AMAZON']
        info = path.stat()
        raw = path.read_bytes().partition(b'\n')[2]
        updated = raw.replace(b'example.invalid', b'another.invalid', 1)
        self.assertNotEqual(updated, raw)
        path.write_bytes(multi._owned_yaml(AMAZON, updated, MAIN))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(info.st_size, path.stat().st_size)
        self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(name,self.rows))
        with self.assertRaises(ValueError):
            sources.read(fixture.settings, cached)
        self.assertNotEqual(cached.signature, geo.classic_catalog(fixture.settings)['AMAZON'].signature)

    def test_foreign_residual_cache_or_damaged_marker_never_supplies_a_probe(self):
        fixture = self.install()
        label = 'AMAZON'
        name = self.groups[label][0]
        fixture.caches[label].write_bytes(fixture.sources['一毛机场'].read_bytes())
        self.assertNotIn(label, geo.classic_catalog(fixture.settings))
        self.assertEqual(self.scan({label:[name]}), ([],0))
        fixture.caches[label].unlink()
        fixture.sources[label].write_bytes(fixture.sources['一毛机场'].read_bytes())
        self.assertEqual(self.scan({label:[name]}), ([],0))
        self.assertIn('一毛机场', geo.classic_catalog(fixture.settings))

    def test_profile_switch_during_checked_read_rejects_the_batch(self):
        fixture = self.install()
        name = self.groups['AMAZON'][0]
        self.assertEqual(self.scan({'AMAZON':[name]}), ([name],1))
        opt = geo.classic_catalog(fixture.settings)['AMAZON']
        read = multi._existing

        def change(*args):
            content = read(*args)
            fixture.preferences(profile=EXTRA)
            return content

        with patch.object(multi, '_existing', change), self.assertRaises(ValueError):
            sources.read(fixture.settings, opt)
        fixture.preferences(profile=MAIN)
        self.book.apply(fixture.settings, self.rows)
        self.assertEqual(measured_area(name,self.rows), '英国')
        with patch.object(multi, '_existing', change):
            self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(name,self.rows))

    def test_switch_main_never_borrows_same_named_resident_reading(self):
        fixture = self.install()
        name = self.groups['AMAZON'][0]
        group = {'AMAZON':[name]}
        self.assertEqual(self.scan(group), ([name],1))
        fixture.activate(EXTRA)
        self.assertNotIn('AMAZON', geo.classic_catalog(fixture.settings))
        cache = fixture.root/'profiles'/'providers'/str(EXTRA)/'proxies'/('c'*32)
        fixture.config097['proxy-providers'] = {'AMAZON':{'type':'file', 'path':str(cache)}}
        fixture.config097['proxies'] = yaml.safe_load(fixture.profile(EXTRA).read_bytes())['proxies']
        fixture.publish('b'*32, EXTRA)
        current = geo.classic_catalog(fixture.settings)['AMAZON']
        self.assertEqual(current.owner, EXTRA)
        self.assertIn(name, current.nodes)
        self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(name,self.rows))
        self.assertEqual(self.scan(group), ([],0))
        self.scope = classic_scope(fixture.settings)
        self.assertEqual(self.scan(group), ([name],1))

    def test_self_hosted_profile_as_only_source_uses_inline_name_once(self):
        fixture = self.install(single=True)
        fixture.activate(AMAZON)
        fixture.config097['proxy-providers'] = {}
        fixture.config097['proxies'] = nodes(1)
        fixture.publish('b'*32, AMAZON)
        name = nodes(1)[0]['name']
        self.rows = {name:{'type':'Trojan', 'provider-name':''}}
        self.scope = classic_scope(fixture.settings)
        self.assertEqual(set(geo.classic_catalog(fixture.settings)), {'default'})
        self.assertEqual(self.scan({'default':[name]}), ([name],1))
        self.assertEqual(measured_area(name,self.rows), '英国')

    def test_generation_changed_during_scan_discards_results_and_stale_choices(self):
        fixture = self.install()
        name = self.groups['AMAZON'][0]
        requested = {'AMAZON':[name]}
        self.assertEqual(self.scan(requested, lambda:fixture.publish('b'*32)), ([name],0))
        self.assertEqual(self.scan(requested), ([],0))
        self.scope = classic_scope(fixture.settings)
        self.assertEqual(self.scan(requested), ([name],1))
        fixture.preferences(dict(host.HOST, secret='changed'))
        self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(name,self.rows))

    def test_wrong_script_or_conflicting_provider_does_not_hide_the_main(self):
        fixture = self.install()
        fixture.manifest['recipe']['script'] = str(fixture.original)
        fixture.write_manifest(fixture.manifest)
        self.assertEqual(set(geo.classic_catalog(fixture.settings)), {'default'})
        fixture.config097['proxy-providers']['AMAZON']['path'] = str(fixture.caches['一毛机场'])
        fixture.publish('b'*32)
        self.assertEqual(set(geo.classic_catalog(fixture.settings)), {'default'})

    def test_first_confirmed_inventory_pending_and_mismatched_origin(self):
        class Inventory(dict):
            origin = None
            priority_scope = None

        fixture = self.install()
        name = self.groups['AMAZON'][0]
        self.assertEqual(self.scan({'AMAZON':[name]}), ([name],1))
        data = Inventory(self.rows)
        self.assertIsNone(geo._inventory(fixture.settings, data))
        self.book.apply(fixture.settings, data)
        self.assertIsNone(measured_area(name,data))
        data.priority_scope = self.scope
        self.assertEqual(geo._inventory(fixture.settings, data), (MAIN,self.scope))
        self.assertIsNone(geo._inventory(fixture.settings, data, EXTRA))
        self.book.apply(fixture.settings, data)
        self.assertEqual(measured_area(name,data), '英国')
        data.origin = ('controller',EXTRA)
        self.book.apply(fixture.settings, data)
        self.assertIsNone(measured_area(name,data))

    def test_warm_lookup_checks_new_residual_without_reparsing_unchanged_sources(self):
        fixture = self.install()
        name = self.groups['一毛机场'][0]
        self.assertEqual(self.scan({'一毛机场':[name]}), ([name],1))
        with patch.object(sources.evidence, '_snapshot') as parse:
            self.book.apply(fixture.settings, self.rows)
            self.assertEqual(measured_area(name,self.rows), '英国')
            parse.assert_not_called()
        fixture.caches['一毛机场'].write_bytes(fixture.sources['AMAZON'].read_bytes())
        self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(name,self.rows))

    def test_accepted_mixed_port_change_requires_consistent_host_and_fresh_scope(self):
        fixture = self.install()
        name = self.groups['AMAZON'][0]
        group = {'AMAZON':[name]}
        self.assertEqual(self.scan(group), ([name],1))
        fixture.manifest['settings']['general'] = {'mixedPort':host.PORT+1}
        fixture.write_manifest(fixture.manifest)
        self.book.apply(fixture.settings, self.rows)
        self.assertIsNone(measured_area(name,self.rows))
        self.assertEqual(self.scan(group), ([],0))
        fixture.preferences({**host.HOST,'mixed-port':host.PORT+1})
        self.assertEqual(self.scan(group), ([],0))
        self.scope = classic_scope(fixture.settings)
        self.assertEqual(self.scan(group), ([name],1))

    def test_independent_scan_uses_local_blob_without_classic_catalog(self):
        item = {'id':7, 'blob':'local'}
        store = SimpleNamespace(read=lambda row: ('', b'local'))
        def capture(folder, raw, names, stop, report):
            if raw == b'local':
                report(names[0], 'JP')
        with tempfile.TemporaryDirectory() as folder, patch.object(geo, 'classic_catalog') as catalog, \
                patch.object(geo, 'scan_raw', capture):
            result = geo._scan_sources(Path(folder), None, {7:['line']}, threading.Event(),
                                       SimpleQueue(), store=store, items={7:item})
        catalog.assert_not_called()
        self.assertEqual(result, {geo.digest(geo.local_key(item),'line'):'JP'})
