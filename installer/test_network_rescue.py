"""Offline Windows PowerShell 5.1 tests. No UI, TCP tables, process search or WinINet access."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from standalone.capture_center import _record
from standalone.proxy import Lease, launch_network_rescue
from standalone.sources import Problem, seal

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'installer' / 'RouteWatchRescue.ps1'


class RescueLaunch(unittest.TestCase):
    def test_source_and_installed_launch_do_not_require_the_main_executable(self):
        with patch('subprocess.Popen') as launch:
            self.assertIs(launch_network_rescue(), launch.return_value)
            command = launch.call_args.args[0]
            self.assertEqual(Path(command[-1]), SCRIPT)
            self.assertEqual(Path(command[0]).name, 'powershell.exe')
            self.assertEqual(launch.call_args.kwargs['creationflags'], subprocess.CREATE_NO_WINDOW)
            self.assertIn('-NoProfile', command)
            self.assertNotIn('Bypass', command)
            with patch.object(sys, 'frozen', True, create=True), \
                    patch.object(sys, 'executable', str(SCRIPT.parent / 'unused.exe')):
                launch_network_rescue()
                self.assertEqual(launch.call_args.args[0], command)
            with patch.object(sys, 'frozen', True, create=True), \
                    patch.object(sys, '_MEIPASS', str(ROOT), create=True), \
                    patch.object(sys, 'executable', str(ROOT / 'unused.exe')):
                launch_network_rescue()
                self.assertEqual(launch.call_args.args[0], command)

    def test_missing_tool_does_not_start_a_fallback_process(self):
        with patch.object(Path, 'is_file', return_value=False), patch('subprocess.Popen') as launch:
            with self.assertRaises(Problem):
                launch_network_rescue()
            launch.assert_not_called()

    def test_installer_shortcut_and_session_names(self):
        source = SCRIPT.read_text('utf-8-sig')
        self.assertTrue(SCRIPT.read_bytes().startswith(b'\xef\xbb\xbf'))
        self.assertIn('MessageBoxDefaultButton.Button2', source)
        self.assertIn('MessageBoxButtons.YesNo', source)
        iss = (SCRIPT.parent / 'FlClashMonitor.iss').read_text('utf-8-sig')
        self.assertIn('Source: "RouteWatchRescue.ps1"; DestDir: "{app}"', iss)
        shortcut = next(s for s in iss.splitlines() if '网络急救工具"; Filename:' in s)
        self.assertIn('powershell.exe', shortcut)
        self.assertIn('-File ""{app}\\RouteWatchRescue.ps1""', shortcut)
        self.assertNotIn('MyAppExeName', shortcut)
        for name, filename in [(r'Local\FlClashMonitor.Show.3E438C16', 'main.py'),
                               (r'Local\RouteWatchDesktop.4.5ED8409', 'standalone/desktop.py')]:
            self.assertIn(name, source)
            self.assertIn(name, (ROOT / filename).read_text('utf-8-sig'))


# Compile the actual embedded C# in memory, adding a fake adapter in that assembly.
# The parser reads a literal. No script entry point, dialog or machine probe runs.
COMPILE = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:RW_TEST_SCRIPT, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw $errors[0].Message }
$source = $ast.Find({ param($node)
    $node -is [System.Management.Automation.Language.StringConstantExpressionAst] -and
    $node.StringConstantType -eq 'SingleQuotedHereString'
}, $true).Value
if (-not $source) { throw 'Missing C# literal' }
$tests = [IO.File]::ReadAllText($env:RW_TEST_CS)
Add-Type -TypeDefinition ($source + [Environment]::NewLine + $tests) -Language CSharp -ReferencedAssemblies @(
    'System.dll', 'System.Core.dll', 'System.Security.dll', 'System.Web.Extensions.dll',
    'System.Drawing.dll', 'System.Windows.Forms.dll'
)
[RouteWatchRescue.Offline]::Run($env:RW_TEST_DATA)
"""

