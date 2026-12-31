"""Local, read-only preflight with links back to the relevant controls."""
from collections import Counter
from datetime import datetime
from functools import partial
import time

from monitor import route_cooldown_remaining
from source_priority import stamp as order_stamp
from ui_kit import FONT_BOLD, FONT_HERO, FONT_SM, ScrollArea
from .policy_scope import GROUPS, preselection_policy
from .preflight import Issue, check

SECTIONS = {
    'sources': ('订阅与文件', '管理订阅'),
    'inventory': ('节点与来源', '查看节点'),
    'groups': ('候选地区', '调整地区'),
    'routes': ('通道与锁定', '检查分流'),
    'backup': ('设置文件', '恢复设置'),
}


def stamp(app):
    store = app.backend.sources
    now = time.time()
    cooling = tuple(slot for slot in app.s.known_bindings if route_cooldown_remaining(app.s, slot, now))
    return (id(store), store.revision, app.backend._selection_epoch, app.inventory.dirty,
            app.config_read_failed, app.s.paused, cooling,
            tuple((preselection_policy(app.s, g), order_stamp(app.s.group_policies.get(g, {}))) for g in GROUPS))


def describe(issues):
    counts = Counter(i.level for i in issues)
    return '   ·   '.join(f'{counts[k]} 项{label}' for k, label in (
        ('error','异常'), ('warning','需留意'), ('info','提示')) if counts[k]) or '本地配置未发现异常'


def local_notes(dirty, unreadable):
    if unreadable:
        yield Issue('settings.unreadable', 'error', 'backup', '未读入设置，已暂停修改。请重新读取或恢复备份。')
    if dirty:
        yield Issue('selection.draft', 'info', 'inventory', '勾选尚未应用，本次只检查已保存的节点。')


class OfflineCheck(ScrollArea):
    def __init__(self, app):
        super().__init__(getattr(app, "_page_body", app.page_host), bg_key='bg')
        app._themed_widgets.append(self)
        self.app = app
        self.token = None
        self.issues = ()
        self.sections = {}
        top = app._new_card(self.inner)
        top.pack(fill='x', padx=(0,7), pady=(0,10))
        app._label(top.body, '本地自查', FONT_HERO)
        self.summary = app._label(top.body, '', FONT_BOLD)
        self.meta = app._label(top.body, '', FONT_SM, muted=True)
        app._label(top.body, '只检查本地文件、节点和分流设置。连接后可检测实际线路。', FONT_SM, muted=True)
        self.repeat, self.open = app._row(top.body,
            ('重新检查', self.run, 'primary'), ('连接与订阅', lambda: app.select_page(6), 'tonal'))
        for key, (title, label) in SECTIONS.items():
            card = app._new_card(self.inner)
            app._label(card.body, title, FONT_BOLD)
            note = app._label(card.body, '', FONT_SM, muted=True)
            button, = app._row(card.body, (label, partial(self.follow, key), 'tonal'))
            self.sections[key] = card, note, button

    def run(self):
        app = self.app
        if app.backend.core is not None or app.active_page != 3:
            return
        if app.local_task or app.downloading_update:
            self.show_idle()
            return
        self.token = stamp(app)
        saved = app.s
        extra = tuple(local_notes(app.inventory.dirty, app.config_read_failed))
        self.canvas.yview_moveto(0)
        app._work('preflight', '正在检查本地订阅', lambda: extra + check(app.backend, saved))

    def show_idle(self, error=''):
        app = self.app
        self.issues = ()
        self.summary.configure(text=error or app.local_task or (
            '更新下载中，请稍后重查。' if app.downloading_update else '设置或选择已改变，请重新检查。'))
        self.meta.configure(text='')
        self.repeat.configure(state='disabled' if app.local_task else 'normal')
        self.repeat.set_text('检查中…' if app.local_kind == 'preflight' else '重新检查')
        for card, _, _ in self.sections.values():
            card.pack_forget()

    def finish(self, issues, error):
        app = self.app
        if error or self.token != stamp(app) or app.backend.core is not None:
            self.show_idle(error)
            return
        self.issues = issues
        self.repeat.configure(state='normal')
        self.repeat.set_text('重新检查')
        self.summary.configure(text=describe(issues))
        store = app.backend.sources
        from .source_groups import SourceGroups, cached, source_count
        groups = (cached(store) or SourceGroups()).with_manual(store.items)
        selected = {groups.owner(key) for key in store.selected}
        count = source_count([p for p in groups.items(store.items) if p['id'] in selected])
        self.meta.configure(text=f'{datetime.now():%H:%M:%S}  ·  已选 {count}')
        names = {s['id']: s['name'] for s in store.items}
        for key, (card, note, button) in self.sections.items():
            lines = []
            for issue in issues:
                if issue.page != key:
                    continue
                who = issue.group or names.get(issue.source_id, '')
                lines.append((who + '  ·  ' if who else '') + issue.detail)
            if lines:
                note.configure(text='\n\n'.join(lines))
                card.pack(fill='x', padx=(0,7), pady=(0,10))
            else:
                card.pack_forget()

    def follow(self, key):
        app = self.app
        if app.local_task or app.backend.core is not None or self.token != stamp(app):
            self.show_idle()
            return
        item = next((i for i in self.issues if i.page == key), None)
        if item is None:
            return
        if key == 'inventory':
            if item.group and not app.inventory.dirty:
                app.inventory.pick_offline(item.group)
            else:
                app.select_page(app.inventory.index)
        elif key == 'groups':
            app.select_page(0)
            app.group_plan.open_group(item.group)
        elif key == 'sources':
            if item.source_id is not None:
                app.review_id = item.source_id
            app.select_page(6)
        else:
            app.select_page(2, settings_section=key)
