"""Independent subscription page for the existing monitor, sharing its policy UI."""
from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from datetime import datetime

import main
import flclash_setup
from monitor import DEFAULT_ROUTE_BINDINGS
from recovery import StartupRegions
from ui_kit import CardFrame, PillButton, NavRailItem, ScrollArea, FONT, FONT_SM, FONT_TITLE, FONT_HERO
from .backend import Backend, detached
from .policy_scope import plan_restore, tag_changes
from .engine import local_controller_scope, LocalController, PORTS
from . import windows_tun, takeover
from .capture_errors import CaptureProblem, TunChangeError, failure_state
from quality_feedback import CAPTURE_STATES
from .flcache import FileSnapshot, LocalFile, preview as preview_copy, repair_choices, select_file, update_choice
from .sources import Problem, valid_link


_PORT_WARNING = '部分专用端口未启用，请检查端口占用后重新连接。'
_RETURN_TUN = '本软件的 TUN 正在接管整机流量。要恢复 FlClash，请先点「仅本机端口」，再到接管中心点「还给 FlClash」。'


def _dedicated_port_hint(core, peer, *, pending=False):
    """Worker only. Attribute missing listeners to the same verified controller."""
    from egress_probe import _loopback_owners
    missing = set(PORTS.values()).difference(entry['port'] for entry in core.listeners)
    if not missing:
        return ''
    if not peer.pid or not peer.identity:
        return _PORT_WARNING
    try:
        owners = _loopback_owners({peer.control, *missing})
    except OSError:
        return _PORT_WARNING
    if not owners or owners.get(peer.control) != peer.pid:
        return _PORT_WARNING
    held = sorted(p for p in missing if owners.get(p) == peer.pid)
    if not held:
        return _PORT_WARNING
    ports = '17890–17893' if len(held) == len(PORTS) else '、'.join(map(str, held))
    note = f'专用端口 {ports} 正由运行中的 FlClash 占用'
    if pending:
        return note + '。退出 FlClash 前，请先按接管中心的提示「还给 FlClash」。'
    next_step = ('退出 FlClash 后重连即可全部接管。' if len(held) == len(missing) else
                 '请同时核对其余专用端口的占用情况，再重新连接。')
    return f'主端口 {core.port} 已就绪，接管系统代理或 TUN 即可独立上网。{note}，{next_step}'


def _inspect_connection(backend):
    """Cache the port diagnosis with the worker's capture snapshot, never on redraw."""
    snapshot = takeover.inspect_capture(backend)
    core = backend.core
    if (core and snapshot.session == id(core)
            and getattr(snapshot, 'auth_epoch', 0) == getattr(backend, '_capture_auth_epoch', 0)):
        core.dedicated_hint = (_dedicated_port_hint(core, snapshot.external, pending=bool(snapshot.record))
                               if snapshot.owned else _PORT_WARNING)
    return snapshot


@dataclass(frozen=True)
class _SourceReceipt:
    title: str


@dataclass(frozen=True)
class _AppliedCatalog:
    """A verified commit and the following UI readback are different results."""
    snapshot: dict | None
    detail: str = ''
    title: str = ''

    def message(self, kind):
        action = self.title or {'refresh':'订阅已更新', 'mix':'已应用勾选', 'switch':'已切换订阅'}[kind]
        return ' · '.join(filter(None, (action, self.detail,
                                         '' if self.snapshot else '正在重新读取节点，无需重复应用'))) + '。'


_CAPTURE_DEFAULTS = {
    'take':'proxy_unknown', 'release':'restore_pending', 'port':'restore_pending',
    'handoff':'handoff_unknown', 'keep':'restore_pending', 'archive':'archive_unknown',
    'elevate':'uac_unknown', 'capture_check':'capture_unknown',
}


@dataclass(frozen=True)
class _CaptureFailure:
    state: str
    note: str
    recovery: str = ''


def _capture_failure(kind, exc):
    """Only fixed codes and operator-safe hints cross the worker boundary."""
    state = failure_state(exc, _CAPTURE_DEFAULTS[kind])
    if isinstance(exc, (CaptureProblem, TunChangeError)):
        note = str(exc)
    else:
        note = CAPTURE_STATES[state] + '。'
    if kind == 'elevate' and state in ('uac_declined', 'uac_unknown'):
        note += '需要时可再点 TUN 开关申请授权。'
    elif kind != 'elevate' and '接管中心' not in note and '仅本机端口' not in note:
        note += '请在「连接与订阅 → 接管中心」点「重新核对」后再试。'
    recovery = exc.recovery if isinstance(exc, CaptureProblem) else ''
    return _CaptureFailure(state, note, recovery)


def _start_events(core):
    """A port-only start and the optional proxy request have separate outcomes."""
    external = getattr(core, 'external_tun', False)
    yield 'start', ('started_external' if external is True else
                    'ok' if external is False else 'started_unverified')
    if getattr(core, 'proxy_requested', False):
        failure = getattr(core, 'proxy_failure', None)
        yield 'take', failure.state if failure else 'ok'
        if failure and failure.recovery:
            yield 'rollback', failure.recovery


def _source_options(store, reviewed):
    """Visual grouping is never permission to apply a choice to sibling files."""
    if not reviewed:
        return ()
    return (reviewed, *store.display_groups.children(store.items, reviewed['id']))


def _source_stamp(store, rows):
    # A remembered node may change independently. Only invalidate the visible
    # choice if its sources, membership or filtering changed.
    from .resident import plan_key
    return tuple(p['id'] for p in rows), plan_key(store)


def _resident_changes_selection(store, item):
    from .resident import change
    key = item['id']
    _, ids, _ = change(store, key, key not in store.resident_ids)
    return tuple(ids) != tuple(store.selected)


def _can_use_source(store, item, keep_residents):
    from .resident import can_use
    return can_use(store, item, keep_residents)


def _source_number(item):
    return f"#{item['number']}"


def _source_name(store, item):
    """Use the card name in feedback and disambiguate duplicate names locally."""
    name = item['name']
    label = name if len(name) <= 21 else name[:20] + '…'
    if label != name or sum(row['name'] == name for row in store.items) > 1:
        label += ' ' + _source_number(item)
    return label


def _selected_source_label(store):
    """The footer follows the visible cards, even with attached local providers."""
    from .source_groups import display
    selected = store.selected
    count = len(display(store).selected_owners(selected))
    detail = f'（{len(selected)} 份配置）' if len(selected) > count else ''
    return f'{count} 个来源{detail}'


def _selection_caption(store, target, live, action='使用此订阅'):
    """Describe the actual choice separately from the highlighted preview."""
    from .resident import scope_for
    active = store.active
    if not active:
        return f'尚未启用订阅。点「{action}」后再连接。'
    name = _source_name(store, active)
    selected = store.selected
    temporary = len(selected) == 1 and (store.data.get('previous_mix') or scope_for(store, active['id']))
    if temporary:
        state = f'「{name}」临时单用全部节点'
    else:
        state = ('正在使用' if live else '已选主订阅') + f'「{name}」'
    parts = [state]
    if len(selected) > 1:
        parts.append('共选 ' + _selected_source_label(store))
    if any(k not in selected for k in store.resident_ids):
        parts.append('部分常驻未启用' if any(k in selected for k in store.resident_ids) else '常驻未启用')
    excluded = store.mix.get('excluded', {})
    for row in store.items:
        if row['id'] not in selected or not excluded.get(str(row['id'])):
            continue
        names = row.get('names', ())
        skipped = set(excluded[str(row['id'])])
        scope = f"已选 {sum(n not in skipped for n in names)}/{len(names)}" if names else '部分勾选'
        parts.append(_source_name(store, row) + ' ' + scope)
        if len(parts) >= 4:
            break
    if target and target != active:
        parts.append('预览「'+_source_name(store, target)+'」，尚未切换' if store.resident_ids or store.mix else
                     '点「使用此订阅」才会切换')
    return '  ·  '.join(parts)


def _unchanged_source(store, item):
    if item == store.active:
        return '仍为主订阅'
    return '仍保留在当前组合' if item['id'] in store.selected else '当前未启用'


def _source_summary(store):
    """Display physical selections, not the folded card count or internal IDs."""
    from .resident import scope_for
    rows = {p['id']:p for p in store.items}
    selected = tuple(store.selected)
    residents = tuple(store.resident_ids)
    excluded = store.mix.get('excluded', {})

    def caption(key):
        row = rows.get(key)
        if row is None:
            return '来源待核对'
        text = _source_number(row)
        if key in selected and (scope_for(store, key) or store.data.get('previous_mix')):
            text += '（临时单用全部节点）' if len(selected) == 1 else '（暂用全部节点）'
        elif key in selected and excluded.get(str(key)):
            skipped = set(excluded[str(key)])
            names = row.get('names')
            text += (f'（已选 {sum(n not in skipped for n in names)}/{len(names)}）'
                     if names else '（部分勾选）')
        return text

    parts = []
    if selected:
        parts.append('当前主订阅 ' + caption(selected[0]))
        if len(selected) > 1:
            parts.append('同时选用 ' + '、'.join(map(caption, selected[1:])))
    if residents:
        parts.append('常驻 ' + '、'.join((_source_number(rows[k]) if k in rows else '来源待核对')
                                   + ('' if k in selected else '（未启用）') for k in residents))
    if store.data.get('previous_mix'):
        previous = store.data['previous_mix']['ids']
        parts.append('之前组合 ' + ' + '.join(_source_number(rows[k]) for k in previous))
    return ' · '.join(parts)


def _source_option_label(store, row, parent):
    key = row['id']
    kind = '本地来源' if key != parent or row.get('provider_key') else '订阅' if row['web'] else '本地文件'
    flags = ['当前主订阅'] if row == store.active else ['已选'] if key in store.selected else []
    if key in store.resident_ids:
        flags.append('常驻')
    return ' · '.join([_source_number(row) + ' ' + kind, *flags, f"{row['count']} 个节点"])


def _operation_error(kind, exc):
    """Keep request URLs, paths and controller replies out of notices and logs."""
    import errno
    import requests
    from monitor import ControllerHTTPError, ProbeUnavailable
    from app_rules import AppRuleError
    if isinstance(exc, Problem):
        return str(exc)
    task = {
        'start': '连接', 'stop': '断开', 'switch': '切换订阅', 'select': '选择订阅',
        'mix': '应用勾选', 'refresh': '更新订阅', 'preselect': '保存预选',
        'add': '导入订阅', 'cached': '导入本机副本', 'rules': '应用分流',
        'review_update': '核对更新', 'resident': '保存常驻设置', 'take': '启用系统代理', 'release': '关闭系统代理',
    }.get(kind, '本次操作')
    if isinstance(exc, ControllerHTTPError):
        status = exc.status_code
        detail = (f'内核返回 HTTP {status}。' if type(status) is int and 100 <= status <= 599
                  else '内核响应异常。')
        detail += ('请重新连接后再试。' if status in (401, 403) else
                   '请稍后重试。' if status == 429 else '请打开「自查与修复」核对内核状态。')
    elif isinstance(exc, ProbeUnavailable):
        detail = '暂时无法核对节点。请稍后刷新线路再试。'
    elif isinstance(exc, AppRuleError):
        detail = '应用分流与运行状态未能核对。请刷新「应用分流」再试。'
    elif isinstance(exc, (requests.Timeout, TimeoutError)):
        detail = '等待响应超时。请刷新连接状态，确认后再试。'
    elif isinstance(exc, requests.RequestException):
        detail = '连接中断或响应异常。请先检查网络和本机代理状态。'
    elif isinstance(exc, OSError):
        win = getattr(exc, 'winerror', None)
        if win in (32, 33):
            detail = '文件正在使用。请稍后重试。'
        elif win in (39, 112) or exc.errno == errno.ENOSPC:
            detail = '磁盘空间不足。请先清理可用空间。'
        elif isinstance(exc, PermissionError):
            detail = '读写权限不足。请检查订阅文件和数据目录权限。'
        elif isinstance(exc, FileNotFoundError):
            detail = '找不到所需文件。请核对本机订阅和内核文件。'
        else:
            code = win or exc.errno
            detail = '系统读写失败' + (f'（{code}）' if type(code) is int else '') + '，请运行自查。'
    elif isinstance(exc, (ValueError, LookupError)):
        detail = '订阅或运行数据不完整。请刷新后重新核对。'
    else:
        detail = '未能确认结果。请运行自查，核对当前连接后再试。'
    return task + '未完成。' + detail


