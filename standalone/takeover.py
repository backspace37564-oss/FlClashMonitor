"""Coordinate the independent core and its reversible WinINet lease.

The Desktop serializes operations. A failed HTTP reply is not proof that a
write failed: check the same core again before any compensating action.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from . import windows_tun
from .capture_center import (CaptureState, CaptureReadout, inspect_capture, handoff, handoff_tun, restore_handoff,
                             keep_flclash, archive_handoff, check_handoff_for_elevation,
                             consume_tun_commit, _record, _review, _tag, _digest)
from .sources import Problem
from .capture_errors import CaptureProblem, TunChangeError, external_state, failure_state
from file_ops import atomic_write


HANDOFF_PENDING = ('仍有 FlClash 交接记录，已暂停新的系统代理和 TUN 接管。'
                   '请到「连接与订阅 → 接管中心」点「还给 FlClash」。'
                   '若已自行恢复或更换客户端，可核对后归档旧记录。')


def handoff_pending(backend):
    """Only confirmed absence permits ordinary capture, even after a restart."""
    for path in (_record(backend), _review(backend)):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def require_no_handoff(backend):
    if handoff_pending(backend):
        raise CaptureProblem('handoff_pending', HANDOFF_PENDING)


def prefer_advanced(root):
    try:
        return (root / 'capture-ui').read_bytes() == b'advanced\n'
    except OSError:
        return False


def set_advanced(root, enabled):
    atomic_write(root / 'capture-ui', b'advanced\n' if enabled else b'auto\n')


def display_ownership(lease, port):
    """Presentation only. A failed read is never permission to mutate a lease."""
    try:
        return lease.owns(port)
    except (OSError, Problem, ValueError, TypeError, KeyError):
        return False


def describe(tun, owned, pending=False):
    if pending and not owned:
        return '系统代理待核对'
    if tun is None:
        return ('系统代理已启用 · ' if owned else '') + 'TUN 状态待核对'
    if tun:
        return 'TUN 和系统代理同时开启' if owned else 'TUN 已开启'
    return '系统代理已启用' if owned else '仅本机端口'


def status_for(app, tun, owned, pending):
    """Same wording on the connection card and home, even after ownership changes."""
    title = describe(tun, owned, pending)
    if getattr(app, '_home_pac', False):
        return title + ' · 外部 PAC'
    if pending or owned:
        return title
    proxy = getattr(app, '_home_proxy', None)
    if proxy is True:
        return title + ' · 外部系统代理'
    if proxy is None:
        return title + ' · 系统代理待核对'
    return title


def tun_state(data):
    tun = data.get('tun') if isinstance(data, dict) else None
    value = tun.get('enable') if isinstance(tun, dict) else None
    if type(value) is not bool:
        raise CaptureProblem('tun_unknown', '内核未返回 TUN 状态，请重新检测。')
    return value


def _require_external_off():
    external = windows_tun.other_tun()
    if external is not False:
        raise CaptureProblem(external_state(external),
                             windows_tun.CONFLICT if external else windows_tun.UNKNOWN)


@dataclass(frozen=True)
class OperationPlan:
    """Bind an operation to local ownership, its baseline and intended changes."""
    session: object
    port: int
    tun: bool
    lease: str
    registry: str
    external_tun: bool | None
    want_proxy: bool
    want_tun: bool


@dataclass
class RestoreLedger:
    tun_disabled: bool = False
    acquired: str = ''
    released: str = ''
    restored_registry: str = ''


class Capture:
    def __init__(self, backend, core):
        # Deliberately session-local. A previous system takeover failing or
        # disappearing must never look like an intentional port-only session.
        self.port_only_selected = False
        self.backend = backend
        self.core = core
        self.advanced = prefer_advanced(backend.root)

    def _check(self):
        if self.backend.core is not self.core or not self.core.owned():
            raise CaptureProblem('local_owner', '本机代理已变化，已停止切换。请重新检测。')

    def _tun(self):
        self._check()
        try:
            enabled = tun_state(self.core.api.configs())
        except Exception as exc:
            raise CaptureProblem(failure_state(exc, 'tun_unknown'),
                                 '无法核对本软件的 TUN 状态，请到接管中心点「重新核对」。') from exc
        self._check()
        return enabled

    def _lease(self):
        lease = self.backend.lease
        tag = _tag(lease.path)
        if not tag:
            if getattr(self.backend, '_lease_tag', None):
                self.backend.release_proxy()
            return False
        if (not self.backend._lease_tag or not lease.owns(self.core.port)
                or _tag(lease.path) != self.backend._lease_tag):
            raise CaptureProblem('lease_changed', '系统代理归属已变化。请先核对 Windows 代理设置。')
        return True

    def _plan(self, before, owned, *, proxy, tun):
        lease = self.backend.lease
        tag = self.backend._lease_tag if owned else ''
        registry = _digest(lease.registry.read())
        external = windows_tun.other_tun()
        self._check()
        if _tag(lease.path) != tag:
            raise CaptureProblem('lease_changed', '系统代理租约已变化，请重新核对。')
        return OperationPlan(getattr(self.core, '_session_token', self.core), self.core.port,
                             before, tag, registry, external, proxy, tun)

    def _verify(self, plan, ledger):
        # No external TUN/PAC is turned off to satisfy a local-only operation.
        self._check()
        if (getattr(self.core, '_session_token', self.core) is not plan.session
                or self.core.port != plan.port or self._tun() != plan.want_tun
                or (plan.tun != plan.want_tun and not ledger.tun_disabled)):
            raise CaptureProblem('capture_changed', '本机端口或 TUN 状态已变化，请重新核对。')
        if windows_tun.other_tun() is not plan.external_tun:
            raise CaptureProblem('external_tun', '外部 TUN 状态已变化，已保留外部设置。请重新核对。')
        lease = self.backend.lease
        expected_tag = ledger.acquired or (plan.lease if plan.want_proxy else '')
        if (_tag(lease.path) != expected_tag or (plan.want_proxy and (not expected_tag or not self._lease()))
                or (not plan.want_proxy and ledger.released != plan.lease)):
            raise CaptureProblem('lease_changed', '系统代理归属已变化，请重新核对。')
        current = lease.registry.read()
        if not ledger.acquired and _digest(current) != (ledger.restored_registry or plan.registry):
            raise CaptureProblem('lease_changed', '系统代理或 PAC 已变化，已保留外部设置。请重新核对。')
        if plan.want_proxy:
            require_no_handoff(self.backend)
        self._check()
        return bool((current.get('ProxyEnable') or [0])[0] or (current.get('AutoConfigURL') or [''])[0])

    def _free(self):
        state = self.backend.lease.registry.read()
        if (state.get('AutoConfigURL') or [''])[0]:
            raise CaptureProblem('pac_active', 'Windows 已有 PAC 自动配置，已保留。可使用「仅本机端口」。')
        if (state.get('ProxyEnable') or [0])[0]:
            raise CaptureProblem('external_proxy', 'Windows 已有其他系统代理，已保留。请在接管中心核对归属。')

    def _release(self, *, for_tun=False):
        if for_tun:
            tag = self.backend._lease_tag
            def safe_to_resume():
                if windows_tun.other_tun() is not False or self._tun():
                    return False
                return not handoff_pending(self.backend) and self.backend._lease_tag == tag
            note = self.backend.release_proxy(resume_if=safe_to_resume)
        else:
            note = self.backend.release_proxy()
        if note or self.backend.lease.path.exists():
            raise CaptureProblem('lease_changed' if note else 'restore_pending',
                                 note or '未确认系统代理已还原，已停止切换。')
        self._free()

    def _take_checked(self, expected_tun, plan=None, ledger=None):
        """A successful write is provisional until both owners are checked."""
        self._check()
        require_no_handoff(self.backend)
        if plan is None:
            plan = self._plan(expected_tun, False, proxy=True, tun=expected_tun)
            ledger = RestoreLedger()
        if plan.external_tun is not False:
            _require_external_off()
        self.backend.take_proxy()
        tag = self.backend._lease_tag
        try:
            ledger.acquired = tag
            self._verify(plan, ledger)
        except Exception as exc:
            # Never release a replacement lease or undo a newly installed PAC.
            lease = self.backend.lease
            released = False
            try:
                if (tag and self.backend._lease_tag == tag and _tag(lease.path) == tag
                        and lease.owns(self.core.port)):
                    self._release()
                    released = True
            except Exception:
                raise CaptureProblem(failure_state(exc, 'proxy_unknown'),
                                     '系统代理未确认还原，请到接管中心点「重新核对」。',
                                     recovery='restore_pending') from exc
            if released:
                hint = str(exc) if isinstance(exc, CaptureProblem) else '接管未确认。'
                raise CaptureProblem(failure_state(exc, 'proxy_unknown'), hint + '已撤销本次系统代理设置。',
                                     recovery='proxy_released') from exc
            if isinstance(exc, Problem):
                raise
            raise CaptureProblem(failure_state(exc, 'proxy_unknown'), '未确认系统代理接管结果，请重新检测。') from exc

    def _recover_proxy(self):
        # Never reacquire over another application or an unconfirmed TUN.
        if handoff_pending(self.backend) or self._tun() or windows_tun.other_tun() is not False:
            return False
        if not self._lease():
            self._free()
            self._take_checked(False)
        return True

    def _recover_tun(self):
        unknown = '未确认恢复，当前应用可能直连，请到接管中心重新检测。'
        try:
            if self._tun():
                return '原 TUN 仍开启。', 'restored'
            if self._lease() or windows_tun.other_tun() is not False:
                return unknown, 'restore_pending'
            self._free()
            require_no_handoff(self.backend)
            self._check()
            try:
                self.core.api.set_tun(True)
            except Exception:
                # The confirmation can be lost on the compensating write too.
                pass
            if self._tun():
                return '已恢复原 TUN。', 'restored'
        except Exception:
            pass
        return unknown, 'restore_pending'

    def before_elevation(self, *, handoff=None):
        """Do not ask the current instance to quit for an already blocked change."""
        require_no_handoff(self.backend)
        self._check()
        if handoff is not None:
            # Elevate before touching FlClash. The new process connects port-only
            # and must obtain separate consent against its own fresh snapshot.
            check_handoff_for_elevation(self.backend, handoff)
            require_no_handoff(self.backend)
            return False
        owned = self._lease()
        if not owned:
            self._free()
        _require_external_off()
        if self._tun() or self._lease() != owned:
            raise CaptureProblem('capture_changed', '接管状态已变化，请重新检测。')
        if not owned:
            self._free()
        require_no_handoff(self.backend)
        return owned

    @contextmanager
    def enabling_tun(self):
        """Shared by settings, connection page and protection changes."""
        self.port_only_selected = False
        if consume_tun_commit(self.backend, self.core):
            yield
            return
        require_no_handoff(self.backend)
        self._check()
        if self._tun():
            # A strict-route PATCH may carry enable=true for an existing TUN.
            require_no_handoff(self.backend)
            yield
            return
        owned = self._lease()
        restore = owned and not self.advanced
        if not owned:
            self._free()
        try:
            if restore:
                require_no_handoff(self.backend)
                self._release(for_tun=True)
            self._check()
            _require_external_off()
            if not self._lease():
                self._free()
            require_no_handoff(self.backend)
            yield
        except Exception as exc:
            if not restore and isinstance(exc, (Problem, ValueError)):
                raise
            recovery = 'restore_pending' if restore else ''
            note = '接管状态待核对，应用可能直连。请到接管中心检查 TUN 和系统代理。'
            try:
                if self._tun():
                    recovery = ''
                    note = '回读显示 TUN 已开启，其余设置待核对。请重新检测。'
                elif restore and self._recover_proxy():
                    recovery = 'restored'
                    note = '已恢复原系统代理。'
                elif not restore:
                    note = '回读显示 TUN 未开启，请重新检测。'
            except Exception:
                pass
            cause = str(exc) if isinstance(exc, (CaptureProblem, TunChangeError)) else 'TUN 切换未确认。'
            raise CaptureProblem(failure_state(exc, 'tun_unknown'), cause + ' ' + note,
                                 recovery=recovery) from exc

    def proxy(self, *, exclusive=None, expected_tun=None):
        """Switch to WinINet. Roll back only a TUN we actually disabled."""
        self.port_only_selected = False
        require_no_handoff(self.backend)
        if exclusive is None:
            exclusive = not self.advanced
        before = self._tun()
        if expected_tun is not None and before != expected_tun:
            raise CaptureProblem('capture_changed', '确认期间 TUN 状态已变化，未执行切换。')
        owned = self._lease()
        plan = self._plan(before, owned, proxy=True, tun=before and not exclusive)
        ledger = RestoreLedger()
        if owned:
            if before and exclusive:
                require_no_handoff(self.backend)
                self._finish_off()
                ledger.tun_disabled = True
            self._verify(plan, ledger)
            return
        self._free()
        _require_external_off()
        restore = before and exclusive
        try:
            if restore:
                require_no_handoff(self.backend)
                self.off()
                ledger.tun_disabled = True
            expected = before and not exclusive
            if self._tun() != expected:
                raise CaptureProblem('capture_changed', 'TUN 状态已变化，请核对接管方式。')
            _require_external_off()
            self._take_checked(expected, plan, ledger)
        except Exception as exc:
            if not restore:
                raise
            cause = str(exc) if isinstance(exc, (CaptureProblem, TunChangeError)) else '系统代理启用失败。'
            note, recovery = self._recover_tun()
            raise CaptureProblem(failure_state(exc, 'proxy_unknown'), cause + ' ' + note,
                                 recovery=recovery) from exc

    def off(self):
        self._check()
        if tun_state(self.core.api.set_tun(False)) or self._tun():
            raise CaptureProblem('tun_mismatch', '未确认 TUN 已关闭，请重新检测。')

    def _finish_off(self):
        """When disabling is the goal, confirm a lost reply without a second PATCH."""
        try:
            self.off()
        except Exception as exc:
            try:
                if not self._tun():
                    return
            except Exception:
                pass
            raise CaptureProblem(failure_state(exc, 'tun_unknown'),
                                 '未确认 TUN 已关闭，请重新检测接管状态。') from exc

    def port_only(self, *, observe_only=False):
        self.port_only_selected = False
        owned = self._lease()
        before = self._tun()
        plan = self._plan(before, owned, proxy=False, tun=False)
        ledger = RestoreLedger()
        if observe_only and (before or owned):
            raise CaptureProblem('capture_changed', '接管状态已变化，请重新确认解除接管。')
        if before:
            self._finish_off()
            ledger.tun_disabled = True
        if owned:
            lease = self.backend.lease
            if not self._lease() or self.backend._lease_tag != plan.lease:
                raise CaptureProblem('lease_changed', '代理租约已变化，未确认解除接管。请重新核对。')
            try:
                self._release()
                ledger.released = plan.lease
                receipt = lease.last_restored
                if not receipt or receipt[0] != plan.lease:
                    raise CaptureProblem('lease_changed', '原租约未确认归还，请重新核对。')
                ledger.restored_registry = receipt[1]
            except OSError as exc:
                raise CaptureProblem(failure_state(exc, 'restore_pending'),
                                     '未确认系统代理已还原。请在「连接与订阅」重试断开。') from exc
        external_proxy = self._verify(plan, ledger)
        self.port_only_selected = True
        if plan.external_tun is not False or (not owned and external_proxy):
            return '仅本机端口已核实。已保留外部代理、PAC 或 TUN，请核对实际流量范围。'
        return '已解除本软件的接管。本机端口仍可用，其他应用可能直连。'
