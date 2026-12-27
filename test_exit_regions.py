"""Regression cases for measured routing, cache import and isolated tests."""
from pathlib import Path
from types import SimpleNamespace
import base64
import io
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import exit_regions as geo
from monitor import measured_area, region, region_label, region_candidates, candidate_pool, match_node, Settings
from standalone import engine, flcache
from standalone.policy_scope import connection_policy
from standalone.sources import Problem


class RegionSelection(unittest.TestCase):
    def setUp(self):
        self.policy = dict(mode='稳住 IP', regions=['美国'])
        self.nodes = ('美国 01', '美国 02', '英国 03', '美国 04', 'US 05', '线路 06')
        until = time.time() + 300
        self.data = {
            'g': {'all': list(self.nodes), 'now': '美国 02'},
            '美国 01': {'_exit': ('未识别', until)},
            '美国 02': {'_exit': ('英国', until)},
            '英国 03': {'_exit': ('美国', until)},
            '美国 04': {'_exit': ('英国', time.time() - 1)},
            'US 05': {},
            '线路 06': {'_exit': ('美国', until)},
        }

    def test_failed_missing_and_expired_are_inferred_but_not_verified(self):
        for name in ('美国 01', '美国 04', 'US 05'):
            with self.subTest(name=name):
                self.assertIsNone(measured_area(name, self.data))
                self.assertEqual(region(name, self.data), '美国')
                self.assertEqual(region_label(name, self.data), '≈美国')
                for query in ('美国', '≈美国', 'us', '🇺🇸', '≈US', 'United States'):
                    self.assertTrue(match_node(name, query, self.data))
        self.assertFalse(match_node('英国 03', '≈美国', self.data))
        self.assertTrue(match_node('英国 03', '美国', self.data))
        for query in ('美国', '≈美国', 'us', '🇺🇸', '≈US', 'United States'):
            self.assertFalse(match_node('美国 02', query, self.data, source='美国'))
        self.assertTrue(match_node('美国 02', '美国 02', self.data))
        self.data['线路 06']['_exit'] = ('未识别', time.time() + 300)
        self.assertEqual(region_label('线路 06', self.data), '未识别')
        self.assertTrue(match_node('线路 06', '未识别', self.data))
        self.assertNotIn('线路 06', candidate_pool(self.data, 'g', self.policy).nodes)

    def test_measured_exit_in_second_selected_region_remains_eligible(self):
        policy = dict(self.policy, regions=['美国', '英国'])
        pool = candidate_pool(self.data, 'g', policy)
        self.assertEqual(pool.state, 'inside')
        self.assertEqual(pool.regions, ('美国', '英国'))
        self.assertEqual(pool.nodes, ('美国 02', '英国 03', '线路 06', '美国 01', '美国 04', 'US 05'))
        self.assertEqual(engine.startup_preference(policy, self.nodes, '美国 02', '英国 03', self.data),
                         '美国 02')

    def test_stable_reconnect_keeps_healthy_exit_then_tries_local_backup_before_measured_alternative(self):
        def checked(delays, areas=('英国', '美国')):
            return engine.connection_choice(self.nodes, areas, self.data, '美国 01',
                                            paused=False, stable=True, delays=delays)

        # The first exit is inferred. The second has a measured British exit,
        # and the local backup is inferred. Only this round's probes count.
        delays = {'美国 01': 900, '美国 02': 1, 'US 05': 30}
        self.assertEqual(checked(delays), '美国 01')
        self.assertEqual(checked(delays, ('英国',)), '美国 02')
        delays['美国 01'] = 0
        self.assertEqual(checked(delays), 'US 05')
        delays['US 05'] = 0
        self.assertEqual(checked(delays), '美国 02')

    def test_probe_order_keeps_fallbacks_and_only_promotes_within_tier(self):
        pool = candidate_pool(self.data, 'g', self.policy)
        self.assertEqual(pool.state, 'outside')
        self.assertEqual(pool.members, self.nodes)
        self.assertEqual(pool.nodes, ('英国 03', '线路 06', '美国 01', '美国 04', 'US 05'))
        self.assertEqual(region_candidates(pool.nodes, pool.regions, self.data, preferred='US 05'),
                         ('英国 03', '线路 06', 'US 05', '美国 01', '美国 04'))
        self.assertEqual(region_candidates(pool.nodes, pool.regions, self.data,
                                           preferred='线路 06', best_only=True), ('线路 06', '英国 03'))
        self.assertEqual(region_candidates(['美国 02', '美国 01', 'US 05'], pool.regions, self.data,
                                           preferred='US 05', best_only=True), ('US 05', '美国 01'))
        self.assertFalse(candidate_pool(self.data, 'g', dict(self.policy, regions=[])).nodes)

    def test_first_selection_and_reachable_selection_share_priorities(self):
        def first(saved):
            return engine.startup_preference(self.policy, self.nodes, saved, '美国 01', self.data)

        def checked(saved, delays):
            return engine.connection_choice(self.nodes, ('美国',), self.data, saved, paused=False, delays=delays)

        delays = {'美国 02': 1, 'US 05': 2, '美国 01': 70, '英国 03': 200, '线路 06': 350}
        self.assertEqual(first('美国 01'), '英国 03')
        self.assertEqual(checked('美国 01', delays), '英国 03')
        self.assertEqual(first('线路 06'), '线路 06')
        self.assertEqual(checked('线路 06', delays), '线路 06')
        # Both measured US exits failed. The fastest reachable exit is really British.
        reachable = {'美国 02': 1, 'US 05': 2, '美国 01': 70}
        self.assertEqual(checked('美国 01', reachable), '美国 01')
        self.assertEqual(checked('线路 06', reachable), 'US 05')
        self.assertEqual(checked('线路 06', {**reachable, '线路 06': 0, '英国 03': None}), 'US 05')
        self.assertIsNone(checked('美国 02', {'美国 02': 1}))

    def test_only_inferred_regional_selections_need_a_note(self):
        g, h, pinned, unrestricted = engine.GROUPS[:4]
        settings = Settings(group_policies={g: self.policy, h: self.policy,
                                            pinned: dict(self.policy, pinned_node='US 05')})
        picks = {g: '英国 03', h: '线路 06', pinned: 'US 05', unrestricted: '美国 01'}
        self.assertEqual(engine.selection_region_note(settings, picks, self.data), '')
        picks.update({g: '美国 01', h: '美国 04'})
        self.assertEqual(engine.selection_region_note(settings, picks, self.data).count('≈美国'), 1)

    def test_pin_and_pause_override_automatic_ranking(self):
        pin = dict(self.policy, pinned_node='美国 02')
        self.assertEqual(engine.startup_preference(pin, self.nodes, '线路 06', 'US 05', self.data), '美国 02')
        with self.assertRaisesRegex(Problem, '锁定'):
            engine.startup_preference(pin, ('线路 06',), None, '线路 06', self.data)
        group = engine.GROUPS[0]
        settings = Settings(paused=True, group_policies={group: self.policy})
        policy = connection_policy(settings, group, '美国 01', self.nodes, self.data)
        self.assertEqual(engine.startup_preference(policy, self.nodes, '美国 01', '英国 03',
                                                   self.data, paused=True), '美国 01')
        self.assertEqual(engine.connection_choice(self.nodes, ('美国',), self.data, '美国 01',
                                                  paused=True, delays={'美国 01': 70, '英国 03': 1}), '美国 01')
        for saved in ('美国 02', 'US 05'):
            with self.assertRaisesRegex(Problem, '暂停'):
                connection_policy(settings, group, saved, {'美国 02': 1, '英国 03': 2}, self.data)


