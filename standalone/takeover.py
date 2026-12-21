"""Coordinate the independent core and its reversible WinINet lease.

The Desktop serializes operations. A failed HTTP reply is not proof that a
write failed: check the same core again before any compensating action.
"""
from contextlib import contextmanager
from . import windows_tun
from .capture_center import (CaptureState, inspect_capture, handoff, restore_handoff,
                             keep_flclash, archive_handoff, _record, _tag)
from .sources import Problem
from file_ops import atomic_write


HANDOFF_PENDING = ('仍有 FlClash 交接记录，已暂停新的系统代理和 TUN 接管。'
                   '请到「连接与订阅 → 接管中心」点「还给 FlClash」。'
                   '若已自行恢复或更换客户端，可核对后归档旧记录。')


def handoff_pending(backend):
    """Only confirmed absence permits ordinary capture, even after a restart."""
    try:
        _record(backend).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def require_no_handoff(backend):
    if handoff_pending(backend):
        raise Problem(HANDOFF_PENDING)


def prefer_advanced(root):
    try:
        return (root / 'capture-ui').read_bytes() == b'advanced\n'
    except OSError:
        return False


def set_advanced(root, enabled):
    atomic_write(root / 'capture-ui', b'advanced\n' if enabled else b'auto\n')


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
    if pending or owned:
        return title
    if getattr(app, '_home_pac', False):
        return title + ' · 外部 PAC'
    proxy = getattr(app, '_home_proxy', None)
    if proxy is True:
        return title + ' · 外部系统代理'
    if proxy is None:
        return title + ' · 系统代理待核对'
    return title


def tun_state(data):
    value = (data.get('tun') or {}).get('enable')
    if type(value) is not bool:
        raise Problem('内核未返回 TUN 状态，请重新检测。')
    return value


class Capture:
    def __init__(self, backend, core):
        self.backend = backend
        self.core = core
        self.advanced = prefer_advanced(backend.root)

    def _check(self):
        if self.backend.core is not self.core or not self.core.owned():
            raise Problem('本机代理已变化，已停止切换。请重新检测。')

    def _tun(self):
        self._check()
        enabled = tun_state(self.core.api.configs())
        self._check()
        return enabled

    def _lease(self):
        lease = self.backend.lease
        if not lease.path.exists():
            return False
        if (not self.backend._lease_tag or not lease.owns(self.core.port)
                or _tag(lease.path) != self.backend._lease_tag):
            raise Problem('系统代理归属已变化。请先核对 Windows 代理设置。')
        return True

    def _free(self):
        state = self.backend.lease.registry.read()
        if (state.get('AutoConfigURL') or [''])[0] or (state.get('ProxyEnable') or [0])[0]:
            raise Problem('Windows 已有其他代理或 PAC，已保留原设置。')

    def _release(self):
        note = self.backend.release_proxy()
        if note or self.backend.lease.path.exists():
            raise Problem(note or '未确认系统代理已还原，已停止切换。')
        self._free()

    def _recover_proxy(self):
        # Never reacquire over another application or an unconfirmed TUN.
        if handoff_pending(self.backend):
            return False
        if not self._tun() and not self._lease() and windows_tun.other_tun() is False:
            self._free()
            require_no_handoff(self.backend)
            self.backend.take_proxy()
            return True
        return False

    def before_elevation(self):
        """Do not ask the current instance to quit for an already blocked change."""
        require_no_handoff(self.backend)
        self._check()
        owned = self._lease()
        if not owned:
            self._free()
        external = windows_tun.other_tun()
        if external is not False:
            raise Problem(windows_tun.CONFLICT if external else windows_tun.UNKNOWN)
        if self._tun() or self._lease() != owned:
            raise Problem('接管状态已变化，请重新检测。')
        if not owned:
            self._free()
        require_no_handoff(self.backend)
        return owned

    @contextmanager
    def enabling_tun(self):
        """Shared by settings, connection page and protection changes."""
        require_no_handoff(self.backend)
        self._check()
        if self._tun():
            # A strict-route PATCH may carry enable=true for an existing TUN.
            require_no_handoff(self.backend)
            yield
            return
        owned = self._lease()
        restore = False
        if not owned:
            self._free()
        elif not self.advanced:
            require_no_handoff(self.backend)
            self._release()
            restore = True
        try:
            self._check()
            if windows_tun.other_tun() is not False:
                raise Problem('外部 TUN 状态发生变化，请到接管中心重新检测。')
            if not self._lease():
                self._free()
            require_no_handoff(self.backend)
            yield
        except Exception as exc:
            if not restore:
                raise
            try:
                restored = self._recover_proxy()
            except Exception:
                restored = False
            note = '已恢复原系统代理。' if restored else '接管状态待核对，请检查 TUN 和系统代理。'
            cause = str(exc) if isinstance(exc, (Problem, ValueError)) else 'TUN 切换未确认。'
            raise Problem(cause + ' ' + note) from exc

    def proxy(self, *, exclusive=None, expected_tun=None):
        """Switch to WinINet. Roll back only a TUN we actually disabled."""
        require_no_handoff(self.backend)
        if exclusive is None:
            exclusive = not self.advanced
        before = self._tun()
        if expected_tun is not None and before != expected_tun:
            raise Problem('确认期间 TUN 状态已变化，未执行切换。')
        if self._lease():
            if before and exclusive:
                require_no_handoff(self.backend)
                self.off()
            return
        self._free()
        external = windows_tun.other_tun()
        if external:
            raise Problem(windows_tun.CONFLICT)
        if external is None:
            raise Problem(windows_tun.UNKNOWN)
        restore = before and exclusive
        if restore:
            require_no_handoff(self.backend)
            self.off()
        try:
            if self._tun() != (before and not exclusive):
                raise Problem('TUN 状态已变化，请核对接管方式。')
            if windows_tun.other_tun() is not False:
                raise Problem('FlClash 状态已变化，请到接管中心重新检测。')
            require_no_handoff(self.backend)
            self.backend.take_proxy()
        except Exception as exc:
            if not restore:
                raise
            try:
                self._check()
                self._free()
                if self._lease() or self._tun() or windows_tun.other_tun() is not False:
                    raise Problem('归属已变化。')
                require_no_handoff(self.backend)
                self.core.api.set_tun(True)
                restored = self._tun()
            except Exception:
                restored = False
            message = '已恢复原 TUN。' if restored else '未确认恢复，当前应用可能直连，请重新检测。'
            raise Problem('系统代理启用失败。' + message) from exc

    def off(self):
        self._check()
        if tun_state(self.core.api.set_tun(False)) or self._tun():
            raise Problem('未确认 TUN 已关闭，请重新检测。')

    def port_only(self):
        self._lease()
        if self._tun():
            self.off()
        if self._lease():
            self._release()
        return '已解除本软件的接管。本机端口仍可用，其他应用可能直连。'
