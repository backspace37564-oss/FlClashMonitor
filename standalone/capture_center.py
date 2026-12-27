"""Snapshot and reversible handoff for the independent Windows client.

Run on a worker. A snapshot describes the confirmation dialog, never permission
to skip a live check. No PAC, remote proxy, preference or process management.
"""
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import hashlib
import json
import re
import time
import winreg

from file_ops import atomic_write
from . import windows_tun
from .proxy import KEY, LEASE_LIMIT, WinInet
from .sources import Problem, seal


CHANGED = '确认期间接管状态或端口归属已变化，请重新检测。'
PENDING = '交接记录已保留。请在接管中心重新检测，再尝试还给 FlClash。'

# Only a new, explicitly confirmed TUN transaction can set this. An existing
# journal (including one from a previous process) never grants permission.
_tun_commit = ContextVar('tun_commit', default=None)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _writable():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, access=winreg.KEY_SET_VALUE):
            return True
    except OSError:
        return False


def _record(backend):
    return backend.root / 'capture-handoff.bin'


def _tag(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(LEASE_LIMIT + 1)
        return hashlib.sha256(data).hexdigest() if len(data) <= LEASE_LIMIT else 'invalid'
    except FileNotFoundError:
        return ''
    except OSError:
        return 'invalid'


def _manual_port(raw):
    row = raw.get('ProxyServer')
    if not row or row[1] != winreg.REG_SZ or not isinstance(row[0], str):
        return 0
    match = re.fullmatch(r'(?:127\.0\.0\.1|localhost):([1-9][0-9]{0,4})', row[0], re.I)
    return int(match[1]) if match and int(match[1]) <= 65535 else 0


@dataclass(frozen=True)
class CaptureState:
    external: windows_tun.FlClash
    port: int
    owned: bool
    tun: bool | None
    proxy: str
    proxy_port: int
    pac: bool | None
    admin: bool
    writable: bool
    session: int = field(repr=False)
    registry: str = field(repr=False)
    lease: str = field(repr=False)
    record: str = field(repr=False)
    observed: float = field(default_factory=time.monotonic, compare=False)

    @property
    def blocker(self):
        if self.record:
            return '已有交接记录，可选择还给 FlClash。'
        if self.pac is not False:
            return '有 PAC 或无法核对 PAC，保留原设置。'
        if self.proxy not in ('off', 'flclash', 'ours'):
            return '系统代理归属未确认，不能交接。'
        if self.external.tun is None:
            return windows_tun.UNKNOWN
        if not self.external.identity or not (self.external.tun or self.proxy == 'flclash'):
            return '未发现需要交接的 FlClash 流量。'
        if self.lease or self.tun:
            return '请先切到仅本机端口。'
        if self.external.ports != self.external.verified:
            return 'FlClash 的代理端口归属未核实，不能交接。'
        if self.external.tun and not (self.admin or self.external.service_owned):
            return '交接 TUN 需管理员权限，也可先在 FlClash 关闭 TUN。'
        if not self.writable:
            return '当前账户无权修改 Windows 系统代理。'
        if not self.owned or self.tun is not False:
            return '请先仅开本机端口并核对归属。'
        return ''

    @property
    def summary(self):
        peer = self.external
        local = ('未连接' if not self.session else
                 f'端口 {self.port} 已核实' if self.owned else '端口归属待核对')
        if self.session:
            local += '，TUN ' + {True: '开', False: '关', None: '未知'}[self.tun]
        service = '（系统服务）' if peer.service_owned else ''
        external = ('归属待核对' if peer.tun is None else '未发现运行内核' if not peer.pid else
                    f'控制器 {peer.control}{service}，TUN ' + ('开' if peer.tun else '关'))
        if peer.ports:
            external += '，代理端口 ' + '、'.join(str(p) + (' 已核实' if p in peer.verified else ' 未核实')
                                               for p in peer.ports)
        proxy = {'ours': '本软件', 'flclash': 'FlClash', 'off': '关',
                 'other': '其他或未核实', 'unknown': '未知'}[self.proxy]
        if self.proxy_port:
            proxy += f' · {self.proxy_port}'
        pac = {True: '已配置', False: '无', None: '未知'}[self.pac]
        return f'本软件　{local}\nFlClash　{external}\n系统代理　{proxy}　·　PAC {pac}'

    def public(self):
        stale = not 0 <= time.monotonic()-self.observed <= 60
        return dict(summary=self.summary, blocker=self.blocker, can_handoff=not self.blocker and not stale,
                    pending=bool(self.record), tun=self.tun, external_tun=self.external.tun,
                    proxy=self.proxy, proxy_port=self.proxy_port, pac=self.pac, port=self.port, owned=self.owned,
                    external_ports=self.external.ports, verified_ports=self.external.verified,
                    admin=self.admin, writable=self.writable, stale=stale)


def inspect_capture(backend=None):
    """Read-only worker API. Passing None never claims a local lease."""
    core = backend.core if backend else None
    lease = backend.lease if backend else None
    tag = _tag(lease.path) if lease else ''
    record = _tag(_record(backend)) if backend else ''
    port = core.port if core else 0
    owned, tun = False, None
    if core:
        try:
            if core.owned() and not core.live.failed:
                enabled = core.api.configs().get('tun', {}).get('enable')
                owned = bool(core is backend.core and core.owned() and port == core.port)
                if owned and type(enabled) is bool:
                    tun = enabled
        except Exception:
            pass
    peer = windows_tun.inspect_flclash()
    try:
        registry = lease.registry if lease else WinInet()
        raw = registry.read()
        enabled = raw.get('ProxyEnable')
        pac_row = raw.get('AutoConfigURL')
        if (not {'ProxyEnable', 'ProxyServer', 'ProxyOverride', 'AutoConfigURL'} <= raw.keys()
                or enabled not in (None, [0, winreg.REG_DWORD], [1, winreg.REG_DWORD])
                or (pac_row is not None and not isinstance(pac_row[0], str))):
            raise ValueError
        pac = bool(pac_row and pac_row[0])
        manual = _manual_port(raw) if enabled and enabled[0] else 0
        if not enabled or not enabled[0]:
            proxy = 'off'
        elif (owned and tag and tag == backend._lease_tag and manual == port
              and lease.owns(port) and _tag(lease.path) == tag):
            proxy = 'ours'
        elif manual and manual in peer.verified and peer.identity:
            proxy = 'flclash'
        else:
            proxy = 'other'
        if raw != registry.read():
            raise ValueError
        sig = _digest(raw)
    except Exception:
        proxy, manual, pac, sig = 'unknown', 0, None, ''
    return CaptureState(peer, port, owned, tun, proxy, manual, pac, windows_tun.elevated(),
                        _writable(), id(core) if core else 0, sig, tag, record)


def _validate(backend, expected, confirmed):
    if confirmed is not True or not isinstance(expected, CaptureState):
        raise Problem('请先核对接管中心并明确确认。')
    if not 0 <= time.monotonic()-expected.observed <= 60 or inspect_capture(backend) != expected:
        raise Problem(CHANGED)


def _check_local(backend, state):
    core = backend.core
    if state.session:
        if (id(core) != state.session or core.port != state.port or not core.owned()
                or core.live.failed or core.api.configs().get('tun', {}).get('enable') is not False
                or not core.owned()):
            raise Problem(CHANGED)
    elif core:
        raise Problem(CHANGED)
    if (_tag(backend.lease.path) or _tag(_record(backend)) != state.record
            or _digest(backend.lease.registry.read()) != state.registry):
        raise Problem(CHANGED)


def _manual(backend, state, enable):
    # Do not overwrite server, bypass list, PAC or another generation's lease.
    registry = backend.lease.registry
    with backend.lease._exclusive():
        if inspect_capture(backend) != state or not state.writable:
            raise Problem(CHANGED)
        raw = registry.read()
        if (_manual_port(raw) not in state.external.verified or _digest(raw) != state.registry
                or raw.get('ProxyEnable') != [int(not enable), winreg.REG_DWORD]):
            raise Problem(CHANGED)
        _check_local(backend, state)
        windows_tun.verify_listeners(state.external)
        if registry.read() != raw:
            raise Problem(CHANGED)
        registry.write('ProxyEnable', [int(enable), winreg.REG_DWORD])
        registry.notify()


def _tun(backend, state, enable):
    windows_tun._switch_external(state.external, enable, lambda: _check_local(backend, state))


def _require(backend, state):
    if inspect_capture(backend) != state:
        raise Problem(CHANGED)


def check_handoff_for_elevation(backend, state):
    """Revalidate the user's choice, leaving FlClash intact throughout UAC."""
    _validate(backend, state, confirmed=True)
    if state.blocker or state.admin or not state.external.service_owned or state.external.tun is not True:
        raise Problem(CHANGED)
    windows_tun.verify_listeners(state.external)
    _check_local(backend, state)


def _check_routes(core, strict_before):
    from monitor import read_strict_route
    if read_strict_route(core.api, core.api.configs()) != strict_before:
        raise Problem(CHANGED)


def consume_tun_commit(backend, core):
    """Called once inside LocalController.set_tun, immediately before its guarded PATCH."""
    commit = _tun_commit.get()
    if commit is None:
        return False
    _tun_commit.set(None)
    state, strict_before = commit
    if (not state.record or state.session != id(core) or core is not backend.core
            or state.proxy != 'off' or state.external.tun is not False or not windows_tun.elevated()):
        raise Problem(CHANGED)
    _require(backend, state)
    windows_tun.verify_listeners(state.external)
    _check_routes(core, strict_before)
    _check_local(backend, state)
    return True


def _finish(backend, token):
    path = _record(backend)
    if token != _tag(path):
        raise Problem(CHANGED)
    path.unlink()


def _restore(backend, state, plan):
    """Restore only the recorded instance, never a restarted client or new PAC."""
    peer = state.external
    if (not peer.identity or plan['identity'] != peer.identity or peer.tun is None
            or peer.verified != peer.ports or (plan['proxy'] and plan['proxy'] not in peer.verified)
            or state.pac is not False or not state.writable
            or (plan['tun'] and not peer.tun and not (state.admin or peer.service_owned))
            or (peer.tun and not plan['tun']) or state.session and (not state.owned or state.tun is not False)):
        raise Problem(CHANGED)
    if state.lease:
        if state.proxy != 'ours' or state.lease != backend._lease_tag or state.lease != plan.get('lease'):
            raise Problem(CHANGED)
        # A later lease may have the same address. Bind to the encrypted
        # original as well as to the live owner before releasing it.
        original, _ = json.loads(seal(backend.lease.path.read_bytes(), decrypt=True))
        if _digest(original) != plan['off']:
            raise Problem(CHANGED)
        _require(backend, state)
        if backend.release_proxy():
            raise Problem(CHANGED)
        state = replace(state, lease='', registry=plan['off'], proxy='off', proxy_port=0)
    _require(backend, state)
    if state.registry == plan['off'] and plan['proxy']:
        if state.proxy != 'off' or plan['proxy'] not in peer.verified:
            raise Problem(CHANGED)
        _manual(backend, state, True)
        state = replace(state, proxy='flclash', proxy_port=plan['proxy'], registry=plan['before'])
    if state.registry != plan['before'] or (plan['proxy'] and state.proxy != 'flclash'):
        raise Problem(CHANGED)
    _require(backend, state)
    if plan['tun'] and not peer.tun:
        _tun(backend, state, True)
        state = replace(state, external=replace(peer, tun=True))
    _require(backend, state)
    _finish(backend, state.record)


def restore_handoff(backend, expected, *, confirmed=False):
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if not expected.record or expected.record == 'invalid':
            raise Problem('未找到可核对的交接记录。')
        try:
            packet = _record(backend).read_bytes()
            if hashlib.sha256(packet).hexdigest() != expected.record:
                raise Problem(CHANGED)
            plan = json.loads(seal(packet, decrypt=True))
            _restore(backend, expected, plan)
        except Exception:
            raise Problem('未能安全还原，请检查原 FlClash 是否仍在运行、端口、权限及 PAC。' + PENDING) from None
        return '已核对并还原交接前的 FlClash 接管状态。'


def keep_flclash(backend, expected, *, confirmed=False):
    """Leave the verified external client untouched, relinquishing only our own capture."""
    if isinstance(expected, CaptureState) and expected.record:
        return restore_handoff(backend, expected, confirmed=confirmed)
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if not expected.external.identity or not (expected.external.tun or expected.proxy == 'flclash'):
            raise Problem('未确认 FlClash 正在接管。请先核对 FlClash 的接管状态。')
        if expected.session and (expected.tun is None or not expected.owned):
            raise Problem(CHANGED)
        if expected.session and (expected.tun or expected.lease):
            if not expected.owned or (expected.lease and expected.proxy != 'ours'):
                raise Problem(CHANGED)
            backend.core.capture.port_only()
        live = inspect_capture(backend)
        if (live.external != expected.external or live.lease or live.tun or live.session != expected.session
                or (live.session and (live.tun is not False or not live.owned))
                or not (live.external.tun or live.proxy == 'flclash')):
            raise Problem('未能确认 FlClash 仍在接管，请重新检测。')
        return '已保留 FlClash 接管，本软件不会更改它的配置。'


def archive_handoff(backend, expected, *, confirmed=False):
    """Allow an explicitly retired client to be replaced without changing the network."""
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if (not expected.record or expected.lease or expected.tun
                or (expected.session and expected.tun is not False) or expected.record == 'invalid'):
            raise Problem('请先解除本软件的接管并重新检测。')
        path = _record(backend)
        path.rename(path.with_name('capture-archived-' + expected.record[:16] + '.bin'))
        return '旧交接记录已加密归档，未修改网络。'


def handoff(backend, expected, *, confirmed=False):
    """Switch FlClash runtime capture to the guarded local system proxy."""
    return _handoff(backend, expected, confirmed)


def handoff_tun(backend, expected, *, confirmed=False, strict_before):
    """Start a new handoff only after elevation and fresh user confirmation."""
    from tun_policy import StrictRoute
    if not isinstance(strict_before, StrictRoute):
        raise Problem(CHANGED)
    return _handoff(backend, expected, confirmed, strict_before)


def _handoff(backend, expected, confirmed, strict_before=None):
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if expected.blocker:
            raise Problem(expected.blocker)
        if strict_before is not None:
            if not expected.admin or expected.external.tun is not True:
                raise Problem(CHANGED)
            _check_routes(backend.core, strict_before)
        raw = backend.lease.registry.read()
        if _digest(raw) != expected.registry:
            raise Problem(CHANGED)
        manual = expected.proxy_port
        disabled = dict(raw, ProxyEnable=[0, winreg.REG_DWORD]) if manual else raw
        plan = dict(identity=expected.external.identity, tun=expected.external.tun, proxy=manual,
                    before=expected.registry, off=_digest(disabled))
        packet = seal(json.dumps(plan).encode())
        atomic_write(_record(backend), packet, expected=None)
        state = replace(expected, record=hashlib.sha256(packet).hexdigest())
        acquired = None
        pausing = False
        try:
            _require(backend, state)
            if state.external.tun:
                pausing = True
                _tun(backend, state, False)
                pausing = False
                state = replace(state, external=replace(state.external, tun=False))
                _require(backend, state)
            if manual:
                _manual(backend, state, False)
                state = replace(state, registry=plan['off'], proxy='off', proxy_port=0)
                _require(backend, state)
            _check_local(backend, state)
            windows_tun.verify_listeners(state.external)
            if strict_before is not None:
                token = _tun_commit.set((state, strict_before))
                try:
                    backend.core.api.set_tun(True)
                finally:
                    _tun_commit.reset(token)
                _require(backend, replace(state, tun=True))
                return '本软件已接管 TUN。要还给 FlClash，请先切到「仅本机端口」。'
            backend.take_proxy()
            acquired = backend._lease_tag
            live = inspect_capture(backend)
            if (not acquired or live.lease != acquired or live.proxy != 'ours' or live != replace(
                    state, lease=live.lease, registry=live.registry, proxy='ours', proxy_port=state.port)):
                raise Problem(CHANGED)
            original, _ = json.loads(seal(backend.lease.path.read_bytes(), decrypt=True))
            if _digest(original) != plan['off']:
                raise Problem(CHANGED)
            plan['lease'] = acquired
            atomic_write(_record(backend), seal(json.dumps(plan).encode()), expected=packet)
        except Exception:
            if pausing:
                # Even a stale "on" read after a timeout cannot prove that the
                # controller did not receive the pause. Keep the recovery plan.
                raise Problem('未确认 FlClash TUN 已暂停。' + PENDING) from None
            try:
                live = inspect_capture(backend)
                if (acquired and live.lease == acquired == backend._lease_tag and live.proxy == 'ours'
                        and live.session == state.session and live.record == state.record):
                    if backend.release_proxy():
                        raise Problem(CHANGED)
                # A lost reply or another writer changing a bit is not our
                # acknowledgement. Keep the journal and require a fresh review.
                _require(backend, state)
                _restore(backend, state, plan)
            except Exception:
                raise Problem('交接未完成，未确认原接管状态。' + PENDING) from None
            raise Problem('交接未完成，已核对并恢复原接管状态。') from None
        return '本软件已接管系统代理。要恢复原接管，请点「还给 FlClash」。'