class VerifiedCopyRegions(unittest.TestCase):
    @staticmethod
    def packet(name, endpoint=1):
        node = {'name':name, 'type':'wireguard', 'port':51820, 'server':f'192.0.2.{endpoint}',
                'private-key':base64.b64encode(b'a'*32).decode(),
                'public-key':base64.b64encode(b'b'*32).decode(), 'ip':'10.0.0.1'}
        return json.dumps({'proxies':[node]}).encode()

    def setUp(self):
        from standalone.source_groups import group_sources, wg_nodes
        from standalone.poolset import prepare

        self.names = ('美国 甲', '美国 副本 〔2〕', '美国 同线 〔3〕')
        self.rows = [dict(id=1, number=1, name='主', web=True, blob='a', names=['美国 甲']),
                     dict(id=2, number=2, name='本地', web=False, blob='b', names=['美国 副本'], provider_key='b'),
                     dict(id=3, number=3, name='附加', web=False, blob='c', names=['美国 同线'], provider_key='c')]
        self.raw = {p['blob']: self.packet(p['names'][0]) for p in self.rows}
        evidence = {p['blob']: wg_nodes(self.raw[p['blob']], p['names']) for p in self.rows}
        book = geo.Book.__new__(geo.Book)
        book.entries = {}
        self.store = SimpleNamespace(items=self.rows, selected=(1, 2, 3), mix={'ids':[1, 2, 3]},
                                     picks={}, areas=book, _wg_evidence=evidence,
                                     source_groups=group_sources(self.rows, evidence),
                                     read=lambda p: ('', self.raw[p['blob']]))
        self.target, self.packets = prepare(self.store, self.store.mix)
        self.now = int(time.time())

    def measure(self, index, code, age=0):
        row = self.rows[index]
        key = geo.digest(geo.local_key(row), row['names'][0])
        self.store.areas.entries[key] = (code, self.now - age)

    def test_hidden_copy_cannot_restore_measured_uk_tunnel_as_us(self):
        from standalone.policy_scope import preselection_label
        self.measure(0, 'GB', 100)
        self.measure(1, '-')
        before = self.store.areas.entries.copy()
        data = geo.target_areas(self.store, self.target, self.packets)
        self.assertEqual(data, geo.selection(self.store))
        self.assertEqual(set(data), set(self.names))
        for name in self.names:
            self.assertEqual(data[name]['_exit'], ('英国', self.now + geo.TTL - 100))
        policy = dict(regions=['美国'], mode='阈值切换', source_priority=[1])
        data['g'] = dict(all=self.names, now=self.names[0])
        self.assertEqual(candidate_pool(data, 'g', policy).nodes, ())
        self.assertIsNone(engine.connection_choice(self.names, ['美国'], data, self.names[1],
                          paused=False, delays=dict.fromkeys(self.names, 30), source_order=[1],
                          sources=dict.fromkeys(self.names, 1)))
        group = engine.GROUPS[0]
        with self.assertRaisesRegex(Problem, '英国'):
            preselection_label(Settings(group_policies={group:policy}), group, self.store, 2, '美国 副本')
        self.assertEqual(self.store.areas.entries, before)

    def test_copy_to_parent_and_single_source_do_not_reenable_excluded_nodes(self):
        self.measure(1, 'GB')
        self.store.selected = (1,)
        self.store.mix = {}
        data = geo.target_areas(self.store, self.rows[0], self.raw['a'])
        self.assertEqual(data, geo.selection(self.store))
        self.assertEqual(list(data), ['美国 甲'])
        self.assertEqual(measured_area('美国 甲', data), '英国')
        with patch('exit_regions.time.time', return_value=self.now + geo.TTL):
            self.assertEqual(geo.selection(self.store), {})

    def test_conflicting_evidence_is_private_until_one_expires(self):
        self.measure(0, 'GB', 600)
        self.measure(1, 'JP')
        a, b, c = self.names
        data = geo.selection(self.store)
        self.assertEqual(measured_area(a, data), '英国')
        self.assertEqual(measured_area(b, data), '日本')
        self.assertNotIn(c, data)
        with patch('exit_regions.time.time', return_value=self.now + geo.TTL - 500):
            data = geo.selection(self.store)
            self.assertEqual([measured_area(n, data) for n in self.names], ['日本'] * 3)
        self.measure(0, 'JP', 600)
        self.assertEqual(geo.selection(self.store)[a]['_exit'][1], self.now + geo.TTL - 600)

    def test_manual_folder_and_broken_proof_cannot_lend_evidence(self):
        from standalone.source_groups import SourceGroups
        self.measure(0, 'GB')
        self.store.source_groups.signatures[(2, '美国 副本')] = b'x' * 32
        self.assertNotIn(self.names[1], geo.selection(self.store))
        self.rows[1]['display_parent'] = 1
        self.store.source_groups = SourceGroups()
        self.store.display_groups = self.store.source_groups.with_manual(self.rows)
        self.assertEqual(self.store.display_groups.owner(2), 1)
        self.assertEqual(set(geo.selection(self.store)), {self.names[0]})

    def test_live_snapshot_revokes_borrow_when_catalog_splits(self):
        from standalone.source_groups import SourceGroups
        self.measure(0, 'GB')
        settings = Settings()
        core = SimpleNamespace(source_store=self.store, source_groups=self.store.source_groups,
                               source_ids=dict(zip(self.names, (1, 2, 3))), exit_map={},
                               pools=Mock(), live=SimpleNamespace(lock=threading.RLock()))
        core.pools.present.side_effect = lambda *_: {name:{'type':'WireGuard'} for name in self.names}
        self.enterContext(patch.dict(engine.CONNECTIONS, {(settings.api, settings.secret):core}))
        api = engine.LocalController(settings)
        api._monitor_snapshot = Mock(return_value={})
        api.request = Mock()
        api.request.return_value.status_code = 200
        api.request.return_value.json.return_value = {'providers':{}}
        self.assertEqual(measured_area(self.names[1], api.proxies()), '英国')
        self.store.source_groups = SourceGroups()
        for _ in range(2):
            data = api.proxies()
            self.assertEqual(measured_area(self.names[0], data), '英国')
            self.assertIsNone(measured_area(self.names[1], data))

    def test_staged_update_rechecks_full_configuration_and_revision(self):
        from standalone.poolset import prepare
        self.measure(0, 'GB')
        self.measure(1, 'JP')
        item = dict(self.rows[1], blob='new')
        for tunnel, expected in ((2, None), (1, '英国')):
            self.raw['new'] = self.packet('美国 副本', tunnel)
            target, packets = prepare(self.store, self.store.mix, replacement=item)
            data = geo.target_areas(self.store, target, packets)
            self.assertEqual(measured_area(self.names[1], data), expected)
            self.assertEqual(measured_area(self.names[0], data), '英国')
            self.assertEqual(measured_area(self.names[1], geo.selection(self.store)), '日本')


