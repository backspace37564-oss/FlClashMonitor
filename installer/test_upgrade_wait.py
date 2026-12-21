"""Run the production Inno preflight against temporary, non-interactive fixtures only."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from update_guard import upgrade_event_name

INI = r"""
#define MyAppExeName "FlClashMonitor.exe"
[Setup]
AppId=FlClashMonitorUpgradeFixture
AppName=Monitor wait fixture
AppVersion=1.0
DefaultDirName={src}\target
PrivilegesRequired=lowest
UsePreviousAppDir=no
Uninstallable=no
CreateUninstallRegKey=no
DisableProgramGroupPage=yes
CloseApplications=no
CloseApplicationsFilter=@FILTER@
RestartApplications=no
OutputDir=.
OutputBaseFilename=wait-fixture
[Files]
Source: "new.txt"; DestDir: "{app}"; DestName: "{#MyAppExeName}"; Flags: ignoreversion
Source: "new.txt"; DestDir: "{app}"; DestName: "RouteWatchRescue.ps1"; Flags: ignoreversion
[Code]
#include "UpgradeWait.iss"
"""
SLEEPER = r"""
using System;
using System.IO;
using System.Threading;
class Test {
    public static void Main(string[] args) {
        File.WriteAllText(args[0], "running");
        for(int i=0; i<2000 && !File.Exists(args[1]); i++) Thread.Sleep(50);
    }
}
"""


@unittest.skipUnless(os.name == 'nt', 'Windows installer only')
class InstallerWait(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.folder = Path(cls.tmp.name)
        iscc = next((Path(os.environ[k])/'Inno Setup 6'/'ISCC.exe'
                     for k in ('ProgramFiles(x86)', 'ProgramFiles') if k in os.environ and
                     (Path(os.environ[k])/'Inno Setup 6'/'ISCC.exe').exists()),
                    Path(os.environ['LOCALAPPDATA'])/'Programs/Inno Setup 6/ISCC.exe')
        if os.environ.get('ROUTEWATCH_TEST_ISCC'):
            iscc = Path(os.environ['ROUTEWATCH_TEST_ISCC']).resolve(strict=True)
        csc = Path(os.environ['SystemRoot'])/'Microsoft.NET/Framework/v4.0.30319/csc.exe'
        production = (root/'installer/FlClashMonitor.iss').read_text(encoding='utf-8-sig')
        mask = re.search(r'(?m)^CloseApplicationsFilter=(.+)$', production).group(1)
        (cls.folder/'fixture.iss').write_text(INI.replace('@FILTER@', mask), encoding='utf-8-sig')
        (cls.folder/'new.txt').write_bytes(b'upgraded')
        (cls.folder/'sleeper.cs').write_text(SLEEPER, encoding='ascii')
        shutil.copyfile(root/'installer/UpgradeWait.iss', cls.folder/'UpgradeWait.iss')
        for cmd in ([iscc,'fixture.iss'],[csc,'/nologo','/target:winexe','sleeper.cs']):
            p = subprocess.run(cmd, cwd=cls.folder, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                               timeout=45)
            if p.returncode:
                raise AssertionError((p.stdout+p.stderr)[-550:].decode('utf8', errors='replace'))

    def setUp(self):
        self.directory = self.folder/self._testMethodName/'临时 程序'
        self.directory.mkdir(parents=True)
        self.target = self.directory/'FlClashMonitor.exe'
        self.tool = self.directory/'RouteWatchRescue.ps1'
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
        self.kernel.CreateEventW.restype = wintypes.HANDLE
        self.kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    def exit_event(self, target):
        event = self.kernel.CreateEventW(None, False, False, upgrade_event_name(target))
        self.assertTrue(event)
        self.addCleanup(self.kernel.CloseHandle, event)
        return event

    def worker(self, target):
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(self.folder/'sleeper.exe',target)
        started, stop = target.with_suffix('.started'), target.with_suffix('.stop')
        proc = subprocess.Popen([target,started,stop], cwd=self.folder, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(proc.wait,timeout=30)
        self.addCleanup(stop.touch)
        for i in range(100):
            if started.exists():
                return proc,stop
            time.sleep(.05)
        self.fail('Test process did not start')

    def install(self, *args):
        self.log = self.directory.parent/'install.log'
        proc = subprocess.Popen([self.folder/'wait-fixture.exe','/VERYSILENT','/SUPPRESSMSGBOXES',
                                 '/SP-','/NORESTART',f'/DIR={self.directory}',f'/LOG={self.log}',*args],
                                cwd=self.folder, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(proc.wait,timeout=135)
        return proc

    def wait_for_preflight(self, setup):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self.assertIsNone(setup.poll(), 'Setup exited before the lock check')
            try:
                if b'Waiting for monitor installation files.' in self.log.read_bytes().replace(b'\0', b''):
                    return
            except (FileNotFoundError, PermissionError):
                pass
            time.sleep(.05)
        self.fail('Setup never logged the initial lock')

    def test_slow_exit_from_legacy_and_unrelated_instance(self):
        other,_ = self.worker(self.directory.parent/'unrelated'/self.target.name)
        old,stop = self.worker(self.target)
        event = self.exit_event(self.target)
        setup = self.install('/AUTORUN=1','/CLOSEAPPLICATIONS','/FORCECLOSEAPPLICATIONS')
        self.wait_for_preflight(setup)
        time.sleep(1)
        self.assertIsNone(setup.poll())
        self.assertIsNone(old.poll())
        self.assertEqual(self.kernel.WaitForSingleObject(event, 0), 258)
        stop.touch()
        self.assertEqual(setup.wait(timeout=12),0)
        self.assertEqual(old.wait(timeout=3),0)
        self.assertEqual(self.target.read_bytes(),b'upgraded')
        self.assertIsNone(other.poll())

    def test_late_event_for_manual_install_is_requested_only_once(self):
        other = self.exit_event(self.directory.parent/'unrelated'/self.target.name)
        old, stop = self.worker(self.target)
        setup = self.install()
        # The one-file loader can hold the image well before run_single starts.
        self.wait_for_preflight(setup)
        time.sleep(.75)
        self.assertIsNone(setup.poll())
        event = self.exit_event(self.target)
        self.assertEqual(self.kernel.WaitForSingleObject(event, 6000), 0)
        self.assertEqual(self.kernel.WaitForSingleObject(event, 1100), 258)
        self.assertEqual(self.kernel.WaitForSingleObject(other, 0), 258)
        stop.touch()
        self.assertEqual(old.wait(timeout=4),0)
        self.assertEqual(setup.wait(timeout=12),0)
        self.assertEqual(self.target.read_bytes(),b'upgraded')

    def test_locked_companion_defers_exit_and_all_replacement(self):
        self.tool.write_bytes(b'previous tool')
        old, stop = self.worker(self.target)
        event = self.exit_event(self.target)
        with self.tool.open('rb') as reader:  # CRT does not share DELETE
            setup = self.install()
            self.wait_for_preflight(setup)
            self.assertEqual(self.kernel.WaitForSingleObject(event, 1000), 258)
            self.assertIsNone(setup.poll())
            self.assertEqual(reader.read(), b'previous tool')
            self.assertIsNone(old.poll())
        self.assertEqual(self.kernel.WaitForSingleObject(event, 5000), 0)
        stop.touch()
        self.assertEqual(setup.wait(timeout=12), 0)
        self.assertEqual(self.tool.read_bytes(), b'upgraded')

    def test_share_delete_reader_is_not_an_exclusive_lock(self):
        self.target.write_bytes(b'old')
        open_file = self.kernel.CreateFileW
        open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        open_file.restype = wintypes.HANDLE
        handle = open_file(str(self.target), 0x80000000, 7, None, 3, 0x80, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        try:
            self.assertEqual(self.install().wait(timeout=12), 0)
            self.assertEqual(self.target.read_bytes(), b'upgraded')
        finally:
            self.kernel.CloseHandle(handle)

    def test_directory_collision_and_readonly_companion_abort_before_copy(self):
        self.target.write_bytes(b'old')
        self.tool.mkdir()
        self.assertNotEqual(self.install().wait(timeout=12), 0)
        self.assertEqual(self.target.read_bytes(), b'old')
        self.tool.rmdir()
        self.tool.write_bytes(b'old tool')
        self.addCleanup(self.tool.chmod, stat.S_IWRITE)
        self.tool.chmod(stat.S_IREAD)
        self.assertNotEqual(self.install().wait(timeout=12), 0)
        self.assertEqual(self.target.read_bytes(), b'old')
        self.assertEqual(self.tool.read_bytes(), b'old tool')

    def test_timeout_leaves_old_file_and_process_alone(self):
        old,stop = self.worker(self.target)
        setup = self.install()
        self.wait_for_preflight(setup)
        started = time.monotonic()
        self.assertNotEqual(setup.wait(timeout=85),0)
        self.assertGreater(time.monotonic() - started, 55)
        self.assertIsNone(old.poll())
        self.assertEqual(self.target.read_bytes(), (self.folder/'sleeper.exe').read_bytes())
        stop.touch()


if __name__ == '__main__':
    unittest.main()
