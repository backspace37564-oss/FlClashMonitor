"""Offline service preferences. Opening a row never changes a live selector."""
from dataclasses import dataclass
from functools import partial
import tkinter as tk

from exit_regions import selection
from monitor import ROUTE_ORDER, group_policy, region, region_candidates, _pool_areas
from overview_state import NAMES
from source_priority import resolve
from ui_kit import (FONT_BOLD, FONT_SM, FONT_HERO, PaintSurface, PillButton,
                    ScrollArea, FilterChip, stroke_icon, service_icon_ink)
from .policy_scope import GROUPS, STAMP, fingerprint, preselection_policy, selection_paused, staged_groups
from .poolset import outline, source_label, source_captions
from .preflight import needs_preselection
from .sources import Problem


def available(settings):
    """Map services to selectors. Several services can intentionally share one."""
    return tuple(dict.fromkeys(settings.route_bindings.get(k) for k in ROUTE_ORDER
                               if k != 'domestic' and settings.route_bindings.get(k) in GROUPS))


def identities(source):
    if not source.selected or source.recovery_required:
        return {}
    try:
        return outline(source.items, source.selected, source.mix.get('excluded', {}))[1]
    except Problem:
        # A legacy catalog can be indexed on the inventory page.
        return {}


def preferred(settings, source, group, origins, *, area_map=None):
    """An offline preference is neither a live connection nor a successful probe."""
    policy = group_policy(settings, group)
    pin = policy.get('pinned_node')
    name = pin or source.picks.get(group, '')
    pair = origins.get(name)
    if not pair:
        return ''
    if pin and STAMP in policy and policy[STAMP] != fingerprint(name, pair):
        return ''
    areas = _pool_areas(policy)
    if not pin and areas:
        if area_map is None:
            area_map = selection(source, origins)
        if region(name, area_map) not in areas:
            return ''
    return name


def uses(settings, source, origins):
    """Return service badges by original source and node, never by display name."""
    result = {}
    for slot in ROUTE_ORDER:
        group = settings.route_bindings.get(slot)
        if slot == 'domestic' or group not in GROUPS:
            continue
        name = preferred(settings, source, group, origins)
        if name in origins:
            item = origins[name]
            result[item] = (*result.get(item, ()), slot)
    return result


def region_change(settings, group, key, offered, *, original=()):
    """Only the opening selection can authorize undo for a missing region."""
    if group not in available(settings) or not offered:
        raise ValueError('地区列表已变化，请重新展开。')
    policy = group_policy(settings, group)
    before = _pool_areas(policy)
    if policy['mode'] == '稳住 IP':
        if key is None:
            raise ValueError('稳住 IP 仅可选一个地区。')
        if key not in offered:
            raise ValueError('请改选有节点的地区。')
        names = [key]
        if list(before) != names:
            policy.pop('previous_multi_regions', None)
    elif key is None:
        names = list(dict.fromkeys((*before, *offered)))
    elif key in before:
        names = [area for area in before if area != key]
        if not names:
            raise ValueError('请至少保留一个地区。更换时可先添加新地区。')
        if key in offered and not any(area in offered for area in names):
            raise ValueError('请先选中另一个有节点的地区。')
    elif key in offered:
        names = [*before, key]
    elif key in original:
        names = list(before)
        following = set(original[original.index(key) + 1:])
        pos = next((i for i, area in enumerate(names) if area in following), len(names))
        names.insert(pos, key)
    else:
        raise ValueError('地区列表已变化，请重新展开。')
    policy.pop('awaiting_initial_regions', None)
    policy['regions'] = names
    updates = dict(group_policies={**settings.group_policies, group:policy},
                   group_regions={**settings.group_regions, group:names})
    if group == settings.group:
        updates['regions'] = tuple(names)
    return updates


@dataclass(frozen=True)
class PlanRow:
    slot: str
    group: str
    title: str
    note: str
    action: str