SCENARIOS = r"""
namespace RouteWatchRescue {
    internal sealed class Memory : ILocal, IDisposable {
        public byte[] Data;
        public bool Classic, Both, Busy, Unknown, FailLock, Locked, Retired, Lost, Revive;
        public bool? Pending = false;
        public int Writes, Notifications, Sessions;
        public Proxy Current = new Proxy {
            Server = "127.0.0.1:28371", Enabled = 1, Bypass = "localhost;127.*;[::1];<local>"
        };
        public Dictionary<int,PortState> Sockets = new Dictionary<int,PortState>();
        public Memory(byte[] data) { Data = data; }
        public bool HandoffPending() {
            if (Pending == null) throw new IOException("PRIVATE");
            return Pending.Value;
        }
        public byte[] Lease(bool classic) { return Both || classic == Classic ? Data : null; }
        public byte[] Unseal(byte[] data) { return new WindowsLocal().Unseal(data); }
        public bool Active() {
            Sessions++;
            return Busy || (Revive && Sessions >= 3);
        }
        public Dictionary<int,PortState> Ports() {
            if (Unknown) throw new IOException("PRIVATE");
            return Sockets;
        }
        public Proxy Read() { return Current.Copy(); }
        public IDisposable Lock(bool classic) {
            if (FailLock || classic != Classic) throw new IOException("PRIVATE");
            Locked = true;
            return this;
        }
        public void Dispose() { Locked = false; }
        public void Write(string key, object value) {
            Writes++;
            if (!Locked) throw new Exception();
            if (key == "ProxyEnable" && Writes == 1) Current.Enabled = (int?)value;
            else if (key == "ProxyOverride" && Writes == 2) Current.Bypass = (string)value;
            else if (key == "ProxyServer" && Writes == 3) Current.Server = (string)value;
            else throw new Exception();
            if (Lost) Current.Pac = "https://PRIVATE.invalid/file.pac";
        }
        public void Notify() { Notifications++; }
        public void Retire(bool classic) { Retired = Locked && Classic == classic; }
    }

    public static class Offline {
        static void Expect(bool ok, string test) {
            if (!ok) throw new Exception("FAILED " + test);
        }
        static void Refused(Memory local, string test) {
            var check = Rescue.Inspect(local);
            Expect(check.Permit == null && !check.Report.Contains("PRIVATE"), test);
            Rescue.Restore(local, check, true);
            Expect(local.Writes == 0 && local.Notifications == 0 && !local.Retired, test);
        }
        public static void Run(string root) {
            Expect(Environment.GetEnvironmentVariable("LOCALAPPDATA") == root, "isolated profile");
            var files = new WindowsLocal();
            byte[] data = File.ReadAllBytes(Path.Combine(root, "RouteWatch", "proxy-lease.bin"));
            Expect(files.Lease(false).SequenceEqual(data) && files.Lease(true) == null, "lease location");
            bool collision = false;
            try { using (files.Lock(false)) { } }
            catch (IOException ex) { collision = (ex.HResult & 65535) == 33; }
            Expect(collision, "another process holds Lease._exclusive");
            Console.WriteLine("lock-ok");

            Expect(!files.HandoffPending(), "archived handoff ignored");
            string pathToRecord = Path.Combine(root, "RouteWatch", "capture-handoff.bin");
            using (var record = File.Open(pathToRecord, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                record.WriteByte(42);
                Expect(files.HandoffPending(), "metadata only, even for locked or malformed record");
            }
            foreach (bool? pending in new bool?[] { true, null }) {
                var off = new Memory(null) { Pending = pending };
                off.Current.Enabled = 0;
                var notice = Rescue.Inspect(off);
                Expect(notice.Permit == null && notice.Message.Contains("交接")
                       && notice.Report.Contains("外部 TUN") && notice.Report.Contains("接管中心")
                       && notice.Report.Contains("重新核对") && notice.Report.Contains("还给 FlClash")
                       && notice.Report.Contains(pending == true ? "待核对" : "未知")
                       && !notice.Report.Contains("PRIVATE") && !notice.Report.Contains("capture-handoff"),
                       "handoff visible without active proxy or lease");
                Refused(new Memory(data) { Pending = pending }, "handoff keeps lease intact");
                Refused(new Memory(data) { Pending = pending, Classic = true }, "shared Windows settings");
            }
            Console.WriteLine("handoff-ok");
            foreach (var path in Directory.GetFiles(root, "invalid*.bin"))
                Refused(new Memory(File.ReadAllBytes(path)), "malformed backup");
            Refused(new Memory(null), "missing lease");
            Refused(new Memory(new byte[] {1,2,3}), "undecryptable");
            Refused(new Memory(data) { Both = true }, "dual ownership");
            Refused(new Memory(data) { Busy = true }, "active monitor");
            Refused(new Memory(data) { Unknown = true }, "unknown TCP state");
            foreach (var state in new[] { PortState.Listening, PortState.Connected }) {
                var occupied = new Memory(data);
                occupied.Sockets[28371] = state;
                Refused(occupied, "occupied endpoint");
            }
            foreach (var change in new Action<Proxy>[] {
                p => p.Pac = "https://PRIVATE.invalid/",
                p => p.Pac = "",
                p => p.Server = "127.0.0.1:17899",
                p => p.Bypass = "PRIVATE",
                p => p.Enabled = 0,
                p => p.Server = "PRIVATE.invalid:1234"
            }) {
                var other = new Memory(data);
                change(other.Current);
                Refused(other, "registry mismatch");
            }
            Console.WriteLine("ownership-ok");

            foreach (var change in new Action<Memory>[] {
                m => m.Data = File.ReadAllBytes(Path.Combine(root, "new-generation.bin")),
                m => m.Pending = true,
                m => m.Pending = null,
                m => m.Classic = true,
                m => m.Current.Bypass = "PRIVATE",
                m => m.Sockets[28371] = PortState.Listening,
                m => m.FailLock = true,
                m => m.Revive = true,
                m => m.Unknown = true
            }) {
                var race = new Memory(data);
                var check = Rescue.Inspect(race);
                Expect(check.Permit != null, "precondition");
                change(race);
                string note = Rescue.Restore(race, check, true);
                Expect(!note.Contains("PRIVATE") && race.Writes == 0 && !race.Locked
                       && !race.Retired && race.Notifications == 0, "confirmation race");
            }
            var partial = new Memory(data) { Lost = true };
            Rescue.Restore(partial, Rescue.Inspect(partial), true);
            Expect(partial.Writes == 1 && !partial.Retired && !partial.Locked
                   && partial.Current.Pac.Contains("PRIVATE") && partial.Notifications == 1, "mid-restore drift");
            Console.WriteLine("races-ok");

            foreach (bool classic in new[] { false, true }) {
                var local = new Memory(data) { Classic = classic };
                local.Sockets[17891] = PortState.Listening;
                var check = Rescue.Inspect(local);
                Expect(check.Permit != null && !check.Report.Contains("PRIVATE")
                       && check.Report.Contains("未发现记录") && !check.Report.Contains("还给 FlClash")
                       && check.Report.Contains("28371") && check.Report.Contains("17891"), "sanitized review");
                Rescue.Restore(local, check, false);
                Expect(local.Writes == 0 && !local.Retired, "cancel");
                Rescue.Restore(local, check, true);
                Expect(!local.Locked && local.Writes == 3 && local.Retired && local.Notifications == 1
                       && local.Current.Enabled == 0 && local.Current.Server == "PRIVATE.invalid:80"
                       && local.Current.Bypass == null && local.Current.Pac == null, "restore");
                Rescue.Restore(local, check, true);
                Expect(local.Writes == 3, "one use only");
            }
            Console.WriteLine("restore-ok");
        }
    }
}
"""


