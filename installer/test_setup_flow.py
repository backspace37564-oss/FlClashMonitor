"""Offline checks across the real setup, app and updater sources. No installer import or launch."""
import ast
from fnmatch import fnmatchcase
from pathlib import Path
import re
import unittest


HERE = Path(__file__).resolve().parent
SETUP = (HERE / 'FlClashMonitor.iss').read_text('utf-8-sig')
WAIT = (HERE / 'UpgradeWait.iss').read_text('utf-8-sig')
MAIN = (HERE.parent / 'main.py').read_text('utf-8-sig')
GUARD = (HERE.parent / 'update_guard.py').read_text('utf-8-sig')


def setting(key):
    return re.search(rf'^{key}=(.+)$', SETUP, re.M)[1]


class SetupFlow(unittest.TestCase):
    def test_entire_payload_checked_and_excluded_from_legacy_force_close(self):
        exe = re.search(r'^#define MyAppExeName "(.+)"', SETUP, re.M)[1]
        payload = [path.split('\\')[-1].replace('{#MyAppExeName}', exe)
                   for path in re.findall(r'^Source: "([^"]+)"; DestDir: "\{app\}"', SETUP, re.M)]
        probes = re.findall(r"Files\[(\d+)\] := ExpandConstant\('\{app\}\\(.+?)'\)", WAIT)
        count = int(re.search(r'SetArrayLength\(Files, (\d+)\)', WAIT)[1])
        self.assertEqual([int(i) for i, _ in probes], list(range(count)))
        checked = [path.replace('{#MyAppExeName}', exe) for _, path in probes]
        self.assertEqual(checked[0], exe)
        self.assertCountEqual(checked, payload)
        self.assertEqual(setting('CloseApplications'), 'no')
        self.assertEqual(setting('RestartApplications'), 'no')
        for name in payload:
            self.assertNotIn(name.lower(), ('config.json', 'config.backup.json', 'quality_history.json'))
            for mask in setting('CloseApplicationsFilter').lower().split(','):
                self.assertFalse(fnmatchcase(name.lower(), mask.strip()), (name, mask))

    def test_session_activation_is_never_used_as_an_exit_request(self):
        show = re.search(r'event_name or r"([^"]+)"', MAIN)[1]
        upgrade = re.search(r'return "(Local.+?Upgrade\.)" \+ hashlib', GUARD)[1].replace('\\\\', '\\')
        self.assertIn(f"OpenMonitorEvent($100000, False, '{show}')", SETUP)
        independent = r'Local\RouteWatchDesktop.4.5ED8409'
        desktop = (Path(__file__).resolve().parents[1]/'standalone/desktop.py').read_text(encoding='utf8')
        self.assertIn(independent, desktop)
        self.assertIn(f"OpenMonitorEvent($100000, False, '{independent}')", SETUP)
        self.assertNotIn(independent, WAIT)
        self.assertNotIn(show, WAIT)
        self.assertNotIn('SignalMonitorEvent(', SETUP)
        self.assertIn(f"EventName := '{upgrade}' +", WAIT)
        self.assertIn('GetSHA256OfUnicodeString(Lowercase(Exe))', WAIT)
        self.assertIn('os.path.abspath(executable).lower().encode("utf-16-le")', GUARD)
        self.assertNotRegex(WAIT + SETUP, r'(?i)taskkill|TerminateProcess|Stop-Process')

    def test_silent_launch_is_checked_by_the_target_mode_only(self):
        self.assertIn('if (not WizardSilent) and MonitorSessionActive() then', SETUP)
        self.assertIn("SetProcessEnvironmentVariable('FLCLASHMONITOR_SILENT_RESTART', '1')", SETUP)
        self.assertIn('os.environ.pop("FLCLASHMONITOR_SILENT_RESTART", "")', MAIN)
        self.assertIn('if not silent_restart and not os.environ.get("FLCLASHMONITOR_UPGRADE"):', MAIN)

    def test_manual_request_has_time_for_the_apps_confirmation_deadline(self):
        ticks = int(re.search(r'MonitorWaitTicks = (\d+);', WAIT)[1])
        interval = int(re.search(r'Sleep\((\d+)\)', WAIT)[1])
        prompt = MAIN.split('def request_installer_exit(', 1)[1].split('\n    def ', 1)[0]
        deadline = int(re.search(r'deadline = time.monotonic\(\) \+ (\d+)', prompt)[1])
        self.assertGreater(ticks * interval, deadline * 1000)
        loop = WAIT.split('while (State = MonitorBusy)', 1)[1].split('finally', 1)[0]
        self.assertIn('if not Requested then', loop)
        self.assertIn('RequestMonitorExit(Files[0])', loop)
        self.assertIn('MaxAttempts := Attempt + MonitorWaitTicks', loop)
        self.assertIn('ProbeMonitorPayload(', loop)

    def test_installer_handoff_matches_current_updater_and_legacy_autorun(self):
        app = ast.parse(MAIN)
        launch = next(node for node in ast.walk(app)
                      if isinstance(node, ast.FunctionDef) and node.name == 'launch_installer')
        command = next(node.args[0] for node in ast.walk(launch)
                       if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                       and node.func.attr == 'Popen')
        args = [ast.literal_eval(arg) for arg in command.elts if isinstance(arg, ast.Constant)]
        self.assertTrue({'/SILENT', '/NOCLOSEAPPLICATIONS', '/AUTORUN=1'} <= set(args))
        for prefix in ('/DIR=', '/RWGEN='):
            self.assertTrue(any(isinstance(arg, ast.JoinedStr) and arg.values[0].value == prefix
                                for arg in command.elts))
        for source in (WAIT, SETUP):
            self.assertIn('{param:AUTORUN|0}', source)
        self.assertIn('{param:RWGEN|}', SETUP)
        self.assertIn("if Generation <> '' then", SETUP)
        self.assertIn("SetProcessEnvironmentVariable('FLCLASHMONITOR_UPGRADE', Generation)", SETUP)
        self.assertIn('os.environ.pop("FLCLASHMONITOR_UPGRADE", "")', MAIN)

    def test_upgrade_preserves_existing_startup_and_shared_user_data(self):
        self.assertEqual(setting('AppId'), '{{8D6B2A1E-9C4F-4E7A-B5D3-2F1E8A9C6B04}')
        self.assertEqual(setting('DefaultDirName'), r'{localappdata}\FlClashMonitor')
        self.assertEqual(setting('UsePreviousAppDir'), 'yes')
        startup = SETUP.split('procedure CurStepChanged', 1)[1].split('procedure CurUninstallStepChanged')[0]
        self.assertIn('(not WizardSilent) and OfferNewStartup()', startup)
        self.assertLess(startup.index('if not RegValueExists('), startup.index('RegWriteStringValue('))
        uninstall = SETUP.split('procedure CurUninstallStepChanged', 1)[1]
        self.assertLess(uninstall.index('if UninstallSilent or MonitorSessionActive() then Exit'),
                        uninstall.index('DeleteFile('))


if __name__ == '__main__':
    unittest.main()
