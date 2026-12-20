"""Interactive Windows TUN startup. No service installation or persistent elevation."""
import ctypes
from ctypes import wintypes
import os
import sys

from .sources import Problem


def elevated():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def other_tun():
    """Check only a verified local FlClash controller. Never change its routing."""
    from egress_probe import _loopback_owners
    from monitor import Settings, local_controller_port
    import flclash_setup
    from .engine import Controller
    try:
        root = flclash_setup.find_client_root()
        patch = flclash_setup.read_preferences(root)[2]
        url = 'http://'+(patch.get('external-controller') or flclash_setup.CONTROLLER)
        port = local_controller_port(url)
        if not port:
            return False
        owner = _loopback_owners({port}).get(port)
        if not owner or owner not in flclash_setup._tasklist_pids().get('flclashcore.exe',set()):
            return False
        api = Controller(Settings(api=url,secret=patch.get('secret','')))
        response = api.request('GET','/configs',timeout=1.5)
        return (response.json().get('tun',{}).get('enable') is True
                and _loopback_owners({port}).get(port)==owner)
    except Exception:
        # Absence of evidence cannot be presented as verified isolation.
        return False


CONFLICT = ('FlClash 的 TUN 仍在接管流量。两套代理可能相互影响，导致测速超时。'
            '请先在 FlClash 关闭 TUN，再用独立模式复测。不会自动更改 FlClash。')


def request_restart(system):
    if not getattr(sys,'frozen',False):
        raise Problem('请使用已打包版本，或以管理员身份启动后再连接。')
    # Fixed command only. A cancelled UAC leaves all current connections intact.
    run = ctypes.WinDLL('shell32',use_last_error=True).ShellExecuteW
    run.argtypes = (wintypes.HWND,)+(wintypes.LPCWSTR,)*4+(ctypes.c_int,)
    run.restype = ctypes.c_void_p
    args = f'--tun-restart {os.getpid()} '+('system' if system else 'port')
    code = run(None,'runas',sys.executable,args,os.path.dirname(sys.executable),1)
    if not code or code <= 32:
        raise Problem('未获得 Windows 管理员授权，原连接已保留。')


def wait_parent(pid):
    from .backend import _kernel
    if not elevated() or pid <= 0 or pid == os.getpid() or pid > 0xffffffff:
        return False
    kernel = _kernel()
    handle = kernel.OpenProcess(0x00100000,False,pid)
    if not handle:
        return ctypes.get_last_error()==87  # The caller already finished closing.
    try:
        return kernel.WaitForSingleObject(handle,30000)==0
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
