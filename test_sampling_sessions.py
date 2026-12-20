"""Read-side session tests. No GUI, sockets, proxy leases or user directories."""
import queue
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import app_routes_ui as editor
import catalog_probe as catalog
import monitor
import traffic_panel as panel
import traffic_watch as watch
from app_rules import AppRuleError


class SamplingSessions(unittest.TestCase):
    def setUp(self):
        self.s = monitor.Settings(group='G', secret='fixture', url='http://one.invalid/')
        for p in (patch.dict(monitor._provider_wait, {}, clear=True),
                  patch('monitor.time.monotonic', return_value=100.)):
            self.clock = p.start()
            self.addCleanup(p.stop)

    def test_traffic_limit_survives_stop_and_blocks_watch(self):
        api = NS(connection_totals=Mock(side_effect=monitor.ControllerHTTPError(429, 307)))
        source = Mock()
        source.controller.return_value = api
        panel._read(self.s, queue.SimpleQueue(), threading.Event(), source)
        surface = NS(traffic_mode='rates', traffic=None, winfo_viewable=lambda: True, _schedule_paint=Mock())
        app = NS(s=self.s, views=NS(values={'traffic': 'rates'}), home=NS(surface=surface),
                 active_page=5, data={'A': {}}, connection_stale=False, config_read_failed=False,
                 runtime_busy=False, independent=False, generation=1)
        meter = panel.Meter()
        with patch.object(panel.threading, 'Thread') as launch:
            meter.poll(app)
            self.assertIn('307', surface.traffic.note)
            meter.stop(app)
            self.clock.return_value = 406
            meter.poll(app)
            launch.assert_not_called()
            events = queue.SimpleQueue()
            with patch.object(watch, 'read_app_connections') as read:
                watch.sample_loop(events, threading.Event(), threading.Lock(), self.s,
                                  None, 'Example.exe', None, 0, 436, source)
                read.assert_not_called()
            self.assertIn('限流', events.get_nowait()[3])
            self.assertEqual(watch.traffic_wait(replace(self.s, secret='other')), 0)
            self.clock.return_value = 407
            meter.poll(app)
            launch.assert_called_once()

    def test_editor_checks_uninstalled_profile_and_retry(self):
        source = Mock()
        source.route.return_value = (object(), object())
        state = NS(installed=False, controller=editor._signature(self.s.api, 'different'))
        with (patch.object(editor, 'read_state', return_value=state),
              patch.object(editor, 'inspect_live', side_effect=monitor.ControllerHTTPError(429, 45)) as inspect):
            self.assertIsNone(editor._read(self.s, source)[0])
            inspect.assert_not_called()
            state.installed = True
            self.assertIn('45', editor._read(self.s, source)[1])
            self.clock.return_value = 144
            self.assertIn('限流', editor._read(self.s, source)[1])
            inspect.assert_called_once()
            self.clock.return_value = 145
            inspect.side_effect = None
            self.assertEqual(editor._read(self.s, source), (state, ''))

    def test_editor_reload_retires_old_read(self):
        pane = object.__new__(editor.AppRoutesPane)
        pane.app = NS(_probe_epoch=2)
        pane.ticket, pane._read_epoch = 7, 1
        pane.loading, pane.writing = True, False
        pane.reload, pane._rows = Mock(), Mock()
        pane.accept(7, self.s, Mock(), '', (), '')
        pane.reload.assert_called_once_with()
        pane._rows.assert_not_called()

    def inventory(self):
        app = NS(s=self.s, data={'A': {'id': 'a'}}, values={}, quality_signature='sig',
                 generation=1, connection_stale=False, config_read_failed=False, busy=False,
                 closing=False, active_page=7, group_retry_until={}, monitor_retry_at=0,
                 diagnostic_waiting=False, runtime_loading=False, _restore_blocked=lambda: False)
        pane = NS(app=app, index=7, local=False, dirty=False, tell=Mock(), refresh=Mock(),
                  measure_btn=Mock(), measure_caption=lambda: '测速')
        return app, pane, catalog.CatalogProbe(pane)

    def test_snapshot_wait_and_indexing_never_start_probe(self):
        app, pane, probe = self.inventory()
        monitor.controller_backoff(self.s, 'snapshot', 3)
        with patch.object(catalog.threading, 'Thread') as launch:
            probe.press()
            self.assertIn('3 秒', pane.tell.call_args.args[0])
            pane.refresh.assert_not_called()
            self.clock.return_value = 103
            pane.local = True
            app._live = Mock(side_effect=[True, False])
            probe.press()
            self.assertIn('目录', pane.tell.call_args.args[0])
            launch.assert_not_called()
            self.assertFalse(app.busy)

    def test_group_focus_and_target_url_are_distinct(self):
        app, pane, probe = self.inventory()
        job = probe.job = catalog.Job(1, 'sig', 'G', 'google', frozenset({'A'}), threading.Event(),
                                     probe.context_of(app), (('A', 'a'),))
        app.s = replace(self.s, group='H')
        probe.finish(job, 'finished', {'A': NS(status='success', delay=34)})
        self.assertIn('「G」', pane.refresh.call_args.kwargs['message'])
        self.assertEqual(probe.labels(app)['A'], (34, 'G', 'success'))
        app.s = replace(self.s, url='http://two.invalid/')
        self.assertEqual(probe.labels(app), {})

    def test_catalog_rejects_unverified_core_and_preserves_done(self):
        source = Mock()
        source.controller.side_effect = AppRuleError('stale')
        job = catalog.Job(4, 'sig', 'G', 'google', frozenset({'A'}), threading.Event(), source=source)
        events = queue.SimpleQueue()
        with patch.object(catalog, 'probe_shard') as probe:
            catalog.worker(events, job, self.s, {}, threading.Event())
            probe.assert_not_called()
        self.assertEqual(events.get_nowait()[2], 'unverified')
        self.assertEqual(events.get_nowait(), ('done', 4))

    def test_provider_http_limit_keeps_retry_and_done(self):
        job = catalog.Job(5, 'sig', 'G', 'google', frozenset({'A'}), threading.Event())
        events = queue.SimpleQueue()
        with patch.object(catalog, 'probe_shard', side_effect=monitor.ControllerHTTPError(429, 307)):
            catalog.worker(events, job, self.s, {}, threading.Event())
        self.assertEqual(events.get_nowait()[2:], ('throttled', 307))
        self.assertEqual(events.get_nowait(), ('done', 5))
