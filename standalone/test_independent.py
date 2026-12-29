"""All traffic terminates on temporary loopback servers. No real system proxy writes."""
import base64
from contextlib import ExitStack
import copy
from dataclasses import replace
import http.server
import json
import os
import hashlib
import subprocess
import sys
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

import app_routes
import flclash_setup
from monitor import Settings, DEFAULT_ROUTE_BINDINGS, members, direct_member
from subscription_summary import read_subscriptions
from .backend import Backend, guard, _kernel, _ready_name
from .engine import Core, GROUPS, ROUTES, LocalController, PortBindProblem, baseline_dns, inspect
from .live import PREFIX, Pools
from .proxy import Lease
from .sources import Problem, Sources, fetch, seal


class ColdStartHealth(unittest.TestCase):
    """Run the real delay parser, policy, readback and commit gate without starting a core."""

    def setUp(self):
        self.settings = Settings(url='https://check.invalid/original?q=1', secret='offline')
        self.backend = b = Backend.__new__(Backend)
        b.core, b.root, b.selection_cancel = None, Path('unused'), threading.Event()
        b._connection_lock = threading.Lock()
        self.saved = dict.fromkeys(GROUPS, 'B')
        item = dict(id=1, picks=self.saved, blob='one', names=list('ABCDEF'))
        b.sources = SimpleNamespace(active=item, items=[item], mix={},
                                    read=Mock(return_value=(item, b'')), remember=Mock())
        self.core = core = Core(b.root, self.settings)
        core.nodes = tuple(item['names'])
        core.pools = Pools.__new__(Pools)
        core.pools.bank, core.pools.layouts = 'nodes', {'nodes': {}}
        core.start, core.close, core.owned = Mock(), Mock(), Mock(return_value=True)
        self.data = {g: dict(now='B', all=list(core.nodes)) for g in GROUPS}
        core.choose = lambda group, name: self.data[group].update(now=name)
        self.api = core.api = Mock()
        self.api.proxies.return_value = self.data
        self.api.request.side_effect = self.request
        self.batch, self.single, self.calls = {'A': 10}, {'B': 90}, []
        self.enterContext(patch('standalone.backend.Core', return_value=core))
        self.enterContext(patch('standalone.takeover.Capture'))
        self.enterContext(patch('standalone.windows_tun.other_tun', return_value=False))
        self.enterContext(patch.dict('monitor._provider_wait', {}, clear=True))

    def request(self, method, path, **kwargs):
        self.assertEqual(method, 'GET')
        self.assertEqual(kwargs['params']['url'], self.settings.url)
        prefix = PREFIX['nodes']
        if path.startswith('/group/'):
            self.calls.append('batch')
            body = {prefix + name: ms for name, ms in self.batch.items()}
        else:
            self.assertTrue(path.endswith('/healthcheck'))
            name = unquote(path.split('/')[-2]).removeprefix(prefix)
            self.calls.append(name)
            body = {'delay': self.single[name]}
        return SimpleNamespace(status_code=200, json=lambda: body)

    def test_five_saved_choices_recheck_one_omitted_member_and_keep_it(self):
        self.backend.connect(self.settings)
        self.assertEqual(self.calls, ['batch', 'B'])
        self.assertEqual(self.core.health_delays, {'A': 10, 'B': 90})
        self.backend.sources.remember.assert_called_once_with(dict.fromkeys(GROUPS, 'B'))
        self.assertIs(self.core.api, self.api)

    def test_partial_pin_rechecks_only_missing_candidate_not_explicit_failure(self):
        self.settings.group_policies[GROUPS[0]] = {'pinned_node': 'C'}
        self.batch['B'] = 0
        self.single = {'C': 80}
        self.backend.connect(self.settings)
        self.assertEqual(self.calls, ['batch', 'C'])
        self.assertEqual(self.core.health_delays, {'A': 10, 'C': 80})
        expected = dict.fromkeys(GROUPS, 'A')
        expected[GROUPS[0]] = 'C'
        self.backend.sources.remember.assert_called_once_with(expected)

    def test_negative_recheck_allows_fallback(self):
        self.single['B'] = 0
        self.backend.connect(self.settings)
        self.assertEqual(self.calls, ['batch', 'B'])
        self.assertEqual(self.core.health_delays, {'A': 10})
        self.backend.sources.remember.assert_called_once_with(dict.fromkeys(GROUPS, 'A'))

    def test_five_different_choices_use_bounded_scoped_checks(self):
        self.saved.update(zip(GROUPS, 'BCDEF'))
        self.single = dict.fromkeys('BCDEF', 75)
        with patch.object(self.core, 'delay_map', wraps=self.core.delay_map) as probe:
            self.backend.connect(self.settings)
        scopes = [call.kwargs['names'] for call in probe.call_args_list[1:]]
        self.assertTrue(all(0 < len(scope) <= 3 for scope in scopes))
        self.assertCountEqual(self.calls, ['batch', *'BCDEF'])
        self.backend.sources.remember.assert_called_once_with(self.saved)

    def test_explicit_results_are_not_retried_and_missing_set_is_per_call(self):
        self.batch.update(B=20, C=0, D=True)
        self.backend.connect(self.settings)
        self.assertEqual(self.calls, ['batch'])
        self.assertEqual(self.core.health_unreported, frozenset('EF'))
        self.core.delay_map(self.settings.url, names=('B',))
        self.assertEqual(self.core.health_unreported, frozenset())

    def test_throttled_recheck_does_not_commit_the_batch_winner(self):
        def limited(method, path, **kwargs):
            if path.endswith('/healthcheck'):
                return SimpleNamespace(status_code=429, headers={'Retry-After': '12'})
            return self.request(method, path, **kwargs)
        self.api.request.side_effect = limited
        with self.assertRaises(Problem) as caught:
            self.backend.connect(self.settings)
        self.assertEqual(caught.exception.status, 429)
        self.assertFalse(self.core.health_unreported)
        self.backend.sources.remember.assert_not_called()
        self.core.close.assert_called_once()

    def test_cancellation_stops_next_batch_and_preserves_history(self):
        self.saved.update(zip(GROUPS, 'BCDEF'))
        self.single = dict.fromkeys('BCDEF', 75)
        def cancel(method, path, **kwargs):
            if path.endswith('/healthcheck'):
                self.backend.selection_cancel.set()
            return self.request(method, path, **kwargs)
        self.api.request.side_effect = cancel
        with self.assertRaisesRegex(Problem, '取消'):
            self.backend.connect(self.settings)
        self.assertLessEqual(len(self.calls) - 1, 3)
        self.backend.sources.remember.assert_not_called()
        self.core.close.assert_called_once()

    def test_wholly_unreported_group_still_requires_explicit_recovery(self):
        from .startup_review import NoConnection
        self.batch.clear()
        with self.assertRaises(NoConnection) as caught:
            self.backend.connect(self.settings)
        self.assertTrue(caught.exception.unreported)
        self.assertEqual(self.calls, ['batch'])
        self.backend.sources.remember.assert_not_called()
        self.core.close.assert_called_once()


