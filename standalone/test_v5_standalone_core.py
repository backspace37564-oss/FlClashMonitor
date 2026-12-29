"""Phase 2A offline failover and ownership regressions. No host network writes."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

import monitor
import system_proxy
from . import backend, capture_center as center, desktop, engine, live, proxy, takeover, windows_tun
from . import test_independent as lab
from .sources import Problem


class Isolated(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.reg = lab.Registry()
        self.b = backend.Backend(self.root, self.reg)
        self.core = self.b.core = NS(port=17001, owned=lambda: True, live=None, api=Mock(), close=Mock())
        self.core.api.configs.return_value = {'tun': {'enable': False}}
        self.core.capture = takeover.Capture(self.b, self.core)
        self.external = self.enterContext(patch.object(windows_tun, 'other_tun', return_value=False))
        self.enterContext(patch.object(windows_tun, 'inspect_flclash', return_value=windows_tun.FlClash()))
        self.enterContext(patch.object(windows_tun, 'elevated', return_value=False))
        self.enterContext(patch.object(center, '_writable', return_value=True))


class LeaseTests(Isolated):
    def test_deferred_claim_retired_only_after_successful_close(self):
        self.b.take_proxy()
        path = self.root/'proxy-listener.json'
        self.core.close.side_effect = Problem('busy')
        with self.assertRaises(Problem):
            self.b.disconnect()
        self.assertTrue(path.exists())
        self.core.close.side_effect = lambda: self.assertTrue(path.exists())
        self.b.disconnect()
        self.assertFalse(path.exists())

    def test_recheck_after_restart_without_matching_core_and_damaged_record_quarantine(self):
        for core in (None, NS(port=16000)):
            self.b.take_proxy()
            self.b.lease.path.rename(self.root/('lost-' + str(bool(core))))
            resumed = backend.Backend(self.root, self.reg)
            self.assertIn('归属', resumed.recovery_note)
            resumed.core = core
            self.reg.values = self.reg.original.copy()
            resumed.recheck_listener()
            self.assertIsNone(resumed._listener_claim)
            self.assertNotIn('归属待核对', resumed.recovery_note)
            self.assertFalse((self.root/'proxy-listener.json').exists())
            self.b._lease_tag = self.b._listener_claim = None
        path = self.root/'proxy-listener.json'
        path.write_bytes(b'broken')
        resumed = backend.Backend(self.root, self.reg)
        with self.assertRaises(Problem):
            resumed.archive_listener_claim()
        resumed.archive_listener_claim(confirmed=True)
        self.assertFalse(path.exists())
        self.assertEqual(next(self.root.glob('proxy-listener.*.invalid')).read_bytes(), b'broken')


    def test_missing_lease_keeps_listener_through_manual_pac_and_read_errors(self):
        self.b.take_proxy()
        self.b.lease.path.rename(self.root/'lost.bin')
        with patch.object(self.reg, 'write') as write:
            for endpoint in ('127.0.0.1:17001', 'http=example:8888;https=localhost:017001', '[::1]:17001'):
                self.reg.values['ProxyServer'] = [endpoint, 1]
                with self.assertRaisesRegex(Problem, '保留内核'):
                    self.b.disconnect()
            self.reg.values.update(ProxyEnable=[0, 4], AutoConfigURL=['http://[::1]:17001/proxy.pac', 1])
            with self.assertRaisesRegex(Problem, 'PAC'):
                self.b.release_proxy()
            with patch.object(self.reg, 'read', side_effect=PermissionError):
                with self.assertRaisesRegex(Problem, '重新核对'):
                    self.b.disconnect()
            self.core.close.assert_not_called()
            self.reg.values['AutoConfigURL'] = ['http://localhost:17002/proxy.pac', 1]
            self.b.disconnect()
            self.core.close.assert_called_once()
            write.assert_not_called()

    def test_pac_query_is_not_an_active_local_endpoint(self):
        raw = self.reg.read()
        raw['AutoConfigURL'] = ['https://proxy.invalid/pac?next=http://localhost:17001', 1]
        self.assertFalse(backend._uses_listener(raw, 17001))
        raw['AutoConfigURL'] = ['http://LOCALHOST.:017001/pac', 1]
        self.assertTrue(backend._uses_listener(raw, 17001))

    def test_missing_release_reports_the_loss_even_without_an_in_memory_owner(self):
        self.b.lease.acquire(self.core.port)
        tag = self.b.lease.recovery_tag()
        self.b.lease.path.rename(self.root/'lost-on-restart.bin')
        with patch.object(self.reg, 'write') as write:
            self.assertIn('消失', self.b.lease.release(tag))
            self.b._lease_tag = tag
            with self.assertRaises(Problem):
                self.b.release_proxy()
            self.reg.values = self.reg.original.copy()
            self.b.disconnect()
            write.assert_not_called()

    def test_claim_survives_restart_but_is_never_write_authority(self):
        self.b.take_proxy()
        self.b.lease.path.rename(self.root/'lost.bin')
        with patch.object(self.reg, 'write') as write:
            resumed = backend.Backend(self.root, self.reg)
            resumed.core = self.core
            with self.assertRaises(Problem):
                resumed.disconnect()
            self.reg.values = self.reg.original.copy()
            resumed.disconnect()
            self.core.close.assert_called_once()
            write.assert_not_called()
            self.assertFalse((self.root/'proxy-listener.json').exists())

    def test_port_only_without_claim_does_not_require_registry_access(self):
        with patch.object(self.reg, 'read', side_effect=PermissionError) as read:
            self.b.disconnect()
            read.assert_not_called()

    def test_final_notification_pac_drift_preserves_external_edit(self):
        for i, after in enumerate((['http://other.invalid/proxy.pac', 1], ['', 2], None, 'absent')):
            with self.subTest(after=after):
                folder = self.root / str(i)
                folder.mkdir()
                reg = lab.Registry()
                reg.values['AutoConfigURL'] = ['', 1]
                lease = proxy.Lease(folder, reg)
                lease.acquire(self.core.port)
                def drift():
                    if after == 'absent':
                        reg.values.pop('AutoConfigURL')
                    else:
                        reg.values['AutoConfigURL'] = after
                with patch.object(reg, 'notify', side_effect=drift):
                    self.assertIn('PAC', lease.release())
                if after == 'absent':
                    self.assertNotIn('AutoConfigURL', reg.values)
                else:
                    self.assertEqual(reg.values['AutoConfigURL'], after)
                self.assertTrue(list(folder.glob('proxy-before-*.bin')))

    def test_partial_conflict_notifies_without_compensating_foreign_write(self):
        self.b.take_proxy()
        def change(name, value):
            lab.Registry.write(self.reg, name, value)
            self.reg.values['ProxyOverride'] = ['outside', 1]
        with patch.object(self.reg, 'write', side_effect=change) as writes, patch.object(self.reg, 'notify') as notify:
            with self.assertRaises(Problem):
                self.b.release_proxy(resume_if=lambda: True)
            self.assertEqual(writes.call_count, 1)
            notify.assert_called_once()
            self.assertEqual(self.reg.values['ProxyOverride'], ['outside', 1])
            self.assertEqual(self.reg.values['ProxyEnable'], [0, 4])

    def test_offline_pending_bar_binds_confirmation_and_never_connects(self):
        self.b.lease.acquire(self.core.port)
        self.b.core = None
        bar = system_proxy.ProxyBar.__new__(system_proxy.ProxyBar)
        app = bar.app = NS(backend=self.b, independent=True, local_task='', downloading_update=False,
                           _restore_blocked=lambda: False, root=None, display=Mock(), _toggle=Mock(), _work=Mock())
        bar.busy, bar.lease = False, self.b.lease
        with (patch.object(system_proxy, 'read_windows_proxy_state', return_value=dict(enabled=True, pac=True)),
              patch.object(system_proxy.messagebox, 'askyesno', return_value=True),
              patch.object(type(self.b.sources), 'active', return_value={'id': 1}),
              patch.object(self.reg, 'write') as writes):
            bar.toggle()
            self.assertEqual(app._work.call_args.args[0], 'release')
            bar.lease.path.write_bytes(b'replacement')
            with self.assertRaises(Problem):
                app._work.call_args.args[2]()
            with patch.object(bar.lease, 'recovery_tag', side_effect=PermissionError):
                bar.toggle()
            app.display.assert_called()
            app._toggle.assert_not_called()
            writes.assert_not_called()


class RuntimeTests(Isolated):
    def test_large_cache_and_transient_missing_read_do_not_lock_next_start(self):
        root = self.root/'sessions'/'88'/'engine'
        core = engine.Core(root)
        core._claim_runtime(0, '')
        with (root/'cache.db').open('wb') as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
        (root/'reserve.yaml').write_bytes(b'owned')
        original = engine.checked_bytes
        with patch.object(engine, 'checked_bytes',
                          side_effect=lambda p, n: None if p.name == 'reserve.yaml' else original(p, n)):
            self.assertTrue(core.clear_runtime(prune=False))
        self.assertEqual(list(root.iterdir()), [])
        core._claim_runtime(0, '')
        self.assertTrue(core.clear_runtime())


    def test_only_bound_assets_removed_and_empty_inspection_directory_pruned(self):
        root = self.root/'sessions'/'120'/'engine'
        core = engine.Core(root)
        core._claim_runtime(4, '1'*24)
        for name in ('config.yaml', 'nodes-1.yaml', 'rw-RW-domains-codex.list', '.config.yaml.abcde123.tmp'):
            (root/name).write_bytes(b'runtime')
        keep = ['unknown.txt', '.routewatch-abcde123', 'nodes-10.yaml', 'reserve-2extra.yaml', 'rw-FMApp-unrelated.list']
        for name in keep:
            (root/name).write_bytes(b'keep')
        inspection = self.root/'inspect-abcde123'
        engine.Core(inspection)._claim_runtime(0, '')
        (inspection/'config.yaml').write_bytes(b'fixture')
        engine.clean_sessions(self.root)
        self.assertEqual(set(p.name for p in root.iterdir()), set(keep))
        self.assertFalse(inspection.exists())

    def test_unowned_legacy_and_copied_marker_on_replaced_directory_are_retained(self):
        root = self.root/'sessions'/'123'/'engine'
        engine.Core(root)._claim_runtime(0, '')
        marker = (root/engine._OWNER).read_bytes()
        root.rename(root.with_name('retired'))
        root.mkdir()
        (root/engine._OWNER).write_bytes(marker)
        legacy = self.root/'inspect-abcdefgh'
        legacy.mkdir()
        for path in (root, legacy):
            (path/'config.yaml').write_bytes(b'foreign')
        backend.Backend(self.root, self.reg)
        for path in (root, legacy):
            self.assertEqual((path/'config.yaml').read_bytes(), b'foreign')

    def test_locked_leaf_retries_with_ownership_proof(self):
        root = self.root/'inspect-abcdefgh'
        engine.Core(root)._claim_runtime(0, '')
        (root/'nodes.yaml').write_bytes(b'data')
        with patch.object(engine, 'unlink_verified', side_effect=PermissionError):
            self.assertTrue(engine.clean_sessions(self.root))
        self.assertTrue((root/engine._OWNER).exists())
        engine.clean_sessions(self.root)
        self.assertFalse(root.exists())

    def test_reparse_parent_and_hard_link_are_never_cleaned(self):
        root = self.root/'sessions'/'321'/'engine'
        engine.Core(root)._claim_runtime(0, '')
        path = root/'config.yaml'
        path.write_bytes(b'protected')
        original = Path.lstat

        def redirected(folder):
            if folder == root.parent:
                return NS(st_mode=original(folder).st_mode, st_file_attributes=0x400)
            return original(folder)

        with patch.object(Path, 'lstat', redirected):
            engine.clean_sessions(self.root)
        self.assertEqual(path.read_bytes(), b'protected')
        alias = self.root/'alias'
        alias.hardlink_to(path)
        engine.clean_sessions(self.root)
        self.assertEqual(path.read_bytes(), alias.read_bytes())


class CaptureTests(Isolated):
    def setUp(self):
        super().setUp()
        self.core.live = NS(failed=False)

    def test_service_creation_time_required_for_destructive_access_only(self):
        peer = windows_tun.FlClash(12, 9090, True, (1080,), (1080,), 'process', service_owned=True)
        with patch.object(windows_tun, 'inspect_flclash', return_value=peer):
            state = center.inspect_capture(self.b)
            self.assertFalse(state.public()['can_takeover'])
            self.assertIn('9090', state.summary)
            self.assertTrue(replace(state, external=replace(peer, born=71)).public()['can_takeover'])
        api = Mock()
        with patch.object(windows_tun, '_runtime', return_value=(peer, api)):
            with self.assertRaises(Problem):
                windows_tun._switch_external(peer, False, lambda: None)
            api.request.assert_not_called()
        with (patch('egress_probe._loopback_owners', return_value={9090: 12, 1080: 12}),
              patch('flclash_setup._tasklist_pids', return_value={'flclashcore.exe': {12},
                                                                 'flclashhelperservice.exe': {23}}),
              patch.object(windows_tun, '_created', return_value=72)):
            with self.assertRaises(Problem):
                windows_tun.verify_listeners(replace(peer, born=71))

    def test_port_only_retains_external_baseline_and_rechecks_own_tun(self):
        self.external.return_value = True
        self.reg.values['AutoConfigURL'] = ['https://other.invalid/pac', 1]
        with patch.object(self.reg, 'write') as writes:
            self.assertIn('保留外部', self.core.capture.port_only())
            writes.assert_not_called()
        self.assertTrue(self.core.capture.port_only_selected)
        self.external.return_value = False
        self.reg.values = self.reg.original.copy()
        self.b.take_proxy()
        with patch.object(self.reg, 'notify', side_effect=lambda: setattr(
                self.core.api.configs, 'return_value', {'tun': {'enable': True}})):
            with self.assertRaises(Problem):
                self.core.capture.port_only()
        self.assertFalse(self.core.capture.port_only_selected)

    def test_lease_disappearing_during_tun_shutdown_is_not_success(self):
        self.b.take_proxy()
        self.core.api.configs.return_value = {'tun': {'enable': True}}
        def off(value):
            self.b.lease.path.rename(self.root/'lost.bin')
            self.core.api.configs.return_value = {'tun': {'enable': False}}
            return self.core.api.configs()
        self.core.api.set_tun.side_effect = off
        with self.assertRaises(Problem):
            self.core.capture.port_only()
        self.assertFalse(self.core.capture.port_only_selected)

    def test_existing_lease_requires_stable_external_tun(self):
        self.b.take_proxy()
        self.external.side_effect = [False, True]
        with self.assertRaisesRegex(Problem, '外部 TUN'):
            self.core.capture.proxy()
        self.assertTrue(self.b.lease.owns(self.core.port))

    def test_readout_keeps_history_revokes_writes_and_rejects_late_check(self):
        app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.local_task, app.runtime_busy = self.b, '', False
        app._capture_open, app.ready, app.closing = True, False, False
        app.root, app._current_tun = Mock(), Mock(return_value=True)
        app._home_pac, app._home_proxy, app._handoff_pending = False, False, True
        old = app._capture_state = replace(center.inspect_capture(self.b), record='pending', record_kind='valid')
        with patch.object(desktop.main.App, 'apply_runtime'):
            app.apply_runtime({}, {})
            app.apply_runtime({}, {})
        self.assertIs(app._capture_state, old)
        view = app.capture_status()
        self.assertIn('上次核对', view['summary'])
        self.assertFalse(view['usable'] or view['can_takeover'] or view['can_repair'])
        self.assertTrue(view['can_restore'])
        self.assertGreater(view['auth_epoch'], old.auth_epoch)
        app.root.after.assert_called_once()
        readout = app._capture_readout
        self.assertIs(readout.accept(old, old.auth_epoch), readout)
        app._capture_flight = object()
        app._handle_event(('independent', 'capture_check', (object(), old.auth_epoch, old), ''))
        self.assertIs(app._capture_readout, readout)
        fresh = center.inspect_capture(self.b)
        app._capture_state = fresh
        self.assertTrue(app._capture_readout.usable)
        app._capture_state = None
        self.assertIs(app._capture_state, fresh)
        self.assertFalse(app._capture_readout.usable)

    def test_refresh_is_single_flight_and_retries_are_bounded(self):
        app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.local_task, app.runtime_busy = self.b, '', False
        app.closing, app._capture_open, app.root = False, True, Mock()
        app._work = Mock()
        app._capture_state = center.inspect_capture(self.b)
        app._inspect_capture()
        app._inspect_capture()
        app._work.assert_called_once()
        app._capture_flight = None
        app._invalidate_capture('代理地址')
        app.runtime_busy = True
        app._schedule_capture_check()
        for _ in range(2):
            app.root.after.call_args.args[1]()
        self.assertEqual(app.root.after.call_count, 2)

    def test_restore_requires_real_valid_record_and_missing_read_is_changed(self):
        snapshot = center.inspect_capture(self.b)
        for kind in ('', 'oversized', 'corrupt', 'inaccessible'):
            self.assertFalse(replace(snapshot, record='digest', record_kind=kind).public()['can_restore'])
        self.assertFalse(replace(snapshot, record='', record_kind='valid').public()['can_restore'])
        external = replace(snapshot, proxy='flclash', external=replace(snapshot.external, identity='owned'))
        access = center.CaptureReadout(external, True).permissions()
        self.assertTrue(access['can_keep'])
        self.assertFalse(access['can_restore'])
        state = replace(snapshot, record='digest', record_kind='valid')
        self.assertTrue(center.CaptureReadout(state, True).invalidate('代理').public()['can_restore'])
        with patch.object(center, '_validate'), patch.object(center, 'checked_bytes', return_value=None):
            with self.assertRaises(center.CaptureProblem) as failed:
                center.restore_handoff(self.b, state, confirmed=True)
        self.assertEqual(failed.exception.health_state, 'capture_changed')

    def test_archive_does_not_replace_competing_target(self):
        path = center._record(self.b)
        path.write_bytes(b'broken')
        state = center.inspect_capture(self.b)
        target = self.root / ('capture-archived-' + state.record[:16] + '.bin')
        original = engine.retire_owned_file
        def race(*args, **kwargs):
            target.write_bytes(b'competitor')
            original(*args, **kwargs)
        with patch.object(engine, 'retire_owned_file', side_effect=race), self.assertRaises(Problem):
            center.archive_handoff(self.b, state, confirmed=True)
        self.assertEqual(target.read_bytes(), b'competitor')
        self.assertEqual(path.read_bytes(), b'broken')


    def test_damaged_archive_requires_explicit_fresh_environment_review_after_restart(self):
        for raw in (b'broken', b'x'*(proxy.LEASE_LIMIT+1)):
            path = center._record(self.b)
            path.write_bytes(raw)
            state = center.inspect_capture(self.b)
            self.assertTrue(state.public()['can_repair'])
            self.assertIn('尚未确认', center.archive_handoff(self.b, state, confirmed=True))
            self.assertTrue(any(p.read_bytes() == raw for p in self.root.glob('capture-archived-*.bin')))
            resumed = backend.Backend(self.root, self.reg)
            with self.assertRaises(Problem):
                takeover.require_no_handoff(resumed)
            review = center.inspect_capture(resumed)
            self.assertTrue(review.pending and review.can_repair)
            center.archive_handoff(resumed, review, confirmed=True)
            takeover.require_no_handoff(resumed)

    def test_inaccessible_or_replaced_record_cannot_be_archived(self):
        path = center._record(self.b)
        path.write_bytes(b'damaged')
        first = center.inspect_capture(self.b)
        path.write_bytes(b'replaced')
        with self.assertRaises(Problem):
            center.archive_handoff(self.b, first, confirmed=True)
        with patch.object(center, 'checked_bytes', side_effect=PermissionError):
            state = center.inspect_capture(self.b)
            self.assertFalse(state.can_repair)
            with self.assertRaises(Problem):
                center.archive_handoff(self.b, state, confirmed=True)
        self.assertEqual(path.read_bytes(), b'replaced')


class SessionTests(Isolated):
    def test_delay_rechecks_token_even_when_bank_and_endpoint_are_unchanged(self):
        settings = monitor.Settings(secret='session')
        core = engine.Core(self.root, settings)
        core.nodes = ('A',)
        core.pools = NS(bank='nodes', revision='1', wire=lambda bank, name: (bank, name))
        with patch.dict(live.CONNECTIONS, {(settings.api, settings.secret): core}):
            api = engine.LocalController(settings)
            with patch.object(monitor.Controller, 'request',
                              side_effect=lambda *args: setattr(core, '_session_token', object())) as send:
                with self.assertRaises(monitor.ProbeScopeChanged):
                    api.request('GET', '/proxies/A/delay')
                send.assert_called_once()

    def test_cooled_shared_probe_can_use_current_health_or_custom_target(self):
        for cached in (True, False):
            fixture = lab.ColdStartHealth()
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            custom = 'https://independent.invalid/check'
            options = replace(fixture.settings, route_cooldowns={'claude': time.time()+600},
                              url='https://api.anthropic.com/check',
                              group_policies={engine.GROUPS[0]: {'probe_url': custom}})
            if cached:
                fixture.core.health_delays = {'B': 12}
            with patch.object(backend, 'measure', return_value={'B': 12}) as probe:
                fixture.backend.connect(options)
                if cached:
                    probe.assert_not_called()
                else:
                    probe.assert_called_once_with(fixture.core, 'single_check', custom, names=('B',))


    def test_cancel_during_dispatch_returns_without_waiting_for_blocked_io(self):
        core = engine.Core(self.root, monitor.Settings(secret='isolated'))
        core.nodes = tuple('node'+str(i) for i in range(engine.HEALTH_PARALLEL*3))
        core.owned = lambda: True
        core.pools = NS(bank='nodes', revision='one', layouts={'reserve': {}},
                        wire=lambda bank, n: (bank, n))
        core.health_summary = previous = object()
        started, unblock, cancel = Event(), Event(), Event()
        sent, failures = [], []

        def request(*args, **kwargs):
            sent.append(args)
            started.set()
            unblock.wait(5)
            return NS(status_code=200, json=lambda: {'delay': 15})

        def check():
            if cancel.is_set():
                raise Problem('已取消', code='cancelled')

        def run():
            try:
                with live.selection_scope(check):
                    core.delay_map('https://probe.invalid/', bank='reserve', names=core.nodes)
            except Exception as exc:
                failures.append(exc)

        core.api = NS(request=request)
        thread = Thread(target=run)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            cancel.set()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertIn('无法撤回', str(failures[0]))
            self.assertLessEqual(len(sent), engine.HEALTH_PARALLEL)
            self.assertIs(core.health_summary, previous)
        finally:
            unblock.set()
            thread.join(2)

    def test_expired_controller_never_falls_back_and_inspection_is_private(self):
        settings = monitor.Settings(api='http://127.0.0.1:18080', secret='private')
        key = settings.api, settings.secret
        core = engine.Core(self.root, settings)
        with patch.dict(live.CONNECTIONS, {key: core}), patch.object(monitor.Controller, 'request') as wire:
            old = engine.LocalController(settings)
            live.CONNECTIONS[key] = engine.Core(self.root, settings)
            for method, args in ((old.request, ('GET', '/configs')), (old.proxies, ()),
                                 (old.raw_rules, ()), (old.rule_providers, ()),
                                 (old.refresh_rule_provider, ('app',)), (old.group_delay, ('g',))):
                with self.assertRaises(monitor.ProbeScopeChanged):
                    method(*args)
            with self.assertRaises(Problem):
                old.switch('node')
            wire.assert_not_called()
            inspector = core.api = engine.LocalController(settings, inspection=core)
            inspector.request('GET', '/configs')
            core._session_token = object()
            with self.assertRaises(monitor.ProbeScopeChanged):
                inspector.request('GET', '/configs')
            wire.assert_called_once()

    def test_explicit_alternative_can_avoid_cooled_target(self):
        from .startup_review import ALTERNATIVES
        fixture = lab.ColdStartHealth()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        options = replace(fixture.settings, route_cooldowns={'claude': time.time()+600},
                          url='https://api.anthropic.com/check')
        name, url = next((n, u) for n, u in ALTERNATIVES.items() if not backend._cooling_probe(options, u))
        with patch.object(backend, 'startup_delays', return_value=({'B': 8}, '')) as measure:
            fixture.backend.connect(options, alternate=name)
        self.assertEqual(measure.call_args.args[1], url)

    def test_cold_start_checks_only_actual_cooled_target(self):
        fixture = lab.ColdStartHealth()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        options = replace(fixture.settings, route_cooldowns={'claude': time.time()+600},
                          url='https://API.Anthropic.Com.:443/check')
        self.assertTrue(backend._cooling_probe(options, options.url))
        self.assertFalse(backend._cooling_probe(options, 'https://unrelated.invalid/'))
        with self.assertRaisesRegex(Problem, '测速网址'):
            fixture.backend.connect(options, individual=True)
        fixture.api.request.assert_not_called()
        fixture.backend.connect(options, dedicated=False)
        fixture.api.request.assert_not_called()
