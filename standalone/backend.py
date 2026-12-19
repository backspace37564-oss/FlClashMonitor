"""One active local backend per desktop instance. No discovery or FlClash database."""
from dataclasses import replace
from pathlib import Path
import ctypes
from ctypes import wintypes as wt
import hashlib
import math
import os
import subprocess
import sys
import time

from app_rules import AppRuleError
from monitor import group_policy, region, DEFAULT_ROUTE_BINDINGS
from subscription_summary import StartupProfile
from .engine import Core, GROUPS, inspect, prepare_registry
from .live import PREFIX, select
import app_routes
import app_rules
from .proxy import Lease
from .sources import Problem, Sources, fetch, LIMIT

DISCONNECTED = 'http://127.0.0.1:1'


def detached(settings):
    return replace(settings, api=DISCONNECTED, secret='')


class Backend:
    def __init__(self, root, registry=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lease = Lease(self.root, registry)
        self.recovery_note = self.lease.release()
        self.sources = Sources(self.root)
        self.core = None
        self.engine_root = self.root/'offline'
        self.guard = registry is None
        self._fetch_cooldowns = {}
        for directory in (self.root/'sessions').glob('*/engine'):
            Core(directory).clear_runtime()
        for directory in self.root.glob('inspect-*'):
            if directory.is_dir():
                Core(directory).clear_runtime()

    def state(self, root):
        core = self.core
        if core is None or not core.live or core.live.root != root or self.engine_root != root:
            raise AppRuleError("请先在「连接与订阅」启动本机代理。")
        return core.state()

    def listeners(self):
        core = self.core
        return list(core.listeners) if core and core.owned() else []

    def profile(self, settings):
        core = self.core
        p = self.sources.active
        if not core or not p or core.settings.api != settings.api or not core.owned() or core.live.failed:
            return StartupProfile()
        return StartupProfile(p['id'], (p['blob'],core.child.pid), p['picks'].copy())

    def add(self, name='', link='', file=None, old=None, *, settings=None):
        active_update = self.core is not None and old is not None and old == self.sources.active
        if active_update:
            self._remember_current()
            old = self.sources.active
        if old:
            if old not in self.sources.items:
                raise Problem("订阅已变化，请重新选择。")
            name = old['name']
            link, existing = self.sources.read(old)
        if file:
            with Path(file).open('rb') as source:
                raw, header = source.read(LIMIT+1), ''
            link = ''
        else:
            key = hashlib.sha256(link.strip().encode('utf-8')).hexdigest()
            now = time.monotonic()
            for expired_key in [k for k, ts in self._fetch_cooldowns.items() if ts <= now]:
                self._fetch_cooldowns.pop(expired_key, None)
            until = self._fetch_cooldowns.get(key, 0.0)
            if until > now:
                wait = max(1, int(math.ceil(until - now)))
                raise Problem(f"订阅服务器正在冷却，请在 {wait} 秒后重试。",
                              code='cooldown', retry_after=wait, retryable=True)
            try:
                raw, header = fetch(link)
            except Problem as exc:
                delay = exc.retry_after
                if exc.retryable and not delay and exc.code == 'rate_limited':
                    delay = 30
                if exc.retryable and delay and delay > 0:
                    self._fetch_cooldowns[key] = time.monotonic() + delay
                raise
            self._fetch_cooldowns.pop(key, None)
            if old and raw == existing:
                return self.sources.refresh_metadata(old, header)
        return self.sources.save(name,link,raw,header,lambda data:inspect(data,self.root),old,
            activate=self.core is None,
            install=(lambda item, data, commit: self._install(item, data, commit, settings))
                    if active_update else None)

    def import_snapshot(self, selection, name=""):
        from .flcache import read
        current, link, raw = read(selection)
        return self.sources.save(name.strip() or current.label, link, raw, "",
                                 lambda data: inspect(data, self.root), snapshot=current, activate=self.core is None)

    def _remember_current(self):
        core = self.core
        if not core or not core.owned() or core.live.failed:
            raise Problem("本机代理状态未确认，请重连后再试。")
        picks = core.picks()
        if set(picks) != set(GROUPS):
            raise Problem("未读到所有分组的实际节点，已取消切换。")
        self.sources.remember(picks)
        return picks

    def use(self, target, settings):
        if target not in self.sources.items:
            raise Problem("订阅已改变，请重新选择。")
        if target == self.sources.active:
            return
        if not self.core:
            self.sources.select(target)
            return
        self._remember_current()
        def commit(picks):
            rows = [dict(p, picks=dict(picks)) if p == target else p for p in self.sources.items]
            self.sources.commit(rows, target['id'])
        self._install(target, self.sources.read(target)[1], commit, settings)

    def _install(self, target, raw, commit, settings):
        core = self.core
        live, pools = core.live, core.pools
        settings = settings or core.settings
        with live.lock, pools.staged():
            if not core.owned() or live.failed or live.raw.configs().get('mode') != 'rule':
                raise Problem("请先确认内核在线并切回规则分流。")
            if (settings.api, settings.secret) != (core.settings.api, core.settings.secret):
                raise Problem("连接已变化，已取消切换。")
            if any(getattr(settings, key) != getattr(live.settings, key) for key in
                   ('route_bindings','domestic_domains','codex_domains','claude_domains','muse_domains')):
                raise Problem("分流尚未生效，请先在设置中点击「立即应用分流」。")
            root = self.root/'sessions'/str(target['id'])/'engine'
            registry = prepare_registry(root)
            old_app = app_rules.load_registry(self.engine_root, 1)
            app_routes.inspect_live(self.engine_root, core.api, core.state())
            start = pools.raw_picks()
            bank, names = pools.stage(raw, target['count'])
            delays = core.delay_map(settings.url, bank=bank, names=names)
            picks = {}
            for group in GROUPS:
                policy = group_policy(settings, group)
                pin = policy.get('pinned_node')
                areas = policy.get('regions')
                healthy = [n for n in names if n in delays and (not areas or region(n) in areas)]
                if pin:
                    if pin not in names or pin not in delays:
                        raise Problem(group+" 的锁定节点缺失或不可达，已保留原订阅。")
                    picks[group] = pin
                elif not healthy:
                    raise Problem(group+" 在指定范围内暂无可用节点，已保留原订阅。")
                else:
                    saved = target['picks'].get(group)
                    picks[group] = saved if saved in healthy else min(healthy, key=delays.get)
            if (not core.owned() or start != pools.raw_picks() or live.raw.configs().get('mode') != 'rule'
                    or app_rules.load_registry(self.engine_root,1) != old_app
                    or app_rules.load_registry(root,1) != registry):
                raise Problem("检查期间连接或规则已改变，已取消切换。")
            previous = self.engine_root, core.expected, pools.bank, pools.revision, core.nodes
            desired = {g:PREFIX[bank]+name for g,name in picks.items()}
            def apply_apps(path, app):
                live.activate(path, app)
                for name in live.files:
                    live.mirror(name)
                self.engine_root = path
                core.expected = live.make_rules(live.settings,app)[0]

            try:
                if root != self.engine_root:
                    apply_apps(root, registry)
                for group, name in desired.items():
                    select(live.raw, group, name)
                pools.bank, pools.revision, core.nodes = bank, target['blob'], names
                if pools.raw_picks() != desired or core.picks() != picks:
                    raise Problem("核心未确认所有选点。")
                app_routes.inspect_live(root, core.api, core.state())
                commit(picks)
            except Exception as exc:
                old_root, core.expected, pools.bank, pools.revision, core.nodes = previous
                try:
                    if root != old_root:
                        apply_apps(old_root, old_app)
                    for group, name in start.items():
                        select(live.raw, group, name)
                    if start != pools.raw_picks():
                        raise Problem("未确认原节点。")
                    app_routes.inspect_live(old_root, core.api, core.state())
                except Exception:
                    live.failed = True
                    for group in GROUPS:
                        try:
                            select(live.raw, group, 'REJECT')
                        except Exception:
                            pass
                    raise Problem("回退无法核验，已暂停切换。请断开后重新连接。") from exc
                raise Problem("切换失败，已恢复并核对原订阅、应用规则和各组选点。") from exc
            core.health_delays = delays
            core.selection_note = "已切换并核验五组节点，原有连接继续使用原线路。"

    def connect(self, settings, *, dedicated=True):
        item = self.sources.active
        if self.core or not item:
            raise Problem("请先选择一份订阅。")
        self.engine_root = self.root/'sessions'/str(item['id'])/'engine'
        core = Core(self.engine_root, settings)
        if (any(settings.route_bindings.get(k) not in GROUPS for k in DEFAULT_ROUTE_BINDINGS
                if k not in ('other','domestic')) or settings.route_bindings.get('other') not in (*GROUPS,'DIRECT')):
            raise Problem("原策略组与本机通道不一致，请先在设置中选择内置策略组。")
        try:
            core.start(self.sources.read(item)[1],item['picks'],dedicated=dedicated)
            core.pools.revision = item['blob']
            picks = core.picks()
            initial = not item['picks']
            saved = dict(item['picks'])
            probe = dedicated and any(
                not group_policy(settings,group).get('pinned_node') for group in GROUPS)
            delays = core.delay_map(settings.url) if probe else None
            if delays is not None and not delays:
                raise Problem("所有节点都未通过连通性检查，未启用代理。请更新订阅或检查网络。")
            if delays is not None:
                core.health_delays = dict(delays)
            changed = []
            for group,node in picks.items():
                policy = group_policy(settings, group)
                pin = policy.get('pinned_node')
                areas = policy.get('regions')
                if pin:
                    if pin not in core.nodes:
                        raise Problem("订阅没有已锁定的节点，请使用原订阅解除锁定再切换。")
                    core.choose(group,pin)
                elif delays is not None:
                    healthy = [name for name in core.nodes
                               if name in delays and (not areas or region(name) in areas)]
                    if not healthy:
                        if areas:
                            raise Problem("已选地区没有可用节点："+'、'.join(areas)+"。未启用代理。")
                        raise Problem("所有节点都未通过连通性检查，未启用代理。请更新订阅或检查网络。")
                    chosen=(node if group in saved and node in healthy else
                            min(healthy,key=lambda name:(delays[name],core.nodes.index(name))))
                    core.choose(group,chosen)
                    if chosen!=node:
                        changed.append(group)
                elif areas and region(node) not in areas:
                    candidate = next((n for n in core.nodes if region(n) in areas),None)
                    if candidate:
                        core.choose(group,candidate)
            if delays is not None:
                core.selection_note = (f"已从 {len(delays)} 个可用节点中自动选择" if initial else
                                       f"上次选点失效或越界，已从 {len(delays)} 个可用节点中自动切换" if changed else
                                       "上次选点已验证可用")
            self.sources.remember(core.picks())
            data = core.api.proxies()
            self.core = core
            return core.settings, data
        except BaseException:
            core.close()
            raise

    def take_proxy(self):
        if not self.core or not self.core.owned():
            raise Problem("请先启动本机代理。")
        self.lease.acquire(self.core.port, self._start_guard if self.guard else None)

    def _start_guard(self, tag):
        self._guard_process = _start_guard(tag)
        if not self.core.owned():
            raise Problem("内核已断开，未修改系统代理。")

    def disconnect(self):
        core = self.core
        note = self.lease.release()
        if core:
            try:
                if core.owned() and core.live and not core.live.failed:
                    picks = core.picks()
                    if set(picks) == set(GROUPS):
                        self.sources.remember(picks)
            except Exception:
                note = (note+" 本次节点选择未能保存，已保留上一次选择。").strip()
            finally:
                self.core = None
                core.close()
        return note


def _kernel():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.CreateEventW.argtypes = (wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR)
    kernel.CreateEventW.restype = wt.HANDLE
    kernel.OpenEventW.argtypes = (wt.DWORD, wt.BOOL, wt.LPCWSTR)
    kernel.OpenEventW.restype = wt.HANDLE
    kernel.SetEvent.argtypes = (wt.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wt.HANDLE,wt.DWORD)
    kernel.WaitForSingleObject.restype = wt.DWORD
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    return kernel


def _ready_name(tag):
    return 'Local\\RouteWatch.Ready.'+tag


def _start_guard(tag, *, executable=None, env=None):
    """No WinINet writes until the child holds a handle to this exact process."""
    lib = _kernel()
    event = lib.CreateEventW(None, True, False, _ready_name(tag))
    if not event:
        raise Problem("无法准备异常还原，未更改系统代理。")
    try:
        args = [executable or sys.executable]
        if not executable and not getattr(sys, 'frozen', False):
            args.append(str(Path(__file__).resolve().parent.parent/'routewatch.py'))
        child = subprocess.Popen([*args,'--proxy-guard',str(os.getpid()),tag],stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW,
                                 env=dict(env or os.environ,PYINSTALLER_RESET_ENVIRONMENT='1'))
        for _ in range(150):
            result = lib.WaitForSingleObject(event,100)
            if child.poll() is not None or result not in (0,258):
                break
            if result == 0:
                return child
        raise Problem("异常还原未就绪，未更改系统代理。可使用本机端口。")
    finally:
        lib.CloseHandle(event)


def guard(root, pid, tag):
    """Watch only one generation. A failed OpenProcess is not evidence of exit."""
    lib = _kernel()
    handle = lib.OpenProcess(0x100000,False,pid)
    if not handle:
        return
    lease = Lease(root)
    try:
        if hashlib.sha256(lease.path.read_bytes()).hexdigest() != tag:
            return
        event = lib.OpenEventW(0x0002,False,_ready_name(tag))
        if not event:
            return
        try:
            if lib.WaitForSingleObject(handle,0)!=258 or not lib.SetEvent(event):
                return
        finally:
            lib.CloseHandle(event)
        while hashlib.sha256(lease.path.read_bytes()).hexdigest()==tag:
            result = lib.WaitForSingleObject(handle,1000)
            if result == 0:
                lease.release(expected_tag=tag)
                break
            if result != 258:
                break
    except FileNotFoundError:
        pass
    finally:
        lib.CloseHandle(handle)
