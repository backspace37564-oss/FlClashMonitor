"""Network first aid for both Windows modes. Measurements never become switching evidence."""
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, replace
from uuid import uuid4
import socket
import threading
import time
import tkinter as tk
from tkinter import messagebox

from diagnostics import redact_text, shared_submenu
from standalone import pair_policy
from monitor import (ControllerHTTPError, ProbeCoordinator, ProbeUnavailable, candidate_pool,
                     controller_backoff, group_policy, nested_node,
                     read_windows_proxy_state)
from network_watch import Watch, current_network
from probe_recheck import (RescueIdentity, diff_identity, recheck_failures, review_wait,
                           submenu_state, target_cooling)
from system_proxy import describe, endpoint
from traffic_watch import ControllerSource
from ui_kit import CardFrame, FONT_BOLD, FONT_SM, PillButton

SLOTS = {'google': 'Google / Antigravity', 'codex': 'Codex 国际', 'other': '其他流量'}
AUTO_INTERVAL = 180


@dataclass(frozen=True)
class Advice:
    title: str
    detail: str
    button: str = '完整自查'
    action: str = 'diagnostics'
    evidence: str = ''


HISTORY_LIMIT = 12


@dataclass(frozen=True)
class RescueView:
    """Read-only Phase 4 contract. No endpoint, password, controller or raw snapshot."""
    task_id: str
    slot: str
    group: str
    observed_at: float
    title: str
    detail: str
    evidence: str
    status: str
    reason: str
    can_apply: bool
    can_retry: bool
    can_recheck: bool


def _eligibility(app):
    backend = getattr(app, 'backend', None)
    core = getattr(backend, 'core', None)
    return (bool(getattr(app, 'connection_stale', False)), bool(getattr(app, 'config_read_failed', False)),
            bool(getattr(app, 'connection_loss', False)), bool(getattr(app, '_port_misses', 0)),
            bool(getattr(getattr(core, 'live', None), 'failed', False)),
            bool(getattr(getattr(backend, 'sources', None), 'recovery_required', False)))



def automatic_allowed(settings, slot):
    group = settings.route_bindings.get(slot)
    return bool(slot in SLOTS and group and not settings.paused
                and group_policy(settings, group)['monitor_enabled'])


def failed_slot(settings, results):
    """A group timeout, a missing group reply and a rejected request are distinct."""
    for slot in SLOTS:
        group = settings.route_bindings.get(slot)
        r = results.get(group)
        if (not automatic_allowed(settings, slot) or not r or r.group != group
                or r.error or r.retry_after or r.switch or r.pending):
            continue
        own = getattr(r.values, 'own', r.values)
        if len(own) >= 2 and all(n in r.values and r.values[n] is None for n in own):
            return slot
    return ''


def baseline(valid=lambda: True):
    """Explicit opt-in only. One fixed public HTTPS origin. No user cookies or proxy auth."""
    import requests
    if not valid():
        return None
    try:
        socket.getaddrinfo('www.baidu.com', 443, type=socket.SOCK_STREAM)
    except OSError:
        return '系统 DNS 未能解析测试域名，暂无法判断线路。'
    if not valid():
        return None
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.head('https://www.baidu.com/', timeout=(3, 4), allow_redirects=False) as response:
                return f'系统 DNS 可解析，国内 HTTPS 收到 HTTP {response.status_code}。'
    except requests.RequestException:
        return '系统 DNS 可解析，国内 HTTPS 连接失败。请核对网络或登录认证。'


