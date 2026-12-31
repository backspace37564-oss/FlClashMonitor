"""Mixed-provider regressions with an in-memory catalog and offline transports."""
import base64
from collections import Counter
from copy import deepcopy
import json
from pathlib import PurePath
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

import exit_regions as geo
import monitor
import quality
import source_priority as priority
from desk_preferences import star_key
from . import policy_scope, poolset, probe_copies
from .engine import Core
from .live import Pools
from .source_groups import display, group_sources, wg_nodes


MAIN = (11, '美国 WG')
LOCAL = (22, '美国 WG 旧名')
COPY = LOCAL[1] + ' 〔2〕'
SSH = tuple(f'美国 SSH {i}' for i in range(4))
ROOT = 'a' * 64
URL = 'https://fixture.invalid/probe'


def tunnel(name, **changes):
    return {'name':name, 'type':'wireguard', 'server':'192.0.2.1', 'port':51820,
            'private-key':base64.b64encode(b'a' * 32).decode(),
            'public-key':base64.b64encode(b'b' * 32).decode(),
            'ip':'10.0.0.2', 'udp':True, 'reserved':[1, 2, 3], **changes}


def mixed(name, **changes):
    # All eight SSH sessions intentionally have the same endpoint and credentials.
    return [tunnel(name, **changes), *(dict(name=n, type='ssh', server='192.0.2.1',
            port=22, username='fixture', password='fixture-secret') for n in SSH)]


def catalog(*sources):
    docs, evidence, items = {}, {}, []
    for number, (source, nodes, provider) in enumerate(sources, 1):
        blob = str(source)
        names = [n['name'] for n in nodes]
        item = dict(id=source, number=number, web=not provider, blob=blob, names=names,
                    name='同名来源', count=len(names), cache_root=ROOT, profile_id=number)
        if provider:
            item['provider_key'] = f'{source:064x}'
        items.append(item)
        docs[blob] = json.dumps({'proxies':nodes}).encode()
        evidence[blob] = wg_nodes(docs[blob], names)
    ids = tuple(p['id'] for p in items)
    book = geo.Book.__new__(geo.Book)
    book.entries = {}
    return NS(items=items, selected=ids, mix={'ids':list(ids)}, picks={}, areas=book,
              _wg_evidence=evidence, source_groups=group_sources(items, evidence),
              read=lambda item: ('', docs[item['blob']]), docs=docs, recovery_required=False)


def pair(subscription=None, local=None, *others):
    return catalog((11, subscription or mixed(MAIN[1]), False),
                   (22, local or mixed(LOCAL[1]), True), *others)


