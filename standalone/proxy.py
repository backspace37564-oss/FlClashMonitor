"""Reversible WinINet lease. Never turn off another application's proxy."""
from contextlib import contextmanager
import ctypes
import hashlib
import msvcrt
import os
import json
from pathlib import Path
import winreg
from .sources import Problem, atomic, seal

KEY = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
NAMES = ('ProxyServer', 'ProxyOverride', 'ProxyEnable')


def launch_network_rescue():
    """Open the separate rescue tool. Returns immediately, raises Problem on launch failure."""
    import subprocess
    import sys

    script = 'RouteWatchRescue.ps1'
    if getattr(sys, 'frozen', False):
        # A portable download may have an unrelated script sitting beside it.
        path = (Path(sys._MEIPASS) / 'installer' / script if getattr(sys, '_MEIPASS', None)
                else Path(sys.executable).parent / script)
    else:
        path = Path(__file__).resolve().parents[1] / 'installer' / script
    if not path.is_file():
        raise Problem('未找到独立网络急救工具，请使用完整安装包修复安装。')
    try:
        shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        return subprocess.Popen(
            [str(shell), '-NoLogo', '-NoProfile', '-NonInteractive', '-STA', '-WindowStyle', 'Hidden',
             '-ExecutionPolicy', 'RemoteSigned', '-File', str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, cwd=shell.parent)
    except (KeyError, OSError) as exc:
        raise Problem('无法启动网络急救工具，请检查 Windows PowerShell 是否可用。') from exc


class WinInet:
    def read(self):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            snap = {}
            for name in (*NAMES, 'AutoConfigURL'):
                try:
                    snap[name] = list(winreg.QueryValueEx(key, name))
                except FileNotFoundError:
                    snap[name] = None
        return snap

    def write(self, name, data):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, access=winreg.KEY_SET_VALUE) as key:
            if data is None:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
            else:
                value, kind = data
                winreg.SetValueEx(key, name, 0, kind, value)

    def notify(self):
        change = ctypes.WinDLL('wininet').InternetSetOptionW
        for option in (39, 37):
            change(None, option, None, 0)


class Lease:
    def __init__(self, root, registry=None):
        self.path = Path(root) / 'proxy-lease.bin'
        self.registry = registry or WinInet()

    @contextmanager
    def _exclusive(self):
        # A crash guard can overlap the next startup. Recheck the generation
        # under the same cross-process lock before touching any registry key.
        with self.path.with_suffix(".lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def acquire(self, port, start_guard=None):
        with self._exclusive():
            self._acquire(port, start_guard)

    def _acquire(self, port, start_guard):
        if self.path.exists():
            raise Problem("上次会话的代理设置尚未还原，请先断开。")
        original = self.registry.read()
        if (original.get('AutoConfigURL') or [''])[0]:
            raise Problem("系统已有 PAC 自动配置，已保留。请使用本机端口。")
        if (original.get('ProxyEnable') or [0])[0]:
            raise Problem("其他应用已开启系统代理，未覆盖。请先关闭原系统代理，或使用本机端口。")
        target = {'ProxyServer': [f"127.0.0.1:{port}", winreg.REG_SZ],
                  'ProxyOverride': ["localhost;127.*;[::1];<local>", winreg.REG_SZ],
                  'ProxyEnable': [1, winreg.REG_DWORD]}
        snapshot = seal(json.dumps([original, target]).encode())
        atomic(self.path, snapshot)
        try:
            if start_guard is not None:
                start_guard(hashlib.sha256(snapshot).hexdigest())
        except Exception:
            # This callback runs before the first write. Nothing to compensate.
            self.path.unlink(missing_ok=True)
            raise
        try:
            expected = original.copy()
            for name in NAMES:
                if self.registry.read() != expected:
                    raise Problem("系统代理在连接过程中发生变化，请核对后重试。")
                self.registry.write(name, target[name])
                expected[name] = target[name]
            self.registry.notify()
            if self.registry.read() != expected:
                raise Problem("未能确认系统代理生效。")
        except Exception:
            self._release()
            raise

    def owns(self, port):
        if not self.path.exists():
            return False
        current = self.registry.read()
        return (current.get('ProxyServer') == [f"127.0.0.1:{port}", winreg.REG_SZ]
                and current.get('ProxyEnable') == [1, winreg.REG_DWORD]
                and current.get('ProxyOverride') == ["localhost;127.*;[::1];<local>", winreg.REG_SZ]
                and not (current.get('AutoConfigURL') or [''])[0])

    def release(self, expected_tag=None):
        if not self.path.exists():
            return ""
        with self._exclusive():
            return self._release(expected_tag)

    def _release(self, expected_tag=None):
        if not self.path.exists():
            return ""
        snapshot = self.path.read_bytes()
        tag = hashlib.sha256(snapshot).hexdigest()
        if expected_tag is not None and tag != expected_tag:
            return ""
        old, mine = json.loads(seal(snapshot, decrypt=True))
        changed = False
        for name in ('ProxyEnable', 'ProxyOverride', 'ProxyServer'):
            current = self.registry.read()
            # Another program may have intentionally chosen the same bypass
            # list. When the address changes, leave its entire setup intact.
            if current.get('ProxyServer') != mine['ProxyServer']:
                break
            if current.get(name) == mine[name] and old[name] != mine[name]:
                self.registry.write(name, old[name])
                changed = True
        if changed:
            self.registry.notify()
        current = self.registry.read()
        if any(current.get(k) != old[k] for k in NAMES):
            # Never discard the only encrypted original on a partial restore.
            # It must not be treated as an active lease by the next session.
            if current.get('ProxyServer') == mine['ProxyServer'] and current.get('ProxyEnable') == mine['ProxyEnable']:
                raise Problem("系统代理还未还原，请重试断开。")
            os.replace(self.path, self.path.with_name('proxy-before-'+tag[:16]+'.bin'))
            return "检测到系统代理已被其他程序修改，已保留当前设置及加密的原设置备份。"
        self.path.unlink(missing_ok=True)
        return ""
