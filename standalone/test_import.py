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
            for status in (401,403,404,429,503):
                response.status_code=status
                with self.assertRaisesRegex(Problem,str(status)):
                    fetch(URL)
            response.status_code=200
            response.iter_content.return_value=[b'<html>fixture-secret']
            with self.assertRaisesRegex(Problem,'网页'):
                fetch(URL)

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
        self.assertEqual(win.state(),'withdrawn')
