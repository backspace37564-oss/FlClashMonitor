"""Reversible WinINet lease. Never turn off another application's proxy."""
from contextlib import contextmanager
import ctypes
import hashlib
import msvcrt
import os
import json
from pathlib import Path
import winreg
from file_ops import checked_bytes, file_revision, unlink_verified
from .sources import Problem, atomic, seal
from .capture_errors import CaptureProblem

KEY = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
NAMES = ('ProxyServer', 'ProxyOverride', 'ProxyEnable')
LEASE_LIMIT = 65536
MISSING_LEASE = '代理租约已消失，未修改 Windows 设置。请重新核对系统代理和 PAC。'


def lease_pending(path):
    """An inaccessible lease is a recovery case, never a request to connect."""
    try:
        return path.exists()
    except OSError:
        return True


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
        changed = change(None, 39, None, 0)
        refreshed = change(None, 37, None, 0)
        if not changed or not refreshed:
            raise OSError('Windows 未确认代理设置已刷新，请重试。')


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

    def recovery_tag(self):
        """Read a bounded, non-redirected historical lease before confirmation."""
        try:
            data = checked_bytes(self.path, LEASE_LIMIT)
        except OSError as exc:
            raise CaptureProblem('restore_pending', '无法读取历史代理租约，请核对文件权限后重试还原。') from exc
        if not data:
            raise CaptureProblem('restore_pending', '未找到可用的历史代理租约，请重新核对。')
        return hashlib.sha256(data).hexdigest()

    def restore_pending(self, expected_tag):
        with self._exclusive():
            if not expected_tag or self.recovery_tag() != expected_tag:
                raise CaptureProblem('lease_changed', '历史租约已更换，未修改系统代理。请重新核对。')
            return self._release(expected_tag, required=True)

    def acquire(self, port, start_guard=None):
        with self._exclusive():
            self._acquire(port, start_guard)

    def _acquire(self, port, start_guard):
        if self.path.exists():
            raise CaptureProblem('restore_pending', "上次会话的代理设置尚未还原，请先断开。")
        original = self.registry.read()
        if (original.get('AutoConfigURL') or [''])[0]:
            raise CaptureProblem('pac_active', "系统已有 PAC 自动配置，已保留。请使用本机端口。")
        if (original.get('ProxyEnable') or [0])[0]:
            raise CaptureProblem('external_proxy', "其他应用已开启系统代理，未覆盖。请先关闭原系统代理，或使用本机端口。")
        target = {'ProxyServer': [f"127.0.0.1:{port}", winreg.REG_SZ],
                  'ProxyOverride': ["localhost;127.*;[::1];<local>", winreg.REG_SZ],
                  'ProxyEnable': [1, winreg.REG_DWORD]}
        snapshot = seal(json.dumps([original, target]).encode())
        if len(snapshot) > LEASE_LIMIT:
            raise CaptureProblem('guard_failed', '原系统代理配置过大，无法保存完整的还原记录。请使用本机端口。')
        tag = hashlib.sha256(snapshot).hexdigest()
        atomic(self.path, snapshot)
        attempted = False
        try:
            if start_guard is not None:
                start_guard(tag)
            expected = original.copy()
            for name in NAMES:
                if self.registry.read() != expected or self.path.read_bytes() != snapshot:
                    raise CaptureProblem('lease_changed', "系统代理在连接过程中发生变化，请核对后重试。")
                # A failed call may already have reached the registry.
                attempted = True
                self.registry.write(name, target[name])
                expected[name] = target[name]
            self.registry.notify()
            if self.registry.read() != expected or self.path.read_bytes() != snapshot:
                raise CaptureProblem('proxy_unknown', "未能确认系统代理生效。")
        except Exception:
            if attempted:
                self._release(tag)
            elif self.path.exists() and self.path.read_bytes() == snapshot:
                self.path.unlink(missing_ok=True)
            raise

    def owns(self, port):
        if not self.path.exists():
            return False
        current = self.registry.read()
        return (current.get('ProxyServer') == [f"127.0.0.1:{port}", winreg.REG_SZ]
                and current.get('ProxyEnable') == [1, winreg.REG_DWORD]
                and current.get('ProxyOverride') == ["localhost;127.*;[::1];<local>", winreg.REG_SZ]
                and not (current.get('AutoConfigURL') or [''])[0])

    def release(self, expected_tag=None, *, resume_if=None):
        self.last_restored = None
        if not lease_pending(self.path):
            return MISSING_LEASE if expected_tag is not None else ""
        with self._exclusive():
            return self._release(expected_tag, resume_if=resume_if)

    def _release(self, expected_tag=None, *, resume_if=None, required=False):
        is_path = isinstance(self.path, (str, bytes, os.PathLike))
        revision = file_revision(self.path) if is_path else None
        snapshot = (checked_bytes(self.path, LEASE_LIMIT) if is_path
                    else (self.path.read_bytes() if self.path.exists() else None))
        if snapshot is None:
            if required:
                raise CaptureProblem('lease_changed', '历史租约已消失，请重新核对系统代理。')
            return MISSING_LEASE if expected_tag is not None else ""
        tag = hashlib.sha256(snapshot).hexdigest()
        if expected_tag is not None and tag != expected_tag:
            if required:
                raise CaptureProblem('lease_changed', '历史租约已变化，已保留当前设置。')
            return ""
        old, mine = json.loads(seal(snapshot, decrypt=True))

        def same_lease():
            if not is_path:
                return self.path.exists() and self.path.read_bytes() == snapshot
            return (file_revision(self.path) == revision
                    and checked_bytes(self.path, LEASE_LIMIT) == snapshot)
        # Only a live transfer to TUN can undo a partially completed release.
        # Disconnect, crash recovery and startup must never re-enable the proxy.
        expected = {**old, **mine} if resume_if is not None else None
        written = []
        attempted = False
        try:
            for name in reversed(NAMES):
                current = self.registry.read()
                if expected is None:
                    if current.get('ProxyServer') != mine['ProxyServer']:
                        break
                    prefixes = [
                        {**old, **{k: mine[k] for k in NAMES[:i]}}
                        for i in range(len(NAMES) + 1)
                    ]
                    disabled = old.get('ProxyEnable') if old.get('ProxyEnable') is not None else [0, winreg.REG_DWORD]
                    allowed = list(prefixes) + [
                        {**snap, 'ProxyEnable': disabled}
                        for snap in prefixes
                    ] + [
                        {**snap, 'ProxyEnable': [0, winreg.REG_DWORD]}
                        for snap in prefixes
                    ]
                    if current not in allowed:
                        raise CaptureProblem('lease_changed',
                            "系统代理或 PAC 已变化，已保留现状及原租约。请核对 Windows 代理设置后重试。"
                        )
                    expected = current.copy()
                if current != expected or not same_lease():
                    raise CaptureProblem('lease_changed', "切换时系统代理已变化，已停止修改。")
                # A replacement server may share our bypass list. Leave both intact.
                if current.get('ProxyServer') != mine['ProxyServer']:
                    break
                if current.get(name) == mine[name] and old[name] != mine[name]:
                    attempted = True
                    self.registry.write(name, old[name])
                    written.append(name)
                    expected[name] = old[name]
        except (OSError, CaptureProblem) as exc:
            # Undo only acknowledged writes under the same lease lock. If a write
            # actually succeeded but lost its reply, the expected snapshot differs.
            if attempted:
                try:
                    if isinstance(exc, OSError) and resume_if is not None:
                        for name in reversed(written):
                            # The TUN peer or PAC can change between restoring
                            # the bypass list and re-enabling the listener.
                            if (self.registry.read() != expected or not same_lease()
                                    or not resume_if() or not same_lease()
                                    or self.registry.read() != expected):
                                break
                            self.registry.write(name, mine[name])
                            expected[name] = mine[name]
                finally:
                    self.registry.notify()
            raise
        # A previous release may have restored the keys but failed to notify
        # WinINet. Retry just the notification without re-enabling the proxy.
        if written or current == old:
            self.registry.notify()
        current = self.registry.read()
        if not same_lease():
            raise CaptureProblem('lease_changed', '代理租约已变化，已保留新记录。请重新核对。')
        # WinInet represents an absent value as None. Compare the complete
        # typed snapshot, including a missing versus empty AutoConfigURL.
        if current != old:
            # Never discard the only encrypted original on a partial restore.
            # It must not be treated as an active lease by the next session.
            if current.get('ProxyServer') == mine['ProxyServer'] and current.get('ProxyEnable') == mine['ProxyEnable']:
                raise CaptureProblem('restore_pending', "系统代理还未还原，请重试断开。")
            backup = self.path.with_name('proxy-before-'+tag[:16]+'.bin')
            if backup.exists() or not same_lease():
                raise CaptureProblem('lease_changed', '代理备份或租约已变化，请重新核对。')
            self.path.rename(backup)
            return "检测到系统代理或 PAC 已被其他程序修改，已保留当前设置及加密的原设置备份。"
        if is_path:
            unlink_verified(self.path, revision, snapshot)
        else:
            self.path.unlink(missing_ok=True)
        self.last_restored = (tag, hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest())
        return ""
