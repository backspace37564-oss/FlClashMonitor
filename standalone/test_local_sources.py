"""Local catalog contracts, including one loopback-only Mihomo integration."""
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import exit_regions
from desk_preferences import Preferences, star_key
from monitor import Settings
from subscription_strip import tiles
from . import flcache, sources
from .backend import Backend, GROUPS
from .desktop import Desktop
from .policy_scope import STAMP, tag_changes, verify_pins
from .poolset import outline, prepare
from .sources import Problem, Sources


URL = 'https://fixture.invalid/profile?token=not-a-key'
TITLES = ('WG　A', 'WG A')  # Distinct provider-name values, identical after NFKC.


def payload(*names, version=1):
    return json.dumps({'proxies': [dict(name=n, type='wireguard', mtu=1300+version)
                                   for n in names]}).encode()


def inspect_fixture(raw, root):
    return [n['name'] for n in json.loads(raw)['proxies']]


class LocalSources(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.cache = home/'client'
        self.profiles = self.cache/'profiles'
        folder = self.profiles/'providers'/'8'/'proxies'
        folder.mkdir(parents=True)
        self.db = self.cache/'database.sqlite'
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE profiles (id, label, url, subscription_info)')
            db.executemany('INSERT INTO profiles VALUES (?, ?, ?, NULL)',
                           [(7, 'WG A', URL), (8, 'WG A', URL), (9, 'WG A', '')])
            db.commit()
        raw = payload('US', 'UK', 'JP')
        for identity in (7, 8, 9):
            (self.profiles/f'{identity}.yaml').write_bytes(raw)
        self.files = [folder/(c*32) for c in 'ab']
        self.providers = {}
        for name, path in zip(TITLES, self.files):
            path.write_bytes(raw)
            self.providers[name] = dict(type='file', path=path.relative_to(self.cache).as_posix())
        self.write_config()
        self.enterContext(patch('flclash_setup.find_client_root', return_value=self.cache))
        self.profile = {'currentProfileId': 8}
        self.enterContext(patch('flclash_setup.read_preferences', return_value=({}, self.profile, {})))
        self.enterContext(patch('standalone.engine.inspect', side_effect=inspect_fixture))
        self.inspect = self.enterContext(patch('standalone.backend.inspect', side_effect=inspect_fixture))
        self.enterContext(patch('standalone.backend.fetch', side_effect=AssertionError('offline')))
        self.backend = Backend.__new__(Backend)
        self.backend.root = home/'library'
        self.backend.core = None
        self.store = self.backend.sources = Sources(self.backend.root)
        self.options = flcache.repair_choices()

    def write_config(self):
        (self.cache/'config.yaml').write_text(json.dumps({'proxy-providers':self.providers}), 'utf8')

    def fill(self):
        self.assertIn('新增 5 份', flcache.fill_missing(self.backend, self.options))
        return self.store.items

    def disk(self):
        return {p.name:p.read_bytes() for p in self.store.folder.iterdir()}

    def test_three_profiles_and_two_providers_with_same_bytes_are_idempotent(self):
        rows = self.fill()
        self.assertEqual([r['profile_id'] for r in rows], [8, 7, 9, 8, 8])
        self.assertEqual(len({p['provider_key'] for p in rows[-2:]}), 2)
        self.assertEqual(len({p.label for p in tiles(self.store)}), 5)
        self.assertEqual(len({p['id'] for p in rows}), 5)
        self.assertNotIn('not-a-key', ''.join(p.caption() for p in self.options))
        self.assertNotIn(URL.encode(), self.store.index.read_bytes())
        before = self.disk()
        self.assertIn('已有 5 份', flcache.fill_missing(self.backend, flcache.repair_choices()))
        self.files[0].write_bytes(payload('US', version=2))
        note = flcache.fill_missing(self.backend, flcache.repair_choices())
        self.assertIn('1 份本地副本有变化', note)
        self.assertEqual(self.disk(), before)
        with self.assertRaises(Problem):
            self.backend.import_snapshot(flcache.update_choice(rows[-2]))
        self.assertEqual(self.store.active, rows[0])

    def test_update_keeps_primary_rules_filtered_members_pins_and_stars(self):
        rows = self.fill()
        primary = rows[1]
        self.store.select(primary)
        old = self.store.rename(rows[-2], '我的 WG')
        key = str(old['id'])
        self.backend.mix_sources([p['id'] for p in rows], {key:['UK']}, Settings())
        order = self.store.selected
        self.assertEqual(order[0], primary['id'])
        pin = f"US 〔{old['number']}〕"
        self.store.remember({GROUPS[0]:pin, GROUPS[1]:'US'})
        settings = Settings()
        policies = tag_changes(settings, {GROUPS[0]:dict(pinned_node=pin)}, self.store)
        locked = replace(settings, group_policies=policies)
        prefs = Preferences(self.backend.root)
        prefs.toggle_star(star_key(old['id'], 'US'))
        self.files[0].write_bytes(payload('US', 'UK', 'New', version=2))
        new = self.backend.import_snapshot(flcache.update_choice(old), old=old, settings=locked)
        for k in ('id', 'number', 'name', 'provider_key', 'profile_id', 'cache_root'):
            self.assertEqual(new[k], old[k])
        self.assertNotEqual(new['blob'], old['blob'])
        reopened = Sources(self.backend.root)
        self.assertEqual(reopened.selected, order)
        self.assertEqual(reopened.active, primary)
        self.assertEqual(reopened.picks, {GROUPS[0]:pin, GROUPS[1]:'US'})
        self.assertEqual(reopened.mix['excluded'][key], ['New', 'UK'])
        self.assertEqual(reopened.mix['missing_selected'][key], ['JP'])
        self.assertEqual(reopened.items[-1], rows[-1])
        verify_pins(locked, reopened)
        stars = Preferences(self.backend.root).stars
        self.assertIn(star_key(new['id'], 'US'), stars)
        self.assertNotIn(star_key(rows[-1]['id'], 'US'), stars)
        self.files[0].write_bytes(payload('JP', 'US', 'New', version=3))
        self.backend.import_snapshot(flcache.update_choice(new), old=new, settings=locked)
        origins = outline(self.store.items, order, self.store.mix['excluded'])[1]
        self.assertEqual(origins['JP 〔4〕'], (new['id'], 'JP'))
        self.assertNotIn('New 〔4〕', origins)
        self.assertNotIn('missing_selected', self.store.mix)

    def test_reject_other_origin_stale_confirmation_and_changed_profile(self):
        rows = self.fill()
        old = rows[-2]
        before = self.disk()
        for wrong in (self.options[-1], self.options[2], self.options[0]):
            with self.assertRaises(Problem):
                self.backend.import_snapshot(wrong, old=old)
        with self.assertRaises(Problem):
            self.backend.add(old=old, file=self.files[0])
        with self.assertRaises(Problem):
            self.backend.add(old=rows[0], file=self.files[0])
        with self.assertRaises(Problem):
            self.store.save('WG A', URL+'changed', payload('US'), '', self.inspect, old=rows[0])
        choice = flcache.update_choice(old)
        self.files[0].write_bytes(payload('US', version=3))
        with self.assertRaises(Problem):
            self.backend.import_snapshot(choice, old=old)
        self.profile['currentProfileId'] = 7
        with self.assertRaises(Problem):
            flcache.update_choice(old)
        self.assertEqual(self.disk(), before)
        self.inspect.assert_not_called()

    def test_legacy_key_and_local_profile_update_without_online_conversion(self):
        rows = self.fill()
        legacy = dict(rows[-2])
        del legacy['profile_id'], legacy['cache_root']
        self.store.commit([*rows[:-2], legacy, rows[-1]], rows[0]['id'])
        choice = flcache.update_choice(legacy)
        new = self.backend.import_snapshot(choice, old=legacy)
        self.assertEqual(new['profile_id'], 8)
        self.assertEqual(new['blob'], legacy['blob'])
        self.inspect.assert_not_called()
        local = rows[2]
        (self.profiles/'9.yaml').write_bytes(payload('US', version=4))
        new = self.backend.import_snapshot(flcache.update_choice(local), old=local)
        self.assertEqual(new['id'], local['id'])
        self.assertEqual(self.store.active, rows[0])
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('UPDATE profiles SET url=? WHERE id=9', (URL,))
            db.commit()
        with self.assertRaises(Problem):
            flcache.update_choice(new)

    def test_hardlinks_outside_tree_and_replaced_file_are_rejected(self):
        outside = self.cache.parent/'outside.yaml'
        outside.write_bytes(payload('US'))
        for path in (self.files[0], self.profiles/'9.yaml'):
            path.unlink()
            os.link(outside, path)
        self.providers['other'] = dict(type='file', path='../outside.yaml')
        self.write_config()
        options = flcache.repair_choices()
        self.assertEqual(len(options), 3)
        self.assertEqual(options.skipped, 3)
        with self.assertRaises(Problem):
            flcache.select_file(outside)
        for stale in (self.options[2], self.options[-2]):
            with self.assertRaises(Problem):
                flcache.read(stale)
        choice = flcache.select_file(self.files[1])
        self.files[1].write_bytes(payload('DE'))
        with self.assertRaises(Problem):
            self.backend.add(file=choice)
        self.assertFalse(self.store.items)

    def test_classic_lookup_uses_exact_provider_name_only(self):
        with patch('subscription_summary._profile_id', return_value=8):
            catalog = exit_regions.classic_catalog(Settings(secret='fixture'))
        self.assertEqual(set(catalog), {'default', *TITLES})
        self.assertEqual(catalog[TITLES[0]].label, catalog[TITLES[1]].label)
        self.assertEqual(catalog[TITLES[0]].path(self.cache), self.files[0])
        self.assertEqual(catalog[TITLES[1]].path(self.cache), self.files[1])

    def test_confirmed_content_cannot_be_swapped_under_same_file_stamp(self):
        old = self.backend.import_snapshot(self.options[-2])
        choice = flcache.update_choice(old)
        path = self.files[0]
        manual = flcache.select_file(path, preview_update=True)
        before, info = self.disk(), path.stat()
        path.write_bytes(payload('US', 'UK', 'JP', version=2))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(path.stat().st_size, info.st_size)
        with self.assertRaises(Problem):
            self.backend.import_snapshot(choice, old=old)
        with self.assertRaises(Problem):
            flcache.read_local(manual)
        self.assertEqual(self.disk(), before)

    def test_duplicate_declaration_and_reserved_provider_are_ambiguous(self):
        self.providers['default'] = self.providers[TITLES[0]]
        self.write_config()
        with patch('subscription_summary._profile_id', return_value=8):
            self.assertNotIn('default', exit_regions.classic_catalog(Settings(secret='fixture')))
        (self.cache/'config.yaml').write_text(
            'proxy-providers:\n  Local: {}\n  Local: {}\n', 'utf8')
        with self.assertRaises(Problem):
            flcache.file_choices(self.cache, 8)

    def test_catalog_and_ciphertext_must_not_be_hardlinks(self):
        old = self.backend.import_snapshot(self.options[-1])
        os.link(self.store.file(old), self.cache.parent/'other-copy')
        with self.assertRaises(Problem):
            self.store.read(old)
        os.link(self.store.index, self.cache.parent/'other-index')
        self.assertTrue(Sources(self.backend.root).recovery_required)

    def test_update_button_binds_to_original_provider_and_decline_changes_nothing(self):
        rows = self.fill()
        old = rows[-1]
        before = self.disk()
        screen = SimpleNamespace(backend=self.backend, local_task='', root=None, s=Settings(),
                                 _review=lambda:old, _work=Mock())
        Desktop._update(screen)
        self.assertEqual(screen._work.call_args.args[0], 'local_preview')
        target, choice = screen._work.call_args.args[2]()
        self.assertEqual(choice.provider_name, TITLES[1])
        screen._work.reset_mock()
        with patch('standalone.desktop.messagebox.askyesno', return_value=False):
            Desktop._confirm_local_update(screen, target, choice)
        screen._work.assert_not_called()
        self.assertEqual(self.disk(), before)

    def test_pin_loss_and_index_write_failure_leave_catalog_and_backup_intact(self):
        old = self.backend.import_snapshot(self.options[-2])
        settings = Settings()
        policies = tag_changes(settings, {GROUPS[0]:dict(pinned_node='US')}, self.store)
        locked = replace(settings, group_policies=policies)
        before = self.disk()
        self.files[0].write_bytes(payload('UK'))
        with self.assertRaisesRegex(Problem, '锁定'):
            self.backend.import_snapshot(flcache.update_choice(old), old=old, settings=locked)
        self.assertEqual(self.disk(), before)
        self.files[0].write_bytes(payload('US', version=2))
        atomic = sources.atomic
        def fail_primary(path, data):
            if path == self.store.index:
                raise OSError('fixture full')
            atomic(path, data)
        with patch.object(sources, 'atomic', side_effect=fail_primary), self.assertRaises(OSError):
            self.backend.import_snapshot(flcache.update_choice(old), old=old, settings=locked)
        self.assertEqual(self.disk(), before)
        self.assertEqual(Sources(self.backend.root).active, old)

    def test_selected_update_stages_under_old_primary_and_requires_publication(self):
        rows = self.fill()
        old = rows[-2]
        settings = Settings()
        self.backend.mix_sources([rows[0]['id'],old['id']], {str(old['id']):['UK']}, settings)
        picks = dict.fromkeys(GROUPS, 'US 〔4〕')
        self.store.remember(picks)
        self.backend.core = SimpleNamespace(settings=settings, owned=lambda:True, picks=lambda:picks,
                                            live=SimpleNamespace(failed=False))
        self.files[0].write_bytes(payload('US', 'New', version=2))
        choice = flcache.update_choice(old)
        before = self.disk()
        with patch.object(self.backend, '_install'), self.assertRaisesRegex(Problem, '未确认'):
            self.backend.import_snapshot(choice, old=old, settings=settings)
        self.assertEqual(self.disk(), before)
        def install(target, packets, publish, current, *, replacement):
            self.assertIs(current, settings)
            updated, data = replacement
            self.assertEqual(updated['id'], old['id'])
            self.assertNotEqual(updated['blob'], old['blob'])
            self.assertEqual(data, packets[1][2])
            self.assertEqual(target['id'], rows[0]['id'])
            self.assertEqual(packets[1][1], {'US 〔4〕':'US'})
            self.assertEqual(packets[1][2], self.files[0].read_bytes())
            self.assertEqual(target['picks'], picks)
            publish(picks)
        with patch.object(self.backend, '_install', side_effect=install):
            self.backend.import_snapshot(choice, old=old, settings=settings)
        target, _ = prepare(self.store, self.store.mix)
        self.assertEqual((target['id'],target['picks']), (rows[0]['id'],picks))

    def test_cancel_then_confirm_manual_file_refresh(self):
        old = self.backend.add('手动', file=self.files[0])
        self.files[0].write_bytes(payload('US', version=2))
        choice = flcache.select_file(self.files[0])
        screen = SimpleNamespace(backend=self.backend, local_task='', root=None, s=Settings(),
                                 _review=lambda:old, _work=Mock())
        with patch('standalone.desktop.messagebox.askyesno', side_effect=[False, True]) as ask:
            Desktop._confirm_local_update(screen, old, choice)
            screen._work.assert_not_called()
            Desktop._confirm_local_update(screen, old, choice)
        self.assertEqual(ask.call_args.kwargs['default'], 'no')
        self.assertEqual(screen._work.call_args.args[0], 'refresh')
        fresh = screen._work.call_args.args[2]()
        self.assertEqual(fresh['id'], old['id'])
        self.assertEqual(fresh['names'], ['US'])

    def test_update_confirmation_cannot_cross_session_or_source_changes(self):
        old = self.backend.add('本地', file=self.files[0])
        choice = flcache.select_file(self.files[0])
        original = self.backend.sources
        screen = SimpleNamespace(backend=self.backend, local_task='', root=None, s=Settings(),
                                 _review=lambda:old, _work=Mock(), _local_view=Mock(), _config_revision=0)
        for change in ('connection','config','catalog','selection'):
            with self.subTest(change=change):
                def while_open(*args, **kwargs):
                    if change == 'connection':
                        self.backend.core = object()
                    elif change == 'config':
                        screen._config_revision += 1
                    elif change == 'catalog':
                        self.backend.sources = object()
                    else:
                        original._stamp = b'changed'
                    return True
                with patch('standalone.desktop.messagebox.askyesno',side_effect=while_open):
                    Desktop._confirm_local_update(screen, old, choice)
                screen._work.assert_not_called()
                self.assertIn('变化',screen._local_view.call_args.args[0])
                screen._local_view.reset_mock()
                self.backend.sources, self.backend.core = original, None

    def test_update_rechecks_changes_while_waiting_for_worker(self):
        old = self.backend.add('本地', file=self.files[0])
        choice = flcache.select_file(self.files[0])
        screen = SimpleNamespace(backend=self.backend, local_task='', root=None, s=Settings(),
                                 _review=lambda:old, _work=Mock(), _local_view=Mock())
        with patch('standalone.desktop.messagebox.askyesno', return_value=True):
            Desktop._confirm_local_update(screen, old, choice)
        self.backend.sources._stamp = b'changed'
        with patch.object(self.backend,'add') as add:
            with self.assertRaisesRegex(Problem, '未更新'):
                screen._work.call_args.args[2]()
            add.assert_not_called()

    def test_export_cannot_replace_missing_proof_with_same_named_new_origin(self):
        rows = self.fill()
        s = Settings()
        raw = {GROUPS[0]:dict(pinned_node='US')}
        locked = replace(s, group_policies=tag_changes(s, raw, self.store))
        self.store.select(rows[1])
        exported = tag_changes(locked, raw, self.store, export=True)
        self.assertEqual(exported[GROUPS[0]][STAMP], locked.group_policies[GROUPS[0]][STAMP])
        with self.assertRaises(Problem):
            verify_pins(replace(locked, group_policies=exported), self.store)


class FiveSourceIntegration(unittest.TestCase):
    def test_real_core_keeps_five_duplicate_names_separate_after_restart(self):
        from http.server import ThreadingHTTPServer
        from threading import Thread
        import socket
        from .test_independent import Registry
        from .test_live import Echo

        root = Path(self.enterContext(TemporaryDirectory()))
        cache = root/'client'
        profiles = cache/'profiles'
        providers = profiles/'providers'/'8'/'proxies'
        providers.mkdir(parents=True)
        with closing(sqlite3.connect(cache/'database.sqlite')) as db:
            db.execute('CREATE TABLE profiles (id, label, url, subscription_info)')
            db.executemany('INSERT INTO profiles VALUES (?, ?, ?, NULL)',
                           [(i,'Shared','') for i in (7,8,9)])
            db.commit()
        paths = [profiles/f'{i}.yaml' for i in (7,8,9)] + [providers/(x*32) for x in 'ab']
        tags = {}
        for i, path in enumerate(paths):
            server = ThreadingHTTPServer(('127.0.0.1',0), Echo)
            server.tag = bytes([65+i])
            self.addCleanup(server.server_close)
            Thread(target=server.serve_forever, kwargs={'poll_interval': .04}, daemon=True).start()
            self.addCleanup(server.shutdown)
            packet = json.dumps({'proxies': [
                dict(name=n, type='http', server='127.0.0.1',port=server.server_port)
                for n in ('US-test','UK-test')]}).encode()
            path.write_bytes(packet)
            tags[packet] = server.tag
        providers_config = {n:dict(type='file', path=p.relative_to(cache).as_posix())
                            for n,p in zip(TITLES,paths[3:])}
        (cache/'config.yaml').write_text(json.dumps({'proxy-providers':providers_config}), 'utf8')
        self.enterContext(patch('flclash_setup.find_client_root',return_value=cache))
        self.enterContext(patch('flclash_setup.read_preferences',
                                return_value=({}, {'currentProfileId':8}, {})))
        backend = Backend(root/'library', Registry())
        self.addCleanup(backend.disconnect)
        self.assertIn('新增 5 份', flcache.fill_missing(backend, flcache.repair_choices()))
        store = backend.sources
        ids = [r['id'] for r in store.items]
        excluded = {str(ids[-1]): ['UK-test']}
        settings = Settings()
        backend.mix_sources(ids,excluded,settings)
        _, names = outline(store.items,ids,excluded)
        expected = {r['id']:tags[store.read(r)[1]] for r in store.items}
        self.assertEqual(len(set(expected.values())),5)
        def traffic():
            with socket.create_connection(('127.0.0.1',backend.core.port),timeout=3) as sock:
                sock.sendall(b'CONNECT googleapis.com:443 HTTP/1.1\r\nHost: googleapis.com:443\r\n\r\n')
                self.assertIn(b'200',sock.recv(2048))
                sock.sendall(b'x')
                return sock.recv(1)
        backend.connect(settings,dedicated=False)
        self.assertEqual(set(backend.core.nodes), set(names))
        self.assertEqual(len(names),9)
        seen = set()
        for name,(key,original) in names.items():
            if original != 'US-test':
                continue
            backend.core.choose(GROUPS[0],name)
            self.assertEqual(traffic(),expected[key])
            seen.add(key)
        self.assertEqual(seen,set(ids))
        backend.disconnect()
        backend.sources = Sources(backend.root)
        backend.connect(settings,dedicated=False)
        self.assertEqual(traffic(),expected[ids[-1]])
        self.assertEqual(backend.sources.mix['excluded'],excluded)

    def test_verified_wg_copies_survive_real_controller_round_trip(self):
        """Three profiles plus two file providers. Never send packets to remote WG peers."""
        from .engine import inspect
        from .test_source_groups import wg, payload as encode
        from .probe_copies import runtime_keys, batches

        root = Path(self.enterContext(TemporaryDirectory()))
        backend = Backend(root)
        self.addCleanup(backend.disconnect)
        store = backend.sources

        def save(i, label, *nodes, provider=False):
            url = '' if provider else f'https://fixture.invalid/{i}'
            meta = (11 if provider else i, label, not provider, 1, b'', {}, False)
            snap = (flcache.FileSnapshot(*meta, f'{i:064x}', f'{i:032x}', label, root_key='a'*64)
                    if provider else flcache.Snapshot(*meta, root_key='a'*64))
            return store.save(label, url, encode(*nodes), '', lambda raw: inspect(raw, root),
                              snapshot=snap, activate=False)['id']

        west = dict(wg(1, 'US-test'), server='127.0.0.1')
        east = dict(wg(2, 'JP-test'), server='127.0.0.1')
        home = save(11, 'Office', dict(name='US-test', type='http', server='127.0.0.1', port=1))
        other = save(12, 'Travel', dict(name='JP-test', type='http', server='127.0.0.1', port=2))
        cloud = save(13, 'Cloud', west, east)
        local = save(14, 'West', dict(west, name='US-copy'), provider=True)
        peer = save(15, 'East', dict(east, name='JP-copy'), provider=True)
        backend.mix_sources([home, other, cloud, local, peer], {}, Settings())
        for attempt in range(2):
            store = backend.sources = Sources(root)
            self.assertEqual(store.source_groups.owners, {local:cloud, peer:cloud})
            self.assertEqual(len(list(tiles(store))), 3)
            backend.connect(Settings(), dedicated=False)
            core = backend.core
            data = core.api.proxies()
            keys = runtime_keys(core.api, data)
            self.assertEqual(len(core.nodes), 6)
            self.assertEqual(len(keys), 4)
            self.assertEqual(len(batches(core.nodes, keys)), 4)
            picked = next(n for n in keys if core.source_ids[n] == local)
            if not attempt:
                core.choose(GROUPS[0], picked)
            self.assertEqual(core.picks()[GROUPS[0]], picked)
            backend.disconnect()