def sample(settings, data, slot, source, valid, external):
    if not valid():
        return None
    independent = source.backend is not None
    if independent and external is not False:
        return Advice('FlClash 正在使用 TUN' if external else 'FlClash 接管状态待确认',
                      '暂不改动系统代理和线路。可让 FlClash 继续管理，或核对后交给独立模式。',
                      '检查接管', 'capture', 'external_tun' if external else 'conflict')
    api = source.controller(settings)
    runtime = api.configs()
    if not valid():
        return None
    proxy, action = describe(read_windows_proxy_state(), endpoint(runtime))
    info = runtime.get('tun')
    tun = info.get('enable') if isinstance(info, dict) else None
    line = f'系统代理 {proxy} · TUN ' + ('开' if tun is True else '关' if tun is False else '未知')
    if independent and action == 'external':
        return Advice('系统使用了外部代理或 PAC', line + '。请核对应用是否经过本机端口。',
                      '检查接管', 'capture', 'external_proxy')
    if runtime.get('mode') != 'rule':
        return Advice('当前没有使用规则模式', line + '。按应用和服务分流可能未生效。', '核对分流', 'routes', 'not_rule')
    if independent and type(tun) is not bool:
        return Advice('独立内核没有确认 TUN 状态', line + '。请在接管中心重新检测，已保留当前连接。',
                      '检查接管', 'capture', 'tun_unknown')
    if not slot or not data:
        return Advice('控制器可用', line + '。详细自查可核对规则、服务入口和当前节点。')
    group = settings.route_bindings[slot]
    policy = group_policy(settings, group)
    submenu = submenu_state(settings, data, group)
    leaf = nested_node(data, group, settings)
    if leaf:
        names = (leaf,)
        path = shared_submenu(settings, data, group, leaf) or f"子组「{data[group]['now']}」 → 当前节点「{leaf}」。"
        line = redact_text(f'「{group}」 · {path}', settings.secret) + line
    elif submenu:
        return Advice('当前子组路径未确认', line + '。请核对当前子组及其选中的代理节点。', '查看节点', 'nodes', 'no_pool')
    else:
        pool = candidate_pool(data, group, policy)
        names = pool.nodes if pool.regions else ((pool.current,) if pool.current in pool.members else ())
        if tag := policy.get(pair_policy.FIELD):
            pair = pair_policy.observed(data, pool.current, tag)
            if not pair:
                return Advice('同机备用待重新核对', pair_policy.REVIEW, '查看节点', 'nodes', 'no_pool')
            names = tuple(n for n in names if n in pair)
        if policy['pinned_node']:
            names = (policy['pinned_node'],) if policy['pinned_node'] in names else ()
    if not names:
        return Advice('当前范围内没有候选节点', line + '。核对已选地区、锁定和启用的订阅。', '查看节点', 'nodes', 'no_pool')
    result = recheck_failures(settings, data, group=group, names=names, source=source, valid=valid)
    if (not valid() or result.status in ('cancelled', 'outdated')
            or submenu != submenu_state(settings, data, group)):
        return None
    source.check()
    title = SLOTS[slot] + ' · '
    detail = line + '。' + result.text()
    if result.status == 'cross_only':
        return Advice(title + '对照目标可达', detail, '检查服务', 'diagnostics', 'cross_only')
    if result.status == 'recovered':
        if result.current_status == 'success':
            return Advice(title + '当前节点有响应', detail, evidence='current')
        if result.current_status in ('timeout', 'failed'):
            return Advice(title + '当前节点未连通，候选有响应', detail, '复查本组', slot, 'current_failed')
        return Advice(title + '候选有响应，当前节点未确认', detail, '复查本组', slot, 'candidate')
    if result.status == 'unreachable':
        return Advice(title + '抽测未连通', detail, '检查基础网络', 'baseline', 'unreachable')
    evidence = {'denied':'denied', 'throttled':'limited'}.get(result.status, 'unknown')
    reason = {'denied': '控制器拒绝访问', 'throttled': '控制器限流', 'budget': '复测达到时间上限',
              'busy': '已有复查正在进行', 'cooldown': '测速目标正在冷却', 'empty': '没有可复测的节点',
              'inconclusive': '未获得有效读数'}.get(result.status, '暂未确认')
    if result.status == 'denied':
        return Advice(title + reason, detail, '检查连接', 'connect', evidence)
    if result.status in ('throttled', 'busy'):
        return Advice(title + reason, detail, '查看日志', 'log', evidence)
    return Advice(title + reason, detail, evidence=evidence)


def review(settings, data, slot, source, valid):
    from standalone.windows_tun import other_tun
    try:
        if not valid():
            return None
        conflict = other_tun() if source.backend is not None else False
        if valid():
            return sample(settings, data, slot, source, valid, conflict)
    except (ProbeUnavailable, ControllerHTTPError) as exc:
        if getattr(exc, 'status_code', 0) in (401, 403):
            return Advice('控制器拒绝访问', '请核对连接和控制器密钥。未判定节点失效。', '检查连接', 'connect')
        return Advice('暂时无法完成控制器请求', '保持当前线路，等待控制器恢复后再复查。', '检查连接', 'connect')
    except Exception:
        return Advice('控制器状态未确认', '本次未修改设置。检查连接及端口归属后重试。', '检查连接', 'connect')
    return None


def button_layout(width, widths, gap=5):
    """Choose a grid that fits even when the two rows have different widest cells."""
    for columns in (len(widths), 2):
        if columns <= len(widths):
            used = sum(max(widths[i::columns]) for i in range(columns))
            if used + gap * (columns - 1) <= width:
                return columns
    return 1


