"""Mihomo as an owned child. A subscription is a file provider, never a root config."""
import ctypes
from ctypes import wintypes as wt
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time

import requests
import app_routes
import app_rules
from egress_probe import _loopback_owners
from monitor import Controller, DEFAULT_ROUTE_BINDINGS, Settings
from .sources import Problem, atomic

BASE = Path(__file__).resolve().parent
ROUTES = json.loads((BASE/'assets/routes.json').read_text(encoding='utf8'))
GROUPS = [name for slot, name in DEFAULT_ROUTE_BINDINGS.items() if slot != 'domestic']
PORTS = {'google': 17890, 'codex': 17891, 'claude': 17892, 'muse': 17893}
BINARY = BASE/'bin/mihomo.exe'
if not BINARY.exists() and not getattr(__import__('sys'), 'frozen', False):
    BINARY = BASE.parent/'work/standalone/upstream/mihomo.exe'


def available(port=0):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(('127.0.0.1', port))
        except OSError:
            return 0
        return probe.getsockname()[1]


def make_rules(settings, registry):
    from main import override_script_text
    expected, encoded = [], []
    names = {'ipcidr': 'IP-CIDR', 'domain': 'DOMAIN', 'domainsuffix': 'DOMAIN-SUFFIX',
             'ruleset': 'RULE-SET', 'processname': 'PROCESS-NAME'}
    for kind,key,target in app_routes.expected_rules(override_script_text(settings),registry):
        if kind == 'geosite':
            for domain in ROUTES['domains']['google']:
                expected.append(('domainsuffix', domain, target))
                encoded.append(f'DOMAIN-SUFFIX,{domain},{target}')
            continue
        expected.append((kind, key, target))
        prefix = 'IP-CIDR6' if kind == 'ipcidr' and ':' in key else names[kind]
        encoded.append(f"{prefix},{key},{target}" + (",no-resolve" if kind == 'ipcidr' else ""))
    encoded.extend(rule for rule in ROUTES['rules'] if rule.startswith(
        ('IP-CIDR,10.', 'IP-CIDR,172.', 'IP-CIDR,192.', 'IP-CIDR6,fc', 'DOMAIN-SUFFIX,cn,')))
    encoded.append('MATCH,'+settings.route_bindings['other'])
    return tuple(expected), encoded


def prepare_registry(root):
    app = app_rules.load_registry(root, 1)
    if app:
        if app_rules.changes(root, app, app, repair=True):
            raise Problem("应用分流文件有改动，请先恢复原始规则。")
        return app
    app = app_rules.Registry.new(1)
    batch = app_rules.FileBatch()
    try:
        for name,path,old,data,count in app_rules.changes(root,app,None):
            path.parent.mkdir(parents=True, exist_ok=True)
            batch.write(path, old, data)
        batch.commit(root,app,None)
    except Exception:
        batch.undo()
        raise
    return app


