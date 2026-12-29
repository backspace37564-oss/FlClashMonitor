"""Portable handoff tests. Only temporary fixture bytes, no application or registry I/O."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import main
import update_guard as guard


class Handoff(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.target = self.folder / '便携 [test] & space.exe'
        self.status = self.folder / 'status.json'
        self.gen = 'a' * 32
        self.tag = 'v' + main.APP_VERSION
        self.app = a = object.__new__(main.App)
        a._upgrade_status_path = self.status
        a.closing = a.downloading_update = a.config_read_failed = False
        a.root, a.display = Mock(), Mock()
        a.app_routes = a.override_cancel = None
        a._commit_before_leaving = Mock(return_value=True)
        a._has_domain_draft = Mock(return_value=False)

    def consume(self, token):
        with patch.dict(os.environ, FLCLASHMONITOR_UPGRADE=token), \
                patch.object(sys, 'executable', str(self.target)), patch.object(sys, 'frozen', True, create=True):
            return self.app._consume_upgrade_warning()

    def test_lease_blocks_handoff_before_close(self):
        a = self.app
        a.proxy_bar = Mock(busy=False, lease_tag='mine', guard=None)
        a.proxy_bar.lease.path.exists.return_value = True
        launcher = Mock()
        a._queue_upgrade(self.tag, launcher)
        self.assertIsNone(a._pending_upgrade)
        self.assertFalse(a.exit_app(change_mode=True))
        a.proxy_bar.close.assert_not_called()
        launcher.assert_not_called()
        a.root.destroy.assert_not_called()
        a.proxy_bar.lease_tag = None
        self.assertFalse(a._change_blocked())

    def test_no_ack_for_wrong_launch(self):
        for idx, (token, target, tag) in enumerate((
                ('', self.target, self.tag), ('b' * 32, self.target, self.tag),
                (self.gen, self.folder / 'other.exe', self.tag),
                (self.gen, self.target, 'v0.0.0'))):
            status = self.folder / f'status-wrong-{idx}.json'
            self.app._upgrade_status_path = status
            guard.write_upgrade_status(status, 'unconfirmed', self.gen, target, tag=tag)
            self.assertTrue(self.consume(token))
            self.assertIsNone(getattr(self.app, '_portable_start', None))
        status = self.folder / 'status-waiting.json'
        self.app._upgrade_status_path = status
        guard.write_upgrade_status(status, 'waiting', self.gen, self.target, tag=self.tag)
        self.assertEqual(self.consume(''), '')
        self.assertFalse(status.exists())

    def test_confirm_only_after_initialization_and_same_batch(self):
        def pending(gen):
            guard.write_upgrade_status(self.status, 'unconfirmed', gen, self.target, tag=self.tag)
            self.assertEqual(self.consume(gen), '')
            self.assertEqual(guard.read_upgrade_status(self.status)['state'], 'unconfirmed')
        pending(self.gen)
        self.app.closing = True
        self.app._confirm_portable_start()
        self.assertEqual(guard.read_upgrade_status(self.status)['state'], 'unconfirmed')
        self.app.closing = False
        guard.write_upgrade_status(self.status, 'waiting', 'b' * 32, self.target, tag=self.tag)
        self.app._confirm_portable_start()
        self.assertEqual(guard.read_upgrade_status(self.status)['generation'], 'b' * 32)
        guard.write_upgrade_status(self.status, 'waiting', 'c' * 32, self.target, tag=self.tag)
        pending('c' * 32)
        with patch.object(sys, 'executable', str(self.target)):
            self.app._confirm_portable_start()
        self.assertEqual(guard.read_upgrade_status(self.status)['state'], 'confirmed')

    def test_manual_prompt_expires_and_unsaved_upgrade_stays_open(self):
        a = self.app
        a.exit_app = Mock()
        with patch('main.messagebox.askyesno', return_value=True), \
                patch('main.time.monotonic', side_effect=[0, 61]):
            a.request_installer_exit()
        a.exit_app.assert_not_called()
        del a.exit_app
        a._commit_before_leaving.return_value = False
        launch = Mock()
        with patch('main.messagebox.askyesno', return_value=True) as ask:
            a._queue_upgrade(self.tag, launch)
        ask.assert_not_called()
        launch.assert_not_called()
        a.root.destroy.assert_not_called()

    def prepare_launch(self, installed):
        a = self.app
        a.s = Mock(update_repo='fixture/repo')
        self.target.write_bytes(b'old')
        cache = self.folder / 'FlClashMonitor' / 'updates'
        cache.mkdir(parents=True)
        name = 'FlClashMonitor-Setup.exe' if installed else 'FlClashMonitor-Portable.exe'
        self.download = guard.download_dest(cache, name)
        self.download.write_bytes(b'new')
        self.info = Mock(tag=self.tag, asset_name=name, is_installer=installed,
                         digest=guard.sha256_file(self.download),
                         download_url=f'https://github.com/fixture/repo/releases/download/{self.tag}/{name}')
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.folder)))
        self.enterContext(patch.object(sys, 'executable', str(self.target)))
        self.enterContext(patch.object(sys, 'frozen', True, create=True))
        self.enterContext(patch.object(main, 'ROOT', self.folder))
        self.enterContext(patch.object(main, 'installed_build', return_value=installed))
        self.enterContext(patch.object(main, 'messagebox'))
        self.spawn = self.enterContext(patch('main.subprocess.Popen'))
        a._queue_upgrade = lambda tag, launch: launch(self.gen, self.status, self.target)

    def test_installer_requires_matching_launch(self):
        self.prepare_launch(True)
        self.app.apply_upgrade(self.info, self.download)
        args = self.spawn.call_args.args[0]
        iss = (Path(__file__).resolve().parent / 'installer' / 'FlClashMonitor.iss').read_text(encoding='utf-8-sig')
        self.assertIn("ExpandConstant('{param:RWGEN|}')", iss)
        self.assertIn("SetProcessEnvironmentVariable('FLCLASHMONITOR_UPGRADE', Generation)", iss)
        self.assertIn('/AUTORUN=1', args)
        self.assertIn('/RWGEN=' + self.gen, args)
        self.assertIn('/DIR=' + str(self.folder), args)
        status = guard.read_upgrade_status(self.status)
        self.assertEqual((status['state'], status['detail']), ('unconfirmed', 'installer'))
        self.assertNotIn('.backup', guard.upgrade_status_message(status, main.APP_VERSION))
        self.assertEqual(self.consume(self.gen), '')
        self.app._confirm_portable_start()
        self.assertEqual(guard.read_upgrade_status(self.status)['state'], 'confirmed')

    def test_portable_checks_space_and_never_overwrites_script(self):
        self.prepare_launch(False)
        ps = self.download.parent / f'flclash_upgrade_{self.gen}.ps1'
        with patch('main.shutil.disk_usage', return_value=Mock(free=0)):
            self.app.apply_upgrade(self.info, self.download)
        self.spawn.assert_not_called()
        self.assertFalse(ps.exists())
        ps.write_bytes(b'prior')
        self.app.apply_upgrade(self.info, self.download)
        self.spawn.assert_not_called()
        self.assertEqual(ps.read_bytes(), b'prior')

    def test_real_replace_keeps_backup_without_ack(self):
        template = guard.upgrade_script_text()
        self.assertNotIn('Remove-Item -LiteralPath $Backup', template)
        self.assertNotIn('Stop-Process', template)
        script = template.replace('Start-Process ', 'Start-FixtureProcess ').replace(
            'Get-Process ', 'Get-FixtureProcess ')
        self.assertNotIn('Start-Process', script)
        header, body = script.split('\n', 1)
        fixture = r"""
