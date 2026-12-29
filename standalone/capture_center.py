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

from file_ops import atomic_write, checked_bytes, file_revision, unlink_verified
from . import windows_tun
from .proxy import KEY, LEASE_LIMIT, WinInet
from .sources import Problem, seal
from .capture_errors import CaptureProblem, failure_state


CHANGED = '确认期间接管状态或端口归属已变化，请重新检测。'
PENDING = '交接记录已保留。请在接管中心点「重新核对」，再尝试「还给 FlClash」。'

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


def _review(backend):
    return backend.root / 'capture-review.bin'


def _journal(path):
    """Distinguish read errors from a readable record lacking a usable plan."""
    try:
        revision = file_revision(path)
        if revision is None:
            return '', '', None
        if revision[2] > LEASE_LIMIT:
            # Bind an oversized record to its full file identity without
            # reading unbounded data or decrypting it.
            with path.open('rb') as stream:
                head = stream.read(LEASE_LIMIT)
            if file_revision(path) != revision:
                raise OSError
            return hashlib.sha256(head + repr(revision).encode()).hexdigest(), 'oversized', revision
        data = checked_bytes(path, LEASE_LIMIT)
        if data is None or file_revision(path) != revision:
            raise OSError
    except OSError:
        return 'invalid', 'inaccessible', None
    tag = hashlib.sha256(data).hexdigest()
    try:
        plan = json.loads(seal(data, decrypt=True))
        if (type(plan['tun']) is not bool or type(plan['proxy']) is not int
                or not 0 <= plan['proxy'] <= 65535 or not isinstance(plan['identity'], str)
                or not plan['identity'] or any(not re.fullmatch('[0-9a-f]{64}', plan[k])
                                              for k in ('before', 'off'))):
            raise ValueError
    except OSError:
        return 'invalid', 'inaccessible', None
    except (ValueError, TypeError, KeyError, RecursionError, Problem):
        return tag, 'corrupt', revision
    return tag, 'valid', revision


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
    auth_epoch: int = 0
    review: str = field(default='', repr=False)
    record_kind: str = field(default='', compare=False)
    record_revision: tuple | None = field(default=None, repr=False, compare=False)

    @property
    def pending(self):
        return bool(self.record or self.review)

    @property
    def can_repair(self):
        local_free = not self.lease and (not self.session or (self.owned and self.tun is False))
        if self.record:
            return local_free and self.record != 'invalid' and self.record_kind != 'inaccessible'
        return bool(self.review and self.review != 'invalid' and local_free
                    and self.registry and self.pac is not None and self.proxy != 'unknown'
                    and self.external.tun is not None)

    @property
    def blocker(self):
        return self.block_reason[1]

    @property
    def block_reason(self):
        if self.record_kind == 'inaccessible' or self.review == 'invalid':
            return 'handoff_pending', '无法读取交接记录，请恢复文件权限后重新核对。'
        if self.record_kind in ('corrupt', 'oversized'):
            return 'handoff_pending', '交接记录损坏或过大。可归档原件，再核对当前网络环境。'
        if self.review and not self.record:
            return 'handoff_pending', '旧记录已归档，尚未确认网络归还。请重新核对并确认当前环境。'
        if self.record:
            return 'handoff_pending', '已有交接记录，可选择还给 FlClash。'
        if self.pac is not False:
            return (('pac_active', '已有 PAC 自动配置，已保留。可使用「仅本机端口」。') if self.pac else
                    ('proxy_unknown', '未能读取系统代理或 PAC，请点「重新核对」。'))
        # A rejected controller read also makes its proxy look like "other".
        # Explain the failed verification without claiming that proxy.
        if self.external.tun is None:
            state = self.external.check_state or 'external_unknown'
            if state == 'denied':
                kept = '系统代理归属未确认，已保留原设置。' if self.proxy == 'other' else ''
                return state, 'FlClash 控制器拒绝访问。' + kept + '请核对当前运行实例后点「重新核对」。'
            if state == 'external_owner':
                return state, '未核实 FlClash 进程和端口归属。请确认仅运行一个实例，再点「重新核对」。'
            return state, windows_tun.UNKNOWN
        if self.proxy not in ('off', 'flclash', 'ours'):
            return 'proxy_unknown', '系统代理归属未确认，已保留。可使用「仅本机端口」。'
        if not self.external.identity or not (self.external.tun or self.proxy == 'flclash'):
            return 'capture_changed', '未发现需要交接的 FlClash 流量。'
        if self.lease or self.tun:
            return 'capture_changed', '请先切到仅本机端口。'
        if not self.external.can_modify:
            return 'external_owner', '服务进程代次未核实。可继续查看状态或仅使用本机端口。'
        if self.external.ports != self.external.verified:
            return 'external_owner', 'FlClash 的代理端口归属未核实，不能交接。'
        if self.external.tun and not (self.admin or self.external.service_owned):
            return 'handoff_admin', '交接 TUN 需管理员权限，也可先在 FlClash 关闭 TUN，再点「重新核对」。'
        if not self.writable:
            return 'capture_denied', '当前账户无权修改 Windows 系统代理。'
        if not self.owned:
            return 'local_owner', '请先仅开本机端口并核对归属。'
        if self.tun is not False:
            return 'tun_unknown', '本软件的 TUN 状态未确认，请点「重新核对」。'
        return '', ''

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

    @property
    def can_restore(self):
        return bool(self.record and self.record != 'invalid' and self.record_kind == 'valid')

    @property
    def can_keep(self):
        return bool(not self.pending and self.external.identity and
                    (self.external.tun is True or self.proxy == 'flclash'))

    def public(self):
        stale = not 0 <= time.monotonic()-self.observed <= 60
        takeover = not self.blocker and not stale
        return dict(summary=self.summary, blocker=self.blocker, can_handoff=takeover, can_takeover=takeover,
                    usable=not stale, auth_epoch=self.auth_epoch, can_repair=self.can_repair and not stale,
                    can_restore=self.can_restore, can_keep=self.can_keep and not stale,
                    pending=self.pending, review=bool(self.review), tun=self.tun, external_tun=self.external.tun,
                    proxy=self.proxy, proxy_port=self.proxy_port, pac=self.pac, port=self.port, owned=self.owned,
                    external_ports=self.external.ports, verified_ports=self.external.verified,
                    admin=self.admin, writable=self.writable, stale=stale)


