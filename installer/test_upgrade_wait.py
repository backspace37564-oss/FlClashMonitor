"""Run the production Inno preflight against temporary, non-interactive fixtures only."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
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
RestartApplications=no
OutputDir=.
OutputBaseFilename=wait-fixture
[Files]
Source: "new.txt"; DestDir: "{app}"; DestName: "{#MyAppExeName}"; Flags: ignoreversion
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
        for(int i=0; i<500 && !File.Exists(args[1]); i++) Thread.Sleep(50);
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
        csc = Path(os.environ['SystemRoot'])/'Microsoft.NET/Framework/v4.0.30319/csc.exe'
        (cls.folder/'fixture.iss').write_text(INI, encoding='utf-8-sig')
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
        self.addCleanup(proc.wait,timeout=75)
        return proc

    def test_slow_exit_from_legacy_and_unrelated_instance(self):
        other,_ = self.worker(self.directory.parent/'unrelated'/self.target.name)
        old,stop = self.worker(self.target)
        setup = self.install('/AUTORUN=1','/CLOSEAPPLICATIONS')
        time.sleep(3)
        self.assertIsNone(setup.poll())
        self.assertIsNone(old.poll())
        stop.touch()
        self.assertEqual(setup.wait(timeout=12),0)
        self.assertEqual(old.wait(timeout=3),0)
        self.assertEqual(self.target.read_bytes(),b'upgraded')
        self.assertIsNone(other.poll())

    def test_event_for_manual_install(self):
        kernel = ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateEventW.argtypes = (wintypes.LPVOID,wintypes.BOOL,wintypes.BOOL,wintypes.LPCWSTR)
        kernel.CreateEventW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE,wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        event = kernel.CreateEventW(None,False,False,upgrade_event_name(self.target))
        self.assertTrue(event)
        self.addCleanup(kernel.CloseHandle,event)
        old,stop = self.worker(self.target)
        setup = self.install()
        result = kernel.WaitForSingleObject(event,6000)
        stop.touch()
        self.assertEqual(result,0)
        self.assertEqual(old.wait(timeout=4),0)
        self.assertEqual(setup.wait(timeout=12),0)
        self.assertEqual(self.target.read_bytes(),b'upgraded')

    def test_timeout_leaves_old_file_and_process_alone(self):
        old,stop = self.worker(self.target)
        setup = self.install()
        self.assertNotEqual(setup.wait(timeout=17),0)
        self.assertIsNone(old.poll())
        self.assertEqual(self.target.read_bytes(), (self.folder/'sleeper.exe').read_bytes())
        stop.touch()


if __name__ == '__main__':
    unittest.main()