def rows(settings, source):
    origins = identities(source)
    groups = staged_groups(source)
    area_map = selection(source, origins, groups=groups)
    titles = source_captions(source.items)
    labels = {item['id']:titles[source_label(item)] for item in source.items}
    bindings = settings.route_bindings
    for slot in ROUTE_ORDER:
        group = bindings.get(slot, '')
        if slot == 'domestic' or group == 'DIRECT':
            yield PlanRow(slot, '', '直连', '不经过代理节点', '')
            continue
        if group not in GROUPS:
            yield PlanRow(slot, '', '请核对分流设置', '此组未绑定本机通道', '')
            continue
        policy = group_policy(settings, group)
        areas = _pool_areas(policy)
        selected = preferred(settings, source, group, origins, area_map=area_map)
        pin = bool(policy.get('pinned_node'))
        peers = [NAMES[k] for k in ROUTE_ORDER if k != slot and bindings.get(k) == group]
        if selected:
            key, title = origins[selected]
            # Keep the saved identity for locating it even when it ranks behind measured exits.
            priority = '已锁定' if pin else '优先使用'
            if (not pin and areas and area_map
                    and selected not in region_candidates(origins, areas, area_map, best_only=True)
                    and not selection_paused(settings, group, groups)):
                priority = '实测优先，按名称候补'
            note = priority + '  ·  ' + labels[key]
        elif pin:
            title, note = '锁定节点待核对', '请检查订阅和节点来源'
        elif not origins:
            title, note = '待读取节点', '打开全部节点以更新目录'
        else:
            title = '连接时自动选点'
            explicit = preselection_policy(settings, group)[-1]
            note = '、'.join(areas) if areas else '未选地区 · 请检查' if explicit else '不限地区'
            if explicit and not areas:
                title = '先选择候选地区'
            elif needs_preselection(settings, group, source.picks.get(group), origins, area_map, groups=groups):
                title = '请先预选节点'
                note = ('来源归属已变化' if resolve(policy, True, groups.owners).blocked else
                        '自动切换已暂停' if settings.paused else '通道冷却中') + ' · ' + note
            elif settings.paused:
                title = '首次连接时选择'
                note = '自动切换已暂停 · ' + note
            if areas and not any(region(name,area_map) in areas for name in origins):
                title, note = '没有符合地区的节点', '、'.join(areas) + '  ·  请调整地区或勾选节点'
        paired = bool(policy.get('ssh_pair'))
        if paired:
            note = '同机备用 · 连接时核验' + (' · ' + labels[key] if selected else '')
            if not selected:
                title = '请核对主备线路'
        if peers:
            note = '与' + '、'.join(peers) + '共用  ·  ' + note
        yield PlanRow(slot, group, title, note, '查看' if pin or paired else '更换' if selected else '预选')


class RouteLabel(PaintSurface):
    """Compact single-row labels, with a stacked fallback at small widths and high DPI."""
    def __init__(self, master):
        super().__init__(master, 57)
        self.row = None

    def present(self, row):
        if row != self.row:
            self.row = row
            self._schedule_paint()

    def paint(self, width, height):
        row, p, s = self.row, self._palette, self.scale
        if not row or width < 10:
            return
        old = self.find_all()
        small = width/s < 313
        icon = 18*s
        stroke_icon(self, row.slot, 2*s, (height-icon)/2, icon, service_icon_ink(row.slot, p))
        name = NAMES[row.slot]
        col = (30 if small else 146)*s
        self.label(30*s, height/2 if not small else 17*s, name, 110*s, FONT_BOLD, p['text'])
        if small:
            start = min((36*s + self.measure(name, FONT_BOLD)), width)
            self.label(start, 17*s, row.title, width-start-2*s, FONT_SM, p['text'])
        else:
            self.label(col, 17*s, row.title, width-col-4*s, FONT_BOLD, p['text'])
        self.label(col, 40*s, row.note, width-col-4*s, FONT_SM, p['muted'])
        if old:
            self.delete(*old)