@dataclass(frozen=True)
class CaptureReadout:
    """A historical observation can remain visible after all write rights expire."""
    snapshot: CaptureState | None = None
    usable: bool = False
    auth_epoch: int = 0
    changed_fields: tuple = ()
    invalidated_at: float | None = None
    pending_refresh: bool = False

    def invalidate(self, *fields):
        return replace(self, usable=False, auth_epoch=self.auth_epoch + 1,
                       changed_fields=tuple(fields), invalidated_at=time.monotonic(), pending_refresh=False)

    def accept(self, snapshot, epoch):
        if epoch != self.auth_epoch or getattr(snapshot, 'auth_epoch', epoch) != epoch:
            return self
        return CaptureReadout(snapshot, True, epoch)

    @property
    def can_restore(self):
        """An invalidated snapshot can offer a fresh read, never a stale write."""
        return bool(self.snapshot and self.snapshot.can_restore)

    def permissions(self):
        """Separate the legacy keep/return button into its actual operations."""
        state = self.snapshot.public() if self.snapshot else {}
        return dict(can_restore=self.can_restore,
                    can_keep=bool(self.usable and state.get('can_keep')),
                    can_takeover=bool(self.usable and state.get('can_takeover')),
                    can_repair=bool(self.usable and state.get('can_repair')))


    def public(self):
        if not self.snapshot:
            return {}
        data = self.snapshot.public()
        data.update(auth_epoch=self.auth_epoch, changed_fields=self.changed_fields,
                    pending_refresh=self.pending_refresh)
        if not self.usable:
            data.update(usable=False, stale=True, can_takeover=False, can_handoff=False, can_repair=False)
            data['can_keep'] = False
        # The existing desktop uses one button for two distinct commands.
        # With no journal its label and handler are "继续让 FlClash 管".
        # Only that live, non-pending command can use can_keep. A return
        # always requires a valid journal, including after invalidation.
        data['can_restore_record'] = self.can_restore
        if not self.snapshot.pending and data['can_keep']:
            data['can_restore'] = True
        return data