class MixedEvidence(unittest.TestCase):
    def test_home_and_footer_count_selected_cards_without_merging_sources(self):
        from landing import offline_summary, snapshot
        from .desktop import _selected_source_label, _selection_caption
        store = pair(None, None, (33, mixed('另一本地节点', port=51822), True),
                     (44, mixed('其他订阅', port=51823), False))
        store.items[1]['display_parent'] = store.items[2]['display_parent'] = 11
        store.active, store.resident_ids, store.data = store.items[0], (), {}
        store.selected = (11, 22, 33)
        store.mix = {'ids': list(store.selected)}
        before = deepcopy((store.items, store.mix, store.selected))
        app = NS(backend=NS(sources=store, core=None), local_task='', connection_loss='')
        state = snapshot(app)
        self.assertEqual((state.selected_sources, state.sources), (1, 2))
        self.assertEqual((state.selected, state.total), (15, 20))
        self.assertEqual(offline_summary(state)[2], '已选 1/2 个来源 · 15/20 个节点')
        self.assertEqual(_selected_source_label(store), '1 个来源（3 份配置）')
        self.assertIn('共选 1 个来源（3 份配置）', _selection_caption(store, None, False))
        self.assertEqual((store.items, store.mix, store.selected), before)
        store.selected = (22, 44)
        store.mix = {'ids': list(store.selected)}
        self.assertEqual(_selected_source_label(store), '2 个来源')
        self.assertEqual(offline_summary(snapshot(app))[2], '已选 2/2 个来源 · 10/20 个节点')

    def test_saved_manual_parent_survives_reviewed_upgrades_and_reload(self):
        from . import test_ssh_review as memory
        from .flcache import FileSnapshot, Snapshot
        from .sources import Sources

        # Reuse the catalog fixture's memory filesystem and seal boundary.
        fixture = memory.SSHReview()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        store = fixture.store
        profile = Snapshot(11, 'cloud', True, 1, b'', {}, False, root_key=ROOT)
        local = FileSnapshot(22, 'local', False, 1, b'', {}, False, 'b'*64, 'c'*32, root_key=ROOT)
        owner = store.save('cloud', memory.URL, memory.payload(tunnel(MAIN[1])), '',
                           memory.inspect, snapshot=profile)
        child = fixture.save(memory.payload(tunnel(LOCAL[1], port=51821)), snapshot=local)
        child = store.group_provider(child, owner)
        for old, name, snapshot in ((owner, MAIN[1], None), (child, LOCAL[1], local)):
            raw = memory.payload(*mixed(name))
            review = fixture.save(raw, old, snapshot=snapshot, preview=True)
            fixture.save(raw, old, snapshot=snapshot, review=review)
        for catalog in (store, Sources('/memory')):
            groups = catalog.source_groups
            self.assertFalse(groups.owners or groups.aliases or groups.copies)
            self.assertEqual(catalog.display_groups.manual, {child['id']:owner['id']})
            self.assertEqual(probe_copies.copy_key(groups, (child['id'], LOCAL[1])),
                             (owner['id'], MAIN[1]))

    def test_manual_folder_does_not_grant_access_merge_stars_or_change_source_order(self):
        store = pair()
        groups = store.source_groups
        self.assertEqual(groups.items(store.items), store.items)
        store.items[1]['display_parent'] = 11
        before = deepcopy((store.items, store.mix))
        view = display(store)
        self.assertEqual(view.manual, {22:11})
        self.assertEqual(view.children(store.items, 11), store.items[1:])
        self.assertEqual(groups.owners, {})
        self.assertEqual(groups.hosted, {MAIN, LOCAL})
        self.assertEqual(set(groups.signatures), {MAIN, LOCAL})
        self.assertNotIn('fixture-secret', repr(groups))
        for current in (groups, view):
            self.assertFalse(current.aliases or current.copies)
            self.assertFalse(current.hidden(store.selected, {'11':[MAIN[1]]}, [LOCAL]))
            for token in (MAIN, LOCAL, (11, SSH[0]), (22, SSH[0])):
                self.assertEqual(current.members(token), (token,))
        self.assertNotEqual(star_key(11, SSH[0]), star_key(22, SSH[0]))
        self.assertEqual(priority.resolve({priority.FIELD:[22, 11]}, True, groups.owners).order, (22, 11))
        self.assertTrue(priority.resolve({priority.FIELD:[11], priority.FOLDS:[[22, 11]]},
                                         True, groups.owners).blocked)
        self.assertEqual(policy_scope.fingerprints(store)[COPY], policy_scope.fingerprint(COPY, LOCAL))
        _, origins = poolset.outline(store.items, store.selected, {'11':[MAIN[1], SSH[0]]})
        self.assertIn(LOCAL, origins.values())
        self.assertNotIn(MAIN, origins.values())
        self.assertIn((22, SSH[0]), origins.values())
        self.assertEqual((store.items, store.mix), before)

    def test_either_upgrade_order_keeps_manual_group_and_pure_pair_still_folds(self):
        a, b = [tunnel(MAIN[1])], [tunnel(LOCAL[1])]
        pure = pair(a, b).source_groups
        self.assertEqual(pure.owners, {22:11})
        self.assertEqual(pure.members(LOCAL), [MAIN, LOCAL])
        self.assertEqual(probe_copies.copy_key(pure, LOCAL), MAIN)
        for store in (pair(a, None), pair(None, b), pair()):
            store.items[1]['display_parent'] = 11
            g = store.source_groups
            self.assertFalse(g.owners or g.aliases or g.copies)
            self.assertEqual(display(store).manual, {22:11})
            self.assertEqual(probe_copies.copy_key(g, LOCAL), MAIN)
            self.assertEqual(probe_copies.copy_key(g, MAIN), MAIN)
            self.assertIs(probe_copies.guard(g, LOCAL), probe_copies.guard(g, MAIN))

    def test_only_unique_complete_tunnels_in_a_verified_pair_share(self):
        original = mixed(MAIN[1])
        original.append(tunnel('第三方', port=1234))
        local = mixed(LOCAL[1])
        local[0] = dict(reversed(list(local[0].items())))
        local[1]['port'] = 2222
        g = pair(original, local).source_groups
        self.assertEqual(g.hosted, {MAIN, LOCAL})
        self.assertIsNone(probe_copies.copy_key(g, (11, '第三方')))
        self.assertEqual(probe_copies.copy_key(g, LOCAL), MAIN)
        for diff in ({'udp':False}, {'reserved':[1, 3, 2]}, {'dns':['192.0.2.53']},
                     {'private-key':'invalid'}, {'port':True}, {'server':''},
                     {'public-key':base64.b64encode(b'c' * 32).decode()}):
            with self.subTest(option=next(iter(diff))):
                store = pair(local=mixed(LOCAL[1], **diff))
                store.items[1]['display_parent'] = 11
                self.assertFalse(probe_copies.has_copies(display(store)))
                self.assertNotIn(MAIN, store.source_groups.hosted)

    def test_ambiguous_or_incomplete_sources_do_not_supply_a_measurement_key(self):
        for store in (pair(mixed(MAIN[1]) + [tunnel('duplicate')]),
                      pair(local=mixed(LOCAL[1]) + [tunnel('duplicate')]),
                      pair(None, None, (33, mixed('another'), False)),
                      pair(None, None, (33, mixed('broken', port=0), False))):
            self.assertFalse(probe_copies.has_copies(store.source_groups))
        store = pair()
        for change in ({'cache_root':None}, {'cache_root':'b' * 64}, {'count':4}, {'names':[]},
                       {'names':[MAIN[1], *SSH[:3], 'stale']}, {'names':[MAIN[1], *SSH, SSH[0]]},
                       {'id':22}, {'blob':'22'}, {'web':False, 'profile_id':None}):
            with self.subTest(field=next(iter(change))):
                items = [dict(store.items[0], **change), store.items[1]]
                g = group_sources(items, store._wg_evidence)
                self.assertFalse(probe_copies.has_copies(g))
        unbound = dict(store.items[0], web=False)
        unbound.pop('profile_id')
        self.assertFalse(probe_copies.has_copies(group_sources([unbound, store.items[1]], store._wg_evidence)))
        for value in (None, b'short', [], 'not-a-digest'):
            evidence = deepcopy(store._wg_evidence)
            evidence['11'][MAIN[1]] = value
            self.assertFalse(probe_copies.has_copies(group_sources(store.items, evidence)))
        for item in store.items:
            item.pop('cache_root')
        self.assertFalse(probe_copies.has_copies(group_sources(store.items, store._wg_evidence)))
        store = pair(None, None, (33, mixed('another'), False))
        for missing in ({}, wg_nodes(b'proxies: [wireguard', ['another'])):
            evidence = dict(store._wg_evidence, **{'33':missing})
            self.assertFalse(probe_copies.has_copies(group_sources(store.items, evidence)))

    def test_region_is_borrowed_both_ways_without_writes_and_revoked_on_staged_change(self):
        store = pair()
        now = int(time.time())
        a, b = map(geo.local_key, store.items)
        book = store.areas.entries
        book[geo.digest(a, MAIN[1])] = ('GB', now - 10)
        book[geo.digest(a, SSH[0])] = ('JP', now)
        book[geo.digest(b, LOCAL[1])] = ('-', now)
        before = book.copy()
        self.assertEqual(geo.selection(store)[COPY]['_exit'], ('英国', now - 10 + geo.TTL))
        self.assertEqual(set(geo.selection(store)), {MAIN[1], COPY, SSH[0]})
        self.assertEqual(book, before)
        item = dict(store.items[1], blob='new')
        for port, expected in ((51820, '英国'), (51821, None)):
            store.docs['new'] = json.dumps({'proxies':mixed(LOCAL[1], port=port)}).encode()
            target, packets = poolset.prepare(store, store.mix, replacement=item)
            data = geo.target_areas(store, target, packets)
            self.assertEqual(monitor.measured_area(COPY, data), expected)
        book.clear()
        book[geo.digest(b, LOCAL[1])] = ('JP', now)
        store.selected, store.mix = (11,), {}
        self.assertEqual(geo.selection(store), {MAIN[1]:{'_exit':('日本', now + geo.TTL)}})
        with patch('exit_regions.time.time', return_value=now + geo.TTL):
            self.assertEqual(geo.selection(store), {})
        store.source_groups.signatures[LOCAL] = b'x' * 32
        self.assertEqual(geo.selection(store), {})

    def test_conflicts_across_full_and_mixed_peers_never_propagate(self):
        store = pair([tunnel(MAIN[1])], None, (33, [tunnel('旧副本')], True))
        g = store.source_groups
        self.assertEqual(g.owners, {33:11})
        self.assertEqual(g.members(MAIN), [MAIN, (33, '旧副本')])
        now = int(time.time())
        for p, code in zip(store.items[1:], ('JP', 'GB')):
            store.areas.entries[geo.digest(geo.local_key(p), p['names'][0])] = (code, now)
        self.assertIsNone(geo.local_reader(store)(MAIN))
        self.assertEqual(g.members(MAIN), [MAIN, (33, '旧副本')])

    def test_legacy_copy_cannot_bridge_an_unknown_cache_root_to_mixed_peers(self):
        store = pair([tunnel(MAIN[1])], None, (33, [tunnel('旧副本')], True))
        legacy = store.items[-1]
        legacy.pop('cache_root')
        store.source_groups = group_sources(store.items, store._wg_evidence)
        store.areas.entries[geo.digest(geo.local_key(legacy), '旧副本')] = ('JP', int(time.time()))
        self.assertEqual(probe_copies.copy_key(store.source_groups, LOCAL), MAIN)
        self.assertIsNone(probe_copies.copy_key(store.source_groups, (33, '旧副本')))
        self.assertIsNone(geo.local_reader(store)(LOCAL))