class GroupPlan(ScrollArea):
    def __init__(self, app):
        super().__init__(app.page_host, bg_key='bg')
        app._themed_widgets.append(self)
        self.app = app
        self.rows = []
        self.editing = ''
        self.chips, self.missing = {}, {}
        self.columns = {}
        self.edit_stamp = None
        self.original = ()
        card = app._new_card(self.inner)
        card.pack(fill='x',padx=(0,7),pady=(0,10))
        app._label(card.body, '策略组', FONT_HERO)
        self.note = app._label(card.body, '', FONT_SM, muted=True)
        for slot in ROUTE_ORDER:
            line = tk.Frame(card.body, bd=0)
            app._card_frames.append(line)
            line.pack(fill='x', pady=2)
            label = RouteLabel(line)
            button = PillButton(line, text='预选', command=partial(self.pick, slot),
                                variant='tonal', padx=13, pady=5)
            areas = PillButton(line, text='地区', command=partial(self.toggle, slot),
                               variant='ghost', padx=8, pady=5)
            app._themed_widgets.extend((label, button, areas))
            label.pack(side='left', expand=True, fill='x')
            self.rows.append((label, button, areas))
        self.editor = tk.Frame(card.body, bd=0)
        app._card_frames.append(self.editor)
        self.missing_note = app._label(self.editor, '', FONT_SM, muted=True)
        self.missing_box = tk.Frame(self.editor, bd=0)
        app._card_frames.append(self.missing_box)
        self.missing_box.bind('<Configure>', self.wrap)
        self.explain = app._label(self.editor, '', FONT_SM, muted=True)
        self.grid_box = tk.Frame(self.editor, bd=0)
        app._card_frames.append(self.grid_box)
        self.grid_box.pack(fill='x', pady=(3,2))
        self.grid_box.bind('<Configure>', self.wrap)
        self.every = PillButton(self.editor, text='选中全部地区', command=lambda:self.change(None),
                                variant='tonal', padx=11, pady=4)
        self.unpin = PillButton(self.editor, text='解除锁定', command=self.unlock,
                                variant='tonal', padx=11, pady=4)
        app._themed_widgets.extend((self.every, self.unpin))
        self.actions = app._row(card.body,
            ('连接并启用系统代理',app._toggle,'primary'),
            ('仅开本机端口',lambda:app._toggle(system=False),'tonal'),
            ('管理订阅',lambda:app.select_page(6),'tonal'))

    def open_group(self, group):
        if group not in available(self.app.s):
            return
        self.editing = next(k for k in ROUTE_ORDER if self.app.s.route_bindings.get(k) == group)
        self.present()
        self.after_idle(self.reveal_editor)

    def reveal_editor(self):
        if not self.editing or not self.winfo_ismapped():
            return
        pos = self.editor.winfo_rooty() - self.canvas.winfo_rooty()
        if pos < 0 or pos + self.editor.winfo_height() > self.canvas.winfo_height():
            offset = self.canvas.canvasy(0) + pos - 80
            self.canvas.yview_moveto(max(0, offset) / max(1, self.inner.winfo_height()))

    def toggle(self, slot):
        if self.app.local_task or self.app.backend.core:
            return
        if self.editing == slot:
            self.editing = ''
            self.present()
        else:
            self.open_group(self.app.s.route_bindings.get(slot))

    def wrap(self, event=None):
        for box, chips in ((self.missing_box, self.missing), (self.grid_box, self.chips)):
            width = box.winfo_width()
            if width < 10 or not chips:
                continue
            # FilterChip measures both label states before Tk settles its geometry.
            cell = max(max(c._widths) for c in chips.values()) + 26  # padding and grid gap
            columns = max(1, width // cell)
            if self.columns.get(box) == columns:
                continue
            self.columns[box] = columns
            for i, chip in enumerate(chips.values()):
                chip.grid(row=i//columns, column=i%columns, sticky='w', padx=(0,6), pady=(0,5))

    def reveal_chip(self, event):
        chip = event.widget
        y = chip.winfo_rooty() - self.canvas.winfo_rooty()
        bottom = y + chip.winfo_height() - self.canvas.winfo_height()
        if y < 0 or bottom > 0:
            offset = self.canvas.canvasy(0) + (y - 5 if y < 0 else bottom + 5)
            self.canvas.yview_moveto(max(0, offset) / max(1, self.inner.winfo_height()))

    def sync_chips(self, box, chips, names, selected, enabled):
        if tuple(chips) != names:
            for chip in chips.values():
                chip.destroy()
            chips.clear()
            self.columns.pop(box, None)
            for name in names:
                chip = chips[name] = FilterChip(box, name, command=self.change)
                chip.apply_theme(self.app.palette)
                chip.set_animation_enabled(getattr(self.app, 'animations_enabled', False))
                chip.bind('<FocusIn>', self.reveal_chip, add='+')
        for name, chip in chips.items():
            chip.set_enabled(enabled)
            chip.set_selected(name in selected)

    def stamp(self, group):
        app = self.app
        store = app.backend.sources
        return (self.editing, store, store.revision, store.selected, store.recovery_required,
                group_policy(app.s, group)['mode'], preselection_policy(app.s, group))

    def context(self):
        app = self.app
        group = app.s.route_bindings.get(self.editing)
        if (not self.editing or app.active_page != 0 or app.backend.core is not None or
                app.local_task or app.config_read_failed or group not in available(app.s)):
            return None
        return group

    def unlock(self):
        group = self._checked_group()
        if group and group_policy(self.app.s, group)['pinned_node']:
            self.app.toggle_route_node_lock(self.editing)
            self.present()

    def _checked_group(self):
        app = self.app
        group = self.context()
        if not group:
            return
        if app.inventory.dirty:
            self.explain.configure(text='有待应用的节点勾选，请先到「全部节点」应用或撤销。')
            return
        if self.edit_stamp != self.stamp(group):
            self.present()
            app.status.set('订阅或策略已变化，请核对后重选。')
            return
        return group

    def change(self, key):
        app = self.app
        group = self._checked_group()
        if not group:
            return
        try:
            edits = region_change(app.s, group, key, self.chips, original=self.original)
        except ValueError as exc:
            self.explain.configure(text=str(exc))
            app.status.set(str(exc))
            return
        if not app.save(**edits):
            self.explain.configure(text='地区未保存，已保留原选择。')
            return
        self.edit_stamp = self.stamp(group)
        self.present()
        app.status.set(NAMES[self.editing] + ' · 地区已保存，下次连接时生效。')

    def refresh_editor(self, state):
        app = self.app
        group = app.s.route_bindings.get(self.editing)
        if not self.editing or group not in available(app.s):
            self.editor.pack_forget()
            self.editing = ''
            self.edit_stamp, self.original = None, ()
            return
        label, _, _ = self.rows[ROUTE_ORDER.index(self.editing)]
        if not self.editor.winfo_manager() or not self.edit_stamp or self.edit_stamp[0] != self.editing:
            self.editor.pack(after=label.master, fill='x', padx=(26,0), pady=(0,10))
        policy = group_policy(app.s, group)
        single = policy['mode'] == '稳住 IP'
        selected = _pool_areas(policy)
        stamp = self.stamp(group)
        if stamp != self.edit_stamp:
            self.edit_stamp, self.original = stamp, selected
            origins = identities(app.backend.sources)
            area_map = selection(app.backend.sources,origins)
            names = tuple(sorted({region(n,area_map) for n in origins}))
        else:
            names = tuple(self.chips)
        offered = set(names)
        missing = tuple(a for a in self.original if a not in offered) if names and not single else ()
        if missing:
            if not self.missing_box.winfo_manager():
                self.missing_note.pack(before=self.explain, fill='x', pady=3)
                self.missing_box.pack(before=self.explain, fill='x', pady=(3,2))
            self.missing_note.configure(text='暂无节点 · 取消勾选即移除，再点可恢复')
        else:
            self.missing_note.pack_forget()
            self.missing_box.pack_forget()
        messages = ['稳住 IP · 仅选一个地区' if single else '可多选 · 点击即保存']
        if not names:
            messages = ['请先到「全部节点」勾选要使用的节点。']
        elif single and selected and selected[0] not in offered:
            messages.append(selected[0] + '暂无节点，请改选')
        elif missing:
            messages = ['有节点的地区 · 可多选，点击即保存']
        if policy['pinned_node']:
            messages.append('已锁定节点，锁定优先于地区')
        if app.inventory.dirty:
            messages = ['请先到「全部节点」应用或撤销勾选。']
        self.explain.configure(text='   ·   '.join(messages))
        enabled = state == 'normal' and not app.inventory.dirty and not app.config_read_failed
        checked = set(selected)
        self.sync_chips(self.missing_box, self.missing, missing, checked, enabled)
        self.sync_chips(self.grid_box, self.chips, names, checked, enabled)
        self.wrap()
        self.every.set_text('全选有节点地区' if missing else '选中全部地区')
        for button, show in ((self.every, not single and bool(names)), (self.unpin, policy['pinned_node'])):
            button.configure(state='normal' if enabled else 'disabled')
            if show and not button.winfo_manager():
                button.pack(side='left', padx=(0,7), pady=2)
            elif not show:
                button.pack_forget()

    def apply_theme(self, palette):
        super().apply_theme(palette)
        for chip in (*self.chips.values(), *self.missing.values()):
            chip.apply_theme(palette)

    def pick(self, slot):
        app = self.app
        group = app.s.route_bindings.get(slot)
        if group not in available(app.s) or app.local_task or app.backend.core:
            return
        app.inventory.pick_offline(group)

    def present(self):
        app = self.app
        state = 'disabled' if app.local_task else 'normal'
        self.note.configure(text=app.local_task or (
            '有待应用的节点勾选。请先到「全部节点」应用或撤销。' if app.inventory.dirty else
            '未连接。按地区选点时实测优先，同等条件下保留可用的预选节点。'))
        for (label, button, areas), row in zip(self.rows, rows(app.s, app.backend.sources)):
            label.present(row)
            if row.action:
                button.set_text(row.action)
                button.configure(state=state)
                if not button.winfo_manager():
                    button.pack(side='right',padx=(4,0))
                areas.set_text('收起' if self.editing == row.slot else '地区')
                areas.configure(state=state)
                if not areas.winfo_manager():
                    areas.pack(side='right',padx=(2,0))
            else:
                button.pack_forget()
                areas.pack_forget()
        self.refresh_editor(state)
        for button in self.actions:
            button.configure(state=state)
