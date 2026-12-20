"""Regression cases for measured routing, cache import and isolated tests."""
from pathlib import Path
from types import SimpleNamespace
import io
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import exit_regions as geo
from monitor import region, region_label, candidate_pool, match_node, Settings
from standalone import engine, flcache
from standalone.sources import Problem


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
        a = dict(id='one',number=1,blob='rev1',name='A',names=['美国'])
        b = dict(id='two',number=2,blob='rev2',name='B',names=['美国'])
        store = SimpleNamespace(items=[a,b],areas=geo.Book(self.root),mix={},selected=['one','two'])
        key = geo.digest(geo.local_key(a),'美国')
        missing = geo.digest(geo.local_key(b),'美国')
        store.areas.put({key:'GB',missing:None})
        store.areas.put({key:None})
        self.assertNotIn(key.encode(),store.areas.path.read_bytes())
        store.areas=geo.Book(self.root)
        areas=geo.selection(store)
        self.assertEqual(region('美国',areas),'英国')
        self.assertEqual(region('美国 〔2〕',areas),'未识别')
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
