"""Windows per-user manual proxy switch. No system-wide changes or TUN writes."""
import hashlib
import threading
import time
from tkinter import messagebox
from egress_probe import _loopback_owners
from monitor import Controller, local_controller_port, read_windows_proxy_state
from standalone import mode
from standalone.backend import _start_guard
from standalone.proxy import Lease, lease_pending
from standalone.sources import Problem
from ui_kit import PillButton


def endpoint(runtime):
    p = runtime.get('mixed-port') or runtime.get('port')
    return p if type(p) is int and 0 < p <= 65535 else 0


def describe(state, port, managed=False):
    server = state.get('server', '').strip().lower()
    if state.get('enabled') is None:
        return '未知', 'unknown'
    if managed:
        if (state.get('enabled') and server == f'127.0.0.1:{port}' and not state.get('pac')):
            return f'开 · {port}', 'release'
        return '待还原', 'release'
    if state.get('pac'):
        return ('PAC + 手动' if state.get('enabled') else 'PAC'), 'external'
    if not state.get('enabled'):
        return ('关 · 自动检测' if state.get('auto') else '关'), 'enable'
    if port and server in (f'127.0.0.1:{port}', f'localhost:{port}'):
        return f'开 · {port}', 'disable'
    return '其他代理', 'external'


def verified_owner(settings, port, previous=None):
    control = local_controller_port(settings.api)
    if not control or not port or port == control:
        raise Problem('请连接本机 FlClash 并确认已启用 HTTP 或混合端口。')
    owners = _loopback_owners({control,port})
    pid = owners.get(control)
    if (not pid or owners.get(port) != pid or previous and pid != previous
            or endpoint(Controller(settings).configs()) != port):
        raise Problem('未能确认控制器和代理端口属于同一本机进程，未更改系统代理。')
    return pid


class LeaseChanged(Problem):
    pass


def _restore(lease, tag):
    if not tag or not lease.path.exists():
        raise LeaseChanged('本次代理租约已失效，未执行还原。')
    note = lease.release(tag)
    if lease.path.exists():
        raise LeaseChanged('代理租约已变化，已保留当前设置。')
    return note or '已还原启用前的 Windows 代理设置。'


def change(settings, lease, action, port, expected, launch_guard, *, verified=None, tag=None):
    if action=='release':
        return _restore(lease, tag)
    pid = verified_owner(settings, port)
    if read_windows_proxy_state() != expected or describe(expected,port)[1] != action:
        raise Problem('Windows 代理状态已变化，请重新确认。')
    if action=='enable':
        if not callable(launch_guard):
            raise Problem('无法启动代理还原保护，未更改系统代理。')
        def prepare(generation):
            nonlocal tag
            launch_guard(generation)
            tag = generation
        lease.acquire(port, prepare)
        try:
            confirmed = verified_owner(settings,port,pid)
            if verified is not None:
                verified(confirmed)
        except Exception:
            note = _restore(lease, tag)
            raise Problem('代理端口发生变化。' + note) from None
        return f'系统代理已启用 · 127.0.0.1:{port}，退出监控器时自动还原。'
    if action!='disable':
        raise Problem('当前代理不是已确认的本机端口，已保留原设置。')
    # This is a user-confirmed off operation for the exact local endpoint.
    # Do not delete its address/bypass settings or overwrite a different owner.
    snap = lease.registry.read()
    if (snap.get('ProxyEnable') != [1,4] or not snap.get('ProxyServer')
            or snap['ProxyServer'][0] != expected['server'] or (snap.get('AutoConfigURL') or [''])[0]
            or snap != lease.registry.read()):
        raise Problem('代理状态已变化，未关闭。')
    lease.registry.write('ProxyEnable',[0,4])
    lease.registry.notify()
    if read_windows_proxy_state().get('enabled') is not False:
        raise Problem('其他程序可能重新启用了代理，请核对当前状态。')
    return '已关闭 Windows 手动代理，原地址和绕过列表保留。'