def inspect_capture(backend=None):
    """Read-only worker API. Passing None never claims a local lease."""
    epoch = getattr(backend, '_capture_auth_epoch', 0)
    core = backend.core if backend else None
    lease = backend.lease if backend else None
    tag = _tag(lease.path) if lease else ''
    record, kind, revision = _journal(_record(backend)) if backend else ('', '', None)
    review = _tag(_review(backend)) if backend else ''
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
                or (pac_row is not None and (len(pac_row) != 2 or not isinstance(pac_row[0], str)
                                              or pac_row[1] not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)))):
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
                        _writable(), id(core) if core else 0, sig, tag, record,
                        auth_epoch=epoch, review=review, record_kind=kind, record_revision=revision)


def confirmed_port_only(core, mixed_port, proxy, port_open):
    """Check explicit intent against current ownership, outside Tk's UI thread."""
    capture = getattr(core, 'capture', None)
    if (getattr(capture, 'port_only_selected', False) is not True
            or proxy.get('enabled') is not False or proxy.get('pac') is not False
            or proxy.get('auto') or type(mixed_port) is not int or mixed_port != core.port):
        return False
    try:
        state = inspect_capture(capture.backend)
        return (state.session == id(core) and state.owned and state.port == mixed_port
                and state.tun is False and state.external.tun is False
                and state.proxy == 'off' and state.pac is False and not state.pending and not state.lease
                and port_open(mixed_port) and capture.backend.core is core
                and capture.port_only_selected is True)
    except (OSError, ValueError, RuntimeError):
        return False


def _validate(backend, expected, confirmed):
    if confirmed is not True or not isinstance(expected, CaptureState):
        raise CaptureProblem('capture_changed', '请先核对接管中心并明确确认。')
    if (expected.auth_epoch != getattr(backend, '_capture_auth_epoch', 0)
            or not 0 <= time.monotonic()-expected.observed <= 60 or inspect_capture(backend) != expected):
        raise CaptureProblem('capture_changed', CHANGED)


def _check_local(backend, state):
    core = backend.core
    if state.session:
        if (id(core) != state.session or core.port != state.port or not core.owned()
                or core.live.failed or core.api.configs().get('tun', {}).get('enable') is not False
                or not core.owned()):
            raise CaptureProblem('capture_changed', CHANGED)
    elif core:
        raise CaptureProblem('capture_changed', CHANGED)
    if (_tag(backend.lease.path) or _tag(_record(backend)) != state.record
            or _digest(backend.lease.registry.read()) != state.registry):
        raise CaptureProblem('capture_changed', CHANGED)


def _manual(backend, state, enable):
    # Do not overwrite server, bypass list, PAC or another generation's lease.
    registry = backend.lease.registry
    with backend.lease._exclusive():
        if inspect_capture(backend) != state or not state.writable:
            raise CaptureProblem('capture_changed', CHANGED)
        raw = registry.read()
        if (_manual_port(raw) not in state.external.verified or _digest(raw) != state.registry
                or raw.get('ProxyEnable') != [int(not enable), winreg.REG_DWORD]):
            raise CaptureProblem('capture_changed', CHANGED)
        _check_local(backend, state)
        windows_tun.verify_listeners(state.external)
        if registry.read() != raw:
            raise CaptureProblem('capture_changed', CHANGED)
        registry.write('ProxyEnable', [int(enable), winreg.REG_DWORD])
        registry.notify()


