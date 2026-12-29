"""Interactive Windows TUN startup. No service installation or persistent elevation."""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import hashlib
import json
import os
import sys
import time

from .sources import Problem
from .capture_errors import CaptureProblem, failure_state


def elevated():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


@dataclass(frozen=True)
class FlClash:
    """Identity of one local runtime, without its controller credential."""
    pid: int = 0
    control: int = 0
    tun: bool | None = False
    ports: tuple = ()
    verified: tuple = ()
    identity: str = field(default='', repr=False)
    born: int = field(default=0, repr=False)
    service_owned: bool = False
    check_state: str = field(default='', compare=False)

    @property
    def can_modify(self):
        return not self.service_owned or (self.born > 0 and not self.check_state)


_CORE_NAMES = ('flclashcore.exe', 'flclash-core.exe')


def _core_pid(tasks):
    """Return zero for a confirmed absence. Reject partial or ambiguous snapshots."""
    if not isinstance(tasks, dict) or not tasks:
        raise ValueError
    pid = 0
    for name in _CORE_NAMES:
        if name in tasks:
            if pid or len(tasks[name]) != 1:
                raise ValueError
            pid, = tasks[name]
            if type(pid) is not int or not 0 < pid < 2**32:
                raise ValueError
    return pid


def _created(pid):
    """Do not confuse a reused PID with the process the user confirmed."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _read_configs(api, control, timeout):
    reply = api.request('GET', '/configs', timeout=timeout)
    if reply.status_code != 200:
        raise ValueError
    data = reply.json()
    tun = data.get('tun') if isinstance(data, dict) else None
    enabled = tun.get('enable') if isinstance(tun, dict) else None
    if type(enabled) is not bool:
        raise ValueError
    ports = set()
    for key in ('mixed-port', 'port'):
        value = data.get(key, 0)  # Zero means that listener is disabled.
        if type(value) is not int or not 0 <= value <= 65535 or value == control:
            raise ValueError
        if value:
            ports.add(value)
    return enabled, tuple(sorted(ports))


def _runtime():
    from egress_probe import _loopback_owners
    from monitor import Settings, local_controller_port
    import flclash_setup
    from .engine import Controller
    tasks = flclash_setup._tasklist_pids()
    try:
        pid = _core_pid(tasks)
    except ValueError:
        raise CaptureProblem('external_owner', UNKNOWN) from None
    if not pid:
        return FlClash(), None
    exe = flclash_setup.find_executable()
    if not exe:
        raise CaptureProblem('external_owner', UNKNOWN)
    denied = False
    try:
        born = _created(pid)
        if type(born) is not int or born <= 0:
            raise ValueError
    except OSError as exc:
        denied = isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) == 5
        born = 0
    path = flclash_setup._process_path(pid)
    # Never downgrade a known wrong image to the protected-service path.
    if path is not None and (path.name.casefold() not in _CORE_NAMES
                             or not path.is_relative_to(exe.resolve().parent)):
        raise CaptureProblem('external_owner', UNKNOWN)
    service = not born or path is None
    helper = False
    if service:
        def companion(name):
            return any(type(other) is int and 0 < other < 2**32 and other != pid
                       for other in tasks.get(name, ()))
        helper = companion('flclashhelperservice.exe')
        if not exe.is_file() or not (helper or companion('flclash.exe')):
            raise CaptureProblem('external_owner', UNKNOWN)
    root = flclash_setup.find_client_root()
    _, config, patch = flclash_setup.read_preferences(root)
    address = patch.get('external-controller') or ('' if service else flclash_setup.CONTROLLER)
    port = local_controller_port('http://' + address)
    secret = patch.get('secret')
    if (not root or not isinstance(secret, str) or not secret.strip()
            or not port or address not in (f'127.0.0.1:{port}', f'localhost:{port}')
            or _loopback_owners({port}).get(port) != pid or (born and _created(pid) != born)):
        raise CaptureProblem('external_owner', UNKNOWN)
    api = Controller(Settings(api=f'http://127.0.0.1:{port}', secret=secret))
    enabled, ports = _read_configs(api, port, 1.5)
    owners = _loopback_owners({port, *ports})
    if owners.get(port) != pid:
        raise CaptureProblem('external_owner', UNKNOWN)
    if service:
        again = flclash_setup._tasklist_pids()
        if (not ports or _core_pid(again) != pid or (born and _created(pid) != born)
                or tasks.get('flclashhelperservice.exe') != again.get('flclashhelperservice.exe')):
            raise CaptureProblem('external_owner', UNKNOWN)
        process = ('service', pid, born)
    else:
        if _created(pid) != born:
            raise CaptureProblem('external_owner', UNKNOWN)
        process = (str(path), pid, born)
    stamp = (*process, port, str(root), config.get('currentProfileId'), secret, ports)
    identity = hashlib.sha256(json.dumps(stamp).encode()).hexdigest()
    verified = tuple(p for p in ports if owners.get(p) == pid)
    state = ('capture_denied' if denied else 'external_owner') if service and (not born or not helper) else ''
    return FlClash(pid, port, enabled, ports, verified, identity, born, service_owned=service,
                   check_state=state), api


def inspect_flclash():
    try:
        return _runtime()[0]
    except Exception as exc:
        return FlClash(tun=None, check_state=failure_state(exc, 'external_unknown'))


def other_tun():
    return inspect_flclash().tun


def verify_listeners(peer):
    """Recheck both endpoints after any intervening local controller reads."""
    from egress_probe import _loopback_owners
    import flclash_setup
    ports = {peer.control, *peer.ports}
    try:
        owners = _loopback_owners(ports)
        if not peer.pid or not owners or any(owners.get(p) != peer.pid for p in ports):
            raise ValueError
        if peer.service_owned:
            tasks = flclash_setup._tasklist_pids()
            if (_core_pid(tasks) != peer.pid or not peer.can_modify
                    or not any(type(p) is int and p > 0 and p != peer.pid
                               for p in tasks.get('flclashhelperservice.exe', ()))):
                raise ValueError
        if not peer.born or _created(peer.pid) != peer.born:
            raise ValueError
    except (OSError, TypeError, ValueError, flclash_setup.SetupError):
        raise CaptureProblem('external_owner', 'FlClash 进程或端口已变化，请重新核对。') from None


def _switch_external(expected, enabled, check):
    """One runtime-only PATCH. Never retry a lost response or edit preferences."""
    try:
        current, api = _runtime()
        if (not api or not current.identity or current != expected or current.ports != current.verified
                or not current.can_modify or not (current.service_owned or elevated())
                or type(enabled) is not bool or current.tun is None or current.tun == enabled):
            raise CaptureProblem('capture_changed', 'FlClash 状态已变化，请重新核对。')
        check()
        verify_listeners(current)
        api.request('PATCH', '/configs', json={'tun': {'enable': enabled}}, timeout=4)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            verify_listeners(current)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError
            actual, ports = _read_configs(api, current.control, min(1.5, remaining))
            verify_listeners(current)
            if ports != current.ports:
                raise ValueError
            if actual is enabled:
                return
            time.sleep(min(.15, max(0, deadline - time.monotonic())))
        raise ValueError
    except Exception as exc:
        raise CaptureProblem(failure_state(exc, 'external_write'),
                             'FlClash TUN 操作未确认，已停止交接。请重新检测。') from None


UNKNOWN = '无法确认 FlClash 内核或 TUN 归属。请在接管中心点「重新核对」。'


CONFLICT = '检测到外部 TUN（FlClash）。可在接管中心核对后选择保留或交接，也可在 FlClash 关闭 TUN 后复测。'


def request_restart(system):
    if not getattr(sys,'frozen',False):
        raise CaptureProblem('admin_required', '请使用已打包版本，或以管理员身份启动后再连接。')
    # Fixed command only. A cancelled UAC leaves all current connections intact.
    run = ctypes.WinDLL('shell32',use_last_error=True).ShellExecuteW
    run.argtypes = (wintypes.HWND,)+(wintypes.LPCWSTR,)*4+(ctypes.c_int,)
    run.restype = ctypes.c_void_p
    args = f'--tun-restart {os.getpid()} '+('system' if system else 'port')
    # The elevated instance must be in the same user profile and able to
    # decrypt the challenge. Do not release the old lease just for ShellExecute.
    from .backend import _kernel
    from .mode import data_dir
    from .sources import atomic, seal
    import secrets
    kernel = _kernel()
    token = secrets.token_hex(24)
    path = data_dir()/f'tun-resume-{os.getpid()}.bin'
    handle = kernel.CreateEventW(None, True, False, _handoff_event(token))
    if not handle:
        raise CaptureProblem('uac_unknown', '未能建立授权交接，原连接已保留。')
    commit = kernel.CreateEventW(None, True, False, _handoff_event(token) + '.Commit')
    if not commit:
        kernel.CloseHandle(handle)
        raise CaptureProblem('uac_unknown', '无法建立重启确认，原连接已保留。')
    try:
        atomic(path,seal(token.encode()))
        code = run(None,'runas',sys.executable,args,os.path.dirname(sys.executable),1)
        if not code or code <= 32:
            raise CaptureProblem('uac_declined', '未获得 Windows 管理员授权，原连接已保留。')
        if kernel.WaitForSingleObject(handle,15000) != 0:
            raise CaptureProblem('uac_unknown', '未收到同一 Windows 账户的授权回执，原连接已保留。')
        # Acknowledging UAC is not permission to reconnect. The main thread
        # must separately commit the shutdown after all exit guards pass.
        decision = RestartDecision(kernel, commit)
        commit = None
        return decision
    finally:
        if commit:
            kernel.CloseHandle(commit)
        kernel.CloseHandle(handle)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


class RestartDecision:
    def __init__(self, kernel, handle):
        self.kernel, self.handle = kernel, handle

    def finish(self, accepted):
        handle, self.handle = self.handle, None
        if handle:
            try:
                if accepted is True:
                    self.kernel.SetEvent(handle)
            finally:
                self.kernel.CloseHandle(handle)


def _handoff_event(token):
    return 'Local\\RouteWatch.TunReady.' + token


def wait_parent(pid):
    from .backend import _kernel
    if not elevated() or pid <= 0 or pid == os.getpid() or pid > 0xffffffff:
        return False
    kernel = _kernel()
    handle = kernel.OpenProcess(0x00100000,False,pid)
    if not handle:
        return False
    from .mode import data_dir, independent_selected
    from .sources import seal
    import re
    try:
        if not independent_selected():
            return False
        path = data_dir()/f'tun-resume-{pid}.bin'
        with path.open('rb') as source:
            challenge = source.read(4097)
        if len(challenge)>4096:
            return False
        token = seal(challenge,decrypt=True).decode('ascii')
        if not re.fullmatch('[0-9a-f]{48}',token):
            return False
        ready = kernel.OpenEventW(2,False,_handoff_event(token))
        if not ready:
            return False
        commit = kernel.OpenEventW(0x00100000,False,_handoff_event(token) + '.Commit')
        try:
            if not commit or not kernel.SetEvent(ready):
                return False
            # A declined shutdown followed by an unrelated exit must not
            # resurrect this privileged instance.
            return (kernel.WaitForSingleObject(handle,30000) == 0 and
                    kernel.WaitForSingleObject(commit,0) == 0)
        finally:
            if commit:
                kernel.CloseHandle(commit)
            kernel.CloseHandle(ready)
    except (OSError,ValueError,Problem):
        return False
    finally:
        kernel.CloseHandle(handle)


def failure_message(folder):
    """Only return fixed messages. Never put private core log lines in the UI."""
    try:
        with (folder/'mihomo.log').open('rb') as log:
            log.seek(max(0,log.seek(0,2)-16384))
            errors = [x.lower() for x in log.read().splitlines() if b'tun listening error' in x.lower()]
        last = errors[-1] if errors else b''
    except OSError:
        last = b''
    if b'access is denied' in last or b'permission denied' in last:
        return 'Windows 拒绝创建虚拟网卡。请确认管理员权限和驱动安装权限。'
    if b'already exists' in last or b'in use' in last:
        return '虚拟网卡名称或路由已被占用。请检查其他代理的 TUN。'
    if b'wintun' in last or b'driver' in last:
        return 'Windows 虚拟网卡驱动加载失败。请检查驱动权限或系统拦截记录。'
    return '内核未确认 TUN 开启，请检查其他虚拟网卡、管理员权限与驱动。'
