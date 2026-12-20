"""Provider routing without Tk windows, real sockets, proxy changes or user files."""
import queue
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import app_routes_ui as editor
import flclash_setup
import traffic_panel as panel
import traffic_watch as watch
from app_rules import AppRuleError
from monitor import Settings
from standalone import desktop
from standalone.backend import Backend


class ProviderRouting(unittest.TestCase):
    def setUp(self):
        self.s = Settings(secret='fixture')
        b = self.backend = object.__new__(Backend)
        b.engine_root = Path('fixture')
        b.core = c = Mock()
        c.settings = self.s
        c.live = NS(root=b.engine_root, failed=False)
        c.pools = NS(revision='A')
        c.owned.return_value = True
        self.api = c.api
        self.api.owner = c
        self.api.local = NS()
        self.api.connection_totals.return_value = (90, 30, 1)
        self.surface = NS(winfo_viewable=lambda: True, traffic_mode='rates',
                          traffic=None, _schedule_paint=Mock())
        self.app = NS(independent=True, backend=b, s=self.s, generation=1, active_page=5,
                      home=NS(surface=self.surface), views=NS(values={'traffic': 'rates'}),
                      data={'N': {}}, config_read_failed=False, connection_stale=False,
                      runtime_busy=False, _live=lambda: True)
        self.source = watch.ControllerSource.capture(self.app)
        local = patch.object(flclash_setup, 'local_backend', b)
        local.start()
        self.addCleanup(local.stop)
        external = patch.object(watch, '_ClassicController')
        self.external = external.start()
        self.addCleanup(external.stop)

    def test_run_keeps_module_bindings_and_classic_factory(self):
        classic = watch.ControllerSource.capture(NS(independent=False))
        before = editor.Controller, watch.Controller
        def run(*, factory, event_name):
            factory(Mock())
            self.assertEqual(before, (editor.Controller, watch.Controller))
            self.assertIs(editor.Controller(self.s), self.api)
            self.assertIs(watch.Controller(self.s), self.api)
            self.assertIs(classic.controller(self.s), self.external.return_value)
        with (patch.object(desktop, 'Backend', return_value=self.backend),
              patch.object(desktop, 'Desktop'), patch.object(self.backend, 'disconnect'),
              patch.object(desktop.main, 'CONFIG'), patch.object(desktop.main, 'CONFIG_DIR'),
              patch.object(desktop.main, 'run_single', run)):
            desktop.run(Path('fixture'))
        self.external.assert_called_once_with(self.s)

    def test_stale_route_source_never_discovers_another_root(self):
        with (patch.object(flclash_setup, 'local_backend', None),
              patch.object(editor, 'find_root') as find, patch.object(editor, 'read_state') as read):
            state, issue = editor._read(self.s, self.source)
            self.assertIsNone(state)
            self.assertTrue(issue)
            find.assert_not_called()
            read.assert_not_called()
        self.backend.core = Mock()
        with self.assertRaises(AppRuleError):
            self.source.controller(self.s)
        self.external.assert_not_called()

    def test_home_rejects_uncertain_owner_and_stopped_job(self):
        meter = panel.Meter()
        with patch.object(panel.threading, 'Thread') as thread:
            meter.poll(self.app)
            job = thread.call_args.kwargs
            self.backend.core.owned.return_value = False
            job['target'](*job['args'])
            meter.poll(self.app)
            self.assertIsNone(self.surface.traffic.totals)
            self.assertIn('未返回有效统计', self.surface.traffic.note)
            meter.stop(self.app)
            self.backend.core.owned.return_value = True
            job['target'](*job['args'])
        self.backend.core.owned.assert_called_once()
        self.api.connection_totals.assert_not_called()
        self.external.assert_not_called()

    def test_owner_lost_during_read_cannot_publish_totals(self):
        self.backend.core.owned.side_effect = [True, False]
        out = queue.SimpleQueue()
        panel._read(self.s, out, threading.Event(), self.source)
        self.api.connection_totals.assert_called_once()
        self.assertIsNone(out.get_nowait()[2])
        self.external.assert_not_called()

    def test_home_ignores_late_totals_on_same_port(self):
        meter = panel.Meter()
        with patch.object(panel.threading, 'Thread') as thread:
            meter.poll(self.app)
            job = thread.call_args.kwargs
            job['target'](*job['args'])
            self.backend.core.pools.revision = 'B'
            meter.poll(self.app)
            self.assertIsNone(self.surface.traffic.totals)
            self.assertTrue(meter.out.empty())
        self.api.connection_totals.assert_called_once()
        self.external.assert_not_called()

    def test_watch_rechecks_owner_before_next_sample(self):
        self.backend.core.owned.side_effect = [True, False]
        token = Mock()
        token.is_set.return_value = False
        token.wait.side_effect = [False, True]
        events = queue.SimpleQueue()
        with (patch.object(watch, 'read_app_connections', return_value=[]) as read,
              patch.object(watch, 'summarize', return_value='first'),
              patch.object(flclash_setup, 'find_root') as find):
            watch.sample_loop(events, token, threading.Lock(), self.s, Mock(), 'Example.exe',
                              None, time.time(), time.monotonic() + 30, self.source)
        self.assertEqual(events.get_nowait()[2], 'first')
        self.assertTrue(events.get_nowait()[3])
        read.assert_called_once()
        self.assertIs(read.call_args.args[1], self.api)
        find.assert_not_called()
        self.external.assert_not_called()

    def test_editor_drops_old_revision_before_paint(self):
        pane = object.__new__(editor.AppRoutesPane)
        pane.app, pane.ticket, pane.source = self.app, 7, self.source
        pane.writing = False
        pane.forget_connections, pane._clear, pane._rows = Mock(), Mock(), Mock()
        pane._lock, pane.reload = Mock(), Mock()
        self.backend.core.pools.revision = 'B'
        pane.accept(7, self.s, Mock(), '', (), 'old')
        self.assertIsNone(pane.state)
        pane.reload.assert_called_once_with(reset=True)