def _tun(backend, state, enable):
    windows_tun._switch_external(state.external, enable, lambda: _check_local(backend, state))


def _require(backend, state):
    if inspect_capture(backend) != state:
        raise CaptureProblem('capture_changed', CHANGED)


def check_handoff_for_elevation(backend, state):
    """Revalidate the user's choice, leaving FlClash intact throughout UAC."""
    _validate(backend, state, confirmed=True)
    if state.blocker or state.admin or not state.external.service_owned or state.external.tun is not True:
        raise CaptureProblem('capture_changed', CHANGED)
    windows_tun.verify_listeners(state.external)
    _check_local(backend, state)


def _check_routes(core, strict_before):
    from monitor import read_strict_route
    if read_strict_route(core.api, core.api.configs()) != strict_before:
        raise CaptureProblem('capture_changed', CHANGED)


def consume_tun_commit(backend, core):
    """Called once inside LocalController.set_tun, immediately before its guarded PATCH."""
    commit = _tun_commit.get()
    if commit is None:
        return False
    _tun_commit.set(None)
    state, strict_before = commit
    if (not state.record or state.session != id(core) or core is not backend.core
            or state.proxy != 'off' or state.external.tun is not False or not windows_tun.elevated()):
        raise CaptureProblem('capture_changed', CHANGED)
    _require(backend, state)
    windows_tun.verify_listeners(state.external)
    _check_routes(core, strict_before)
    _check_local(backend, state)
    return True


def _finish(backend, token):
    path = _record(backend)
    revision = file_revision(path)
    data = checked_bytes(path, LEASE_LIMIT)
    if not data or token != hashlib.sha256(data).hexdigest():
        raise CaptureProblem('capture_changed', CHANGED)
    unlink_verified(path, revision, data)


def _restore(backend, state, plan):
    """Restore only the recorded instance, never a restarted client or new PAC."""
    peer = state.external
    if peer.tun is None:
        raise CaptureProblem(peer.check_state or 'external_unknown', '未能核对原 FlClash 的 TUN 状态。')
    if not peer.can_modify:
        raise CaptureProblem('external_owner', '未确认原服务进程代次，已保留交接记录。请重新核对。')
    if (not peer.identity or plan['identity'] != peer.identity or peer.verified != peer.ports
            or (plan['proxy'] and plan['proxy'] not in peer.verified)):
        raise CaptureProblem('external_owner', '原 FlClash 实例或端口未核实，未向其他实例还原。')
    if state.pac is not False:
        raise CaptureProblem('pac_active' if state.pac else 'proxy_unknown', '请先核对 Windows 的 PAC 设置。')
    if not state.writable:
        raise CaptureProblem('capture_denied', '当前账户无权修改 Windows 系统代理。')
    if plan['tun'] and not peer.tun and not (state.admin or peer.service_owned):
        raise CaptureProblem('handoff_admin', '还原原实例的 TUN 需要管理员权限。')
    if (peer.tun and not plan['tun']) or state.session and (not state.owned or state.tun is not False):
        raise CaptureProblem('capture_changed', CHANGED)
    if state.lease:
        if state.proxy != 'ours' or state.lease != backend._lease_tag or state.lease != plan.get('lease'):
            raise CaptureProblem('lease_changed', '代理归属已变化，已保留当前设置。')
        # A later lease may have the same address. Bind to the encrypted
        # original as well as to the live owner before releasing it.
        original, _ = json.loads(seal(backend.lease.path.read_bytes(), decrypt=True))
        if _digest(original) != plan['off']:
            raise CaptureProblem('capture_changed', CHANGED)
        _require(backend, state)
        if backend.release_proxy():
            raise CaptureProblem('capture_changed', CHANGED)
        state = replace(state, lease='', registry=plan['off'], proxy='off', proxy_port=0)
    _require(backend, state)
    if state.registry == plan['off'] and plan['proxy']:
        if state.proxy != 'off' or plan['proxy'] not in peer.verified:
            raise CaptureProblem('capture_changed', CHANGED)
        _manual(backend, state, True)
        state = replace(state, proxy='flclash', proxy_port=plan['proxy'], registry=plan['before'])
    if state.registry != plan['before'] or (plan['proxy'] and state.proxy != 'flclash'):
        raise CaptureProblem('capture_changed', CHANGED)
    _require(backend, state)
    if plan['tun'] and not peer.tun:
        _tun(backend, state, True)
        state = replace(state, external=replace(peer, tun=True))
    _require(backend, state)
    _finish(backend, state.record)


