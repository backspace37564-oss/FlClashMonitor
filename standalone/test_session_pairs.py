"""Offline SSH identity tests using the real composition and physical layout."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, fields
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from . import poolset, session_pairs
from .policy_scope import target_sources
from .session_pairs import Partner, discover
from .sources import LIMIT


def ssh(name, **options):
    return {'name': name, 'type': 'ssh', 'server': '192.0.2.1', 'port': 2222,
            'username': 'test-user', 'password': 'test-password', 'host-key': ['test-pin'], **options}


def payload(*rows):
    return json.dumps({'proxies': rows}, ensure_ascii=False).encode()


def source(key, *rows, provider=False, **metadata):
    item = dict(id=key, number=key, name='同名来源', names=[r['name'] for r in rows],
                count=len(rows), blob=f'revision-{key}', web=not provider)
    if provider:
        item.update(cache_root='a' * 64, profile_id=42, provider_key=f'{key:064x}')
    item.update(metadata)
    return item, payload(*rows)


def single(*rows, **metadata):
    item, raw = source(1, *rows, **metadata)
    return item, raw, target_sources(None, item, raw), [item]


def mix(*sources, ids=None, excluded=None, replacement=None):
    items = [item for item, _ in sources]
    docs = {item['blob']: data for item, data in sources}
    ids = ids or [p['id'] for p in items]
    plan = dict(ids=ids, excluded=excluded or {})
    store = SimpleNamespace(items=items, mix=plan, selected=tuple(ids), picks={},
                            read=lambda item: ('', docs[item['blob']]))
    if replacement:
        updated, data = replacement
        docs[updated['blob']] = data
        items = [updated if p['id'] == updated['id'] else p for p in items]
    target, raw = poolset.prepare(store, plan, replacement[0] if replacement else None)
    return target, raw, target_sources(store, target, raw), items


def file(key, name, **metadata):
    return source(key, ssh(name), provider=True, **metadata)


class SessionPairs(unittest.TestCase):
    def check(self, result, *pairs):
        self.assertEqual(set(result), {name for pair in pairs for name in pair})
        self.assertEqual(len({p.tag for p in result.values()}), len(pairs))
        for a, b in pairs:
            self.assertRegex(result[a].tag, r'^[a-f0-9]{64}$')
            self.assertEqual(result[a], Partner(b, result[b].tag, 'A'))
            self.assertEqual(result[b], Partner(a, result[a].tag, 'B'))

    def test_desktop_eight_single_node_providers_reorder_and_rename(self):
        stems = ['Tokyo-TCP', 'Tokyo-Web', 'Oregon-TCP', 'Oregon-Web']
        sources = []
        for i, stem in enumerate(stems):
            host = '192.0.2.1' if i < 2 else '192.0.2.2'
            for suffix in ('', '-B'):
                sources.append(source(len(sources) + 1, ssh(stem + suffix, server=host), provider=True))
        args = mix(*sources)
        before = deepcopy(args)
        result = discover(*args)
        self.assertEqual(before, args)
        self.check(result, ('Tokyo-TCP', 'Tokyo-TCP-B 〔2〕'), ('Tokyo-Web 〔3〕', 'Tokyo-Web-B 〔4〕'),
                   ('Oregon-TCP 〔5〕', 'Oregon-TCP-B 〔6〕'), ('Oregon-Web 〔7〕', 'Oregon-Web-B 〔8〕'))
        self.assertEqual([f.name for f in fields(Partner)], ['other', 'tag', 'side'])
        with self.assertRaises(FrozenInstanceError):
            result['Tokyo-TCP'].side = 'B'
        sources[0][0].update(name='已改名', number=9, blob='fresh')
        reverse = discover(*mix(*sources, ids=list(range(8, 0, -1))))
        self.assertEqual(reverse['Tokyo-TCP 〔9〕'].tag, result['Tokyo-TCP'].tag)
        self.assertEqual(reverse['Oregon-Web-B'].tag, result['Oregon-Web-B 〔8〕'].tag)
        self.assertEqual(reverse['Tokyo-TCP 〔9〕'].side, 'A')

    def test_mobile_mixed_ten_nodes_and_filtered_composition(self):
        rows, pairs = [], []
        for i, city in enumerate(('日本 · 东京', '美国 · 俄勒冈')):
            rows.append(dict(name=city + ' WG', type='wireguard'))
            for suffix in (' TCP', ' TCP · AI'):
                stem = city + suffix
                pair = stem + '-A', stem + '-B'
                pairs.append(pair)
                rows.extend(ssh(n, server=f'192.0.2.{i+1}') for n in pair)
        full = discover(*single(*rows))
        self.check(full, *pairs)
        other = source(2, dict(name='other', type='http'))
        args = mix(other, source(1, *rows), excluded={'1': [pairs[0][1], rows[0]['name']]})
        result = discover(*args)
        self.check(result, *((a + ' 〔1〕', b + ' 〔1〕') for a, b in pairs[1:]))
        self.assertEqual(result[pairs[1][0] + ' 〔1〕'].tag, full[pairs[1][0]].tag)
        self.assertFalse(discover(*mix(file(1, 'X'), file(2, 'X-B'), ids=[2])))

    def test_distinct_subscriptions_keep_independent_identical_pairs(self):
        rows = ssh('X-A'), ssh('X-B')
        result = discover(*mix(source(1, *rows), source(2, *rows)))
        self.check(result, ('X-A', 'X-B'), ('X-A 〔2〕', 'X-B 〔2〕'))
        self.assertFalse(discover(*mix(source(1, rows[0]), source(2, rows[1]))))
        self.assertFalse(discover(*mix(source(1, rows[0]), file(2, 'X-B', display_parent=1))))
        self.assertFalse(discover(*mix(file(1, 'X'), file(2, 'X-B', display_parent=3))))

    def test_only_original_names_assign_sides_and_duplicate_aliases_fail_closed(self):
        args = mix(source(1, ssh('X-B'), ssh('X-A')))
        target, packets, _, items = args
        mapping = packets[0][1]
        mapping.clear()
        mapping.update({'一号': 'X-B', '二号': 'X-A'})
        public = dict.fromkeys(mapping, 1)
        self.check(discover(target, packets, public, items), ('二号', '一号'))
        mapping['三号'] = 'X-A'
        self.assertFalse(discover(dict(target, count=3), packets, dict.fromkeys(mapping, 1), items))
        target, packets, _, items = mix(source(1, ssh('unrelated'), ssh('other')))
        packets[0][1].clear()
        packets[0][1].update({'X-A': 'unrelated', 'X-B': 'other'})
        self.assertFalse(discover(target, packets, {'X-A': 1, 'X-B': 1}, items))

    def test_cross_provider_scope_requires_two_unique_file_identities(self):
        for changes in ({'web': True}, {'web': 0}, {'provider_key': ''}, {'provider_key': f'{1:064x}'},
                        {'cache_root': 'b' * 64}, {'cache_root': None}, {'profile_id': 43},
                        {'profile_id': '42'}, {'profile_id': True}, {'profile_id': -1},
                        {'profile_id': 2**63}, {'profile_id': 42.0}):
            with self.subTest(changes=changes):
                self.assertFalse(discover(*mix(file(1, 'X'), file(2, 'X-B', **changes))))
        for missing in ('web', 'provider_key', 'cache_root', 'profile_id'):
            sources = file(1, 'X'), file(2, 'X-B')
            for item, _ in sources:
                item.pop(missing)
            self.assertFalse(discover(*mix(*sources)))
        self.check(discover(*mix(file(1, 'X', profile_id=0), file(2, 'X-B', profile_id=0))),
                   ('X', 'X-B 〔2〕'))

    def test_ambiguity_survives_exclusions_and_bad_alternates(self):
        for third in (ssh('X-A'), ssh('X-A', port=1), dict(name='X-A', type='wireguard')):
            rows = ssh('X'), ssh('X-B'), third, ssh('Y-B'), ssh('Y-A')
            self.check(discover(*single(*rows)), ('Y-A', 'Y-B'))
            for excluded in ('X', 'X-A'):
                self.check(discover(*mix(source(1, *rows), excluded={'1': [excluded]})), ('Y-A', 'Y-B'))
        for third in ('X', 'X-B', 'X-A'):
            sources = file(1, 'X'), file(2, 'X-B'), file(3, third)
            self.assertFalse(discover(*mix(*sources)))
            self.assertFalse(discover(*mix(*sources, ids=[1, 2])))
        for names in (('X', 'X-A'), ('X', 'X-b'), ('X-A', 'X-A-B'), ('-A', '-B'),
                      ('X-A', 'x-B'), ('X -A', 'X-B'), ('X-A 〔2〕', 'X-B 〔2〕')):
            self.assertFalse(discover(*single(*map(ssh, names))))

    def test_full_ssh_options_including_nested_scalar_types(self):
        base = ssh('X', options={'flags': [True, 'fast'], 'mtu': 1}, **{'host-key': ['pin-2', 'pin-1']})
        other = dict(base, name='X-B', options={'mtu': 1, 'flags': [True, 'fast']})
        other['host-key'] = ['pin-1', 'pin-2']
        self.check(discover(*single(base, other)), ('X', 'X-B'))
        for field, value in (('username', 'other'), ('password', 'other'), ('port', 23),
                             ('server', '192.0.2.2'), ('host-key', 'other-pin'), ('udp', False),
                             ('private-key', 'test-key'), ('private-key-passphrase', 'phrase'),
                             ('dialer-proxy', 'outer'), ('type', 'wireguard'),
                             ('options', {'flags': [1, 'fast'], 'mtu': 1}),
                             ('options', {'flags': [True, 'fast'], 'mtu': 1.0}),
                             ('options', {'flags': ['fast', True], 'mtu': 1})):
            with self.subTest(field=field):
                self.assertFalse(discover(*single(base, dict(other, **{field: value}))))

    def test_missing_or_malformed_proof_never_matches_itself(self):
        for field, values in {'host-key': [None, '', ' ', [], [True], [''], '*', {}],
                              'server': [None, 4, ' ', 'user@host', 'https://host'],
                              'port': [0, 65536, True, 22.0, '22', None],
                              'username': [True, '', None, 123], 'password': [False, ' ', None, 123],
                              'private-key': [False, [1]], 'type': ['http', 'SSH', True],
                              'nested': [float('inf'), float('nan')]}.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    a = ssh('X', **{field: value})
                    self.assertFalse(discover(*single(a, dict(a, name='X-B'))))
        for key in ('host-key', 'port', 'server', 'username', 'password'):
            a = ssh('X')
            del a[key]
            self.assertFalse(discover(*single(a, dict(a, name='X-B'))))
        for value in (True, 42):
            self.assertFalse(discover(*single(ssh('X', password=value), ssh('X-B', password=str(value).lower()))))

    def test_only_public_identity_reaches_hash_even_on_key_rotation(self):
        def tag(**options):
            a = ssh('X', **options)
            if 'private-key' in a:
                del a['password']
            return discover(*single(a, dict(a, name='X-B')))['X'].tag
        audit = SimpleNamespace(sha256=Mock(wraps=hashlib.sha256))
        with patch.object(session_pairs, 'hashlib', audit):
            original = tag()
            self.assertEqual(original, tag(username='other-user', password='rotated', path='hidden-path'))
            self.assertEqual(original, tag(**{'private-key': 'private-file', 'private-key-passphrase': 'phrase'}))
        self.assertEqual(audit.sha256.call_count, 3)
        for call in audit.sha256.call_args_list:
            self.assertEqual(json.loads(call.args[0]), [[1, 'X'], [1, 'X-B'], '192.0.2.1', 2222, ['test-pin']])
        for change in ({'server': '192.0.2.2'}, {'port': 2223}, {'host-key': 'new-pin'}):
            self.assertNotEqual(original, tag(**change))
        self.assertNotEqual(original, discover(*single(ssh('X-A'), ssh('X-B')))['X-A'].tag)

    def test_staged_replacement_uses_new_document_and_names_only(self):
        primary, secondary = file(1, 'X'), file(2, 'old')
        updated = file(2, 'X-B', blob='updated')
        args = mix(primary, secondary, replacement=updated)
        self.check(discover(*args), ('X', 'X-B 〔2〕'))
        self.assertFalse(discover(*args[:3], [primary[0], secondary[0]]))
        changed = source(2, ssh('X-B', password='different'), provider=True, blob='new')
        self.assertFalse(discover(*mix(primary, secondary, replacement=changed)))
        old_same_names = file(2, 'X-B')
        self.assertFalse(discover(*args[:3], [primary[0], old_same_names[0]]))
        self.check(discover(*mix(primary, secondary, ids=[2, 1], replacement=updated)),
                   ('X 〔1〕', 'X-B'))

    def test_yaml_escaped_protocol_and_scalar_pins_match_without_coercing_credentials(self):
        target, _, physical, items = single(ssh('X'), ssh('X-B'))
        raw = br'''proxies:
  - {name: X, type: "\u0073sh", server: host, port: 22, username: user, password: "yes", host-key: pin}
  - {name: X-B, type: "\u0073sh", server: host, port: 22, username: user, password: "yes", host-key: [pin]}
'''
        self.check(discover(target, raw, physical, items), ('X', 'X-B'))
        self.assertFalse(discover(target, raw.replace(b'"yes"', b'yes', 1), physical, items))
        self.assertFalse(discover(target, raw.replace(b'"yes"', b'true'), physical, items))

    def test_reject_stale_or_conflicting_physical_and_original_names(self):
        args = mix(file(1, 'X'), file(2, 'X-B'))
        for change in (lambda t, r, p, i: p.update(X=True),
                       lambda t, r, p, i: p.update(X=2),
                       lambda t, r, p, i: p.update(extra=1),
                       lambda t, r, p, i: p.pop('X'),
                       lambda t, r, p, i: r[1][1].update({'X-B 〔2〕': 'X'}),
                       lambda t, r, p, i: r.reverse(),
                       lambda t, r, p, i: r.__setitem__(1, ('wrong', *r[1][1:])),
                       lambda t, r, p, i: r.__setitem__(1, (*r[1][:2], r[0][2])),
                       lambda t, r, p, i: t.update(id=True),
                       lambda t, r, p, i: t.update(count=1),
                       lambda t, r, p, i: i[1].update(id=1),
                       lambda t, r, p, i: i[1].update(blob=i[0]['blob']),
                       lambda t, r, p, i: i[1].update(count=True),
                       lambda t, r, p, i: i[1].update(number=1)):
            changed = deepcopy(args)
            change(*changed)
            self.assertFalse(discover(*changed))
        target, raw, physical, items = single(ssh('X'), ssh('X-B'))
        for bad in (dict(target, blob='stale'), dict(target, id=2), dict(target, names=['X', 'old'])):
            self.assertFalse(discover(bad, raw, physical, items))
        self.assertFalse(discover(target, raw, {'X': 1}, items))

    def test_malformed_oversized_or_untrusted_packets_are_local_failures(self):
        target, raw, physical, items = single(ssh('X'), ssh('X-B'))
        for scalar in (b'.NaN', b'-.inf', b'Infinity', b'1e3000'):
            invalid = raw.replace(b'"type":', b'"option": ' + scalar + b', "type":')
            self.assertFalse(discover(target, invalid, physical, items))
        for bad in (None, 1, b'', [], {}, bytearray(raw), raw.decode(), b'x' * (LIMIT + 1),
                    b'proxies: [&a {name: X}, *a]', b'proxies: [', b'\xff', b'proxies: ' + b'[' * 50,
                    raw.replace(b'"type":', b'"type": "ssh", "type":', 1), payload(ssh('X'), ssh('X')),
                    payload(ssh('X'), ssh('X-B'), ssh('extra'))):
            self.assertFalse(discover(target, bad, physical, items))
        for index in range(4):
            malformed = [target, raw, physical, items]
            malformed[index] = None
            self.assertFalse(discover(*malformed))
        args = mix(source(1, ssh('X'), ssh('X-B')), source(2, ssh('Y'), ssh('Y-B')))
        args[1][0] = (*args[1][0][:2], b'proxies: [')
        self.check(discover(*args), ('Y 〔2〕', 'Y-B 〔2〕'))


if __name__ == '__main__':
    unittest.main()
