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
from .engine import install_local_controller
from .flcache import choices
from .sources import Problem


class Desktop(main.App):
    independent = True

    def __init__(self, root, backend):
        install_local_controller()
        self.backend = backend
        self.local_task = ''
        self.local_kind = ''
        self.show_import = False
        self.review_id = None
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
        self.brand_sub.configure(text=f'独立代理 · 无需 FlClash  ·  v{main.APP_VERSION}')
        self.ready = True
        self.select_page(6)
        self._offline_controls()
        self._local_view(backend.recovery_note)
        self.status.set('订阅和规则保存在本机。关闭窗口会最小化到托盘，退出时断开。')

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
        return detached(s)

    def _new_card(self, parent):
        card = CardFrame(parent,padx=21,pady=17)
        self._themed_widgets.append(card)
        return card

    def _label(self, parent, text, font=FONT, *, muted=False):
        label = tk.Label(parent,text=text,justify='left',anchor='w',font=font,bd=0,wraplength=520)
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
        nav = NavRailItem(self.rail,'routes','连接与订阅',command=lambda:self.select_page(6))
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
        self._label(top.body,'本机代理    /    Windows',FONT_SM,muted=True)
        self.local_title=self._label(top.body,'尚未连接',FONT_HERO)
        self.local_info=self._label(top.body,'',FONT,muted=True)
        self.connect_btn,self.proxy_btn,self.routes_btn=self._row(top.body,
             ('连接',self._toggle,'primary'),('启用系统代理',self._proxy,'tonal'),
             ('线路与节点',lambda:self.select_page(0),'tonal'))
        self.local_feedback=self._label(top.body,'',FONT_SM)
        self.source_title=self._label(source.body,'已选订阅',FONT_TITLE)
        self.profiles = ttk.Combobox(source.body,state='readonly',font=FONT)
        self.profiles.pack(fill='x',pady=(9,5))
        area.protect_combobox(self.profiles)
        self.profiles.bind('<<ComboboxSelected>>',self._use)
        self.usage_label=self._label(source.body,'',FONT_SM,muted=True)
        self.use_btn,self.refresh_btn,self.add_btn,self.delete_btn=self._row(source.body,
            ('切换到此订阅',self._use_selected,'primary'), ('更新订阅',self._update,'tonal'),
            ('添加订阅',self._toggle_import,'tonal'), ('删除订阅',self._delete,'tonal'))
        self._label(add.body,'添加订阅',FONT_TITLE)
        self._label(add.body,'导入 HTTPS 链接或 Clash 文件。连接中添加只保存副本，不会换线。',FONT_SM,muted=True)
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
            add.body,('导入链接',self._import_link,'primary'),('选择文件',self._import_file,'tonal'),
            ('导入已有副本',self._toggle_cache,'tonal'))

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
        if not self.backend.core or self.local_task:
            return
        self.show_import = not self.show_import
        self._local_view()
        self.local_area.canvas.update_idletasks()
        self.local_area.canvas.yview_moveto(1 if self.show_import else 0)

    def _review(self):
        source = self.backend.sources
        return next((p for p in source.items if p['id']==self.review_id),source.active)

    def _can_import(self):
        return not self.local_task and (not self.backend.core or self.show_import and self._live())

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
        preview=bool(core and item and item != source.active)
        inactive=core is None
        interrupted=not inactive and (bool(self.connection_loss) or not core.alive()
                                       or bool(core.live and core.live.failed))
        owned=not inactive and not interrupted and self.backend.lease.owns(core.port)
        # Keep the first import and its feedback in view, even on a small display.
        if (inactive or self.show_import) and not self.add_card.winfo_manager():
            self.add_card.pack(fill='x',padx=(0,7),pady=(0,12))
        if item:
            if not self.source_card.winfo_manager():
                self.source_card.pack(fill='x',padx=(0,7),pady=(0,12),before=self.add_card)
            if not self.connect_btn.master.winfo_manager():
                self.connect_btn.master.pack(fill='x',pady=(10,0),before=self.local_feedback)
            self.source_title.configure(text='已选订阅' if inactive or interrupted else
                                        '待切换的订阅' if preview else '正在使用的订阅')
        else:
            self.source_card.pack_forget()
            self.connect_btn.master.pack_forget()
        if not inactive and not self.show_import:
            self.add_card.pack_forget()
        if not self.local_task:
            title='未连接' if item else '导入第一份订阅'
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
        self.local_info.configure(text=detail)
        if message is not None:
            self.local_feedback.configure(text=message)
        self.profiles['values']=[f"{i+1}    {p['name']}"+('  ·  使用中' if core and p==source.active else '')
                                 for i,p in enumerate(source.items)]
        if item:
            self.profiles.current(source.items.index(item))
            u=item['usage']
            line=f"{item['count']} 个节点    ·    "+('在线订阅' if item['web'] else '本地文件')
            if item.get('cached_at'):
                line+='    ·    FlClash 副本'
                try:
                    line+=' '+datetime.fromtimestamp(item['cached_at']).strftime('%m-%d %H:%M')
                except (OSError, TypeError, ValueError, OverflowError):
                    pass
            if u.get('expires'):
                try:
                    line+='    ·    到期 '+datetime.fromtimestamp(u['expires']).strftime('%Y-%m-%d')
                except (ValueError, OSError, OverflowError):
                    pass
            if u.get('total') and u.get('used') is not None:
                line+=f"    ·    已用 {u['used']/2**30:.1f} / {u['total']/2**30:.1f} GB"
        else:
            self.profiles.set('')
            line='暂时没有订阅'
        if core and not interrupted:
            line += ('\n正在使用「'+source.active['name']+'」。确认切换后才会改变线路。' if preview
                     else '\n可直接更新，或选择其他订阅。新连接走新线路，已有连接保留。')
        if self.changing_live:
            line += '\n'+self.local_task+'…'
        self.usage_label.configure(text=line,wraplength=max(330,self.source_card.winfo_width()-50))
        editable = not interrupted and not self.local_task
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
                              '切换到此订阅' if preview else '使用中' if core else '已选择')
        self.add_btn.set_text('收起添加' if self.show_import else '添加订阅')
        for btn,usable in ((self.connect_btn,item),(self.proxy_btn,item and not interrupted),
                           (self.routes_btn,core and not interrupted),(self.use_btn,editable and preview),
                           (self.refresh_btn,editable and item and item['web']),
                           (self.delete_btn,editable and item and (inactive or preview)),
                           (self.add_btn,editable and core),(self.link_btn,editable and selected),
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
        self._recovery_auto=bool(auto_recovery and kind=='stop')
        if self.downloading_update and kind not in ('stop', 'release'):
            self._local_view('正在下载更新，请稍后再操作。')
            if kind in ('add','cached','cache_list'):
                self._import_message('正在下载软件更新，请稍后再操作。','warn')
            return
        if self.local_task:
            return
        active_update = (kind=='refresh' and self.backend.core and self._review()==self.backend.sources.active)
        changing = bool(active_update or kind in ('switch','rules'))
        active_blob = self.backend.sources.active['blob'] if active_update else None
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
        self.local_kind=kind
        self.local_task=title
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
                        if kind in ('switch','refresh'):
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
            self._work('cached','正在校验本机副本',lambda:self.backend.import_snapshot(choice,name))
            return
        url=self.link_entry.get().strip()
        name=self.name_entry.get().strip()
        if not url:
            self._import_message('请粘贴 HTTPS 订阅链接，也可选择本地文件或导入 FlClash 已有副本。','warn')
            self.link_entry.focus_set()
            return
        self._work('add','正在下载并校验',lambda:self.backend.add(name,link=url))

    def _import_file(self):
        if not self._can_import() or self.cache_options:
            return
        path=filedialog.askopenfilename(parent=self.root,title='选择本地订阅',
            filetypes=[('Clash 订阅','*.yaml *.yml *.txt *.json'),('所有文件','*.*')])
        if path:
            name=self.name_entry.get().strip()
            self._work('add','正在校验节点',lambda:self.backend.add(name,file=path))

    def _update(self):
        p = self._review()
        if p and p['web']:
            settings = self.s
            self._work('refresh','正在更新并核对订阅',lambda:self.backend.add(old=p,settings=settings))

    def _delete(self):
        p = self._review()
        if self.backend.core and p == self.backend.sources.active:
            self._local_view('请先切换订阅或断开，再删除正在使用的订阅。')
            return
        if p and messagebox.askyesno('删除订阅','将从本机删除所选订阅和它的节点选择。继续吗？',
                                     parent=self.root,default='no'):
            self._work('delete','正在删除',lambda:self.backend.sources.delete(p))

    def _use(self,event=None):
        idx = self.profiles.current()
        source = self.backend.sources
        if not self.local_task and 0 <= idx < len(source.items):
            item = source.items[idx]
            if self.backend.core:
                self.review_id = item['id']
                self._local_view('')
            elif item != source.active:
                self._work('select','正在切换订阅',lambda:source.select(item))

    def _use_selected(self):
        item = self._review()
        if self._live() and item and item != self.backend.sources.active:
            settings = self.s
            self._work('switch','正在验证新订阅和各组节点',lambda:self.backend.use(item,settings))

    def _proxy(self):
        core=self.backend.core
        if self.local_task or (core and not self._live()):
            return
        if not core:
            self._toggle(system=False)
            return
        if self.backend.lease.path.exists():
            self._work('release','正在还原系统代理',self.backend.lease.release)
        elif messagebox.askyesno('启用系统代理',
                f'将当前 Windows 账户的系统代理设为 127.0.0.1:{core.port}。使用系统代理的应用会切换线路。'
                '断开或退出时自动还原。已有代理或 PAC 时不会覆盖。继续吗？',parent=self.root,default='no'):
            self._work('take','正在启用系统代理',self.backend.take_proxy)

    def _toggle(self, system=True):
        if self.local_task or self.config_read_failed:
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
            options=self.s
            if system and not messagebox.askyesno('连接并启用系统代理',
                    '连接后将当前 Windows 账户的系统代理设为本机代理端口，断开或退出时还原。'
                    '如果已有系统代理或 PAC，将仅启动本机端口。确认连接吗？',
                    parent=self.root,default='no'):
                return
            def start():
                settings,data=self.backend.connect(options)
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
        was_recovery_auto=self._recovery_auto
        self._recovery_auto=False
        self.local_task=self.local_kind=''
        changed = getattr(self, 'changing_live', False)
        if changed:
            self.changing_live = self.runtime_busy = False
            self.runtime_next_due = self.next_node_sync = 0
            self.invalidate()
        if self.import_job is not None:
            self.root.after_cancel(self.import_job)
            self.import_job=None
        err_text=str(error) if error else ''
        if err_text and kind=='stop' and self.backend.core is None:
            # A cleanup error can occur after the backend has already detached.
            # Do not keep the old controller active in the dashboard.
            result='连接已断开，清理未完成。'+err_text
            err_text=''
        if err_text:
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
                if kind=='refresh':
                    self.usage_label.configure(text=self.usage_label.cget('text')+'\n更新失败，已保留现有订阅。'+err_text)
            return
        if kind in ('select','delete','start','stop','switch'):
            self.review_id = None
            self.show_import = False
        if kind=='stop':
            self.route_error = ''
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
        if kind in ('stop','release') and result:
            text=result
        if self.backend.core and kind in ('add','cached'):
            self.review_id = result['id']
            self.show_import = False
            text = '已添加订阅，当前线路未变。点「切换到此订阅」即可使用。'
        if kind in ('add','cached','delete','refresh','metadata','select'):
            self._reset_subscriptions()
        if changed:
            if kind == 'metadata':
                text = '订阅已核对 · 节点内容未变化，已保留当前选点和测速。'
            elif kind == 'rules':
                self.route_error = ''
                text = '分流已生效 · 已核对规则和通道，原连接保留。'
                self.update_domain_status()
            else:
                self._reset_connection()
                self.app_routes.reload(reset=True)
                if result:
                    self.apply_node_snapshot(result)
                self.next_node_sync = self.runtime_next_due = 0
                text = ('订阅已更新' if kind=='refresh' else '已切换订阅')+' · 已核验各组节点，原连接保留。'
            self.display(text,'#219b67')
            self.record('在线更新',text)
            self.refresh_runtime()
        if kind=='start':
            self._close_cache()
            self._import_message('')
            settings,data,warning=result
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
            self.accept(('bind_result',self.generation,data))
            self._startup_regions=StartupRegions(self.s,time.monotonic(),require_profile=True)
            self.probe_btn.configure(state='normal')
            self._set_quick(text='一键自查',state='normal')
            self._subscription_due=0.
            self.next_check=0
            self._reset_recovery()
            self.select_page(6)
            base=warning or ('已接入系统代理，可在「线路与节点」检查分流。' if self.backend.lease.owns(self.backend.core.port)
                             else '本机端口已就绪，可在「线路与节点」选点。')
            selection_note=getattr(self.backend.core,'selection_note','')
            text=(selection_note+'。'+base) if selection_note else base
        if kind=='stop':
            if self.connection_loss:
                text=self.connection_loss+' '+(result or '已断开，请重新连接。')
                self.connection_loss=''
            self._reset_recovery()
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
            self.status.set(text)
        self._local_view(text)
        if kind in ('add','cached','delete','select','start','stop','switch'):
            self.local_area.canvas.yview_moveto(0)
        if kind in ('add','cached'):
            for entry in (self.name_entry,self.link_entry):
                entry.delete(0,'end')

    def _offline_controls(self):
        self.hero_node_var.set('本机代理未连接')
        self.summary.set('请先在「连接与订阅」启动本机代理。')
        self.probe_btn.configure(state='disabled')
        self._set_quick(text='重新读取配置' if self.config_read_failed else '连接与订阅',state='normal')

    def _live(self):
        core=self.backend.core
        return (not self.local_task and not self.connection_loss and core is not None and core.alive()
                and not core.live.failed
                and (self.s.api,self.s.secret)==(core.settings.api,core.settings.secret))

    def _schedule_background(self):
        if self.local_task:
            return
        now=time.monotonic()
        core=self.backend.core
        if core and now>=self.next_check:
            self.next_check=now+3
            if self.connection_loss:
                if self._recovery_exhausted:
                    self.next_check=float('inf')
                    return
                # Retry restoration without repeatedly taking the user away from settings.
                self._work('stop','正在重试还原代理',self.backend.disconnect,auto_recovery=True)
                return
            if not core.owned():
                self.connection_loss=('本机代理内核已停止。' if not core.alive()
                                      else '本机端口已不属于当前内核。')
                self.invalidate()
                self._offline_controls()
                self.select_page(6)
                self._work('stop','正在还原代理',self.backend.disconnect)
                self.status.set(self.connection_loss+' 正在核对系统代理。')
                return
            if self.active_page==6:
                self._local_view()
        if self._live():
            super()._schedule_background()
            if self.data and now>=self.next_snapshot:
                self.next_snapshot=now+5
                picks={g:self.data[g]['now'] for g in DEFAULT_ROUTE_BINDINGS.values()
                       if g!='DIRECT' and self.data.get(g,{}).get('now') in core.nodes}
                if len(picks)==5:
                    self.backend.sources.remember(picks)

    def select_page(self,idx,*,settings_section=None):
        reason=None
        if self.ready and idx in (0,3,4,5) and not self._live():
            target={0:'线路与节点',3:'自查与修复',4:'测速趋势',5:'首页'}[idx]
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
        super().select_page(idx,settings_section=settings_section)
        if idx==6 and self.ready:
            self._local_view(reason)
            if reason:
                self.local_area.canvas.yview_moveto(0)

    def refresh_runtime(self,manual=False):
        if self._live():
            return super().refresh_runtime(manual=manual)

    def refresh(self):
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

    def quick_action(self):
        if self.config_read_failed:
            return self.retry_config_read()
        if self._live():
            return super().quick_action()
        self.select_page(6)

    def start_diagnostics(self,*args,**kwargs):
        if self._live():
            return super().start_diagnostics(*args,**kwargs)
        self.select_page(3)

    def bind_flclash(self,diagnose=False):
        self.select_page(6)

    def configure_override(self,*args,**kwargs):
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
        ok = super().save(confirmed_pin=confirmed_pin, **updates)
        if (ok and self.ready and self.backend.core and
                any(getattr(previous,k)!=getattr(self.s,k) for k in routing)):
            self._apply_live_rules()
        return ok

    def update_domain_status(self):
        super().update_domain_status()
        if self.route_error and hasattr(self,'domain_status_var') and not self._has_domain_draft():
            self.domain_status_var.set(self.route_error)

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


def run(folder):
    main.CONFIG_DIR=folder
    main.CONFIG=folder/'monitor.json'
    def create(root):
        backend=Backend(folder)
        flclash_setup.local_backend=backend
        return Desktop(root,backend)
    try:
        return main.run_single(factory=create,event_name=r"Local\RouteWatchDesktop.4.5ED8409")
    finally:
        if flclash_setup.local_backend:
            flclash_setup.local_backend.disconnect()
            flclash_setup.local_backend=None
