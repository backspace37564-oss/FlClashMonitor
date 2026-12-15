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
import unittest
from unittest.mock import Mock, patch

import app_routes
import flclash_setup
from monitor import Settings, DEFAULT_ROUTE_BINDINGS
from subscription_summary import read_subscriptions
from .backend import Backend, guard, _kernel, _ready_name
from .engine import Core, GROUPS, ROUTES, inspect
from .proxy import Lease
from .sources import Problem, Sources, fetch, seal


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
        self.assertFalse(list(self.home.rglob('.routewatch-test')))
        self.assertEqual(len(list(self.home.rglob('unrelated.txt'))),2)

    def test_reject_cleartext_and_cross_scheme_redirect(self):
        for url in ('http://invalid/','file:///invalid','https://username:password@example.invalid/'):
            with self.assertRaises(Problem):fetch(url)
        with patch('requests.Session.get') as mock:
            response=mock.return_value.__enter__.return_value
            response.is_redirect=True
            response.headers={'Location':'http://invalid/path'}
            with self.assertRaises(Problem):fetch('https://fixture.invalid/sub')
            self.assertEqual(mock.call_count,1)
