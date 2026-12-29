"""Exercise actual Mihomo and TCP streams on loopback, without changing Windows settings."""
from contextlib import contextmanager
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
                request = self.rfile.readline().split()
                while self.rfile.readline().strip():
                    pass
                if len(request) >= 2 and request[1].startswith(b'/probe-'):
                    import time
                    self.server.seen.append(request[1])
                    if request[1] == b'/probe-off':
                        return
                    time.sleep(.04)  # Ensure a measurable response even on loopback.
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

    def test_hot_stage_repeats_only_the_interrupted_read(self):
        import requests
        from .live import Pools
        pools = self.core.pools
        api = self.core.live.raw
        old = self.stream()
        self.assertEqual(old(), b'B')
        write, read = Pools.write, api.raw_proxies
        writes, interrupted = [], []

        def stage(bank, raw, *, refresh):
            write(pools, bank, raw, refresh=refresh)
            writes.append(bank)

        def readback():
            if writes and not interrupted:
                interrupted.append(True)
                raise requests.ConnectionError('transient local read failure')
            return read()

        pid = self.core.child.pid
        with patch.object(pools, 'write', stage), patch.object(api, 'raw_proxies', readback):
            self.b.use(self.bitem, replace(self.s, group_regions={GROUPS[0]: ['美国']}))
        self.assertEqual(len(writes), 1)
        self.assertEqual(interrupted, [True])
        self.assertEqual(self.core.child.pid, pid)
        self.assertEqual(self.b.sources.active['id'], self.bitem['id'])
        self.assertEqual(old(), b'B')
        self.assertEqual(self.stream()(), b'A')

    def test_hot_stage_stops_after_unconfirmed_reads_and_keeps_the_live_route(self):
        import requests
        from monitor import ControllerHTTPError
        pools = self.core.pools
        api = self.core.live.raw
        before = self.core.picks()
        start = pools.bank
        for error, limit in ((requests.Timeout('secret-url'), 3), (ControllerHTTPError(403), 1)):
            write, read = pools.write, api.raw_proxies
            writes, failed = [], []

            def stage(bank, raw, *, refresh):
                write(bank, raw, refresh=refresh)
                writes.append(bank)

            def readback():
                if writes:
                    failed.append(True)
                    raise error
                return read()

            with self.subTest(error=type(error).__name__), patch.object(pools, 'write', stage), \
                    patch.object(api, 'raw_proxies', readback), self.assertRaises((Problem, ControllerHTTPError)):
                self.b.use(self.bitem, self.s)
            self.assertEqual(len(failed), limit)
            self.assertEqual(len(writes), 1)
            self.assertEqual(self.core.picks(), before)
            self.assertEqual(self.b.sources.active['id'], self.a['id'])
            self.assertEqual(start, pools.bank)
            self.assertEqual(self.stream()(), b'B')

    def test_incomplete_first_confirmation_cannot_overwrite_previous_session(self):
        self.b.disconnect()
        original = self.b.sources.index.read_bytes()
        with patch('standalone.engine.Core.picks',return_value={GROUPS[0]:'UK-test'}):
            with self.assertRaisesRegex(Problem,'全部通道'):
                self.b.connect(self.s,dedicated=False)
        self.assertIsNone(self.b.core)
        self.assertEqual(self.b.sources.index.read_bytes(),original)

    def test_paused_manual_choice_keeps_the_existing_tcp_stream_and_only_moves_new_requests(self):
        from .preflight import ManualSwitchRequired
        core, old = self.core, self.stream()
        settings = replace(self.s, paused=True, group_policies={GROUPS[0]: {'regions': ['美国']}})
        self.assertEqual(old(), b'B')
        with self.assertRaises(ManualSwitchRequired) as prompt:
            self.b.use(self.bitem, settings)
        self.assertEqual(old(), b'B')
        self.assertEqual(self.stream()(), b'B')
        self.b.use(self.bitem, settings, approval=prompt.exception.proposal)
        self.assertIs(self.b.core, core)
        self.assertTrue(core.selection_settings.paused)
        self.assertEqual(core.picks()[GROUPS[0]], 'US-test')
        self.assertEqual(old(), b'B')
        self.assertEqual(self.stream()(), b'A')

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

    def test_mixed_files_same_names_exclusion_and_reconnect(self):
        ids = [p['id'] for p in self.b.sources.items]
        core = self.core
        original_stream = self.stream()
        self.b.mix_sources(ids, {str(ids[1]):['UK-test']}, self.s)
        self.assertEqual(core.nodes, ('UK-test', 'US-test', 'US-test 〔2〕'))
        data = core.api.proxies()
        self.assertEqual(data['US-test 〔2〕']['rw-source'],'B · 2')
        self.assertEqual(data['US-test']['rw-source'],'A · 1')
        self.assertEqual(set(core.delay_map(self.s.url)), set(core.nodes))
        core.choose(GROUPS[0], 'US-test 〔2〕')
        self.assertGreater(core.api.delay('US-test 〔2〕',url=self.s.url) or 0,0)
        self.assertEqual(original_stream(), b'B')
        self.assertEqual(self.stream()(), b'A')
        pin = replace(self.s,group_policies={GROUPS[0]:{'pinned_node':'US-test 〔2〕'}})
        with self.assertRaisesRegex(Problem,'锁定'):
            self.b.mix_sources([ids[0]], {}, pin)
        self.b.disconnect()
        self.b.sources = Sources(self.home)
        self.s,_ = self.b.connect(replace(Settings(),url='http://check.invalid/status'),dedicated=False)
        self.core = self.b.core
        self.assertEqual(self.core.picks()[GROUPS[0]], 'US-test 〔2〕')
        self.assertNotIn('UK-test 〔2〕',self.core.nodes)
        self.assertEqual(self.stream()(), b'A')
        self.b.mix_sources([ids[0]], {}, self.s)
        self.assertEqual(len(self.core.nodes),2)
        self.assertEqual(len(self.b.sources.items),2)

    def test_mixed_uri_and_yaml_keep_disabled_nodes_out_of_probes(self):
        import base64
        self.path.write_bytes(base64.b64encode(b'trojan://example@127.0.0.1:1#US-test'))
        third = self.b.add('URI',file=self.path)
        ids = [self.a['id'],third['id']]
        self.b.mix_sources(ids, {str(ids[0]):['UK-test']}, self.s)
        self.assertEqual(self.core.nodes,('US-test','US-test 〔3〕'))
        self.assertEqual(set(self.core.delay_map(self.s.url)),{'US-test'})
        self.assertEqual(self.core.api.proxies()['US-test 〔3〕']['type'].lower(),'trojan')

    def test_same_name_pin_cannot_cross_subscriptions_in_any_mode(self):
        ids = [p['id'] for p in self.b.sources.items]
        lock = replace(self.s, group_policies={GROUPS[0]:{'pinned_node':'US-test'}})
        target = lambda: self.b.sources.items[1]
        with self.assertRaisesRegex(Problem, '锁定'):
            self.b.use(target(), lock)
        self.b.mix_sources(ids, {}, lock)
        old = self.stream()
        with self.assertRaisesRegex(Problem, '锁定'):
            self.b.use(target(), lock)
        self.assertEqual(self.b.sources.selected, tuple(ids))
        self.assertEqual(self.stream()(), b'B')
        self.assertEqual(old(), b'B')
        self.b.disconnect()
        with self.assertRaisesRegex(Problem, '锁定'):
            self.b.use(target(), lock)
        self.assertEqual(Sources(self.home).selected, tuple(ids))
        self.b.use(target(), self.s)
        self.assertEqual(Sources(self.home).selected, (ids[1],))

    def test_offline_mix_refresh_does_not_rebind_selected_alias(self):
        ids = [p['id'] for p in self.b.sources.items]
        self.b.mix_sources(ids, {str(ids[1]):['UK-test']}, self.s)
        self.core.choose(GROUPS[0], 'US-test 〔2〕')
        self.b.disconnect()
        store = self.b.sources
        previous = store.index.read_bytes()
        old = store.items[1]
        blob = store.file(old).read_bytes()
        with patch('standalone.backend.fetch',return_value=(self.source.replace(b'US-test', b'JP-test'),'')):
            with self.assertRaisesRegex(Problem, '正在使用'):
                self.b.add(old=old, settings=self.s)
        self.assertEqual(store.index.read_bytes(), previous)
        self.assertEqual(store.file(old).read_bytes(), blob)
        self.s,_ = self.b.connect(replace(Settings(),url='http://check.invalid/status'),dedicated=False)
        self.core = self.b.core
        self.assertEqual(self.core.picks()[GROUPS[0]], 'US-test 〔2〕')
        self.assertEqual(self.stream()(), b'A')

    def test_refresh_secondary_source_keeps_identity_checks_and_exclusions(self):
        ids = [p['id'] for p in self.b.sources.items]
        self.b.mix_sources(ids, {str(ids[1]):['UK-test']}, self.s)
        self.core.choose(GROUPS[0], 'US-test 〔2〕')
        self.assertEqual(self.stream()(),b'A')
        with patch('standalone.backend.fetch',return_value=(self.source,'total=123')):
            self.b.add(old=self.b.sources.items[1],settings=self.s)
        self.assertEqual(self.b.sources.selected, tuple(ids))
        self.assertEqual(self.core.picks()[GROUPS[0]],'US-test 〔2〕')
        self.assertEqual(self.stream()(),b'B')
        self.assertNotIn('UK-test 〔2〕',self.core.nodes)
        self.assertEqual(self.b.sources.items[1]['usage']['total'],123)
        with self.assertRaises(Problem):
            self.b.sources.delete(self.b.sources.items[1])

    def test_empty_mix_and_disk_failure_do_not_replace_active_stream(self):
        ids = list(p['id'] for p in self.b.sources.items)
        with self.assertRaises(Problem):
            self.b.mix_sources([], {}, self.s)
        with self.assertRaises(Problem):
            self.b.mix_sources(ids, {str(ids[0]):list(self.core.nodes)}, self.s)
        self.b.sources.remember(self.core.picks())
        with patch.object(self.b.sources,'commit',side_effect=OSError('full')):
            with self.assertRaisesRegex(Problem,'已恢复'):
                self.b.mix_sources(ids, {}, self.s)
        self.assertFalse(self.core.live.failed)
        self.assertEqual(self.stream()(),b'B')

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

    def test_paused_live_mix_never_borrows_another_sources_same_name(self):
        self.b.sources.remember(self.core.picks())
        before = self.b.sources.index.read_bytes()
        with patch.object(self.core, 'delay_map', return_value={'UK-test': 9, 'US-test': 10}):
            with self.assertRaisesRegex(Problem, '暂停'):
                self.b.mix_sources([self.bitem['id']], {}, replace(self.s, paused=True))
        self.assertEqual(self.b.sources.index.read_bytes(), before)
        self.assertEqual(self.stream()(), b'B')

    def test_disconnect_revokes_staged_health_before_waiting_for_the_edit_lock(self):
        from threading import Event, Thread
        from unittest.mock import Mock
        started, unblock = Event(), Event()
        original = self.core.api.request
        old_bank = self.core.pools.bank
        failures = []

        def request(method, path, **kwargs):
            if path.endswith('/healthcheck'):
                started.set()
                unblock.wait(6)
                return Mock(status_code=200, json=lambda: {'delay': 15})
            return original(method, path, **kwargs)

        def switch():
            try:
                self.b.use(self.bitem, self.s)
            except Exception as exc:
                failures.append(exc)

        with patch.object(self.core.api, 'request', side_effect=request):
            thread = Thread(target=switch)
            thread.start()
            try:
                self.assertTrue(started.wait(4))
                self.assertEqual(self.core.pools.bank, old_bank)
                self.b.disconnect()
                self.assertIsNone(self.b.core)
                self.assertEqual(self.b.sources.active['id'], self.a['id'])
            finally:
                unblock.set()
                thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], Problem)
        self.assertIn('无法撤回', str(failures[0]))

    def test_live_cancel_after_health_keeps_the_original_provider(self):
        from threading import Event
        self.b.selection_cancel = Event()
        def late(*args, **kwargs):
            self.b.selection_cancel.set()
            return {'UK-test': 9, 'US-test': 10}
        with patch.object(self.core, 'delay_map', side_effect=late):
            with self.assertRaisesRegex(Problem, '已取消'):
                self.b.use(self.bitem, self.s)
        self.assertEqual(self.b.sources.active['id'], self.a['id'])
        self.assertEqual(self.stream()(), b'B')

    def test_stable_live_switch_accepts_second_selected_region(self):
        self.b.sources.remember(self.core.picks())
        previous = self.stream()
        self.assertEqual(previous(), b'B')
        opts = replace(self.s, group_policies={GROUPS[0]:dict(mode='稳住 IP', regions=['日本','美国'])})
        self.b.use(self.bitem, opts)
        self.assertIs(self.core, self.b.core)
        self.assertEqual(self.b.sources.active['id'], self.bitem['id'])
        self.assertEqual(self.core.picks()[GROUPS[0]], 'US-test')
        self.assertEqual(previous(), b'B')
        self.assertEqual(self.stream()(), b'A')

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

    def test_per_member_recovery_reconnects_with_original_target(self):
        self.b.disconnect()
        from .engine import LocalController
        original = LocalController.request
        paths = []
        def trace(controller, method, path, **kwargs):
            if '/healthcheck' in path or path.endswith('/delay'):
                paths.append((path,kwargs['params']['url']))
            return original(controller,method,path,**kwargs)
        with patch.object(LocalController, 'request', trace):
            self.b.connect(self.s, individual=True)
        self.assertEqual(len(paths),2)
        self.assertTrue(all('/healthcheck' in p and url == self.s.url for p,url in paths))
        self.assertEqual(len(self.b.core.health_delays),2)
        self.assertFalse(self.b.lease.path.exists())

    def test_locked_start_probes_only_pins_and_does_not_publish_failed_connection(self):
        self.b.disconnect()
        pinned = replace(self.s, group_policies={g:{'pinned_node':'UK-test'} for g in GROUPS})
        # The lab's two loopback proxies record which one actually received a request.
        seen = []
        original = Echo.do_CONNECT
        def record(handler):
            seen.append(handler.server.tag)
            return original(handler)
        with patch.object(Echo, 'do_CONNECT', record):
            self.b.connect(pinned)
        self.assertEqual(set(seen), {b'A'})
        self.assertEqual(set(self.b.core.health_delays), {'UK-test'})
        self.assertEqual(set(self.b.core.picks().values()), {'UK-test'})
        self.assertIn('锁定', self.b.core.selection_note)
        self.b.disconnect()
        before = dict(self.b.sources.active['picks'])
        from .engine import Core
        with patch.object(Core, 'delay_map', return_value={}) as check, self.assertRaisesRegex(Problem,'锁定'):
            self.b.connect(pinned)
        self.assertEqual(check.call_args.kwargs['names'], ('UK-test',))
        self.assertIsNone(self.b.core)
        self.assertFalse(self.b.lease.path.exists())
        self.assertEqual(before,self.b.sources.active['picks'])

    def test_reload_domains_on_dedicated_codex_listener(self):
        self.b.disconnect()
        from .engine import PORTS, available
        if not available(PORTS['codex']):
            # A running desktop can own 17891. Exercise the same real listener
            # on an ephemeral loopback port, without disturbing that instance.
            port = available()
            self.assertTrue(port)
            self.enterContext(patch.dict(PORTS, codex=port))
        self.s,_ = self.b.connect(replace(self.s,group_policies={
            name:{'pinned_node':'UK-test'} for name in GROUPS}))
        self.core = self.b.core
        self.core.choose(GROUPS[0],'US-test')
        port = next((p['port'] for p in self.core.listeners if p['name']=='codex'),None)
        self.assertIsNotNone(port)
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
        with self.assertRaisesRegex(Problem, '锁定'):
            self.b.use(extra,pinned)
        self.b.use(extra, self.s)
        for group in GROUPS:
            self.core.choose(group, 'US-test')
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

    @contextmanager
    def desktop(self):
        # Finalize Tk cycles here, before a subsequent HTTP worker triggers GC.
        import gc
        self.addCleanup(gc.collect)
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
            stack.callback(root.update_idletasks)
            from .engine import local_controller_scope
            self.enterContext(local_controller_scope())
            app = Desktop(root,self.b)
            stack.callback(app._release_variable_traces)
            app._handle_event(('independent','start',(self.s,self.core.api.proxies(),''),''))
            self.assertTrue(app._live())
            self.assertTrue(app.save(url=self.s.url))
            yield app

    def test_stable_region_controls_on_all_live_selectors(self):
        from config_store import read_config_snapshot
        picks = self.core.picks()
        with self.desktop() as app:
            app.select_page(0)
            for group in GROUPS:
                with self.subTest(group=group):
                    app.activate_group(group)
                    self.assertEqual(app.s.group, group)
                    app.select_mode('速度优先')
                    app.bulk_buttons[0]._command()
                    app.select_mode('稳住 IP')
                    self.assertTrue(all(b.winfo_manager() for b in app.bulk_buttons))
                    self.assertEqual(set(app.s.regions), {'英国', '美国'})
                    app.bulk_buttons[1]._command()
                    self.assertEqual(app.s.regions, ())
                    for area in ('英国', '美国'):
                        app.region_chips[area]._on_click()
                    self.assertEqual(set(app.s.regions), {'英国', '美国'})
                    app.region_chips['美国']._on_click()
                    self.assertEqual(app.s.regions, ('英国',))
                    app.bulk_buttons[0]._command()
            saved = read_config_snapshot(self.home / 'monitor.json')[0]
            for group in GROUPS:
                self.assertEqual(saved.group_policies[group]['mode'], '稳住 IP')
                self.assertEqual(set(saved.group_regions[group]), {'英国', '美国'})
            self.assertEqual(self.core.picks(), picks)

    def test_desktop_preview_apply_and_change_back(self):
        import main
        with self.desktop() as app:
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
                self.assertEqual(app.source_title.cget('text'),'正在查看的订阅')
                self.assertEqual(app._review()['id'],target['id'])
                self.assertIn(active['name'],app.usage_label.cget('text'))
                self.assertFalse(app.use_btn._disabled)
                app._use_selected()
                self.assertTrue(app.changing_live)
                self.assertTrue(app.use_btn._disabled)
                finish('switch')
                self.assertIn('已核验各组节点', self.core.selection_note)
                self.assertEqual(self.b.sources.active['id'],target['id'])
                self.assertEqual(app.source_title.cget('text'),'正在使用的订阅')
                self.assertEqual(app.data[GROUPS[0]]['now'],self.core.picks()[GROUPS[0]])
                self.assertEqual(app.data['US-test']['rw-revision'],target['blob'])
            app.select_page(app.inventory.index)
            app.inventory.mark(True)
            app.inventory.apply()
            finish('mix')
            self.assertFalse(app.inventory.dirty)
            self.assertEqual(len(app.inventory.live),4)
            self.assertEqual(len(self.b.sources.selected),2)
            self.assertIn('US-test 〔2〕',app.data)
            self.assertIn('B · 2',app.data['US-test 〔2〕']['rw-source'])
            app.select_page(6)
            # A single missed UI snapshot after a verified commit must not
            # show the old cards or invite the user to apply the change again.
            original = self.core.api.proxies
            published = False
            def returning():
                nonlocal published
                self.b.mix_sources((self.a['id'],), {}, app.s)
                published = True
            def readback():
                if published:
                    raise OSError('temporary readback failure')
                return original()
            with patch.object(self.core.api, 'proxies', side_effect=readback), patch.object(app, 'display') as display:
                app._work('mix', '正在应用勾选', returning)
                finish('mix')
                self.assertTrue(any('无需重复应用' in call.args[0] for call in display.call_args_list if call.args))
            self.assertEqual(tuple(self.b.sources.selected), (self.a['id'],))
            self.assertTrue(app.connection_stale)
            self.assertFalse(app.data)
            app._local_view()
            self.assertNotIn('使用中', ' '.join(app.profiles['values']))
            self.assertNotIn('正在使用', app.usage_label.cget('text'))
            app.apply_node_snapshot(original())
            self.assertEqual(app._rail_status, ('本机已连接', 'success'))
            self.assertNotIn('US-test 〔2〕', app.data)
            self.assertEqual(app.data[GROUPS[0]]['now'], self.core.picks()[GROUPS[0]])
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

    def test_filtered_probe_reads_only_target_aliases_preserves_stream_and_counts(self):
        import queue
        import threading
        from catalog_probe import Job, worker
        from quality import subscription_signature
        from .engine import LocalController, local_controller_scope
        self.enterContext(local_controller_scope())
        stream = self.stream()
        self.assertEqual(stream(), b'B')
        down,up,count = self.core.api.connection_totals()
        self.assertGreaterEqual(count,1)
        ids = [p['id'] for p in self.b.sources.items]
        self.b.mix_sources(ids, {}, self.s)
        data = self.core.api.proxies()
        sig = subscription_signature(data,self.s.route_bindings)
        policy = {'probe_url':'http://check.invalid/status'}
        focus = replace(self.s,group=GROUPS[0],group_policies={GROUPS[0]:policy})
        before = self.core.picks()
        events = queue.SimpleQueue()
        names = frozenset(('US-test 〔2〕',))
        job = Job(2,sig,GROUPS[0],'google',names,threading.Event())
        called = []
        original = LocalController.delay_result
        def call(api,name,**kwargs):
            called.append(name)
            return original(api,name,**kwargs)
        with patch.object(LocalController,'group_delay',side_effect=AssertionError('broad scan')), \
                patch.object(LocalController,'delay_result',call):
            worker(events,job,focus,data,threading.Event())
        result = []
        while not events.empty():
            result.append(events.get_nowait())
        self.assertEqual(result[-1],('done',2))
        self.assertEqual(result[-2][2],'finished')
        self.assertEqual(called,list(names))
        self.assertEqual(set(result[-2][3]),names)
        self.assertEqual(result[-2][3]['US-test 〔2〕'].status,'success')
        self.assertEqual(self.core.picks(),before)
        self.assertEqual(stream(),b'B')
        after_down,after_up,_ = self.core.api.connection_totals()
        self.assertGreaterEqual(after_down,down)
        self.assertGreaterEqual(after_up,up)

    def test_provider_uses_the_requested_url_even_after_a_success(self):
        from .engine import local_controller_scope
        self.enterContext(local_controller_scope())
        before = self.core.picks()
        for path, success in (('/probe-off',False),('/probe-on',True),('/probe-off',False)):
            with self.subTest(path=path):
                seen = self.proxies[1].seen
                seen.clear()
                result = self.core.api.delay_result('US-test', url='http://check.invalid'+path,
                                                    timeout_ms=2500)
                self.assertEqual(set(seen), {path.encode()})
                self.assertEqual(result.status == 'success', success)
                if not success:
                    self.assertIsNone(result.delay)
        self.assertEqual(self.core.picks(), before)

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
