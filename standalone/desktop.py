"""Independent subscription page for the existing monitor, sharing its policy UI."""
from dataclasses import replace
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
from .engine import install_local_controller, LocalController
from . import windows_tun
from .flcache import choices
from .sources import Problem, valid_link


class Desktop(main.App):
    independent = True
    _port_misses = 0

    def __init__(self, root, backend):
        install_local_controller()
        self.backend = backend
        self._requires_tun_admin = not windows_tun.elevated()
        self.local_task = ''
        self.local_kind = ''
        self._after_start_page = None
        self.show_import = False
        self.review_id = self.editing_id = None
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
                                          backend.sources.backup_warning)))
        self.select_page(self._first_page() if backend.sources.active and not warning else 6)
        self._local_view(warning)
        self.status.set(warning or '关闭窗口将收起到托盘。')
        repair = os.environ.pop('ROUTEWATCH_CACHE_REPAIR', '')
        if repair:
            self.select_page(self.inventory.index)
            self.root.after_idle(lambda: self.inventory.repair_sources(repair))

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
        page = tk.Frame(self.page_host,bd=0)
        self._bg_frames.append(page)
        self.pages.append(page)
        self.local_area = area = ScrollArea(page,bg_key='bg')
        self._themed_widgets.append(area)
        area.pack(fill='both',expand=True)
        top,source,add = [self._new_card(area.inner) for _ in range(3)]
        self.source_card, self.add_card = source, add
        for card in (top,source,add):
            card.pack(fill='x',padx=(0,7),pady=(0,12))
        self._label(top.body,'连接与订阅',FONT_SM,muted=True)
        self.local_title=self._label(top.body,'尚未连接',FONT_HERO)
        self.local_info=self._label(top.body,'',FONT,muted=True)
        self.connect_btn,self.proxy_btn,self.routes_btn=self._row(top.body,
             ('连接',self._toggle,'primary'),('启用系统代理',self._proxy,'tonal'),
             ('策略组',lambda:self.select_page(0),'tonal'))
        self.restore_btn,self.empty_btn=self._row(top.body,
            ('恢复订阅目录',self._restore_catalog,'primary'),
            ('另建空目录',lambda:self._restore_catalog(empty=True),'tonal'))
        self.restore_btn.master.pack_forget()
        self.local_feedback=self._label(top.body,'',FONT_SM)
        from subscription_strip import SubscriptionStrip
        header=tk.Frame(source.body,bd=0)
        header.pack(fill='x',pady=(0,9))
        self._card_frames.append(header)
        self.profiles=ttk.Combobox(header,state='readonly',width=19,font=FONT_SM)
        self.profiles.pack(side='right',padx=(7,0))
        area.protect_combobox(self.profiles)
        self.profiles.bind('<<ComboboxSelected>>',self._use)
        self.source_title=self._label(header,'已选订阅',FONT_TITLE)
        self.strip=SubscriptionStrip(source.body,self._review_source)
        self.strip.pack(fill='x',pady=(0,4))
        self._themed_widgets.append(self.strip)
        self.usage_label=self._label(source.body,'',FONT_SM,muted=True)
        (self.use_btn,self.pool_button,self.add_btn,self.refresh_btn,self.more_btn)=self._row(source.body,
            ('使用此订阅',self._use_selected,'primary'), ('组合节点',lambda:self.select_page(self.inventory.index),'tonal'),
            ('添加订阅',self._toggle_import,'tonal'), ('更新订阅',self._update,'tonal'), ('更多',self._more,'tonal'))
        self.more_area=tk.Frame(source.body,bd=0)
        self._card_frames.append(self.more_area)
        self.rename_entry=ttk.Entry(self.more_area,font=FONT)
        self.rename_entry.pack(fill='x',pady=(12,0))
        self.rename_entry.bind('<Return>',lambda _:self._rename())
        self.rename_entry.bind('<Escape>',lambda _:self._close_more())
        self.rename_btn,self.delete_btn=self._row(self.more_area,
            ('保存名称',self._rename,'primary'), ('删除此订阅',self._delete,'tonal'))
        self.rename_note=self._label(self.more_area,'',FONT_SM,muted=True)
        self._label(add.body,'添加订阅',FONT_TITLE)
        self._label(add.body,'可粘贴多条 HTTPS 链接，每行一条，也可多选 Clash 文件。连接中添加不会换线。',FONT_SM,muted=True)
        self.import_fields=fields=tk.Frame(add.body,bd=0)
        self._card_frames.append(fields)
        fields.pack(fill='x',pady=(8,0));fields.columnconfigure(1,weight=1)
        for i,(text,key) in enumerate((('名称（选填）','name_entry'),('订阅链接','link_entry'))):
            label=tk.Label(fields,text=text,font=FONT_SM,anchor='w')
            label.grid(row=i,column=0,sticky='w',padx=(0,9),pady=6)
            self._text_labels.append(label)
            if i:
                self.link_label=label
            entry=ttk.Entry(fields,show='●' if i else '',font=FONT)
            entry.grid(row=i,column=1,sticky='ew',pady=4)
            setattr(self,key,entry)
        self.link_entry.bind('<Return>',lambda _: self._import_link())
        self.cache_area=tk.Frame(add.body,bd=0)
        self._card_frames.append(self.cache_area)
        self._label(self.cache_area,'从 FlClash 复制已有订阅（可选）',FONT_SM)
        self.cache_choice=ttk.Combobox(self.cache_area,state='readonly',font=FONT)
        self.cache_choice.pack(fill='x',pady=4)
        area.protect_combobox(self.cache_choice)
        self.cache_choice.bind('<<ComboboxSelected>>',self._cache_choice_changed)
        self._label(self.cache_area,'只复制所选节点和订阅信息。有 HTTPS 地址时会加密保存，供以后更新。',FONT_SM,muted=True)
        self.import_note=self._label(add.body,'',FONT_SM,muted=True)
        self.import_note.bind('<Configure>',self._wrap_import_message)
        self.link_btn,self.file_btn,self.cache_btn=self._row(
            add.body,('导入链接',self._import_link,'primary'),('选择文件（可多选）',self._import_file,'tonal'),
            ('导入已有副本',self._toggle_cache,'tonal'))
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
        self.feedback_color=color
        self.import_note.configure(text=text,fg=self.palette[color])

    def _import_progress(self, started):
        elapsed=int(time.monotonic()-started)
        self._import_message(f'{self.local_task}…  {elapsed} 秒' if elapsed else self.local_task+'…','text')
        self.import_job=self.root.after(1000,self._import_progress,started)

    def _toggle_import(self):
        if self.local_task:
            return
        self._close_more()
        self.show_import = not self.show_import
        self._local_view()
        self.local_area.canvas.update_idletasks()
        self.local_area.canvas.yview_moveto(1 if self.show_import else 0)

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

    def _review_source(self, token):
        if self.local_task:
            return
        for i, item in enumerate(self.backend.sources.items):
            if item['id'] == token:
                self.profiles.current(i)
                self._use()
                break

    def _review(self):
        source = self.backend.sources
        return next((p for p in source.items if p['id']==self.review_id),source.active)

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
        self._work('cache_list','正在读取本机订阅',lambda:choices(typed))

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
        else:
            self._import_message('导入时使用上方名称，留空则沿用所选副本的名称。')
        self._local_view()

    def _local_view(self, message=None):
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
        owned=not inactive and not interrupted and self.backend.lease.owns(core.port)
        # Keep the first import and its feedback in view, even on a small display.
        recovery = source.recovery_required
        show = (not item or self.show_import) and not recovery
        if recovery:
            self.restore_btn.master.pack(fill='x',pady=(10,0),before=self.local_feedback)
        else:
            self.restore_btn.master.pack_forget()
        if show and not self.add_card.winfo_manager():
            self.add_card.pack(fill='x',padx=(0,7),pady=(0,12))
        if item:
            if not self.source_card.winfo_manager():
                self.source_card.pack(fill='x',padx=(0,7),pady=(0,12),
                                      **({'before':self.add_card} if self.add_card.winfo_manager() else {}))
            if not self.connect_btn.master.winfo_manager():
                self.connect_btn.master.pack(fill='x',pady=(10,0),before=self.local_feedback)
            self.source_title.configure(text='正在查看的订阅' if preview else
                                        '已选订阅' if inactive or interrupted else '正在使用的订阅')
        else:
            self.source_card.pack_forget()
            self.connect_btn.master.pack_forget()
        if not show:
            self.add_card.pack_forget()
        if not self.local_task:
            title='订阅目录需要恢复' if recovery else '未连接' if item else '导入第一份订阅'
            if interrupted:
                title='本机连接已中断'
            elif core:
                title='系统代理已启用' if owned else '本机端口已就绪'
            self.local_title.configure(text=title)
        else:
            self.local_title.configure(text=self.local_task)
        if interrupted:
            detail=('无法确认分流，请点击「重试断开」后重新连接。' if core.live and core.live.failed else
                    '正在核对系统代理。' if self.local_task else (self.recovery_terminal or '稍后会自动重试，也可点击「重试断开」。'))
        elif core:
            detail=f"HTTP / SOCKS5    127.0.0.1:{core.port}   ·   {len(core.nodes)} 个节点"
            if not owned:
                detail+='   ·   仅使用此端口的应用会走代理'
            if len(core.listeners)!=4:
                detail+='\n部分专用端口未启用，请检查其他代理是否正在运行。'
        else:
            detail=('系统代理适用于遵循 Windows 设置的应用。仅开端口时，需在应用中指定代理。'
                    if item else '可粘贴链接、选择文件，或从 FlClash 复制已下载的订阅。导入后再选择是否启用系统代理。')
        if recovery:
            detail='目录丢失或无法读取。已暂停导入和连接，原订阅文件仍在本机。请先尝试恢复。'
        self.local_info.configure(text=detail)
        if message is not None:
            self.local_feedback.configure(text=message)
        self.profiles['values']=[f"{i+1}    {p['name']}"+(('  ·  使用中' if core else '  ·  已选') if p['id'] in source.selected else '')
                                 for i,p in enumerate(source.items)]
        if item:
            self.profiles.current(source.items.index(item))
            line = '点卡片查看订阅。' if len(source.items)>1 else '订阅只保存在本机。'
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
        self.strip.present(source,item and item['id'],not inactive and not interrupted,
                           bool(interrupted or self.local_task))
        if source.mix:
            self.source_title.configure(text=f'已组合 {len(source.selected)} 份订阅' if len(source.selected)>1
                                        else '已自选节点')
            line = '仅使用此订阅会改为选择它的全部节点。已保存的方案仍保留。'
        elif preview and inactive:
            line = '当前已选「'+source.active['name']+'」。点「使用此订阅」后才会切换。'
        elif core and not interrupted:
            line = ('正在使用「'+source.active['name']+'」。确认切换后才会改变线路。' if preview
                     else '切换后只影响新连接。已有连接保留。')
        if self.changing_live:
            line += '\n'+self.local_task+'…'
        self.usage_label.configure(text=line)
        editable = not recovery and not interrupted and not self.local_task
        self.profiles.configure(state='readonly' if item and editable else 'disabled')
        self.connect_btn.configure(text='连接并启用系统代理' if inactive else '重试断开' if interrupted else '断开')
        self.proxy_btn.configure(text='仅开本机端口' if inactive else '还原系统代理' if self.backend.lease.path.exists() else '启用系统代理')
        selected=not self.cache_options or self.cache_choice.current()>=0
        self.cache_choice.configure(state='readonly' if editable else 'disabled')
        self.cache_btn.set_text('返回链接' if self.cache_options else '导入已有副本')
        self.link_btn.set_text('导入中…' if self.local_kind in ('add','cached') else
                               '导入所选副本' if self.cache_options else '导入链接')
        self.refresh_btn.set_text('更新中…' if self.local_kind=='refresh' else '更新订阅')
        self.use_btn.set_text('切换中…' if self.local_kind=='switch' else
                              '单独使用此订阅' if source.mix else '使用此订阅' if preview else '使用中' if core else '已选择')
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
        for btn,usable in ((self.restore_btn,recovery),(self.empty_btn,recovery),
                           (self.connect_btn,item),(self.proxy_btn,item and not interrupted),
                           (self.more_btn,editable and item),(self.rename_btn,editable and item),
                           (self.routes_btn,item and editable),(self.use_btn,editable and preview),
                           (self.refresh_btn,editable and item and item['web']),
                           (self.delete_btn,editable and item and not (item['id'] in source.selected and (core or source.mix))),
                           (self.add_btn,editable and item),(self.link_btn,editable and selected),
                           (self.file_btn,editable and not self.cache_options),(self.cache_btn,editable)):
            btn.configure(state='normal' if usable and not self.local_task else 'disabled')
        for entry in (self.link_entry,self.name_entry):
            entry.configure(state='normal' if editable else 'disabled')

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

    def _work(self,kind,title,action,*,auto_recovery=False):
        scan = getattr(getattr(getattr(self, 'inventory', None), 'geo', None), 'stop', None)
        if isinstance(scan,threading.Event) and kind not in ('preflight','cache_list','index','stop','release'):
            note = '正在识别地区。请等待完成，或先到「全部节点」停止识别。'
            self.display(note,'#deab22')
            return
        if self.config_read_failed and kind in ('select','switch','delete','refresh','mix','start','rules','take','preselect'):
            note = '设置未读入。请先到「设置」重新读取配置，避免覆盖锁定和选点。'
            self._local_view(note)
            self.display(note,'#deab22')
            return
        if self.backend.sources.recovery_required and kind not in ('catalog','stop','release'):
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
        if kind in ('select','delete','switch','refresh','add','cached','preselect') and self.inventory.dirty:
            note = '「全部节点」有未保存的勾选，请先应用或撤销。'
            self.display(note,'#deab22')
            self._local_view(note)
            return
        active_update = (kind=='refresh' and self.backend.core and self._review()['id'] in self.backend.sources.selected)
        changing = bool(active_update or kind in ('switch','rules') or (kind=='mix' and self.backend.core))
        active_blob = self._review()['blob'] if active_update else None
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
        self.local_kind=kind
        self.local_task=title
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
                        result = action()
                        if active_update and result.get('blob') == active_blob:
                            self.events.put(('independent','metadata',None,''))
                            return
                        if kind in ('switch','refresh','mix'):
                            # Commit is complete; a transient read error must not report a rollback.
                            try:
                                result = self.backend.core.api.proxies()
                            except Exception:
                                result = None
                else:
                    result=action()
            except Exception as exc:
                info=str(exc) if isinstance(exc,Problem) else '操作未完成，请核对订阅、可用空间和本机端口。'
                self.events.put(('independent',kind,None,info))
            else:
                self.events.put(('independent',kind,result,''))
        threading.Thread(target=run,name='independent-'+kind,daemon=True).start()

    def _import_link(self):
        if not self._can_import():
            return
        if self.cache_options:
            idx=self.cache_choice.current()
            if not 0<=idx<len(self.cache_options):
                self._import_message('请选择要导入的订阅。','warn')
                return
            choice=self.cache_options[idx]
            name=self.name_entry.get().strip()
            self._work('cached','正在校验本机副本',lambda:self.backend.import_snapshot(choice,name,keep_selection=True))
            return
        url=self.link_entry.get().strip()
        name=self.name_entry.get().strip()
        if not url:
            self._import_message('请粘贴 HTTPS 订阅链接，也可选择本地文件或导入 FlClash 已有副本。','warn')
            self.link_entry.focus_set()
            return
        links = list(dict.fromkeys(url.split()))
        if len(links)>1:
            if not all(valid_link(link) for link in links):
                self._import_message('部分内容不是有效的 HTTPS 链接，请确认每行只有一条订阅地址。','warn')
                return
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
        if p and p['web']:
            settings = self.s
            self._work('refresh','正在更新并核对订阅',lambda:self.backend.add(old=p,settings=settings))

    def _delete(self):
        p = self._review()
        if p and p['id'] in self.backend.sources.selected and (self.backend.core or self.backend.sources.mix):
            self._local_view('请先切换订阅或断开，再删除正在使用的订阅。')
            return
        if p and messagebox.askyesno('删除订阅',f"将从本机删除「{p['name']}」和对应节点。含此订阅的方案将无法完整载入。继续吗？",
                                     parent=self.root,default='no'):
            settings = self.s
            self._work('delete','正在删除',lambda:self.backend.sources.delete(p,settings=settings))

    def _use(self,event=None):
        idx = self.profiles.current()
        source = self.backend.sources
        if not self.local_task and 0 <= idx < len(source.items):
            item = source.items[idx]
            self.review_id = item['id']
            self._local_view('')

    def _use_selected(self):
        item = self._review()
        if not self.backend.core and item and (item != self.backend.sources.active or self.backend.sources.mix):
            settings = self.s
            self._work('select','正在选择订阅',lambda:self.backend.use(item,settings))
        elif self._live() and item and (item != self.backend.sources.active or self.backend.sources.mix):
            settings = self.s
            self._work('switch','正在验证新订阅和各组节点',lambda:self.backend.use(item,settings))

    def _proxy(self):
        core=self.backend.core
        if self.local_task:
            return
        if not core:
            self._toggle(system=False)
            return
        if self.backend.lease.path.exists():
            self._work('release','正在还原系统代理',self.backend.release_proxy)
        elif self._port_misses:
            self.refresh()
            return
        elif not self._live():
            self.display('未确认端口归属，未启用系统代理。', '#deab22')
            return
        elif messagebox.askyesno('启用系统代理',
                f'将当前 Windows 账户的系统代理设为 127.0.0.1:{core.port}。使用系统代理的应用会切换线路。'
                '断开或退出时自动还原。已有代理或 PAC 时不会覆盖。继续吗？',parent=self.root,default='no'):
            self._work('take','正在启用系统代理',self.backend.take_proxy)

    def _toggle(self, system=True):
        if self.local_task or (self.config_read_failed and not self.backend.core):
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
        elif self.backend.sources.active and self._commit_before_leaving():
            if system and not messagebox.askyesno('连接并启用系统代理',
                    '连接后将当前 Windows 账户的系统代理设为本机代理端口，断开或退出时还原。'
                    '如果已有系统代理或 PAC，将仅启动本机端口。确认连接吗？',
                    parent=self.root,default='no'):
                return
            options=self.s
            def start():
                settings,data=self.backend.connect(options)
                core=self.backend.core
                core.external_tun=windows_tun.other_tun()
                note=''
                if system:
                    try:
                        self.backend.take_proxy()
                    except Exception as error:
                        note=str(error) if isinstance(error,Problem) else '系统代理未启用，请核对 Windows 设置。'
                return settings,data,note
            self._work('start','正在连接并检测可用节点',start)

    def _handle_event(self, event):
        if event[0]!='independent':
            return super()._handle_event(event)
        _,kind,result,error=event
        if kind=='start' and error:
            self._resume_tun=False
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
        if changed:
            self.changing_live = self.runtime_busy = False
            self.runtime_next_due = self.next_node_sync = 0
            self.invalidate()
        if self.import_job is not None:
            self.root.after_cancel(self.import_job)
            self.import_job=None
        err_text=str(error) if error else ''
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
        if err_text and kind=='stop' and self.backend.core is None:
            # A cleanup error can occur after the backend has already detached.
            # Do not keep the old controller active in the dashboard.
            result='连接已断开，清理未完成。'+err_text
            err_text=''
        if err_text:
            if kind in ('index','mix','preselect') and hasattr(self, 'inventory'):
                self.inventory.refresh(message=err_text)
            if kind == 'start' and self.backend.core is None:
                self._offline_controls()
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
        if kind in ('select','delete','start','stop','switch','mix'):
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
        if kind in ('stop','release','catalog') and result:
            text=result
        if kind in ('add','cached'):
            self.review_id = result['id']
            self.show_import = False
            if result['id'] != self.backend.sources.active['id']:
                text = '已添加订阅，原选择未变。到「全部节点」可一起勾选使用。'
        if kind in ('catalog','add','cached','delete','refresh','metadata','select','mix'):
            self._reset_subscriptions(new_session=not self.backend.core and kind!='metadata')
        if changed:
            if kind == 'metadata':
                text = '订阅已核对 · 节点内容未变化，已保留当前选点和测速。'
            elif kind == 'rules':
                self.route_error = ''
                text = '分流已生效 · 已核对规则和通道，原连接保留。'
                self.update_domain_status()
            else:
                previous_retry = self.monitor_retry_at
                self._reset_connection(same_controller=True)
                self.app_routes.reload(reset=True)
                if result:
                    self.apply_node_snapshot(result)
                self.monitor_retry_at = max(previous_retry,self.monitor_retry_at)
                self.next_node_sync = self.runtime_next_due = 0
                text = ('订阅已更新' if kind=='refresh' else '已应用勾选' if kind=='mix' else '已切换订阅')+' · 已核验各组节点，原连接保留。'
            self.display(text,'#219b67')
            self.record('在线更新',text)
            self.refresh_runtime()
        if kind=='start':
            self._close_cache()
            self._import_message('')
            settings,data,warning=result
            self._external_tun=getattr(self.backend.core,'external_tun',False) is True
            self.bind_source='本机独立内核'
            self._loading_form=True
            try:
                self.fields['api'].set(settings.api)
                self.fields['secret'].set(settings.secret)
            finally:
                self._loading_form=False
            if not self.save(api=settings.api,secret=settings.secret,group=settings.group):
                self._work('stop','正在还原',self.backend.disconnect)
                return
            destination = self.active_page if destination is None else destination
            self.accept(('bind_result',self.generation,data))
            self._startup_regions=StartupRegions(self.s,time.monotonic(),require_profile=True)
            self.probe_btn.configure(state='normal')
            self._set_rail_state('本机已连接', 'success')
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
            base=warning or ('已接入系统代理，可在「策略组」检查分流。' if self.backend.lease.owns(self.backend.core.port)
                             else '本机端口已就绪，可在「策略组」选点。')
            selection_note=getattr(self.backend.core,'selection_note','')
            text=(selection_note+'。'+base) if selection_note else base
            if self._external_tun:
                text=windows_tun.CONFLICT+' '+text
            if getattr(self,'_resume_tun',False):
                self._resume_tun=False
                core=self.backend.core
                self.root.after(500,lambda:self._offer_tun(core))
        if kind=='stop':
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
        if kind=='add' and result.get('batch_note'):
            text=result['batch_note']
            self._import_message(text,'warn' if '失败' in text else 'success')
        if kind == 'preselect':
            text = f"已为「{result['group']}」预选「{result['label']}」，连接时优先使用。"
        if kind == 'mix' and not changed:
            text = '已保存勾选，连接后生效。'
        if hasattr(self, 'inventory') and (kind in ('index','mix') or self.active_page==self.inventory.index):
            self.inventory.refresh(reset=kind in ('index','mix','select','switch'),message=text)
        if self.backend.sources.backup_warning:
            text = '\n'.join(filter(None,(text,self.backend.sources.backup_warning)))
        self._local_view(text)
        if kind in ('start','stop','take','release') and self.active_page == 5:
            self.home.canvas.yview_moveto(0)
        if (text and self.active_page != 6 and
                not (kind in ('mix','preselect') and self.active_page == self.inventory.index
                     and not self.backend.sources.backup_warning)):
            self.status.set(text)
        if hasattr(self,'proxy_bar'):
            self.proxy_bar.refresh(True)
        if kind in ('add','cached','delete','select','start','stop','switch'):
            self.local_area.canvas.yview_moveto(0)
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
            if self.active_page==6 and not self.local_task:
                self._local_view()
        if self._live():
            super()._schedule_background()
            if self.data and now>=self.next_snapshot:
                self.next_snapshot=now+5
                picks={g:self.data[g]['now'] for g in DEFAULT_ROUTE_BINDINGS.values()
                       if g!='DIRECT' and self.data.get(g,{}).get('now') in core.nodes}
                if len(picks)==5:
                    try:
                        self.backend.sources.remember(picks)
                    except (OSError, Problem):
                        self.next_snapshot=now+60
                        self.display('未能记录当前选点。请检查存储空间和目录权限，连接保持不变。','#deab22')
                    else:
                        if self.backend.sources.backup_warning:
                            self.display(self.backend.sources.backup_warning,'#deab22')

    def _refresh_home(self):
        if self.ready and self.active_page == 5:
            from landing import snapshot
            self.home.surface.set_launch(snapshot(self))
        super()._refresh_home()

    def _home_action(self, key, slot):
        if not key.startswith('desk-'):
            return super()._home_action(key, slot)
        if key.startswith('desk-region/'):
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

    def _show_page_header(self):
        if self.backend.core is None and not self.config_read_failed:
            self.hero_card.pack_forget()
        else:
            super()._show_page_header()

    def _present_check(self, *, run=False):
        page = self.offline_check
        if self.backend.core is None:
            self.pages[3].pack_forget()
            if not page.winfo_manager():
                page.pack(fill='both', expand=True)
            if run:
                page.run()
            else:
                page.show_idle()
        elif page.winfo_manager():
            page.pack_forget()
            self.pages[3].pack(fill='both', expand=True)

    def _present_groups(self):
        if self.backend.core is None:
            self.pages[0].pack_forget()
            self.hero_card.pack_forget()
            if not self.backend.sources.active or self.backend.sources.recovery_required:
                self.select_page(6)
                return
            self.group_plan.present()
            if not self.group_plan.winfo_manager():
                self.group_plan.pack(fill='both',expand=True)
        elif self.group_plan.winfo_manager():
            self.group_plan.pack_forget()
            self.pages[0].pack(fill='both',expand=True)
            self._show_page_header()
            self._queue_controls_size()

    def select_page(self,idx,*,settings_section=None):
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
        if idx != 0:
            self.group_plan.pack_forget()
        if idx != 3:
            self.offline_check.pack_forget()
        super().select_page(idx,settings_section=settings_section)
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
                and self.active_page in (0,3,5,6,getattr(getattr(self,'inventory',None),'index',-1)))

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

    def _request_runtime_change(self, kind, target):
        enabling = (kind=='tun' and target is True) or (kind=='protection' and
                    getattr(getattr(target,'target',None),'enabled',False) and not self._current_tun())
        if not enabling or windows_tun.elevated():
            return super()._request_runtime_change(kind,target)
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
        system=self.backend.lease.owns(core.port)
        if getattr(self,'_external_tun',False) and windows_tun.other_tun():
            messagebox.showwarning('请先关闭 FlClash 的 TUN',windows_tun.CONFLICT,parent=self.root)
            return
        if not messagebox.askyesno('独立 TUN 需要管理员权限',
                'Windows 需要管理员权限才能创建虚拟网卡。将申请本次授权并重新启动节点监控，'
                '现有连接会短暂中断。取消授权会保留当前连接。\n\n'
                '重启后先核对订阅并确认连接，再单独确认开启 TUN。严格路由需另行确认。继续吗？',
                parent=self.root,default='no'):
            self.display('已取消，连接保持不变。','gray')
            return
        if self.backend.core is not core or not self._live() or self._restore_blocked() or self.closing:
            self.display('连接已变化，请刷新后重试。','#deab22')
            return
        try:
            windows_tun.request_restart(system)
        except (OSError, Problem) as exc:
            self.display(str(exc) if isinstance(exc,Problem) else '未能申请授权，原连接已保留。','#deab22')
            return
        self.exit_app()

    def resume_tun(self,system):
        self.select_page(6)
        if not self.backend.sources.active or self.config_read_failed or not windows_tun.elevated():
            self.display('请核对订阅和管理员权限，再连接本机代理。','#deab22')
            return
        if not system and not messagebox.askyesno('重新连接独立代理',
                '已获得本次管理员权限。使用当前订阅连接本机端口，随后确认开启 TUN 吗？',
                default='no',parent=self.root):
            return
        self._resume_tun=True
        self._toggle(system=system)
        if self.local_kind!='start' or not self.local_task:
            self._resume_tun=False

    def _offer_tun(self,core,attempt=0):
        if self.closing or self.backend.core is not core:
            return
        if (not self._live() or self._home_failed_runtime or self.connection_stale
                or not self.runtime or self._current_tun() is None or self.runtime_busy):
            if attempt<35:
                self.root.after(400, lambda:self._offer_tun(core,attempt+1))
            else:
                self.display('请在「设置 → 连接」核对当前 TUN 状态后再开启。','#deab22')
            return
        if self._current_tun() is False:
            self.select_page(2,settings_section='connect')
            self._request_runtime_change('tun',True)

    def start_diagnostics(self,*args,**kwargs):
        if self._live():
            return super().start_diagnostics(*args,**kwargs)
        self.select_page(3)

    def bind_flclash(self,diagnose=False):
        self.select_page(6)

    def configure_override(self,*args,**kwargs):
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
        if 'group_policies' in updates:
            try:
                updates['group_policies'] = tag_changes(previous, updates['group_policies'], self.backend.sources)
            except ValueError as exc:
                self.display(str(exc), '#deab22')
                return False
        ok = super().save(confirmed_pin=confirmed_pin, **updates)
        if (ok and self.ready and self.backend.core and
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
            self._apply_live_rules()
        return ok

    def exit_app(self, *, change_mode=False):
        if self.local_task:
            self.display('请等待本机订阅或连接操作结束后退出。','#deab22')
            return
        return super().exit_app(change_mode=change_mode)


def run(folder,*,tun_resume=None):
    main.CONFIG_DIR=folder
    main.CONFIG=folder/'monitor.json'
    def create(root):
        backend=Backend(folder)
        flclash_setup.local_backend=backend
        app=Desktop(root,backend)
        if tun_resume in ('port','system'):
            root.after(500,lambda:app.resume_tun(tun_resume=='system'))
        return app
    try:
        return main.run_single(factory=create,event_name=r"Local\RouteWatchDesktop.4.5ED8409")
    finally:
        if flclash_setup.local_backend:
            flclash_setup.local_backend.disconnect()
            flclash_setup.local_backend=None
