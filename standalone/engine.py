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
from urllib.parse import quote, unquote

import requests
import app_routes
import app_rules
from egress_probe import _loopback_owners
from monitor import (Controller, DEFAULT_ROUTE_BINDINGS, Settings, _pool_areas, region,
                     controller_backoff,
                     retry_after_seconds, valid_snapshot_name)
from .live import CONNECTIONS, LiveRules, Pools, PREFIX, HEALTH, ProviderPending
from .policy_scope import connection_policy
from .sources import Problem, atomic

BASE = Path(__file__).resolve().parent
ROUTES = json.loads((BASE/'assets/routes.json').read_text(encoding='utf8'))
GROUPS = [name for slot, name in DEFAULT_ROUTE_BINDINGS.items() if slot != 'domestic']
PORTS = {'google': 17890, 'codex': 17891, 'claude': 17892, 'muse': 17893}
BIND_HINTS = ("only one usage of each socket address", "address already in use", "winerror 10048",
              "通常每个套接字地址", "bind: permission denied")
DNS_NAMESERVERS = ('https://doh.pub/dns-query', 'https://dns.alidns.com/dns-query')
DNS_DEFAULT_NAMESERVERS = ('223.5.5.5', '223.6.6.6', '119.29.29.29', '1.0.0.1')
DNS_FAKE_IP_FILTER = ('dns.msftncsi.com', 'www.msftncsi.com', 'www.msftconnecttest.com')


def baseline_dns():
    """FlClash-compatible DNS baseline for a profile that carries no DNS block."""
    return {'enable':True,'listen':'','enhanced-mode':'fake-ip','ipv6':False,
            'nameserver':list(DNS_NAMESERVERS),
            'default-nameserver':list(DNS_DEFAULT_NAMESERVERS),
            'fake-ip-filter':list(DNS_FAKE_IP_FILTER),
            'fake-ip-filter-mode':'blacklist','cache-max-size':4096}


class PortBindProblem(Problem):
    """A local listener could not bind; safe to retry with new ports."""


class LocalController(Controller):
    """Controller snapshot for our private core whose nodes live in a provider."""
    independent_controller = True

    @property
    def owner(self):
        return CONNECTIONS.get((self.s.api, self.s.secret))

    def request(self, method, path, **kwargs):
        core = self.owner
        if core and method == 'GET' and path.startswith('/proxies/') and path.endswith('/delay'):
            name = unquote(path[len('/proxies/'):-len('/delay')])
            if name in core.nodes:
                bank = core.pools.bank
                key, wire = core.pools.wire(bank, name)
                path = '/providers/proxies/'+key+'/'+quote(wire,safe='')+'/healthcheck'
        return super().request(method, path, **kwargs)

    def patch_configs(self, payload):
        core = self.owner
        enabling = core and (payload.get('tun') or {}).get('enable') is True
        if enabling:
            from . import windows_tun
            if not windows_tun.elevated():
                raise ValueError('启用独立 TUN 需要管理员权限，请点 TUN 开关申请授权。')
            if windows_tun.other_tun():
                raise ValueError(windows_tun.CONFLICT)
        data = super().patch_configs(payload)
        if enabling and (data.get('tun') or {}).get('enable') is not True:
            # Read again only. A second PATCH could undo another change.
            for pause in (.15,.35,.55):
                if self.owner is not core or not core.owned():
                    raise ValueError('本机连接已变化，请重新检查 TUN 状态。')
                time.sleep(pause)
                data = self.configs()
                if (data.get('tun') or {}).get('enable') is True:
                    return data
            raise ValueError(windows_tun.failure_message(core.root))
        return data

    def delay_result(self, name, *, url=None, timeout_ms=None, expected=None):
        if self.owner and timeout_ms is None:
            timeout_ms = max(6500,self.s.threshold)
        return super().delay_result(name,url=url,timeout_ms=timeout_ms,expected=expected)

    def group_delay(self, group, **kwargs):
        core = self.owner
        if not core or group not in GROUPS:
            return super().group_delay(group, **kwargs)
        bank = core.pools.bank
        if core.pools.layouts.get(bank):
            # The native group includes unchecked nodes. Use per-member probes.
            raise ValueError("按勾选范围逐个测速")
        rows = super().group_delay(HEALTH[bank], **kwargs)
        return {k[len(PREFIX[bank]):]:v for k,v in rows.items() if k.startswith(PREFIX[bank])}

    def switch(self, name):
        core = self.owner
        if not core:
            return super().switch(name)
        with core.live.lock:
            core.pools.choose(self.s.group, name)

    def raw_rules(self):
        return self.owner.live.rows() if self.owner else super().raw_rules()

    def rule_providers(self):
        return self.owner.live.providers() if self.owner else super().rule_providers()

    def refresh_rule_provider(self, name):
        if not self.owner:
            return super().refresh_rule_provider(name)
        live = self.owner.live
        with live.lock:
            if name not in live.files or not live.core.owned():
                raise ValueError('当前订阅不包含该应用规则。')
            live.mirror(name)

    def proxies(self):
        core = self.owner
        if not core:
            return super().proxies()
        with core.live.lock:
            data = self._monitor_snapshot()
            providers = self.request('GET', '/providers/proxies', timeout=3).json()['providers']
            from exit_regions import annotate
            return annotate(core.pools.present(data, providers, valid_snapshot_name),
                            getattr(core,'exit_map',{}))


