"""Independent subscription page for the existing monitor, sharing its policy UI."""
from dataclasses import replace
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
from .sources import Problem


class Desktop(main.App):
    independent = True

    def __init__(self, root, backend):
        self.backend = backend
        self.local_task = ''
        self.next_check = self.next_snapshot = 0
        self.ready = False
        super().__init__(root)
        self.s = detached(self.s)
        self.root.title('节点监控  ·  独立版 4.0 预览')
        self.brand_title.configure(text='节点监控')
        self.brand_sub.configure(text='独立版  ·  4.0')
        self.ready = True
        self.select_page(6)
        self._local_view(backend.recovery_note)
        self.status.set('订阅和规则保存在本机。关闭窗口会最小化到托盘，退出时断开。')

    def _persisted(self, s):
        return detached(s)

    def _preview_info(self, host):
        card = self._new_card(host)
        self._add_card_header(card.body,'节点监控  ·  独立版 4.0 预览',
                              '此版本使用独立的数据目录和更新渠道。请保留原版本，避免用旧版安装程序覆盖独立版。')
        self._label(card.body,'Mihomo v1.19.34  ·  GPL-3.0    /    许可证与源码见随附文件。', FONT_SM, muted=True)
        return card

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
        area = ScrollArea(page,bg_key='bg')
        self._themed_widgets.append(area)
        area.pack(fill='both',expand=True)
        top,source,add = [self._new_card(area.inner) for _ in range(3)]
        for card in (top,source,add):
            card.pack(fill='x',padx=(0,7),pady=(0,12))
        self._label(top.body,'本机代理    /    Windows',FONT_SM,muted=True)
        self.local_title=self._label(top.body,'尚未连接',FONT_HERO)
        self.local_info=self._label(top.body,'',FONT,muted=True)
        self.connect_btn,self.proxy_btn,self.routes_btn=self._row(top.body,
             ('连接',self._toggle,'primary'),('启用系统代理',self._proxy,'tonal'),
             ('线路与节点',lambda:self.select_page(0),'tonal'))
        self.local_feedback=self._label(top.body,'',FONT_SM)
        self._label(source.body,'正在使用的订阅',FONT_TITLE)
        self.profiles = ttk.Combobox(source.body,state='readonly',font=FONT)
        self.profiles.pack(fill='x',pady=(9,5))
        self.profiles.bind('<<ComboboxSelected>>',self._use)
        self.usage_label=self._label(source.body,'',FONT_SM,muted=True)
        self.refresh_btn,self.delete_btn=self._row(source.body,('更新订阅',self._update,'tonal'),
                                                   ('删除订阅',self._delete,'tonal'))
        self._label(add.body,'添加订阅',FONT_TITLE)
        self._label(add.body,'使用可信的 HTTPS 链接或 Clash 文件。只导入节点，分流由本机管理。',FONT_SM,muted=True)
        fields=tk.Frame(add.body,bd=0)
        self._card_frames.append(fields)
        fields.pack(fill='x',pady=(8,0));fields.columnconfigure(1,weight=1)
        for i,(text,key) in enumerate((('名称（选填）','name_entry'),('订阅链接','link_entry'))):
            label=tk.Label(fields,text=text,font=FONT_SM,anchor='w')
            label.grid(row=i,column=0,sticky='w',padx=(0,9),pady=6)
            self._text_labels.append(label)
            entry=ttk.Entry(fields,show='●' if i else '',font=FONT)
            entry.grid(row=i,column=1,sticky='ew',pady=4)
            setattr(self,key,entry)
        self.link_btn,self.file_btn=self._row(add.body,('导入链接',self._import_link,'primary'),
                                              ('选择文件',self._import_file,'tonal'))

    def _local_view(self, message=None):
        if not self.ready:
            return
        source=self.backend.sources
        item=source.active
        core=self.backend.core
        inactive=core is None
        owned=not inactive and self.backend.lease.owns(core.port)
        if not self.local_task:
            title='未连接' if item else '导入第一份订阅'
            if core:
                title='系统代理已启用' if owned else '本机端口已就绪'
            self.local_title.configure(text=title)
        else:
            self.local_title.configure(text=self.local_task)
        if core:
            detail=f"HTTP / SOCKS5    127.0.0.1:{core.port}   ·   {len(core.nodes)} 个节点"
            if not owned:
                detail+='   ·   仅使用此端口的应用会走代理'
            if len(core.listeners)!=4:
                detail+='\n部分专用端口未启用，请检查其他代理是否正在运行。'
        else:
            detail='系统代理会接管遵循 Windows 设置的应用。也可只开端口，手动指定使用代理的应用。' if item else '下方导入订阅后即可选择线路。无需安装其他客户端。'
        self.local_info.configure(text=detail)
        if message is not None:
            self.local_feedback.configure(text=message)
        self.profiles['values']=[f"{i+1}    {p['name']}" for i,p in enumerate(source.items)]
        if item:
            self.profiles.current(source.items.index(item))
            u=item['usage']
            line=f"{item['count']} 个节点    ·    "+('在线订阅' if item['web'] else '本地文件')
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
        if core:
            line+='\n断开后才能切换、更新或删除订阅。'
        self.usage_label.configure(text=line)
        self.profiles.configure(state='readonly' if item and inactive and not self.local_task else 'disabled')
        self.connect_btn.configure(text='连接并启用系统代理' if inactive else '断开')
        self.proxy_btn.configure(text='仅开本机端口' if inactive else '还原系统代理' if self.backend.lease.path.exists() else '启用系统代理')
        for btn,usable in ((self.connect_btn,item),(self.proxy_btn,item),(self.routes_btn,core),
                           (self.refresh_btn,inactive and item and item['web']),(self.delete_btn,inactive and item),
                           (self.link_btn,inactive),(self.file_btn,inactive)):
            btn.configure(state='normal' if usable and not self.local_task else 'disabled')
        for entry in (self.link_entry,self.name_entry):
            entry.configure(state='normal' if inactive and not self.local_task else 'disabled')

    def _work(self,kind,title,action):
        if self.local_task:
            return
        self.local_task=title
        self._local_view('')
        def run():
            try:
                result=action()
            except Exception as exc:
                info=str(exc) if isinstance(exc,Problem) else '操作未完成，请核对订阅、可用空间和本机端口。'
                self.events.put(('independent',kind,None,info))
            else:
                self.events.put(('independent',kind,result,''))
        threading.Thread(target=run,name='independent-'+kind,daemon=True).start()

    def _import_link(self):
        url=self.link_entry.get().strip()
        name=self.name_entry.get().strip()
        if not url:
            self._local_view('请粘贴 HTTPS 订阅链接，或选择本地文件。')
            self.link_entry.focus_set()
            return
        self._work('add','正在下载并校验',lambda:self.backend.add(name,link=url))

    def _import_file(self):
        path=filedialog.askopenfilename(parent=self.root,title='选择本地订阅',
            filetypes=[('Clash 订阅','*.yaml *.yml *.txt *.json'),('所有文件','*.*')])
        if path:
            name=self.name_entry.get().strip()
            self._work('add','正在校验节点',lambda:self.backend.add(name,file=path))

    def _update(self):
        p=self.backend.sources.active
        if p and p['web']:
            self._work('add','正在更新订阅',lambda:self.backend.add(old=p))

    def _delete(self):
        p=self.backend.sources.active
        if p and messagebox.askyesno('删除订阅','将从本机删除所选订阅和它的节点选择。继续吗？',
                                     parent=self.root,default='no'):
            self._work('delete','正在删除',lambda:self.backend.sources.delete(p))

    def _use(self,event=None):
        idx=self.profiles.current()
        if idx>=0 and not self.backend.core:
            self._work('select','正在切换订阅',lambda:self.backend.sources.select(self.backend.sources.items[idx]))

    def _proxy(self):
        core=self.backend.core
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
            self._work('start','正在连接',start)

    def _handle_event(self, event):
        if event[0]!='independent':
            return super()._handle_event(event)
        _,kind,result,error=event
        self.local_task=''
        if error:
            self._local_view(error)
            return
        text={'take':'系统代理已启用。断开或退出时自动还原。','release':'系统代理已还原。',
              'select':'已切换订阅，点击连接即可使用。','delete':'已从本机删除订阅。',
              'stop':'已断开，专用端口已释放。','add':'校验通过，点击连接即可使用。'}.get(kind,'')
        if kind in ('stop','release') and result:
            text=result
        if kind=='start':
            settings,data,warning=result
            self.bind_source='本机独立内核'
            self._loading_form=True
            try:
                self.fields['api'].set(settings.api)
                self.fields['secret'].set(settings.secret)
            finally:
                self._loading_form=False
            if not self.save(api=settings.api,secret=settings.secret,group=settings.group,auto_check_update=False):
                self._work('stop','正在还原',self.backend.disconnect)
                return
            self.accept(('bind_result',self.generation,data))
            self._startup_regions=StartupRegions(self.s,time.monotonic(),require_profile=True)
            self._set_quick(text='一键自查',state='normal')
            self._subscription_due=0.
            self.next_check=0
            self.select_page(6)
            text=warning or ('已接入系统代理，可在「线路与节点」检查分流。' if self.backend.lease.owns(self.backend.core.port)
                             else '本机端口已就绪，可在「线路与节点」选点。')
        if kind=='stop':
            self.s=detached(self.s)
            self._loading_form=True
            try:
                self.fields['api'].set(self.s.api)
                self.fields['secret'].set('')
            finally:
                self._loading_form=False
            self._reset_connection()
            self._set_quick(text='一键连接',state='normal')
            self.next_run=float('inf')
            self.status.set(text)
        self._local_view(text)
        if kind=='add':
            for entry in (self.name_entry,self.link_entry):
                entry.delete(0,'end')

    def _live(self):
        core=self.backend.core
        return (not self.local_task and core is not None and core.alive()
                and (self.s.api,self.s.secret)==(core.settings.api,core.settings.secret))

    def _schedule_background(self):
        if self.local_task:
            return
        now=time.monotonic()
        core=self.backend.core
        if core and now>=self.next_check:
            self.next_check=now+3
            if not core.alive() or not core.owned():
                self.invalidate()
                self.select_page(6)
                self._work('stop','正在还原代理',self.backend.disconnect)
                self.status.set('本机内核中断，请重新连接。')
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
        if self.ready and idx in (0,3,4,5) and not self._live():
            idx=6
        super().select_page(idx,settings_section=settings_section)
        if idx==6 and self.ready:
            self._local_view()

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
        if self._live():
            return super().quick_action()
        self.select_page(6)

    def start_diagnostics(self,*args,**kwargs):
        if self._live():
            return super().start_diagnostics(*args,**kwargs)
        self.select_page(6)

    def bind_flclash(self,diagnose=False):
        self.select_page(6)

    def configure_override(self,*args,**kwargs):
        self.select_page(6)
        self._local_view('分流规则由独立内核加载。已保存的修改会在下次连接时生效。')

    def check_updates(self,manual=True):
        if manual:
            self.select_page(2,settings_section='update')

    def restore_config(self,*,automatic=False):
        if self.backend.core or self.local_task:
            self.select_page(6)
            self._local_view('恢复设置前请先断开本机代理。')
            return
        return super().restore_config(automatic=automatic)

    def _activate_preferences(self,settings,*,reread=False):
        return super()._activate_preferences(detached(settings),reread=reread)

    def exit_app(self):
        if self.local_task:
            self.display('请等待本机订阅或连接操作结束后退出。','#deab22')
            return
        super().exit_app()


def run(folder):
    main.CONFIG_DIR=folder
    main.CONFIG=folder/'monitor.json'
    main.RUN_NAME='RouteWatchIndependent'
    main.APP_VERSION='4.0.0-preview.1'
    def create(root):
        backend=Backend(folder)
        flclash_setup.local_backend=backend
        return Desktop(root,backend)
    try:
        main.run_single(factory=create,event_name=r"Local\RouteWatchDesktop.4.5ED8409")
    finally:
        if flclash_setup.local_backend:
            flclash_setup.local_backend.disconnect()
            flclash_setup.local_backend=None
