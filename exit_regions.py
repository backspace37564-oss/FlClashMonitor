"""Opt-in exit-country measurements. Do not record addresses, endpoints or credentials."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
import threading
import time

import requests

from standalone.sources import Problem, atomic, seal
from monitor import NAMES, local_controller_port, measured_area

TTL = 24 * 3600
ENDPOINT = 'https://www.cloudflare.com/cdn-cgi/trace'
UNKNOWN = '未识别'


def location(body):
    if len(body) > 4096:
        return None
    values = [row[4:] for row in body.splitlines() if row.startswith(b'loc=')]
    if len(values) != 1 or not re.fullmatch(b'[A-Z]{2}',values[0]):
        return None
    code = values[0].decode('ascii')
    return None if code in ('XX','ZZ','T1') else code


def country(code):
    return NAMES.get(code, {'CN':'中国大陆','CH':'瑞士','IT':'意大利','ES':'西班牙','TR':'土耳其',
                            'MY':'马来西亚','TH':'泰国','PH':'菲律宾','VN':'越南','AR':'阿根廷',
                            'NZ':'新西兰','ZA':'南非','SE':'瑞典','NO':'挪威','AT':'奥地利',
                            'FI':'芬兰','DK':'丹麦','BE':'比利时','PT':'葡萄牙','IL':'以色列',
                            'CZ':'捷克','HU':'匈牙利','GR':'希腊','IS':'冰岛'}.get(code,code))


def digest(*parts):
    return sha256(json.dumps(parts,ensure_ascii=True,separators=(',',':')).encode()).hexdigest()


def local_key(item):
    return digest('local', item['id'], item['blob'])


class Book:
    def __init__(self,folder):
        self.path = Path(folder)/'exit-regions.bin'
        self.entries = {}
        try:
            if self.path.stat().st_size > 4*1024*1024:
                return
            raw = json.loads(seal(self.path.read_bytes(),decrypt=True))
            now = time.time()
            for k,v in raw.items():
                if (re.fullmatch('[a-f0-9]{64}',k) and isinstance(v,list) and len(v)==2
                        and isinstance(v[0],str) and re.fullmatch('[A-Z]{2}|-',v[0])
                        and type(v[1]) is int and 0 <= now-v[1] < TTL):
                    self.entries[k] = tuple(v)
        except (Problem,ValueError,TypeError,AttributeError,OSError):
            pass

    def put(self, outcomes):
        now = int(time.time())
        items = {k:v for k,v in self.entries.items() if 0<=now-v[1]<TTL}
        for key,code in outcomes.items():
            if code or key not in items:
                items[key] = (code or '-',now)
        if len(items)>24000:
            items = dict(sorted(items.items(),key=lambda x:x[1][1])[-24000:])
        atomic(self.path,seal(json.dumps(items,separators=(',',':')).encode()))
        self.entries = items

    def get(self, source, name):
        if not self.entries or not source:
            return None
        val = self.entries.get(digest(source,name))
        if val and 0<=time.time()-val[1]<TTL:
            return (country(val[0]) if val[0]!='-' else UNKNOWN,val[1]+TTL)
        return None


def local_reader(store, *, replacement=None, share=True, groups=None):
    """Read by physical token. Borrow only from a verified copy, never write it back."""
    from standalone.policy_scope import staged_groups
    from standalone.probe_copies import copy_key, copy_sets

    book = getattr(store, 'areas', None)
    if not getattr(book, 'entries', None):
        return lambda token: None
    items = {p['id']: p for p in store.items}
    if replacement:
        item, _ = replacement
        items[item['id']] = item
    keys = {i: local_key(p) for i, p in items.items()}

    def direct(token):
        return book.get(keys.get(token[0]), token[1])

    if not share:
        return direct
    if groups is None:
        groups = staged_groups(store, replacement)
    borrowed = {}
    for owner, peers in copy_sets(groups):
        # A visual folder, source owner or matching caption is not a tunnel identity.
        if any(copy_key(groups, token) != owner or token[0] not in keys for token in peers):
            continue
        readings = {token: {'_exit': direct(token)} for token in peers}
        valid = {t: row['_exit'] for t, row in readings.items() if measured_area(t, readings)}
        if len({v[0] for v in valid.values()}) != 1:
            continue  # No positive reading or conflicting countries: retain only direct evidence.
        latest = max(valid.values(), key=lambda v: v[1])
        for token in readings.keys() - valid.keys():
            borrowed[token] = latest

    def read(token):
        own = direct(token)
        if token not in borrowed or measured_area(token, {token:{'_exit':own}}):
            return own
        return borrowed[token]

    return read


def selection(store, origins=None, *, groups=None):
    """Return a public-name view, scoped to each original source and encrypted revision."""
    if not getattr(getattr(store,'areas',None),'entries',None):
        return {}
    from standalone.poolset import outline
    if origins is None:
        if not store.selected:
            return {}
        try:
            origins = outline(store.items,store.selected,store.mix.get('excluded',{}))[1]
        except Problem:
            return {}
    read = local_reader(store, groups=groups)
    return {n:{'_exit':v} for n,token in origins.items() if (v:=read(token))}


def target_areas(store, target, raw):
    if not getattr(getattr(store,'areas',None),'entries',None):
        return {}
    if not isinstance(raw,list):
        replacement = (target, raw) if target not in store.items else None
        read = local_reader(store, replacement=replacement)
        return {n:{'_exit':v} for n in target.get('names',()) if (v:=read((target['id'], n)))}
    from standalone.poolset import source_label
    # A newly downloaded revision cannot inherit a replaced source's measurements.
    sources = {source_label(item):item for item in store.items}
    staged = target.get('_area_replacement')
    if staged:
        sources[source_label(staged)] = staged
    origins = {}
    replacement = None
    share = True
    for label, names, packet in raw:
        item = sources.get(label)
        if item and store.read(item)[1] == packet:
            if item is staged:
                replacement = item, packet
            origins.update({n:(item['id'], original) for n,original in names.items()})
        else:
            share = False  # Unverified packet: old relationships may no longer hold.
    read = local_reader(store, replacement=replacement, share=share)
    return {n:{'_exit':v} for n,token in origins.items() if (v:=read(token))}


def annotate(data, mapping):
    for name,meta in data.items():
        meta.pop('_exit',None)
        if name in mapping:
            meta['_exit'] = mapping[name]['_exit']
    return data


def trace(core, group, port, name):
    from egress_probe import _loopback_owners
    try:
        core.choose(group,name)
        if (not core.owned() or _loopback_owners({port}).get(port)!=core.child.pid
                or core.picks().get(group)!=name):
            return None
        with requests.Session() as sess:
            sess.trust_env = False
            with sess.get(ENDPOINT,proxies={'https':f'http://127.0.0.1:{port}'},
                          timeout=(4,6),headers={'Connection':'close','Accept-Encoding':'identity'},
                          allow_redirects=False,stream=True) as reply:
                if reply.status_code != 200:
                    return None
                result = location(reply.raw.read(4097))
        if (core.owned() and core.picks().get(group)==name
                and _loopback_owners({port}).get(port)==core.child.pid):
            return result
    except Exception:
        # Do not propagate errors with host, IP or proxy details.
        pass
    return None


def scan_raw(folder, raw, names, stop, report):
    """One private in-memory selector per lane. No reconfiguration of a running client."""
    from dataclasses import replace
    from standalone.engine import Core, GROUPS, available, Controller as ProbeController
    class PrivateCore(Core):
        def choose(self, group, node):
            # This disposable process has no active provider bank. Keep the raw
            # selector write here, never as a fallback for a detached live client.
            if (stop.is_set() or node not in self.nodes or self.live is not None
                    or self.pools is not None or self.api.owner is not None
                    or not any(item['proxy'] == group for item in self.listeners)
                    or not self.owned()):
                raise Problem('地区检测通道未就绪。')
            ProbeController(replace(self.settings, group=group)).switch(node)
            # trace() checks both the selection and listener PID before and after HTTPS.

        def configure(self, probe, dedicated):
            config = super().configure(True,False)
            self.api.area_book = None  # The isolated probe is never the active FlClash client.
            used = {0,self.control}
            for group in GROUPS[:min(4,len(names))]:
                port = available()
                if port in used:
                    continue
                used.add(port)
                self.listeners.append(dict(name='check'+str(port),type='http',port=port,
                                           listen='127.0.0.1',proxy=group))
            if not self.listeners:
                raise Problem('无可用临时端口。')
            config['listeners'] = self.listeners
            return config
    if not names or stop.is_set():
        return
    with tempfile.TemporaryDirectory(prefix='inspect-',dir=folder) as directory:
        core = PrivateCore(Path(directory))
        try:
            core.start(raw,probe=True)
            lanes = core.listeners
            valid = set(core.nodes)
            def run(i):
                entry = lanes[i]
                for name in names[i::len(lanes)]:
                    if stop.is_set():
                        return
                    code = trace(core,entry['proxy'],entry['port'],name) if name in valid else None
                    report(name,code)
            with ThreadPoolExecutor(max_workers=len(lanes)) as threads:
                list(threads.map(run,range(len(lanes))))
        finally:
            core.close()


def classic_catalog(settings):
    """Map running provider IDs to confirmed, read-only source snapshots."""
    import flclash_setup
    from subscription_summary import _profile_id
    from standalone import flcache
    port = local_controller_port(settings.api)
    if not port or not settings.secret:
        return {}
    root = flclash_setup.find_client_root()
    active = _profile_id(settings,root,port)
    if active is None:
        return {}
    result = {}
    for opt in flcache.repair_choices():
        if opt.identity == active:
            label = opt.provider_name if isinstance(opt, flcache.FileSnapshot) else 'default'
            if not label:
                continue
            if isinstance(opt, flcache.FileSnapshot) and label == 'default':
                result[label] = None
                continue
            if label not in result:
                result[label] = opt
            else:
                result[label] = None
    if _profile_id(settings,root,port)!=active:
        return {}
    return {k:v for k,v in result.items() if v}


def classic_key(opt):
    return digest('classic',opt.signature.hex())


class ClassicBook(Book):
    """Invalidate on profile, settings, subscription or local provider metadata changes."""
    def __init__(self, folder):
        super().__init__(folder)
        self.last = None
        self.lock = threading.Lock()

    def apply(self, settings, data):
        for row in data.values():
            row.pop('_exit',None)
        if not self.entries or not local_controller_port(settings.api) or not settings.secret:
            return
        import flclash_setup
        try:
            with self.lock:
                root = flclash_setup.find_client_root()
                def stamp(path):
                    st = path.stat()
                    return st.st_ino,st.st_size,st.st_mtime_ns
                context = (settings.api,digest(settings.secret),root,stamp(root/'shared_preferences.json'),
                           stamp(root/'config.yaml'))
                old = self.last
                if (old and context==old[0] and time.monotonic()-old[1]<15
                        and all(stamp(p)==v for p,v in old[3].items())):
                    keys = old[2]
                else:
                    records = classic_catalog(settings)
                    keys = {k:classic_key(o) for k,o in records.items()}
                    paths = {o.path(root) for o in records.values()}
                    self.last = context,time.monotonic(),keys,{p:stamp(p) for p in paths}
            for name, row in data.items():
                key = keys.get(row.get('provider-name') or 'default')
                if key and (value:=self.get(key,name)):
                    row['_exit'] = value
        except Exception:
            self.last = None  # A bad optional cache must not make the controller unavailable.


class Scan:
    def __init__(self, pane, folder):
        self.pane = pane
        self.book = Book(folder) if pane.local else ClassicBook(folder)
        self.stop = None
        self.progress = ''
        if pane.local:
            pane.app.backend.sources.areas = self.book
        else:
            from monitor import Controller
            Controller.area_book = self.book

    def context(self):
        pane, app = self.pane, self.pane.app
        if pane.local:
            return tuple((p['id'],p['blob']) for p in app.backend.sources.items)
        return (app.s.api,digest(app.s.secret),getattr(app,'_subscription_identity',None),
                getattr(app,'quality_signature',None),getattr(app,'_probe_epoch',None))

    def press(self):
        from tkinter import messagebox
        pane, app = self.pane, self.pane.app
        if self.stop:
            self.stop.set()
            pane.tell('正在停止识别…')
            return
        if (pane.probe.job or getattr(app,'local_task',None) or app.downloading_update
                or app._restore_blocked() or (not pane.local and app.connection_stale)):
            pane.tell('请先等待连接、测速或订阅操作完成。')
            return
        if not pane.shown:
            pane.tell('没有可识别的节点，请先清空筛选。')
            return
        sources = {}
        for key,name in pane.shown:
            src = key if pane.local else app.data.get(name,{}).get('provider-name') or 'default'
            sources.setdefault(src,[]).append(name)
        revision = self.context()
        total = sum(map(len,sources.values()))
        if not messagebox.askyesno('识别实际出口地区',
                f'从本机缓存逐条测试当前显示的 {total} 个节点，向 Cloudflare 发送 HTTPS 请求。'
                '对方会看到出口 IP，本机只保存地区结果 24 小时。\n\n'
                '不改当前策略组或系统代理。测试会消耗少量流量，WireGuard 重复连接可能影响现有会话。'
                '实测地区将用于筛选和后续自动换点。识别失败保留有效实测，没有实测时按名称暂选（≈）。继续吗？',
                parent=app.root,default='no'):
            return
        if self.context()!=revision or app.closing or self.stop or getattr(app,'local_task',None):
            pane.tell('订阅或连接已变化，请重新识别。')
            return
        flag = self.stop = threading.Event()
        pane.geo_btn.set_text('停止识别')
        self.progress = f'识别出口 0/{total}'
        pane.hint.configure(text=self.progress)
        store = app.backend.sources if pane.local else None
        items = {p['id']:dict(p) for p in store.items} if store else {}
        events, settings = app.events, app.s
        folder = self.book.path.parent
        def work():
            from standalone import flcache
            counts = [0]
            outcomes = {}
            lock = threading.Lock()
            try:
                folder.mkdir(parents=True,exist_ok=True)
                catalog = {} if store else classic_catalog(settings)
                for src,names in sources.items():
                    if flag.is_set():
                        break
                    try:
                        if store:
                            item = items[src]
                            key,raw = local_key(item),store.read(item)[1]
                        else:
                            opt = catalog[src]
                            key,raw = classic_key(opt),flcache.read(opt)[2]
                        def report(name,code):
                            with lock:
                                outcomes[digest(key,name)] = code
                                counts[0] += 1
                                events.put(('exit_geo',flag,'progress',counts[0],total))
                        scan_raw(folder,raw,names,flag,report)
                    except Exception:
                        # The missing source may have been removed after the confirmation.
                        # Do not overwrite locations when its revision cannot be established.
                        continue
                if not store and catalog!=classic_catalog(settings):
                    outcomes.clear()
            except Exception:
                outcomes.clear()
            finally:
                events.put(('exit_geo',flag,'done',revision,outcomes,total))
        threading.Thread(target=work,name='exit-regions',daemon=True).start()

    def finish(self, flag, kind, *args):
        if self.stop is not flag:
            return
        pane,app = self.pane,self.pane.app
        if kind=='progress':
            self.progress = f'识别出口 {args[0]}/{args[1]}'
            pane.hint.configure(text=self.progress)
            return
        self.stop = None
        self.progress = ''
        pane.geo_btn.set_text('识别地区')
        revision,outcomes,total = args
        if flag.is_set() or revision!=self.context() or getattr(app,'local_task',None):
            pane.tell('识别已取消或来源已变化，本次未写入。')
            return
        if not outcomes:
            pane.tell('未找到匹配的本机缓存，请先修复订阅或刷新来源。')
            return
        try:
            self.book.put(outcomes)
        except (Problem,OSError,ValueError):
            pane.tell('无法保存地区，请检查本机存储权限。')
            return
        if pane.local:
            data = selection(app.backend.sources)
            if app.backend.core:
                app.backend.core.exit_map = data
            annotate(app.data,data)
            app.group_plan.edit_stamp = None
        else:
            self.book.last = None
            self.book.apply(app.s,app.data)
        ok = sum(bool(v) for v in outcomes.values())
        text = f'实测成功 {ok}/{total} · ≈ 名称推测'
        if ok != total:
            text = f'成功 {ok}/{total}，未成功 {total-ok} 个 · 请检查线路或刷新缓存后重试'
        pane.refresh(message=text)
        if app.data and app.s.group in app.data:
            app.render()
        if app.active_page == 5:
            app._refresh_home()
        if pane.local and app.active_page==0:
            app._present_groups()
        app.status.set(text)