def install_local_controller():
    """Only independent mode translates bank-prefixed provider names."""
    import main
    import monitor
    import egress_probe
    import flclash_setup
    for module in (monitor, main, egress_probe, flclash_setup):
        if hasattr(module, 'Controller'):
            module.Controller = LocalController


def _bind_failure(log, ports):
    text = (log or "").lower()
    return any(hint in text for hint in BIND_HINTS) and any(
        marker in text for marker in (*map(str, ports), "bind", "listen"))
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


def startup_preference(policy, nodes, saved, initial, areas_map=None):
    """Choose only a valid first selector; a stale preference is not a lock."""
    pin = policy.get('pinned_node')
    if pin:
        if pin not in nodes:
            raise Problem("订阅没有已锁定的节点，请在「策略组」核对锁定或恢复原订阅。")
        return pin
    areas = _pool_areas(policy)
    if saved in nodes and (not areas or region(saved,areas_map) in areas):
        return saved
    if not areas or region(initial,areas_map) in areas:
        return initial
    match = next((name for name in nodes if region(name,areas_map) in areas), None)
    if match is None:
        raise Problem("勾选的节点中没有" + "、".join(areas) + "线路。请到「策略组」调整地区或补选节点。")
    return match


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
        self.selection_note = ''
        self.exit_map = {}
        self.health_delays = {}
        self.live = self.pools = None

    def alive(self):
        return self.child is not None and self.child.poll() is None

    def owned(self, *, distinguish_failure=False):
        child = self.child
        if not child or child.poll() is not None or not self.control:
            return False
        ports = {self.control, self.port} - {0}
        try:
            owners = _loopback_owners(ports, distinguish_failure=True)
        except OSError:
            owners = None
        if self.child is not child or child.poll() is not None:
            return False
        if owners is not None and any(
                p not in owners or owners[p] not in (None, child.pid) for p in ports):
            return False
        if owners is None or any(owners[p] is None for p in ports):
            return None if distinguish_failure else False
        return True

    def configure(self, probe, dedicated):
        self.listeners = []
        self.control = available()
        if not self.control:
            raise Problem("本机无可用的控制端口。")
        secret = secrets.token_urlsafe(32)
        self.settings = replace(self.settings, api=f'http://127.0.0.1:{self.control}', secret=secret,
                                group=self.settings.group if self.settings.group in GROUPS else GROUPS[0])
        self.api = LocalController(self.settings)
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
        # Port FlClash's baseline: profiles without their own DNS still get
        # resolvable public DoH servers, local bootstrap addresses and the
        # Microsoft connectivity probes exempted from fake-IP.
        config['dns'] = baseline_dns()
        config['tun'] = {'enable':False,'device':'RouteWatch','stack':'mixed',
                         'auto-route':True,'auto-detect-interface':True,
                         'dns-hijack':['any:53','tcp://any:53']}
        config['find-process-mode'] = 'strict'
        self.pools = Pools(self, config)
        slots = self.settings.route_bindings
        for slot,port in PORTS.items():
            if not dedicated or not available(port) or port in (self.control,self.port):
                continue
            entry = {'name':'antigravity' if slot=='google' else slot,'type':'http',
                     'listen':'127.0.0.1','port':port,'allow-lan':False}
            if slot == 'codex':
                entry['rule'] = 'codex-routing'
            else:
                entry['proxy'] = slots[slot]
            self.listeners.append(entry)
        config['listeners'] = [dict(entry) for entry in self.listeners]
        self.live = LiveRules(self, config, app, make_rules, ROUTES['domains']['google'])
        CONNECTIONS[(self.settings.api, self.settings.secret)] = self
        return config

    def _start_once(self, raw, picks, *, probe, dedicated, check_selection=None):
        cfg = self.configure(probe, dedicated)
        if probe:
            atomic(self.root / 'nodes.yaml', raw)
        else:
            self.pools.write('nodes', raw, refresh=False)
        atomic(self.root / 'config.yaml', json.dumps(cfg, ensure_ascii=False).encode())
        log_path = self.root / 'mihomo.log'
        with log_path.open('ab') as log:
            self.child = subprocess.Popen([BINARY, '-d', self.root, '-f', self.root/'config.yaml'],
                    cwd=self.root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW)
        self.job = protect(self.child)
        deadline = time.monotonic() + 9
        waiting = 0
        while self.alive() and time.monotonic() < deadline:
            if self.owned():
                try:
                    groups = self.api.proxies()
                    members = groups[GROUPS[0]]['all']
                    acceptable = tuple(dict.fromkeys(n for n in members if n not in
                        {'COMPATIBLE', 'DIRECT', 'GLOBAL', 'REJECT', 'REJECT-DROP', 'PASS', *GROUPS}))
                    if acceptable and all(groups[k]['all'] == members for k in GROUPS):
                        self.nodes = acceptable
                        break
                    waiting += 1
                    if waiting >= 12:
                        break
                except (requests.RequestException, KeyError, ValueError, ProviderPending):
                    # /proxies may be ready before the file provider or one
                    # of its selectors. Wait within the original startup budget.
                    pass
            time.sleep(.085)
        if not self.nodes:
            try:
                detail = log_path.read_bytes()[-8192:].decode('utf-8', 'replace')
            except OSError:
                detail = ''
            if _bind_failure(detail, (self.control, self.port)):
                raise PortBindProblem("本机控制端口或代理端口被其他程序占用，已停止启动。")
            raise Problem("未能加载有效节点。请选择带 proxies 的 Clash 订阅或节点列表。")
        if not probe:
            initial = next((node for node in self.nodes if not any(word in node for word in
                ("剩余流量", "过期时间", "到期时间", "距离下次", "重置时间", "套餐到期", "官网地址", "订阅到期"))), self.nodes[0])
            planned = {}
            for group in GROUPS:
                saved = (picks or {}).get(group)
                policy = connection_policy(self.settings, group, saved, self.nodes, self.exit_map)
                planned[group] = startup_preference(policy, self.nodes, saved, initial, self.exit_map)
            for group, name in planned.items():
                if check_selection:
                    check_selection()
                self.choose(group, name)
            app_routes._check_order(self.state(), self.api.raw_rules())
            owners = _loopback_owners(set(PORTS.values()))
            self.listeners = [i for i in self.listeners if owners.get(i['port']) == self.child.pid]

    def start(self, raw, picks=None, *, probe=False, dedicated=True, check_selection=None):
        if self.child is not None:
            raise Problem("请先断开当前内核。")
        self.root.mkdir(parents=True, exist_ok=True)
        last_bind = None
        for attempt in range(3):
            try:
                self._start_once(raw, picks, probe=probe, dedicated=dedicated, check_selection=check_selection)
                return self
            except PortBindProblem as exc:
                last_bind = exc
                # Only a confirmed listener race earns a fresh port. Every
                # other startup error stops here without touching other processes.
                self.close()
                self.listeners = []
                if attempt < 2:
                    time.sleep(.2 * (attempt + 1))
            except BaseException:
                self.close()
                raise
        raise last_bind

    def delay_map(self, url, *, timeout_ms=6500, bank=None, names=None):
        """Return a positive latency map for provider nodes through this core."""
        if not self.owned() or not self.nodes:
            raise Problem("本机内核未就绪，无法检测节点。")
        if self.pools and self.pools.layouts.get(bank or self.pools.bank):
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
            from itertools import islice
            chosen = bank or self.pools.bank
            retry = controller_backoff(self.settings, 'health')
            if retry:
                raise Problem(f'内核限流，请在 {retry} 秒后重试。', status=429, retry_after=retry)

            def probe(name):
                key, wire = self.pools.wire(chosen, name)
                path = '/providers/proxies/'+key+'/'+quote(wire,safe='')+'/healthcheck'
                try:
                    response = self.api.request('GET', path, params={'url':url, 'timeout':timeout_ms},
                                                timeout=(2, timeout_ms/1000+2), allow_error=True)
                    status = response.status_code
                    if status in (503, 504):
                        return None
                    if status == 429:
                        seconds = retry_after_seconds(getattr(response, 'headers', {})) or 60
                        retry = controller_backoff(self.settings, 'health', seconds)
                        raise Problem(f'内核限流，请在 {retry} 秒后重试。', status=429, retry_after=retry)
                    if status != 200:
                        raise Problem(f'内核健康检查返回 HTTP {status}，已取消本次操作。', status=status)
                    value = response.json()['delay']
                except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                    raise Problem('内核健康检查未完成，请检查连接后重试。') from exc
                if type(value) is not int or value < 0:
                    raise Problem('内核返回的延迟无效，已取消本次操作。')
                return (name, value) if value else None

            remaining = iter(self.nodes if names is None else names)
            delays = {}
            with ThreadPoolExecutor(max_workers=6) as executor:
                pending = {executor.submit(probe, n) for n in islice(remaining, 6)}
                while pending:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        row = future.result()
                        if row:
                            delays[row[0]] = row[1]
                    pending.update(executor.submit(probe, n) for n in islice(remaining, len(done)))
            return delays
        group = HEALTH[bank or self.pools.bank] if self.pools else GROUPS[0]
        path = '/group/' + quote(group, safe='') + '/delay'
        try:
            response = self.api.request('GET', path,
                                        params={'timeout': timeout_ms, 'url': url},
                                        timeout=(2, timeout_ms / 1000 + 2), allow_error=True)
        except requests.RequestException:
            raise Problem("节点健康检查未完成，未启用代理。请检查本机网络后重试。")
        if response.status_code in (503, 504):
            return {}
        if response.status_code != 200:
            raise Problem("节点健康检查暂不可用，未启用代理。请稍后重试。")
        try:
            body = response.json()
        except ValueError:
            raise Problem("节点健康检查返回了无效结果，未启用代理。")
        if not isinstance(body, dict):
            raise Problem("节点健康检查返回了无效结果，未启用代理。")
        if self.pools:
            prefix = PREFIX[bank or self.pools.bank]
            body = {k[len(prefix):]:v for k,v in body.items() if k.startswith(prefix)}
        available = set(self.nodes if names is None else names)
        return {name:milliseconds for name,milliseconds in body.items()
                if name in available and type(milliseconds) is int and milliseconds > 0}

    def choose(self, group, node):
        if node not in self.nodes or group not in GROUPS or not self.owned():
            raise Problem("所选节点或本机内核不可用，已停止切换。")
        LocalController(replace(self.settings,group=group)).switch(node)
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
        registry = app_rules.load_registry(self.live.root if self.live else self.root,1)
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
        for bank in ('nodes', 'reserve'):
            for path in self.root.glob(bank+'-[0-9]*.yaml'):
                if path.stem[len(bank)+1:].isdigit() and path.is_file():
                    path.unlink(missing_ok=True)
        for path in self.root.glob('rw-*.list'):
            if path.is_file() and (path.name.startswith('rw-RW-domains-') or path.name.startswith('rw-FMApp-')):
                path.unlink(missing_ok=True)
        for name in ('config.yaml','nodes.yaml','reserve.yaml','cache.db','mihomo.log'):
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
            if self.live:
                CONNECTIONS.pop((self.settings.api,self.settings.secret), None)
                self.live = self.pools = None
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
