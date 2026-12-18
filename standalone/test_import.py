"""Offline checks for explicit import, retry, and local snapshot privacy."""
from contextlib import closing
from pathlib import Path
import socket
import sqlite3
import ssl
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

import requests
import flclash_setup
import main
from . import flcache
from .backend import Backend
from .desktop import Desktop
from .sources import Problem, Sources, fetch
from .test_independent import Registry

URL = "https://provider.invalid/example?key=fixture-secret"
YAML = b'proxies:\n - {name: TestA, type: http, server: 127.0.0.1, port: 2}\n'


class ImportChecks(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.legacy = temp/'legacy'
        self.root = temp/'isolated'
        self.folder = self.legacy/'profiles'
        self.folder.mkdir(parents=True)
        self.db = self.legacy/'database.sqlite'
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE profiles (id, label, url, subscription_info, "order")')
            db.executemany('INSERT INTO profiles VALUES (?,?,?,?,?)', (
                (8, 'test', URL, '{"expire":1900000000,"upload":3,"download":5,"total":20}', 2),
                (7, 'another', 'http://unsafe.invalid', None, 1),
                (9, URL, URL+'2', None, 3), (10, 'gone', URL+'3', None, 4)))
            db.commit()
        for identity in (7,8,9):
            (self.folder/f'{identity}.yaml').write_bytes(YAML)
        self.b = Backend(self.root, Registry())
        self.addCleanup(self.b.disconnect)
        self.enterContext(patch('flclash_setup.find_client_root',return_value=self.legacy))
        self.enterContext(patch.object(flclash_setup,'local_backend',self.b))

    def test_read_only_exact_match_usage_and_online_refresh(self):
        before = {p:p.read_bytes() for p in self.legacy.rglob('*') if p.is_file()}
        records = flcache.choices(URL)
        self.assertEqual([p.identity for p in records],[7,8,9])
        self.assertEqual([p.matched for p in records],[False,True,False])
        self.assertNotIn('fixture-secret', repr(records)+''.join(p.caption() for p in records))
        with patch('standalone.backend.fetch',side_effect=AssertionError('no external request')):
            p = self.b.import_snapshot(records[1],'fixture')
        self.assertEqual(before,{p:p.read_bytes() for p in self.legacy.rglob('*') if p.is_file()})
        self.assertEqual(p['count'],1)
        self.assertEqual(p['usage'],{'used':8,'total':20,'expires':1900000000})
        self.assertEqual(Sources(self.root).read(p),(URL,YAML))
        for file in (self.root/'sources').iterdir():
            self.assertNotIn(b'fixture-secret',file.read_bytes())
        with patch('standalone.backend.fetch',side_effect=Problem('TLS')):
            with self.assertRaises(Problem):
                self.b.add(old=p)
        self.assertEqual(Sources(self.root).active,p)
        with patch('standalone.backend.fetch',return_value=(YAML,'total=30')) as get:
            fresh=self.b.add(old=p)
            get.assert_called_once_with(URL)
        self.assertNotIn('cached_at',fresh)
        self.assertEqual(fresh['usage']['total'],30)

    def test_do_not_save_insecure_link_or_activate_other_sources(self):
        local = self.b.import_snapshot(flcache.choices()[0])
        self.assertFalse(local['web'])
        self.assertEqual(self.b.sources.read(local),('',YAML))
        self.assertEqual(len(self.b.sources.items),1)

    def test_refuse_stale_selection_changed_url_or_file(self):
        record = flcache.choices()[1]
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('UPDATE profiles SET url=? WHERE id=8',(URL+'new',))
            db.commit()
        with self.assertRaises(Problem):
            self.b.import_snapshot(record)
        record = flcache.choices()[1]
        (self.folder/'8.yaml').write_bytes(YAML+b'\n')
        with self.assertRaises(Problem):
            self.b.import_snapshot(record)
        self.assertFalse(self.b.sources.items)

    def test_error_types_and_server_messages_are_secret_free(self):
        errors=[(requests.Timeout(URL),'超时'),(requests.ConnectionError(URL),'无法连接'),
                (requests.exceptions.SSLError(URL),'HTTPS')]
        for cause,hint in ((ssl.SSLEOFError(URL),'中断'),(ssl.SSLCertVerificationError(URL),'证书'),
                           (socket.gaierror(URL),'域名')):
            err=requests.ConnectionError(URL)
            err.__cause__=cause
            errors.append((err,hint))
        for exc,hint in errors:
            with self.subTest(hint=hint),patch('requests.Session.get',side_effect=exc) as get:
                with self.assertRaises(Problem) as result:
                    fetch(URL)
                self.assertIn(hint,str(result.exception))
                self.assertNotIn('fixture-secret',str(result.exception))
                self.assertIsNot(get.call_args.kwargs.get('verify'),False)
        with patch('requests.Session.get') as get:
            response=get.return_value.__enter__.return_value
            response.is_redirect=False
            response.headers={}
            for status in (401,403,404,410,429,503):
                response.status_code=status
                with self.assertRaisesRegex(Problem,str(status)) as raised:
                    fetch(URL)
                self.assertEqual(raised.exception.status, status)
                self.assertEqual(raised.exception.retryable, status in (429, 503))
            response.status_code=200
            response.iter_content.return_value=[b'<html>fixture-secret']
            with self.assertRaisesRegex(Problem,'网页'):
                fetch(URL)

    def test_structured_fetch_retry_after_and_backend_cooldown(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        existing = self.b.sources.save("Existing", URL, YAML, "", lambda raw: ["TestA"])
        with patch('requests.Session.get') as get:
            response = get.return_value.__enter__.return_value
            response.is_redirect = False
            response.status_code = 429
            response.headers = {'Retry-After': '120'}
            with self.assertRaises(Problem) as raised:
                fetch(URL)
            self.assertEqual(raised.exception.code, 'rate_limited')
            self.assertEqual(raised.exception.status, 429)
            self.assertEqual(raised.exception.retry_after, 120)
            self.assertTrue(raised.exception.retryable)

            future = datetime.now(timezone.utc) + timedelta(seconds=90)
            response.status_code = 503
            response.headers = {'Retry-After': format_datetime(future, usegmt=True)}
            with self.assertRaises(Problem) as raised_date:
                fetch(URL)
            self.assertEqual(raised_date.exception.code, 'server_error')
            self.assertEqual(raised_date.exception.status, 503)
            self.assertTrue(raised_date.exception.retryable)
            self.assertIsNotNone(raised_date.exception.retry_after)
            self.assertGreaterEqual(raised_date.exception.retry_after, 1)

            for bad_header in ({}, {'Retry-After': 'not-a-date'}, {'Retry-After': ''}):
                response.status_code = 429
                response.headers = bad_header
                with self.assertRaises(Problem) as raised_bad:
                    fetch(URL)
                self.assertIsNone(raised_bad.exception.retry_after)
                self.assertTrue(raised_bad.exception.retryable)

        with patch('requests.Session.get', side_effect=requests.Timeout(URL)):
            with self.assertRaises(Problem) as raised_to:
                fetch(URL)
            self.assertEqual(raised_to.exception.code, 'timeout')
            self.assertTrue(raised_to.exception.retryable)

        with patch('requests.Session.get', side_effect=requests.ConnectionError(URL)):
            with self.assertRaises(Problem) as raised_conn:
                fetch(URL)
            self.assertEqual(raised_conn.exception.code, 'connection_error')
            self.assertTrue(raised_conn.exception.retryable)

        now = [1000.0]
        rate_limited = Problem("订阅服务器返回 HTTP 429。请求太频繁，请在 120 秒后重试。",
                               code='rate_limited', status=429, retry_after=120, retryable=True)
        with patch('standalone.backend.time.monotonic', side_effect=lambda: now[0]), \
             patch('standalone.backend.fetch', side_effect=rate_limited) as fetch_mock:
            with self.assertRaises(Problem) as first:
                self.b.add(old=existing)
            self.assertEqual(first.exception.code, 'rate_limited')
            self.assertEqual(fetch_mock.call_count, 1)
            now[0] = 1010.0
            with self.assertRaises(Problem) as second:
                self.b.add(old=existing)
            self.assertEqual(second.exception.code, 'cooldown')
            self.assertEqual(second.exception.retry_after, 110)
            self.assertEqual(fetch_mock.call_count, 1)
            self.assertEqual(self.b.sources.active['id'], existing['id'])
            self.assertEqual(self.b.sources.read(existing), (URL, YAML))
            now[0] = 1125.0
            fetch_mock.side_effect = None
            fetch_mock.return_value = (YAML, '')
            with patch('standalone.backend.inspect', return_value=['TestA']):
                refreshed = self.b.add(old=existing)
            self.assertEqual(fetch_mock.call_count, 2)
            self.assertEqual(refreshed['id'], existing['id'])

    def _fixture_source(self, name):
        return self.b.sources.save(name, "", YAML, "", lambda raw: ["TestA"])

    def test_delete_after_commit_cleanup_failure_never_touches_next_source(self):
        first = self._fixture_source("One")
        second = self._fixture_source("Two")
        source = self.b.sources
        source.select(first)
        first_path, second_path = source.file(first), source.file(second)
        real_unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == first_path:
                raise PermissionError("locked by scanner")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", locked):
            source.delete(first)
        self.assertEqual([p["id"] for p in source.items], [second["id"]])
        self.assertEqual(source.active["id"], second["id"])
        self.assertTrue(first_path.exists())
        with patch.object(Path, "unlink", locked):
            source.delete(second)
        self.assertFalse(second_path.exists())
        self.assertEqual([p["id"] for p in source.items], [])
        # Recovery of the committed orphan happens only on the next startup.
        Sources(self.root)
        self.assertFalse(first_path.exists())

    def test_refresh_cleanup_failure_preserves_new_blob_and_selection(self):
        old = self._fixture_source("One")
        source = self.b.sources
        old_path = source.file(old)
        real_unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == old_path:
                raise PermissionError("locked by scanner")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", locked):
            fresh = source.save("One", "", YAML, "", lambda raw: ["TestA"], old=old)
        self.assertEqual(source.active["id"], fresh["id"])
        self.assertEqual(source.read(fresh), ("", YAML))
        self.assertTrue(source.file(fresh).exists())
        self.assertTrue(old_path.exists())
        reopened = Sources(self.root)
        self.assertTrue(reopened.file(fresh).exists())
        self.assertFalse(old_path.exists())

    def test_commit_failure_rolls_back_only_new_blob(self):
        source = self.b.sources
        with patch.object(source, "commit", side_effect=OSError("commit failed")):
            with self.assertRaises(OSError):
                source.save("Broken", "", YAML, "", lambda raw: ["TestA"])
        self.assertEqual(source.items, [])
        self.assertEqual(list(source.folder.glob("*.source")), [])
        old = self._fixture_source("Stable")
        old_blob = source.file(old).read_bytes()
        with patch.object(source, "commit", side_effect=OSError("refresh failed")):
            with self.assertRaises(OSError):
                source.save("Stable", "", YAML, "", lambda raw: ["TestA"], old=old)
        self.assertEqual(source.active["id"], old["id"])
        self.assertEqual(source.file(old).read_bytes(), old_blob)
        self.assertEqual(len(list(source.folder.glob("*.source"))), 1)

    def test_flcache_malformed_field_types_are_skipped_without_url_leak(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profiles = root / "profiles"
        profiles.mkdir()
        db_path = root / "database.sqlite"
        secret = "https://broken.invalid/?token=never-print-this"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute('CREATE TABLE profiles (id, label, url, subscription_info, "order")')
            db.executemany('INSERT INTO profiles VALUES (?,?,?,?,?)', (
                (20, b"bad-label", secret, None, 1),
                (21, "ok", 42, None, 2),
                (22, "ok", secret, b"bad-info", 3),
                (23, "Good", secret, '{"total":10}', 4),
            ))
            db.commit()
        for identity in range(20, 24):
            (profiles / f"{identity}.yaml").write_bytes(YAML)
        with patch("flclash_setup.find_client_root", return_value=root):
            records = flcache.choices()
            self.assertEqual([p.identity for p in records], [23])
            self.assertEqual(records.skipped, 3)
            self.assertNotIn("never-print-this", repr(records) + "".join(p.caption() for p in records))
            chosen = records[0]
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("UPDATE profiles SET label=? WHERE id=23", (b"broken",))
                db.commit()
            with self.assertRaises(Problem) as raised:
                flcache.read(chosen)
            self.assertIn("损坏", str(raised.exception))
            self.assertNotIn("never-print-this", str(raised.exception))

    def test_import_flow_feedback_and_buttons(self):
        self.enterContext(patch.object(main, 'CONFIG_DIR',self.root))
        self.enterContext(patch.object(main, 'CONFIG',self.root/'monitor.json'))
        for name in ('main.apply_win_titlebar','main.startup_enabled','main.pystray.Icon','main.messagebox'):
            self.enterContext(patch(name,return_value=False))
        for name in ('_start_tray','refresh_runtime','launch_multi','launch'):
            self.enterContext(patch.object(Desktop,name))
        win=tk.Tk()
        win.withdraw()
        self.addCleanup(win.destroy)
        app=Desktop(win,self.b)
        self.addCleanup(app._release_variable_traces)
        app._import_link()
        self.assertIn('粘贴', app.import_note.cget('text'))
        app.name_entry.insert(0,'Test')
        app.link_entry.insert(0,URL)
        def step():
            event=app.events.get(timeout=12)
            self.assertEqual(event[0],'independent')
            app._handle_event(event)
        with patch('standalone.backend.fetch',side_effect=Problem('HTTPS 连接中断')):
            app._import_link()
            self.assertIn('正在下载',app.import_note.cget('text'))
            self.assertIn('导入中',app.link_btn.label.cget('text'))
            app._import_link()
            step()
            self.assertTrue(app.events.empty())
        self.assertEqual(app.import_note.cget('fg'),app.palette['danger'])
        self.assertIn('HTTPS',app.import_note.cget('text'))
        self.assertEqual(app.link_entry.get(),URL)
        self.assertIsNone(app.import_job)
        app._toggle_cache()
        step()
        self.assertEqual(app.cache_choice.current(),1)
        self.assertTrue(app.cache_area.winfo_manager())
        self.assertTrue(app.import_fields.winfo_manager())
        self.assertTrue(app.name_entry.winfo_manager())
        self.assertFalse(app.link_entry.winfo_manager())
        self.assertIn('已匹配',app.import_note.cget('text'))
        self.assertFalse(self.b.sources.items)
        app._toggle_cache()
        self.assertEqual(app.link_entry.get(),URL)
        app._toggle_cache()
        step()
        app.name_entry.delete(0,'end')
        app.name_entry.insert(0,'Edited')
        app._import_link()
        step()
        self.assertIn('已导入 1 个节点',app.import_note.cget('text'))
        self.assertIn('FlClash 副本',app.usage_label.cget('text'))
        self.assertEqual(app.link_entry.get(),'')
        self.assertEqual(app.profiles.current(),0)
        self.assertEqual(app.backend.sources.active['name'],'Edited')
        self.assertFalse(app.cache_area.winfo_manager())
        self.assertEqual(app.link_entry.winfo_manager(),'grid')
        self.assertEqual(app.import_fields.winfo_manager(),'pack')
        for theme in ('dark','light'):
            app.apply_theme(theme)
            self.assertEqual(app.import_note.cget('fg'),app.palette['success'])
        app.link_entry.insert(0,URL+'new')
        with patch('standalone.backend.fetch',side_effect=Problem('服务器不可用')):
            app._update()
            step()
        self.assertIn('已保留',app.usage_label.cget('text'))
        self.assertEqual(app.link_entry.get(),URL+'new')
        with patch('standalone.desktop.filedialog.askopenfilename',return_value=str(self.folder/'7.yaml')):
            app._import_file()
            step()
        self.assertEqual(app.profiles.current(),1)
        self.assertFalse(app.backend.sources.active['web'])
        self.assertTrue(app.refresh_btn._disabled)
        self.assertIn('已导入',app.import_note.cget('text'))
        app._use()
        self.assertFalse(app.local_task)
        app.profiles.current(0)
        app._use()
        step()
        self.assertFalse(app.refresh_btn._disabled)
        self.assertEqual(app.import_note.cget('text'),'')
        self.assertEqual(app.backend.sources.active['name'],'Edited')
        with patch('standalone.desktop.messagebox.askyesno',return_value=True):
            for count in (1,0):
                app._delete()
                step()
                self.assertEqual(len(app.backend.sources.items),count)
                self.assertEqual(bool(app.source_card.winfo_manager()),bool(count))
                self.assertEqual(bool(app.connect_btn.master.winfo_manager()),bool(count))
        self.assertFalse(app.import_note.cget('text'))
        self.assertEqual(app.local_title.cget('text'),'导入第一份订阅')
        self.assertEqual(win.state(),'withdrawn')