def restore_handoff(backend, expected, *, confirmed=False):
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if not expected.record or expected.record == 'invalid' or expected.record_kind != 'valid':
            raise CaptureProblem('handoff_pending', '未找到可核对的交接记录，请先点「重新核对」。')
        try:
            packet = checked_bytes(_record(backend), LEASE_LIMIT)
            if packet is None or hashlib.sha256(packet).hexdigest() != expected.record:
                raise CaptureProblem('capture_changed', CHANGED)
            plan = json.loads(seal(packet, decrypt=True))
            _restore(backend, expected, plan)
        except Exception as exc:
            if isinstance(exc, CaptureProblem) and getattr(exc, 'health_state', None) == 'capture_changed':
                raise
            hint = str(exc) if isinstance(exc, CaptureProblem) else '请检查原 FlClash 是否仍在运行、端口、权限及 PAC。'
            raise CaptureProblem(failure_state(exc, 'restore_pending'),
                                 '未能安全还原。' + hint + PENDING) from None
        return '已核对并还原交接前的 FlClash 接管状态。'


def keep_flclash(backend, expected, *, confirmed=False):
    """Leave the verified external client untouched, relinquishing only our own capture."""
    if isinstance(expected, CaptureState) and expected.record:
        return restore_handoff(backend, expected, confirmed=confirmed)
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if not expected.external.identity or not (expected.external.tun or expected.proxy == 'flclash'):
            raise CaptureProblem('external_unknown', '未确认 FlClash 正在接管。请先核对 FlClash 的接管状态。')
        if expected.session and (expected.tun is None or not expected.owned):
            raise CaptureProblem('capture_changed', CHANGED)
        if expected.session and (expected.tun or expected.lease):
            if not expected.owned or (expected.lease and expected.proxy != 'ours'):
                raise CaptureProblem('capture_changed', CHANGED)
            backend.core.capture.port_only()
        live = inspect_capture(backend)
        if (live.external != expected.external or live.lease or live.tun or live.session != expected.session
                or (live.session and (live.tun is not False or not live.owned))
                or not (live.external.tun or live.proxy == 'flclash')):
            raise CaptureProblem('external_unknown', '未能确认 FlClash 仍在接管，请重新检测。')
        return '已保留 FlClash 接管，本软件不会更改它的配置。'