function Get-FixtureProcess($Id, $ErrorAction) {}
function Start-FixtureProcess($FilePath, $WorkingDirectory, $WindowStyle, [switch]$PassThru, $ArgumentList) {
  if ($ArgumentList -eq '--update-rolled-back') {
    if ($env:FLCLASHMONITOR_UPGRADE -or [IO.File]::ReadAllText($FilePath) -ne 'old') { throw 'bad rollback' }
    if ($env:FIXTURE_CASE -eq 'restart-error') { throw 'old launch failed' }
    Write-Host 'restored'
    return
  }
  if ($ArgumentList -or $env:FLCLASHMONITOR_UPGRADE -ne $Generation) { throw 'bad launch' }
  Write-Host 'attempt'
  if ($env:FIXTURE_CASE -eq 'changed') { [System.IO.File]::WriteAllText($Installer, 'other') }
  if ($FailLaunch) { throw 'fixture refused' }
  if ($env:FIXTURE_CASE -eq 'newer') {
    Write-UpgradeState 'confirmed'
    throw 'superseded'
  }
  $p = [pscustomobject]@{ ExitCode = 1 }
  Add-Member -InputObject $p -MemberType ScriptMethod -Name WaitForExit -Value {
    param($ms)
    return $env:FIXTURE_CASE -eq 'crash'
  }
  return $p
}
"""
        old = self.folder / 'prior.backup'
        old.write_bytes(b'prior')
        cache = self.folder / 'FlClashMonitor' / 'updates'
        cache.mkdir(parents=True)
        for case in ('foreign', 'failed', 'crash', 'restart-error', 'managed', 'changed', 'newer'):
            fail = case in ('failed', 'restart-error')
            rollback = fail or case == 'crash'
            managed = case in ('managed', 'changed')
            case_status = self.folder / f'status-{case}.json'
            self.target.write_bytes(b'old')
            download = guard.download_dest(cache, 'fixture.exe') if managed else self.folder / 'download.bin'
            download.write_bytes(b'new')
            ps = cache / f'flclash_upgrade_{self.gen}.ps1' if managed else self.folder / 'handoff.ps1'
            ps.write_text(header + '\n$FailLaunch = $' + str(fail).lower() + '\n' + fixture + body,
                          encoding='utf-8-sig')
            result = subprocess.run([
                'powershell', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-File', str(ps), '-PidToWait', '1', '-Installer', str(download),
                '-Target', str(self.target), '-ExpectedSha256', guard.sha256_file(download),
                '-OriginalSha256', guard.sha256_file(self.target), '-StatePath', str(case_status),
                '-Generation', self.gen, '-Tag', self.tag],
                env=dict(os.environ, LOCALAPPDATA=str(self.folder), FIXTURE_CASE=case,
                         FLCLASHMONITOR_SCRIPT_SHA256=guard.sha256_file(ps),
                         FLCLASHMONITOR_DOWNLOAD=str(download)),
                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 3 if rollback else 5 if case == 'newer' else 0, result.stderr)
            restarted = rollback and case != 'restart-error'
            self.assertEqual(result.stdout.splitlines(), [b'attempt', b'restored'] if restarted else [b'attempt'])
            self.assertEqual(ps.exists(), not managed)
            if case == 'changed':
                self.assertEqual(download.read_bytes(), b'other')
            elif managed:
                self.assertFalse(download.exists())
            else:
                self.assertEqual(download.read_bytes(), b'new')
            record = guard.read_upgrade_status(case_status)
            if rollback:
                if restarted:
                    self.assertEqual(record['state'], 'rolled-back')
                else:
                    self.assertEqual((record['state'],record['detail']), ('failed','rollback-launch-failed'))
                    self.assertIn('未能自动启动', guard.upgrade_status_message(record, '4.4.1'))
                self.assertEqual(self.target.read_bytes(), b'old')
                continue
            if case == 'newer':
                self.assertEqual(record['state'], 'confirmed')
                self.assertEqual(self.target.read_bytes(), b'new')
                continue
            self.assertEqual(record['state'], 'unconfirmed')
            self.assertEqual((self.folder / record['detail']).read_bytes(), b'old')
            self.assertEqual(self.target.read_bytes(), b'new')
            self.assertEqual(old.read_bytes(), b'prior')
        self.assertEqual(len(list(self.folder.glob('*.backup'))), 5)