class _AdviceButton(PillButton):
    """Never turn a mouse release into consent for a newly displayed action."""
    def __init__(self, *args, target, **kwargs):
        self._target = target
        self._pressed_target = None
        super().__init__(*args, **kwargs)

    def _on_press(self, event=None):
        self._pressed_target = None if self._disabled else self._target()
        super()._on_press(event)

    def _on_click(self, event=None):
        target, self._pressed_target = self._pressed_target, None
        if event is not None and (target is None or target != self._target()):
            self._pressed = False
            self._refresh(False)
            return
        super()._on_click(event)


class RescuePanel:
    """Small in-place panel, shared by the dashboard, diagnostics and the tray."""
    _history_open = False
    _record_view = None
    history_button = None
    task_id = ''
    confirming = False
    slot = ''
    pref_key = ''

    def __init__(self, app, path):
        self.app, self.watch = app, Watch(path)
        self._history_open = False
        self.slot = ''
        self.history = deque(maxlen=HISTORY_LIMIT)
        self.task_id = ''
        self._record_view = None
        self.task = self.pending = self.stamp = None
        self.next_auto = 0.
        self.revalidate = ''
        self.advice = None
        self.automatic = self.confirming = False
        self.network_epoch = 0
        self.pref_key = ''
        self._layout = None
        self.card = CardFrame(app.main_area, padx=10, pady=6)
        app._themed_widgets.append(self.card)
        body = self.card.body
        body.grid_columnconfigure(0, weight=1)
        # In very short work areas, reserve the button rows before the detail.
        body.grid_rowconfigure(2, weight=1)
        self.bar = tk.Frame(body, bd=0)
        app._card_frames.append(self.bar)
        self.hide = PillButton(self.bar, text='收起', command=self.close, padx=8, pady=3)
        self.repeat = _AdviceButton(self.bar, text='复查', command=self._repeat_visible, padx=8, pady=3,
                                     target=lambda: (self.task_id, self.stamp))
        self.act = _AdviceButton(self.bar, text='完整自查', command=lambda: self.apply(self.task_id), variant='primary',
                                 target=lambda: (self.task_id, self.advice, self.stamp), padx=8, pady=3)
        self.pref = _AdviceButton(self.bar, text='本网络静默', command=self.preference,
                                  target=lambda: (self.pref_key, self.watch.muted), padx=8, pady=3)
        self.history_button = PillButton(self.bar, text='历史', command=self._toggle_history, padx=8, pady=3)
        app._themed_widgets.append(self.history_button)
        app._themed_widgets.extend((self.hide, self.repeat, self.act, self.pref))
        self.head = tk.Label(body, font=FONT_BOLD, anchor='w', justify='left')
        self.detail = tk.Label(body, font=FONT_SM, anchor='w', justify='left', wraplength=400)
        self.detail.grid(row=2, column=0, columnspan=2, sticky='ew', pady=(3, 0))
        app._text_labels.append(self.head)
        app._muted_labels.append(self.detail)
        body.bind('<Configure>', lambda event: self.layout(event.width))

    def layout(self, width):
        if not self.advice or width <= 1:
            return
        # Preserve the compact two-row layout for a single observation.
        show_history = bool(self.history_button) and (len(getattr(self, 'history', ())) > 1 or self._history_open)
        buttons = (self.act, self.repeat) + ((self.pref,) if self.pref_key else ()) + (self.hide,)
        if show_history:
            buttons += (self.history_button,)
        elif self.history_button is not None:
            self.history_button.grid_forget()
        widths = [b.content_width() for b in buttons]
        layout = width, tuple(widths), self.advice.title
        if layout == self._layout:
            return
        self._layout = layout
        for label in (self.head, self.detail):
            label.configure(wraplength=max(1, width - 6))
        columns = button_layout(width, widths)
        inline = self.head.winfo_reqwidth() + 10 + sum(widths) + 5 * (len(buttons) - 1) <= width
        self.head.grid(row=0, column=0, columnspan=1 if inline else 2, sticky='ew')
        self.bar.grid(row=0 if inline else 1, column=int(inline), columnspan=1 if inline else 2,
                      sticky='e', pady=(0 if inline else 3, 0))
        if not self.pref_key:
            self.pref.grid_forget()
        for i, button in enumerate(buttons):
            row, col = divmod(i, columns)
            button.grid(row=row, column=col, sticky='e', padx=(5 if col else 0, 0), pady=(3 if row else 0, 0))

    def network_key(self):
        return self.watch.network.key if self.watch.network and not self.watch.pending else ''

    def preference(self):
        if self.app.closing or not self.advice:
            return
        key = self.pref_key
        fresh = self.observe(time.monotonic(), force=True)
        if not fresh or not self.advice or not key or key != self.network_key():
            self.app.display('网络身份待确认，未更改静默设置。', '#deab22')
            return
        try:
            self.watch.toggle()
        except OSError:
            self.app.display('没有保存网络偏好。', '#deab22')
        if self.watch.muted and self.automatic:
            self.close()
            return
        self.draw()

    def draw(self):
        if not self.advice:
            return
        a = self.advice
        self.head.configure(text=a.title)
        detail = a.detail
        if self._history_open:
            lines = []
            for record in reversed(self.history_views()):
                status = {'old_environment': '旧环境记录', 'expired': '已过期 · 180 秒',
                          'blocked': '待核对'}.get(record.status, '只读历史')
                at = time.strftime('%H:%M', time.localtime(record.observed_at))
                lines.append(f'{at}  {status}  ·  {record.title}')
            detail += '\n' + ('\n'.join(lines[:3]) or '没有最近的手动检测记录。')
        self.detail.configure(text=detail)
        self.act.set_text(a.button or '检测中…')
        view = self.projection()
        allowed = (view.can_recheck if a.action == 'retry' else view.can_apply) if view else True
        self.act.configure(state='normal' if a.action and allowed and not self.confirming else 'disabled')
        self.repeat.configure(state='disabled' if (self.pending or self.task or self.confirming) else 'normal')
        self.pref_key = self.network_key()
        if self.pref_key:
            self.pref.set_text('恢复自动提示' if self.watch.muted else '本网络静默')
        if not self.card.winfo_manager():
            self.card.pack(fill='x', pady=(0, 8), before=self.app.page_host)
        self.layout(self.card.body.winfo_width())

    def _toggle_history(self):
        self._history_open = not self._history_open
        self.history_button.set_text('收起历史' if self._history_open else '历史')
        self.draw()

    def close(self):
        self.pending = self.advice = self.task = self.stamp = None
        self.slot = self.pref_key = self.task_id = ''
        self._record_view = None
        self.automatic = False
        self.card.pack_forget()

    def state(self):
        # Worker-safe: no Tk calls, disk I/O or global quality counters.
        network = self.network_key() if getattr(self, 'watch', None) else ''
        return RescueIdentity.capture_from(self.app, self.slot, self.network_epoch, network)

    def _reason(self, now):
        changed = diff_identity(self.stamp, self.state())
        if changed:
            return changed
        if getattr(self, '_eligibility_stamp', None) not in (None, _eligibility(self.app)):
            return 'access_changed'
        if self.slot and self.stamp.group:
            if getattr(self.app, 'group_retry_until', {}).get(self.stamp.group, 0) > now:
                return 'group_backoff'
            if target_cooling(self.app.s, group_policy(self.app.s, self.stamp.group)['probe_url']):
                return 'target_cooldown'
        if now - self.shown_at >= AUTO_INTERVAL or now < self.shown_at:
            return 'expired_180s'
        return ''

    def projection(self, now=None):
        """Resolve authorization at consumption time without resetting the observation clock."""
        view = getattr(self, '_record_view', None)
        if not view:
            return None
        now = time.monotonic() if now is None else now
        reason = self._reason(now)
        if not reason:
            return view
        status = ('expired' if reason == 'expired_180s' else
                  'blocked' if reason in ('access_changed', 'target_cooldown', 'group_backoff')
                  else 'old_environment')
        if view.status != 'current' and view.status == status and view.reason == reason:
            return view
        return replace(view, status=status, reason=reason, can_apply=False, can_retry=False,
                       can_recheck=reason not in ('group_changed', 'target_cooldown', 'group_backoff'))

    def history_views(self):
        """Bounded read-only history. Old task IDs never regain authorization."""
        current = self.projection()
        result = []
        for stamp, view in getattr(self, 'history', ()):
            if current and view.task_id == current.task_id:
                view = current
            else:
                key = self.network_key() if getattr(self, 'watch', None) else ''
                reason = diff_identity(stamp, RescueIdentity.capture_from(self.app, stamp.slot,
                                                                         self.network_epoch, key))
                view = replace(view, status='old_environment' if reason else 'history',
                               reason=reason or 'superseded')
            result.append(replace(view, can_apply=False, can_retry=False, can_recheck=False))
        return tuple(result)


    def present(self, advice, *, automatic=False):
        if not advice or self.app.closing:
            return
        if advice.action:
            self.app.record('网络急救', advice.title + ' · ' + advice.detail,
                            normal=advice.evidence == 'current')
        if automatic and (self.watch.muted or self.watch.pending or self.revalidate):
            return
        if not self.slot and advice.action in SLOTS:
            self.slot = advice.action
        self.stamp = self.state()
        self.shown_at = time.monotonic()
        self._eligibility_stamp = _eligibility(self.app)
        self.automatic = automatic
        self.advice = advice
        self.task_id = getattr(self, '_delivering_id', '') or uuid4().hex
        self._record_view = None
        if advice.action and isinstance(self.stamp, RescueIdentity):
            clean = lambda value: redact_text(value, self.app.s.secret)
            self._record_view = RescueView(
                self.task_id, self.slot, clean(self.stamp.group), time.time(), clean(advice.title),
                clean(advice.detail), clean(advice.evidence), 'current', '', True, True, True)
            if not automatic:
                if not hasattr(self, 'history'):
                    self.history = deque(maxlen=HISTORY_LIMIT)
                self.history.append((self.stamp, self._record_view))
        self.draw()

    def start_failed(self, error):
        self.close()
        if getattr(error, 'code', '') == 'standby':
            group = error.target_group
            if (not self.app.independent or not pair_policy.allowed(self.app.s, group)
                    or group_policy(self.app.s, group).get(pair_policy.FIELD) != error.standby_tag):
                return
            self.slot = next(key for key in SLOTS if self.app.s.known_bindings.get(key) == group)
            self.present(Advice(SLOTS[self.slot] + ' · 同机备用待核对',
                                str(error), '核对本组主备', 'standby'))
            return
        if error.conflict:
            from standalone import windows_tun
            detail = {'offline_external': windows_tun.CONFLICT, 'offline_unverified': windows_tun.UNKNOWN}
            self.present(Advice('接管需要核对', detail.get(getattr(error, 'health_state', ''), str(error)),
                                '检查接管', 'capture'))
        elif getattr(error, 'unreported', False):
            self.present(Advice('整组测速没有返回结果',
                                '暂时无法判断节点是否可用。可用原目标逐个复测已选节点，成功后仅开本机端口。',
                                '逐个复测', 'individual'))
        elif error.alternate:
            self.present(Advice('对照目标有响应', f'原测速未连通。可以改用 {error.alternate} 重新检测并仅开本机端口。'
                                '本次不修改系统代理、测速设置和分流，服务仍需复查。',
                                '换目标重试', 'alternate/' + error.alternate))
        else:
            count = getattr(error, 'tested', 0)
            title = ('锁定节点暂不可用' if getattr(error, 'locked', False) else
                     f'{count} 个节点均未通过启动检查' if count else '未能启动代理')
            detail = {
                'denied': '控制器拒绝访问。请先核对连接设置。',
                'throttled': '控制器请求过多，请稍后重试。',
                'recovered': '抽样复测已有响应，可能是暂时波动。请重新连接。',
                'inconclusive': '抽样复测没有明确结果。请检查网络或稍后重试。',
            }.get(getattr(error, 'review', ''), '先检查电脑能否联网。网络正常时，再核对订阅和测速网址。')
            self.present(Advice(title, detail, '检查基础网络', 'baseline'))

    def offline(self):
        a = self.app
        if a.config_read_failed:
            return Advice('设置未能读取', '原设置仍保留。可先重新读取。', '重读设置', 'config')
        if a.independent:
            if a.backend.sources.recovery_required:
                return Advice('订阅目录需要恢复', '先尝试使用加密副本。', '恢复目录', 'restore')
            if a.backend.core is None:
                if not a.backend.sources.active:
                    return Advice('尚未启用订阅', '可以导入订阅或已有副本。', '管理订阅', 'capture')
                return Advice('独立内核未连接', '可按当前订阅重新连接。本操作只开启本机端口，系统接管另行确认。',
                              '连接本机端口', 'reconnect')
            if not a._live():
                return Advice('独立内核尚未就绪', '请先核对端口、接管和当前连接。', '检查连接', 'connect')
        if not a.s.api or a.connection_stale:
            return Advice('控制器未连接', '保留原线路，重新核对控制器。', '检查连接', 'connect')
        return None

    def _repeat_visible(self):
        view = self.projection()
        if view and not view.can_retry:
            if view.can_recheck:
                return self.repeat_check()
            self.expired()
            return False
        return self.repeat_check(self.task_id if view else None)

    def repeat_check(self, task_id=None):
        """An old retry requires its exact task. A separate click starts a new read-only check."""
        if self.task or self.pending or not self.advice:
            return False
        if task_id is not None and task_id != getattr(self, 'task_id', None):
            self.app.display('原任务已变化，请核对最新结果。', '#deab22')
            return False
        stamp = getattr(self, 'stamp', None)
        if isinstance(stamp, RescueIdentity) and stamp.slot:
            if (self.app.s.route_bindings.get(stamp.slot) != stamp.group
                    or (stamp.group not in self.app.data and not self.offline())):
                self.expired('原组已变化')
                self.app.display('原组已变化，请重新选择要复查的组。', '#deab22')
                return False
        if task_id is not None:
            view = self.projection()
            if not view or not view.can_retry:
                self.expired()
                return False
        self.request(stamp.slot if isinstance(stamp, RescueIdentity) else self.slot)
        return True

    def blocked(self):
        a = self.app
        return (a._repair_blocked() or a._restore_blocked() or getattr(a, 'local_task', None)
                or a.app_routes.writing or getattr(a, '_recovery_confirming', False))

    def request(self, slot='', automatic=False):
        if self.app.closing or self.confirming:
            return
        now = time.monotonic()
        self.observe(now)
        if automatic:
            if (self.watch.muted or not automatic_allowed(self.app.s, slot)
                    or self.pending or self.task or self.advice or now < self.next_auto
                    or self.watch.pending or self.revalidate):
                return
            self.next_auto = now + AUTO_INTERVAL
        elif self.task:
            # Ctrl+F8 may arrive while an automatic, invisible check is running.
            if not self.advice:
                self.present(Advice('正在核对网络', '正在复查本组线路，不修改分流或当前节点。', '', ''))
            return
        elif self.pending and not self.pending[1]:
            return
        if not slot and not automatic:
            a = self.app
            slot = next((k for k in (a.route_for_group(a.s.group), *SLOTS) if k in SLOTS and
                         a.s.route_bindings.get(k) in a.data), '')
        self.slot = slot
        self.pending = (slot, automatic, now + 30, self.state())
        if not automatic:
            self.present(Advice('网络急救', '等待当前操作完成，随后只读核对接管、节点及对照目标。', '', ''))
        self.run_pending()

    def run_pending(self):
        if not self.pending or self.task:
            return
        slot, auto, deadline, stamp = self.pending
        a = self.app
        if auto and (self.watch.muted or not automatic_allowed(a.s, slot)):
            self.pending = None
            return
        if (auto or slot) and stamp != self.state():
            self.pending = None
            if not auto:
                self.expired()
            return
        if self.watch.pending or self.revalidate or (not a.config_read_failed and self.blocked()):
            if time.monotonic() < deadline:
                return
            self.pending = None
            if not auto:
                self.present(Advice('其他操作仍在进行', '本次检查已取消，可稍后复查。', '查看日志', 'log'))
            return
        self.pending = None
        if offline := self.offline():
            self.present(offline, automatic=auto)
            return
        if wait := review_wait(a.s):
            if controller_backoff(a.s, 'recheck_auth'):
                advice = Advice('控制器拒绝访问', '请先核对连接和控制器密钥。', '检查连接', 'connect')
            else:
                advice = Advice('控制器暂时繁忙', f'已暂停新的检测请求，请在 {wait} 秒后复查。', '查看日志', 'log')
            self.present(advice, automatic=auto)
            return
        if slot and (slot not in SLOTS or a.s.route_bindings.get(slot) not in a.data):
            self.present(Advice('原组已变化', '未继续复查旧策略组，请核对当前节点。', '查看节点', 'nodes'),
                         automatic=auto)
            return
        if slot and (a.group_retry_until.get(a.s.route_bindings[slot], 0) > time.monotonic()
                     or target_cooling(a.s, group_policy(a.s, a.s.route_bindings[slot])['probe_url'])):
            self.present(Advice('本组仍在等待重试', '等待冷却结束后再复查。', '查看日志', 'log'), automatic=auto)
            return
        # Recheck the closure after copying. Do not pair a new core with old nodes.
        settings, data, source = deepcopy(a.s), deepcopy(a.data), ControllerSource.capture(a)
        if stamp != self.state():
            if not auto:
                self.expired()
            return
        self.start(lambda valid: review(settings, data, slot, source, valid), auto)

    def start(self, work, auto):
        if self.task or self.app.closing:
            return
        token = self.task = object()
        state = self.task_stamp = self.state()
        self._worker_id = uuid4().hex
        access = self._task_access = _eligibility(self.app)
        if not auto:
            self.present(Advice('正在核对网络', '检查本机状态和可用线路，不修改分流或当前节点。', '', ''))

        def valid():
            return (self.task is token and not self.app.closing and self.state() == state
                    and _eligibility(self.app) == access
                    and (not auto or not self.slot or automatic_allowed(self.app.s, self.slot)))

        # Cross-target checks can have a different cooldown than the
        # original URL. Consult current settings at each dispatch boundary.
        valid.target_cooling = lambda url: target_cooling(self.app.s, url)
        failure = Advice('本次检查未完成', '保留原设置，请稍后复查。', '查看日志', 'log')

        def worker():
            try:
                answer = work(valid) if valid() else None
            except Exception:
                answer = failure
            if self.task is token and not self.app.closing:
                self.app.events.put(('rescue_result', token, state, auto, answer))

        try:
            threading.Thread(target=worker, daemon=True).start()
        except RuntimeError:
            self.finish(token, state, auto, failure)

    def finish(self, token, stamp, auto, result):
        if self.task is not token or self.app.closing:
            return
        # The app drains worker events before calling tick, including on resume.
        self.observe(time.monotonic(), force=True)
        if self.task is not token:
            return
        self.task = None
        if auto and getattr(self, 'slot', '') and not automatic_allowed(self.app.s, self.slot):
            result = None
        auto = auto and self.advice is None
        if (self.state() != stamp or not result
                or getattr(self, '_task_access', None) not in (None, _eligibility(self.app))):
            if not auto:
                self.expired()
            return
        history = getattr(self.app, '_health_history', None)
        if history is not None and result.evidence:
            # present() logs the live detail. Retain just the allowlisted cause on disk.
            history.append('review', result.evidence, slot=getattr(self, 'slot', ''))
        self._delivering_id = getattr(self, '_worker_id', '')
        try:
            self.present(result, automatic=auto)
        finally:
            self._delivering_id = ''

    def stale(self, now):
        return bool(self._reason(now))

    def expired(self, reason='需要重新复查', *, now=None):
        # Retain the original identity, clock and complete redacted detail.
        view = self.projection(now)
        if not view:
            # Cancelled workers have no result to retain. Bind the message
            # to the original group even when the pending callback was late.
            original = getattr(self, 'stamp', None)
            self.present(Advice(reason, '连接或策略已变化，旧结果不能用于操作。', '重新复查', 'retry'))
            if isinstance(original, RescueIdentity):
                self.stamp = original
            return
        if view.status == 'current':
            view = replace(view, status='blocked', reason='access_changed', can_apply=False, can_retry=False)
        self._record_view = view
        if view.reason == 'group_changed':
            reason = '原组已变化'
        elif view.status == 'old_environment':
            reason = '旧环境记录'
        elif view.status == 'expired':
            reason = '已过期 · 180 秒前的检测结果（只读）'
        note = view.title + ' · ' + view.detail
        if view.status == 'old_environment':
            note = '环境已变化，仅供回顾。' + note
        elif view.status == 'expired':
            note = '已超过 180 秒，旧建议不可执行。' + note
        button = '重新检测' if view.can_recheck else '请重新选择原组' if view.reason == 'group_changed' else '等待核对'
        self.advice = Advice(reason, note, button, 'retry')
        self.draw()

    def check_baseline(self):
        a = self.app
        advice = self.advice
        self.confirming = True
        self.draw()
        try:
            accepted = messagebox.askyesno('检查基础网络', '将使用系统 DNS 并直接请求 www.baidu.com，不使用系统代理。'
                                           '域名服务和网站可能看到本机出口，TUN 仍可能接管。继续吗？',
                                           parent=a.root, default='no')
        finally:
            self.confirming = False
            if not a.closing:
                self.draw()
        if not accepted or a.closing:
            return
        self.observe(time.monotonic(), force=True)
        if self.advice is not advice or self.pending or self.task:
            return
        if self.stale(time.monotonic()) or self.blocked() or self.watch.pending or self.revalidate:
            self.expired('状态已变化，未检查基础网络')
            return

        def check(valid):
            detail = baseline(valid)
            return Advice('基础网络检查', detail, '检查接管', 'capture') if detail else None

        self.start(check, False)

    def apply(self, task_id=None):
        if task_id is not None and task_id != getattr(self, 'task_id', None):
            self.app.display('原任务已变化，请核对最新结果。', '#deab22')
            return
        a = self.app
        advice = self.advice
        if a.closing or self.confirming or self.pending or self.task or not advice or not advice.action:
            return
        self.observe(time.monotonic(), force=True)
        if self.advice is not advice:
            return
        key = advice.action
        if key == 'retry':
            if task_id is not None and task_id == getattr(self, 'task_id', None):
                view = self.projection()
                if view and view.can_recheck:
                    self.repeat_check(None)
                    return
            self.repeat_check(task_id)
            return
        if self.stale(time.monotonic()) or self.watch.pending or self.revalidate:
            self.expired()
            return
        if key not in ('config', 'nodes', 'log') and self.blocked():
            a.display('其他操作正在进行，请稍后再试。', '#deab22')
            return
        if key == 'baseline':
            self.check_baseline()
            return
        start_port = key in ('reconnect', 'individual') or key.startswith('alternate/')
        if start_port or key in SLOTS or key in ('routes', 'diagnostics', 'standby'):
            if a._repair_draft() or a._has_inventory_draft():
                a.display('请先保存或撤销未提交的输入。', '#deab22')
                return
        if start_port and (not a.independent or a.backend.core is not None or
                           not a.backend.sources.active or a.backend.sources.recovery_required):
            self.expired()
            return
        if key in SLOTS and (self.offline() or a.s.route_bindings.get(key) not in a.data):
            self.expired()
            return
        if key == 'standby':
            group = a.s.known_bindings.get(self.slot)
            if (not a.independent or a.backend.core is not None or a.config_read_failed
                    or not a.backend.sources.active or a.backend.sources.recovery_required
                    or not group or not group_policy(a.s, group).get(pair_policy.FIELD)):
                self.expired()
                return
            self.close()
            a.inventory.pick_offline(group)
            return
        self.close()
        if key in SLOTS:
            a.launch_multi(probe_all=False, allow_switch=False, only_slot=key)
        elif key == 'log':
            a.select_page(1)
        elif key == 'nodes':
            a.select_page(a.inventory.index)
        elif key == 'config':
            a.retry_config_read()
        elif key == 'restore':
            a.select_page(6)
            if a.active_page == 6 and a.backend.sources.recovery_required:
                a.recover('connect')
        elif key == 'individual':
            a._toggle(system=False, individual=True)
        elif start_port:
            a._toggle(system=False, alternate=key.partition('/')[2])
        elif key == 'connect':
            if a.independent:
                a.select_page(6)
                a.refresh()
            else:
                a.recover('connect')
        elif key == 'capture':
            if a.independent:
                if a.backend.sources.active:
                    a.open_capture_center()
                else:
                    a.select_page(6)
            elif a._shareable_diagnostics():
                a._open_network_care()
            else:
                a.select_page(2, settings_section='connect')
        elif key == 'routes':
            a.check_routing()
        elif key == 'diagnostics':
            a.quick_action()

    def observe(self, now, *, force=False):
        """Check identity before dispatch/delivery. Preserve Watch's handover debounce."""
        a = self.app
        previous, known = self.watch.pending, self.watch.network
        if force and not previous:
            self.watch.due = now
        reason = self.watch.poll(now, current_network)
        if (reason or (self.watch.pending and self.watch.pending != previous)
                or (known is not None and self.watch.network is None)):
            self.network_epoch += 1
            self.task = self.pending = None
            if self.automatic:
                self.close()
            elif self.advice:
                self.expired(reason or '正在确认网络变化')
        if self.advice and self.pref_key != self.network_key():
            if self.automatic and self.watch.muted:
                self.close()
            else:
                self.draw()
        if reason:
            self.next_auto = 0.
            self.revalidate = reason
            if a.independent:
                a.next_check = 0
                a._capture_state = None
                if a._capture_open:
                    a.render_capture_center()
            if a.busy and a.last_launch_kind in ('multi', 'measure', 'quality'):
                a.invalidate()
        return self.watch.network is not None

    def tick(self, now):
        a = self.app
        if a.closing:
            return
        self.observe(now)
        if self.task and (self.task_stamp != self.state() or
                          getattr(self, '_task_access', None) not in (None, _eligibility(a))):
            self.task = None
            if self.advice:
                self.expired()
        if self.revalidate and not self.watch.pending and (a.config_read_failed or not self.blocked()):
            reason, self.revalidate = self.revalidate, ''
            a._new_probe_session(network_changed=True)
            a.probe_coordinator = ProbeCoordinator()
            a._invalidate_evidence(reason + '，旧的网络检查结果已失效。')
            if not a.config_read_failed and (not a.independent or a._live()):
                a.runtime_next_due = a.next_node_sync = 0
                a.proxy_bar.refresh(True)
                for g in a.managed_group_names(a.data):
                    a.route_next_due[g] = now + 4
                a.record('网络变化', reason + '，重新同步运行状态并按各组设置巡检。')
            if a.independent and a._capture_open and not a.config_read_failed:
                a._inspect_capture()
        if self.advice and self.advice.action not in ('', 'retry') and self.stale(now):
            if self.automatic:
                self.close()
            else:
                self.expired(now=now)
        if self.advice and self.advice.action == 'retry' and getattr(self, '_record_view', None):
            latest = self.projection(now)
            if latest and latest.status == 'old_environment' and latest != self._record_view:
                self.expired(now=now)
        self.run_pending()