class Registry:
    def __init__(self):
        self.values={'ProxyEnable':[0,4], 'ProxyServer':['old.invalid:1',1],
                     'ProxyOverride':None,'AutoConfigURL':None}
        self.original=copy.deepcopy(self.values)
        self.fail=None

    def read(self):
        return copy.deepcopy(self.values)

    def write(self,k,v):
        if self.fail==k:
            self.fail=None
            raise OSError('interrupted')
        self.values[k]=v

    def notify(self):
        pass


class Proxy(http.server.BaseHTTPRequestHandler):
    def do_CONNECT(self):
        self.server.seen.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self,*a):
        pass


class Cases(unittest.TestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        # Do not accept traffic from unrelated local clients configured to use
        # the desktop's default mixed port during the loopback tests.
        from . import engine
        available = engine.available
        stack.enter_context(patch.object(engine, 'available',
                                         lambda port=0: 0 if port == 17899 else available(port)))
        self.home=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.reg=Registry()
        self.b=Backend(self.home,self.reg)
        stack.enter_context(patch.object(flclash_setup,'local_backend',self.b))
        self.proxies=[]
        for i in range(2):
            server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Proxy)
            server.seen=[]
            threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.04},daemon=True).start()
            stack.callback(server.server_close)
            stack.callback(server.shutdown)
            self.proxies.append(server)
        self.addCleanup(self.b.disconnect)
        a,b=[p.server_port for p in self.proxies]
        self.source=('external-controller: 0.0.0.0:65534\nmixed-port: 10\nallow-lan: true\n'
                     'tun: {enable: true}\nrules: [MATCH,DIRECT]\nproxies:\n'
                     f' - {{name: UK-test, type: http, server: 127.0.0.1, port: {a}}}\n'
                     f' - {{name: US-test, type: http, server: 127.0.0.1, port: {b}}}\n').encode()

    def add(self):
        path=self.home/'test.yaml'
        path.write_bytes(self.source)
        return self.b.add('样例',file=path)

    def request(self,name,target):
        with socket.create_connection(('127.0.0.1',self.b.core.port),timeout=3) as sock:
            sock.sendall(f'CONNECT {name}:443 HTTP/1.1\r\nHost: {name}:443\r\n\r\n'.encode())
            self.assertIn(b'200',sock.recv(200))
            sock.sendall(b'local-fixture')
        import time
        for i in range(60):
            if self.proxies[target].seen:break
            time.sleep(.025)
        self.assertIn(name+':443',self.proxies[target].seen)
        self.assertFalse(self.proxies[1-target].seen)
        self.proxies[target].seen.clear()

    def test_real_controller_and_loopback_requests(self):
        self.assertEqual(DEFAULT_ROUTE_BINDINGS,ROUTES['groups'])
        for slot in ('domestic','codex','claude','muse'):
            self.assertEqual(list(getattr(Settings(),slot+'_domains')),ROUTES['domains'][slot])
        self.add()
        settings,data=self.b.connect(Settings(),dedicated=False)
        core=self.b.core
        self.assertTrue(core.owned())
        cfg=core.api.configs()
        self.assertFalse(cfg['allow-lan'])
        self.assertFalse(cfg['tun']['enable'])
        self.assertNotEqual(cfg['mixed-port'],10)
        self.assertEqual(read_subscriptions(settings).current.name,'样例')
        for group in GROUPS:
            self.assertEqual(data[group]['now'],'UK-test')
            self.assertEqual(set(members(data,group)),{'UK-test','US-test'})
            self.assertTrue(direct_member(data,group,data[group]['now']))
        core.choose(GROUPS[1],'US-test')
        for name,want in [('chatgpt.com',1),('api.openai.com',1),('claude.ai',0),('api.meta.ai',0),
                          ('googleapis.com',0),('no-real-dns.invalid',0)]:
            self.request(name,want)
        core.choose(GROUPS[0],'US-test')
        self.request('googleapis.com',1)
        self.assertEqual(core.picks()[GROUPS[3]],'UK-test')
        rows=core.api.raw_rules()
        self.assertTrue(any(row.get('payload')=='deepseek.com' and row.get('proxy')=='DIRECT' for row in rows))
        self.b.take_proxy()
        self.assertTrue(self.b.lease.owns(core.port))
        child=core.child
        self.b.disconnect()
        self.assertIsNotNone(child.poll())
        self.assertFalse((core.root/'config.yaml').exists())
        self.assertFalse((core.root/'nodes.yaml').exists())
        self.assertEqual(self.reg.original,self.reg.values)
        self.b.connect(Settings(),dedicated=False)
        self.assertEqual(self.b.core.picks()[GROUPS[1]],'US-test')

    def test_independent_core_uses_flclash_style_dns_baseline(self):
        self.add()
        self.b.connect(Settings(),dedicated=False)
        raw=json.loads((self.b.core.root/'config.yaml').read_text(encoding='utf8'))
        self.assertEqual(raw['dns'],baseline_dns())
        self.assertEqual(raw['dns']['nameserver'],list((
            'https://223.6.6.6/dns-query','https://doh.pub/dns-query','https://dns.alidns.com/dns-query')))
        self.assertEqual(raw['dns']['default-nameserver'],list(('223.6.6.6','119.29.29.29','180.184.1.1','1.0.0.1')))
        self.assertNotIn('223.5.5.5',raw['dns']['default-nameserver'])
        self.assertEqual(raw['dns']['proxy-server-nameserver'],list((
            'https://223.6.6.6/dns-query','https://doh.pub/dns-query','https://doh.360.cn/dns-query')))
        self.assertEqual(raw['dns']['fake-ip-filter'],list(('dns.msftncsi.com','www.msftncsi.com','www.msftconnecttest.com')))
        self.assertNotIn('fallback-filter',raw['dns'])
        self.assertIs(raw['ipv6'],False)
        self.assertIs(raw['tcp-concurrent'],True)
        self.assertIs(raw['unified-delay'],True)
        self.assertIs(raw['experimental']['quic-go-disable-ecn'],True)

    def test_probe_config_keeps_minimal_sandbox_without_runtime_network_fields(self):
        cfg=Core(self.home/'probe',Settings()).configure(probe=True,dedicated=False)
        self.assertIs(cfg['ipv6'],False)
        self.assertEqual(cfg['rules'],['MATCH,REJECT'])
        self.assertEqual(cfg['find-process-mode'],'off')
        for key in ('dns','mixed-port','tun','listeners','tcp-concurrent','unified-delay','experimental'):
            self.assertNotIn(key,cfg)

    def test_initial_connect_picks_fastest_healthy_node_then_preserves_choice(self):
        self.add()
        delays={'UK-test':240,'US-test':85}
        with patch.object(Core,'delay_map',return_value=delays) as probe:
            settings,data=self.b.connect(Settings(),dedicated=True)
        probe.assert_called_once()
        for group in GROUPS:
            self.assertEqual(data[group]['now'],'US-test')
        self.assertEqual(self.b.core.health_delays,delays)
        self.assertIn('2 个可用节点',self.b.core.selection_note)
        self.b.disconnect()
        # A saved healthy node wins over a faster alternative: remember the last choice.
        with patch.object(Core,'delay_map',return_value={'UK-test':20,'US-test':85}) as probe:
            settings,data=self.b.connect(Settings(),dedicated=True)
        probe.assert_called_once()
        for group in GROUPS:
            self.assertEqual(data[group]['now'],'US-test')
        self.assertEqual(self.b.core.selection_note,'上次选点已验证可用')

    def test_saved_node_that_became_unhealthy_is_replaced_on_restart(self):
        self.add()
        with patch.object(Core,'delay_map',return_value={'UK-test':240,'US-test':85}):
            self.b.connect(Settings(),dedicated=True)
        self.assertEqual(self.b.core.picks()[GROUPS[0]],'US-test')
        self.b.disconnect()
        with patch.object(Core,'delay_map',return_value={'UK-test':30}) as probe:
            settings,data=self.b.connect(Settings(),dedicated=True)
        probe.assert_called_once()
        for group in GROUPS:
            self.assertEqual(data[group]['now'],'UK-test')
        self.assertIn('上次选点失效或越界',self.b.core.selection_note)

    def test_initial_health_selection_respects_region_policy(self):
        self.add()
        policy={GROUPS[0]:{'regions':['英国'],'auto_switch_enabled':False}}
        with patch.object(Core,'delay_map',return_value={'UK-test':260,'US-test':70}):
            settings,data=self.b.connect(replace(Settings(),group_policies=policy),dedicated=True)
        self.assertEqual(data[GROUPS[0]]['now'],'UK-test')
        self.assertEqual(data[GROUPS[1]]['now'],'US-test')

    def test_pause_never_substitutes_an_outside_or_unhealthy_saved_pick(self):
        self.add()
        first = replace(Settings(), group_policies={GROUPS[0]: {'regions': ['英国']}})
        self.b.connect(first, dedicated=False)
        self.b.disconnect()
        before = self.b.sources.index.read_bytes()
        paused = replace(first, paused=True)
        usa = replace(paused, group_policies={GROUPS[0]: {'regions': ['美国'], 'auto_switch_enabled': False}})
        for opts, dedicated in ((usa, False), (usa, True), (paused, True)):
            with self.subTest(dedicated=dedicated, settings=opts.group_policies):
                with patch.object(Core, 'delay_map', return_value={'US-test': 20}):
                    with self.assertRaisesRegex(Problem, '暂停'):
                        self.b.connect(opts, dedicated=dedicated)
                self.assertIsNone(self.b.core)
                self.assertEqual(self.b.sources.index.read_bytes(), before)
        with patch.object(Core, 'delay_map', return_value={'UK-test': 200, 'US-test': 20}):
            self.b.connect(paused)
            self.assertEqual(self.b.core.picks()[GROUPS[0]], 'UK-test')
            self.b.disconnect()
            self.b.connect(replace(usa, paused=False))
            self.assertEqual(self.b.core.picks()[GROUPS[0]], 'US-test')
        self.assertEqual(self.reg.values, self.reg.original)

    def test_pause_during_start_discards_delays_and_keeps_history(self):
        self.add()
        before = self.b.sources.index.read_bytes()
        self.b.selection_cancel = threading.Event()
        def late(url):
            self.b.selection_cancel.set()
            return {'US-test': 20}
        with patch.object(Core, 'delay_map', side_effect=late):
            with self.assertRaisesRegex(Problem, '已取消'):
                self.b.connect(Settings())
        self.assertIsNone(self.b.core)
        self.assertEqual(self.b.sources.index.read_bytes(), before)
        self.assertEqual(self.reg.values, self.reg.original)

    def test_two_consistent_but_unexpected_readbacks_do_not_replace_history(self):
        self.add()
        before = self.b.sources.index.read_bytes()
        original = Core.picks
        def moved(core):
            if core.health_delays:
                core.choose(GROUPS[0], 'UK-test')
            return original(core)
        with patch.object(Core, 'delay_map', return_value={'US-test': 10}), patch.object(Core, 'picks', moved):
            with self.assertRaisesRegex(Problem, '未确认'):
                self.b.connect(Settings())
        self.assertIsNone(self.b.core)
        self.assertEqual(self.b.sources.index.read_bytes(), before)

    def test_initial_connect_fails_closed_when_no_node_is_healthy(self):
        self.add()
        with patch.object(Core,'delay_map',return_value={}):
            with self.assertRaises(Problem) as caught:
                self.b.connect(Settings(),dedicated=True)
        self.assertIn('未通过连通性检查',str(caught.exception))
        self.assertIsNone(self.b.core)
        self.assertFalse(self.b.lease.path.exists())

    def test_provider_merge_filters_synthetic_nodes_and_caches_missing_api(self):
        class Response:
            def __init__(self,status,payload):
                self.status_code=status;self.payload=payload
            def json(self):return self.payload
        from monitor import Controller
        api=Controller(Settings(api='http://127.0.0.1:9',secret=''))
        calls=[]
        def request(method,path,**kwargs):
            calls.append(path)
            if path=='/proxies':
                return Response(200,{'proxies':{'选择':{'type':'Selector','now':'真实节点',
                                                        'all':['真实节点','COMPATIBLE']}}})
            return Response(200,{'providers':{'nodes':{'proxies':[
                {'name':'真实节点','type':'Shadowsocks'},
                {'name':'COMPATIBLE','type':'Direct'}]}}})
        with patch.object(api,'request',side_effect=request):
            once=api.proxies()
        self.assertIn('真实节点',once)
        self.assertNotIn('COMPATIBLE',once)
        self.assertEqual(members(once,'选择'),['真实节点'])

        missing=Controller(Settings(api='http://127.0.0.1:9',secret=''))
        calls=[]
        def absent(method,path,**kwargs):
            calls.append(path)
            if path=='/proxies':
                return Response(200,{'proxies':{'选择':{'type':'Selector','now':'N','all':['N']}}})
            return Response(404,{})
        with patch.object(missing,'request',side_effect=absent):
            self.assertIn('选择',missing.proxies())
            self.assertIn('选择',missing.proxies())
        self.assertEqual(calls.count('/providers/proxies'),1)

    def test_live_app_route_and_reconnect(self):
        self.add()
        self.b.connect(Settings(),dedicated=False)
        core=self.b.core
        state=core.state()
        app_routes.inspect_live(core.root,core.api,state)
        updated=app_routes.apply_live(core.root,core.api,state,state.edit('Fixture.exe','claude',True))
        self.assertEqual(updated.state.saved.rules[0].channel,'claude')
        self.b.disconnect()
        self.b.connect(Settings(),dedicated=False)
        core=self.b.core
        self.assertEqual(core.state().saved.rules[0].name,'Fixture.exe')
        self.assertTrue(core.state().saved.rules[0].first)
        app_routes.inspect_live(core.root,core.api,core.state())

    def test_regions_and_pin(self):
        self.add()
        policy={GROUPS[0]:{'regions':['美国'],'auto_switch_enabled':False},
                GROUPS[1]:{'regions':['英国'],'pinned_node':'UK-test'}}
        self.b.connect(replace(Settings(),group_policies=policy),dedicated=False)
        self.assertEqual(self.b.core.picks()[GROUPS[0]],'US-test')
        self.assertEqual(self.b.core.picks()[GROUPS[1]],'UK-test')

    def test_same_name_profiles_have_separate_selections_across_restart(self):
        first = self.add()
        self.b.connect(Settings(),dedicated=False)
        self.b.core.choose(GROUPS[1], 'US-test')
        self.b.disconnect()
        second = self.add()
        self.assertNotEqual(first['id'], second['id'])
        self.b.connect(Settings(),dedicated=False)
        self.assertEqual(self.b.core.picks()[GROUPS[1]], 'UK-test')
        self.b.core.choose(GROUPS[2], 'US-test')
        self.b.disconnect()
        self.b.sources=Sources(self.home)
        for index,selected in ((0,1),(1,2),(0,1)):
            with self.subTest(index=index):
                self.b.sources.select(self.b.sources.items[index])
                self.b.connect(Settings(),dedicated=False)
                self.assertEqual(self.b.core.picks(), {
                    group: 'US-test' if i==selected else 'UK-test' for i,group in enumerate(GROUPS)
                })
                self.b.disconnect()
        self.b.sources.delete(self.b.sources.active)
        self.assertEqual(self.b.sources.active['id'],second['id'])
        self.assertEqual(self.b.sources.active['picks'][GROUPS[2]],'US-test')
        self.assertEqual(self.reg.values, self.reg.original)

    def test_import_atomicity_and_update(self):
        store=self.b.sources
        secret='https://provider.invalid/never-log-this-token'
        valid=lambda d:inspect(d,self.home)
        p=store.save('测试',secret,self.source,'expire=1876543210; upload=5; download=6; total=20',valid)
        self.assertEqual(store.summary().active.used,11)
        self.assertNotIn(b'never-log-this',store.file(p).read_bytes())
        self.assertEqual(Sources(self.home).read(p),(secret,self.source))
        store.remember({GROUPS[0]:'UK-test'})
        p=store.active
        for raw in (b'proxies: []',self.source.replace(b'UK-test',b'AAA'),
                    b'proxies:\n - {name: bypass, type: direct}'):
            with self.assertRaises(Problem):
                store.save('改动',secret,raw,'',valid,p)
            self.assertEqual(store.active,p)
            self.assertEqual(store.read(p)[1],self.source)
        after=store.save('测试',secret,self.source,'total=200',valid,p)
        self.assertEqual(after['id'],p['id'])
        self.assertFalse(store.file(p).exists())
        self.assertEqual(after['picks'][GROUPS[0]],'UK-test')
        uri=b'trojan://example@127.0.0.1:1#Fixture'
        for payload in (uri,base64.b64encode(uri)):
            self.assertEqual(valid(payload),('Fixture',))
        p2=self.add()
        store.select(after)
        self.assertEqual(store.summary().others[0].identity,p2['id'])
        store.delete(after)
        self.assertEqual(store.active,p2)
        self.assertEqual(store.summary().active.total,None)

    def test_system_proxy_recovery(self):
        lease=self.b.lease
        for k in ('ProxyEnable','ProxyOverride','ProxyServer'):
            self.reg.fail=k
            with self.assertRaises(OSError):lease.acquire(10001)
            self.assertEqual(self.reg.values,self.reg.original)
        lease.acquire(10001)
        Backend(self.home,self.reg)
        self.assertEqual(self.reg.values,self.reg.original)
        lease.acquire(10001)
        self.reg.values['ProxyServer']=['someone-else:9000',1]
        current=self.reg.read()
        note=lease.release()
        self.assertIn("其他程序",note)
        saved=list(self.home.glob("proxy-before-*.bin"))
        self.assertEqual(len(saved),1)
        original,_=json.loads(seal(saved[0].read_bytes(),decrypt=True))
        self.assertEqual(self.reg.original,original)
        self.assertFalse(lease.path.exists())
        self.assertEqual(current,self.reg.values)
        with self.assertRaises(Problem):lease.acquire(10002)
        self.reg.values['ProxyEnable']=[0,4]
        self.reg.values['AutoConfigURL']=['https://proxy.invalid/example.pac',1]
        with self.assertRaises(Problem):lease.acquire(10002)

    def test_guard_failure_before_first_write(self):
        lease=self.b.lease
        def unready(tag):
            self.assertEqual(tag,hashlib.sha256(lease.path.read_bytes()).hexdigest())
            self.assertEqual(self.reg.read(),self.reg.original)
            raise Problem("not ready")
        with patch.object(self.reg, "write", wraps=self.reg.write) as write:
            with self.assertRaises(Problem):
                lease.acquire(10001,unready)
            write.assert_not_called()
        self.assertFalse(lease.path.exists())
        self.assertEqual(self.reg.original,self.reg.read())

    def test_guard_process_handle_and_restore(self):
        # A real disposable process and Win32 event, but only a fake registry.
        lease=self.b.lease
        lib=_kernel()
        with subprocess.Popen([sys.executable, "-c", "import sys;sys.stdin.read()"],
                              stdin=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW) as parent:
            observers=[]
            def start(tag):
                event=lib.CreateEventW(None,True,False,_ready_name(tag))
                self.assertTrue(event)
                try:
                    watcher=threading.Thread(target=guard,args=(self.home,parent.pid,tag),daemon=True)
                    observers.append(watcher)
                    watcher.start()
                    self.assertEqual(lib.WaitForSingleObject(event,3000),0)
                    self.assertEqual(self.reg.original,self.reg.read())
                finally:
                    lib.CloseHandle(event)
            with patch('standalone.backend.Lease',return_value=lease):
                lease.acquire(10001,start)
                self.assertTrue(lease.owns(10001))
                parent.stdin.close()
                parent.wait(timeout=4)
                observers[0].join(timeout=4)
                self.assertFalse(observers[0].is_alive())
                self.assertEqual(self.reg.original,self.reg.read())
                self.assertFalse(lease.path.exists())

    def test_unavailable_parent_and_superseded_guard(self):
        lease=self.b.lease
        lease.acquire(10002)
        tag=hashlib.sha256(lease.path.read_bytes()).hexdigest()
        lib=Mock()
        lib.OpenProcess.return_value=None
        with patch('standalone.backend._kernel',return_value=lib),patch('standalone.backend.Lease',return_value=lease):
            guard(self.home,42,tag)
        self.assertTrue(lease.owns(10002))
        lease.release()
        lease.acquire(10002)
        lease.release(expected_tag=tag)
        self.assertTrue(lease.owns(10002))

    def test_crash_staging_cleanup(self):
        for f in [self.home/'sessions'/'1122'/'engine',self.home/'inspect-example']:
            f.mkdir(parents=True)
            (f/'.routewatch-test').write_bytes(b'temp')
            (f/'unrelated.txt').write_bytes(b'keep')
        Backend(self.home,self.reg)
        # A filename alone is no longer enough to establish ownership.
        self.assertEqual(len(list(self.home.rglob('.routewatch-test'))), 2)
        self.assertEqual(len(list(self.home.rglob('unrelated.txt'))),2)

    def _start_with_fake_kernel(self, message):
        import standalone.engine as engine_module
        attempts = []
        class Child:
            pid = 4242
            def poll(self):
                return 1
        class FakePopen:
            def __init__(self, command, **kwargs):
                attempts.append(command)
                kwargs["stdout"].write(message)
                self.pid = 4242
            def poll(self):
                return 1
        class Apps:
            key = 'b' * 24
            def paths(self):
                return {}
        ports = iter(range(21001, 21013))
        with patch.object(engine_module, "BINARY", self.home / "fake-mihomo.exe"),                 patch.object(engine_module, "available", side_effect=lambda *a: next(ports)),                 patch.object(engine_module, "Popen", FakePopen, create=True),                 patch.object(engine_module.subprocess, "Popen", FakePopen),                 patch.object(engine_module, "protect", return_value=lambda: None),                 patch.object(engine_module, "prepare_registry", return_value=Apps()),                 patch.object(engine_module, "make_rules", return_value=((), [])),                 patch.object(engine_module.time, "sleep", return_value=None):
            core = Core(self.home / "bind-fixture")
            with self.assertRaises(Exception) as raised:
                core.start(self.source, dedicated=False)
        return attempts, raised.exception

    def test_port_bind_conflict_retries_only_confirmed_bind_failure(self):
        attempts, error = self._start_with_fake_kernel(
            b"listen tcp 127.0.0.1:21002: bind: Only one usage of each socket address is normally permitted.\n")
        self.assertIsInstance(error, PortBindProblem)
        self.assertEqual(len(attempts), 3)

    def test_bad_yaml_does_not_retry_ports(self):
        attempts, error = self._start_with_fake_kernel(
            b"yaml: unmarshal errors: line 2: cannot unmarshal !!str into proxies\n")
        self.assertEqual(len(attempts), 1)
        self.assertNotIsInstance(error, PortBindProblem)
        self.assertIn("有效节点", str(error))

    def test_reject_cleartext_and_cross_scheme_redirect(self):
        for url in ('http://invalid/','file:///invalid','https://username:password@example.invalid/'):
            with self.assertRaises(Problem):fetch(url)
        with patch('requests.Session.get') as mock:
            response=mock.return_value.__enter__.return_value
            response.is_redirect=True
            response.headers={'Location':'http://invalid/path'}
            with self.assertRaises(Problem):fetch('https://fixture.invalid/sub')
            self.assertEqual(mock.call_count,1)
