"""Pure cache and repair tests. No user files, DPAPI, controller or network."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import PurePosixPath
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

from . import flcache
from .sources import Problem, Sources


def payload(*nodes, **extra):
    return json.dumps(dict(proxies=nodes, **extra), ensure_ascii=False).encode()


def ssh(name):
    return {'name': name, 'type': 'ssh', 'server': 'private.invalid', 'port': 2222,
            'username': 'fixture-user', 'password': 'fixture-password',
            'private-key': 'fixture-key', 'host-key': ['fixture-pin']}


class ProviderFilter(unittest.TestCase):
    def setUp(self):
        self.root = PurePosixPath('/client')
        self.config = self.root/'config.yaml'
        self.providers = {}
        self.files = {}
        self.prefs = {'currentProfileId': 8}
        self.enterContext(patch.object(flcache, '_root', return_value=self.root))
        self.enterContext(patch.object(flcache, 'choices', side_effect=flcache.CacheChoices))
        self.enterContext(patch.object(flcache.flclash_setup, 'read_preferences',
                                       return_value=({}, self.prefs, {})))
        paths = SimpleNamespace(normcase=os.path.normcase, lexists=lambda path: path == self.config)
        self.enterContext(patch.object(flcache, 'os', SimpleNamespace(path=paths)))
        self.enterContext(patch.object(flcache, '_plain_stat', side_effect=self.stat))
        self.reader = self.enterContext(patch.object(flcache, '_read_checked', side_effect=self.read))
        self.store = SimpleNamespace(items=[], recovery_required=False, save=Mock(),
                                     source_groups=SimpleNamespace(owners={}))
        self.backend = SimpleNamespace(sources=self.store, root=self.root)

    def read(self, path, *_):
        if path == self.config:
            return json.dumps({'proxy-providers': self.providers}, ensure_ascii=False).encode()
        return self.files[path]

    def stat(self, path):
        if path != self.config and path not in self.files:
            raise FileNotFoundError
        return SimpleNamespace(st_dev=1, st_ino=hash(path), st_size=len(self.read(path)), st_mtime_ns=42)

    def add(self, title, raw, **options):
        path = self.root/'profiles/providers/8/proxies'/f'{len(self.files)+1:032x}'
        self.files[path] = raw
        self.providers[title] = dict(type='file', path=path.relative_to(self.root).as_posix(), **options)
        return path

    def repair(self, options):
        engine = SimpleNamespace(inspect=Mock(side_effect=AssertionError('no core')))
        with patch.dict(sys.modules, {'standalone.engine': engine}):
            return flcache.fill_missing(self.backend, options)

    def existing(self, choice, raw):
        item = dict(number=7, web=False)
        Sources._snapshot_metadata(item, choice)
        self.store.items = [item]
        self.store.read = Mock(return_value=('', raw))
        return item

    def test_mixed_file_imports_only_exact_wireguard_and_keeps_legacy_identity(self):
        wg = {'name': 'Tokyo-Private', 'type': 'wireguard', 'private-key': 'wg-private',
              'public-key': 'wg-public', 'reserved': [1, 2, 3], 'udp': True}
        raw = payload(ssh('Tokyo-Private-B'), wg, ssh('tokyo-private'), ssh('Ｔokyo-Private'),
                      secret='controller-secret', rules=['MATCH,DIRECT'])
        self.add('本地 WG', raw, filter='^Tokyo-Private$')
        options = flcache.repair_choices()
        choice, = options
        key = hashlib.sha256(repr((8, '本地 WG')).encode()).hexdigest()
        self.assertEqual((choice.identity, choice.provider_key, choice.root_key),
                         (8, key, flcache._root_key(self.root)))
        self.assertTrue(choice.matches({'provider_key': key}))
        self.assertFalse(choice.matches(dict(provider_key=key, profile_id=9)))
        self.assertFalse(choice.matches(dict(provider_key=key, cache_root='b'*64)))
        checked = flcache.update_choice({'provider_key': key})
        current, link, visible = flcache.read(checked)
        self.assertEqual((current, link), (choice, ''))
        self.assertEqual(yaml.safe_load(visible), {'proxies': [wg]})
        self.assertEqual(checked.confirmed_digest, hashlib.sha256(visible).digest())
        self.assertNotEqual(checked.confirmed_digest, hashlib.sha256(raw).digest())
        note = self.repair(options)
        self.assertIn('新增 1 份', note)
        self.assertEqual(self.store.save.call_args.args[2], visible)
        self.assertFalse(self.store.save.call_args.kwargs['activate'])
        for value in ('fixture-password', 'private.invalid', 'controller-secret', 'Tokyo-Private-B'):
            self.assertNotIn(value.encode(), visible)
        for value in ('wg-private', 'Tokyo-Private', 'fixture-key'):
            self.assertNotIn(value, note + repr(checked) + checked.caption())

    def test_ssh_fields_survive_projection_and_same_stamp_edit_invalidates_preview(self):
        raw = (b'proxies:\n- {name: obsolete, type: ssh, password: hidden}\n'
               b'- name: Tokyo-TCP-B\n  type: ssh\n  username: on\n  password: 0123\n'
               b'  private-key: |\n    fixture-key\n  private-key-passphrase: yes\n'
               b'  host-key: [pin-one, pin-two]\n  options: {enabled: false}\n')
        path = self.add('TCP', raw, filter='^Tokyo-TCP-B$')
        checked = flcache.preview(flcache.repair_choices()[0])
        visible = flcache.read(checked)[2]
        self.assertEqual(yaml.safe_load(visible)['proxies'], [{
            'name': 'Tokyo-TCP-B', 'type': 'ssh', 'username': 'on', 'password': '0123',
            'private-key': 'fixture-key\n', 'private-key-passphrase': 'yes',
            'host-key': ['pin-one', 'pin-two'], 'options': {'enabled': False}}])
        self.assertNotIn(b'hidden', visible)
        self.files[path] = raw.replace(b'hidden', b'unseen')
        self.assertEqual(flcache.read(checked)[2], visible)
        self.files[path] = raw.replace(b'0123', b'0124')
        for reader in (flcache.read_file, flcache.read):
            with self.subTest(reader=reader.__name__), self.assertRaisesRegex(Problem, '确认后'):
                reader(checked)

    def test_unsupported_filters_are_counted_without_opening_caches(self):
        self.add('普通', payload(ssh('A')))
        bad = [dict(filter=value) for value in (
            None, False, 0, [], {}, '', '^$', '^ $', 'A', '^A', 'A$', '^A.*$', '^A.B$',
            '^A$|^B$', '^(A|B)$', '(?i)^A$', r'^A\d$', '^A[0-9]$', '^A$'+'\n')]
        bad += [{'exclude-type': 'ssh'}, {'exclude-filter': 'A'}, {'filter': '^A$', 'exclude-filter': ''},
                {'filter': '^A$', 'exclude-type': 'http'}, {'Filter': '^A$'}, {'excludeType': 'ssh'}]
        for i, options in enumerate(bad):
            self.providers[f'bad-{i}'] = {**self.providers['普通'], **options}
        self.providers['remote'] = dict(type='http', url='https://fixture.invalid/')
        options = flcache.repair_choices()
        self.assertEqual(([p.provider_name for p in options], options.skipped), (['普通'], len(bad)))
        self.assertEqual([call.args[0] for call in self.reader.call_args_list], [self.config])
        self.assertIn(f'{len(bad)} 条缓存无效', self.repair(options))
        self.store.save.assert_called_once()

    def test_missing_duplicate_or_unparseable_match_never_falls_back_to_all(self):
        path = self.add('TCP', payload(ssh('A')), filter='^A$')
        for raw in (payload(ssh('AB')), payload(ssh('A'), ssh('A')),
                    b'proxies: [{name: A, name: B, password: hidden}]',
                    b'proxies: [{name: A, type: ssh, password: !!bool hidden}]',
                    b'proxies: [{name: A, type: ssh, password: !!timestamp hidden}]',
                    b'proxies: [&one {name: A, type: ssh}, *one]'):
            with self.subTest(raw=raw):
                self.files[path] = raw
                options = flcache.repair_choices()
                with self.assertRaises(Problem) as error:
                    flcache.read(options[0])
                self.assertNotIn('hidden', str(error.exception))
                self.assertIn('失败 1 份', self.repair(options))
        self.store.save.assert_not_called()

    def test_filter_change_rebinds_consent_without_changing_origin(self):
        path = self.add('TCP', payload(ssh('A'), ssh('B')), filter='^A$')
        before = flcache.repair_choices()
        checked = flcache.preview(before[0])
        item = self.existing(checked, flcache.read(checked)[2])
        for change in ({'filter': '^B$'}, {}, {'exclude-type': 'ssh'}):
            self.providers['TCP'] = dict(type='file', path=path.relative_to(self.root).as_posix(), **change)
            after = flcache.repair_choices()
            self.assertNotEqual(flcache.batch_key(before), flcache.batch_key(after))
            with self.assertRaises(Problem):
                flcache.read(checked)
            if after:
                self.assertTrue(after[0].matches(item))
                self.assertIn('1 份本地副本有变化', self.repair(after))
            else:
                self.assertEqual(after.skipped, 1)
                with self.assertRaises(Problem):
                    flcache.update_choice(item)
        self.store.save.assert_not_called()

    def test_profile_path_and_filter_are_rechecked_during_read(self):
        path = self.add('TCP', payload(ssh('A'), ssh('B')), filter='^A$')
        other = self.add('其他', payload(ssh('A')))
        choice = flcache.repair_choices()[0]
        for wrong in (replace(choice, filename=other.name), replace(choice, root_key='d'*64)):
            with self.assertRaises(Problem):
                flcache.read(wrong)

        def swap_filter(p, *args):
            if p == path:
                self.providers['TCP'].pop('filter')
            return self.read(p, *args)

        self.reader.side_effect = swap_filter
        with self.assertRaises(Problem):
            flcache.read(choice)
        self.providers['TCP']['filter'] = '^A$'
        self.prefs['currentProfileId'] = 9
        with self.assertRaises(Problem):
            flcache.read(choice)

    def test_unfiltered_signature_is_compatible_and_real_file_change_cancels_consent(self):
        path = self.add('TCP', payload(ssh('A'), ssh('B')))
        original, = flcache.repair_choices()
        stamp = (1, hash(path), len(self.files[path]), 42)
        legacy = (original.root_key, original.provider_key, path.name, stamp)
        self.assertEqual(original.signature, hashlib.sha256(repr(legacy).encode()).digest())
        self.assertEqual(flcache.read_file(original)[2], self.files[path])
        self.providers['TCP']['filter'] = '^A$'
        with self.assertRaises(Problem):
            flcache.read_file(original)
        del self.providers['TCP']['filter']

        def replaced(p):
            info = self.stat(p)
            if p == path:
                info.st_ino += 1
            return info

        with patch.object(flcache, '_plain_stat', side_effect=replaced), self.assertRaises(Problem):
            flcache.read_file(original)

    def test_eight_session_files_and_plain_wireguard_remain_independent_and_byte_exact(self):
        for i in range(8):
            name = f'东京 · TCP-{i}'
            self.add(name, payload(ssh(name)), **({'filter': f'^{name}$'} if i % 2 else {}))
        self.add('旧 WG', payload({'name': 'WG', 'type': 'wireguard', 'private-key': 'keep'}))
        options = flcache.repair_choices()
        self.assertEqual((len({p.provider_key for p in options}), options.skipped), (9, 0))
        self.assertIn('新增 9 份', self.repair(options))
        self.assertEqual([call.args[2] for call in self.store.save.call_args_list], list(self.files.values()))
        for choice in options:
            checked = flcache.preview(choice)
            self.assertEqual(checked.confirmed_digest, hashlib.sha256(self.files[choice.path(self.root)]).digest())

    def test_only_exact_first_line_marker_is_ignored_and_only_for_repair(self):
        body = payload(ssh('Tokyo-TCP-B'))
        first = b'# local-session ' + b'a'*24 + b'\n'
        second = b'# local-session ' + b'B9'*12 + b'\n'
        path = self.add('TCP', first + body)
        checked = flcache.preview(flcache.repair_choices()[0])
        self.existing(checked, first + body)
        self.files[path] = second + body
        with self.assertRaisesRegex(Problem, '确认后'):
            flcache.read(checked)
        for header in (second, second.replace(b'\n', b'\r\n'), b''):
            self.files[path] = header + body
            note = self.repair(flcache.repair_choices())
            self.assertIn('已有 1 份', note)
            self.assertNotIn('本地副本有变化', note)
        for altered in (b' ' + second, b'# before\n' + second, first + second,
                        second[:-2] + b'\n', second[:-1] + b'0\n', second[:-2] + b'x\n',
                        second[:-1] + b' extra\n', b'# local-session: ' + b'a'*24 + b'\n'):
            self.files[path] = altered + body
            self.assertIn('1 份本地副本有变化', self.repair(flcache.repair_choices()))
        self.files[path] = second + body.replace(b'fixture-key', b'updated-key')
        self.assertIn('1 份本地副本有变化', self.repair(flcache.repair_choices()))
        self.store.save.assert_not_called()

    def test_ordinary_profile_comparison_and_preview_remain_byte_exact(self):
        original = b'# local-session ' + b'a'*24 + b'\n' + payload(ssh('A'))
        updated = original.replace(b'a'*24, b'b'*24)
        choice = flcache.Snapshot(8, '本地配置', False, 42, b'stamp', {}, False)
        self.existing(choice, original)
        with patch.object(flcache, '_read_profile', return_value=(choice, '', updated)):
            self.assertIn('1 份本地副本有变化', self.repair([choice]))
            checked = replace(choice, confirmed_digest=hashlib.sha256(original).digest())
            with self.assertRaisesRegex(Problem, '确认后'):
                flcache.read(checked)
