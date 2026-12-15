"""Noninteractive layout unit test. No mainloop, tray, live endpoints or window presentation."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

import main
import flclash_setup
from .desktop import Desktop
from .backend import Backend
from .test_independent import Registry


class Layout(unittest.TestCase):
    def test_session_and_preferences(self):
        with ExitStack() as stack:
            folder=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            for key,val in (('CONFIG_DIR',folder),('CONFIG',folder/'monitor.json')):
                stack.enter_context(patch.object(main,key,val))
            stack.enter_context(patch.object(main,'apply_win_titlebar'))
            stack.enter_context(patch.object(main,'startup_enabled',return_value=False))
            stack.enter_context(patch.object(main.pystray,'Icon'))
            stack.enter_context(patch.object(Desktop,'_start_tray'))
            stack.enter_context(patch.object(Desktop,'refresh_runtime'))
            stack.enter_context(patch.object(Desktop,'launch_multi'))
            stack.enter_context(patch.object(Desktop,'launch'))
            stack.enter_context(patch.object(main,'messagebox'))
            b=Backend(folder,Registry())
            stack.enter_context(patch.object(flclash_setup,'local_backend',b))
            self.addCleanup(b.disconnect)
            br=tk.Tk()
            br.withdraw()
            try:
                app=Desktop(br,b)
                self.assertEqual(app.active_page,6)
                self.assertEqual(len(app.nav_items),len(app.pages))
                self.assertEqual(len(app.pages),7)
                fixture=folder/'input.yaml'
                fixture.write_text('proxies:\n - {name: UK-A, type: http, server: 127.0.0.1, port: 2}\n')
                p=b.add('Fixture',file=fixture)
                app._handle_event(('independent','add',p,''))
                self.assertEqual(app.profiles.current(),0)
                params=b.connect(app.s,dedicated=False)
                app._handle_event(('independent','start',(*params,''),''))
                self.assertEqual(app.active_page,6)
                self.assertTrue(app._live())
                self.assertEqual(len(app.data[params[0].group]['all']),1)
                self.assertNotIn(params[0].secret,main.CONFIG.read_text(encoding='utf8'))
                for theme in ('light','dark'):
                    app.apply_theme(theme)
                    for page in (0,1,2,3,4,5,6):
                        app.select_page(page)
                        self.assertEqual(app.active_page,page)
                self.assertEqual(br.state(),'withdrawn')
                b.disconnect()
                app._handle_event(('independent','stop',None,''))
                self.assertFalse(app._live())
                # Access to settings and the update controls must survive a disconnect.
                for section in ('connect', 'update', 'connect', 'update'):
                    app.select_page(2, settings_section=section)
                    self.assertEqual(app.active_page, 2)
                    self.assertEqual(app._settings_key, section)
                    self.assertEqual(app.mode_button.winfo_manager(), 'pack')
                self.assertEqual(app.update_btn.winfo_manager(), 'pack')
                with patch('main.check_github_update', return_value=None) as lookup, \
                        patch('main.threading.Thread') as thread:
                    thread.side_effect = lambda **kw: type('Synchronous', (), {
                        'start': staticmethod(kw['target'])})()
                    app.check_updates()
                    self.assertTrue(lookup.called)
                    self.assertEqual(lookup.call_args.args[1], main.APP_VERSION)
                self.assertNotIn(params[0].secret, main.CONFIG.read_text(encoding='utf8'))
                app._release_variable_traces()
            finally:
                b.disconnect()
                br.destroy()
