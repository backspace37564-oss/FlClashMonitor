"""Exercise actual Mihomo and TCP streams on loopback, without changing Windows settings."""
from dataclasses import replace
import socket
import unittest
from unittest.mock import patch

import app_routes
from monitor import Settings, GroupCheckResult, reconcile_group_measurements
from . import test_independent as lab
from .engine import GROUPS
from .sources import Problem, Sources


class Echo(lab.Proxy):
    def do_CONNECT(self):
        self.connection.settimeout(5)
        self.send_response(200)
        self.end_headers()
        try:
            if self.path.startswith("check.invalid:"):
                self.rfile.readline()
                while self.rfile.readline().strip():
                    pass
                self.wfile.write(b'HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n')
            else:
                while self.rfile.read(1):
                    self.wfile.write(self.server.tag)
        except OSError:
            pass


class Switching(unittest.TestCase):
    def setUp(self):
        with patch.object(lab, 'Proxy', Echo):
            lab.Cases.setUp(self)
        for server, tag in zip(self.proxies,(b'A',b'B')):
            server.tag = tag
        self.path = self.home/'local.yaml'
        self.path.write_bytes(self.source)
        self.a = self.b.add('A',file=self.path)
        self.other = self.source.replace(b'UK-test',b'TEMP').replace(b'US-test',b'UK-test').replace(b'TEMP',b'US-test')
        self.path.write_bytes(self.other)
        self.s, _ = self.b.connect(replace(Settings(), url='http://check.invalid/status'),dedicated=False)
        self.core = self.b.core
        self.bitem = self.b.add('B',file=self.path)
        self.assertEqual(self.b.sources.active['id'], self.a['id'])
        self.core.choose(GROUPS[0],'US-test')

    def stream(self, host='googleapis.com', port=None):
        sock = socket.create_connection(('127.0.0.1', port or self.core.port),timeout=2)
        self.addCleanup(sock.close)
        sock.sendall(f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n'.encode())
        self.assertIn(b'200',sock.recv(2048))
        def read():
            sock.sendall(b'x')
            return sock.recv(1)
        return read

    def test_controller_ready_before_file_provider(self):
        from .live import Pools, HEALTH
        self.b.disconnect()
        original = Pools.snapshot
        seen = []
        def delayed(pools, data, bank):
            if len(seen)<3:
                seen.append(bank)
                return original(pools,{**data,HEALTH[bank]:{'all':['COMPATIBLE']}},bank)
            return original(pools,data,bank)
        with patch.object(Pools,'snapshot',delayed):
            self.b.connect(self.s,dedicated=False)
        self.assertEqual(len(seen),3)
        self.core=self.b.core
        self.assertEqual(self.core.picks()[GROUPS[0]],'US-test')
        pools=self.core.pools
        with self.assertRaisesRegex(Problem,'冲突'):
            original(pools,{HEALTH['nodes']:{'all':['RW-A:DIRECT']}},'nodes')

    def test_change_and_reconnect(self):
        core = self.core
        old = self.stream()
        self.assertEqual(old(), b'B')
        self.assertGreater(core.api.delay('US-test',url=self.s.url) or 0,0)
        self.assertTrue(core.delay_map(self.s.url))
        state = core.state()
        app_routes.apply_live(core.root,core.api,state,state.edit('Fixture.exe','claude',True))
        self.b.use(self.bitem, replace(self.s,group_policies={GROUPS[0]:{'regions':['美国']}}))
        self.assertEqual(core.state().saved.rules,())
        self.assertEqual(core.picks()[GROUPS[0]], 'US-test')
        self.assertIs(self.b.core,core)
        self.assertNotIn(b'UK-test',(core.root/'nodes.yaml').read_bytes())
        self.assertEqual(old(), b'B')
        self.assertEqual(self.stream()(),b'A')
        self.b.use(self.b.sources.items[0],self.s)
        self.assertEqual(self.stream()(),b'B')
        self.assertEqual(core.state().saved.rules[0].name,'Fixture.exe')
        self.b.disconnect()
        self.b.sources = Sources(self.home)
        self.b.connect(Settings(),dedicated=False)
        self.assertEqual(self.b.core.picks()[GROUPS[0]],'US-test')

    def test_failed_disk_commit_rolls_back(self):
        self.b.sources.remember(self.core.picks())
        saved = self.b.sources.active
        with patch.object(self.b.sources,'commit',side_effect=OSError('full')):
            with self.assertRaisesRegex(Problem,'已恢复'):
                self.b.use(self.bitem,self.s)
        self.assertEqual(saved, self.b.sources.active)
        self.assertNotIn(b'US-test',(self.core.root/'reserve.yaml').read_bytes())
        self.assertEqual(self.stream()(), b'B')
        self.assertFalse(self.core.live.failed)

    def test_unavailable_region_keeps_current(self):
        options = replace(self.s,group_policies={GROUPS[0]:{'regions':['日本']}})
        with self.assertRaisesRegex(Problem,'已保留'):
            self.b.use(self.bitem,options)
        self.assertEqual(self.stream()(),b'B')

    def test_application_rule_isolation_after_online_edits(self):
        core = self.core
        self.b.use(self.bitem,self.s)
        active = self.b.engine_root
        state = core.state()
        app_routes.apply_live(active,core.api,state,state.edit('OnlyB.exe','codex',True))
        self.b.use(self.b.sources.items[0],self.s)
        self.assertEqual(core.state().saved.rules,())
        self.b.use(self.b.sources.items[1],self.s)
        self.assertEqual(core.state().saved.rules[0].name,'OnlyB.exe')
        app_routes.inspect_live(active,core.api,core.state())

    def test_mismatched_controller_and_concurrent_refresh_fail_closed(self):
        with self.assertRaisesRegex(Problem,'控制器'):
            self.core.live.change(replace(self.s,secret='unrelated'))
        self.assertFalse(self.core.live.failed)
        original = self.core.delay_map
        def concurrent(*args,**kwargs):
            measured = original(*args,**kwargs)
            self.core.choose(GROUPS[0],'UK-test')
            return measured
        with patch.object(self.core,'delay_map',side_effect=concurrent):
            with self.assertRaisesRegex(Problem,'已取消'):
                self.b.use(self.bitem,self.s)
        self.assertEqual(self.core.picks()[GROUPS[0]],'UK-test')
        self.assertEqual(self.b.sources.active['id'],self.a['id'])

    def test_domains_and_catchall(self):
        core = self.core
        old = self.stream('lab.invalid')
        self.assertEqual(old(),b'A')
        core.choose(GROUPS[1],'US-test')
        new = replace(self.s,codex_domains=(*self.s.codex_domains,'lab.invalid'))
        core.live.change(new)
        self.assertEqual(self.stream('lab.invalid')(),b'B')
        self.assertEqual(old(),b'A')
        core.live.change(replace(new,route_bindings={**new.route_bindings,'other':'DIRECT'}))
        self.assertEqual(core.api.raw_rules()[-1]['proxy'],'DIRECT')
        self.assertEqual(self.stream('lab.invalid')(),b'B')
        core.live.change(self.s)
        self.assertEqual(self.stream('lab.invalid')(),b'A')
        self.assertEqual(old(),b'A')

    def test_reload_domains_on_dedicated_codex_listener(self):
        self.b.disconnect()
        self.s,_ = self.b.connect(replace(self.s,group_policies={
            name:{'pinned_node':'UK-test'} for name in GROUPS}))
        self.core = self.b.core
        self.core.choose(GROUPS[0],'US-test')
        port = next((p['port'] for p in self.core.listeners if p['name']=='codex'),None)
        if not port:
            self.skipTest('Codex listener unavailable')
        old = self.stream('googleapis.com',port)
        self.assertEqual(old(),b'B')
        new = replace(self.s,codex_domains=(*self.s.codex_domains,'googleapis.com'))
        with self.assertRaisesRegex(ValueError, '同时匹配'):
            self.core.live.change(new)
        self.assertEqual(old(),b'B')
        switched = dict(self.s.route_bindings, google=GROUPS[1], codex=GROUPS[0])
        self.core.live.change(replace(self.s,route_bindings=switched))
        for listener in self.b.listeners():
            if listener['name']=='antigravity':
                self.assertEqual(listener.get('proxy'),GROUPS[1])
        self.assertEqual(self.stream('googleapis.com',port)(),b'A')
        self.assertEqual(self.stream('googleapis.com')(),b'A')
        self.assertEqual(old(),b'B')

    def test_failed_rule_refresh_reverts(self):
        original = self.core.live.refresh
        attempts = []
        def fail_once(name):
            original(name)
            attempts.append(name)
            if len(attempts)==1:
                raise OSError('lost response')
        new = replace(self.s,claude_domains=(*self.s.claude_domains,'lab.invalid'))
        with patch.object(self.core.live,'refresh',side_effect=fail_once):
            with self.assertRaisesRegex(Problem,'已核对并恢复'):
                self.core.live.change(new)
        self.assertEqual(len(attempts),2)
        self.assertFalse(self.core.live.failed)
        self.assertNotIn('lab.invalid',[r['payload'] for r in self.core.api.raw_rules()])

    def test_online_refresh_and_inactive_edit(self):
        with patch('standalone.backend.fetch',return_value=(self.source,'total=999')):
            extra = self.b.add('remote',link='https://sample.invalid/demo')
            self.assertEqual(self.b.sources.active['id'],self.a['id'])
            extra = self.b.add(old=extra)
        self.assertEqual(self.b.sources.active['id'],self.a['id'])
        pinned = replace(self.s,group_policies={g:{'pinned_node':'US-test'} for g in GROUPS})
        self.b.use(extra,pinned)
        old = self.stream()
        self.assertEqual(old(),b'B')
        original = self.b.sources.active['blob']
        with patch('standalone.backend.fetch',return_value=(self.source,'total=998')), patch.object(self.b,'_install') as update:
            self.b.add(old=self.b.sources.active,settings=pinned)
            update.assert_not_called()
        self.assertEqual(self.b.sources.active['blob'],original)
        self.assertEqual(self.b.sources.active['usage']['total'],998)
        self.assertEqual(old(),b'B')
        with patch('standalone.backend.fetch',return_value=(self.other,'total=1000')):
            self.b.add(old=self.b.sources.active,settings=pinned)
        self.assertEqual(self.stream()(),b'A')
        self.assertEqual(old(),b'B')
        self.assertEqual(self.b.sources.active['usage']['total'],1000)
        with patch('standalone.backend.fetch',return_value=(self.other.replace(b'US-test',b'gone'),'')):
            with self.assertRaises(Problem):
                self.b.add(old=self.b.sources.active,settings=pinned)
        self.assertEqual(self.stream()(),b'A')
        self.assertEqual(old(),b'B')
        self.assertEqual(self.b.sources.active['usage']['total'],1000)

    def test_header_missing_preserves_this_subscription_only(self):
        with patch('standalone.backend.fetch',return_value=(self.source,'total=123; expire=1876543210')):
            inactive = self.b.add('A', link='https://sample.invalid/second')
        with patch('standalone.backend.fetch',return_value=(self.other,'')):
            updated = self.b.add(old=inactive)
        self.assertEqual(updated['usage']['expires'],1876543210)
        self.assertEqual(updated['usage']['total'],123)
        self.assertIsNone(self.b.sources.active['usage']['expires'])

    def test_desktop_preview_apply_and_change_back(self):
        import main
        import tkinter as tk
        from contextlib import ExitStack
        from .desktop import Desktop
        with ExitStack() as stack:
            for owner, name, value in ((main,'CONFIG_DIR',self.home),(main,'CONFIG',self.home/'monitor.json')):
                stack.enter_context(patch.object(owner,name,value))
            for owner,name in ((main,'apply_win_titlebar'),(main,'startup_enabled'),(main.pystray,'Icon'),
                                (Desktop,'_start_tray'),(Desktop,'refresh_runtime'),(Desktop,'launch_multi'),
                                (Desktop,'launch'),(main,'messagebox')):
                mock = stack.enter_context(patch.object(owner,name))
                if name == 'startup_enabled':
                    mock.return_value = False
            root = tk.Tk()
            root.withdraw()
            stack.callback(root.destroy)
            app = Desktop(root,self.b)
            stack.callback(app._release_variable_traces)
            app._handle_event(('independent','start',(self.s,self.core.api.proxies(),''),''))
            self.assertTrue(app._live())
            self.assertTrue(app.save(url=self.s.url))
            def finish(kind):
                event = app.events.get(timeout=15)
                self.assertEqual(event[:2],('independent',kind))
                self.assertFalse(event[3],event[3])
                app._handle_event(event)
                self.assertFalse(app.changing_live)
                self.assertTrue(app._live())
            app._toggle_import()
            self.assertTrue(app.add_card.winfo_manager())
            app._toggle_import()
            for index in (1,0):
                active = self.b.sources.active
                target = self.b.sources.items[index]
                app.profiles.current(index)
                app._use()
                self.assertEqual(self.b.sources.active,active)
                self.assertEqual(app.source_title.cget('text'),'待切换的订阅')
                self.assertFalse(app.use_btn._disabled)
                app._use_selected()
                self.assertTrue(app.changing_live)
                self.assertTrue(app.use_btn._disabled)
                finish('switch')
                self.assertEqual(self.b.sources.active['id'],target['id'])
                self.assertEqual(app.source_title.cget('text'),'正在使用的订阅')
                self.assertEqual(app.data[GROUPS[0]]['now'],self.core.picks()[GROUPS[0]])
                self.assertEqual(app.data['US-test']['rw-revision'],target['blob'])
            self.assertTrue(app.save(codex_domains=(*app.s.codex_domains,'lab.invalid')))
            finish('rules')
            self.assertIn('lab.invalid',self.core.live.settings.codex_domains)
            self.assertNotIn(self.s.secret,main.CONFIG.read_text(encoding='utf8'))

    def test_region_edit_waits_for_last_click_and_only_checks_current_group(self):
        from recovery import StartupRegions
        from types import SimpleNamespace
        g = GROUPS[1]
        source = self.core.api.proxies()
        options = replace(self.s,group_policies={g:{'regions':['美国'],'auto_switch_enabled':False}})
        scope = StartupRegions(options,0,on_connect=False)
        scope.region_edit(options,g,1)
        scope.observe(options,source,1.1)
        self.assertFalse(scope.pending)
        self.assertEqual(scope.reserved,{g})
        scope.observe(options,source,2)
        self.assertEqual(scope.take(options,2,{'codex':SimpleNamespace(level='ok')},{}),(g,))
        scope.keep_unchanged(replace(options,paused=True))
        self.assertFalse(scope.remaining)

    def test_shared_values_on_real_provider_snapshot(self):
        data = self.core.api.proxies()
        def apply(before, values):
            g=GROUPS[0]
            result = GroupCheckResult(g,'US-test',values,None,'')
            return reconcile_group_measurements(data,before,{g:result},settings=self.s)
        a = apply({}, {'US-test':83})
        self.assertEqual(a[GROUPS[1]].values, {'US-test':83})
        b = apply(a, {'US-test':91, 'UK-test':47})
        self.assertEqual(b[GROUPS[1]].values, {'US-test':91, 'UK-test':47})
        self.assertEqual(apply(b,{})[GROUPS[1]].values,{})
        self.assertEqual(apply(b,{'UK-test':51})[GROUPS[1]].values,{'UK-test':51})
        self.b.use(self.bitem,self.s)
        data = self.core.api.proxies()
        self.assertEqual(reconcile_group_measurements(data,b,{},settings=self.s)[GROUPS[1]].values,{})
