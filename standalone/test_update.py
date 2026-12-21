"""Compatibility gates for the combined installer and portable application."""
from dataclasses import replace
from pathlib import Path
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import main
import monitor
import routewatch
from standalone import mode
from standalone.backend import detached, DISCONNECTED
from standalone.desktop import Desktop
from update_guard import (installed_build, read_upgrade_status, upgrade_status_message,
                          upgrade_status_path, validate_release_asset, write_upgrade_status)


class UpgradeGateTests(unittest.TestCase):
    def test_atomic_status_records_cover_every_terminal_state(self):
        path = upgrade_status_path(self.enterContext(tempfile.TemporaryDirectory()) + "\app.exe")
        generation = "a" * 32
        for state in ("waiting", "replaced", "rolled-back", "failed"):
            write_upgrade_status(path, state, generation, "C:\fixture\app.exe", tag="v9.1.0")
            record = read_upgrade_status(path)
            self.assertEqual(record["state"], state)
            self.assertEqual(record["generation"], generation)
            self.assertNotIn("https://", repr(record))
        self.assertIn("失败", upgrade_status_message(read_upgrade_status(path), "9.0.0"))
        self.assertEqual(upgrade_status_message({"state": "waiting", "tag": "v9.1.0"}, "9.1.0"), "")

    def test_refused_exit_never_starts_updater_or_changes_binary(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "FlClashMonitor.exe"
        target.write_bytes(b"original-binary")
        app = object.__new__(main.App)
        app.app_routes = None
        app.root = Mock()
        app.override_cancel = None
        app.config_read_failed = True
        app.dirty = True
        app._timing_edited = Mock(return_value=False)
        app.display = Mock()
        ran = Mock()

        def launcher():
            ran()
            target.write_bytes(b"replacement")
            return True

        app._pending_upgrade = launcher
        app._pending_upgrade_tag = "v9.0.0"
        app._upgrade_status_path = upgrade_status_path(target)
        with patch("main.messagebox.askyesno", return_value=False):
            self.assertFalse(app.exit_app())
        ran.assert_not_called()
        self.assertEqual(target.read_bytes(), b"original-binary")

    def test_exit_guards_launch_updater_once_and_record_state(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = folder / "FlClashMonitor.exe"
        target.write_bytes(b"original-binary")
        app = object.__new__(main.App)
        app.app_routes = None
        app.root = Mock()
        app.override_cancel = None
        app.config_read_failed = False
        app._commit_before_leaving = Mock(return_value=True)
        app._has_domain_draft = Mock(return_value=False)
        app.quality_save_job = None
        app.closing = False
        app.display = Mock()
        app.invalidate = Mock()
        app.save_quality_history = Mock()
        app._release_variable_traces = Mock()
        app.tray = Mock()
        app.root = Mock()
        ran = Mock()
        app._pending_upgrade = ran
        app._pending_upgrade_tag = "v9.2.0"
        app._upgrade_status_path = upgrade_status_path(target)
        with patch("main.messagebox", Mock()):
            app.exit_app()
        ran.assert_called_once()
        self.assertEqual(ran.call_args.args[1], app._upgrade_status_path)
        app.root.destroy.assert_called_once_with()
        record = read_upgrade_status(app._upgrade_status_path)
        self.assertEqual((record["state"], record["tag"]), ("waiting", "v9.2.0"))

    def test_updater_launch_failure_records_failed_not_success(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = folder / "FlClashMonitor.exe"
        target.write_bytes(b"original-binary")
        app = object.__new__(main.App)
        app._upgrade_status_path = upgrade_status_path(target)
        app._pending_upgrade_tag = "v9.3.0"

        def broken(generation, status, executable):
            raise OSError("cannot start updater")

        with self.assertRaises(OSError):
            app._run_pending_upgrade(broken)
        self.assertEqual(target.read_bytes(), b"original-binary")
        self.assertEqual(read_upgrade_status(app._upgrade_status_path)["state"], "failed")

    def test_startup_consumes_persisted_upgrade_status_and_reports_failure(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = folder / "FlClashMonitor.exe"
        app = object.__new__(main.App)
        app._upgrade_status_path = upgrade_status_path(target)
        write_upgrade_status(app._upgrade_status_path, "failed", "b" * 32, str(target), tag="v9.9.0")
        note = app._consume_upgrade_warning(False)
        self.assertIn("失败", note)
        self.assertFalse(app._upgrade_status_path.exists())
        self.assertEqual(app._consume_upgrade_warning(False), "")
        write_upgrade_status(app._upgrade_status_path, "waiting", "c" * 32, str(target), tag="v" + main.APP_VERSION)
        self.assertEqual(app._consume_upgrade_warning(False), "")
        self.assertFalse(app._upgrade_status_path.exists())


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.home)))
        self.classic = self.enterContext(patch('main.run_single', return_value=False))
        self.independent = self.enterContext(patch('standalone.desktop.run', return_value=False))
        self.relaunch = self.enterContext(patch('standalone.mode.subprocess.Popen'))

    def test_default_and_relaunch_keep_apps_and_prefs_separate(self):
        folder = mode.data_dir()
        folder.mkdir()
        sample = {folder/'monitor.json': b'{"interval":70}',
                  folder/'subscriptions.json': b'test-data', self.home/'config.json': b'{"interval":90}'}
        for file, data in sample.items():
            file.write_bytes(data)
        # Previous preview files alone cannot opt in a classic user.
        self.assertEqual(routewatch.entry([]), 0)
        self.classic.assert_called_once_with()
        self.independent.assert_not_called()
        self.relaunch.assert_not_called()
        mode.select_independent(True)
        self.assertEqual(routewatch.entry(['--update-rolled-back']), 0)
        self.independent.assert_called_once_with(folder)
        mode.select_independent(False)
        self.assertEqual(routewatch.entry(['--mode-changed']), 0)
        self.assertEqual(self.classic.call_count, 2)
        self.assertEqual({p:p.read_bytes() for p in sample}, sample)

    def test_relaunch_is_explicit_and_uses_same_executable(self):
        self.classic.return_value = True
        with patch.object(sys, 'frozen', True, create=True):
            self.assertEqual(routewatch.entry([]), 0)
        args, kwargs = self.relaunch.call_args
        self.assertEqual(args[0], [sys.executable, '--mode-changed'])
        self.assertEqual(kwargs['env']['PYINSTALLER_RESET_ENVIRONMENT'], '1')

    def test_dedicated_guard_does_not_read_mode_or_launch_the_ui(self):
        with patch('standalone.backend.guard') as guard, patch.object(mode, 'independent_selected') as check:
            self.assertEqual(routewatch.entry(['--proxy-guard','123','a'*64]), 0)
            guard.assert_called_once_with(mode.data_dir(), 123, 'a'*64)
            self.assertEqual(routewatch.entry(['--proxy-guard','abc','a'*64]), 2)
            check.assert_not_called()
        self.classic.assert_not_called()
        self.independent.assert_not_called()

    def test_independent_connection_only_detaches_runtime_info(self):
        s = monitor.Settings(api='http://127.0.0.1:17890', secret='sample-secret',
                             auto_check_update=True, use_github_cli=True)
        self.assertEqual(detached(s), replace(s, api=DISCONNECTED, secret=''))
        self.assertIs(Desktop.check_updates, main.App.check_updates)

    def test_updates_are_blocked_before_start_or_install_if_connected(self):
        app = object.__new__(Desktop)
        app.backend = SimpleNamespace(core=object())
        app.local_task = ''
        app.override_cancel = None
        app.display = Mock()
        app._commit_before_leaving = Mock(return_value=True)
        app._has_domain_draft = Mock(return_value=False)
        info = SimpleNamespace(download_url='https://example.invalid/', digest='a'*64)
        with patch('main.threading.Thread') as worker:
            app.start_upgrade(info)
            app.apply_upgrade(info, str(self.home/'never-run.exe'))
            worker.assert_not_called()
        self.relaunch.assert_not_called()
        self.assertEqual(app.display.call_count, 2)
        self.assertIn('断开',app.display.call_args.args[0])

    def test_recovery_process_must_release_the_binary(self):
        app = object.__new__(Desktop)
        app.local_task = ''
        app.override_cancel = None
        guard = Mock()
        app.backend = SimpleNamespace(core=None, _guard_process=guard)
        guard.poll.return_value = None
        self.assertIn('还原进程', app._change_blocked())
        guard.poll.return_value = 0
        self.assertFalse(app._change_blocked())

    def test_manual_installer_request_requires_consent_and_saved_changes(self):
        app = object.__new__(main.App)
        app.closing = app.downloading_update = app.config_read_failed = False
        app.override_cancel = None
        app.root = Mock()
        app.display = Mock()
        app._has_domain_draft = Mock(return_value=False)
        app._commit_before_leaving = Mock(return_value=False)
        app.exit_app = Mock()
        with patch('main.messagebox.askyesno', return_value=False) as confirm:
            app.request_installer_exit()
            app._commit_before_leaving.assert_not_called()
            confirm.return_value = True
            app.request_installer_exit()
            app.exit_app.assert_not_called()
            app._commit_before_leaving.return_value = True
            app._has_domain_draft.return_value = True
            app.request_installer_exit()
            app.exit_app.assert_not_called()
            app._has_domain_draft.return_value = False
            app.request_installer_exit()
            app.exit_app.assert_called_once()
            self.assertIsInstance(app.exit_app.call_args.kwargs['installer_deadline'], float)

    def test_expired_second_installer_confirmation_keeps_window_and_proxy(self):
        app = object.__new__(Desktop)
        app.closing = app.runtime_busy = app.downloading_update = app.config_read_failed = False
        app._handoff_pending = True
        app.local_task = ''
        app.override_cancel = None
        app.backend = SimpleNamespace(core=None)
        app.root, app.display, app.proxy_bar = Mock(), Mock(), Mock()
        app._has_domain_draft = Mock(return_value=False)
        app._commit_before_leaving = Mock(return_value=True)
        with patch('main.messagebox.askyesno', return_value=True) as ask, \
                patch('main.time.monotonic', side_effect=[0, 1, 70]):
            app.request_installer_exit()
        self.assertEqual(ask.call_count, 2)
        self.assertIn('等待时间已过', app.display.call_args.args[0])
        app.root.destroy.assert_not_called()
        app.proxy_bar.close.assert_not_called()

    def test_installer_request_leaves_active_proxy_running(self):
        app = object.__new__(Desktop)
        app.closing = app.downloading_update = False
        app.local_task = ''
        app.override_cancel = None
        app.backend = SimpleNamespace(core=object())
        app.root, app.display, app.exit_app = Mock(), Mock(), Mock()
        with patch('main.messagebox') as messages:
            app.request_installer_exit()
            messages.showinfo.assert_called_once()
            messages.askyesno.assert_not_called()
            app.exit_app.assert_not_called()

    def test_home_import_uses_existing_mode_confirmation_and_rechecks_state(self):
        app = object.__new__(main.App)
        app.active_page = 5
        app.home = Mock()
        app.home.surface.model.offer_import = True
        app._refresh_home = Mock()
        app.switch_client_mode = Mock()
        app._home_action("import-subscription", "google")
        app.switch_client_mode.assert_called_once_with()
        # A pending click must not trigger a mode change once the controller is live.
        app._refresh_home.side_effect = lambda: setattr(app.home.surface.model, 'offer_import', False)
        app._home_action("import-subscription", "google")
        app.switch_client_mode.assert_called_once_with()

    def test_mode_change_must_commit_and_be_confirmed(self):
        app = object.__new__(main.App)
        app.closing = app.updating = app.config_read_failed = False
        app.downloading_update = False
        app.root = Mock()
        app.override_cancel = None
        app._has_domain_draft = Mock(return_value=False)
        app._commit_before_leaving = Mock(return_value=False)
        app.display = Mock()
        app.invalidate = app.save_quality_history = app._release_variable_traces = Mock()
        app.quality_save_job = None
        app.tray = Mock()
        with patch('main.messagebox.askyesno', return_value=False) as confirm:
            app.switch_client_mode()
            self.assertFalse(mode.independent_selected())
            confirm.return_value = True
            app.switch_client_mode()
            self.assertFalse(mode.independent_selected())
            app._commit_before_leaving.return_value = True
            with patch('standalone.mode.atomic_write', side_effect=PermissionError):
                app.switch_client_mode()
            self.assertFalse(app.closing)
            self.assertFalse(mode.independent_selected())
            app.switch_client_mode()
        self.assertTrue(mode.independent_selected())
        self.assertTrue(app.restart_in_other_mode)
        app.root.destroy.assert_called_once_with()

    def test_old_and_new_channel_pick_by_install_type_not_asset_order(self):
        repo, tag = monitor.DEFAULT_UPDATE_REPO, 'v'+monitor.APP_VERSION
        assets = []
        for name in ('RouteWatch-4.0.0-preview.1.apk', 'RouteWatch-4.0.0-preview.1-x64.exe',
                     f'FlClashMonitor-Setup-{tag}.exe', f'FlClashMonitor-Portable-{tag}.exe'):
            assets.append(dict(name=name, browser_download_url=f'https://github.com/{repo}/releases/download/{tag}/{name}',
                               digest='sha256:'+'a'*64, size=48000000))
        binary = self.home/'FlClashMonitor.exe'
        with patch('monitor._github_latest_metadata',return_value=dict(tag_name=tag, assets=assets)), \
                patch('monitor._GITHUB_API_RETRY_AT',0):
            for kind in ('Portable','Setup'):
                if kind == 'Setup':
                    for ext in ('exe', 'dat'):
                        (self.home/f'unins000.{ext}').touch()
                info=monitor.check_github_update(repo, '3.7.0', prefer_installer=installed_build(binary))
                self.assertEqual(info.asset_name,f'FlClashMonitor-{kind}-{tag}.exe')
                self.assertEqual(info.is_installer,kind=='Setup')
                validate_release_asset(repo, tag, info.asset_name, info.download_url)
            self.assertIsNone(monitor.check_github_update(repo, monitor.APP_VERSION))