class ExitRegions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_location_is_not_colo_or_ip(self):
        self.assertEqual(geo.location(b'ip=192.0.2.1\ncolo=LHR\nloc=JP\n'), 'JP')
        for body in [b'colo=US', b'loc=UK1', b'loc=XX', b'loc=GB\nloc=US', b'loc=US\n'+4096*b' ']:
            self.assertIsNone(geo.location(body))

    def test_measured_region_changes_pool_search_and_saved_startup(self):
        wrong, correct = '美国 01', '英国 02'
        data = {wrong:{'_exit':('英国',time.time()+30)},correct:{'_exit':('美国',time.time()+30)},
                'g':{'all':[wrong,correct],'now':wrong}}
        policy = dict(regions=['美国'],mode='阈值切换')
        pool = candidate_pool(data,'g',policy)
        self.assertEqual(pool.nodes,(correct,))
        self.assertEqual(pool.state,'outside')
        self.assertEqual(engine.startup_preference(policy,pool.members,wrong,wrong,data),correct)
        self.assertEqual(engine.startup_preference(dict(policy,pinned_node=wrong),pool.members,wrong,wrong,data),wrong)
        self.assertFalse(match_node(wrong,'美国',data,'美国'))
        self.assertTrue(match_node(wrong,'英国',data))
        self.assertTrue(match_node(wrong,'美国 01',data))
        self.assertEqual(region_label(wrong,data),'英国')
        # Controller JSON cannot inject a trusted internal measurement.
        self.assertEqual(region_label(wrong,json.loads(json.dumps(data))),'≈美国')
        data[correct]['_exit'] = ('未识别',time.time()+1)
        self.assertEqual(candidate_pool(data,'g',policy).state,'unavailable')
        data[correct]['_exit'] = ('美国',time.time()-5)
        self.assertEqual(region(correct,data),'英国')

    def test_persist_is_encrypted_and_scoped(self):
        a = dict(id=101,number=1,blob='rev1',name='A',names=['美国'])
        b = dict(id=102,number=2,blob='rev2',name='B',names=['美国'])
        store = SimpleNamespace(items=[a,b],areas=geo.Book(self.root),mix={},selected=(a['id'],b['id']))
        key = geo.digest(geo.local_key(a),'美国')
        missing = geo.digest(geo.local_key(b),'美国')
        store.areas.put({key:'GB',missing:None})
        store.areas.put({key:None})
        self.assertNotIn(key.encode(),store.areas.path.read_bytes())
        store.areas=geo.Book(self.root)
        areas=geo.selection(store)
        self.assertEqual(set(areas), {'美国', '美国 〔2〕'})
        self.assertEqual(region('美国',areas),'英国')
        self.assertEqual(region('美国 〔2〕',areas),'美国')
        self.assertEqual(region_label('美国 〔2〕',areas),'≈美国')
        self.assertIsNone(measured_area('美国 〔2〕',areas))
        packets = [('A · 1',{'美国':'美国'},b'x'),('B · 2',{'美国 〔2〕':'美国'},b'y')]
        store.read = lambda row: ('', b'x' if row is a else b'z')
        self.assertEqual(set(geo.target_areas(store,a,packets)),{'美国'})
        self.assertEqual(set(geo.target_areas(store,a,b'x')),{'美国'})
        a['blob']='rev3'
        self.assertNotIn('美国',geo.selection(store))
        with patch('exit_regions.time.time',return_value=time.time()+geo.TTL+5):
            self.assertFalse(geo.selection(store))
            self.assertFalse(geo.Book(self.root).entries)

    def test_do_not_contact_service_if_wrong_listener_or_selector(self):
        core = Mock()
        core.child.pid=101
        core.picks.return_value={'g':'n'}
        with patch('egress_probe._loopback_owners',return_value={80:102}) as owners, \
             patch('exit_regions.requests.Session') as session:
            self.assertIsNone(geo.trace(core,'g',80,'n'))
            session.assert_not_called()
            owners.return_value={80:101}
            core.picks.return_value={'g':'other'}
            self.assertIsNone(geo.trace(core,'g',80,'n'))
            session.assert_not_called()
            core.picks.return_value={'g':'n'}
            sess=session.return_value.__enter__.return_value
            response=sess.get.return_value.__enter__.return_value
            response.status_code=200
            response.raw=io.BytesIO(b'loc=DE\n')
            self.assertEqual(geo.trace(core,'g',80,'n'),'DE')
            self.assertFalse(sess.trust_env)
            self.assertFalse(sess.get.call_args.kwargs['allow_redirects'])
            self.assertEqual(sess.get.call_args.kwargs['proxies'],{'https':'http://127.0.0.1:80'})
            owners.side_effect=[{80:101},{}]
            response.raw=io.BytesIO(b'loc=DE\n')
            self.assertIsNone(geo.trace(core,'g',80,'n'))

    def test_private_lanes_use_real_core_no_external_traffic(self):
        self._check_private_lanes()

    def test_independent_private_lanes_stay_separate_from_live_session(self):
        from standalone.engine import LocalController, local_controller_scope
        with local_controller_scope(), patch.object(LocalController, 'switch') as live_switch:
            self._check_private_lanes()
            live_switch.assert_not_called()

    def _check_private_lanes(self):
        raw=json.dumps(dict(proxies=[dict(name=n,type='http',server='127.0.0.1',port=1)
                                    for n in ('n1','n2','n3','n4','n5')])).encode()
        def response(*a,**kw):
            from contextlib import nullcontext
            return nullcontext(SimpleNamespace(status_code=200,raw=io.BytesIO(b'loc=HK\n')))
        out={}
        names=['n1','n2','n3','n4','n5','missing']
        with patch('exit_regions.requests.Session.get',side_effect=response) as get:
            geo.scan_raw(self.root,raw,names,threading.Event(),out.__setitem__)
        self.assertEqual(get.call_count,5)
        self.assertEqual(out,dict.fromkeys(names[:-1],'HK')|{'missing':None})
        self.assertFalse(list(self.root.iterdir()))

    def test_classic_local_source_checks_path_profile_and_change(self):
        root = self.root
        sub = root/'profiles'/'providers'/'8'/'proxies'
        sub.mkdir(parents=True)
        outside = root/('b'*32)
        cache = sub/('a'*32)
        node = dict(name='美国',type='http',server='127.0.0.1',port=1)
        outside.write_text('should not be read')
        cache.write_text(json.dumps({'proxies':[node],'secret':'not copied'}))
        def profile(idx):
            config=dict(currentProfileId=idx,patchClashConfig={'secret':'fixture','external-controller':'127.0.0.1:9090'})
            (root/'shared_preferences.json').write_text(json.dumps({'flutter.config':json.dumps(config)}))
        profile(8)
        config={'proxy-providers':{'Local':dict(type='file',path=cache.relative_to(root).as_posix()),
                                    'Other':dict(type='file',path=outside.name),
                                    'Online':dict(type='http',path=str(cache))}}
        (root/'config.yaml').write_text(json.dumps(config))
        self.enterContext(patch('flclash_setup.find_client_root',return_value=root))
        self.enterContext(patch.object(flcache,'choices',side_effect=flcache.CacheChoices))
        options = flcache.repair_choices()
        self.assertEqual([s.label for s in options],['Local'])
        self.assertEqual(options.skipped,1)
        old=options[0]
        self.assertNotIn(b'not copied',flcache.read(old)[2])
        book=geo.ClassicBook(root)
        book.put({geo.digest(geo.classic_key(old),'美国'):'JP'})
        data={'美国':{'provider-name':'Local'}}
        opts=Settings(secret='fixture')
        book.apply(opts,data)
        self.assertEqual(region('美国',data),'日本')
        profile(9)
        book.apply(opts,data)
        self.assertEqual(region('美国',data),'美国')
        with self.assertRaises(Problem):
            flcache.read(old)
        profile(8)
        cache.write_text(json.dumps({'proxies':[node]}))
        self.assertNotEqual(flcache.batch_key([old]),flcache.batch_key(flcache.repair_choices()))
        with self.assertRaises(Problem):
            flcache.read(old)
        book.apply(opts,data)
        self.assertEqual(region('美国',data),'美国')
