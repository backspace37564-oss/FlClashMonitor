"""Pure catalog tests. No native crypto, real files, controller, GUI or network."""
import base64
from dataclasses import replace
import json
from pathlib import PurePosixPath
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

from . import sources, subscription_update
from .flcache import FileSnapshot
from .sources import Problem, Sources


URL = 'https://fixture.invalid/feed?token=test-link-secret'
HEADER = 'total=1234; upload=20'


def ssh(name='primary', **changes):
    return {'name': name, 'type': 'ssh', 'server': 'private-endpoint.invalid', 'port': 2222,
            'username': 'fixture-user', 'password': 'fixture-password', 'private-key': 'fixture-key',
            'private-key-passphrase': 'fixture-passphrase', 'host-key': ['fixture-pin'], **changes}


def payload(*rows):
    return json.dumps({'proxies': rows}).encode()


def inspect(raw):
    return [row['name'] for row in json.loads(raw)['proxies']]


class SSHReview(unittest.TestCase):
    def setUp(self):
        files, vault = {}, {}
        self.files = files

        # Exercise real catalog publication, digest checks and rollback staging,
        # replacing only filesystem I/O and the Windows DPAPI boundary.
        class MemoryPath(PurePosixPath):
            def absolute(self):
                return self

            def exists(self):
                return self in files

            is_file = exists

            def glob(self, pattern):
                return (p for p in files if p.parent == self and p.match(pattern))

            def read_bytes(self):
                return files[self]

            def unlink(self, missing_ok=False):
                files.pop(self, None)

        def seal(data, *, decrypt=False):
            if decrypt:
                return vault[data]
            token = len(vault).to_bytes(16, 'big')
            vault[token] = data
            return token

        self.seal = seal
        self.enterContext(patch.multiple(sources, Path=MemoryPath, seal=seal, atomic=files.__setitem__,
            os=SimpleNamespace(path=SimpleNamespace(lexists=files.__contains__)),
            _plain_stat=lambda path: None, _read_checked=lambda path, *_: path.read_bytes()))
        self.enterContext(patch.object(Sources, '_current', lambda store: files.get(store.index)))
        self.enterContext(patch.object(subscription_update, 'seal', seal))
        self.store = Sources('/memory')

    def save(self, raw, old=None, *, snapshot=None, header='', check=inspect, **options):
        link = '' if old or snapshot else URL
        return self.store.save('测试订阅', link, raw, header, check, old, snapshot=snapshot, **options)

    def test_each_session_counted_once_with_no_secrets_or_aliases(self):
        initial = payload(ssh(), ssh('backup'), ssh('reserve'))
        old = self.save(initial)
        candidate = payload(ssh('reserve'), ssh('backup', **{'host-key': []}),
                            ssh(server='new-host.invalid', password='new-password',
                                **{'host-key': ['new-pin']}))
        before = self.files.copy()
        review = self.save(candidate, old, preview=True, header=HEADER)
        self.assertEqual((review.added, review.removed, review.changed_wg), (0, 0, 0))
        self.assertEqual((review.changed_ssh, review.changed_host_keys, review.missing_host_keys), (2, 2, 1))
        self.assertEqual((review.changed_ssh_endpoints, review.changed_ssh_auth), (1, 1))
        self.assertTrue(review.requires_confirmation)
        prompt = review.describe(old)
        for hint in ('2 个同名', 'SSH', '主机身份', '1 个节点缺少', '认证信息', '服务器'):
            self.assertIn(hint, prompt)
        install = Mock()
        with self.assertRaisesRegex(Problem, '预检'):
            self.save(candidate, old, install=install)
        install.assert_not_called()
        self.assertEqual(self.files, before)
        fresh = self.save(candidate, old, review=review, header=HEADER)
        self.assertEqual(self.store.read(fresh), (URL, candidate))
        self.assertEqual(self.store.previous_version(fresh), initial)
        self.assertEqual(fresh['names'], ['reserve', 'backup', 'primary'])
        self.assertFalse(self.store.source_groups.aliases)
        self.assertFalse(self.store._wg_evidence[fresh['blob']])
        index = self.seal(self.files[self.store.index], decrypt=True).decode()
        for value in (URL, HEADER, 'fixture-pin', 'fixture-key', 'fixture-passphrase', 'fixture-user',
                      'fixture-password', 'new-password', 'new-pin', 'new-host.invalid', 'private-endpoint.invalid'):
            self.assertNotIn(value, prompt + repr(review) + index)
            self.assertNotIn(value.encode(), review.payload)
        self.assertNotIn('primary', prompt)

    def test_mapping_node_and_host_key_order_are_irrelevant(self):
        row = ssh(**{'host-key': ['pin-b', 'pin-a'], 'options': {'b': [2, 3], 'a': 1}})
        other = dict(name='ordinary-ssh-label', type='http', port=80)
        old = self.save(payload(row, other))
        reordered = dict(reversed(list(row.items())))
        reordered.update({'host-key': ['pin-a', 'pin-b'], 'options': {'a': 1, 'b': [2, 3]}})
        raw = yaml.safe_dump({'proxies': [dict(other, port=8080), reordered]}, sort_keys=False).encode()
        names = lambda _: [other['name'], row['name']]
        review = self.save(raw, old, check=names, preview=True)
        self.assertFalse(review.requires_confirmation)
        self.assertNotIn('SSH', review.describe(old))
        fresh = self.save(raw, old, check=names)
        self.assertEqual(self.store.read(fresh)[1], raw)

    def test_no_ssh_confirmation_for_unrelated_or_opaque_updates(self):
        old = self.save(payload(dict(name='ssh-label', type='http', port=80)))
        raw = payload(dict(name='ssh-label', type='socks5', port=1080))
        self.assertFalse(self.save(raw, old, preview=True).requires_confirmation)
        fresh = self.save(raw, old)
        # Link lists are inspected by the caller. A caption containing "ssh"
        # must not turn an opaque, non-YAML payload into a YAML error.
        links = b'ss://fixture#ssh-label\nss://fixture#other: ['
        check = lambda _: ['ssh-label', 'other']
        self.assertFalse(self.save(links, fresh, preview=True, check=check).requires_confirmation)
        self.save(links, fresh, check=check)

    def test_same_endpoint_in_an_offline_copy_is_not_a_session_alias(self):
        raw = payload(ssh(), ssh('backup'))
        owner = self.save(raw)
        snap = FileSnapshot(7, '本地', False, 1, b'', {}, False, 'a'*64, 'b'*32)
        copy = self.save(raw, snapshot=snap)
        self.assertEqual(self.store.display_items, [owner, copy])
        self.assertFalse(self.store.source_groups.aliases)
        self.assertFalse(self.store.source_groups.copies)
        changed = payload(ssh(), ssh('backup', **{'host-key': ['new']}))
        check = self.save(changed, copy, snapshot=snap, preview=True)
        self.assertEqual(check.changed_ssh, 1)
        with self.assertRaises(Problem):
            self.save(changed, owner, review=check)

    def test_credentials_endpoint_and_other_options_trigger_review_individually(self):
        old = self.save(payload(ssh()))
        for key, value in (('server', 'elsewhere.invalid'), ('port', 2223), ('username', 'another'),
                           ('password', 'replacement'), ('private-key', 'replacement'),
                           ('private-key-passphrase', 'replacement'), ('host-key-algorithms', ['algo']),
                           ('dialer-proxy', 'route'), ('host-key', ['rotated'])):
            with self.subTest(option=key):
                raw = payload(ssh(**{key: value}))
                review = self.save(raw, old, preview=True)
                self.assertEqual(review.changed_ssh, 1)
                self.assertEqual(review.changed_host_keys, int(key == 'host-key'))
                self.assertEqual(review.changed_ssh_endpoints, int(key in ('server', 'port')))
                self.assertEqual(review.changed_ssh_auth, int(key in (
                    'username', 'password', 'private-key', 'private-key-passphrase')))
                with self.assertRaisesRegex(Problem, 'SSH'):
                    self.save(raw, old)

    def test_both_protocol_directions_and_missing_pin(self):
        http = dict(name='ordinary', type='http', port=80)
        old = self.save(payload(ssh(), http))
        unpinned = ssh('ordinary')
        del unpinned['host-key']
        raw = payload(dict(http, name='primary'), unpinned)
        review = self.save(raw, old, preview=True)
        self.assertEqual((review.changed_ssh, review.switched_ssh, review.missing_host_keys), (2, 2, 1))
        self.assertIn('切换了协议', review.describe(old))
        with self.assertRaisesRegex(Problem, '预检'):
            self.save(raw, old)
        fresh = self.save(raw, old, review=review)
        raw = payload(dict(http, name='primary'), dict(unpinned, port=22))
        self.assertEqual(self.save(raw, fresh, preview=True).missing_host_keys, 1)

    def test_scalar_and_list_pins_match_but_blank_pins_warn(self):
        old = self.save(payload(ssh()))
        equivalent = payload(ssh(**{'host-key': 'fixture-pin'}))
        self.assertFalse(self.save(equivalent, old, preview=True).requires_confirmation)
        for value in (None, '', '   ', [], [' ']):
            with self.subTest(value=value):
                raw = payload(ssh(**{'host-key': value}))
                review = self.save(raw, old, preview=True)
                self.assertEqual((review.changed_ssh, review.missing_host_keys), (1, 1))
                self.assertIn('缺少固定主机密钥', review.describe(old))

    def test_wireguard_stays_independent_and_new_ssh_name_is_not_a_change(self):
        wg = {'name': 'wg', 'type': 'wireguard', 'server': 'wg.invalid', 'port': 1234,
              'private-key': base64.b64encode(b'a'*32).decode(),
              'public-key': base64.b64encode(b'b'*32).decode()}
        old = self.save(payload(wg, ssh()))
        review = self.save(payload(wg, ssh(), ssh('extra')), old, preview=True)
        self.assertEqual((review.added, review.changed_wg, review.changed_ssh), (1, 0, 0))
        self.assertFalse(review.requires_confirmation)
        review = self.save(payload(dict(wg, port=4321), ssh(port=22)), old, preview=True)
        self.assertEqual((review.changed_wg, review.changed_ssh), (1, 1))
        self.assertIn('WireGuard', review.describe(old))
        self.assertIn('SSH', review.describe(old))

    def test_tampered_summary_legacy_envelope_expiry_and_reinspection(self):
        old = self.save(payload(ssh()))
        raw = payload(ssh(**{'host-key': []}))
        review = self.save(raw, old, preview=True)
        before = self.files.copy()
        for field in ('changed_ssh', 'changed_host_keys', 'missing_host_keys', 'switched_ssh',
                      'changed_ssh_endpoints', 'changed_ssh_auth', 'expires'):
            with self.subTest(field=field), self.assertRaises(Problem):
                self.save(raw, old, review=replace(review, **{field: getattr(review, field)+1}))
        with patch.object(subscription_update.time, 'monotonic', return_value=review.expires):
            with self.assertRaisesRegex(Problem, '过期'):
                self.save(raw, old, review=review)
        with self.assertRaises(Problem):
            self.save(raw, old, review=review, header=HEADER)
        with self.assertRaises(Problem):
            self.save(payload(ssh(port=22)), old, review=review)
        with self.assertRaises(Problem):
            self.save(raw, old, review=review, check=lambda _: ['different'])
        meta, data = self.seal(review.payload, decrypt=True).split(b'\0', 1)
        fields = json.loads(meta)
        fields[6] = [1, 1, 0, 0, 0]
        legacy = self.seal(json.dumps(fields[:7]).encode() + b'\0' + data)
        with self.assertRaisesRegex(Problem, '预检'):
            self.save(raw, old, review=replace(review, payload=legacy))
        # Even an internally consistent summary must match the two inspected documents.
        forged = replace(review, changed_ssh=0, changed_host_keys=0, missing_host_keys=0)
        fields[6] = forged._counts()
        forged = replace(forged, payload=self.seal(json.dumps(fields).encode() + b'\0' + data))
        with self.assertRaisesRegex(Problem, 'SSH'):
            self.save(raw, old, review=forged)
        self.assertEqual(self.files, before)

    def test_local_snapshot_fast_path_restart_and_rollback(self):
        snap = FileSnapshot(7, '本地', False, 1, b'', {}, False, 'a'*64, 'b'*32, root_key='c'*64)
        raw, candidate = payload(ssh()), payload(ssh(**{'host-key': ['rotated']}))
        old = self.save(raw, snapshot=snap)
        review = self.save(candidate, old, snapshot=snap, preview=True)
        before = self.files.copy()
        with self.assertRaisesRegex(Problem, '预检'):
            self.save(candidate, old, snapshot=snap)
        with self.assertRaises(Problem):
            self.save(raw, old, snapshot=snap, review=review)
        self.assertEqual(self.files, before)
        fresh = self.save(candidate, old, snapshot=snap, review=review)
        self.store = Sources('/memory')
        with self.assertRaises(Problem):
            self.save(candidate, fresh, snapshot=snap, review=review)
        undo = self.save(raw, fresh, preview=True, rollback=True)
        self.assertEqual((undo.changed_ssh, undo.changed_host_keys), (1, 1))
        self.assertIn('回退', undo.describe(fresh))
        with self.assertRaises(Problem):
            self.save(raw, fresh, rollback=True)
        restored = self.save(raw, fresh, review=undo, rollback=True)
        self.assertEqual(self.store.read(restored), ('', raw))
        self.assertEqual(self.store.previous_version(restored), candidate)
        self.assertEqual(restored['provider_key'], old['provider_key'])
        skip = Mock(side_effect=AssertionError('unchanged snapshot must not be inspected'))
        same = self.save(raw, restored, snapshot=snap, check=skip, preview=True)
        self.assertFalse(same.requires_confirmation)
        current = self.save(raw, restored, snapshot=snap, check=skip, review=same)
        self.assertEqual(current['blob'], restored['blob'])

    def test_legacy_baseline_cannot_be_replaced_even_with_same_counts(self):
        old = self.save(payload(ssh()))
        legacy = dict(old)
        del legacy['blob_sha256']
        self.store.commit([legacy], old['id'])
        raw = payload(ssh(port=2200))
        review = self.save(raw, legacy, preview=True)
        self.files[self.store.file(legacy)] = self.seal(URL.encode() + b'\0' + payload(ssh(port=2223)))
        before = self.files.copy()
        with self.assertRaisesRegex(Problem, '原订阅'):
            review.unpack(self.store, legacy)
        with self.assertRaisesRegex(Problem, '原订阅'):
            self.save(raw, legacy, review=review)
        self.assertEqual(self.files, before)

    def test_unindexed_legacy_item_does_not_bypass_ssh_review(self):
        old = self.save(payload(ssh()))
        legacy = dict(old)
        del legacy['names']
        self.store.commit([legacy], old['id'])
        before = self.files.copy()
        for candidate in (ssh(port=22), dict(name='primary', type='http', port=80)):
            with self.assertRaisesRegex(Problem, '预检'):
                self.save(payload(candidate), legacy)
        self.assertEqual(self.files, before)

    def test_bounded_yaml_redacted_failure_and_escaped_protocol(self):
        old = self.save(payload(ssh()))
        before = self.files.copy()
        for raw in (b'proxies: [{name: primary, type: ssh, password: sensitive, password: second}]',
                    b'proxies: [{name: primary, type: ssh, password: !!bool sensitive}]',
                    b'proxies: [{name: primary, type: ssh, password: !!bool sensitive}] # wireguard',
                    b'proxies: [{name: primary, type: ssh, options: ' + b'['*40 + b']'*40 + b'}]',
                    b'proxies: [&row {name: primary, type: ssh}, *row]',
                    payload(ssh(), ssh()), payload(ssh('unexpected'))):
            with self.assertRaises(Problem) as error:
                self.save(raw, old, preview=True, check=lambda _: ['primary'])
            self.assertNotIn('sensitive', str(error.exception))
        self.assertEqual(self.files, before)
        raw = payload(ssh(port=1234)).replace(b'"ssh"', b'"\\u0073sh"')
        review = self.save(raw, old, preview=True)
        self.assertEqual((review.changed_ssh_endpoints, review.switched_ssh), (1, 0))

    def test_yaml_implicit_password_values_do_not_collapse(self):
        raw = b'proxies: [{name: primary, type: ssh, password: yes, host-key: [pin]}]'
        names = lambda _: ['primary']
        old = self.save(raw, check=names)
        review = self.save(raw.replace(b'yes', b'on'), old, preview=True, check=names)
        self.assertEqual((review.changed_ssh, review.changed_ssh_auth), (1, 1))
