"""Wave 4. Offline fault injection, real Windows storage and loopback-only Mihomo.

No WinINet writes, external subscription traffic or real network takeover.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import gc
import gzip
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import queue
import socket
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
import zipfile

import requests

import flclash_setup
import main
import monitor
from monitor import Settings
from standalone import (backend, desktop, engine, flcache, group_plan, live,
                        offline_check, pair_policy, policy_scope, poolset,
                        preflight, probe_copies, proxy, session_pairs,
                        source_groups, sources, takeover, windows_tun)
from standalone import test_independent as lab
from standalone import test_live as live_lab
from standalone import test_session_pairs as pair_lab
from standalone import test_source_groups as wg_lab
from standalone.backend import Backend
from standalone.engine import GROUPS
from standalone.sources import Problem, Sources


G = GROUPS[0]
SUB = 'https://sub.invalid/nodes'
CDN = 'https://cdn.invalid/payload'


def payload(*names, port=12000):
    return wg_lab.payload(*(dict(name=n, type='http', server='127.0.0.1', port=port) for n in names))


class CatalogCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reg = lab.Registry()
        self.b = Backend(self.root, self.reg)
        self.store = self.b.sources
        self.s = Settings()

    def save(self, label, *names, url=''):
        return self.store.save(label, url, payload(*(names or [label])), '', wg_lab.inspect, activate=False)

    def disk(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.store.folder.iterdir() if p.is_file()}

    def reopened(self):
        store = Sources(self.root)
        self.assertFalse(store.recovery_required)
        self.assertEqual(store.data, self.store.data)
        self.assertEqual(store.index.read_bytes(), store.backup.read_bytes())
        self.assertFalse(store.sync_marker.exists())
        return store


class CatalogTransactions(CatalogCase):
    def test_share_violation_retries_only_unchanged_destination(self):
        target = self.root/'reserve.yaml'
        move = os.replace
        for change in (False, True):
            with self.subTest(change=change):
                target.write_bytes(b'old')
                staged = []
                with target.open('rb') as reader:
                    def busy(src, dst):
                        staged.append(src)
                        try:
                            move(src, dst)
                        except PermissionError:
                            reader.close()
                            if change:
                                target.write_bytes(b'external-change')
                            raise

                    with patch.object(sources.os, 'replace', side_effect=busy):
                        if change:
                            with self.assertRaises(OSError):
                                sources.atomic(target, b'new')
                        else:
                            sources.atomic(target, b'new')
                self.assertEqual(target.read_bytes(), b'external-change' if change else b'new')
                self.assertEqual(len(staged), 1 if change else 2)
                self.assertEqual(len(set(staged)), 1)
                self.assertFalse(list(self.root.glob('.routewatch-*')))

    def test_no_readable_fallback_reopens_without_activation(self):
        a, b = self.save('A'), self.save('B')
        path = self.store.file(b)
        encrypted = path.read_bytes()
        path.write_bytes(b'incomplete')
        self.store.delete(a, settings=self.s)
        s = self.reopened()
        self.assertEqual(s.items, [b])
        self.assertEqual((s.active, s.selected, s.picks), (None, (), {}))
        path.write_bytes(encrypted)
        s.select(b, settings=self.s)
        self.assertEqual(Sources(self.root).active, b)
        s.delete(b)
        self.assertEqual(Sources(self.root).items, [])

    def test_broken_middle_fallback_is_skipped_across_restart(self):
        a, b, c = (self.save(n) for n in 'ABC')
        self.store.file(b).write_bytes(b'torn')
        self.store.delete(a, settings=self.s)
        self.assertEqual(self.reopened().active, c)

    def test_commit_rejects_unknown_or_boolean_active_without_touching_disk(self):
        self.save('A')
        before = self.disk()
        for invalid in (-10, True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(Problem):
                    self.store.commit(self.store.items, invalid)
                self.assertEqual(self.disk(), before)

    def test_empty_selection_does_not_accept_a_mix_or_invalid_id(self):
        row = dict(self.save('A'), id=1)
        for fields in ({}, dict(active=None, mix={'ids': [1]}), dict(active=True), dict(active=9)):
            with self.subTest(fields=fields):
                data = sources.seal(json.dumps(dict(items=[row], **fields)).encode())
                with self.assertRaises((Problem, KeyError)):
                    self.store._parse(data)

    def test_select_cannot_resurrect_concurrently_deleted_row(self):
        a, b = self.save('A'), self.save('B')
        with self.assertRaises(Problem):
            self.store.select(b, settings=self.s, check=lambda: self.store.delete(b))
        self.assertEqual(self.reopened().items, [a])
        self.assertFalse(self.store.file(b).exists())

    def test_refresh_cannot_overwrite_rename_at_publish(self):
        a = self.save('A')
        with self.assertRaises(Problem):
            self.store.save('', '', payload('A', 'B'), '', wg_lab.inspect, old=a,
                            check=lambda: self.store.rename(a, 'new'))
        self.assertEqual(self.reopened().active, dict(a, name='new'))
        self.assertEqual(list(self.store.folder.glob('*.source')), [self.store.file(a)])
        self.assertFalse(list(self.store.folder.glob('*.previous')))

    def test_delete_cannot_overwrite_an_edit_during_fallback_read(self):
        a, b, c = (self.save(n) for n in 'ABC')
        read = self.store.read

        def during_fallback(item):
            if item == b:
                self.store.rename(c, 'changed')
            return read(item)

        with patch.object(self.store, 'read', side_effect=during_fallback), self.assertRaises(Problem):
            self.store.delete(a, settings=self.s)
        self.assertEqual(self.reopened().items, [a, b, dict(c, name='changed')])
        self.assertTrue(self.store.file(a).exists())

    def test_mix_rejects_a_new_revision_before_commit(self):
        a, b = self.save('A'), self.save('B')
        self.b.selection_valid = lambda: bool(self.store.rename(b, 'new'))
        with self.assertRaises(Problem):
            self.b.mix_sources([a['id'], b['id']], {}, self.s)
        self.assertEqual(self.reopened().selected, (a['id'],))
        self.assertEqual(self.store.items[1]['name'], 'new')

    def test_identical_body_metadata_still_requires_authorization(self):
        a = self.save('A', url=SUB)
        before = self.disk()
        self.b.selection_valid = lambda: False
        with patch.object(backend, 'fetch', return_value=(payload('A'), 'total=100')):
            with self.assertRaises(Problem):
                self.b.add(old=a, settings=self.s)
        self.assertEqual(self.disk(), before)

    def test_two_editors_on_same_store_do_not_cross_publish(self):
        a, b = self.save('A'), self.save('B')
        ready, resume = threading.Event(), threading.Event()

        def wait_at_commit():
            ready.set()
            if not resume.wait(8):
                raise AssertionError('edit blocked past the barrier')

        with ThreadPoolExecutor(2) as workers:
            change = workers.submit(self.store.select, b, settings=self.s, check=wait_at_commit)
            try:
                self.assertTrue(ready.wait(5))
                workers.submit(self.store.delete, b).result(5)
            finally:
                resume.set()
            with self.assertRaises(Problem):
                change.result(5)
        self.assertEqual(self.reopened().items, [a])

    def test_atomic_replace_faults_before_and_after_primary(self):
        old = self.save('A')
        prior = self.disk()
        move = os.replace
        for stage in ('.source', '.previous', 'index.unsynced', 'index.bin', 'index.recovery.bin'):
            with self.subTest(stage=stage):
                failed = []

                def fail_once(src, dest):
                    if not failed and Path(dest).name.endswith(stage):
                        failed.append(Path(dest).name)
                        raise PermissionError('test file busy')
                    return move(src, dest)

                with patch.object(sources.os, 'replace', side_effect=fail_once):
                    def apply():
                        return self.store.save('', '', payload('A', 'B'), '', wg_lab.inspect, old=old)
                    if stage == 'index.recovery.bin':
                        fresh = apply()
                        self.assertTrue(self.store.backup_warning)
                        self.assertEqual(self.store.active, fresh)
                    else:
                        with self.assertRaises(PermissionError):
                            apply()
                        self.assertEqual(self.disk(), prior)
                self.assertEqual(len(failed), 1)
                self.assertFalse(list(self.store.folder.glob('.routewatch-*')))
                reopened = self.reopened()
                self.assertEqual(reopened.read(reopened.active)[1],
                                 payload('A', 'B') if stage == 'index.recovery.bin' else payload('A'))

    def test_wireguard_change_requires_same_review_for_direct_update(self):
        a = self.store.save('WG', SUB, wg_lab.payload(wg_lab.wg(1)), '', wg_lab.inspect)
        new = wg_lab.payload(dict(wg_lab.wg(1), mtu=1400))
        before = self.disk()
        args = ('', SUB, new, '', wg_lab.inspect, a)
        review = self.store.save(*args, preview=True)
        self.assertEqual(review.changed_wg, 1)
        with self.assertRaises(Problem):
            self.store.save(*args)
        self.assertEqual(self.disk(), before)
        self.store.save(*args, review=review)
        self.assertEqual(self.reopened().read(self.store.active)[1], new)

    def test_unverified_profile_prevents_folding_a_pure_copy(self):
        rows = [dict(id=i, blob=str(i), web=i != 2, names=[n]) for i, n in
                enumerate(('primary', 'copy', 'other'), 1)]
        rows[1]['provider_key'] = 'file'
        evidence = {row['blob']: source_groups.wg_nodes(
            wg_lab.payload(wg_lab.wg(1, row['names'][0])), row['names']) for row in rows[:2]}
        for partial in ({}, {'other': None}):
            with self.subTest(partial=partial):
                evidence['3'] = partial
                result = source_groups.group_sources(rows, evidence)
                self.assertFalse(result.owners or result.aliases or result.copies or result.probe_keys)
        evidence['3'] = source_groups.wg_nodes(payload('other'), ['other'])
        self.assertEqual(source_groups.group_sources(rows, evidence).owners, {2: 1})

    def test_cache_skips_unrelated_invalid_id_on_second_read(self):
        self._cache_with_bad_row('NULL, "missing"')

    def test_cache_invalid_utf8_is_local_to_one_row(self):
        self._cache_with_bad_row("3, CAST(X'80' AS TEXT)")

    def _cache_with_bad_row(self, fields):
        profiles = self.root/'profiles'
        profiles.mkdir()
        raw = payload('usable')
        (profiles/'7.yaml').write_bytes(raw)
        database = self.root/'database.sqlite'
        with closing(sqlite3.connect(database)) as db:
            db.execute('CREATE TABLE profiles (id, label)')
            db.execute('INSERT INTO profiles VALUES (' + fields + ')')
            db.execute("INSERT INTO profiles VALUES (7, 'ok')")
            db.commit()
        before = database.read_bytes()
        with patch.object(flclash_setup, 'find_client_root', return_value=self.root):
            choices = flcache.choices()
            self.assertEqual((len(choices), choices.skipped, choices[0].identity), (1, 1, 7))
            self.assertEqual(flcache.read(choices[0])[2], raw)
        self.assertEqual(database.read_bytes(), before)


class LabHandler(http.server.BaseHTTPRequestHandler):
    """An actual HTTP exchange. Only the logical subscription transport gets remapped."""
    def log_message(self, *_):
        pass

    def respond(self):
        size = int(self.headers.get('Content-Length', 0))
        request = self.command, self.path, self.rfile.read(size)
        self.server.calls.append(request)
        status, headers, body = self.server.reply(*request)
        if status is None:
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, str(value))
        if not {'Content-Length', 'Transfer-Encoding'}.intersection(headers):
            self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # Early response rejection can close a loopback transfer.

    do_GET = do_PUT = do_PATCH = respond


def server_for(case, reply):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), LabHandler)
    server.calls = []
    server.reply = reply
    thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
    thread.start()

    def finish():
        server.shutdown()
        thread.join(3)
        server.server_close()
        case.assertFalse(thread.is_alive())

    case.addCleanup(finish)
    return server


class Downloads(CatalogCase):
    def setUp(self):
        super().setUp()
        self.replies = queue.Queue()
        self.server = server_for(self, lambda *_: self.replies.get(timeout=3))
        server = self.server
        self.legacy_reader = False
        case = self

        class Loopback(requests.adapters.HTTPAdapter):
            def send(self, request, **kwargs):
                parsed = urlsplit(request.url)
                if parsed.scheme != 'https' or parsed.hostname not in ('sub.invalid', 'cdn.invalid'):
                    raise AssertionError('unplanned request')
                local = request.copy()
                local.url = f'http://127.0.0.1:{server.server_port}' + request.path_url
                response = super().send(local, **kwargs)
                if case.legacy_reader:
                    # Older urllib3 streams can terminate without enforcing Content-Length.
                    response.raw.enforce_content_length = False
                return response

        class Session(requests.Session):
            def __init__(self):
                super().__init__()
                self.mount('https://', Loopback())

        self.enterContext(patch.object(requests, 'Session', Session))
        self.a = self.save('A', url=SUB)

    def reply(self, code, body=b'', **headers):
        self.replies.put((code, headers, body))

    def test_redirect_chunked_preview_apply_and_rollback_use_one_download(self):
        body = payload('A', 'B')
        self.reply(302, Location='/next')
        self.reply(307, Location=CDN)
        self.reply(200, b'%x\r\n%s\r\n0\r\n\r\n' % (len(body), body),
                   **{'Transfer-Encoding': 'chunked', 'Subscription-Userinfo': 'total=123'})
        review = self.b.preview_update(self.a, self.s)
        updated = self.b.apply_update(self.a, review, self.s)
        self.assertEqual(self.reopened().read(updated), (SUB, body))
        self.assertEqual(updated['usage']['total'], 123)
        self.assertEqual(self.store.previous_version(updated), payload('A'))
        back = self.b.preview_update(updated, self.s, rollback=True)
        restored = self.b.apply_update(updated, back, self.s)
        self.assertEqual(self.reopened().read(restored), (SUB, payload('A')))
        self.assertEqual([p for _, p, _ in self.server.calls], ['/nodes', '/next', '/payload'])

    def test_default_transport_discards_broken_body_and_preserves_disk(self):
        body = payload('A', 'B')
        prior = self.disk()
        cases = [(None, {}, b''), (200, {'Content-Length': len(body)+1}, body),
                 (200, {'Transfer-Encoding': 'chunked'}, b'8\r\npartial'),
                 (200, {}, b'<html>unavailable</html>'), (200, {}, b''),
                 (206, {}, body), (302, {'Location': 'http://sub.invalid/b'}, b''),
                 (302, {'Location': 'https://127.0.0.1/b'}, b'')]
        with patch.object(backend, 'inspect', side_effect=AssertionError('parsed incomplete body')):
            for code, headers, data in cases:
                with self.subTest(code=code, keys=list(headers)):
                    self.reply(code, data, **headers)
                    with self.assertRaises(Problem) as error:
                        self.b.preview_update(self.a, self.s)
                    self.assertNotIn('sub.invalid', str(error.exception))
                    self.assertEqual(self.disk(), prior)
        self.assertEqual(len(self.server.calls), len(cases))
        self.assertEqual(self.reopened().active, self.a)

    def test_identity_length_is_checked_even_with_legacy_reader(self):
        self.legacy_reader = True
        body = payload('A', 'B')
        self.reply(200, body, **{'Content-Length': len(body)+20})
        prior = self.disk()
        with patch.object(backend, 'inspect', side_effect=wg_lab.inspect) as inspect:
            with self.assertRaises(Problem):
                self.b.preview_update(self.a, self.s)
            inspect.assert_not_called()
        self.assertEqual(self.disk(), prior)

    def test_gzip_and_boundary_size_are_valid_but_overflow_is_rejected(self):
        body = payload('A')
        self.reply(200, gzip.compress(body), **{'Content-Encoding': 'gzip'})
        self.assertEqual(sources.fetch(SUB)[0], body)
        self.reply(200, body.ljust(sources.LIMIT))
        self.assertEqual(len(sources.fetch(SUB)[0]), sources.LIMIT)
        self.reply(200, body.ljust(sources.LIMIT+1))
        with self.assertRaises(Problem):
            sources.fetch(SUB)

    def test_zero_retry_after_allows_the_next_request(self):
        self.reply(429, **{'Retry-After': '0'})
        self.reply(200, payload('A'))
        with self.assertRaises(Problem) as error:
            self.b.add(old=self.a)
        self.assertEqual(error.exception.retry_after, 0)
        self.b.add(old=self.a)
        self.assertEqual(len(self.server.calls), 2)

    def test_large_retry_after_preserves_status_and_caps_cooldown(self):
        self.reply(429, **{'Retry-After': '9'*4800})
        with self.assertRaises(Problem) as error:
            self.b.add(old=self.a)
        self.assertEqual((error.exception.status, error.exception.retry_after), (429, 3600))
        with self.assertRaises(Problem) as blocked:
            self.b.add(old=self.a)
        self.assertEqual(blocked.exception.code, 'cooldown')
        self.assertEqual(len(self.server.calls), 1)

    def test_positive_and_default_cooldowns_preserve_prior_index(self):
        before = self.disk()
        for code, value, delay in ((429, 'bad', 30), (503, '4', 4)):
            with self.subTest(code=code):
                self.b._fetch_cooldowns.clear()
                self.reply(code, **{'Retry-After': value})
                with self.assertRaises(Problem) as err:
                    self.b.add(old=self.a)
                self.assertEqual(err.exception.status, code)
                with self.assertRaises(Problem) as blocked:
                    self.b.add(old=self.a)
                self.assertEqual((blocked.exception.code, blocked.exception.retry_after), ('cooldown', delay))
                self.assertEqual(self.disk(), before)
        self.assertEqual(len(self.server.calls), 2)


class CaptureFaults(CatalogCase):
    def setUp(self):
        super().setUp()
        self.api = Mock()
        self.api.configs.return_value = {'tun': {'enable': False}}
        self.core = self.b.core = SimpleNamespace(port=17001, owned=lambda: True, api=self.api)
        self.lease = self.b.lease
        self.capture = takeover.Capture(self.b, self.core)
        self.external = self.enterContext(patch.object(windows_tun, 'other_tun', return_value=False))
        self.writes = self.enterContext(patch.object(self.reg, 'write', wraps=self.reg.write))

    def test_external_change_before_first_write_is_never_compensated(self):
        target = ['127.0.0.1:17001', 1]

        def guard_ready(_):
            self.reg.values['ProxyServer'] = target

        with self.assertRaises(Problem):
            self.lease.acquire(self.core.port, guard_ready)
        self.writes.assert_not_called()
        self.assertEqual(self.reg.read(), dict(self.reg.original, ProxyServer=target))
        self.assertFalse(self.lease.path.exists())

    def test_replaced_guard_record_cannot_be_removed_by_failed_acquire(self):
        def replaced(_):
            self.lease.path.write_bytes(b'new-generation')
            raise Problem('not ready')

        with self.assertRaises(Problem):
            self.lease.acquire(self.core.port, replaced)
        self.writes.assert_not_called()
        self.assertTrue(self.lease.path.exists())
        self.assertEqual(self.lease.path.read_bytes(), b'new-generation')

    def test_lost_first_write_receipt_still_restores_original(self):
        def lost_once(key, value):
            lab.Registry.write(self.reg, key, value)
            if self.writes.call_count == 1:
                raise OSError('reply lost')

        self.writes.side_effect = lost_once
        with self.assertRaises(OSError):
            self.lease.acquire(self.core.port)
        self.assertEqual(self.reg.read(), self.reg.original)
        self.assertFalse(self.lease.path.exists())

    def test_changed_tun_during_compensation_keeps_proxy_disabled(self):
        self.capture.proxy()
        self.reg.fail = 'ProxyServer'

        def change_owner(key, value):
            lab.Registry.write(self.reg, key, value)
            if key == 'ProxyOverride' and value:
                self.external.return_value = True

        self.writes.side_effect = change_owner
        with self.assertRaises(Problem), self.capture.enabling_tun():
            self.fail('TUN transition must not run')
        self.assertEqual(self.reg.values['ProxyEnable'], [0, 4])
        self.assertTrue(self.lease.path.exists())
        self.api.set_tun.assert_not_called()
        self.b.release_proxy()
        self.assertEqual(self.reg.read(), self.reg.original)

    def test_oversized_lease_is_rejected_before_guard_or_windows_writes(self):
        self.reg.values['ProxyOverride'] = ['例'*12000, 1]
        before = self.reg.read()
        ready = Mock()
        with self.assertRaises(Problem):
            self.lease.acquire(self.core.port, ready)
        self.writes.assert_not_called()
        ready.assert_not_called()
        self.assertFalse(self.lease.path.exists())
        self.assertEqual(self.reg.read(), before)

    def test_redirected_server_still_referencing_listener_blocks_repeated_shutdown(self):
        self.capture.proxy()
        self.writes.reset_mock()
        for server in ('http=localhost:17001;https=other.invalid:9000', '[::1]:17001', '127.0.0.1:17001'):
            self.reg.values['ProxyServer'] = [server, 1]
            for _ in range(2):
                with self.assertRaises(Problem):
                    self.b.release_before_shutdown()
        self.writes.assert_not_called()
        self.reg.values['ProxyServer'] = ['http=localhost:17002', 1]
        self.b.release_before_shutdown()
        self.writes.assert_not_called()

    def test_port_match_has_an_end_boundary(self):
        self.core.port = 1789
        self.capture.proxy()
        self.b._lease_tag = 'different'
        self.reg.values['ProxyServer'] = ['http=localhost:17890', 1]
        self.writes.reset_mock()
        self.b.release_before_shutdown()
        self.writes.assert_not_called()

    def test_wininet_both_notifications_must_succeed(self):
        for results in ((0, 1), (1, 0)):
            with self.subTest(results=results), patch.object(proxy.ctypes, 'WinDLL') as lib:
                notify = lib.return_value.InternetSetOptionW
                notify.side_effect = results
                with self.assertRaises(OSError):
                    proxy.WinInet().notify()
                self.assertEqual([c.args[1] for c in notify.call_args_list], [39, 37])

    def test_failed_notification_is_retried_without_proxy_reenable(self):
        self.capture.proxy()
        with patch.object(self.reg, 'notify', side_effect=[OSError('notify'), None]) as notify:
            with self.assertRaises(OSError):
                self.b.release_proxy()
            self.assertTrue(self.lease.path.exists())
            self.assertEqual(self.reg.read(), self.reg.original)
            self.writes.reset_mock()
            self.b.release_proxy()
            self.writes.assert_not_called()
            self.assertEqual(notify.call_count, 2)
            self.assertFalse(self.lease.path.exists())

    def test_ambiguous_tun_reply_fails_closed_with_operator_message(self):
        for body in (None, [], {'tun': 'pending'}, {'tun': {'enable': 0}}):
            self.api.configs.return_value = body
            with self.subTest(body=body), self.assertRaisesRegex(Problem, 'TUN'):
                self.capture.proxy()
        self.api.set_tun.assert_not_called()
        self.writes.assert_not_called()

    def test_invalid_process_snapshot_is_not_evidence_of_absence(self):
        with patch.object(flclash_setup, '_tasklist_pids') as read:
            for tasks in ({}, {'flclashcore.exe': set()}, {'flclash-core.exe': {0}}):
                read.return_value = tasks
                with self.subTest(tasks=tasks), patch.object(windows_tun, '_created') as created:
                    self.assertIsNone(windows_tun.inspect_flclash().tun)
                    created.assert_not_called()
            read.return_value = {'other.exe': {42}}
            self.assertIs(windows_tun.inspect_flclash().tun, False)

    def test_process_enumeration_has_a_bounded_wait(self):
        with patch.object(subprocess, 'check_output', return_value='"local.exe","42"') as tasklist:
            self.assertEqual(flclash_setup._tasklist_pids(), {'local.exe': {42}})
            self.assertGreater(tasklist.call_args.kwargs.get('timeout', 0), 0)


class ControllerTransport(CatalogCase):
    def setUp(self):
        super().setUp()
        self.interrupts = 0
        self.rate_limit = False
        self.after_delay = lambda: None
        self.tun_replies = iter((True, False))
        self.server = server_for(self, self.reply)
        self.s = replace(self.s, api=f'http://127.0.0.1:{self.server.server_port}', secret='loopback')
        core = self.core = engine.Core(self.root, self.s)
        core.alive = core.owned = lambda: True
        core.api = engine.LocalController(self.s)
        core.live = SimpleNamespace(raw=monitor.Controller(self.s), failed=False, lock=threading.RLock())
        core.pools = live.Pools(core, {'proxy-providers': {'nodes': {}},
                                      'proxy-groups': [dict(name=g) for g in GROUPS]})
        core.pools.layouts['nodes'] = {}
        core.pools.revision = 'first'
        core.nodes = ('active',)
        self.enterContext(patch.dict(live.CONNECTIONS, {(self.s.api, self.s.secret): core}))
        self.enterContext(patch.dict(monitor._provider_wait, {}, clear=True))

    def reply(self, method, path, body):
        if method == 'PUT' and path == '/providers/proxies/reserve':
            return 204, {}, b''
        if method == 'PATCH' and path == '/configs':
            return 204, {}, b''
        if path == '/configs':
            return 200, {}, json.dumps({'tun': {'enable': next(self.tun_replies)}}).encode()
        if path.startswith('/group/'):
            self.after_delay()
            return 200, {}, json.dumps({live.PREFIX['nodes']+'active': 8}).encode()
        if path == '/providers/proxies' and self.rate_limit:
            return 429, {'Retry-After': 30}, b'{}'
        if path == '/proxies':
            if self.interrupts:
                self.interrupts -= 1
                return None, {}, b''
            active, staged = live.PREFIX['nodes']+'active', live.PREFIX['reserve']+'next'
            data = {g: dict(type='Selector', now=active, all=[active, staged]) for g in GROUPS}
            data[live.HEALTH['reserve']] = dict(type='Selector', now=staged, all=[staged])
            return 200, {}, json.dumps({'proxies': data}).encode()
        return 404, {}, b'{}'

    def test_provider_put_once_even_if_first_get_drops(self):
        self.interrupts = 1
        self.assertEqual(self.core.pools.stage(payload('next'), 1), ('reserve', ('next',)))
        self.assertEqual([m for m, *_ in self.server.calls], ['PUT', 'GET', 'GET'])

    def test_repeated_eof_stops_without_replaying_put(self):
        self.interrupts = 4
        with self.assertRaises(Problem), self.core.pools.staged():
            self.core.pools.stage(payload('next'), 1)
        self.assertEqual([m for m, *_ in self.server.calls], ['PUT', 'GET', 'GET', 'GET'])
        self.assertEqual((self.root/'reserve.yaml').read_bytes(), live.EMPTY)
        self.assertEqual(self.core.pools.bank, 'nodes')

    def test_provider_rate_limit_suppresses_repeated_provider_get(self):
        self.rate_limit = True
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.core.api.proxies()
        self.assertEqual(sum(p == '/providers/proxies' for _, p, _ in self.server.calls), 1)

    def test_delayed_group_reply_cannot_cross_subscription_revision(self):
        self.assertEqual(self.core.api.group_delay(G), {'active': 8})
        self.after_delay = lambda: setattr(self.core.pools, 'revision', 'another')
        with self.assertRaises(monitor.ProbeScopeChanged):
            self.core.api.group_delay(G)

    def test_tun_stale_first_read_only_retries_the_read(self):
        self.assertFalse(self.core.api.set_tun(False)['tun']['enable'])
        self.assertEqual([m for m, *_ in self.server.calls], ['PATCH', 'GET', 'GET'])
        self.assertEqual(json.loads(self.server.calls[0][2]), {'tun': {'enable': False}})

    def test_cancel_before_first_health_request(self):
        from standalone.startup_health import StartGate
        gate = self.core.start_gate = StartGate()
        self.core.api.proxies = Mock(return_value={})
        self.core.api.request = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {'delay': 5}))
        gate.cancel()
        with self.assertRaises(Problem) as err:
            self.core.delay_map('http://check.invalid/status', names=('active',))
        self.assertEqual(err.exception.code, 'cancelled')
        self.core.api.request.assert_not_called()


class Lifecycle(CatalogCase):
    def test_real_core_reuse_does_not_inherit_previous_provider(self):
        core = engine.Core(self.root/'reuse')
        self.addCleanup(core.close)
        core.start(payload('one'), probe=True)
        self.assertEqual(core.nodes, ('one',))
        core.close()
        with self.assertRaises(Problem):
            core.start(b'proxies: []', probe=True)
        self.assertIsNone(core.child)
        self.assertFalse(core.nodes)

    def test_failed_start_retains_unconfirmed_child_only_for_cleanup(self):
        self.save('A')
        core = engine.Core(self.root/'engine', self.s)
        core.start = Mock(side_effect=Problem('readback failed'))
        process = core.child = Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired('lab', 4)
        job = core.job = Mock()
        with patch.object(backend, 'Core', return_value=core):
            with self.assertRaises(Problem):
                self.b.connect(self.s, dedicated=False)
        self.assertIsNone(self.b.core)
        job.assert_not_called()
        process.poll.return_value = 0
        self.b.disconnect()
        job.assert_called_once()
        self.assertIsNone(core.child)

    def test_instance_handle_remains_until_independent_teardown(self):
        for failure in (False, True):
            events = []
            kernel = Mock()
            kernel.CreateEventW.return_value = 123
            kernel.CloseHandle.side_effect = lambda _: events.append('release')
            root = Mock()
            root.mainloop.side_effect = lambda: events.append('loop')
            app = SimpleNamespace(restart_in_other_mode=False, independent=True, backend=self.b)

            def stop():
                events.append('close')
                if failure:
                    raise Problem('cleanup failed')

            with (self.subTest(failure=failure), patch.object(main.ctypes, 'WinDLL', return_value=kernel),
                  patch.object(main.ctypes, 'get_last_error', return_value=0),
                  patch.object(main.tk, 'Tk', return_value=root), patch.object(main, 'enable_dpi'),
                  patch.object(flclash_setup, 'local_backend', None),
                  patch.object(main, 'CONFIG'), patch.object(main, 'CONFIG_DIR'),
                  patch.object(desktop, 'Backend', return_value=self.b),
                  patch.object(desktop, 'Desktop', return_value=app),
                  patch.object(self.b, 'disconnect', side_effect=stop)):
                if failure:
                    with self.assertRaises(Problem):
                        desktop.run(self.root)
                else:
                    desktop.run(self.root)
                self.assertEqual(events, ['loop', 'close', 'release'])
                self.assertIsNone(flclash_setup.local_backend)

    def test_cold_start_rejects_different_indexed_members(self):
        a = self.save('A')
        self.store.commit([dict(a, names=['stale'])], a['id'])
        self.addCleanup(self.b.disconnect)
        with self.assertRaises(Problem):
            self.b.connect(self.s, dedicated=False)
        self.assertIsNone(self.b.core)
        self.assertEqual(self.reopened().picks, {})

    def test_cold_start_cannot_save_into_a_different_active_source(self):
        self.save('A')
        b = self.save('B')
        self.addCleanup(self.b.disconnect)
        original = engine.Core.start

        def interleave(core, *args, **kwargs):
            result = original(core, *args, **kwargs)
            self.store.select(b, settings=self.s)
            return result

        with patch.object(engine.Core, 'start', interleave), self.assertRaises(Problem):
            self.b.connect(self.s, dedicated=False)
        self.assertIsNone(self.b.core)
        self.assertEqual(self.reopened().picks, {})

    def test_unowned_core_after_final_read_is_not_published(self):
        self.save('A')
        self.addCleanup(self.b.disconnect)
        original = engine.Core.picks
        reads = []

        def lose(core):
            result = original(core)
            reads.append(result)
            if len(reads) == 2:
                snapshot = core.api.proxies()
                core.api.proxies = lambda: snapshot
                core.owned = lambda: False
            return result

        with patch.object(engine.Core, 'picks', lose), self.assertRaises(Problem):
            self.b.connect(self.s, dedicated=False)
        self.assertEqual(len(reads), 2)
        self.assertIsNone(self.b.core)
        self.assertFalse(self.reopened().picks)


class HotSwitch(unittest.TestCase):
    """Use the packaged Mihomo, two loopback echo proxies and a private test registry."""
    def setUp(self):
        live_lab.Switching.setUp(self)

    def test_profile_rejects_prior_session_secret_on_reused_api(self):
        self.assertTrue(self.b.profile(self.s).identity)
        self.assertFalse(self.b.profile(replace(self.s, secret='stale')).identity)

    def test_delete_during_stage_cannot_publish_dangling_active(self):
        stream = live_lab.Switching.stream(self)
        self.assertEqual(stream(), b'B')
        bank, picks = self.core.pools.bank, self.core.picks()
        original = self.core.delay_map

        def interleave(*args, **kwargs):
            delays = original(*args, **kwargs)
            self.b.sources.delete(self.bitem)
            return delays

        with patch.object(self.core, 'delay_map', interleave), self.assertRaises(Problem):
            self.b.use(self.bitem, self.s)
        self.assertEqual((self.core.pools.bank, self.core.picks()), (bank, picks))
        self.assertEqual(stream(), b'B')
        disk = Sources(self.home)
        self.assertFalse(disk.recovery_required)
        self.assertEqual([r['id'] for r in disk.items], [self.a['id']])
        self.assertEqual(disk.active['id'], self.a['id'])

    def test_hot_install_rejects_same_size_old_provider_before_sampling(self):
        pools = self.core.pools
        write = pools.write
        writes = []
        before = self.core.picks()

        def substitute(bank, content, *, refresh):
            writes.append(bank)
            return write(bank, content.replace(b'US-test', b'OLD-test'), refresh=refresh)

        with (patch.object(pools, 'write', substitute),
              patch.object(self.core, 'delay_map', wraps=self.core.delay_map) as probes):
            with self.assertRaises(Problem):
                self.b.use(self.bitem, self.s)
            probes.assert_not_called()
        self.assertEqual(writes, ['reserve'])
        self.assertEqual(self.core.picks(), before)
        self.assertFalse(self.core.live.failed)
        self.assertEqual(Sources(self.home).active['id'], self.a['id'])

    def test_transient_old_members_only_retry_reads(self):
        pools, raw = self.core.pools, self.core.live.raw
        write, read = pools.write, raw.raw_proxies
        writes, stale = [], []

        def stage(bank, content, *, refresh):
            write(bank, content, refresh=refresh)
            writes.append(bank)

        def old_once():
            data = read()
            if writes and not stale:
                stale.append(True)
                old = live.PREFIX['reserve']+'US-test'
                for group in (*GROUPS, live.HEALTH['reserve']):
                    data[group]['all'] = [live.PREFIX['reserve']+'stale' if n == old else n
                                          for n in data[group]['all']]
            return data

        with (patch.object(pools, 'write', stage), patch.object(raw, 'raw_proxies', old_once),
              patch.object(self.core, 'delay_map', wraps=self.core.delay_map) as probe):
            self.b.use(self.bitem, self.s)
        self.assertEqual(writes, ['reserve'])
        self.assertEqual(stale, [True])
        self.assertEqual(set(probe.call_args.kwargs['names']), set(self.bitem['names']))
        self.assertEqual(self.b.sources.active['id'], self.bitem['id'])

    def test_restart_switch_delete_storm_keeps_one_consistent_catalog(self):
        children = []
        for cycle in range(3):
            self.path.write_bytes(self.other)
            spare = self.b.add(f'Spare {cycle}', file=self.path, keep_selection=True)
            target = next(p for p in self.b.sources.items if p != self.b.sources.active and p != spare)
            children.append(self.b.core.child)
            barrier = threading.Barrier(3, timeout=8)
            settings = self.s

            def run(action):
                barrier.wait()
                try:
                    action()
                except Problem as exc:
                    return str(exc)

            with ThreadPoolExecutor(3) as pool:
                jobs = [pool.submit(run, action) for action in (
                    lambda: self.b.use(target, settings),
                    lambda: self.b.sources.delete(spare, settings=settings),
                    self.b.disconnect)]
                for job in jobs:
                    job.result(timeout=20)
            self.assertIsNone(self.b.core)
            self.assertIsNotNone(children[-1].poll())
            self.assertNotIn((settings.api, settings.secret), live.CONNECTIONS)
            disk = Sources(self.home)
            self.assertFalse(disk.recovery_required)
            self.assertEqual(disk.data, self.b.sources.data)
            self.assertIn(disk.active['id'], {p['id'] for p in disk.items})
            for row in disk.items:
                disk.read(row)
            self.assertFalse(list(self.home.rglob('.routewatch-*')))
            self.s, _ = self.b.connect(settings, dedicated=False)
            self.assertEqual(self.b.core.picks(), self.b.sources.picks)
            self.assertEqual(set(self.b.core.source_ids.values()), set(self.b.sources.selected))
        self.b.disconnect()
        self.assertFalse(self.b.lease.path.exists())
        self.assertEqual(self.reg.read(), self.reg.original)


class Routing(CatalogCase):
    def test_exit_mix_preserves_physical_identity_during_pause_or_cooldown(self):
        a, b = self.save('A', 'Tokyo'), self.save('B', 'Tokyo')
        self.store.remember({G: 'Tokyo'})
        self.b.mix_sources([a['id'], b['id']], {}, self.s)
        self.store.remember({G: 'Tokyo 〔2〕'})
        before = self.disk()
        for opt in (replace(self.s, paused=True), replace(self.s, route_cooldowns={'google': 4102444800})):
            with self.subTest(paused=opt.paused):
                with self.assertRaises(Problem):
                    self.b.use(self.store.items[0], opt)
                self.assertEqual(self.disk(), before)
        self.b.use(self.store.items[1], replace(self.s, paused=True))
        self.assertEqual(self.reopened().picks, {G: 'Tokyo'})
        self.assertEqual(self.store.selected, (b['id'],))

    def test_split_source_does_not_silently_lose_saved_choice(self):
        a, b = self.save('A', 'Tokyo'), self.save('B', 'Tokyo')
        self.store.remember({G: 'Tokyo'})
        policy = dict(source_priority=[a['id']], source_priority_folds=[[b['id'], a['id']]])
        settings = replace(self.s, group_policies={G: policy})
        self.assertTrue(policy_scope.selection_paused(settings, G, self.store.source_groups))
        prior = self.disk()
        with self.assertRaises(Problem):
            self.b.mix_sources([b['id']], {}, settings)
        self.assertEqual(self.disk(), prior)

    def test_empty_origin_proof_does_not_become_a_legacy_pin(self):
        self.save('A')
        for proof in ('', None):
            pin = dict(pinned_node='A', pinned_origin=proof)
            current = replace(self.s, group_policies={G: pin})
            for export in (False, True):
                with self.subTest(proof=proof, export=export):
                    result = policy_scope.tag_changes(current, {G: {'pinned_node': 'A'}},
                                                      self.store, export=export)
                    with self.assertRaises(Problem):
                        policy_scope.verify_pins(replace(current, group_policies=result), self.store)
            incoming = replace(self.s, group_policies={G: dict(pinned_node='A')})
            with self.subTest(restore=proof), self.assertRaises(ValueError):
                policy_scope.plan_restore(current, incoming, self.store)

    def test_offline_stamp_tracks_policy_state_not_seconds(self):
        self.save('A')
        app = SimpleNamespace(s=self.s, backend=self.b, config_read_failed=False,
                              inventory=SimpleNamespace(dirty=False))
        first = offline_check.stamp(app)
        for setting in (replace(self.s, paused=True),
                        replace(self.s, group_policies={G: {'source_priority': [42]}})):
            app.s = setting
            with self.subTest(s=setting.paused):
                self.assertNotEqual(first, offline_check.stamp(app))
        app.s = replace(self.s, route_cooldowns={'google': 150})
        with patch.object(monitor.time, 'time', side_effect=[100, 120, 160]):
            cooling = offline_check.stamp(app)
            self.assertEqual(cooling, offline_check.stamp(app))
            self.assertNotEqual(cooling, offline_check.stamp(app))

    def test_offline_scan_with_region_history_does_not_decrypt_payloads(self):
        self.save('A')
        self.save('B')
        store = self.b.sources = Sources(self.root)
        store.areas = SimpleNamespace(entries={'some': ('US', 1)}, get=lambda *_: None)
        with patch.object(store, 'read', side_effect=AssertionError('unexpected decrypt')):
            self.assertEqual(preflight.check(self.b, self.s), ())

    def test_offline_finish_never_reloads_cold_grouping_evidence(self):
        self.save('A')
        store = self.b.sources = Sources(self.root)
        view = offline_check.OfflineCheck.__new__(offline_check.OfflineCheck)
        view.app = SimpleNamespace(s=self.s, backend=self.b, config_read_failed=False,
                                   inventory=SimpleNamespace(dirty=False))
        view.token = offline_check.stamp(view.app)
        view.repeat, view.summary, view.meta, view.sections = Mock(), Mock(), Mock(), {}
        with patch.object(store, 'read', side_effect=AssertionError('unexpected decrypt')):
            view.finish((), '')

    def test_split_priority_uses_current_cached_groups_for_offline_advice(self):
        a, b = self.save('A', 'Tokyo'), self.save('B', 'Tokyo')
        policy = dict(source_priority=[a['id']], source_priority_folds=[[b['id'], a['id']]])
        settings = replace(self.s, group_policies={G: policy})
        self.assertEqual(self.store.source_groups.owners, {})
        issues = preflight.check(self.b, settings)
        self.assertTrue(any(i.group == G and i.level == 'error' and '来源' in i.detail for i in issues))
        row = next(r for r in group_plan.rows(settings, self.store) if r.group == G)
        self.assertIn('来源', row.note)

    def test_stale_or_dirty_unlock_does_not_release_a_new_pin(self):
        self.save('A', 'a', 'b')
        app = SimpleNamespace(s=replace(self.s, group_policies={G: dict(pinned_node='a')}),
                              inventory=SimpleNamespace(dirty=False), status=Mock(), backend=self.b,
                              local_task='', config_read_failed=False, active_page=0,
                              toggle_route_node_lock=Mock())
        view = group_plan.GroupPlan.__new__(group_plan.GroupPlan)
        view.app, view.editing, view.present, view.explain = app, 'google', Mock(), Mock()
        view.edit_stamp = view.stamp(G)
        app.s = replace(self.s, group_policies={G: dict(pinned_node='b')})
        view.unlock()
        app.toggle_route_node_lock.assert_not_called()
        view.edit_stamp = view.stamp(G)
        app.inventory.dirty = True
        view.unlock()
        app.toggle_route_node_lock.assert_not_called()
        app.inventory.dirty = False
        view.unlock()
        app.toggle_route_node_lock.assert_called_once_with('google')

    def test_single_and_mixed_probe_copies_share_an_exclusive_lock(self):
        signature = b'a'*32
        groups = source_groups.SourceGroups(signatures={(11, 'Tokyo'): signature, (22, 'copy'): signature})
        single = probe_copies.layout_token({'Tokyo': 11}, {}, 'Tokyo')
        mixed = probe_copies.layout_token({'copy 〔2〕': 22},
                                          {'copy 〔2〕': ('reserve-1', 'B:copy', '', 'copy')}, 'copy 〔2〕')
        self.assertIsNone(probe_copies.layout_token({'Tokyo': 11}, None, 'Tokyo'))
        self.assertIsNone(probe_copies.layout_token({'Tokyo': 11}, {'else': ()}, 'Tokyo'))
        with probe_copies.guard(groups, single):
            lock = probe_copies.guard(groups, mixed)
            self.assertTrue(lock.locked())
        self.assertFalse(lock.locked())


class StandbyCatalog(CatalogCase):
    @staticmethod
    def file(i):
        return flcache.FileSnapshot(42, f'local {i}', False, 1, bytes([i]), {}, False,
                                    f'{i:064x}', f'{i:032x}', root_key='a'*64)

    def setUp(self):
        super().setUp()
        for i, name in enumerate(('X', 'X-B'), 1):
            raw = pair_lab.payload(pair_lab.ssh(name))
            self.store.save(f'Local {i}', '', raw, '', wg_lab.inspect, snapshot=self.file(i), activate=False)
        self.parent = self.save('Parent', url=SUB)
        ids = [p['id'] for p in self.store.items[:2]]
        self.b.mix_sources(ids, {}, self.s)
        self.store.remember({G: 'X'})
        target, packets = poolset.prepare(self.store, self.store.mix)
        self.physical = policy_scope.target_sources(self.store, target, packets)
        self.pairs = session_pairs.discover(target, packets, self.physical, self.store.items)
        self.bound = replace(self.s, group_policies={G: {'ssh_pair': self.pairs['X'].tag}})
        pair_policy.verify_picks(self.bound, self.pairs, self.store.picks)

    def panel(self):
        import all_nodes
        app = SimpleNamespace(local_task='', backend=self.b, s=self.bound, closing=False,
                              downloading_update=False, _reset_subscriptions=Mock(), _local_view=Mock(),
                              _work=lambda kind, title, act: act(), _selection_authorized=lambda: True)
        panel = all_nodes.AllNodes.__new__(all_nodes.AllNodes)
        panel.app, panel.local, panel.dirty, panel.tell, panel.refresh = app, True, False, Mock(), Mock()
        return panel

    def test_group_menu_cannot_break_bound_cross_file_pair(self):
        panel = self.panel()
        panel.group_btn = Mock()
        panel.group_btn.winfo_rooty.return_value = panel.group_btn.winfo_height.return_value = 0
        menus = [Mock(), Mock(), Mock()]
        prior = self.disk()
        with patch('all_nodes.tk.Menu', side_effect=menus):
            panel.group_menu()
            commands = menus[-1].add_command.call_args_list
            self.assertEqual(len(commands), 1)
            commands[0].kwargs['command']()
        self.assertEqual(self.disk(), prior)
        panel.tell.assert_called()

    def test_fill_missing_will_not_add_a_third_ambiguous_member(self):
        option = self.file(3)
        data = pair_lab.payload(pair_lab.ssh('X-A'))
        prior = self.disk()
        with (patch.object(flcache, 'repair_choices', return_value=[option]),
              patch.object(flcache, 'read', return_value=(option, '', data)),
              patch.object(engine, 'inspect', side_effect=wg_lab.inspect)):
            self.panel().repair_sources(expected=flcache.batch_key([option]))
        self.assertEqual(self.disk(), prior)
        self.assertEqual(len(self.store.items), 3)

    def test_stale_live_pair_is_no_longer_offered_after_regrouping(self):
        from standalone import pair_tools
        core = engine.Core(self.root, self.s)
        core.source_store = self.store
        core.source_ids = self.physical
        core.session_pairs = self.pairs
        core.pools = SimpleNamespace(revision='r', bank='nodes',
                                     layouts={'nodes': {'X': ('nodes', 'X', '', 'X'),
                                                        'X-B 〔2〕': ('nodes-1', 'X-B', '', 'X-B')}})
        self.b.core = core
        app = SimpleNamespace(s=self.s, backend=self.b, independent=True, _live=lambda: False,
                              data={G: dict(now='X')})
        self.assertIsNotNone(pair_tools.view(app, G))
        self.store.group_provider(self.store.items[1], self.parent)
        self.assertIsNone(pair_tools.view(app, G))

    def test_incompatible_route_swap_cannot_silently_strand_a_local_pair(self):
        routes = dict(self.s.route_bindings, google=self.s.route_bindings['claude'], claude=G)
        other = replace(self.bound, route_bindings=routes)
        self.assertTrue(policy_scope.compatible(other))
        self.assertFalse(pair_policy.allowed(other, G))
        with self.assertRaises(ValueError):
            policy_scope.plan_restore(self.bound, other, self.store)

    def test_desktop_rebind_checks_local_pair_before_saving(self):
        app = self.restore_app()
        app.changing_live, app.ready = False, False
        routes = dict(self.s.route_bindings, google=self.s.route_bindings['claude'], claude=G)
        with patch.object(main.App, 'save', return_value=True) as write:
            self.assertFalse(app.save(route_bindings=routes))
            write.assert_not_called()

    def restore_app(self):
        app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.s, app.root = self.b, backend.detached(self.bound), Mock()
        app.local_task, app.display, app._activate_preferences = '', Mock(), Mock(return_value=True)
        app._restore_blocked = lambda: False
        return app

    def confirm(self, change):
        app = self.restore_app()
        cfg = self.root/'monitor.json'
        cfg.with_suffix('.backup.json').write_text('{"interval":90}', encoding='utf-8')

        def yes(*args, **kwargs):
            self.assertIn('同机备用', args[1])
            change()
            return True

        with (patch.object(main, 'CONFIG', cfg), patch.object(main.messagebox, 'askyesno', side_effect=yes),
              patch.object(main, 'install_backup', return_value=(cfg, 'ok')) as save):
            app.restore_config(automatic=True)
        return save

    def test_unchanged_warning_does_not_block_reviewed_backup(self):
        write = self.confirm(lambda: None)
        write.assert_called_once()
        self.assertEqual(pair_policy.bindings(write.call_args.args[2]), pair_policy.bindings(self.bound))

    def test_catalog_change_during_backup_dialog_still_rejects(self):
        self.confirm(lambda: self.store.rename(self.parent, 'other')).assert_not_called()


class DesktopFaults(CatalogCase):
    def make_app(self):
        self.addCleanup(gc.collect)
        for obj, key, value in ((main, 'CONFIG_DIR', self.root), (main, 'CONFIG', self.root/'monitor.json'),
                                (flclash_setup, 'local_backend', self.b)):
            self.enterContext(patch.object(obj, key, value))
        self.enterContext(patch.object(main, 'startup_enabled', return_value=False))
        for obj, method in ((main, 'apply_win_titlebar'), (main, 'messagebox'), (main.pystray, 'Icon'),
                            *((desktop.Desktop, n) for n in ('_start_tray', 'refresh_runtime', 'launch_multi', 'launch'))):
            self.enterContext(patch.object(obj, method))
        self.enterContext(engine.local_controller_scope())
        tk = main.tk.Tk()
        tk.withdraw()
        self.addCleanup(tk.destroy)
        self.addCleanup(self.b.disconnect)
        app = desktop.Desktop(tk, self.b)
        self.addCleanup(app._release_variable_traces)
        app.events = queue.Queue()
        return app

    def test_can_manage_unselected_catalog_without_starting(self):
        row = self.save('A')
        self.store.commit([row], None)
        app = self.make_app()
        self.assertEqual(app._review(), row)
        app._local_view()
        self.assertIn('尚未启用', app.usage_label.cget('text'))
        self.assertIn(app.use_btn.label.cget('text'), app.usage_label.cget('text'))
        self.assertEqual(app.local_title.cget('text'), '请选择主订阅')
        self.assertTrue(all(w._disabled for w in (app.connect_btn, app.proxy_btn, app.tun_btn, app.routes_btn)))
        self.assertFalse(any(w._disabled for w in (app.use_btn, app.rename_btn, app.delete_btn)))
        self.assertIsNone(self.store.active)

    def test_delete_rechecks_authority_after_reading_fallback(self):
        a, b = self.save('A'), self.save('B')
        app = self.make_app()
        app.review_id = a['id']
        app._selection_authorized = Mock(return_value=True)
        read, before = self.store.read, self.disk()

        def revoke(item):
            result = read(item)
            if item == b:
                app._selection_authorized.return_value = False
            return result

        with (patch.object(desktop.messagebox, 'askyesno', return_value=True),
              patch.object(self.store, 'read', side_effect=revoke)):
            app._delete()
            event = app.events.get(timeout=3)
        self.assertEqual(event[:2], ('independent', 'delete'))
        self.assertTrue(event[-1])
        app._handle_event(event)
        self.assertIsNone(self.b.selection_valid)
        self.assertEqual(self.disk(), before)
        self.assertEqual(self.reopened().active, a)

    def test_delete_rechecks_selection_after_dialog(self):
        a = self.save('A')
        self.save('B')
        app = self.make_app()
        app.review_id = a['id']
        app._selection_authorized = lambda: True

        def change(*args, **kwargs):
            self.store.rename(a, 'new')
            return True

        with patch.object(desktop.messagebox, 'askyesno', side_effect=change), patch.object(app, '_work') as send:
            app._delete()
        send.assert_not_called()
        self.assertEqual(self.reopened().active['name'], 'new')

    def test_registry_read_denied_still_dispatches_stop_and_allows_retry(self):
        import landing
        self.save('A')
        app = self.make_app()
        self.b.connect(self.s, dedicated=False)
        self.b.take_proxy()
        core = self.b.core
        with patch.object(self.reg, 'read', side_effect=PermissionError), patch.object(self.reg, 'write') as write:
            self.assertIn('系统代理待核对', landing.snapshot(app).capture_label)
            for page in (5, 6):
                app.active_page = page
                app._local_view()
                self.assertIn('系统代理待核对', app.local_title.cget('text'))
                app._work('stop', '断开', self.b.disconnect)
                result = app.events.get(timeout=3)
                self.assertEqual(result[:2], ('independent', 'stop'))
                self.assertTrue(result[-1])
                app._handle_event(result)
                self.assertFalse(app.local_task)
                self.assertIs(self.b.core, core)
                self.assertTrue(self.b.lease.path.exists())
            write.assert_not_called()
        self.b.disconnect()
        self.assertIsNone(self.b.core)

    def test_start_selection_switch_and_stop_recover_dispatch_failure(self):
        self.save('A')
        app = self.make_app()
        for kind in ('start', 'select', 'switch', 'stop'):
            with self.subTest(kind=kind):
                if kind == 'switch':
                    self.b.connect(self.s, dedicated=False)
                action = Mock()
                with patch.object(threading.Thread, 'start', side_effect=RuntimeError('private')):
                    app._work(kind, '任务', action)
                action.assert_not_called()
                event = app.events.get_nowait()
                self.assertEqual(event[:2], ('independent', kind))
                self.assertTrue(event[-1])
                self.assertNotIn('private', event[-1])
                app._handle_event(event)
                self.assertFalse(app.local_task or app.changing_live or app.runtime_busy)
                self.assertIsNone(self.b.selection_valid)
                self.assertIsNone(self.b.selection_cancel)
                self.assertIsNone(self.b.start_gate)

    def test_repair_check_and_apply_recover_dispatch_failure(self):
        app = self.make_app()
        app._local_repair_ready = app._confirm_diagnostic_repair = app._shareable_diagnostics = Mock(return_value=True)
        app._repair_state = lambda: 'old'
        plan = SimpleNamespace(kind='rule_mode')
        for phase in ('checked', 'applied'):
            with self.subTest(phase=phase):
                app.diagnostic_repairing = True
                app.diagnostic_report = report = Mock()
                with patch.object(threading.Thread, 'start', side_effect=OSError('private')):
                    if phase == 'checked':
                        app._prepare_diagnostic_repair(plan, report, 'old')
                    else:
                        app._confirm_local_repair(None, plan, report, 'old', self.s)
                event = app.events.get_nowait()
                self.assertEqual(event[0], 'local_diagnostic_'+phase)
                self.assertNotIn('private', str(event))
                app._handle_event(event)
                self.assertFalse(app.local_task or app.changing_live or app.runtime_busy or app.diagnostic_repairing)

    def test_runtime_load_and_change_recover_dispatch_failure(self):
        app = self.make_app()
        app.s = replace(app.s, api='http://127.0.0.1:1')
        app.runtime = {'mode': 'global', 'tun': {'enable': False}}
        app._home_failed_runtime = app.connection_stale = app.runtime_busy = app.runtime_loading = False
        for operation in ('runtime_loaded', 'runtime_changed'):
            with self.subTest(operation=operation):
                with (patch.object(main, 'Controller') as controller,
                      patch.object(threading.Thread, 'start', side_effect=RuntimeError('private'))):
                    if operation == 'runtime_loaded':
                        main.App.refresh_runtime(app)
                    else:
                        main.App._request_runtime_change(app, 'mode', 'rule')
                controller.assert_not_called()
                event = app.events.get_nowait()
                self.assertEqual(event[0], operation)
                self.assertNotIn('private', str(event))
                app.generation += 1
                app._handle_event(event)
                self.assertFalse(app.runtime_loading or app.runtime_busy)

    def test_repair_evidence_binds_physical_source_and_revision(self):
        import diagnostics
        api = Mock()
        api.configs.return_value, api.rules.return_value = {'mode': 'rule'}, []
        node = {'type': 'Http', 'provider-name': 'nodes', 'rw-source-id': 31, 'rw-revision': 'a'}
        group = next(iter(self.s.route_bindings.values()))
        api.proxies.return_value = {group: dict(type='Selector', now='N', all=['N']), 'N': node}
        evidence = diagnostics.current_evidence(api, self.s)
        node.update(delay=3, history=[{'delay': 123}])
        diagnostics.require_current_evidence(api, self.s, evidence)
        for key, new in (('rw-source-id', 32), ('rw-revision', 'b')):
            with self.subTest(key=key), patch.dict(node, {key: new}), self.assertRaises(ValueError):
                diagnostics.require_current_evidence(api, self.s, evidence)


class BuildFaults(unittest.TestCase):
    def setUp(self):
        with patch.object(Path, 'mkdir'):
            from standalone import build
        self.build = build
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(build, 'cache', self.root))
        self.download = self.enterContext(patch.object(build.urllib.request, 'urlretrieve'))
        self.hashes = {}
        self.enterContext(patch.object(build, 'hashes', self.hashes))
        self.arch = 'windows-amd64-compatible'
        self.binary = b'local test bytes'
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('mihomo.exe', self.binary)
        self.raw = buf.getvalue()
        self.src = self.root/('mihomo-'+self.arch+'-v1.zip')
        self.target = self.root/'mihomo.exe'
        self.hashes[self.src.name] = hashlib.sha256(self.raw).hexdigest()

    def test_failed_download_is_discarded_and_can_retry(self):
        def interrupted(url, path):
            Path(path).write_bytes(self.raw[:3])
            raise OSError('truncated')

        self.download.side_effect = interrupted
        with self.assertRaises(OSError):
            self.build.core(self.arch)
        leftovers = list(self.root.iterdir())
        self.download.side_effect = lambda url, path: Path(path).write_bytes(self.raw)
        self.assertEqual(self.build.core(self.arch).read_bytes(), self.binary)
        self.assertFalse(leftovers)
        self.assertEqual(self.download.call_count, 2)
        self.build.core(self.arch)
        self.assertEqual(self.download.call_count, 2)

    def test_invalid_archive_is_never_published_over_existing_files(self):
        self.target.write_bytes(b'old')
        self.download.side_effect = lambda url, path: Path(path).write_bytes(b'bad')
        with self.assertRaises(ValueError):
            self.build.core(self.arch)
        self.assertEqual(self.target.read_bytes(), b'old')
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_repair_existing_truncated_cache(self):
        self.src.write_bytes(b'partial')
        self.download.side_effect = lambda url, path: Path(path).write_bytes(self.raw)
        self.assertEqual(self.build.core(self.arch).read_bytes(), self.binary)
        self.assertEqual(self.src.read_bytes(), self.raw)

    def test_gzip_extract_failure_preserves_previous_program(self):
        src = self.root/'mihomo-arm64-v1.gz'
        src.write_bytes(gzip.compress(self.binary))
        self.hashes[src.name] = hashlib.sha256(src.read_bytes()).hexdigest()
        target = src.with_suffix('')
        target.write_bytes(b'old')

        def fail(source, dest):
            dest.write(b'part')
            raise OSError('disk full')

        with patch.object(self.build.shutil, 'copyfileobj', side_effect=fail), self.assertRaises(OSError):
            self.build.core('arm64')
        self.assertEqual(target.read_bytes(), b'old')
        self.assertEqual(set(self.root.iterdir()), {src, target})
        self.assertEqual(self.build.core('arm64').read_bytes(), self.binary)
        self.download.assert_not_called()


if __name__ == '__main__':
    unittest.main()