def protect(process):
    """A closing job handle kills only our direct child, even after a parent crash."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.SetInformationJobObject.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on Win64. LimitFlags at offset 16.
    limits = (ctypes.c_uint32 * 36)()
    limits[4] = 0x2000
    if not (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, int(process._handle))):
        code = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(code)
    return lambda: kernel.CloseHandle(job)


class Core:
    def __init__(self, root, settings=None):
        self.root = Path(root)
        self.settings = settings or Settings()
        self.child = self.job = None
        self.api = None
        self.port = self.control = 0
        self.listeners = []
        self.expected = ()
        self.nodes = ()

    def alive(self):
        return self.child is not None and self.child.poll() is None

    def owned(self):
        if not self.alive():
            return False
        ports = {self.control, self.port} - {0}
        owners = _loopback_owners(ports)
        return all(owners.get(p) == self.child.pid for p in ports)

    def configure(self, probe, dedicated):
        self.control = available()
        if not self.control:
            raise Problem("本机无可用的控制端口。")
        secret = secrets.token_urlsafe(32)
        self.settings = replace(self.settings, api=f'http://127.0.0.1:{self.control}', secret=secret,
                                group=self.settings.group if self.settings.group in GROUPS else GROUPS[0],
                                auto_check_update=False)
        self.api = Controller(self.settings)
        config = {'mode':'rule','ipv6':True,'allow-lan':False,'bind-address':'127.0.0.1','log-level':'error',
                  'external-controller':f'127.0.0.1:{self.control}', 'secret':secret,
                  'profile':{'store-selected':False}, 'find-process-mode':'off',
                  'proxy-providers':{'nodes':{'type':'file','path':'./nodes.yaml',
                                              'exclude-type':'direct|reject|reject-drop|pass|dns|compatible',
                                              'health-check':{'enable':False}}},
                  'proxy-groups':[{'name':group,'type':'select','use':['nodes']} for group in GROUPS],
                  'rules':['MATCH,REJECT']}
        if probe:
            return config
        self.port = available(17899) or available()
        if not self.port or self.port == self.control:
            raise Problem("本机代理端口被占用，请重试。")
        app = prepare_registry(self.root)
        self.expected, config['rules'] = make_rules(self.settings,app)
        config['mixed-port'] = self.port
        # Keep the DNS resolver internal. An explicitly enabled TUN needs a
        # DNS handler even when no DNS service is bound to a LAN port.
        config['dns'] = {'enable':True,'listen':'','enhanced-mode':'fake-ip','ipv6':False}
        config['tun'] = {'enable':False,'auto-route':True,'auto-detect-interface':True,
                         'dns-hijack':['any:53','tcp://any:53']}
        config['find-process-mode'] = 'strict'
        config['rule-providers'] = {name:{'type':'file','behavior':'classical','format':'text','path':'./'+path}
                                    for name,path in app.paths().items()}
        slots = self.settings.route_bindings
        for slot,port in PORTS.items():
            if not dedicated or not available(port) or port in (self.control,self.port):
                continue
            entry = {'name':'antigravity' if slot=='google' else slot,'type':'http',
                     'listen':'127.0.0.1','port':port,'allow-lan':False}
            if slot == 'codex':
                entry['rule'] = 'codex-routing'
                config['sub-rules'] = {'codex-routing':
                    [f'DOMAIN-SUFFIX,{host},DIRECT' for host in self.settings.domestic_domains] +
                    [f'DOMAIN-SUFFIX,{host},{slots["codex"]}' for host in self.settings.codex_domains] +
                    [f'DOMAIN-SUFFIX,{host},{slots["google"]}' for host in ROUTES['domains']['google']] +
                    ['MATCH,'+slots['codex']]}
            else:
                entry['proxy'] = slots[slot]
            self.listeners.append(entry)
        config['listeners'] = self.listeners
        return config

    def start(self, raw, picks=None, *, probe=False, dedicated=True):
        if self.child is not None:
            raise Problem("请先断开当前内核。")
        self.root.mkdir(parents=True, exist_ok=True)
        cfg = self.configure(probe, dedicated)
        try:
            atomic(self.root / 'nodes.yaml',raw)
            atomic(self.root / 'config.yaml',json.dumps(cfg,ensure_ascii=False).encode())
            self.child = subprocess.Popen([BINARY,'-d',self.root,'-f',self.root/'config.yaml'],cwd=self.root,
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.job = protect(self.child)
            deadline = time.monotonic()+9
            waiting = 0
            while self.alive() and time.monotonic() < deadline:
                if self.owned():
                    try:
                        groups = self.api.proxies()
                        members = groups[GROUPS[0]]['all']
                        acceptable = tuple(dict.fromkeys(n for n in members if n not in
                            {'COMPATIBLE','DIRECT','GLOBAL','REJECT','REJECT-DROP','PASS',*GROUPS}))
                        if acceptable and all(groups[k]['all']==members for k in GROUPS):
                            self.nodes = acceptable
                            break
                        waiting += 1
                        if waiting >= 12:
                            break
                    except (requests.RequestException, KeyError, ValueError):
                        pass
                time.sleep(.085)
            if not self.nodes:
                raise Problem("未能加载有效节点。请选择带 proxies 的 Clash 订阅或节点列表。")
            if not probe:
                initial=next((node for node in self.nodes if not any(word in node for word in
                    ("剩余流量","过期时间","到期时间","距离下次","重置时间","套餐到期","官网地址","订阅到期"))),self.nodes[0])
                for group in GROUPS:
                    name = (picks or {}).get(group, initial)
                    self.choose(group,name)
                app_routes._check_order(self.state(), self.api.raw_rules())
                owners = _loopback_owners(set(PORTS.values()))
                self.listeners = [i for i in self.listeners if owners.get(i['port']) == self.child.pid]
            return self
        except BaseException:
            self.close()
            raise

    def choose(self, group, node):
        if node not in self.nodes or group not in GROUPS or not self.owned():
            raise Problem("所选节点或本机内核不可用，已停止切换。")
        Controller(replace(self.settings,group=group)).switch(node)
        if self.api.proxies()[group].get('now') != node:
            raise Problem("控制器没有确认切换，请重试。")

    def picks(self):
        if not self.owned():
            raise Problem("内核已断开。")
        groups = self.api.proxies()
        return {k:groups[k]['now'] for k in GROUPS if groups[k].get('now') in self.nodes}

    def state(self):
        if not self.owned() or not self.expected:
            raise app_rules.AppRuleError("请先在「连接与订阅」启动本机内核。")
        registry = app_rules.load_registry(self.root,1)
        if not registry:
            raise app_rules.AppRuleError("本机应用分流记录丢失。")
        return app_routes.AppState((1,'independent',1,1), (self.child.pid,),
                    app_routes._signature(self.settings.api,self.settings.secret),
                    hashlib.sha256(repr(self.expected).encode()).hexdigest(),'strict',registry,self.expected)

    def clear_runtime(self):
        # atomic() can leave its staging file if the process was killed.
        for path in self.root.glob(".routewatch-*"):
            if path.is_file():
                path.unlink(missing_ok=True)
        for name in ('config.yaml','nodes.yaml','cache.db'):
            (self.root/name).unlink(missing_ok=True)

    def close(self):
        try:
            if self.alive():
                self.child.terminate()
                try:
                    self.child.wait(4)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait(4)
        finally:
            if self.job:
                self.job()
            self.job = self.child = None
            self.clear_runtime()


def inspect(raw, root):
    with tempfile.TemporaryDirectory(prefix='inspect-',dir=root) as directory:
        core = Core(Path(directory))
        try:
            return core.start(raw,probe=True).nodes
        finally:
            core.close()