def restore_independent(app, *, displayed_tag=None):
    """Confirmation and worker both bind to the same historical lease."""
    backend = app.backend
    lease = backend.lease
    try:
        tag = lease.recovery_tag()
        if displayed_tag is not None and tag != displayed_tag:
            raise LeaseChanged('代理租约已变化，请重新核对后再还原。')
    except (OSError, Problem) as exc:
        app.display(str(exc) if isinstance(exc, Problem) else '历史代理租约不可读，请核对权限后重试。', '#deab22')
        return
    if not messagebox.askyesno('还原历史代理', '确认原会话已退出，按这份租约还原 Windows 代理设置吗？',
                               parent=app.root, default='no'):
        return

    def restore():
        with backend._connection_lock:
            if backend.core or app.backend is not backend or backend.lease is not lease:
                raise LeaseChanged('连接已变化，请重新核对后再还原。')
            return lease.restore_pending(tag)

    app._work('release', '正在核对并还原上次代理设置', restore)


class ProxyBar:
    def __init__(self, app):
        self.app = app
        self.busy = False
        self.next = 0
        self.guard = None
        self.owner = None
        self.lease_tag = None
        self.rollback_pending = False
        self.operation = None
        self.release_failures = 0
        self.retry_at = 0.
        self.misses = 0
        self.lease = app.backend.lease if app.independent else Lease(mode.data_dir()/'classic')
        self.button = PillButton(app.status_bar.body, text='系统代理 · 读取中',command=self.toggle,
                                 variant='tonal',padx=9,pady=5)
        self.button.pack(side='right',before=app.status_label,padx=(5,0))
        app._themed_widgets.append(self.button)
        self.refresh()

    def port(self):
        if self.app.independent:
            c = self.app.backend.core
            return c.port if c else 0
        return endpoint(self.app.runtime)

    def refresh(self, force=False):
        if self.busy or not force and time.monotonic()<self.next:
            return
        self.next = time.monotonic()+3
        app = self.app
        state = read_windows_proxy_state()
        pending = lease_pending(self.lease.path)
        label, action = describe(state,self.port(),pending)
        if app.independent and not app.backend.core and pending:
            label, action = '待还原', 'release'
        self._recovery_tag = None
        if app.independent and not app.backend.core and action == 'release':
            try:
                self._recovery_tag = self.lease.recovery_tag()
            except (OSError, Problem):
                self._recovery_tag = ''
        if action == 'release' and self.release_failures:
            label = '重试还原' if self.release_failures >= 3 else '待还原'
        self.button.set_text('系统代理 · '+label)
        marker = (state.get('enabled'), bool(state.get('pac')), action, label)
        if marker != getattr(self, '_displayed_proxy', None):
            self._displayed_proxy = marker
            app._home_proxy, app._home_pac = marker[:2]
            if getattr(app,'active_page',None)==5:
                app._refresh_home()
            elif (app.independent and getattr(app,'active_page',None)==6
                  and getattr(app, 'ready', False) and not app.local_task):
                app._local_view()
        if (not force and not app.independent and action=='release' and self.guard is not None
                and not app.runtime_busy and self.release_failures < 3 and time.monotonic() >= self.retry_at):
            if getattr(self, 'rollback_pending', False):
                self.begin('release', self.port(), state)
                return
            if not self.owner:
                return
            ctl,port,pid = self.owner
            try:
                current = _loopback_owners({ctl,port}, distinguish_failure=True)
            except OSError:
                current = None
            # An ambiguous PID is inconclusive for that socket only. An absent
            # listener or a different PID on the other socket is still evidence.
            missing = current is not None and any(
                k not in current or current[k] is not None and current[k] != pid for k in (ctl,port))
            self.misses = self.misses + 1 if missing else 0
            if self.misses >= 2:
                self.begin('release',port,state)

    def toggle(self):
        app = self.app
        if self.busy or app._restore_blocked() or getattr(app,'local_task','') or app.downloading_update:
            app.display('请等待正在进行的操作结束。','gray')
            return
        state,port = read_windows_proxy_state(),self.port()
        pending = lease_pending(self.lease.path)
        label,action = describe(state,port,pending)
        if app.independent and not app.backend.core:
            shown = getattr(self, '_recovery_tag', None)
            if shown is not None or pending:
                return restore_independent(app, displayed_tag=shown)
        if action in ('external','unknown'):
            app.display('检测到其他代理或 PAC。请先关闭原代理，再开启本机代理。' if action=='external'
                        else '无法读取 Windows 代理状态，未更改设置。','#deab22')
            return
        if app.independent:
            if not app.backend.core:
                if app.backend.sources.active:
                    app._toggle(system=True)
                else:
                    app.select_page(6)
                    app.display('导入订阅后再连接并启用系统代理。','gray')
                return
            if action=='disable':
                app.display('该地址由其他程序设置，请先在原程序关闭。','#deab22')
                return
            app._proxy()
            return
        if action!='release' and (not port or app.connection_stale or not app.data):
            app.refresh_runtime(manual=True)
            app.display('请先连接本机 FlClash，确认混合端口后再点击。','gray')
            return
        message = (f'将当前用户的 Windows 手动代理设为 127.0.0.1:{port}。退出监控器时还原。'
                   if action=='enable' else f'关闭当前指向本机 {port} 端口的 Windows 手动代理？')
        if action == 'release' and not self.lease_tag:
            try:
                tag = hashlib.sha256(self.lease.path.read_bytes()).hexdigest()
            except OSError:
                app.display('无法读取历史租约，请刷新后重试。', '#deab22')
                return
            if messagebox.askyesno('还原历史代理', '发现其他会话的代理记录。请确认原会话已退出。要还原这份记录吗？',
                                   parent=app.root, default='no') and not self.busy:
                self.begin(action, port, state, recovery_tag=tag)
            return
        if action=='release' or messagebox.askyesno('系统代理',message+'\n不会更改 TUN。',parent=app.root,default='no'):
            self.begin(action,port,state)

    def begin(self,action,port,state,*,recovery_tag=None):
        app,s = self.app,self.app.s
        self.busy = app.runtime_busy = True
        self.operation = action
        self.button.set_text('系统代理 · 核对中')
        def launch(tag):
            self.guard = _start_guard(tag,classic=True)
            self.lease_tag = tag
        def verified(pid):
            # Use the exact PID rechecked by change(), never trust a later listener.
            self.owner = local_controller_port(s.api),port,pid
        def run():
            ok = False
            try:
                self.lease.path.parent.mkdir(exist_ok=True,parents=True)
                msg = change(s,self.lease,action,port,state,launch,verified=verified,tag=recovery_tag or self.lease_tag)
                if action!='enable':
                    self.owner = self.lease_tag = None
                ok = True
            except LeaseChanged as exc:
                self.owner = self.lease_tag = self.guard = None
                self.rollback_pending = False
                msg = str(exc)
            except Exception as exc:
                msg = str(exc) if isinstance(exc,Problem) else '未确认系统代理状态，请核对后重试。'
                if action=='enable' and self.lease_tag and self.lease.path.exists():
                    self.rollback_pending = True
                    msg = '启用代理后核对或还原未完成，已安排重试。可点击「系统代理 · 待还原」。'
            app.events.put(('proxy_changed',ok,msg))
        try:
            threading.Thread(target=run,daemon=True).start()
        except RuntimeError:
            self.done(False, '无法启动代理核对，请稍后重试。')

    def done(self,ok,msg):
        self.busy = self.app.runtime_busy = False
        self.app.runtime_next_due = 0
        if ok or not self.lease.path.exists():
            self.rollback_pending = False
            self.release_failures = self.misses = 0
            self.retry_at = 0.
        elif self.operation == 'release' or getattr(self,'rollback_pending',False):
            self.release_failures = min(3, self.release_failures + 1)
            self.retry_at = time.monotonic() + (15 if self.release_failures == 1 else 30)
            if self.release_failures >= 3:
                msg += ' 已停止自动重试，点「系统代理 · 重试还原」。'
        self.operation = None
        # A completion may repaint, never enqueue another release inline.
        self.refresh(True)
        self.app.display(msg,'#219b67' if ok else '#deab22')

    def close(self):
        if self.busy:
            return False
        try:
            if self.app.independent:
                if self.app.local_task or getattr(self.app.app_routes, 'writing', False):
                    return False
                self.app.backend.release_before_shutdown()
            elif self.lease_tag:
                # The classic controller remains alive after our window closes.
                self.lease.release(self.lease_tag)
                if self.guard:
                    self.guard.wait(timeout=3)
                self.owner = self.lease_tag = self.guard = None
                self.rollback_pending = False
        except Exception:
            return False
        return True