class MixedDispatch(unittest.TestCase):
    def setUp(self):
        self.store = store = pair()
        self.settings = monitor.Settings(group='G', url=URL, route_bindings={'google':'G', 'codex':'C'},
            group_policies={g:dict(regions=['美国'], probe_url=URL, threshold=500) for g in ('G', 'C')})
        self.enterContext(patch.dict(monitor._provider_wait, {}, clear=True))
        target, packets = poolset.prepare(store, store.mix)
        self.core = core = Core.__new__(Core)
        core.owned, core.settings, core.root = lambda:True, self.settings, PurePath('unused')
        core.source_groups = store.source_groups
        core.source_ids = policy_scope.target_sources(store, target, packets)
        core.source_owners = policy_scope.source_owners(store, core.source_ids)
        core.nodes = tuple(core.source_ids)
        core.pools = pools = Pools.__new__(Pools)
        pools.core, pools.capacity, pools.bank, pools.revision, pools.layouts = core, 2, 'nodes', 'epoch', {}
        with patch('standalone.live.atomic'):
            pools.write('nodes', packets, refresh=False)
        self.rows = {}
        for public, ident in core.source_ids.items():
            original = pools.layouts['nodes'][public][3]
            self.rows[public] = {'type':'SSH' if original in SSH else 'WireGuard', 'id':public,
                                 priority.LOCAL_ID:ident, priority.LOCAL_OWNER:core.source_owners[public],
                                 'rw-original':original, 'rw-revision':pools.revision}
        for group, current in [('G', COPY), ('C', MAIN[1])]:
            self.rows[group] = dict(type='Selector', now=current, all=list(core.nodes))
        self.calls = []
        core.api = NS(proxies=lambda:self.rows, request=self.healthcheck)

    def healthcheck(self, method, path, **kwargs):
        self.assertEqual(method, 'GET')
        self.assertTrue(path.endswith('/healthcheck'))
        wire = unquote(path.split('/')[-2])
        name, = [n for layout in self.core.pools.layouts.values() for n,row in layout.items() if row[1] == wire]
        self.calls.append(name)
        return NS(status_code=200, json=lambda:{'delay':30})

    def api(self, settings):
        def sample(name, **kwargs):
            self.calls.append(name)
            return quality.ProbeResult('success', 30, 'node', settings.url)
        return NS(s=settings, independent_controller=True, owner=self.core, proxies=lambda:self.rows,
                  delay=lambda n:sample(n).delay, delay_result=sample,
                  group_delay=Mock(side_effect=AssertionError('group request would probe both WG copies')))

    def test_real_delay_map_dispatches_one_wg_and_eight_ssh_and_respects_scope(self):
        core = self.core
        self.settings.group_policies['G']['pinned_node'] = COPY
        self.assertEqual(core.source_ids, core.source_owners)
        self.assertEqual(core.delay_map(URL), dict.fromkeys(core.nodes, 30))
        self.assertEqual(Counter(self.calls), Counter(set(core.nodes) - {MAIN[1]}))
        self.assertEqual(len(self.calls), 9)
        self.calls.clear()
        self.assertEqual(core.delay_map(URL, names=[MAIN[1]]), {MAIN[1]:30})
        self.assertEqual(self.calls, [MAIN[1]])
        item = dict(self.store.items[1], blob='changed')
        raw = self.store.docs['changed'] = json.dumps({'proxies':mixed(LOCAL[1], mtu=1216)}).encode()
        target, packets = poolset.prepare(self.store, self.store.mix, replacement=item)
        core.staged_source_ids = policy_scope.target_sources(self.store, target, packets)
        core.staged_source_groups = policy_scope.staged_groups(self.store, (item, raw))
        with patch('standalone.live.atomic'):
            core.pools.write('reserve', packets, refresh=False)
        self.calls.clear()
        core.delay_map(URL, bank='reserve', names=[MAIN[1], COPY])
        self.assertCountEqual(self.calls, [MAIN[1], COPY])

    def test_monitor_concurrent_selectors_and_quality_share_only_authorized_wg(self):
        with patch.object(monitor, 'Controller', side_effect=self.api):
            results = monitor.check_groups(self.settings, ('G', 'C'), self.rows, lambda:True,
                                           lambda _:None, allow_switch=False)
        for group, result in results.items():
            self.assertFalse(result.error, result.error)
            self.assertEqual(result.values, dict.fromkeys(self.core.nodes, 30))
            self.assertEqual(result.current, self.rows[group]['now'])
        self.assertEqual(sum(n in (MAIN[1], COPY) for n in self.calls), 1)
        self.assertEqual(set(self.calls) - {COPY, MAIN[1]}, set(self.core.nodes) - {COPY, MAIN[1]})
        self.calls.clear()
        args = self.settings, (('google', 'G'),), self.rows, lambda:True, self.api
        samples = quality.probe_shard(*args)
        self.assertEqual(len(self.calls), 9)
        self.assertEqual(len(samples), 10)
        self.assertIs(samples['google', MAIN[1]], samples['google', COPY])
        self.assertIsNot(samples['google', SSH[0]], samples['google', SSH[0] + ' 〔2〕'])
        self.calls.clear()
        samples = quality.probe_shard(*args, only_nodes=(MAIN[1], COPY), skip_nodes=(COPY,))
        self.assertEqual(self.calls, [MAIN[1]])
        self.assertEqual(list(samples), [('google', MAIN[1])])

    def test_snapshot_must_confirm_protocol_original_revision_and_physical_source(self):
        api = self.api(self.settings)
        core = self.core
        tokens = {name:probe_copies.layout_token(core.source_ids, core.pools.layouts['nodes'], name)
                  for name in core.nodes}
        expected = {MAIN[1]:MAIN, COPY:MAIN}
        self.assertEqual(probe_copies.runtime_keys(api, self.rows), expected)
        self.assertEqual(probe_copies.bank_keys(core.source_groups, tokens, {}, 'epoch', staged=True), expected)
        self.assertNotIn(COPY, probe_copies.bank_keys(core.source_groups, tokens,
                         {COPY:{'type':'SSH'}}, 'epoch', staged=True))
        self.assertEqual(probe_copies.bank_keys(core.source_groups, tokens, {}, 'epoch'), {})
        for change in ({'type':'SSH'}, {'rw-original':SSH[0]}, {'rw-revision':'old'}, {priority.LOCAL_ID:11}):
            rows = {**self.rows, COPY:{**self.rows[COPY], **change}}
            self.assertNotIn(COPY, probe_copies.runtime_keys(api, rows))
            self.assertNotIn(COPY, probe_copies.bank_keys(core.source_groups, tokens, rows, 'epoch'))
        api.independent_controller = False
        self.assertEqual(probe_copies.runtime_keys(api, self.rows), {})
        api.independent_controller = True
        core.pools.layouts.clear()
        self.assertEqual(probe_copies.runtime_keys(api, self.rows), {})