class Desktop(main.App):
    independent = True
    _port_misses = 0

    def __init__(self, root, backend):
        self.backend = backend
        self.advanced_capture = takeover.prefer_advanced(backend.root)
        self._capture_readout = takeover.CaptureReadout()
        self._capture_flight = self._capture_retry = None
        self._capture_attempts = 0
        self._capture_open = False
        self._handoff_pending = takeover.handoff_pending(backend)
        self._resume_proxy = self._resume_tun = False
        self._requires_tun_admin = not windows_tun.elevated()
        self.local_task = ''
        self.local_kind = ''
        self._after_start_page = None
        self.show_import = False
        self.review_id = self.editing_id = None
        self._source_target_id = None
        self._source_ids = ()
        self._source_shown = None
        self._switch_offer = None
        self.changing_live = False
        self.route_error = ''
        self.connection_loss = ''
        self.recovery_terminal = ''
        self._recovery_retries = 0
        self._recovery_exhausted = False
        self._recovery_auto = False
        self._recovery_generation = None
        self.import_job = None
        self.cache_options = []
        self.feedback_color = 'muted'
        self.next_check = self.next_snapshot = 0
        self.ready = False
        super().__init__(root)
        self.s = detached(self.s)
        self.root.title(f'节点监控  ·  独立代理  v{main.APP_VERSION}')
        self.brand_title.configure(text='节点监控')
        self.brand_sub.configure(text=f'独立代理  ·  v{main.APP_VERSION}')
        self.ready = True
        self.root.bind('<F5>', self._refresh_shortcut)
        self._offline_controls()
        warning = '\n'.join(filter(None, (self.startup_warning, backend.recovery_note,
                                          backend.sources.backup_warning,
                                          '有上次交接记录，请打开「接管中心」核对是否要还给 FlClash。'
                                          if self._handoff_pending else '')))
        self.select_page(self._opening_page(warning))
        self._local_view(warning)
        self.status.set(warning or ('可先预选节点，也可直接连接。' if backend.sources.active
                                   else '先添加订阅，再选择连接方式。'))
        repair = os.environ.pop('ROUTEWATCH_CACHE_REPAIR', '')
        if repair:
            self.select_page(self.inventory.index)
            self.root.after_idle(lambda: self.inventory.repair_sources(repair))

    def _opening_page(self, warning):
        """First-time users can now import from the selected Star home itself."""
        sources = self.backend.sources
        if warning or sources.recovery_required:
            return 6
        preferred = self._first_page()
        if sources.active:
            return preferred
        if not sources.items and preferred == 5 and self.views.values.get('dashboard') == 'orbit':
            return 5
        return 6

    def _release_variable_traces(self, event=None):
        if event is None or event.widget is self.root:
            if self.import_job is not None:
                try:
                    self.root.after_cancel(self.import_job)
                except tk.TclError:
                    pass
                self.import_job=None
        return super()._release_variable_traces(event)

    def _persisted(self, s):
        # Old signed-in sessions may predate source tags. Only stamp exports
        # from the current catalog, never a pin just read from a backup.
        if getattr(self, 's', None) is s and any(
                p.get('pinned_node') and not p.get('pinned_origin') for p in s.group_policies.values()):
            s = replace(s, group_policies=tag_changes(s, s.group_policies, self.backend.sources, export=True))
        return detached(s)

    def _plan_restore(self, settings):
        return plan_restore(self.s, detached(settings), self.backend.sources)

    def _restore_token(self):
        store = self.backend.sources
        try:
            store._unchanged()
        except Problem as exc:
            raise ValueError(str(exc)) from None
        return store, store.revision


    def _new_card(self, parent):
        card = CardFrame(parent,padx=21,pady=17)
        self._themed_widgets.append(card)
        return card

    def _label(self, parent, text, font=FONT, *, muted=False):
        label = tk.Label(parent,text=text,justify='left',anchor='w',font=font,bd=0,wraplength=400)
        self._wrap_text(label)
        label.pack(fill='x',pady=3)
        (self._muted_labels if muted else self._text_labels).append(label)
        return label

    def _row(self, parent, *buttons):
        row = tk.Frame(parent,bd=0)
        row.pack(fill='x',pady=(10,0))
        self._card_frames.append(row)
        items = [PillButton(row, text=text, command=cmd, variant=kind, padx=12, pady=6)
                 for text,cmd,kind in buttons]
        self._themed_widgets.extend(items)
        self._button_row(row,*items)
        return items

    def _build_layout(self, warning):
        super()._build_layout(warning)
        from .group_plan import GroupPlan
        self.group_plan = GroupPlan(self)
        from .offline_check import OfflineCheck
        self.offline_check = OfflineCheck(self)
        nav = NavRailItem(self.rail,'sources','连接与订阅',command=lambda:self.select_page(6))
        nav.pack(fill='x',before=self.nav_items[5])
        self.nav_items.append(nav)
        self._themed_widgets.append(nav)
        page = tk.Frame(self._page_body, bd=0)
        self._bg_frames.append(page)
        self.pages.append(page)
        self.local_area = area = ScrollArea(page,bg_key='bg')
        self._themed_widgets.append(area)
        area.pack(fill='both',expand=True)
        top,source,add = [self._new_card(area.inner) for _ in range(3)]
        self.source_card, self.add_card = source, add
        for card in (top,source,add):
            card.pack(fill='x',padx=(0,7),pady=(0,12))
        capture_head = tk.Frame(top.body, bd=0)
        self._card_frames.append(capture_head)
        capture_head.pack(fill='x')
        self.center_btn = PillButton(capture_head, text='接管中心与高级选项', command=self._toggle_capture_center,
                                     variant='tonal', padx=12, pady=5)
        self._themed_widgets.append(self.center_btn)
        self.center_btn.pack(side='right')
        self.cancel_start_btn = PillButton(capture_head, text='取消连接', command=self._cancel_start,
                                           variant='tonal', padx=12, pady=5)
        self._themed_widgets.append(self.cancel_start_btn)
        self.local_title=self._label(capture_head,'尚未连接',FONT_HERO)
        from orbit_panels import ImportSteps
        self.import_steps = ImportSteps(top.body)
        self._themed_widgets.append(self.import_steps)
        self.local_info=self._label(top.body,'',FONT,muted=True)
        self.capture_box = tk.Frame(top.body, bd=0)
        self._card_frames.append(self.capture_box)
        self.capture_detail = self._label(self.capture_box, '', FONT_SM)
        self.capture_diff = self._label(self.capture_box, '', FONT_SM, muted=True)
        self.capture_diff.pack_forget()
        self.capture_hint = self._label(self.capture_box, '', FONT_SM, muted=True)
        self.center_port_btn, self.keep_btn, self.handoff_btn, self.capture_refresh_btn = self._row(self.capture_box,
            ('仅本机端口', lambda: self._port_only() if self.backend.core else self._toggle(system=False), 'tonal'),
            ('继续让 FlClash 管', lambda: self._capture_action('keep'), 'tonal'),
            ('交给本软件', lambda: self._capture_action('handoff'), 'primary'),
            ('重新核对', self._inspect_capture, 'tonal'))
        self.archive_btn, = self._row(self.capture_box,
            ('归档旧交接记录', lambda: self._capture_action('archive'), 'tonal'))
        self.archive_btn.master.pack_forget()
        self._local_feedback = tk.Label(capture_head, bd=0, anchor='e', font=FONT_SM)
        self._local_feedback.pack(side='right')
        self._muted_labels.append(self._local_feedback)
        self.connect_btn,self.proxy_btn,self.tun_btn,self.routes_btn=self._row(top.body,
             ('连接',self._toggle,'primary'),('启用系统代理',self._proxy,'tonal'),
             ('TUN 接管',self._tun_button,'tonal'),('策略组',lambda:self.select_page(0),'tonal'))
        self.port_btn,self.advanced_btn,self.retry_lease_btn=self._row(top.body,
             ('仅本机端口',self._port_only,'tonal'),('高级模式',self._advanced,'tonal'),
             ('重新检测',self._recheck_capture,'tonal'))
        self.sync_recovery_btn, = self._row(top.body, ('重试同步恢复副本', self._sync_recovery_copy, 'tonal'))
        self.sync_recovery_btn.master.pack_forget()
        self.restore_btn,self.empty_btn=self._row(top.body,
            ('恢复订阅目录',self._restore_catalog,'primary'),
            ('另建空目录',lambda:self._restore_catalog(empty=True),'tonal'))
        self.restore_btn.master.pack_forget()
        self.local_feedback=self._label(top.body,'',FONT_SM)
        from subscription_strip import SubscriptionStrip
        header=tk.Frame(source.body,bd=0)
        header.pack(fill='x',pady=(0,9))
        self._card_frames.append(header)
        self.add_btn=PillButton(header,text='添加订阅',command=self._toggle_import,
                                variant='tonal',padx=12,pady=5)
        self.add_btn.pack(side='right',padx=(8,0))
        self._themed_widgets.append(self.add_btn)
        self.profiles=ttk.Combobox(header,state='readonly',width=30,font=FONT_SM)
        self.profiles.pack(side='right',padx=(7,0))
        area.protect_combobox(self.profiles)
        self.profiles.bind('<<ComboboxSelected>>',self._use)
        self.source_title=self._label(header,'已选订阅',FONT_TITLE)
        self.strip=SubscriptionStrip(source.body,self._review_source)
        for widget in (self.strip, self.profiles):
            widget.bind('<Escape>', self._escape, add='+')
        self.strip.pack(fill='x',pady=(0,4))
        self._themed_widgets.append(self.strip)
        self.usage_label=self._label(source.body,'',FONT_SM,muted=True)
        self.source_picker = ttk.Combobox(source.body, state='readonly', font=FONT_SM)
        area.protect_combobox(self.source_picker)
        self.source_picker.bind('<<ComboboxSelected>>', self._choose_source)
        box = self.source_panel = tk.Frame(source.body, bd=0)
        box.pack(fill='x')
        actions = self.source_actions = tk.Frame(box, bd=0)
        actions.pack(fill='x')
        prompt = self.switch_prompt = tk.Frame(box, bd=0)
        self._card_frames.extend((box, actions, prompt))
        self.switch_subject = self._label(prompt, '', main.FONT_BOLD)
        self.switch_detail = self._label(prompt, '', FONT_SM, muted=True)
        self.switch_once, self.switch_cancel = self._row(prompt,
            ('仅本次切换', self._accept_switch, 'primary'), ('取消', self._cancel_switch, 'tonal'))
        for button in (self.switch_once, self.switch_cancel):
            button.bind('<Escape>', self._escape, add='+')
        self.use_btn,self.resident_btn,self.solo_btn = self._row(actions,
            ('使用此订阅',self._use_selected,'primary'), ('设为常驻',self._toggle_resident,'tonal'),
            ('临时单独使用',lambda:self._use_selected(keep_residents=False),'tonal'))
        self.previous_btn, = self._row(actions, ('恢复之前组合',self._restore_previous,'primary'))
        self.previous_btn.master.pack_forget()
        self.pool_button,self.refresh_btn,self.more_btn = self._row(actions,
            ('组合节点',lambda:self.select_page(self.inventory.index),'tonal'),
            ('更新订阅',self._update,'tonal'), ('更多',self._more,'tonal'))
        self.more_area=tk.Frame(source.body,bd=0)
        self._card_frames.append(self.more_area)
        self.rename_entry=ttk.Entry(self.more_area,font=FONT)
        self.rename_entry.pack(fill='x',pady=(12,0))
        self.rename_entry.bind('<Return>',lambda _:self._rename())
        self.rename_entry.bind('<Escape>',self._escape)
        self.rename_btn,self.replace_file_btn,self.rollback_btn,self.delete_btn=self._row(self.more_area,
            ('保存名称',self._rename,'primary'), ('从文件更新',self._update_file,'tonal'),
            ('回退上一版',self._rollback_subscription,'tonal'),
            ('删除此订阅',self._delete,'tonal'))
        self.rename_note=self._label(self.more_area,'',FONT_SM,muted=True)
        self.source_details=self._label(self.more_area,'',FONT_SM,muted=True)
        import_head=tk.Frame(add.body,bd=0)
        self._card_frames.append(import_head)
        import_head.pack(fill='x')
        self.hide_import_btn=PillButton(import_head,text='收起',command=self._toggle_import,
                                        variant='tonal',padx=12,pady=5)
        self._themed_widgets.append(self.hide_import_btn)
        self.import_title=self._label(import_head,'添加订阅',FONT_TITLE)
        self._label(add.body,'支持多条 HTTPS 链接，每行一条。也可多选 Clash 文件或从 FlClash 复制。',FONT_SM,muted=True)
        self.import_fields=fields=tk.Frame(add.body,bd=0)
        self._card_frames.append(fields)
        fields.pack(fill='x',pady=(8,0));fields.columnconfigure(1,weight=1)
        for i,(text,key) in enumerate((('订阅链接','link_entry'),('名称（选填）','name_entry'))):
            label=tk.Label(fields,text=text,font=FONT_SM,anchor='w')
            label.grid(row=i,column=0,sticky='w',padx=(0,9),pady=6)
            self._text_labels.append(label)
            if key == 'link_entry':
                self.link_label=label
            entry=ttk.Entry(fields,show='●' if key == 'link_entry' else '',font=FONT)
            entry.grid(row=i,column=1,sticky='ew',pady=4)
            setattr(self,key,entry)
        for entry in (self.link_entry,self.name_entry):
            entry.bind('<Return>',lambda _: self._import_link())
            entry.bind('<Escape>',self._escape)
        self.link_value=tk.StringVar(master=fields)
        self.link_entry.configure(textvariable=self.link_value)
        self._watch_value(self.link_value,self._clear_link_warning)
        self.cache_area=tk.Frame(add.body,bd=0)
        self._card_frames.append(self.cache_area)
        self._label(self.cache_area,'从 FlClash 复制已有订阅（可选）',FONT_SM)
        self.cache_choice=ttk.Combobox(self.cache_area,state='readonly',font=FONT)
        self.cache_choice.pack(fill='x',pady=4)
        area.protect_combobox(self.cache_choice)
        self.cache_choice.bind('<<ComboboxSelected>>',self._cache_choice_changed)
        self.cache_choice.bind('<Escape>',self._escape)
        self._label(self.cache_area,'可选已保存的配置或当前配置的本地提供器。订阅地址和节点密钥仅加密保存在本机。',FONT_SM,muted=True)
        self.import_note=self._label(add.body,'',FONT_SM,muted=True)
        self.import_note.bind('<Configure>',self._wrap_import_message)
        self.link_btn,self.file_btn,self.cache_btn=self._row(
            add.body,('导入链接',self._import_link,'primary'),('选择文件（可多选）',self._import_file,'tonal'),
            ('从 FlClash 导入',self._toggle_cache,'tonal'))
        self._row(add.body, ('一键修复订阅', lambda: self.inventory.repair_sources(), 'tonal'))

    def apply_theme(self, theme_name):
        super().apply_theme(theme_name)
        if hasattr(self,'import_note'):
            self.import_note.configure(fg=self.palette[self.feedback_color])

    def _wrap_import_message(self, event):
        width=max(200,event.width-6)
        if int(float(self.import_note.cget('wraplength'))) != width:
            self.import_note.configure(wraplength=width)

    def _import_message(self, text, color='muted'):
        self._link_warning = False
        self.feedback_color=color
        self.import_note.configure(text=text,fg=self.palette[color])

    def _import_progress(self, started):
        self._import_started = started
        self.import_job = None
        elapsed=int(time.monotonic()-started)
        self._import_message(f'{self.local_task}…  {elapsed} 秒' if elapsed else self.local_task+'…','text')
        if not getattr(self, '_visual_hidden', False):
            self.import_job=self.root.after(1000,self._import_progress,started)

    def _toggle_import(self):
        if self.local_task:
            return
        self._dismiss_switch()
        self._close_more()
        self.show_import = not self.show_import
        self._local_view()
        self.local_area.canvas.update_idletasks()
        self.local_area.canvas.yview_moveto(1 if self.show_import else 0)
        if self.show_import:
            (self.cache_choice if self.cache_options else self.link_entry).focus_set()
        else:
            self.add_btn.focus_set()

    def _escape_import(self, event=None):
        if not self.local_task:
            if self.cache_options:
                self._toggle_cache()
                self.link_entry.focus_set()
            elif self.show_import and self.backend.sources.items:
                self._toggle_import()
        return 'break'

    def _clear_link_warning(self, *_):
        if getattr(self,'_link_warning',False) and not self.local_task and not self.cache_options:
            self._import_message('')

    def _close_more(self):
        self.editing_id = None
        self.more_area.pack_forget()
        self.more_btn.set_text('更多')

    def _more(self):
        if self.local_task:
            return
        if self.editing_id is not None:
            self._close_more()
            return
        item = self._review()
        if not item:
            return
        self.show_import = False
        self.editing_id = item['id']
        self.more_area.pack(fill='x')
        self._local_view()
        self.more_btn.set_text('收起')
        self.rename_entry.delete(0,'end')
        self.rename_entry.insert(0,item['name'])
        self.rename_entry.selection_range(0,'end')
        self.rename_entry.focus_set()
        self.local_area.canvas.update_idletasks()
        self.local_area.canvas.yview_moveto(1)

    def _rename(self):
        item = self._review()
        if not item or self.local_task or item['id'] != self.editing_id:
            return
        try:
            self.backend.sources.rename(item, self.rename_entry.get())
        except Problem as exc:
            self.rename_note.configure(text=str(exc))
            return
        except OSError:
            self.rename_note.configure(text='名称未保存，请检查磁盘空间和目录权限。')
            return
        self._close_more()
        self._reset_subscriptions(new_session=False)
        self._local_view(self.backend.sources.backup_warning or '已更新名称，节点、勾选和当前线路未改变。')
        self.render()

    def _return_to_primary(self, _event=None):
        if getattr(self, '_switch_offer', None) is not None:
            return self._cancel_switch()
        active = self.backend.sources.active
        if active and not self.local_task and not self.strip.disabled and self._source_target_id != active['id']:
            self._review_source(active['id'])
        return 'break'

    def _review_source(self, token):
        if self.local_task:
            return
        owner = self.backend.sources.display_groups.owner(token)
        for i, item in enumerate(self.backend.sources.display_items):
            if item['id'] == owner:
                self.profiles.current(i)
                self._use(target_id=token if token != owner else None)
                break

    def _review(self):
        source = self.backend.sources
        groups = source.display_groups
        wanted = groups.owner(self.review_id)
        active = groups.owner(source.data['active'])
        visible = {p['id']:p for p in source.display_items}
        if active is None:
            return visible.get(wanted, next(iter(visible.values()), None))
        return visible.get(wanted,visible.get(active))

    def _restore_catalog(self, *, empty=False):
        if self.local_task or not self.backend.sources.recovery_required:
            return
        try:
            plan = self.backend.sources.recovery_plan()
        except (OSError, Problem) as exc:
            self._local_view(str(exc) if isinstance(exc, Problem) else '请检查文件权限，原订阅文件仍保留。')
            return
        count = plan[3]
        if empty:
            title = '另建空目录'
            detail = '保留本机旧文件，新目录将不显示原订阅、组合或选点。之后需重新导入。建议先尝试「恢复订阅目录」。'
        elif plan[0]=='mirror':
            title = '从加密副本恢复'
            detail = f'将核对并恢复 {count} 份订阅及副本中的组合和选点。损坏的目录会另存为备份。'
            extra = len(plan[2]) - count
            if extra:
                detail += f'另有 {extra} 份文件不在副本清单内，本次不会导入或删除。'
        else:
            title = '从本机文件重建'
            detail = (f'未找到完整的目录副本。可尝试逐一读取 {count} 份本机加密文件，可能包含旧版残留或曾删除的订阅。'
                      '名称、组合、用量和上次选点无法恢复。若有一份未通过验证，将保留原状。')
        if messagebox.askyesno(title, detail+'\n\n不会下载订阅或自动连接。继续吗？',
                               parent=self.root, default='no'):
            self._work('catalog','正在核对订阅文件',lambda:self.backend.restore_catalog(plan, empty=empty))

    def _can_import(self):
        return (not self.local_task and not self.backend.sources.recovery_required
                and (not self.backend.core or self.show_import and self._live()))

    def _toggle_cache(self):
        if not self._can_import():
            return
        if self.cache_options:
            self._close_cache()
            self._import_message('')
            self._local_view()
            return
        typed=self.link_entry.get().strip()
        self._work('cache_list','正在读取本机订阅',lambda:repair_choices(typed))

    def _close_cache(self):
        if self.cache_options:
            self.cache_options=[]
            self.cache_choice.set('')
            self.cache_choice.configure(values=())
            self.cache_area.pack_forget()
            self.link_label.grid()
            self.link_entry.grid()

    def _show_cache(self, options):
        self.cache_options=options
        skipped=getattr(options,'skipped',0)
        if skipped:
            self._import_message(f'已忽略 {skipped} 条损坏的 FlClash 缓存记录，其余可正常导入。','warn')
        self.link_label.grid_remove()
        self.link_entry.grid_remove()
        self.cache_area.pack(fill='x',pady=(8,0),before=self.import_note)
        self.cache_choice.configure(values=[f'{i}    {p.caption()}' for i,p in enumerate(options,1)])
        matches=[i for i,p in enumerate(options) if p.matched]
        if len(matches)==1:
            self.cache_choice.current(matches[0])
        elif len(options)==1 and not self.link_entry.get().strip():
            self.cache_choice.current(0)
        else:
            self.cache_choice.set('请选择要导入的订阅')
        self._cache_choice_changed()

    def _cache_choice_changed(self, event=None):
        idx=self.cache_choice.current()
        if idx<0:
            self._import_message('请先选择一份本机副本。不会修改 FlClash。')
        elif self.cache_options[idx].matched:
            self._import_message('已匹配所填链接。名称可在上方修改，确认后使用本机副本。','success')
        elif isinstance(self.cache_options[idx], FileSnapshot):
            self._import_message('将复制该提供器的节点和密钥。已有副本需要确认后才能更新。')
        else:
            self._import_message('导入时使用上方名称，留空则沿用所选副本的名称。')
        self._local_view()

    def _local_view(self, message=None):
        if hasattr(self, 'sync_recovery_btn'):
            if self.backend.sources.backup_warning and not self.backend.sources.recovery_required:
                self.sync_recovery_btn.master.pack(fill='x', pady=(8, 0))
                self.sync_recovery_btn.configure(state='disabled' if self.local_task else 'normal')
            else:
                self.sync_recovery_btn.master.pack_forget()
        if not self.ready:
            return
        source=self.backend.sources
        item=self._review()
        core=self.backend.core
        preview=bool(item and (source.mix or item != source.active))
        selected=bool(item and item['id'] in source.selected)
        inactive=core is None
        interrupted=not inactive and (bool(self.connection_loss) or not core.alive()
                                       or bool(core.live and core.live.failed))
        live = bool(core and not interrupted and not self.connection_stale and self._live())
        owned=not inactive and not interrupted and takeover.display_ownership(self.backend.lease, core.port)
        tun = self._current_tun() if core and self.runtime and not self._home_failed_runtime else None
        pending = self.backend.lease.path.exists()
        advanced = self.advanced_capture
        self._connection_options(core, interrupted, pending)
        # Keep the first import and its feedback in view, even on a small display.
        recovery = source.recovery_required
        show = (not item or self.show_import) and not recovery
        if recovery:
            self.restore_btn.master.pack(fill='x',pady=(10,0),before=self.local_feedback)
        else:
            self.restore_btn.master.pack_forget()
        if show and not self.add_card.winfo_manager():
            self.add_card.pack(fill='x',padx=(0,7),pady=(0,12))
        if item and show:
            if not self.hide_import_btn.winfo_manager():
                self.hide_import_btn.pack(side='right',before=self.import_title)
            self.hide_import_btn.configure(state='disabled' if self.local_task else 'normal')
        elif self.hide_import_btn.winfo_manager():
            self.hide_import_btn.pack_forget()
        if item:
            if not self.source_card.winfo_manager():
                self.source_card.pack(fill='x',padx=(0,7),pady=(0,12),
                                      **({'before':self.add_card} if self.add_card.winfo_manager() else {}))
            if not self.connect_btn.master.winfo_manager():
                self.connect_btn.master.pack(fill='x',pady=(10,0),before=self.local_feedback)
            self.source_title.configure(text='正在查看的订阅' if preview else
                                        '正在使用的订阅' if live else '已选订阅')
        else:
            self.source_card.pack_forget()
            self.connect_btn.master.pack_forget()
        if not show:
            self.add_card.pack_forget()
        if not self.local_task:
            title = ('订阅目录需要恢复' if recovery else '导入第一份订阅' if not item else
                     '请选择主订阅' if not source.active else '未连接')
            if interrupted:
                title='本机连接已中断'
            elif core:
                title=takeover.status_for(self,tun,owned,pending)
            self.local_title.configure(text=title)
        else:
            self.local_title.configure(text=self.local_task)
        gate = getattr(self.backend, 'start_gate', None)
        if self.local_kind == 'start' and gate and not gate.sealed:
            if not self.cancel_start_btn.winfo_manager():
                self.cancel_start_btn.pack(side='right', padx=6, before=self.local_title)
            self.cancel_start_btn.configure(state='disabled' if gate.cancelled else 'normal')
        else:
            self.cancel_start_btn.pack_forget()
        if interrupted:
            detail=('无法确认分流，请点击「重试断开」后重新连接。' if core.live and core.live.failed else
                    '正在核对系统代理。' if self.local_task else (self.recovery_terminal or '稍后会自动重试，也可点击「重试断开」。'))
        elif core:
            detail=f"HTTP / SOCKS5    127.0.0.1:{core.port}   ·   {len(core.nodes)} 个节点"
            if tun is False and not owned and not pending:
                detail+='   ·   本软件只提供端口，不接管系统流量'
            if tun and owned:
                detail+='   ·   两种接管同时开启，请核对应用分流'
            if getattr(core,'external_tun',False) is not False:
                detail+='\n'+(windows_tun.CONFLICT if core.external_tun else windows_tun.UNKNOWN)
            if len(core.listeners) != len(PORTS):
                detail += '\n' + getattr(core, 'dedicated_hint', _PORT_WARNING)
        else:
            detail=('系统代理适用于遵循 Windows 设置的应用。仅开端口时，需在应用中指定代理。'
                    if item else '导入后可以先选节点。只有点击连接，才会启动代理。')
        if recovery:
            detail='目录丢失或无法读取。已暂停导入和连接，原订阅文件仍在本机。请先尝试恢复。'
        handoff_pending = getattr(self, '_handoff_pending', False)
        if handoff_pending:
            detail += '\n' + (_RETURN_TUN if tun else takeover.HANDOFF_PENDING)
        self.local_info.configure(text=detail)
        steps = getattr(self, 'import_steps', None)
        if steps is not None:
            initial = (not item and not recovery and not core and not handoff_pending
                       and not self.local_task and not self._capture_open
                       and self.views.values.get('dashboard') in ('orbit', 'native'))
            if initial and not steps.winfo_manager():
                steps.pack(fill='x', before=self.local_info, pady=(6, 4))
            elif not initial and steps.winfo_manager():
                steps.pack_forget()
        self.render_capture_center()
        if message is not None:
            self.local_feedback.configure(text=message)
        visible = source.display_items
        groups = source.display_groups
        active_sources = groups.selected_owners(source.selected)
        resident_groups = {groups.owner(k) for k in source.resident_ids}
        self.profiles['values'] = [
            f"#{p['number']}  {p['name']}"
            + (('  ·  使用中' if live else '  ·  已选') if p['id'] in active_sources else '')
            + ('  ·  常驻' if p['id'] in source.resident_ids else
               '  ·  含常驻' if p['id'] in resident_groups else '')
            for p in visible]
        if item:
            self.profiles.current(visible.index(item))
            line = ''
            if item.get('cached_at'):
                try:
                    line='FlClash 副本 · '+datetime.fromtimestamp(item['cached_at']).strftime('%m-%d %H:%M')
                except (OSError, TypeError, ValueError, OverflowError):
                    pass
        else:
            self.profiles.set('')
            line='暂时没有订阅'
        if self.editing_id and (not item or self.editing_id != item['id']):
            self._close_more()
        if self.editing_id:
            protected = selected and (core or source.mix)
            self.rename_note.configure(text='正在使用的订阅需先从组合中移除或断开，才能删除。' if protected else
                                       '仅修改本机显示名称，不影响节点、收藏或已保存方案。')
        self.strip.present(source,item and item['id'],live,bool(interrupted or self.local_task))
        if source.mix:
            from .source_groups import source_count
            combined = source_count([p for p in visible if p['id'] in active_sources])
            self.source_title.configure(text=f'已组合 {combined}' if len(active_sources)>1 else '已自选节点')
        editable = not recovery and not interrupted and not self.local_task
        target = self._render_source_actions(item, editable)
        if target:
            state = _selection_caption(source, target, live, self.use_btn.label.cget('text'))
            line = '  ·  '.join(filter(None,(state, line)))
            line += '\n' + self._source_hint(target)
            self.source_details.configure(text=self.strip.with_hint(_source_summary(source)))
        if self.changing_live or self.local_kind in ('resident','mix','select'):
            line += '\n'+self.local_task+'…'
        self.usage_label.configure(text=line)
        self.profiles.configure(state='readonly' if item and editable else 'disabled')
        self.connect_btn.configure(text='连接并启用系统代理' if inactive else '重试断开' if interrupted else '断开')
        self.proxy_btn.configure(text='仅开本机端口' if inactive else '解除本软件代理' if pending and handoff_pending else
            '还原系统代理' if pending else '切到系统代理' if tun and not advanced else '启用系统代理')
        self.tun_btn.set_text('关闭 TUN' if tun else '同时开启 TUN' if advanced and owned else
                              '切到 TUN' if owned else 'TUN 接管')
        self.tun_btn.set_variant('primary' if tun else 'tonal')
        self.proxy_btn.set_variant('primary' if owned else 'tonal')
        self.advanced_btn.set_text('高级模式 · 已开' if advanced else '高级模式 · 关')
        self.advanced_btn.set_variant('primary' if advanced else 'tonal')
        self.port_btn.set_text('接管方式说明' if inactive else '仅本机端口')
        self.retry_lease_btn.set_text('重试还原' if inactive and pending else '重新检测')
        # Leave port-only, TUN and the ordinary connect button in the first row.
        # Keep repairs visible even when the advanced section is closed.
        if (pending or interrupted or tun or (item and (advanced or self._capture_open))) and not recovery:
            if not self.port_btn.master.winfo_manager():
                self.port_btn.master.pack(fill='x',pady=(10,0),before=self.local_feedback)
        else:
            self.port_btn.master.pack_forget()
        selected=not self.cache_options or self.cache_choice.current()>=0
        self.cache_choice.configure(state='readonly' if editable else 'disabled')
        self.cache_btn.set_text('返回链接' if self.cache_options else '从 FlClash 导入')
        self.link_btn.set_text('导入中…' if self.local_kind in ('add','cached') else
                               '导入所选副本' if self.cache_options else '导入链接')
        bound = item and not item['web'] and ('provider_key' in item or 'profile_id' in item)
        copies = item and source.display_groups.children(source.items,item['id'])
        self.replace_file_btn.set_text('管理本地副本' if copies else '从文件更新')
        self.refresh_btn.set_text('更新中…' if self.local_kind in ('refresh','local_preview','review_update') else
                                  '更新本地副本' if bound else '更新订阅' if not item or item['web'] else
                                  '管理本地副本' if copies else '从文件更新')
        self.add_btn.set_text('收起添加' if self.show_import else '添加订阅')
        if self.active_page == 5:
            self._refresh_home()
        elif self.active_page == 0:
            self._present_groups()
        elif self.active_page == 3:
            self._present_check()
        self._sync_recovery_button()
        self.routes_btn.set_text('预选节点' if inactive else '策略组')
        self.rename_entry.configure(state='normal' if editable else 'disabled')
        usable_source = item and (source.active or core)
        for btn,usable in ((self.restore_btn,recovery),(self.empty_btn,recovery),
                           (self.connect_btn,usable_source and (not inactive or not handoff_pending)),
                           (self.proxy_btn,usable_source and not interrupted and (inactive or pending or not handoff_pending)),
                           (self.tun_btn,usable_source and not interrupted and not self.runtime_busy and (tun or not handoff_pending)),
                           (self.advanced_btn,not self.runtime_busy),(self.port_btn,item and not interrupted),
                           (self.retry_lease_btn,not self.runtime_busy),
                           (self.more_btn,editable and item),(self.rename_btn,editable and item),
                           (self.routes_btn,usable_source and editable),
                           (self.refresh_btn,editable and item),
                           (self.rollback_btn,editable and item and item.get('rollback')),
                           (self.replace_file_btn,editable and item and (copies or not item['web'] and not bound)),
                           (self.delete_btn,editable and item and not (item['id'] in source.selected and (core or source.mix))),
                           (self.add_btn,editable and item),(self.link_btn,editable and selected),
                           (self.file_btn,editable and not self.cache_options),(self.cache_btn,editable)):
            btn.configure(state='normal' if usable and not self.local_task else 'disabled')
        for entry in (self.link_entry,self.name_entry):
            entry.configure(state='normal' if editable else 'disabled')

    def _connection_options(self, core, interrupted, pending):
        """Avoid dead refresh and strict-route controls until a core exists."""
        if core is not None:
            if not self.runtime_controls.winfo_manager():
                self.idle_runtime.pack_forget()
                self.runtime_controls.pack(fill='x')
            self.runtime_caption.configure(text=self._runtime_caption_text)
            self.local_check_btn.configure(text='核对连接' if interrupted else '测试连接',
                                           command=self.refresh, state='disabled' if self.local_task else 'normal')
            return
        if not self.idle_runtime.winfo_manager():
            self.runtime_controls.pack_forget()
            self.idle_runtime.pack(fill='x')
        source = self.backend.sources
        available = bool(source.active and not source.recovery_required and not self.config_read_failed)
        self.local_check_btn.configure(text='本地自查',command=lambda:self.select_page(3),
                                       state='disabled' if self.local_task else 'normal')
        self.runtime_caption.configure(text='独立代理未连接。连接后可切换分流模式、查看虚拟网卡和严格路由。')
        handoff = pending or getattr(self, '_handoff_pending', False)
        if handoff:
            note = '有上次接管记录，请先到「接管中心」核对，避免两种代理同时接管。'
        elif not available:
            note = '请先在「连接与订阅」中恢复或选择订阅。'
        else:
            note = '希望整机流量走代理时可使用 TUN。严格路由是额外的 DNS 保护，可在连接后单独开启。'
        self.idle_tun_note.configure(text=note)
        if handoff or available:
            self.idle_tun_btn.configure(text='打开接管中心' if handoff else 'TUN 接管…',
                                        command=self.open_capture_center if handoff else self._tun_button,
                                        state='disabled' if self.local_task else 'normal')
            if not self.idle_tun_btn.winfo_manager():
                self.idle_tun_btn.pack(anchor='w',pady=(8,0))
        else:
            self.idle_tun_btn.pack_forget()

    def _recovery_key(self):
        core=self.backend.core
        pid=getattr(getattr(core,'child',None),'pid',None)
        try:
            tag=hashlib.sha256(self.backend.lease.path.read_bytes()).hexdigest() if self.backend.lease.path.exists() else ''
        except (OSError, ValueError):
            tag='unreadable'
        return pid,tag

    def _reset_recovery(self, *, schedule=False):
        self._recovery_generation=self._recovery_key()
        self._recovery_retries=0
        self._recovery_exhausted=False
        self.recovery_terminal=''
        if schedule:
            self.next_check=time.monotonic()+15

    def _cancel_start(self):
        gate = getattr(self.backend, 'start_gate', None)
        if self.local_kind == 'start' and gate:
            if gate.cancel():
                self.cancel_start_btn.configure(state='disabled')
                self._start_progress(force=True)
            else:
                self.display('选点已经确认，连接完成后可点「断开」。', '#deab22')

    def _start_progress(self, *, force=False):
        gate = getattr(self.backend, 'start_gate', None)
        if not gate:
            return
        now = time.monotonic()
        if not force and now < self._next_start_progress:
            return
        self._next_start_progress = now + 1
        note = ('正在取消，等待当前请求结束' if gate.cancelled else
                '正在完成连接' if gate.sealed else self.backend.start_status or self.local_task)
        caption = f'{note} · {max(0, int(now - self._start_since))} 秒'
        self.local_title.configure(text=note)
        self.countdown.set(caption)
        self.status.set(caption + (' · 可在「连接与订阅」取消' if self.active_page != 6 and
                                  not gate.sealed and not gate.cancelled else ''))
        if gate.sealed:
            self.cancel_start_btn.pack_forget()

    def _local_action_buttons(self, kind):
        bar = getattr(getattr(self, 'strip', None), 'action_bar', None)
        buttons = {
            'start': ('connect_btn',), 'stop': ('connect_btn',), 'refresh': ('refresh_btn',),
            'select': ('use_btn',), 'switch': ('use_btn',), 'resident': ('resident_btn',),
            'capture_check': ('capture_refresh_btn',), 'handoff': ('handoff_btn',),
            'keep': ('keep_btn',), 'archive': ('archive_btn',), 'rules': ('setup_button',),
            'recovery_sync': ('sync_recovery_btn',),
        }
        result = [getattr(self, name, None) for name in buttons.get(kind, ())]
        if kind == 'mix':
            result.append(getattr(getattr(self, 'inventory', None), 'apply_btn', None))
        if bar and kind in ('resident', 'select', 'switch', 'mix'):
            result.append(bar.use)
        return result

    def _local_receipt(self, op, kind, *, error=False, partial=False):
        labels = {'start': '控制器已连接', 'stop': '已断开', 'select': '已保存订阅选择',
                  'switch': '已切换订阅', 'mix': '已保存勾选', 'resident': '常驻设置已保存',
                  'refresh': '订阅已更新', 'metadata': '订阅已核对', 'rules': '分流已核对',
                  'handoff': '接管已核对', 'keep': '已核对归还状态', 'archive': '交接记录已核对',
                  'recovery_sync': '恢复副本已同步'}
        if op is None:
            return
        if error:
            self._end_feedback(op, '未完成', error=True)
            if kind in labels:
                self._toast('local/' + kind, '操作未完成，请查看本页提示', 'error', op)
            return
        if partial:
            self._end_feedback(op, '待核对', error=True)
            self._toast('local/' + kind, '已提交，仍需核对', 'warn', op)
            return
        label = labels.get(kind)
        self._end_feedback(op, label or ('已核对' if kind == 'capture_check' else ''))
        if label:
            # A failed local operation stays visible until dismissed. A verified retry
            # supersedes that same operation only, never an unrelated failure.
            if getattr(self, 'toasts', None) is not None:
                self.toasts.clear_resolved_error('local/' + kind, op.operation_id)
            self._toast('local/' + kind, label, 'success', op)

    def _sync_recovery_copy(self):
        if not self.local_task and not self.backend.sources.recovery_required:
            self._work('recovery_sync', '正在同步恢复副本', self.backend.sources.retry_recovery_sync)

    def _work(self,kind,title,action,*,auto_recovery=False,refresh_target=None):
        self._dismiss_switch()
        scan = getattr(getattr(getattr(self, 'inventory', None), 'geo', None), 'stop', None)
        if isinstance(scan,threading.Event) and kind not in ('preflight','cache_list','index','stop','release'):
            note = '正在识别地区。请等待完成，或先到「全部节点」停止识别。'
            self.display(note,'#deab22')
            return
        if self.config_read_failed and kind in ('select','switch','delete','refresh','mix','start','rules','take','preselect','handoff','resident'):
            note = '设置未读入。请先到「设置」重新读取配置，避免覆盖锁定和选点。'
            self._local_view(note)
            self.display(note,'#deab22')
            return
        if self.backend.sources.recovery_required and kind not in ('catalog','stop','release','capture_check','keep'):
            note = '请先在「连接与订阅」恢复目录，原文件仍保留。'
            self._local_view(note)
            self.display(note,'#deab22')
            return
        self._recovery_auto=bool(auto_recovery and kind=='stop')
        if self.downloading_update and kind not in ('stop', 'release'):
            self._local_view('正在下载更新，请稍后再操作。')
            if kind in ('add','cached','cache_list'):
                self._import_message('正在下载软件更新，请稍后再操作。','warn')
            return
        if self.local_task:
            return
        if kind in ('select','delete','switch','refresh','review_update','add','cached','preselect') and self.inventory.dirty:
            note = '「全部节点」有未保存的勾选，请先应用或撤销。'
            self.display(note,'#deab22')
            self._local_view(note)
            return
        if kind == 'refresh' and refresh_target is None:
            refresh_target = self._review()
        active_update = (kind=='refresh' and self.backend.core and refresh_target['id'] in self.backend.sources.selected)
        changing = bool(active_update or kind in ('switch','rules','take','port','release','handoff','keep','archive')
                        or (kind=='mix' and self.backend.core))
        active_blob = refresh_target['blob'] if active_update else None
        if changing:
            if self._restore_blocked() or self.app_routes.writing or self.diagnostic_waiting:
                note = '另一项网络操作尚未完成，请稍后重试。'
                self._local_view(note)
                self.display(note,'#deab22')
                return
            self.invalidate()
            self.runtime_busy = self.changing_live = True
            self.runtime_revision += 1
            self.pending = None
            self.display(title+'…','gray')
        if changing or kind == 'start':
            self.backend.selection_cancel = self.cancel
        if changing or kind in ('start','mix','preselect','select','delete','refresh','add','cached','fill_sources','resident'):
            original_revision = getattr(self, '_config_revision', None)
            self.backend.selection_valid = lambda: (
                self._selection_authorized() and original_revision == getattr(self, '_config_revision', None))
        op = self._local_action = self._new_action(kind)
        self._local_generation = getattr(self, 'generation', 0)
        self._local_revision = op.revision
        self._start_feedback(op, *self._local_action_buttons(kind))
        self.local_kind=kind
        self.local_task=title
        if kind == 'start':
            from .startup_health import StartGate
            self.backend.start_gate = StartGate()
            self._start_since = self._next_start_progress = time.monotonic()
        if kind in ('start', 'stop'):
            self._after_start_page = None
            self._set_rail_state('正在连接' if kind == 'start' else '正在断开')
            self.countdown.set(title)
            self.display(title+'…', 'gray')
        if kind in ('add','cached','cache_list'):
            self._import_progress(time.monotonic())
        self._local_view('')
        def run():
            try:
                if changing:
                    with self.switch_lock:
                        previous_bank = getattr(getattr(self.backend.core, 'pools', None), 'bank', None)
                        result = action()
                        if active_update and result.get('blob') == active_blob:
                            self.events.put(main._JobEvent(op, 'independent', 'metadata', None, ''))
                            return
                        if kind in ('switch','refresh','mix'):
                            # Commit is complete; a transient read error must not report a rollback.
                            core = self.backend.core
                            switched = previous_bank != getattr(getattr(core, 'pools', None), 'bank', None)
                            try:
                                snapshot = core.api.proxies()
                            except Exception:
                                snapshot = None
                            title = result.title if isinstance(result, _SourceReceipt) else ''
                            result = _AppliedCatalog(snapshot, getattr(core, 'selection_note', '') if switched else '', title)
                else:
                    result=action()
            except Exception as exc:
                from .startup_review import NoConnection
                if kind in _CAPTURE_DEFAULTS:
                    result = _capture_failure(kind, exc)
                    info = result.note
                else:
                    info = _operation_error(kind, exc)
                    actionable = isinstance(exc, Problem) and exc.code in ('cancelled', 'standby', 'manual_switch')
                    result = exc if isinstance(exc, NoConnection) or actionable else None
                self.events.put(main._JobEvent(op, 'independent', kind, result, info))
            else:
                self.events.put(main._JobEvent(op, 'independent', kind, result, ''))
        if not main.start_worker(run, name='independent-'+kind):
            self.events.put(main._JobEvent(op, 'independent', kind, None, main.WORKER_UNAVAILABLE))

    def _import_link(self):
        if not self._can_import():
            return
        if self.cache_options:
            idx=self.cache_choice.current()
            if not 0<=idx<len(self.cache_options):
                self._import_message('请选择要导入的订阅。','warn')
                return
            choice=self.cache_options[idx]
            existing = [p for p in self.backend.sources.items if choice.matches(p)]
            if existing:
                if len(existing) == 1 and not choice.online and not existing[0]['web']:
                    self._work('local_preview','正在核对本地来源',lambda:(existing[0],preview_copy(choice),True))
                else:
                    self._import_message('已保存此来源，请在上方选择原订阅并更新。','warn')
                return
            name=self.name_entry.get().strip()
            settings = self.s
            self._work('cached','正在校验本机副本',lambda:self.backend.import_snapshot(
                choice,name,keep_selection=True,settings=settings))
            return
        url=self.link_entry.get().strip()
        name=self.name_entry.get().strip()
        links = list(dict.fromkeys(url.split()))
        if not links or not all(valid_link(link) for link in links):
            reason = ('请粘贴 HTTPS 订阅链接，也可选择本地文件或从 FlClash 导入。' if not links else
                      '请检查每条地址是否为完整的 HTTPS 链接，每行只粘贴一条。' if len(links)>1 else
                      '链接无效。请粘贴以 https:// 开头的完整订阅地址，或选择本地文件。')
            self._import_message(reason,'warn')
            self._link_warning = True
            self.link_entry.focus_set()
            return
        if len(links)>1:
            self._batch(name,links,'link')
            return
        url=links[0]
        self._work('add','正在下载并校验',lambda:self.backend.add(name,link=url,keep_selection=True))

    def _batch(self,name,values,key):
        def batch():
            added, failed = [], []
            for i,value in enumerate(values,1):
                label = f'{name} {i}' if name else ''
                try:
                    added.append(self.backend.add(label, keep_selection=True, **{key:value}))
                except (OSError,ValueError,Problem):
                    failed.append(str(i))
            if not added:
                raise Problem('没有成功导入订阅。请检查文件或链接，逐份导入可查看原因。')
            note = f'已添加 {len(added)} 份订阅。'
            if failed:
                note += '第 '+'、'.join(failed)+' 项失败。'
            return dict(added[-1], batch_note=note+'到「全部节点」勾选要一起使用的节点。')
        self._work('add',f'正在导入 {len(values)} 份订阅',batch)

    def _import_file(self):
        if not self._can_import() or self.cache_options:
            return
        path=filedialog.askopenfilename(parent=self.root,title='选择本地订阅',multiple=True,
            filetypes=[('Clash 订阅','*.yaml *.yml *.txt *.json'),('所有文件','*.*')])
        if path:
            name=self.name_entry.get().strip()
            if isinstance(path,(tuple,list)):
                if len(path)>1:
                    self._batch(name,tuple(path),'file')
                    return
                path=path[0]
            self._work('add','正在校验节点',lambda:self.backend.add(name,file=path,keep_selection=True))

    def _update(self):
        p = self._review()
        if not p or self.local_task:
            return
        if p['web']:
            self._review_update(p)
        elif 'provider_key' in p or 'profile_id' in p:
            self._work('local_preview','正在核对本地来源',lambda:(p,update_choice(p)))
        else:
            self._update_file(anchor=self.refresh_btn)

    def _update_file(self, *, anchor=None):
        p = self._review()
        if not p or self.local_task:
            return
        store = self.backend.sources
        copies = store.display_groups.children(store.items,p['id'])
        if copies:
            # Folding a copy must not make its own update or rollback unreachable.
            revision = store.revision
            def choose(row, undo=False):
                if self.local_task or revision != store.revision or self._review() != p:
                    self._local_view('订阅已变化，请重新选择。')
                elif undo:
                    self._review_update(row,rollback=True)
                elif 'provider_key' in row or 'profile_id' in row:
                    self._work('local_preview','正在核对本地来源',lambda:(row,update_choice(row)))
                else:
                    self._choose_update_file(row)
            anchor = anchor or self.replace_file_btn
            previous = getattr(self,'_copy_menu',None)
            if previous is not None:
                previous.destroy()
            self._copy_menu = menu = tk.Menu(anchor,tearoff=False)
            if not p['web'] and 'profile_id' not in p:
                menu.add_command(label='更新本组的原始文件',command=lambda:choose(p))
            for child in copies:
                label = f"#{child['number']} {child['name']}"
                menu.add_command(label='更新副本 '+label,command=lambda row=child:choose(row))
                if child.get('rollback'):
                    menu.add_command(label='回退副本 '+label,command=lambda row=child:choose(row,True))
            try:
                menu.tk_popup(anchor.winfo_rootx(),anchor.winfo_rooty()+anchor.winfo_height())
            finally:
                menu.grab_release()
        elif not p['web'] and 'provider_key' not in p and 'profile_id' not in p:
            self._choose_update_file(p)

    def _choose_update_file(self, p):
        path = filedialog.askopenfilename(parent=self.root,title='选择同一来源的新节点文件',
            filetypes=[('Clash 订阅','*.yaml *.yml *.txt *.json'),('所有文件','*.*')])
        if path:
            self._work('local_preview','正在核对节点文件',lambda:(p,select_file(path,preview_update=True)))

    def _rollback_subscription(self):
        item = self._review()
        if item and item.get('rollback') and not self.local_task:
            self._review_update(item,rollback=True)

    def _review_update(self, item, choice=None, importing=False, *, rollback=False):
        settings = self.s
        self._work('review_update','正在预检上一版' if rollback else '正在预检订阅',
                   lambda:(item,choice,importing,self.backend.preview_update(
                       item,settings,choice=choice,rollback=rollback)))

    def _confirm_local_update(self, item, choice, importing=False, review=None):
        store, core, settings = self.backend.sources, self.backend.core, self.s
        revision, config = store.revision, getattr(self, '_config_revision', None)
        manual = isinstance(choice, LocalFile)
        detail = ('请确认所选文件来自同一来源。' if manual else
                  'FlClash · '+choice.caption() if choice else '')
        prompt = review.describe(item) if review else f"更新 #{item['number']}「{item['name']}」的本地副本？"
        if detail:
            prompt = detail + '\n\n' + prompt
        if self.backend.core and item['id'] in self.backend.sources.selected:
            prompt += '\n此来源正在使用，将核验并应用新节点。'
        title = '回退上一版' if review and review.rollback else '更新本地副本' if choice else '更新订阅'
        confirm = choice or (review and review.requires_confirmation)
        if confirm and not messagebox.askyesno(title,prompt,parent=self.root,default='no'):
            return
        def still_current():
            # Also check inside the worker after waiting for the switch lock. No Tk calls here.
            return (self.backend.sources is store and revision == store.revision and
                    self.backend.core is core and settings == self.s and
                    config == getattr(self, '_config_revision', None) and item in store.items and
                    (not core or (not self.connection_loss and not self._port_misses and core.alive() and
                                  not (core.live and core.live.failed))))

        if (self.local_task or not still_current() or
                (not importing and (self._review() or {}).get('id') != store.display_groups.owner(item['id']))):
            self._local_view('订阅、设置或连接状态已变化，未更新。请重新核对。')
            return
        if importing:
            self._review_source(item['id'])
            self._close_cache()
            self.show_import = False
        def apply():
            if not still_current():
                raise Problem('订阅、设置或连接状态已变化，未更新。请重新核对。')
            if review is not None:
                return self.backend.apply_update(item,review,settings,choice=choice)
            if manual:
                return self.backend.add(old=item,file=choice,settings=settings)
            return self.backend.import_snapshot(choice,old=item,settings=settings)
        message = ('正在回退上一版' if review and review.rollback else '正在应用已核对的订阅' if review else
                   '正在核对节点文件' if manual else '正在更新本地副本')
        self._work('refresh',message,apply,refresh_target=item)

    def _delete(self):
        p = self._review()
        store, core, settings = self.backend.sources, self.backend.core, self.s
        revision, config = store.revision, getattr(self, '_config_revision', None)
        if p and p['id'] in self.backend.sources.selected and (self.backend.core or self.backend.sources.mix):
            self._local_view('请先切换订阅或断开，再删除正在使用的订阅。')
            return
        if p and messagebox.askyesno('删除订阅',f"将从本机删除「{p['name']}」和对应节点。含此订阅的方案将无法完整载入。继续吗？",
                                     parent=self.root,default='no'):
            if (self.backend.sources is not store or revision != store.revision or core is not self.backend.core
                    or self._review() != p or self.s != settings or config != getattr(self, '_config_revision', None)):
                self._local_view('确认期间订阅或设置已变化，请核对后重新删除。')
                return
            self._work('delete','正在删除',lambda:self.backend.delete(p, settings=settings))

    def _use(self,event=None,*,target_id=None):
        idx = self.profiles.current()
        source = self.backend.sources
        if not self.local_task and 0 <= idx < len(source.display_items):
            self._dismiss_switch()
            item = source.display_items[idx]
            self.review_id = item['id']
            self._source_target_id = target_id
            self._local_view('')

    def _render_source_actions(self, reviewed, editable):
        from .resident import scope_for
        store = self.backend.sources
        rows = _source_options(store, reviewed)
        self._source_ids = tuple(row['id'] for row in rows)
        self._source_shown = _source_stamp(store, rows)
        # A folded child remains its own source. Only the three buttons below
        # the picker use it. Rename, update and delete retain their old scope.
        target = next((p for p in rows if p['id'] == self._source_target_id), None)
        if target is None:
            target = store.active if store.active and store.active in rows else reviewed
        self._source_target_id = target['id'] if target else None
        if len(rows) > 1:
            self.source_picker['values'] = [_source_option_label(store, p, reviewed['id']) for p in rows]
            self.source_picker.current(rows.index(target))
            self.source_picker.configure(state='readonly' if editable else 'disabled')
            if not self.source_picker.winfo_manager():
                self.source_picker.pack(fill='x', pady=(5,0), before=self.source_panel)
        else:
            self.source_picker.pack_forget()
        resident = self._source_target_id in store.resident_ids
        can_use = _can_use_source(store, target, True)
        can_solo = bool(store.resident_ids and _can_use_source(store, target, False))
        if self.local_kind in ('switch','select'):
            title = '切换中…'
        elif not can_use:
            title = '使用中' if self.backend.core and self._live() and not getattr(self,'connection_stale',False) else '已选择'
        elif store.resident_ids:
            title = '应用常驻组合' if target == store.active else '用作主订阅'
        elif scope_for(store, target['id']):
            title = '按上次勾选使用'
        else:
            title = '单独使用此订阅' if store.mix else '使用此订阅'
        self.use_btn.set_text(title)
        self.resident_btn.set_text('取消常驻' if resident else '设为常驻')
        for btn, enabled in ((self.use_btn, can_use), (self.resident_btn, target), (self.solo_btn, can_solo)):
            btn.configure(state='normal' if editable and enabled else 'disabled')
        previous = store.data.get('previous_mix')
        self.use_btn.set_variant('tonal' if previous else 'primary')
        self.previous_btn.configure(state='normal' if editable and previous else 'disabled')
        if previous:
            if not self.previous_btn.master.winfo_manager():
                self.previous_btn.master.pack(fill='x', pady=(10,0), before=self.use_btn.master)
        else:
            self.previous_btn.master.pack_forget()
        return target

    def _source_hint(self, item):
        from .resident import scope_for
        store = self.backend.sources
        changing = _resident_changes_selection(store, item)
        if item['id'] in store.resident_ids:
            hint = ('取消常驻后立即从当前组合移除' if changing
                    else '取消常驻只去掉标记，' + _unchanged_source(store, item))
        else:
            hint = ('设为常驻后立即加入当前组合' if changing else '设为常驻后当前选择不变')
            hint += '，换主订阅时保留'
        if changing and not self.backend.core:
            hint += '。新选择在连接后生效'
        line = hint + '。'
        if store.data.get('previous_mix'):
            return line + '换主订阅或更改常驻会清除恢复记录。如需恢复原勾选，请先点「恢复之前组合」。'
        elif store.resident_ids and _can_use_source(store, item, True):
            action = '应用常驻组合' if item == store.active else '用作主订阅'
            line += f'「{action}」仅保留主订阅和常驻。'
        if store.resident_ids and _can_use_source(store, item, False):
            line += '临时单用全部节点' + ('，可恢复原勾选。' if store.mix else '。')
        elif store.mix and not store.resident_ids and not scope_for(store, item['id']):
            line += '单独使用会选用该来源全部节点。'
        return line

    def _choose_source(self, event=None):
        index = self.source_picker.current()
        if self.local_task or not 0 <= index < len(self._source_ids):
            return
        self._dismiss_switch()
        self._source_target_id = self._source_ids[index]
        self._local_view('')

    def _source_target(self):
        if self.local_task:
            return
        store = self.backend.sources
        reviewed = self._review()
        rows = _source_options(store, reviewed)
        if not rows:
            return
        if _source_stamp(store, rows) != self._source_shown:
            self._local_view('订阅或常驻设置已变化，请核对后再试。')
            return
        return next((p for p in rows if p['id'] == self._source_target_id), None)

    def _toggle_resident(self):
        item = self._source_target()
        if not item:
            return
        store, settings = self.backend.sources, self.s
        enabled = item['id'] not in store.resident_ids
        revision = store.revision
        changing = _resident_changes_selection(store, item)
        previous = bool(store.data.get('previous_mix'))
        if changing and self._has_inventory_draft():
            note = '「全部节点」有未保存的勾选，请先应用或撤销。'
            self._local_view(note)
            self.display(note, '#deab22')
            return
        if changing and self.backend.core and not self._live():
            self._local_view('请先核对本机连接，再调整当前组合。')
            return

        def apply():
            if self.backend.sources is not store:
                raise Problem('订阅目录已变化，请核对后再试。')
            self.backend.set_resident(item, enabled, settings, expected=revision)
            action = '已设为常驻' if enabled else '已取消常驻'
            if changing:
                effect = '已加入当前组合' if enabled else '已从当前组合移除'
            else:
                effect = _unchanged_source(store, item)
            if previous:
                effect += '，已清除之前组合的恢复记录'
            return _SourceReceipt(f'{_source_number(item)}「{_source_name(store,item)}」{action}，{effect}')

        # Membership edits reuse the staged switch and readback.
        # Metadata alone must not reset the active connection or manual draft.
        self._work('mix' if changing else 'resident', '正在保存常驻设置', apply)

    def _dismiss_switch(self, *, accepted=False):
        if getattr(self, '_switch_offer', None) is None:
            return
        self._switch_offer = None
        self.switch_prompt.pack_forget()
        self.source_actions.pack(fill='x')
        if not accepted:
            self.status.set('已取消，原订阅和选点不变。')

    def _cancel_switch(self, _event=None):
        if getattr(self, '_switch_offer', None) is not None:
            self._dismiss_switch()
            self._local_view('')
            self.strip.focus_set()
        return 'break'

    def _switch_context(self):
        return (self._source_shown, self._source_target_id, self.backend.sources.revision,
                id(self.backend.core), self.s, getattr(self, '_config_revision', None))

    def _offer_manual_switch(self, proposal):
        self._local_view('')
        store = self.backend.sources
        item = next((p for p in store.items if p['id'] == proposal.primary), None)
        if (self.active_page != 6 or not item or self.closing or not self.s.paused
                or proposal.online != bool(self.backend.core)
                or (not proposal.restoring and proposal.primary != self._source_target_id)):
            self.display('选点已暂停，未切换。请回到「连接与订阅」核对。', '#deab22')
            return
        self._close_more()
        self._switch_offer = (proposal, self._switch_context())
        self.source_actions.pack_forget()
        action = '恢复组合' if proposal.restoring else '临时单用' if proposal.temporary else '切换主订阅'
        self.switch_subject.configure(text=f'{action}「{_source_name(store, item)}」需要重新选点')
        if proposal.online:
            detail = '涉及  ' + '、'.join(proposal.affected) + '\n只为这些组在所选地区测速选点，未测通则保留原连接。'
        else:
            choices = {}
            for group, name in proposal.preselected:
                choices.setdefault(name, []).append(group)
            detail = '预选  ' + '；'.join('、'.join(groups) + ' → ' + name for name, groups in choices.items())
            detail += '。尚未测速，连接时再验证。'
        self.switch_detail.configure(text=detail)
        self.switch_once.set_text('仅本次切换' if proposal.online else '确认预选并切换')
        self.switch_prompt.pack(fill='x', pady=(8, 0))
        self.status.set('自动换点将继续暂停。请确认本次选点，或取消保留原选择。')
        self.switch_cancel.focus_set()
        self.local_area.reveal(self.switch_prompt)

    def _accept_switch(self):
        pending = getattr(self, '_switch_offer', None)
        if not pending:
            return
        proposal, context = pending
        self._dismiss_switch(accepted=True)
        if (self.active_page != 6 or self.local_task or self.closing or context != self._switch_context()
                or not self.s.paused or (proposal.online and (not self._live() or self.connection_stale))):
            self._local_view('')
            self.display('订阅、连接或设置已变化，未切换。请重新选择。', '#deab22')
            return
        if proposal.restoring:
            self._restore_previous(approval=proposal)
        else:
            self._use_selected(keep_residents=not proposal.temporary, approval=proposal)

    def _restore_previous(self, *, approval=None):
        store, settings = self.backend.sources, self.s
        if not store.data.get('previous_mix') or not self._source_target():
            return
        if self.backend.core and not self._live():
            self._local_view('请先核对本机连接，再恢复组合。')
            return
        _, expected = self._source_shown

        def restore():
            if self.backend.sources is not store:
                raise Problem('订阅目录已变化，请核对后再试。')
            self.backend.restore_previous(settings, expected=expected, approval=approval)
            return _SourceReceipt('已恢复之前的组合和勾选')

        self._work('switch' if self.backend.core else 'select', '正在恢复之前的组合', restore)

    def _use_selected(self, *, keep_residents=True, approval=None):
        item = self._source_target()
        store, settings = self.backend.sources, self.s
        if not _can_use_source(store, item, keep_residents):
            return
        if self.backend.core and not self._live():
            self._local_view('请先核对本机连接，再切换主订阅。')
            return

        shown = self._source_shown
        reviewed = self._review()

        def use():
            latest = {p['id']:p for p in store.items}
            parent = latest.get(reviewed['id'])
            if (self.backend.sources is not store or not parent
                    or _source_stamp(store, _source_options(store, parent)) != shown):
                raise Problem('订阅或常驻设置已变化，请核对后再试。')
            self.backend.use(latest[item['id']], settings, keep_residents=keep_residents, approval=approval)
            title = ('已切换订阅至' if keep_residents else '已临时单独使用') + '「' + _source_name(store,item) + '」'
            if not keep_residents:
                title += '，常驻标记保留'
                if store.data.get('previous_mix'):
                    title += '。可点「恢复之前组合」找回原勾选'
                elif _can_use_source(store, store.active, True):
                    title += '。可点「应用常驻组合」重新加入常驻来源'
            return _SourceReceipt(title)

        if self.backend.core:
            self._work('switch','正在验证新订阅和各组节点',use)
        else:
            self._work('select','正在选择订阅',use)

    def _advanced(self):
        if self.local_task or self._restore_blocked():
            self.display('请等待当前网络操作完成。','#deab22')
            return
        core = self.backend.core
        target = not self.advanced_capture
        if not target and core and self.backend.lease.path.exists() and self._current_tun() is not False:
            self._local_view('请先点「关闭 TUN」或「还原系统代理」保留其中一种，再关闭高级模式。')
            return
        try:
            takeover.set_advanced(self.backend.root,target)
        except OSError:
            self._local_view('高级模式设置未保存，请检查目录权限。')
            return
        self.advanced_capture = target
        if core:
            core.capture.advanced = target
        self._local_view('高级模式已开启。系统代理和 TUN 可以分别开关。当前网络未改变。' if target else
                         '已恢复普通模式。下次切换时会自动解除本软件的另一种接管。')

    @property
    def _capture_state(self):
        return self._capture_readout.snapshot

    @_capture_state.setter
    def _capture_state(self, snapshot):
        # Network rescue clears the cached observation with None. Revoke its
        # authorization immediately, preserving only the historical reading.
        if snapshot is None:
            self._invalidate_capture('网络环境')
            return
        readout = getattr(self, '_capture_readout', takeover.CaptureReadout())
        self._capture_readout = readout.accept(snapshot, readout.auth_epoch)

    @_capture_state.deleter
    def _capture_state(self):
        del self._capture_readout

    def _invalidate_capture(self, *fields):
        readout = getattr(self, '_capture_readout', takeover.CaptureReadout())
        self._capture_unknown = ()
        self._capture_readout = readout.invalidate(*fields)
        self.backend._capture_auth_epoch = self._capture_readout.auth_epoch
        self._capture_attempts = 0
        self._capture_retry = None

    def _schedule_capture_check(self):
        if (not getattr(self, '_capture_open', False) or getattr(self, 'closing', False)
                or getattr(self, '_capture_retry', None) or getattr(self, '_capture_flight', None)
                or getattr(self, '_capture_attempts', 0) >= 2 or not getattr(self, 'root', None)):
            return
        ticket = self._capture_retry = object()
        epoch = self._capture_readout.auth_epoch
        self._capture_attempts = getattr(self, '_capture_attempts', 0) + 1

        def retry():
            if ticket is not self._capture_retry:
                return
            self._capture_retry = None
            if self.closing or not self._capture_open or epoch != self._capture_readout.auth_epoch:
                return
            if self.local_task or self.runtime_busy:
                self._schedule_capture_check()
            else:
                self._inspect_capture(automatic=True)

        self.root.after(250 * self._capture_attempts, retry)

    @staticmethod
    def _capture_differences(fields, unknown=()):
        """Only field labels and coarse results may leave the readout."""
        labels = {'TUN', 'PAC', '手动代理', '代理地址', '端口归属', 'FlClash TUN', '连接或接管状态',
                  '网络环境', '核对结果', '当前会话'}
        return tuple((name, '读取失败 / 未知' if name in unknown or name == '核对结果' else '已变化')
                     for name in dict.fromkeys(fields) if name in labels)

    def capture_status(self):
        """Cached, redacted view for the rescue panel. Never do I/O on the UI thread."""
        snapshot = getattr(self, '_capture_state', None)
        core = self.backend.core
        if snapshot:
            result = self._capture_readout.public()
            result.update(self._capture_readout.permissions())
            unknown = getattr(self, '_capture_unknown', ())
            fields = result['changed_fields']
            if snapshot.session != (id(core) if core else 0):
                fields = (*fields, '当前会话')
                result.update(stale=True, usable=False, can_takeover=False, can_keep=False,
                              can_repair=False, can_handoff=False)
            if (getattr(self, '_handoff_pending', False) and not result.get('review')
                    and getattr(snapshot, 'record_kind', '') not in ('corrupt', 'oversized', 'inaccessible')):
                hint = _RETURN_TUN if snapshot.tun else takeover.HANDOFF_PENDING
                if snapshot.proxy == 'ours' and snapshot.tun is False:
                    hint = ('可继续使用本软件的系统代理。要切换到 TUN，请先点「还给 FlClash」，'
                            '核对原接管状态后再点「TUN 接管」。')
                result.update(pending=True, can_restore=True, can_takeover=False, can_handoff=False, blocker=hint)
            if self.local_task or self.runtime_busy or result['stale'] or (core and self._port_misses):
                result.update(stale=True, usable=False, can_takeover=False, can_keep=False,
                              can_handoff=False, can_repair=False)
            result['differences'] = self._capture_differences(fields, unknown)
            if result['stale']:
                result['summary'] = '上次核对（只读）\n' + result['summary']
            return result
        return dict(summary='接管状态尚未核对', blocker='请打开接管中心重新核对。', stale=True,
                    usable=False, differences=(), can_keep=False, can_takeover=False, can_restore=bool(getattr(self, '_handoff_pending', False)),
                    can_repair=False, auth_epoch=getattr(self.backend, '_capture_auth_epoch', 0),
                    can_handoff=False, pending=getattr(self, '_handoff_pending', None), proxy='unknown', pac=None, owned=False,
                    tun=None, external_tun=None, port=0, proxy_port=0, external_ports=(),
                    verified_ports=(), admin=None, writable=None)

    def _toggle_capture_center(self):
        if not self._capture_open:
            return self.open_capture_center()
        self._capture_open = False
        self.center_btn.set_text('接管中心与高级选项')
        self.capture_box.pack_forget()
        self._local_view()

    def open_capture_center(self):
        """Read-only entry point for the rescue panel, also available when disconnected."""
        self.select_page(6)
        if self.active_page != 6:
            return
        self._capture_open = True
        self.center_btn.set_text('收起接管中心')
        self.capture_box.pack(fill='x', pady=(6, 0), after=self.local_info)
        self.local_area.canvas.yview_moveto(0)
        self.render_capture_center()
        self._inspect_capture()

    def _offer_capture_center(self, reason):
        if messagebox.askyesno('核对 FlClash 接管状态',
                reason + '\n\n现在打开接管中心重新核对吗？仅核对不会更改网络。',
                parent=self.root, default='no') and not self.closing:
            self.open_capture_center()

    def render_capture_center(self):
        """Redraw an expanded panel from cache, without navigating or starting a probe."""
        if not getattr(self, '_capture_open', False):
            return
        status = self.capture_status()
        if hasattr(self, 'capture_diff'):
            rows = status.get('differences', ())
            if rows:
                self.capture_diff.configure(text='核对项目　　　　最新状态\n' +
                                            '\n'.join(name + '　·　' + state for name, state in rows))
                self.capture_diff.pack(fill='x', before=self.capture_hint, pady=3)
            else:
                self.capture_diff.pack_forget()
        self.capture_detail.configure(text=status['summary'])
        hint = ('正在核对接管状态…' if self.local_kind == 'capture_check' else
                '请重新核对后再操作。' if status['stale'] else status['blocker'] or
                '可保留 FlClash，也可交给本软件的系统代理。仅本机端口不接管系统流量。')
        self.capture_hint.configure(text=hint)
        idle = not self.local_task and not self.runtime_busy
        active = getattr(getattr(self.backend, 'sources', None), 'active', None)
        self.center_port_btn.configure(state='normal' if idle and active else 'disabled')
        self.keep_btn.set_text('还给 FlClash' if status['pending'] else '继续让 FlClash 管')
        # A stale return opens a fresh check and cannot execute an old plan.
        can_return = ((status['can_restore'] and (status['stale'] or status['tun'] is not True))
                      if status['pending'] else status['can_keep'])
        self.keep_btn.configure(state='normal' if idle and can_return else 'disabled')
        self.handoff_btn.configure(state='normal' if idle and status['can_takeover'] else 'disabled')
        self.capture_refresh_btn.configure(state='normal' if idle else 'disabled')
        if status['pending']:
            self.archive_btn.master.pack(fill='x', pady=(8,0))
            self.archive_btn.set_text('确认当前环境' if status.get('review') and not self._capture_state.record else '归档旧记录')
            self.archive_btn.configure(state='normal' if idle and status['can_repair'] else 'disabled')
        else:
            self.archive_btn.master.pack_forget()

    def _inspect_capture(self, *, automatic=False):
        if getattr(self, '_capture_flight', None):
            return
        if self.local_task or self.runtime_busy or self.closing:
            self._local_view('请等待当前操作完成后重新核对。')
            return
        if not automatic:
            self._capture_retry = None
            self._capture_attempts = 0
        readout = getattr(self, '_capture_readout', takeover.CaptureReadout())
        ticket = self._capture_flight = object()
        self._capture_readout = replace(readout, pending_refresh=True)
        def read():
            try:
                result = _inspect_connection(self.backend)
            except Exception as exc:
                result = _capture_failure('capture_check', exc)
            return ticket, readout.auth_epoch, result

        started = self._work('capture_check', '正在核对端口和接管状态', read)
        if started is None and not self.local_task and getattr(self, '_capture_flight', None) is ticket:
            self._capture_flight = None
            self._capture_readout = replace(self._capture_readout, pending_refresh=False)

    def _capture_action(self, kind, *, tun=False):
        state = self._capture_state
        if not state or self.capture_status()['stale']:
            self._inspect_capture()
            return
        if self.backend.core and not self._live():
            self._local_view('本机连接状态待核对，请先检查连接。')
            return
        status = self.capture_status()
        permission = {'handoff': 'can_takeover', 'keep': 'can_restore' if status['pending'] else 'can_keep',
                      'archive': 'can_repair'}.get(kind)
        decision = self._action_state("capture", target=kind, blocked=not permission or not status[permission],
                                      reason=status['blocker'] or '请重新核对接管状态。', recovery="capture_check")
        if not decision.enabled:
            self._local_view(status['blocker'] or '请重新核对接管状态。')
            return
        epoch = status['auth_epoch']
        intent = self._new_action("capture")
        options = {}
        revision = getattr(self, 'runtime_revision', None)
        if kind == 'handoff':
            if state.blocker:
                self._local_view(state.blocker)
                return
            changes = '、'.join(name for name, yes in (
                ('FlClash 的运行中 TUN', state.external.tun), ('FlClash 的系统代理', state.proxy == 'flclash')) if yes)
            if tun:
                if (not state.admin or state.external.tun is not True or self._current_tun() is not False
                        or getattr(self, 'connection_stale', False) or getattr(self, '_home_failed_runtime', False)):
                    self._offer_capture_center('接管权限或 FlClash 的 TUN 状态已变化。')
                    return
                options['strict_before'] = self._strict_route
                operation = takeover.handoff_tun
                title = '将 TUN 交给本软件'
                detail = (f'将保存恢复记录，暂停{changes}，由本软件的 TUN 接管整机流量。'
                          '沿用当前自动路由和严格路由设置。严格路由可能限制 DNS 查询或影响虚拟机联网。'
                          '需要恢复时，请在原 FlClash 内核运行期间先点「仅本机端口」，再点「还给 FlClash」。')
            else:
                operation = takeover.handoff
                title = '交给本软件'
                detail = (f'将关闭{changes}，把当前账户的系统代理切到 127.0.0.1:{state.port}。'
                          '断开只解除本软件接管。需要还原时，请在原 FlClash 内核运行期间点「还给 FlClash」。')
            detail += '\n\n不修改 FlClash 配置文件，不会重启 FlClash。切换期间可能短暂直连。'
        elif state.record and state.tun:
            self._local_view(_RETURN_TUN)
            return
        elif kind == 'archive':
            title = '归档旧交接记录'
            detail = '仅在原客户端已更换或已自行恢复时使用。归档后无法再一键还原上次交接，当前网络不会改变。'
            if state.review and not state.record:
                title = '确认当前环境'
                detail = '请确认当前网络设置可用。确认后可重新接管，不会修改系统设置。'
            operation = takeover.archive_handoff
        elif kind == 'keep':
            title = '还给 FlClash' if state.record else '继续让 FlClash 管'
            detail = ('将解除此次交接的系统代理，并按记录还原原 FlClash 的 TUN 或系统代理。'
                      if state.record else '仅解除本软件的接管，保留本机端口和 FlClash 当前设置。')
            detail += '切换期间可能短暂直连。不会启动或重启 FlClash。'
            operation = takeover.keep_flclash
        else:
            return
        if not messagebox.askyesno(title, state.summary+'\n\n'+detail+'继续吗？',parent=self.root,default='no'):
            return
        if (not self._action_current(intent) or self._capture_state is not state or self._restore_blocked() or self.closing
                or self._capture_readout.auth_epoch != epoch
                or (tun and (self._strict_route != options['strict_before'] or self._current_tun() is not False
                             or getattr(self, 'runtime_revision', None) != revision
                             or getattr(self, 'connection_stale', False) or getattr(self, '_home_failed_runtime', False)))
                or not self.capture_status()[permission] or self.capture_status()['stale'] or (self.backend.core and not self._live())):
            self._local_view('确认期间状态已变化，请重新核对。')
            return

        def change():
            try:
                if getattr(self.backend, '_capture_auth_epoch', 0) != epoch:
                    raise CaptureProblem('capture_changed', '确认后网络已变化，请重新核对。')
                note = operation(self.backend, state, confirmed=True, **options)
            except Exception as exc:
                note = _capture_failure(kind, exc)
            try:
                return _inspect_connection(self.backend), note
            except Exception:
                # An unavailable follow-up snapshot must not erase the first failure.
                if isinstance(note, _CaptureFailure):
                    return None, note
                raise
        self._work(kind, '正在核对并执行「'+title+'」', change)

    def _capture_blocked(self):
        """Gate new capture only. Release, port-only and verified return remain available."""
        if not getattr(self, '_handoff_pending', False) and not takeover.handoff_pending(self.backend):
            return False
        self._handoff_pending = True
        self._resume_proxy = self._resume_tun = False
        self.display(takeover.HANDOFF_PENDING, '#deab22')
        self._local_view(takeover.HANDOFF_PENDING)
        return True

    def _recheck_capture(self):
        from .proxy import lease_pending
        if not self.backend.core and lease_pending(self.backend.lease.path):
            from system_proxy import restore_independent
            restore_independent(self)
            return
        if (self.backend.core and not lease_pending(self.backend.lease.path)
                and (getattr(self.backend, '_lease_tag', None) or getattr(self.backend, '_listener_claim', None))):
            self._work('release', '正在核对手动代理和 PAC 的端口引用', self.backend.release_proxy)
            return
        self.open_capture_center()

    def _port_only(self):
        core = self.backend.core
        if not core:
            self._local_view('仅端口只供指定应用使用。系统代理影响遵循 Windows 设置的应用。TUN 接管整机流量。'
                             '高级模式允许双开，可能造成应用分流与预期不符。')
        elif self._live() and not self._restore_blocked():
            if self._current_tun() is False and not self.backend.lease.path.exists():
                self._work('port', '正在核实本机端口和接管状态',
                           lambda: core.capture.port_only(observe_only=True))
            elif messagebox.askyesno('切换到仅本机端口',
                    '解除本软件的系统代理和 TUN 接管，保留本机端口。其他应用可能直连，继续吗？',
                    parent=self.root,default='no') and self.backend.core is core:
                self._work('port','正在解除接管',core.capture.port_only)
        else:
            self.display('请先核对当前连接，等待网络操作完成。','#deab22')

    def _tun_button(self):
        if self.local_task:
            self.display('请等待本次连接操作完成，再切换 TUN。','#deab22')
            return
        if not self.backend.core:
            if self._capture_blocked():
                return
            self._start_for_tun(False)
        elif self._current_tun() is None or self._home_failed_runtime:
            self.display('正在读取 TUN 状态，请在确认后重试。','#deab22')
            self.refresh_runtime(manual=True)
        else:
            self._request_runtime_change('tun',not self._current_tun())

    def apply_runtime(self, data, proxy, *, strict=None):
        super().apply_runtime(data,proxy,strict=strict)
        state = getattr(self, '_capture_state', None)
        if state:
            fields, unknown = [], []
            for name, before, after in (('TUN', state.tun, self._current_tun()),
                                        ('PAC', state.pac, self._home_pac),
                                        ('手动代理', None if state.proxy == 'unknown' else state.proxy != 'off',
                                         self._home_proxy)):
                if name == 'TUN' and not state.session and before is after is None:
                    continue
                if before is None or after is None:
                    unknown.append(name)
                    fields.append(name)
                elif before != after:
                    fields.append(name)
            if state.proxy_port and (proxy.get('server') or '').lower() not in (
                    f'127.0.0.1:{state.proxy_port}', f'localhost:{state.proxy_port}'):
                fields.append('代理地址')
                if not proxy.get('server') and self._home_proxy is not False:
                    unknown.append('代理地址')
            if fields and (self._capture_readout.usable or self._capture_readout.changed_fields != tuple(fields)
                           or getattr(self, '_capture_unknown', ()) != tuple(unknown)):
                self._invalidate_capture(*fields)
                self._capture_unknown = tuple(unknown)
                self._schedule_capture_check()
        if not getattr(self, "_visual_hidden", False) and self.ready and self.active_page==6 and not self.local_task:
            self._local_view()

    def _proxy(self):
        core=self.backend.core
        if self.local_task or self.runtime_busy:
            self.display('请等待当前接管操作完成。','#deab22')
            return
        if not core:
            self._toggle(system=False)
            return
        if self.backend.lease.path.exists():
            self._work('release','正在还原系统代理',self.backend.release_proxy)
        elif self._capture_blocked():
            return
        elif self._port_misses:
            self.display('正在核对端口归属，暂未启用系统代理。','#deab22')
            self.refresh()
            return
        elif not self._live():
            self.display('未确认端口归属，未启用系统代理。', '#deab22')
            return
        elif (getattr(self, '_external_tun', False) is not False or getattr(self, '_home_proxy', False) is True
              or self.capture_status()['proxy'] in ('other', 'flclash')):
            self._offer_capture_center('请在接管中心核对 FlClash 的 TUN 和系统代理。'
                                       '若「交给本软件」可用，可切换系统代理并保留恢复记录。也可继续使用本机端口。')
            return
        else:
            before = self._current_tun()
            if before is None or self._home_failed_runtime:
                self.display('正在核对 TUN 状态，请稍后重试。','#deab22')
                self.refresh_runtime(manual=True)
                return
            hint = ('高级模式下将同时开启 TUN 和系统代理，可能影响分流。' if self.advanced_capture else
                    '将先关闭本软件的 TUN，切换期间可能短暂中断或直连。') if before else ''
            if messagebox.askyesno('启用系统代理',hint+
                    f'将当前 Windows 账户的系统代理设为 127.0.0.1:{core.port}。'
                    '断开或退出时自动还原。已有代理或 PAC 时不会覆盖。继续吗？',parent=self.root,default='no'):
                self._work('take','正在切换系统代理',lambda:core.capture.proxy(expected_tun=before))

    def _toggle(self, system=True, *, alternate='', individual=False):
        decision = self._action_state("connect", target="stop" if self.backend.core else "start",
                                      blocked=self.local_task or (self.config_read_failed and not self.backend.core),
                                      reason="请先完成当前任务或恢复配置。", recovery="settings")
        if not decision.enabled:
            self.display('请先完成当前任务或在设置中恢复配置。','#deab22')
            self._local_view('请先完成当前任务或在设置中恢复配置。')
            return
        if self.backend.core:
            if self.app_routes.writing or self.runtime_busy:
                self._local_view('正在保存分流或网络设置，请稍后断开。')
                return
            self.invalidate()
            self._reset_recovery()
            self._work('stop','正在断开',self.backend.disconnect)
        elif system and self._capture_blocked():
            return
        elif self.backend.sources.active and self._commit_before_leaving():
            intent = self._new_action("start")
            if system and not messagebox.askyesno('连接并启用系统代理',
                    '连接后将当前 Windows 账户的系统代理设为本机代理端口，断开或退出时还原。'
                    '如果已有系统代理或 PAC，将仅启动本机端口。确认连接吗？',
                    parent=self.root,default='no'):
                if getattr(self, '_resume_proxy', False):
                    note = '已取消连接，未恢复系统代理，也未开启 TUN。应用可能直连。'
                    self._local_view(note)
                    self.display(note,'#deab22')
                return
            if not self._action_current(intent) or self.backend.core or self.local_task:
                self._local_view('确认期间订阅或连接已变化，请重新选择。')
                return
            options=self.s
            requested_port_only = not system and not getattr(self, '_resume_tun', False)
            def start():
                if individual:
                    settings,data=self.backend.connect(options, individual=True)
                elif alternate:
                    settings,data=self.backend.connect(options, alternate=alternate)
                else:
                    settings,data=self.backend.connect(options)
                core=self.backend.core
                note=(f'本次用 {alternate} 检查启动连通性。原测速设置未修改，请复查服务。' if alternate else '')
                core.proxy_requested = system
                core.capture.port_only_selected = False
                core.proxy_failure = None
                if system:
                    try:
                        core.capture.proxy(expected_tun=False)
                    except Exception as error:
                        core.proxy_failure = _capture_failure('take', error)
                        note = ' '.join(filter(None, (note, core.proxy_failure.note)))
                core.proxy_note = core.proxy_failure.note if core.proxy_failure else ''
                core.capture_snapshot = _inspect_connection(self.backend)
                snapshot = core.capture_snapshot
                if (requested_port_only and snapshot.session == id(core) and snapshot.owned
                        and snapshot.tun is False and not snapshot.lease and snapshot.port == core.port):
                    core.capture.port_only_selected = True
                core.external_tun = core.capture_snapshot.external.tun
                return settings,data,note
            self._work('start','正在逐个复测已选节点' if individual else '正在连接并检测可用节点',start)

    def _handle_event(self, event):
        if event[0]=='local_diagnostic_checked':
            return self._confirm_local_repair(*event[1:])
        if event[0]=='local_diagnostic_applied':
            return self._finish_local_repair(*event[1:])
        if event[0]!='independent':
            return super()._handle_event(event)
        _,kind,result,error=event
        op = getattr(event, 'job', None)
        if op is not None:
            if (op is not getattr(self, '_local_action', None) or op.mode != self._ui_mode()
                    or op.revision != self._local_revision
                    or kind not in (op.launch_kind, 'metadata' if op.launch_kind == 'refresh' else op.launch_kind)):
                return
            if (getattr(self, 'generation', 0) != self._local_generation
                    and kind not in ('start', 'stop', 'release', 'keep', 'handoff', 'archive')):
                # A completed ownership transfer still needs reconciliation even
                # when a concurrent policy change retired the probe generation.
                result, error = None, '会话已变化，请重新核对本机状态。'
        if kind == 'capture_check':
            if isinstance(result, tuple) and len(result) == 3:
                ticket, epoch, result = result
                if ticket is not getattr(self, '_capture_flight', None):
                    return
                if epoch != self._capture_readout.auth_epoch:
                    result, error = None, '核对期间环境已变化，已忽略过期结果。'
            self._capture_flight = None
            if hasattr(self, '_capture_readout'):
                self._capture_readout = replace(self._capture_readout, pending_refresh=False)
        if op is not None:
            self._local_action = None
        if kind=='start':
            # The request belongs to this start only, including failed saves or cancelled starts.
            offer_tun = getattr(self,'_resume_tun',False)
            resume_proxy = getattr(self,'_resume_proxy',False)
            self._resume_proxy=self._resume_tun=False
        destination = None
        if kind == 'start':
            destination = self._after_start_page
            self._after_start_page = None
        was_recovery_auto=self._recovery_auto
        self._recovery_auto=False
        self.local_task=self.local_kind=''
        changed = getattr(self, 'changing_live', False)
        if changed or kind == 'start':
            self.backend.selection_cancel = None
        if changed or kind in ('start','mix','preselect','select','delete','refresh','add','cached','fill_sources','metadata','resident'):
            self.backend.selection_valid = None
        if kind == 'start':
            gate = getattr(self.backend, 'start_gate', None)
            self.backend.start_gate = None
            if gate and not gate.cancelled:
                for action, batch in gate.measurements:
                    self._health_event(action, batch.state, batch)
            if (gate and gate.cancelled and self.backend.core is None
                    and getattr(result, 'code', None) == 'cancelled'):
                self._end_feedback(op)
                self._offline_controls()
                self._local_view(str(error))
                self.display(str(error), 'gray')
                return
        if changed:
            self.changing_live = self.runtime_busy = False
            self.runtime_next_due = self.next_node_sync = 0
            self.invalidate()
        if self.import_job is not None:
            self.root.after_cancel(self.import_job)
            self.import_job=None
        err_text=str(error) if error else ''
        if kind in ('select','switch') and getattr(result, 'code', '') == 'manual_switch':
            self._end_feedback(op)
            self._offer_manual_switch(result.proposal)
            return
        if isinstance(result, _CaptureFailure):
            self._health_event(kind, result.state)
            if result.recovery:
                self._health_event('rollback', result.recovery)
            result = None
        elif err_text:
            self._health_event(kind, getattr(result, 'health_state', 'error'))
        elif kind == 'stop':
            self._health_event(kind, 'lost' if self.connection_loss else 'unknown' if result else 'ok')
        elif kind in ('take','release','port','select','mix','rules','add','refresh','cached'):
            self._health_event(kind, 'lease_changed' if kind == 'release' and result else 'ok')
        if kind == 'elevate':
            return self._elevation_ready(result, err_text)
        if kind in ('local_preview','review_update'):
            self._local_view(err_text)
            if err_text and self.show_import:
                self._import_message(err_text,'danger')
            elif err_text:
                self.usage_label.configure(text='预检未完成，已保留现有订阅。'+err_text)
            elif kind == 'local_preview':
                self._review_update(*result)
            elif not err_text:
                self._confirm_local_update(*result)
            return
        if kind in ('take','release','port'):
            self.runtime_next_due=0
            self.proxy_bar.refresh(True)
        if kind in ('capture_check','handoff','keep','archive'):
            snapshot, note = (result, '') if kind == 'capture_check' else (result or (None, ''))
            core = self.backend.core
            if snapshot and (snapshot.session != (id(core) if core else 0)
                             or getattr(snapshot, 'auth_epoch', 0) != getattr(self.backend, '_capture_auth_epoch', 0)):
                snapshot = None
                if not isinstance(note, _CaptureFailure):
                    note = _CaptureFailure('capture_changed', '连接已变化，请重新核对。')
            if isinstance(note, _CaptureFailure):
                self._health_event(kind, note.state)
                if note.recovery:
                    self._health_event('rollback', note.recovery)
                err_text, note = note.note, ''
            elif kind == 'capture_check' and snapshot:
                # Record a failed explicit check, never every background redraw.
                if snapshot.external.tun is None:
                    self._health_event(kind, snapshot.external.check_state or 'external_unknown')
                elif snapshot.proxy == 'unknown':
                    self._health_event(kind, 'proxy_unknown')
                elif core and (not snapshot.owned or snapshot.tun is None):
                    self._health_event(kind, 'tun_unknown' if snapshot.owned else 'local_owner')
                elif snapshot.external.ports != snapshot.external.verified:
                    self._health_event(kind, 'external_owner')
            elif kind != 'capture_check' and not err_text:
                self._health_event(kind, 'ok')
            previous = getattr(self, '_capture_state', None)
            incomplete = (kind == 'capture_check' and snapshot and
                          (snapshot.external.tun is None or snapshot.proxy == 'unknown'
                           or (core and (not snapshot.owned or snapshot.tun is None))))
            if incomplete and previous:
                unknown = tuple(name for name, unread in (
                    ('FlClash TUN', snapshot.external.tun is None),
                    ('手动代理', snapshot.proxy == 'unknown'), ('PAC', snapshot.pac is None),
                    ('端口归属', core and not snapshot.owned), ('TUN', core and snapshot.tun is None)) if unread)
                if self._capture_readout.usable or self._capture_readout.changed_fields != unknown:
                    self._invalidate_capture(*unknown)
                self._capture_unknown = unknown
                self._handoff_pending = bool(snapshot.pending or getattr(self, '_handoff_pending', False))
                self._schedule_capture_check()
                snapshot = None
                err_text = err_text or '本次核对未完成，已保留上次结果。请重新核对。'
            elif snapshot:
                self._capture_state = snapshot
                self._capture_unknown = ()
                self._handoff_pending = bool(snapshot.record or getattr(snapshot, 'review', ''))
                self._capture_attempts = 0
            else:
                if not hasattr(self, '_capture_readout') or self._capture_readout.usable:
                    self._invalidate_capture('核对结果')
                self._schedule_capture_check()
            self._local_receipt(op, kind, error=bool(err_text or not snapshot or incomplete))
            if core and snapshot:
                core.external_tun = self._external_tun = snapshot.external.tun
            self._local_view(err_text or note)
            if err_text or note:
                self.status.set(err_text or note)
            self.proxy_bar.refresh(True)
            if core:
                self.refresh_runtime(manual=True)
            return
        if kind in ('stop','take','release','port') or (kind == 'start' and err_text):
            self._invalidate_capture('连接或接管状态')
        if kind == 'recovery_sync':
            pending = bool(err_text or not result or result.get('pending'))
            self._local_receipt(op, kind, error=bool(err_text), partial=pending)
            self._local_view('恢复副本仍待核对。' if pending else '恢复副本已同步。')
            return
        if err_text and kind=='stop' and self.backend.core is None:
            # A cleanup error can occur after the backend has already detached.
            # Do not keep the old controller active in the dashboard.
            result='连接已断开，清理未完成。'+err_text
            err_text=''
        if err_text:
            self._local_receipt(op, kind, error=True)
        elif kind not in ('start', 'stop', 'switch', 'mix', 'resident', 'select', 'rules',
                          'refresh', 'metadata'):
            self._end_feedback(op)
        if kind == 'preflight':
            self._local_view()
            self.offline_check.finish(result or (), err_text)
            return
        if kind == 'fill_sources':
            self._reset_subscriptions(new_session=False)
            if not self.backend.core:
                self._offline_controls()
            self._close_cache()
            note = err_text or result
            self._local_view(note)
            self.select_page(self.inventory.index)
            self.inventory.refresh(reset=True, message=note)
            self.status.set(note)
            return
        if err_text:
            if kind in ('resident','mix','select','switch') and self.active_page == 6:
                self.status.set(err_text)
            if kind in ('index','mix','preselect') and hasattr(self, 'inventory'):
                self.inventory.refresh(message=err_text)
            if kind == 'start' and self.backend.core is None:
                self._offline_controls()
                if getattr(result, 'code', '') in ('no_connection', 'standby') and hasattr(self, 'rescue'):
                    self.rescue.start_failed(result)
                    if self.rescue.advice:
                        self.record('启动检查', err_text)
                        self._local_view('')
                        self.display('独立代理未启动。详细结果见「运行日志」。', '#db4444')
                        return
                self.display(err_text, '#db4444')
            if kind == 'stop' and self.backend.core is not None:
                self._set_rail_state('断开未完成', 'warn')
                self.countdown.set('请重试断开')
            if kind=='stop' and self.connection_loss:
                gen=self._recovery_key()
                if self._recovery_generation!=gen:
                    self._recovery_generation=gen
                    self._recovery_retries=0
                    self._recovery_exhausted=False
                    self.recovery_terminal=''
                if was_recovery_auto:
                    self._recovery_retries+=1
                delays=(15,30,60)
                if self._recovery_retries>=len(delays):
                    self._recovery_exhausted=True
                    self.next_check=float('inf')
                    self.recovery_terminal='自动还原未完成，原设置备份仍保留，请点击「重试断开」。'
                    err_text=self.connection_loss+' '+self.recovery_terminal+' '+err_text
                else:
                    self.next_check=time.monotonic()+delays[self._recovery_retries]
                    err_text=self.connection_loss+' 尚未确认系统代理已还原。'+err_text
                self.status.set(err_text)
            if changed:
                if kind == 'rules':
                    self.route_error = err_text
                    self.update_domain_status()
                self.display(err_text, '#db4444')
                if kind not in _CAPTURE_DEFAULTS:
                    self.record('在线更新',err_text)
            if kind in ('add','cached','cache_list'):
                self._import_message('导入失败 · '+err_text,'danger')
                self._local_view()
            else:
                self._local_view(err_text)
                if kind == 'stop':
                    self.display(err_text, '#deab22')
                elif self.active_page != 6 and kind != 'start':
                    self.display(err_text, '#db4444')
                if kind=='refresh':
                    self.usage_label.configure(text=self.usage_label.cget('text')+'\n更新失败，已保留现有订阅。'+err_text)
            return
        resident_edit = kind == 'mix' and isinstance(result, (_SourceReceipt, _AppliedCatalog)) and bool(result.title)
        if kind in ('select','delete','start','stop','switch','mix') and not resident_edit:
            if kind in ('select','delete','switch'):
                self._source_target_id = None
            self.review_id = None
            self.show_import = False
            self._close_more()
        if kind=='stop':
            self.route_error = ''
        elif kind=='catalog' or (kind in ('add','cached','delete') and not self.backend.core):
            self._offline_controls()
        if kind=='cache_list':
            self._show_cache(result)
            return
        if kind in ('add','cached'):
            self._close_cache()
            self._import_message(f"已导入 {result['count']} 个节点。可在上方选择连接方式。",'success')
        elif kind in ('select','delete','refresh') and not self.cache_options:
            self._import_message('')
        text={'take':'系统代理已启用。断开或退出时自动还原。','release':'系统代理已还原。',
              'select':'已切换订阅，点击连接即可使用。','delete':'已从本机删除订阅。',
              'stop':'已断开，专用端口已释放。','add':'校验通过，点击连接即可使用。',
              'cached':'已导入本机副本，点击连接即可使用。','refresh':'已更新订阅。'}.get(kind,'')
        if kind in ('stop','release','catalog','port') and result:
            text=result
        if kind in ('stop','release','port') and getattr(self, '_handoff_pending', False):
            text+=' 交接记录已保留。需要恢复原网络时，请到「接管中心」点「还给 FlClash」。'
        if kind in ('add','cached'):
            self.review_id = result['id']
            self._source_target_id = self.review_id
            self.show_import = False
            if result['id'] != self.backend.sources.active['id']:
                text = '已添加订阅，原选择未变。到「全部节点」可一起勾选使用。'
        if kind in ('catalog','add','cached','delete','refresh','metadata','select','mix'):
            self._reset_subscriptions(new_session=not self.backend.core and kind!='metadata')
        if changed:
            if kind in ('take','release','port'):
                self.proxy_bar.refresh(True)
                self.runtime_next_due = 0
            elif kind == 'metadata':
                text = '订阅已核对 · 节点内容未变化，已保留当前选点和测速。'
            elif kind == 'rules':
                self.route_error = ''
                text = '分流已生效 · 已核对规则和通道，原连接保留。'
                self.update_domain_status()
            else:
                previous_retry = self.monitor_retry_at
                self._reset_connection(same_controller=True)
                self.app_routes.reload(reset=True)
                receipt = result if isinstance(result, _AppliedCatalog) else _AppliedCatalog(result)
                if receipt.snapshot:
                    self.apply_node_snapshot(receipt.snapshot)
                self.monitor_retry_at = max(previous_retry,self.monitor_retry_at)
                self.next_node_sync = self.runtime_next_due = 0
                text = receipt.message(kind)
            self.display(text, '#deab22' if kind == 'release' and result else '#219b67')
            if kind not in _CAPTURE_DEFAULTS:
                event_name = {'switch': '切换订阅', 'mix': '应用勾选', 'rules': '应用分流',
                              'refresh': '更新订阅', 'metadata': '核对订阅'}.get(kind, '在线更新')
                self.record(event_name, text, normal=True)
            self.refresh_runtime()
        if kind=='start':
            self._close_cache()
            self._import_message('')
            settings,data,warning=result
            self._external_tun=getattr(self.backend.core,'external_tun',False)
            snapshot = getattr(self.backend.core, 'capture_snapshot', None)
            if isinstance(snapshot, takeover.CaptureState):
                self._capture_state = snapshot
                self._handoff_pending = snapshot.pending
                if (self.active_page == 6 and not self._capture_open and
                        (snapshot.record or snapshot.external.tun is not False or snapshot.pac is not False
                         or snapshot.proxy not in ('off','ours'))):
                    self._capture_open = True
                    self.center_btn.set_text('收起接管中心')
                    self.capture_box.pack(fill='x', pady=(6, 0), after=self.local_info)
            self.bind_source='本机独立内核'
            self._loading_form=True
            try:
                self.fields['api'].set(settings.api)
                self.fields['secret'].set(settings.secret)
            finally:
                self._loading_form=False
            if not self.save(api=settings.api,secret=settings.secret,group=settings.group):
                self._local_receipt(op, kind, error=True)
                self._work('stop','正在还原',self.backend.disconnect)
                return
            destination = self.active_page if destination is None else destination
            self.accept(('bind_result',self.generation,data))
            for action, state in _start_events(self.backend.core):
                self._health_event(action, state)
            self._startup_regions=StartupRegions(self.s,time.monotonic(),require_profile=True)
            self.probe_btn.configure(state='normal')
            self._set_rail_state('本机已连接', 'success')
            self.countdown.set('正在同步各组状态')
            self._set_quick(text='一键自查',state='normal')
            self._subscription_due=0.
            self.next_check=0
            self._port_misses = 0
            self._reset_recovery()
            if destination != self.active_page:
                self.select_page(destination)
            else:
                self._show_page_header()
                if destination == 5:
                    self._refresh_home()
            owned = takeover.display_ownership(self.backend.lease, self.backend.core.port)
            base=warning or ('已接入系统代理，可在「策略组」检查分流。' if owned else
                             '本机端口已就绪，系统代理待核对。' if self.backend.lease.path.exists() else
                             '本机端口已就绪，可在「策略组」选点。')
            selection_note=getattr(self.backend.core,'selection_note','')
            text=(selection_note+'。'+base) if selection_note else base
            if self._external_tun is not False:
                hint = windows_tun.CONFLICT if self._external_tun else windows_tun.UNKNOWN
                if hint not in text:
                    text = hint + ' ' + text
            if offer_tun:
                core=self.backend.core
                self.root.after(500,lambda:self._offer_tun(core,require_proxy=resume_proxy))
        if kind=='stop':
            lost_core = bool(self.connection_loss)
            if self.connection_loss:
                text=self.connection_loss+' '+(result or '已断开，请重新连接。')
                self.connection_loss=''
            self._reset_recovery()
            self._port_misses = 0
            self.s=detached(self.s)
            self._loading_form=True
            try:
                self.fields['api'].set(self.s.api)
                self.fields['secret'].set('')
            finally:
                self._loading_form=False
            self._reset_connection()
            self._offline_controls()
            self.next_run=float('inf')
            self._show_page_header()
            self.display(text, '#deab22' if result else 'gray')
            if lost_core and hasattr(self, 'rescue') and not self.closing:
                self.rescue.close()
                self.rescue.present(self.rescue.offline(), automatic=True)
        if kind=='add' and result.get('batch_note'):
            text=result['batch_note']
            self._import_message(text,'warn' if '失败' in text else 'success')
        if kind == 'preselect':
            text = f"已为「{result['group']}」预选「{result['label']}」，连接时优先使用。"
        if kind == 'mix' and not changed:
            text = f'已保存勾选 · {_selected_source_label(self.backend.sources)}，连接后生效。'
        if isinstance(result, _SourceReceipt):
            text = result.title + ('。新选择在连接后生效。' if kind in ('select','mix') else '。')
        if hasattr(self, 'inventory') and (kind in ('index','mix') or self.active_page==self.inventory.index):
            self.inventory.refresh(reset=kind in ('index','mix','select','switch'),message=text)
        if not err_text and kind in ('start', 'stop', 'switch', 'mix', 'resident', 'select', 'rules', 'refresh', 'metadata'):
            pending = (bool(self.backend.sources.backup_warning)
                       or kind == 'start' and (not data or self.backend.core is None)
                       or kind == 'stop' and bool(self.backend.core or result)
                       or isinstance(result, _AppliedCatalog) and not result.snapshot)
            self._local_receipt(op, kind, partial=pending)
        if self.backend.sources.backup_warning:
            text = '\n'.join(filter(None,(text,self.backend.sources.backup_warning)))
        # Normal start/stop already has one global receipt. Preserve a recovery
        # or backup warning on the connection page even if it is not visible.
        routine = (kind == 'start' or (kind == 'stop' and not lost_core)) and not self.backend.sources.backup_warning
        self._local_view('' if routine else text)
        if text and self.active_page == 6 and (resident_edit or kind in
                ('resident','mix','select','switch','refresh','add','cached','start','stop','delete')):
            if self.backend.sources.backup_warning or kind in ('start','stop','mix'):
                self.status.set(text)
            elif self.backend.sources.active:
                self.status.set(('当前连接' if self._live() else '当前勾选') +
                                ' · ' + _selected_source_label(self.backend.sources))
            else:
                self.status.set('请添加订阅。')
        if kind in ('start','stop','take','release') and self.active_page == 5:
            self.home.canvas.yview_moveto(0)
        # The footer survives navigation. A saved selection must supersede
        # the previous source count even when the list has its own receipt.
        if (text and self.active_page != 6 and
                not (kind == 'preselect' and self.active_page == self.inventory.index
                     and not self.backend.sources.backup_warning)):
            self.status.set(text)
        if hasattr(self,'proxy_bar'):
            self.proxy_bar.refresh(True)
        if kind in ('add','cached','delete','select','start','stop','switch'):
            self.local_area.canvas.yview_moveto(0)
        if kind == 'port' and getattr(self, '_handoff_pending', False) and self._capture_open:
            self._inspect_capture()
        if kind in ('add','cached'):
            for entry in (self.name_entry,self.link_entry):
                entry.delete(0,'end')

    def _offline_controls(self):
        self.hero_node_var.set('本机代理未连接')
        recovering = self.backend.sources.recovery_required
        self._set_rail_state('订阅待恢复' if recovering else '未连接', 'warn' if recovering else 'muted')
        self.countdown.set('已暂停读写' if recovering else '可离线预选节点' if self.backend.sources.active else '请先添加订阅')
        self.hero_delay_var.set('—')
        self.summary.set('请先在「连接与订阅」启动本机代理。')
        self.probe_btn.configure(state='disabled')
        self._set_quick(text='重新读取配置' if self.config_read_failed else
                        '本地自查' if self.backend.sources.active else '连接与订阅',state='normal')

    def _live(self):
        core=self.backend.core
        return (not self.local_task and not self.connection_loss and not self._port_misses
                and core is not None and core.alive()
                and not core.live.failed
                and (self.s.api,self.s.secret)==(core.settings.api,core.settings.secret))

    def _schedule_background(self):
        # An import may be slow. Observe the published core, never race its teardown.
        if self.local_task and (self.local_kind in ('start', 'stop') or self.connection_loss):
            if self.local_kind == 'start':
                self._start_progress()
            return
        now=time.monotonic()
        core=self.backend.core
        if core and (now >= self.next_check or (self._port_misses and not core.alive())):
            self.next_check=now+3
            if self.connection_loss:
                if self._recovery_exhausted:
                    self.next_check=float('inf')
                    return
                first = getattr(self, '_loss_waiting', False)
                self._loss_waiting = False
                self._work('stop', '正在还原代理' if first else '正在重试还原代理',
                           self.backend.disconnect, auto_recovery=not first)
                return
            owned = core.owned(distinguish_failure=True)
            if owned is None:
                delays = (3, 6, 15)
                self._port_misses += 1
                if self._port_misses == 1:
                    self.invalidate()
                    self.app_routes.watch.clear()
                    self._set_rail_state('核对端口中', 'warn')
                    self.display('正在复核端口归属，保留连接并暂停操作。', '#deab22')
                if self._port_misses <= len(delays):
                    self.next_check = now + delays[self._port_misses - 1]
                else:
                    self.next_check = float('inf')
                    self.display('无法确认端口归属，已暂停操作。请在设置中点「刷新状态」或手动断开。', '#deab22')
                return
            if self._port_misses and owned:
                self._set_rail_state('本机已连接', 'success')
                self.display('本机端口已重新核对。', '#219b67')
            self._port_misses = 0
            if not owned:
                self.connection_loss=('本机代理内核已停止。' if not core.alive()
                                      else '本机端口已不属于当前内核。')
                self.invalidate()
                self._offline_controls()
                if self.active_page in (0,3,4):
                    self.select_page(5)
                if self.local_task:
                    self._loss_waiting = True
                    self.next_check = 0
                    self.status.set(self.connection_loss+' 当前任务结束后将核对系统代理。')
                    return
                self._work('stop','正在还原代理',self.backend.disconnect)
                self.status.set(self.connection_loss+' 正在核对系统代理。')
                return
            if not getattr(self, '_visual_hidden', False) and self.active_page==6 and not self.local_task:
                self._local_view()
        if self._live():
            super()._schedule_background()
            if (self.data and now >= self.next_snapshot and not self.connection_stale
                    and not self.busy and not self.config_read_failed):
                self.next_snapshot=now+5
                try:
                    recorded = self.backend.remember_snapshot(self.data)
                except (OSError, Problem):
                    self.next_snapshot=now+60
                    self.display('未能记录当前选点。请检查存储空间和目录权限，连接保持不变。','#deab22')
                else:
                    if recorded and self.backend.sources.backup_warning:
                        self.display(self.backend.sources.backup_warning,'#deab22')

    def _refresh_home(self):
        super()._refresh_home()
        if self.ready and self.active_page == 5:
            from landing import snapshot
            revision = self._session_revision()
            self.home.surface.set_session_revision(revision)
            self.home.surface.set_launch(snapshot(self), revision=revision)

    def _home_action(self, key, slot):
        if not self.independent or getattr(self, 'closing', False):
            return
        model = getattr(getattr(self, 'home', None), 'surface', None)
        model = getattr(model, 'model', None)
        if (model is not None and not model.independent) or (
                key in ('desk-connect', 'desk-port', 'desk-stop')
                and hasattr(self, '_ui_stamp')
                and self.home.surface._session_revision != self._session_revision()):
            self._refresh_home()
            return
        if not key.startswith('desk-'):
            return super()._home_action(key, slot)
        if key in ('desk-import/link', 'desk-import/file', 'desk-import/cache'):
            self._home_import(key.split('/', 1)[1])
        elif key.startswith('desk-region/'):
            places = getattr(self.home.surface, 'region_links', {}).get(key)
            if places:
                self.inventory.show_regions(places)
        elif key == 'desk-nodes':
            self.inventory.clear_filters()
            self.select_page(self.inventory.index)
        elif key == 'desk-sources':
            self.select_page(6)
        elif key == 'desk-groups':
            self.select_page(0)
        elif key == 'desk-design':
            self.select_page(2, settings_section='appearance')
        elif not self.local_task:
            if key in ('desk-connect','desk-port') and not self.backend.core:
                if self.backend.sources.active:
                    self._toggle(system=key == 'desk-connect')
                else:
                    self.select_page(6)
            elif key == 'desk-stop' and self.backend.core:
                self._toggle()
        self._refresh_home()

    def _home_import(self, method):
        # Route to the original page and preserve its draft, cache and file chooser.
        # An obsolete action must never import from an intervening session.
        def eligible():
            return (not self.backend.sources.items and self._can_import()
                    and not self.backend.core and not self.closing)
        if (self.active_page != 5 or not eligible() or
                self.home.surface._session_revision != self._session_revision()):
            return
        self.select_page(6)
        if self.active_page != 6 or not eligible():
            return
        if method == 'cache':
            if self.cache_options:
                self.cache_choice.focus_set()
            else:
                self._toggle_cache()
        else:
            if self.cache_options:
                self._toggle_cache()
            self.link_entry.focus_set()
            if method == 'file':
                self._import_file()

    def _show_page_header(self):
        if self.backend.core is None and not self.config_read_failed:
            self.hero_card.pack_forget()
        else:
            super()._show_page_header()

    def _panel(self, idx):
        # Route focus, scroll cancellation and the handoff through the actual
        # visible widget, including a disconnected editor or local check.
        name = {0: "group_plan", 3: "offline_check"}.get(idx)
        if name and (page := getattr(self, name, None)) is not None and page.winfo_manager():
            return page
        return super()._panel(idx)

    def _discard_panel(self, idx, panel):
        # A core state change can replace a panel without selecting a new
        # page. Retire its input just as we would for an explicit page turn.
        if panel.winfo_manager():
            self._page_motion.before_hide(panel)
            self._page_motion.stop_scroll(panel)
            self._focus_before_hide(self.nav_items[idx], panel)
            self._page_deck.hide(panel, discard=True)

    def _present_check(self, *, run=False):
        page = self.offline_check
        if self.backend.core is None:
            self._discard_panel(3, self.pages[3])
            if not page.winfo_manager():
                self._page_deck.show(page, retain=True, unmap_on_hide=True)
            if run:
                page.run()
            else:
                page.show_idle()
        elif page.winfo_manager():
            self._discard_panel(3, page)
            self._mount_panel(3)

    def _present_groups(self):
        if self.backend.core is None:
            self._discard_panel(0, self._policy_layer)
            self.pages[0].pack_forget()
            self.hero_card.pack_forget()
            if not self.backend.sources.active or self.backend.sources.recovery_required:
                self.select_page(6)
                return
            self.group_plan.present()
            if not self.group_plan.winfo_manager():
                self._page_deck.show(self.group_plan, retain=True, unmap_on_hide=True)
        elif self.group_plan.winfo_manager():
            self._discard_panel(0, self.group_plan)
            self._mount_panel(0)
            self._show_page_header()
            self._queue_controls_size()

    def _select_page(self,idx,*,settings_section=None):
        if idx != 6:
            self._dismiss_switch()
        reason=None
        if self.ready and getattr(self, 'local_kind', '') == 'start':
            # A worker can publish the core before the UI has read its selectors.
            # Honor only the last destination explicitly requested before binding.
            pending = {0:'策略组', 3:'自查与修复', 4:'测速趋势'}
            self._after_start_page = idx if idx in pending else None
            if idx in pending:
                self.display('正在连接，完成后打开「'+pending[idx]+'」。', 'gray')
                return
        if self.ready and getattr(self, 'local_kind', '') == 'stop' and idx in (0, 3, 4):
            self.display('正在断开，请稍后再切换页面。', 'gray')
            return
        if (self.ready and self.backend.sources.recovery_required
                and idx in (0,3,4,getattr(getattr(self,'inventory',None),'index',-1))):
            reason='请先核对本机订阅文件。恢复后可继续使用原有订阅。'
            idx=6
        can_plan = (self.ready and self.backend.core is None and not self.backend.sources.recovery_required
                    and (idx == 3 or (idx == 0 and self.backend.sources.active)))
        if self.ready and idx in (0,3,4) and not can_plan and not self._live():
            target={0:'策略组',3:'自查与修复',4:'测速趋势',5:'首页'}[idx]
            if self.local_task:
                reason=f'{self.local_task}，完成后即可继续。'
            elif self.connection_loss:
                reason=self.connection_loss+' 请先重试断开。'
            elif self.backend.core:
                reason='本机连接已中断，正在检查代理状态。'
            else:
                need='请先连接' if self.backend.sources.active else '请先导入订阅并连接'
                reason=f'查看「{target}」前，{need}。'
            idx=6
        # Only the resolved destination can start the shared navigation animation.
        super()._select_page(idx, settings_section=settings_section)
        if idx == 0 and self.ready:
            self._present_groups()
        elif idx == 3 and self.ready:
            self._present_check(run=True)
        if idx==6 and self.ready:
            self._local_view(reason)
            if reason:
                self.local_area.canvas.yview_moveto(0)

    def refresh_runtime(self,manual=False):
        if manual and self._port_misses:
            return self.refresh()
        if self._live():
            return super().refresh_runtime(manual=manual)

    def _refresh_shortcut(self, event=None):
        if self.backend.core is None:
            self.select_page(3)
        else:
            self.launch_multi(allow_switch=False)
        return 'break'

    def refresh(self):
        if self._port_misses and not self.local_task:
            self._port_misses = 1
            self.next_check = 0
            return
        if self._live():
            return super().refresh()
        self.select_page(6)

    def launch(self,mode,*args,**kwargs):
        if mode=='auto_bind':
            self.select_page(6)
        elif self._live():
            return super().launch(mode,*args,**kwargs)

    def launch_multi(self,*args,**kwargs):
        if self._live():
            return super().launch_multi(*args,**kwargs)

    def _local_check_available(self):
        return (self.ready and self.backend.core is None and not self.config_read_failed
                and not self.backend.sources.recovery_required
                and self.active_page in (0,1,2,3,5,6,getattr(getattr(self,'inventory',None),'index',-1)))

    def _sync_recovery_button(self):
        if self._local_check_available() and hasattr(self, 'recovery_button'):
            label = ('策略组' if self.active_page == 3 and self.backend.sources.active else
                     '添加订阅' if self.active_page == 3 else '本地自查')
            if self.recovery_button.label.cget('text') != label:
                self.recovery_button.set_text(label)
        else:
            super()._sync_recovery_button()

    def recover(self, scope=None):
        if scope is None and self._local_check_available():
            if self.active_page == 3:
                self.select_page(0 if self.backend.sources.active else 6)
            else:
                self.select_page(3)
            return
        if (self.backend.sources.recovery_required and self.active_page in (5,6)
                and not self.config_read_failed and scope in (None, 'connect')):
            self.select_page(6)
            return self._restore_catalog()
        return super().recover(scope)

    def quick_action(self):
        if self.config_read_failed:
            return self.retry_config_read()
        if self._live():
            return super().quick_action()
        self.select_page(3 if self.backend.sources.active else 6)

    def _diagnostic_options(self,scope=''):
        # Default arguments bound while importing diagnostics still point to
        # the classic controller. Resolve the same view as the live dashboard.
        return dict(super()._diagnostic_options(scope), controller=LocalController)

    def _local_repair_ready(self, core):
        return (core is self.backend.core and self._live() and not self.connection_stale
                and not self._home_failed_runtime and not self._repair_blocked()
                and not self._repair_draft() and not self._has_inventory_draft()
                and not self.app_routes.writing and not self.downloading_update
                and not self.backend.sources.recovery_required
                and not getattr(getattr(self.inventory, 'geo', None), 'stop', None))

    def _prepare_diagnostic_repair(self, plan, report, previous):
        core, settings = self.backend.core, self.s
        if not self._local_repair_ready(core):
            self.diagnostic_repairing = False
            self.display('请确认独立内核已连接，完成当前任务并保存输入后再修复。', '#deab22')
            return
        self.local_task = '正在复核独立内核的规则和节点'
        self.display(self.local_task + '…', 'gray')

        def check():
            candidate = None
            try:
                with self.switch_lock, core.live.lock:
                    self._check_local_evidence(core, settings, report)
                    target = main.with_minimax_rule(settings) if plan.kind == 'minimax' else settings
                    candidate = main.validate_route_domains(main.validated(target))
            except Exception:
                # A controller/validation error can include private config values.
                pass
            self.events.put(('local_diagnostic_checked', core, plan, report, previous, candidate))

        if not main.start_worker(check, name='independent-repair-check'):
            self.events.put(('local_diagnostic_checked', core, plan, report, previous, None))

    def _check_local_evidence(self, core, settings, report, revision=None):
        def current():
            return (self.backend.core is core and core.api.owner is core and core.owned()
                    and not core.live.failed and not self.closing and not self.connection_loss
                    and not self._port_misses and self.s == settings
                    and (self.diagnostic_report is report if revision is None else self.evidence_revision == revision))
        if not current():
            raise ValueError
        main.require_current_evidence(core.api, settings, report.evidence)
        if not current():
            raise ValueError

    def _cancel_local_repair(self, message):
        self._repair_comparison = None
        self.diagnostic_repairing = self.diagnostic_waiting = False
        self._invalidate_evidence(message)
        self.display(message, '#deab22')

    def _confirm_local_repair(self, core, plan, report, previous, candidate):
        self.local_task = ''
        if (candidate is None or not self._local_repair_ready(core) or self._repair_state() != previous
                or self.diagnostic_report is not report or not self._shareable_diagnostics()):
            self._cancel_local_repair('无法确认独立内核与自查时一致，未修改分流。请重新自查。')
            return
        if not self._confirm_diagnostic_repair(plan, report, previous):
            return
        if not self._local_repair_ready(core):
            self._cancel_local_repair('确认期间连接或任务发生变化，未执行修复。请重新自查。')
            return
        # Use the private core's verified, rollback-capable hot update. Do not
        # enter the classic override queue or relax the manual writer's guards.
        self.invalidate()
        self.runtime_revision += 1
        self.runtime_busy = self.changing_live = True
        self.local_task = '正在修复独立分流'
        self._invalidate_evidence('正在修复独立分流，完成后自动复查。')
        revision = self.evidence_revision
        self._set_quick(text='修复并复查…', state='disabled')
        self._set_diagnostic_selection_enabled(False)
        self.display(self.local_task + '…', 'gray')
        settings, token = self.s, self.cancel

        def apply():
            error = '规则、节点或连接已变化，未执行修复。请重新自查。'
            try:
                with self.switch_lock, core.live.lock:
                    self._check_local_evidence(core, settings, report, revision)
                    if not token.is_set():
                        error = '独立内核未确认修改，请核对当前连接并重新自查。'
                        if plan.kind == 'rule_mode':
                            core.api.set_mode('rule')
                        else:
                            core.live.change(candidate)
                        error = ''
            except Exception:
                if getattr(core.live, 'failed', False):
                    error = '无法确认原分流已恢复，已暂停自动操作。请断开并重新连接独立内核。'
            self.events.put(('local_diagnostic_applied', core, settings, candidate, report, token, revision, error))

        if not main.start_worker(apply, name='independent-repair-apply'):
            self.events.put(('local_diagnostic_applied', core, settings, candidate, report, token,
                             revision, main.WORKER_UNAVAILABLE))

    def _finish_local_repair(self, core, settings, candidate, report, token, revision, error):
        self.local_task = ''
        self.runtime_busy = self.changing_live = False
        self.runtime_next_due = self.next_node_sync = 0
        self._set_quick(text='一键自查', state='normal')
        self._set_diagnostic_selection_enabled(True)
        if not error and (token.is_set() or self.s != settings or not self._local_repair_ready(core)
                          or self.evidence_revision != revision or not self._repair_comparison):
            error = '修复期间连接或设置已变化，未覆盖当前配置。请重新自查。'
        if error:
            self._cancel_local_repair(error)
            return
        comparison = self._repair_comparison
        if comparison.kind == 'minimax':
            # Already applied and verified. Desktop.save would schedule a second write.
            if not super().save(domestic_domains=candidate.domestic_domains,
                                applied_domestic_domains=candidate.domestic_domains,
                                domestic_rules_verified=True):
                self._cancel_local_repair('独立内核已应用直连规则，但未能保存。请核对本地清单并重新自查。')
                return
            self._loading_domains = True
            try:
                self.domestic_domains_var.set(', '.join(self.s.domestic_domains))
            finally:
                self._loading_domains = False
            self._refresh_domestic_probe_vars()
        if comparison.kind == 'override':
            self._last_override_evidence = report.evidence
        self.route_error = ''
        self.update_domain_status()
        self.start_diagnostics(after_repair=True)

    def _request_runtime_change(self, kind, target):
        enabling = (kind=='tun' and target is True) or (kind=='protection' and
                    getattr(getattr(target,'target',None),'enabled',False) and not self._current_tun())
        if getattr(self,'local_task',''):
            self.display('请先等待本机连接操作完成。','#deab22')
            return
        if enabling and self._capture_blocked() is True:
            return
        if enabling and not self._live():
            self.display('本机连接已变化，请重新检测后再开启 TUN。','#deab22')
            return
        if not enabling:
            return super()._request_runtime_change(kind,target)
        admin = windows_tun.elevated()
        handoff = None
        external = getattr(self, '_external_tun', False)
        if external is not False:
            state = getattr(self, '_capture_state', None)
            if (kind != 'tun' or external is not True or not state or state.external.tun is not True
                    or state.admin != admin or not (admin or state.external.service_owned)
                    or not self.capture_status()['can_handoff']):
                reason = ('FlClash 正在接管 TUN。' if external else windows_tun.UNKNOWN)
                self._offer_capture_center(reason + '若「交给本软件」可用，可点它切换到系统代理。'
                                           '如需独立 TUN，也可先在 FlClash 关闭 TUN 和系统代理，'
                                           '重新核对后再点「TUN 接管」。')
                return
            handoff = state
        if admin:
            if handoff:
                return self._capture_action('handoff', tun=True)
            return super()._request_runtime_change(kind,target)
        if (getattr(self, 'override_cancel', None) is not None
                or getattr(getattr(self, 'file_source', None), 'busy', False)
                or getattr(getattr(self, 'proxy_bar', None), 'busy', False)):
            self.display('分流、订阅或系统代理仍在处理中，请完成后再申请 TUN 权限。','#deab22')
            return
        if (not self._live() or self.closing or self._restore_blocked() or self.downloading_update
                or self.updating or self.diagnostic_waiting or self.app_routes.writing
                or self._has_inventory_draft() or self._has_domain_draft()
                or getattr(getattr(self.inventory,'geo',None),'stop',None)):
            self.display('请先完成当前操作并保存勾选，再申请 TUN 权限。','#deab22')
            return
        if self.config_read_failed or not self._commit_before_leaving():
            self.display('请先确认设置已经保存。','#deab22')
            return
        core=self.backend.core
        if handoff:
            decision = messagebox.askyesnocancel('FlClash 正在接管 TUN',
                handoff.summary + '\n\n选择「是」申请 Windows 管理员权限（UAC）并重启本软件。'
                '本机端口会短暂中断，应用可能直连。重启后再确认是否暂停 FlClash 的接管并开启独立 TUN。'
                '取消授权不会更改 FlClash。'
                '\n\n选择「否」打开接管中心，可点「交给本软件」改用系统代理，无需提权。'
                '\n选择「取消」保持当前连接。', parent=self.root, default='cancel')
            if decision is False:
                if not self.closing:
                    self.open_capture_center()
                return
        else:
            decision = messagebox.askyesno('独立 TUN 需要管理员权限',
                'Windows 需要管理员权限才能创建虚拟网卡。将申请本次授权并重新启动节点监控，'
                '现有连接会短暂中断。取消授权会保留当前连接。\n\n'
                '重启后先确认连接。原来由本程序接管的系统代理会先请求恢复，再单独确认开启 TUN。'
                '确认连接前应用可能直连。严格路由需另行确认。继续吗？',
                parent=self.root,default='no')
        if decision is not True:
            self.display('已取消，连接保持不变。','gray')
            return
        if (self.backend.core is not core or not self._live() or self._restore_blocked() or self.closing
                or (handoff and (self._capture_state is not handoff or not self.capture_status()['can_handoff']))):
            self.display('连接已变化，请刷新后重试。','#deab22')
            return
        def authorize():
            try:
                system = (core.capture.before_elevation(handoff=handoff) if handoff else
                          core.capture.before_elevation())
                approval = windows_tun.request_restart(system)
            except Problem:
                raise
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise CaptureProblem(failure_state(exc, 'uac_unknown'),
                                     '授权或连接核对未完成，未主动断开原连接。') from None
            return core, approval
        self._work('elevate','正在核对 TUN 权限，请留意 Windows 授权提示',authorize)

    def _elevation_ready(self, result, error):
        core, approval = result if result else (None,None)
        accepted = False
        try:
            if error or self.backend.core is not core or not self._live() or self._restore_blocked() or self.closing:
                if not error:
                    self._health_event('elevate', 'capture_changed')
                note = error or '连接已变化，未进行权限交接。请重新检测。'
            else:
                self._local_view('授权已确认，正在核对是否可安全退出。')
                self.exit_app()
                accepted = self.closing is True
                if accepted:
                    return
                self._health_event('elevate', 'uac_unknown')
                note = '未能退出当前实例，已取消权限交接。请先完成当前操作并核对代理后再试。'
            if not self.closing:
                self._local_view(note)
                self.display(note,'#deab22')
        finally:
            if approval is not None:
                approval.finish(accepted)

    def resume_tun(self,system):
        self.select_page(6)
        if self._capture_blocked():
            return
        if not self.backend.sources.active or self.config_read_failed or not windows_tun.elevated():
            self.display('请核对订阅和管理员权限，再连接本机代理。','#deab22')
            return
        self._start_for_tun(bool(system))

    def _start_for_tun(self, system):
        # A late UAC callback must never turn an ordinary connection into a disconnect.
        if self.closing or self.backend.core is not None or self.local_task:
            self.display('连接已变化，请在接管中心核对后手动开启 TUN。','#deab22')
            return
        self._resume_tun=True
        self._resume_proxy=system
        try:
            # Reconnect the original transport first. Keep it through delayed reads,
            # failed preflight and cancellation of the separate TUN confirmation.
            self._toggle(system=system)
        finally:
            if self.local_kind!='start' or not self.local_task:
                self._resume_proxy=self._resume_tun=False

    def _offer_tun(self,core,attempt=0,*,require_proxy=False):
        if self.closing or self.backend.core is not core or self._capture_blocked():
            return
        try:
            owner_changed = require_proxy and not self.backend.lease.owns(core.port)
        except (OSError, ValueError, Problem):
            owner_changed = True
        if self.local_task or owner_changed:
            note = (getattr(core, 'proxy_note', '') if owner_changed else '') or '接管状态已变化。'
            note += ' 未继续开启 TUN，请在接管中心核对当前系统代理。'
            self._local_view(note)
            self.display(note,'#deab22')
            return
        if (not self._live() or self._home_failed_runtime or self.connection_stale
                or not self.runtime or self._current_tun() is None or self.runtime_busy):
            if attempt<35:
                self.root.after(400, lambda:self._offer_tun(core,attempt+1,require_proxy=require_proxy))
            else:
                self.display('请在「设置 → 连接」核对当前 TUN 状态后再开启。','#deab22')
            return
        if self._current_tun() is False:
            self._request_runtime_change('tun',True)

    def start_diagnostics(self,*args,**kwargs):
        if self._live():
            return super().start_diagnostics(*args,**kwargs)
        self.select_page(3)

    def bind_flclash(self,diagnose=False):
        self.select_page(6)

    def configure_override(self,*args,**kwargs):
        if kwargs.get('repair_evidence') is not None:
            self.display('请从当前独立内核的自查结果发起修复。', '#deab22')
            return
        if kwargs.get('apps') is not None:
            self.app_routes.summary.configure(text='应用规则未就绪，本次未写入。请重新连接并刷新应用分流。')
            return
        if not self.backend.core:
            self.select_page(6)
            self._local_view('下次连接时将自动应用已保存的分流。')
            return
        if self._has_domain_draft():
            self.save_route_domains()
            return
        self._apply_live_rules()

    def _apply_live_rules(self):
        core, settings = self.backend.core, self.s
        if (not core or not self._live() or self._restore_blocked() or self.diagnostic_waiting
                or self.downloading_update or self.app_routes.writing):
            self.route_error = '分流已保存，尚未应用。请在当前操作完成后点「立即应用分流」。'
            self.update_domain_status()
            self.display(self.route_error, '#deab22')
            return
        self.route_error = '正在核对并应用分流…'
        self.update_domain_status()
        self._work('rules','正在应用分流',lambda:core.live.change(settings))

    def save(self, *, confirmed_pin=None, **updates):
        routing = ('route_bindings','codex_domains','domestic_domains','claude_domains','muse_domains')
        if self.changing_live and any(k in updates and updates[k]!=getattr(self.s,k)
                                      for k in (*routing,'group_policies')):
            self.display('正在核验新线路，完成后再修改分流或选点设置。','#deab22')
            return False
        previous = self.s
        if 'route_bindings' in updates:
            from .pair_policy import verify_routes
            try:
                verify_routes(previous, replace(previous, route_bindings=updates['route_bindings'],
                                                 group_policies=updates.get('group_policies', previous.group_policies)))
            except ValueError as exc:
                self.display(str(exc), '#deab22')
                return False
        if 'group_policies' in updates:
            try:
                updates['group_policies'] = tag_changes(previous, updates['group_policies'], self.backend.sources)
            except ValueError as exc:
                self.display(str(exc), '#deab22')
                return False
        ok = super().save(confirmed_pin=confirmed_pin, **updates)
        core = getattr(getattr(self, 'backend', None), 'core', None)
        if ok and core:
            core.selection_settings = self.s
        if (ok and self.ready and core and
                any(getattr(previous,k)!=getattr(self.s,k) for k in routing)):
            self._apply_live_rules()
        return ok

    def update_domain_status(self):
        super().update_domain_status()
        if self.route_error and hasattr(self,'domain_status_var') and not self._has_domain_draft():
            self.domain_status_var.set(self.route_error)

    def _restore_blocked(self):
        return bool(self.local_task) or super()._restore_blocked()

    def restore_config(self,*,automatic=False):
        if self.local_task:
            self.display('连接操作仍在执行，请稍后恢复。','#deab22')
            return
        return super().restore_config(automatic=automatic)

    def _activate_preferences(self,settings,*,reread=False):
        core = self.backend.core
        active = replace(settings,api=core.settings.api,secret=core.settings.secret) if core else detached(settings)
        ok = super()._activate_preferences(active,reread=reread)
        if ok and core:
            core.selection_settings = self.s
            self._apply_live_rules()
        return ok

    def exit_app(self, *, change_mode=False, installer_deadline=None):
        if self.local_task or getattr(self,'runtime_busy',False):
            self.display('请等待本机订阅或连接操作结束后退出。','#deab22')
            return
        if getattr(self, '_handoff_pending', False) or takeover.handoff_pending(self.backend):
            self._handoff_pending = True
            if not messagebox.askyesno('仍有 FlClash 交接记录',
                    '退出会解除本软件的接管，不会自动恢复 FlClash，部分应用可能直连。\n\n'
                    '选「否」打开「连接与订阅 → 接管中心」。若本软件的 TUN 已开启，'
                    '请先点「仅本机端口」，再点「还给 FlClash」。\n'
                    '选「是」保留加密记录并退出。要恢复时，请保持原 FlClash 内核运行，'
                    '用相同的账户和权限重新进入独立模式。\n\n仍要退出吗？',
                    parent=self.root, default='no'):
                self.root.deiconify()
                self.open_capture_center()
                return False
            if self.local_task or self.runtime_busy or self.closing:
                return False
        return super().exit_app(change_mode=change_mode, installer_deadline=installer_deadline)


def run(folder,*,tun_resume=None):
    main.CONFIG_DIR=folder
    main.CONFIG=folder/'monitor.json'
    backend = None
    def cleanup():
        nonlocal backend
        if backend is not None:
            current, backend = backend, None
            try:
                current.disconnect()
            finally:
                if flclash_setup.local_backend is current:
                    flclash_setup.local_backend = None

    def create(root):
        nonlocal backend
        backend=Backend(folder)
        root._monitor_cleanup = cleanup
        flclash_setup.local_backend=backend
        app=Desktop(root,backend)
        if tun_resume in ('port','system'):
            root.after(500,lambda:app.resume_tun(tun_resume=='system'))
        return app
    try:
        with local_controller_scope():
            return main.run_single(factory=create,event_name=r"Local\RouteWatchDesktop.4.5ED8409")
    finally:
        cleanup()