def archive_handoff(backend, expected, *, confirmed=False):
    """Allow an explicitly retired client to be replaced without changing the network."""
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if not expected.can_repair:
            raise CaptureProblem('archive_unknown', '请先解除本软件的接管、恢复读取权限并重新检测。')
        marker = _review(backend)
        if not expected.record:
            # Only an explicit, newly validated observation can resolve quarantine.
            revision = file_revision(marker)
            data = checked_bytes(marker, LEASE_LIMIT)
            if not data or hashlib.sha256(data).hexdigest() != expected.review:
                raise CaptureProblem('capture_changed', CHANGED)
            _require(backend, expected)
            unlink_verified(marker, revision, data)
            return '已核对并确认当前网络环境，未修改 Windows 或 FlClash 设置。'
        path = _record(backend)
        target = path.with_name('capture-archived-' + expected.record[:16] + '.bin')
        if file_revision(target) is not None:
            raise CaptureProblem('archive_unknown', '归档目标已存在，已保留原件。请核对后重试。')
        damaged = expected.record_kind in ('corrupt', 'oversized')
        if _journal(path) != (expected.record, expected.record_kind, expected.record_revision):
            raise CaptureProblem('capture_changed', CHANGED)
        if damaged and not expected.review:
            # Write the barrier first. Even a crash immediately after rename
            # must not look like a successful network restoration.
            atomic_write(marker, expected.record.encode(), expected=None)
            expected = replace(expected, review=_tag(marker))
        _require(backend, expected)
        if _journal(path) != (expected.record, expected.record_kind, expected.record_revision):
            raise CaptureProblem('capture_changed', CHANGED)
        from .engine import retire_owned_file
        try:
            retire_owned_file(path, expected.record_revision, archive=target)
        except FileExistsError:
            raise CaptureProblem('archive_unknown', '归档目标已存在，已保留原件。请核对后重试。') from None
        except OSError:
            raise CaptureProblem('capture_changed', CHANGED) from None
        if damaged or expected.review:
            return '原件已归档，尚未确认网络归还。请重新核对并确认当前环境。'
        return '旧交接记录已加密归档，未修改网络。'


def handoff(backend, expected, *, confirmed=False):
    """Switch FlClash runtime capture to the guarded local system proxy."""
    return _handoff(backend, expected, confirmed)


def handoff_tun(backend, expected, *, confirmed=False, strict_before):
    """Start a new handoff only after elevation and fresh user confirmation."""
    from tun_policy import StrictRoute
    if not isinstance(strict_before, StrictRoute):
        raise CaptureProblem('capture_changed', CHANGED)
    return _handoff(backend, expected, confirmed, strict_before)


def _handoff(backend, expected, confirmed, strict_before=None):
    with backend._connection_lock:
        _validate(backend, expected, confirmed)
        if expected.blocker:
            raise CaptureProblem(*expected.block_reason)
        if strict_before is not None:
            if not expected.admin or expected.external.tun is not True:
                raise CaptureProblem('capture_changed', CHANGED)
            _check_routes(backend.core, strict_before)
        raw = backend.lease.registry.read()
        if _digest(raw) != expected.registry:
            raise CaptureProblem('capture_changed', CHANGED)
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
                raise CaptureProblem('capture_changed', CHANGED)
            original, _ = json.loads(seal(backend.lease.path.read_bytes(), decrypt=True))
            if _digest(original) != plan['off']:
                raise CaptureProblem('capture_changed', CHANGED)
            plan['lease'] = acquired
            atomic_write(_record(backend), seal(json.dumps(plan).encode()), expected=packet)
        except Exception as exc:
            reason = failure_state(exc, 'external_write' if pausing else 'handoff_unknown')
            if pausing:
                # Even a stale "on" read after a timeout cannot prove that the
                # controller did not receive the pause. Keep the recovery plan.
                raise CaptureProblem(reason, '未确认 FlClash TUN 已暂停。' + PENDING,
                                     recovery='handoff_pending') from None
            try:
                live = inspect_capture(backend)
                if (acquired and live.lease == acquired == backend._lease_tag and live.proxy == 'ours'
                        and live.session == state.session and live.record == state.record):
                    if backend.release_proxy():
                        raise CaptureProblem('capture_changed', CHANGED)
                # A lost reply or another writer changing a bit is not our
                # acknowledgement. Keep the journal and require a fresh review.
                _require(backend, state)
                _restore(backend, state, plan)
            except Exception:
                raise CaptureProblem(reason, '交接未完成，未确认原接管状态。' + PENDING,
                                     recovery='handoff_pending') from None
            raise CaptureProblem(reason, '交接未完成，已核对并恢复原接管状态。请重新核对后再试。',
                                 recovery='restored') from None
        return '本软件已接管系统代理。要恢复原接管，请点「还给 FlClash」。'