class InMemoryRegistry:
    def __init__(self):
        self.values = {'ProxyEnable': [0, 4], 'ProxyServer': ['PRIVATE.invalid:80', 1],
                       'ProxyOverride': None, 'AutoConfigURL': None}

    def read(self):
        return copy.deepcopy(self.values)

    def write(self, name, value):
        self.values[name] = value

    def notify(self):
        pass


class RescueCompatibility(unittest.TestCase):
    def test_embedded_windows_code_with_python_lease_and_memory_only_adapters(self):
        work = ROOT / 'work'
        work.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='rescue-offline-', dir=work) as directory:
            root = Path(directory)
            (root / 'RouteWatch').mkdir()
            record = _record(SimpleNamespace(root=root / 'RouteWatch'))
            archived = record.with_name('capture-archived-0123456789abcdef.bin')
            archived.write_bytes(b'PRIVATE')
            lease = Lease(root / 'RouteWatch', InMemoryRegistry())
            lease.acquire(28371)
            pair = json.loads(seal(lease.path.read_bytes(), decrypt=True))
            (root / 'new-generation.bin').write_bytes(seal(json.dumps(pair).encode()))
            for i, (index, key, value) in enumerate([
                (1, 'ProxyServer', ['127.0.0.1:65536', 1]),
                (1, 'ProxyServer', ['PRIVATE.invalid:28371', 1]),
                (1, 'ProxyOverride', ['PRIVATE', 1]),
                (1, 'ProxyEnable', [1, 1]),
                (0, 'ProxyEnable', [1, 4]),
                (0, 'AutoConfigURL', ['PRIVATE', 1]),
                (0, 'ProxyServer', ['PRIVATE', 2]),
                (0, 'Unknown', None),
            ]):
                bad = copy.deepcopy(pair)
                bad[index][key] = value
                (root / f'invalid{i}.bin').write_bytes(seal(json.dumps(bad).encode()))
            cases = root / 'Offline.cs'
            cases.write_text(SCENARIOS, encoding='utf-8')
            env = dict(os.environ, TEMP=directory, TMP=directory, LOCALAPPDATA=directory,
                       RW_TEST_SCRIPT=str(SCRIPT), RW_TEST_CS=str(cases), RW_TEST_DATA=directory)
            powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
            with lease._exclusive():
                result = subprocess.run([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive',
                                         '-Command', COMPILE], env=env, cwd=root, stdin=subprocess.DEVNULL,
                                        creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace')[:1500])
            self.assertEqual(result.stdout.split(), [b'lock-ok', b'handoff-ok', b'ownership-ok', b'races-ok', b'restore-ok'])
            self.assertEqual(record.read_bytes(), b'*')
            self.assertEqual(archived.read_bytes(), b'PRIVATE')


if __name__ == '__main__':
    unittest.main()
