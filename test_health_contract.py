"""Isolated contracts, no Tk root, real controller, registry or proxy lease."""
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import requests
import flclash_setup as setup
import main
import monitor
from standalone.desktop import Desktop
from standalone.engine import Core, Problem


def reply(status, body=None):
    return NS(status_code=status, headers={'Retry-After': '307'}, json=lambda: body)


class HealthContract(unittest.TestCase):
    def setUp(self):
        scope = patch.dict(monitor._provider_wait, {}, clear=True)
        scope.start()
        self.addCleanup(scope.stop)
        self.s = monitor.Settings(secret='fixture', route_bindings={'google': 'G'})

    def core(self):
        core = object.__new__(Core)
        core.settings = self.s
        core.nodes = ['A', 'B']
        core.owned = Mock(return_value=True)
        core.pools = NS(bank='nodes', layouts={'nodes': True}, wire=lambda bank, n: (bank, n))
        core.api = Mock()
        return core

    def test_incomplete_health_never_returns_partial_map(self):
        core = self.core()
        for bad in (401, 403, 500, {}, {'delay': True}, requests.Timeout()):
            def request(method, path, **kwargs):
                if '/B/' in path:
                    return reply(200, {'delay': 35})
                if isinstance(bad, Exception):
                    raise bad
                return reply(bad) if isinstance(bad, int) else reply(200, bad)
            core.api.request.side_effect = request
            with self.subTest(bad=bad), self.assertRaises(Problem):
                core.delay_map(self.s.url)
        core.api.request.side_effect = lambda m, p, **kw: reply(504) if '/A/' in p else reply(200, {'delay': 35})
        self.assertEqual(core.delay_map(self.s.url), {'B': 35})

    def test_health_limit_stops_refill(self):
        core = self.core()
        core.nodes = list(map(str, range(48)))
        core.api.request.return_value = reply(429)
        with self.assertRaises(Problem) as error:
            core.delay_map(self.s.url)
        self.assertEqual(error.exception.status, 429)
        self.assertLessEqual(core.api.request.call_count, 12)
        core.api.request.reset_mock()
        with self.assertRaises(Problem):
            core.delay_map(self.s.url)
        core.api.request.assert_not_called()

    def test_loss_while_busy_defers_one_stop(self):
        app = object.__new__(Desktop)
        core = Mock()
        core.alive.return_value = core.owned.return_value = False
        app.backend = NS(core=core, disconnect=Mock())
        app.local_task, app.local_kind = 'import', 'add'
        app.connection_loss, app.next_check, app.active_page = '', 0, 2
        app._recovery_exhausted = False
        app._work, app.invalidate, app._offline_controls, app.status = Mock(), Mock(), Mock(), Mock()
        app._schedule_background()
        app._schedule_background()
        self.assertTrue(app.connection_loss)
        app.invalidate.assert_called_once()
        app._work.assert_not_called()
        app.local_task = app.local_kind = ''
        app._schedule_background()
        app._work.assert_called_once_with('stop', '正在还原代理', app.backend.disconnect, auto_recovery=False)
        app.backend.disconnect.assert_not_called()

    def test_only_verified_profile_receives_picks(self):
        data = {'G': {'type': 'Selector', 'now': 'A', 'all': ['A']}, 'A': {'type': 'Trojan'}}
        app = object.__new__(main.App)
        app.s, app.data = self.s, data
        app._selection_memory_ready = True
        app._remembered_selection_signature = None
        app.config_read_failed = app.connection_stale = False
        self.assertFalse(app._remember_node_choices(data))
        config = {'currentProfileId': 1}
        prefs = ({}, config, {'secret': self.s.secret, 'external-controller': '127.0.0.1:9090'})
        with TemporaryDirectory() as d, patch.object(setup, 'read_preferences', return_value=prefs):
            root = Path(d)
            (root / 'profiles').mkdir()
            for i in (1, 2):
                (root / 'profiles' / f'{i}.yaml').write_bytes(b'fixture')
            with closing(sqlite3.connect(root / 'database.sqlite', isolation_level=None)) as db:
                db.execute('PRAGMA user_version=23')
                db.execute('CREATE TABLE profiles(id INTEGER PRIMARY KEY,type,extend_type,script_id,selected_map)')
                db.executemany("INSERT INTO profiles VALUES (?,'url','standard',NULL,'{}')", [(1,), (2,)])
                origin = setup.selection_origin(self.s, root)
                self.assertIsNotNone(origin)
                app.data = main._SelectionSnapshot(data, origin)
                for other in (replace(self.s, secret='other'), replace(self.s, api='http://127.0.0.1:9900')):
                    app.s = other
                    self.assertFalse(app._remember_node_choices(app.data))
                app.s = self.s
                config['currentProfileId'] = 2
                self.assertFalse(app._remember_node_choices(app.data))
                self.assertEqual(db.execute("SELECT count(*) FROM profiles WHERE selected_map='{}'").fetchone()[0], 2)
                for i in (1, 2):
                    config['currentProfileId'] = i
                    app.data = main._SelectionSnapshot(data, setup.selection_origin(self.s, root))
                    self.assertTrue(app._remember_node_choices(app.data))
                rows = db.execute('SELECT selected_map FROM profiles')
                self.assertEqual([json.loads(r[0]) for r in rows], [{'G': 'A'}, {'G': 'A'}])

    def test_manual_429_blocks_new_readers_but_not_another_controller(self):
        api = monitor.Controller(self.s)
        api.local.session = Mock()
        api.local.session.request.return_value = reply(429)
        with patch('monitor.time.monotonic', return_value=100.) as clock:
            data, ok = monitor.confirm_manual_selection(api, 'G', 'A', {}, retry_wait=lambda _: None)
            self.assertEqual((data, ok), ({}, False))
            api.local.session.request.assert_called_once()
            reader = monitor.Controller(replace(self.s))
            reader.request = Mock(return_value=reply(200, {'proxies': {}}))
            for elapsed in (0.8, 15, 306):
                clock.return_value = 100 + elapsed
                with self.assertRaises(monitor.ProbeUnavailable):
                    reader.proxies()
            reader.request.assert_not_called()
            other = monitor.Controller(replace(self.s, secret='other'))
            other.request = Mock(return_value=reply(200, {'proxies': {}}))
            self.assertEqual(other.proxies(), {})
            clock.return_value = 407
            self.assertEqual(reader.proxies(), {})
            reader.request.assert_called_once()
