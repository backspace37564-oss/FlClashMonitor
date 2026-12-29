"""Mihomo as an owned child. A subscription is a file provider, never a root config."""
import ctypes
from contextlib import contextmanager, nullcontext
from ctypes import wintypes as wt
from dataclasses import replace
import hashlib
import json
import os
import re
import stat
from file_ops import atomic_write, checked_bytes, file_revision, unlink_verified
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
from monitor import (Controller, DEFAULT_ROUTE_BINDINGS, Settings, _pool_areas, prefer_same_region, region_candidates,
                     ProbeScopeChanged, ProbeUnavailable, controller_backoff, group_policy, region_label,
                     retry_after_seconds, valid_snapshot_name)
from .live import CONNECTIONS, LiveRules, Pools, PREFIX, SETS, HEALTH, ProviderPending, _selection_check
from source_priority import FIELD, LOCAL_ID, LOCAL_OWNER, ranked
from .policy_scope import connection_policy, selection_paused, source_owners, staged_groups
from . import probe_copies
from . import pair_policy, session_pairs
from .startup_health import PARALLEL as HEALTH_PARALLEL
from .sources import Problem, seal
from file_ops import atomic_write as atomic
from .capture_errors import TunChangeError, external_state, failure_state

BASE = Path(__file__).resolve().parent
ROUTES = json.loads((BASE/'assets/routes.json').read_text(encoding='utf8'))
GROUPS = [name for slot, name in DEFAULT_ROUTE_BINDINGS.items() if slot != 'domestic']
PORTS = {'google': 17890, 'codex': 17891, 'claude': 17892, 'muse': 17893}
BIND_HINTS = ("only one usage of each socket address", "address already in use", "winerror 10048",
              "通常每个套接字地址", "bind: permission denied")
DNS_NAMESERVERS = ('https://223.6.6.6/dns-query', 'https://doh.pub/dns-query',
                   'https://dns.alidns.com/dns-query')
DNS_DEFAULT_NAMESERVERS = ('223.6.6.6', '119.29.29.29', '180.184.1.1', '1.0.0.1')
DNS_PROXY_SERVER_NAMESERVERS = ('https://223.6.6.6/dns-query', 'https://doh.pub/dns-query',
                                'https://doh.360.cn/dns-query')
DNS_FAKE_IP_FILTER = ('dns.msftncsi.com', 'www.msftncsi.com', 'www.msftconnecttest.com')


def baseline_dns():
    """FlClash-compatible DNS baseline for a profile that carries no DNS block."""
    return {'enable':True,'listen':'','enhanced-mode':'fake-ip','ipv6':False,
            'nameserver':list(DNS_NAMESERVERS),
            'default-nameserver':list(DNS_DEFAULT_NAMESERVERS),
            'proxy-server-nameserver':list(DNS_PROXY_SERVER_NAMESERVERS),
            'fake-ip-filter':list(DNS_FAKE_IP_FILTER),
            'fake-ip-filter-mode':'blacklist','cache-max-size':4096}


class TunReadbackError(TunChangeError):
    """Keep a fixed journal code through the takeover recovery wrapper."""
    def __init__(self, message, *, unknown=False):
        super().__init__('tun_unknown' if unknown else 'tun_mismatch', message)


class PortBindProblem(Problem):
    """A local listener could not bind; safe to retry with new ports."""


class LocalController(Controller):
    """Controller snapshot for our private core whose nodes live in a provider."""
    independent_controller = True

    def __init__(self, settings, *, inspection=None):
        super().__init__(settings)
        self._endpoint = (settings.api, settings.secret)
        self._inspection = inspection
        self._bound = inspection if inspection is not None else CONNECTIONS.get(self._endpoint)
        self._token = getattr(self._bound, '_session_token', self._bound)

    @property
    def owner(self):
        core = self._bound
        if (core is None or (self.s.api, self.s.secret) != self._endpoint
                or self._token is None or getattr(core, '_session_token', core) is not self._token):
            return None
        if self._inspection is not None:
            return core if core.api is self else None
        return core if CONNECTIONS.get(self._endpoint) is core else None

    def _require_owner(self):
        core = self.owner
        if core is None or (getattr(core, 'child', None) is not None and not core.alive()):
            raise ProbeScopeChanged('本机连接已变化，已取消旧会话的请求。')
        return core

    def request(self, method, path, **kwargs):
        core = self._require_owner()
        if self._inspection is not None and method != 'GET':
            raise ProbeScopeChanged('检查内核只允许只读请求。')
        if core and method == 'GET' and path.startswith('/proxies/') and path.endswith('/delay'):
            name = unquote(path[len('/proxies/'):-len('/delay')])
            observed = self._probe_snapshot.get(name, {})
            if observed.get('rw-revision') and name not in core.nodes:
                raise ProbeScopeChanged('已选节点不再属于当前订阅，请刷新后重测。')
            if name in core.nodes:
                pools = core.pools
                if pools is None:
                    raise ProbeScopeChanged('连接已关闭，已取消测速。')
                bank = pools.bank
                layout = getattr(pools, 'layouts', {}).get(bank)
                revision = pools.revision
                if (layout and name not in layout) or observed.get('rw-revision', revision) != revision:
                    raise ProbeScopeChanged('测速前订阅已变化，请刷新后重测。')
                key, wire = pools.wire(bank, name)
                path = '/providers/proxies/'+key+'/'+quote(wire,safe='')+'/healthcheck'
                groups = getattr(core, 'source_groups', None)
                token = probe_copies.layout_token(getattr(core, 'source_ids', {}), layout, name)
                def verify_bank():
                    if (self._require_owner() is not core or core.pools is not pools or pools.bank != bank
                            or pools.revision != revision or getattr(pools, 'layouts', {}).get(bank) is not layout):
                        raise ProbeScopeChanged('测速期间订阅已变化，本轮结果已丢弃。')
                with probe_copies.guard(groups, token):
                    verify_bank()
                    response = super().request(method, path, **kwargs)
                    verify_bank()
                    return response
        self._require_owner()
        response = super().request(method, path, **kwargs)
        self._require_owner()
        return response

    def patch_configs(self, payload):
        target = (payload.get('tun') or {}).get('enable')
        core = self.owner
        if isinstance(payload.get('tun'), dict) and (core is None or not core.owned()):
            raise TunChangeError('local_owner', '无法确认独立内核归属，未更改 TUN。请重新检测。')
        core = self._require_owner()
        transition = nullcontext()
        if core and target is True:
            from . import windows_tun
            if not windows_tun.elevated():
                raise TunChangeError('admin_required', '启用独立 TUN 需要管理员权限，请点 TUN 开关申请授权。')
            external = windows_tun.other_tun()
            if external is not False:
                raise TunChangeError(external_state(external),
                                     windows_tun.CONFLICT if external else windows_tun.UNKNOWN)
            from .takeover import Capture
            capture = getattr(core, 'capture', None)
            if isinstance(capture, Capture):
                transition = capture.enabling_tun()
        try:
            with transition:
                return self._patch_checked(payload, core, target)
        except (OSError, ValueError) as exc:
            if type(target) is not bool or isinstance(exc, TunChangeError):
                raise
            # A lost PATCH response is not permission to repeat the write.
            raise TunChangeError(failure_state(exc, 'tun_unknown'),
                                 '无法确认 TUN 切换结果，请到接管中心点「重新核对」。') from exc

    def _patch_checked(self, payload, core, target):
        from . import windows_tun
        if type(target) is bool and (self.owner is not core or core is None or not core.owned()):
            raise TunChangeError('local_owner', '独立内核已变化，未更改 TUN。')
        data = super().patch_configs(payload)
        if type(target) is bool and (self.owner is not core or not core.owned()):
            raise TunChangeError('local_owner', '独立内核已变化，无法核实 TUN 结果。')
        def observed(config):
            tun = config.get('tun') if isinstance(config, dict) else None
            value = tun.get('enable') if isinstance(tun, dict) else None
            return value if type(value) is bool else None

        if core and type(target) is bool and observed(data) is not target:
            # Never repeat a PATCH or accept a reply from a replaced core.
            for pause in (.15,.35,.55):
                time.sleep(pause)
                if self.owner is not core or not core.owned():
                    raise TunChangeError('local_owner', '本机连接已变化，请重新检查 TUN 状态。')
                data = self.configs()
                if self.owner is not core or not core.owned():
                    raise TunChangeError('local_owner', '本机连接已变化，请重新检查 TUN 状态。')
                if observed(data) is target:
                    return data
            if observed(data) is None:
                raise TunReadbackError('独立内核未返回有效的 TUN 状态，请到接管中心重新检测。', unknown=True)
            if not target:
                raise TunReadbackError('请求关闭 TUN，回读仍为开启。请到接管中心重新检测。')
            raise TunReadbackError('请求开启 TUN，回读仍为关闭。' + windows_tun.failure_message(core.root))
        return data

    def delay_result(self, name, *, url=None, timeout_ms=None, expected=None):
        self._require_owner()
        if timeout_ms is None:
            timeout_ms = max(6500,self.s.threshold)
        return super().delay_result(name,url=url,timeout_ms=timeout_ms,expected=expected)

    def group_delay(self, group, **kwargs):
        core = self._require_owner()
        if self._inspection is not None or group not in GROUPS:
            return super().group_delay(group, **kwargs)
        pools = core.pools
        if pools is None:
            raise ProbeScopeChanged('连接已关闭，已取消测速。')
        bank, revision = pools.bank, getattr(pools, 'revision', None)
        layout = pools.layouts.get(bank)
        if layout:
            # The native group includes unchecked nodes. Use per-member probes.
            raise ValueError("按勾选范围逐个测速")
        rows = super().group_delay(HEALTH[bank], **kwargs)
        if (self.owner is not core or core.pools is not pools or pools.bank != bank
                or getattr(pools, 'revision', None) != revision or pools.layouts.get(bank) is not layout):
            raise ProbeScopeChanged('测速期间订阅已变化，本轮结果已丢弃。')
        return {k[len(PREFIX[bank]):]:v for k,v in rows.items() if k.startswith(PREFIX[bank])}

    def switch(self, name):
        core = self.owner
        # Credential-free in-memory selectors have no transport or running
        # core. Never adopt a late network/session binding for an old request.
        if core is None and self._bound is None and not self.s.secret:
            model = CONNECTIONS.get(self._endpoint)
            if model is not None and not hasattr(model, 'api') and not hasattr(model, '_session_token'):
                core = model
        live = getattr(core, 'live', None)
        if live is None:
            # An independent worker must never send a late selector PUT to
            # another controller that happens to have taken the same port.
            raise Problem('本次连接已结束，已取消旧的选点请求。')
        with live.lock:
            if ((self.owner is not core and (self._bound is not None or CONNECTIONS.get(self._endpoint) is not core))
                    or core.live is not live or not core.pools):
                raise Problem('本机连接已变化，已取消旧的选点请求。')
            prior = self._probe_snapshot.get(name, {})
            if ('rw-revision' in prior and (not core.pools or core.pools.revision != prior['rw-revision']
                    or prior.get(LOCAL_ID) != core.source_ids.get(name))):
                raise Problem('所选节点的来源已变化，请刷新后重选。')
            tag = self.s.group_policies.get(self.s.group, {}).get(pair_policy.FIELD)
            saved = getattr(core, 'selection_settings', None)
            if saved and tag != saved.group_policies.get(self.s.group, {}).get(pair_policy.FIELD):
                raise Problem('同机备用设置已变化，已取消旧的选点请求。')
            if tag and not pair_policy.partner(session_pairs.current(core), name, tag):
                raise Problem('当前组只允许这对会话。请先到「主备来源」解除同机备用。')
            core.last_picks = None
            core.pools.choose(self.s.group, name)

    def _rules(self, operation):
        core = self._require_owner()
        live = core.live
        if live is None:
            raise ProbeScopeChanged('检查内核不提供应用规则。')
        with live.lock:
            if self._require_owner().live is not live:
                raise ProbeScopeChanged('规则所属连接已变化。')
            result = operation(live)
            self._require_owner()
            return result

    def raw_rules(self):
        return self._rules(lambda live: live.rows())

    def rule_providers(self):
        return self._rules(lambda live: live.providers())

    def refresh_rule_provider(self, name):
        def refresh(live):
            if name not in live.files or not live.core.owned():
                raise ValueError('当前订阅不包含该应用规则。')
            live.mirror(name)
        return self._rules(refresh)

    def proxies(self):
        core = self._require_owner()
        if self._inspection is not None:
            return super().proxies()
        live = core.live
        if live is None:
            raise ProbeScopeChanged('连接已关闭，请重新连接。')
        with live.lock:
            if self.owner is not core or core.live is not live or core.pools is None:
                raise ProbeScopeChanged('本机连接已变化，请刷新后重试。')
            data = self._monitor_snapshot()
            providers = self.provider_rows(timeout=3)
            from exit_regions import annotate, selection
            visible = core.pools.present(data, providers, valid_snapshot_name)
            physical = getattr(core, "source_ids", {})
            store = getattr(core, "source_store", None)
            if store is not None:
                # A catalog-only update can also change a verified fold.
                groups = staged_groups(store)
                if probe_copies.has_copies(groups) or probe_copies.has_copies(core.source_groups):
                    # Re-evaluate expiring evidence and drop any borrow on a split.
                    core.exit_map = selection(store)
                if groups is not core.source_groups:
                    core.source_owners = source_owners(store, physical, groups)
                    core.source_groups = groups
            owners = getattr(core, "source_owners", {})
            pairs = session_pairs.current(core)
            for name, row in visible.items():
                row.pop(LOCAL_ID, None)
                row.pop(LOCAL_OWNER, None)
                row.pop('_rw_pair', None)
                if name in physical:
                    row[LOCAL_ID] = physical[name]
                    row[LOCAL_OWNER] = owners.get(name, physical[name])
                    if proof := pair_policy.partner(pairs, name):
                        row['_rw_pair'] = (proof.tag, proof.other)
            # Only controller readback can authorize periodic persistence. Stale
            # cards from a previous bank must never overwrite a newer selection.
            self._require_owner()
            tagged = annotate(visible, getattr(core,'exit_map',{}))
            core.last_picks = (getattr(core.pools, 'revision', None),
                               {group: tagged.get(group, {}).get('now') for group in GROUPS})
            self._probe_snapshot = tagged
            return tagged


@contextmanager
def local_controller_scope():
    """Translate bank-prefixed names only during the independent app lifetime."""
    import main
    import monitor
    import egress_probe
    import flclash_setup
    modules = (monitor, main, egress_probe, flclash_setup)
    previous = [(m, m.Controller) for m in modules if hasattr(m, 'Controller')]
    try:
        for module, _ in previous:
            module.Controller = LocalController
        yield
    finally:
        for module, original in previous:
            if module.Controller is LocalController:
                module.Controller = original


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


def connection_choice(nodes, areas, areas_map, saved, *, paused, initial=None, delays=None,
                      source_order=(), sources=None, stable=False):
    """Choose among unpinned nodes, using only this provider's positive probes."""
    if paused and source_order and not saved:
        return None
    if paused and saved:
        nodes = (saved,) if saved in nodes else ()
    if delays is not None:
        known_exit = stable and areas and saved in nodes
        nodes = [name for name in nodes if type(ms := delays.get(name)) is int and ms > 0]
        if known_exit and saved in nodes and region_candidates((saved,), areas, areas_map):
            # Positive probes confirm the saved exit. Another node having
            # measured geography is not a failure of this one.
            return saved
        if known_exit and saved not in nodes:
            nodes = prefer_same_region(nodes, saved, areas, areas_map)
    if areas:
        nodes = region_candidates(nodes, areas, areas_map, best_only=True)
    if not nodes:
        return None
    if saved in nodes:
        return saved
    nodes = ranked(nodes, source_order, sources, best_only=True)
    if not nodes:
        return None
    if delays is not None:
        return min(nodes, key=delays.get)
    return initial if initial in nodes else nodes[0]


def selection_region_note(settings, picks, areas_map):
    """Mark name-based regional choices without implying a lock was automatic."""
    guesses = []
    for group, name in picks.items():
        policy = group_policy(settings, group)
        if not policy['pinned_node'] and _pool_areas(policy):
            label = region_label(name, areas_map)
            if label.startswith('≈') and label not in guesses:
                guesses.append(label)
    return '、'.join(guesses) + ' · 按名称暂选，待核验' if guesses else ''


def startup_preference(policy, nodes, saved, initial, areas_map=None, *, paused=False, sources=None):
    """Choose only a valid first selector; a stale preference is not a lock."""
    pin = policy.get('pinned_node')
    if pin:
        if pin not in nodes:
            raise Problem("订阅没有已锁定的节点，请在「策略组」核对锁定或恢复原订阅。")
        return pin
    areas = _pool_areas(policy)
    match = connection_choice(nodes, areas, areas_map, saved, paused=paused, initial=initial,
                              source_order=policy.get(FIELD, ()), sources=sources)
    if match is None:
        raise Problem("勾选的节点中没有" + "、".join(areas) + "线路。请到「策略组」调整地区或补选节点。")
    return match


_OWNER = '.routewatch-owner.bin'
_FIXED = frozenset(('config.yaml', 'nodes.yaml', 'reserve.yaml', 'cache.db', 'mihomo.log'))


def _folder_id(path):
    """Use volume/file IDs and creation time, never a resolved path alone."""
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError('运行目录存在重定向。')
    if not info.st_ino:
        raise OSError('无法核对运行目录身份。')
    return [info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', 0)]


def _location(root):
    return [str(root.absolute()), _folder_id(root.parent), _folder_id(root)]


def _runtime_names(slots, key):
    names = set(_FIXED)
    if slots:
        if not (type(slots) is int and 4 <= slots <= 65536 and re.fullmatch('[0-9a-f]{24}', key)):
            raise ValueError
        names.update(Pools.key(bank, i) + '.yaml' for bank in ('nodes', 'reserve') for i in range(slots))
        names.update('rw-' + name + '.list' for name in SETS.values())
        names.update(f'rw-FMApp-{key}-{phase}-{channel}.list'
                     for channel in app_rules.CHANNELS for phase in ('first', 'rest'))
    return names


def _runtime_asset(name, names):
    if name in names:
        return True
    # file_ops.atomic_write stages .<asset>.<8 random chars>.tmp. Never
    # infer ownership from a generic .routewatch-* prefix.
    staging = re.fullmatch(r'\.(.+)\.[a-z0-9_]{8}\.tmp', name)
    return bool(staging and staging[1] in names)


def retire_owned_file(path, revision, *, archive=None):
    """Retire an identity-checked file without buffering its contents or replacing an archive."""
    if revision is None or file_revision(path) != revision:
        raise OSError('文件身份已变化。')
    if archive is not None and (archive.parent != path.parent or file_revision(archive) is not None):
        raise FileExistsError('归档目标已存在。')
    if os.name != 'nt':
        if archive is None:
            if file_revision(path) != revision:
                raise OSError('文件身份已变化。')
            path.unlink()
        else:
            os.link(path, archive, follow_symlinks=False)
            for leaf in (path, archive):
                info = leaf.lstat()
                if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != revision:
                    raise OSError('归档文件身份已变化。')
            path.unlink()
        return
    import msvcrt
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
    create.restype = wt.HANDLE
    change = kernel.SetFileInformationByHandle
    change.argtypes = (wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD)
    change.restype = wt.BOOL
    # DELETE | GENERIC_READ, no concurrent writers/renames, open reparse point itself.
    handle = create(str(path), 0x80010000, 1, None, 3, 0x00200000, None)
    if handle == wt.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wt.HANDLE(handle))
        raise
    try:
        info = os.fstat(fd)
        if (info.st_nlink != 1 or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != revision
                or file_revision(path) != revision):
            raise OSError('运行文件身份已变化。')
        if archive is None:
            kind, request = 4, ctypes.c_ubyte(1)  # FileDispositionInfo (Win32 BOOLEAN = 1 byte)
        else:
            name = str(archive.absolute()).encode('utf-16-le')
            class Rename(ctypes.Structure):
                _fields_ = [('replace', wt.DWORD), ('root', wt.HANDLE), ('size', wt.DWORD),
                            ('name', ctypes.c_char * (len(name) + 2))]
            kind, request = 3, Rename(0, None, len(name))  # FileRenameInfo, fail if present
            ctypes.memmove(ctypes.addressof(request) + Rename.name.offset, name, len(name))
        if not change(handle, kind, ctypes.byref(request), ctypes.sizeof(request)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)



def _remove_empty(path, identity):
    """Only remove the exact empty directory. Never traverse unknown children."""
    if _folder_id(path) != identity or next(path.iterdir(), None) is not None:
        return
    if os.name != 'nt':
        if _folder_id(path) == identity:
            path.rmdir()
        return
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
    create.restype = wt.HANDLE
    # DELETE, no share-delete, OPEN_REPARSE_POINT | BACKUP_SEMANTICS.
    handle = create(str(path), 0x10000, 3, None, 3, 0x02200000, None)
    if handle == wt.HANDLE(-1).value:
        return
    try:
        if _folder_id(path) == identity:
            delete = wt.BOOL(1)
            kernel.SetFileInformationByHandle(wt.HANDLE(handle), 4, ctypes.byref(delete), ctypes.sizeof(delete))
    finally:
        kernel.CloseHandle(wt.HANDLE(handle))


def clean_sessions(root):
    """A legacy, locked or unverifiable directory is retained for manual review."""
    skipped = 0
    try:
        _folder_id(root)
        candidates = [p for p in root.iterdir() if re.fullmatch(r'inspect-[a-z0-9_]{8}', p.name)]
        sessions = root / 'sessions'
        if sessions.exists():
            _folder_id(sessions)
            for folder in sessions.iterdir():
                if re.fullmatch(r'[0-9]{1,20}', folder.name):
                    candidates.append(folder / 'engine')
    except OSError:
        return 1
    for path in candidates:
        try:
            _folder_id(path)
            if not Core(path).clear_runtime():
                skipped += 1
        except FileNotFoundError:
            continue
        except OSError:
            skipped += 1
    return skipped


class Core:
    def __init__(self, root, settings=None):
        self.root = Path(root)
        self.settings = settings or Settings()
        self.child = self.job = None
        self.api = None
        self._session_token = object()
        self._runtime_owner = None
        self.port = self.control = 0
        self.listeners = []
        self.expected = ()
        self.nodes = ()
        self.selection_note = ''
        self.exit_map = {}
        self.source_ids = {}
        self.source_owners = {}
        self.source_groups = None
        self.session_pairs = {}
        self.staged_source_groups = None
        self.staged_source_ids = None
        self.staged_probe_pins = ()
        self.health_delays = {}
        self.start_gate = None
        self.last_picks = None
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
        self._session_token = object()
        if probe:
            self._claim_runtime(0, '')
            self.api = LocalController(self.settings, inspection=self)
        config = {'mode':'rule','ipv6':False,'allow-lan':False,'bind-address':'127.0.0.1','log-level':'error',
                  'external-controller':f'127.0.0.1:{self.control}', 'secret':secret,
                  'profile':{'store-selected':False}, 'find-process-mode':'off',
                  'proxy-providers':{'nodes':{'type':'file','path':'./nodes.yaml',
                                              'exclude-type':'direct|reject|reject-drop|pass|dns|compatible',
                                              'health-check':{'enable':False}}},
                  'proxy-groups':[{'name':group,'type':'select','use':['nodes']} for group in GROUPS],
                  'rules':['MATCH,REJECT']}
        if probe:
            return config
        config['tcp-concurrent'] = True
        config['unified-delay'] = True
        config['experimental'] = {'quic-go-disable-ecn': True}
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
        self._claim_runtime(max(4, getattr(self, 'source_slots', 0)), app.key)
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
        self.api = LocalController(self.settings)
        return config

    def _start_once(self, raw, picks, *, probe, dedicated, check_selection=None):
        self.nodes = self.expected = ()
        self.port = self.control = 0
        self.api = self.last_picks = self.health_summary = None
        self.health_unreported = frozenset()
        self.health_delays = {}
        self.selection_note = ''
        if self.start_gate:
            self.start_gate.check()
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
            if self.start_gate:
                self.start_gate.check()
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
                except ProbeUnavailable as exc:
                    if exc.retry_after:
                        raise Problem('内核提供器暂不可用，请稍后重试。', retry_after=exc.retry_after) from None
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
                policy = connection_policy(self.settings, group, saved, self.nodes, self.exit_map,
                                           groups=self.source_groups)
                if policy.get(pair_policy.FIELD):
                    planned[group] = pair_policy.select(
                        self, self.session_pairs, saved, self.settings, group, policy, self.nodes, self.exit_map,
                        paused=True, check=check_selection, probe=False)
                    continue
                planned[group] = startup_preference(policy, self.nodes, saved, initial, self.exit_map,
                                                    paused=selection_paused(self.settings, group, self.source_groups),
                                                    sources=self.source_owners)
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
        file_revision(self.root / _OWNER)  # Reject redirected parents before mkdir.
        self.root.mkdir(parents=True, exist_ok=True)
        _folder_id(self.root)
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

    def delay_map(self, url, *, timeout_ms=6500, bank=None, names=None, check=None):
        """Return a positive latency map for provider nodes through this core."""
        from monitor import ControllerHTTPError
        from quality import probe_summary

        from threading import Event, Lock
        gate = getattr(self, 'start_gate', None)
        guard = check or _selection_check.get()
        session = getattr(self, '_session_token', None)
        api = self.api
        stopped = Event()
        dispatch_lock = Lock()
        sent = 0

        def valid():
            if (stopped.is_set() or getattr(self, '_session_token', None) is not session
                    or self.api is not api or (isinstance(api, LocalController) and api.owner is not self)):
                raise Problem('连接已变化，已取消测速。', code='cancelled')
            if gate:
                gate.check()
            if guard:
                guard()

        valid()
        if not guard:
            self.health_summary = None
            self.health_unreported = frozenset()
        if not self.owned() or not self.nodes:
            raise Problem("本机内核未就绪，无法检测节点。")
        pools = self.pools
        chosen = (bank or pools.bank) if pools else None
        layout = pools.layouts.get(chosen) if pools else None
        revision = getattr(pools, 'revision', None)
        statuses = dict.fromkeys(self.nodes if names is None else names, 'skipped')
        delays, metadata = {}, {}

        def finish(error=None):
            valid()
            summary = probe_summary(statuses, metadata)
            valid()
            if self.pools is not pools or (pools and (
                    revision != getattr(pools, 'revision', None) or (not bank and chosen != pools.bank)
                    or layout is not pools.layouts.get(chosen))):
                raise Problem('测速期间订阅已变化，已丢弃结果。')
            valid()
            self.health_summary = summary
            if error:
                raise Problem(f'{error} {summary.text()}。', status=error.status,
                              retry_after=error.retry_after) from None
            self.health_unreported = frozenset(n for n, status in statuses.items() if status == 'unreported')
            return delays

        def limited(seconds):
            valid()
            retry = controller_backoff(self.settings, 'health', seconds or 60)
            return Problem(f'内核限流，请在 {retry} 秒后重试。', status=429, retry_after=retry)

        retry = controller_backoff(self.settings, 'health')
        if retry:
            statuses = dict.fromkeys(statuses, 'throttled')
            return finish(Problem(f'内核限流，请在 {retry} 秒后重试。', status=429, retry_after=retry))

        # LocalController exposes protocol and source for the active bank only.
        # Never attach active metadata to a staged provider with the same names.
        if pools and chosen == pools.bank:
            try:
                snapshot = self.api.proxies()
                if isinstance(snapshot, dict):
                    metadata = snapshot
            except (ControllerHTTPError, ProbeUnavailable) as exc:
                if getattr(exc, 'status_code', None) == 429 or exc.retry_after:
                    statuses = dict.fromkeys(statuses, 'throttled')
                    return finish(limited(exc.retry_after))
                return finish(Problem('内核暂时无法核对节点，请稍后重试。'))
            except (requests.RequestException, ValueError, KeyError, TypeError, Problem):
                return finish(Problem('内核暂时无法核对节点，请稍后重试。'))
        elif layout:
            metadata = {n: {'rw-source': row[0]} for n, row in layout.items()}

        def request(path):
            nonlocal sent
            valid()
            with dispatch_lock:
                if stopped.is_set():
                    raise Problem('已取消测速。', code='cancelled')
                sent += 1
            try:
                response = api.request('GET', path, params={'url':url, 'timeout':timeout_ms},
                                       timeout=(2, timeout_ms/1000+2), allow_error=True)
                valid()
                status = response.status_code
                if status in (503, 504):
                    return 'timeout' if status == 504 else 'failed', None
                if status == 429:
                    raise limited(retry_after_seconds(getattr(response, 'headers', {})))
                if status != 200:
                    raise Problem(f'内核健康检查返回 HTTP {status}，已取消本次操作。', status=status)
                body = response.json()
            except requests.Timeout:
                raise Problem('内核健康检查请求超时，请稍后重试。', code='timeout') from None
            except (requests.RequestException, ValueError, KeyError, TypeError):
                raise Problem('内核健康检查未完成，请检查连接后重试。') from None
            if not isinstance(body, dict):
                raise Problem('内核健康检查返回了无效结果。')
            return 'success', body

        if layout or (pools and names is not None):
            # Even in a single-profile bank a scoped check must not probe the entire group.
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
            from itertools import islice

            staged = chosen != pools.bank
            groups = getattr(self, 'staged_source_groups' if staged else 'source_groups', None)
            physical = getattr(self, 'staged_source_ids' if staged else 'source_ids', None) or {}
            tokens = {n:probe_copies.layout_token(physical, layout, n) for n in statuses}
            keys = probe_copies.bank_keys(groups, tokens, metadata, revision, staged=staged)
            pins = (getattr(self, 'staged_probe_pins', ()) if staged else
                    (p.get('pinned_node') for p in self.settings.group_policies.values()))
            requests_by_name = probe_copies.batches(statuses, keys, pins)

            def probe(name):
                key, wire = pools.wire(chosen, name)
                path = '/providers/proxies/'+key+'/'+quote(wire,safe='')+'/healthcheck'
                with probe_copies.guard(groups, tokens[name]):
                    if (pools.layouts.get(chosen) is not layout
                            or getattr(pools, 'revision', None) != revision):
                        raise Problem('测速期间订阅已变化，已丢弃结果。')
                    status, body = request(path)
                if body is None:
                    return status, None
                value = body.get('delay')
                if type(value) is not int or value < 0:
                    raise Problem('内核返回的延迟无效，已取消本次操作。')
                return ('success', value) if value else ('failed', None)

            remaining = iter(requests_by_name)
            errors = []
            pending = {}
            executor = ThreadPoolExecutor(max_workers=HEALTH_PARALLEL)

            def submit(count):
                for name in islice(remaining, count):
                    valid()
                    pending[executor.submit(probe, name)] = name
                    valid()

            try:
                submit(HEALTH_PARALLEL)
                while pending:
                    valid()
                    done, _ = wait(pending, timeout=.05, return_when=FIRST_COMPLETED)
                    valid()
                    for future in done:
                        name = pending.pop(future)
                        try:
                            status, delay = future.result()
                        except Problem as exc:
                            if exc.code == 'cancelled':
                                raise
                            errors.append(exc)
                            status = ('throttled' if exc.status == 429 else
                                      'timeout' if exc.code == 'timeout' else 'skipped')
                            delay = None
                        for member in requests_by_name[name]:
                            statuses[member] = status
                            if delay:
                                delays[member] = delay
                    if not errors:
                        submit(len(done))
            except Problem as exc:
                stopped.set()
                with dispatch_lock:
                    count = sent
                if count:
                    raise Problem(f'{exc} 已发出的 {count} 个测速请求无法撤回，结果已丢弃。',
                                  code=exc.code or 'cancelled', status=exc.status,
                                  retry_after=exc.retry_after) from exc
                raise
            finally:
                if pending:
                    stopped.set()
                for future in pending:
                    future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
                if pending:
                    wait(pending, timeout=.1)
            # A controller failure invalidates the map even when other probes succeeded.
            return finish(max(errors, key=lambda exc: exc.retry_after or 0, default=None))
        group = HEALTH[chosen] if pools else GROUPS[0]
        path = '/group/' + quote(group, safe='') + '/delay'
        try:
            status, body = request(path)
        except Problem as exc:
            if exc.code == 'timeout':
                # The controller timed out once. No member-level verdict was received.
                statuses = dict.fromkeys(statuses, 'unreported')
                return finish()
            if exc.status == 429:
                statuses = dict.fromkeys(statuses, 'throttled')
            return finish(exc)
        if body is None:
            statuses = dict.fromkeys(statuses, 'unreported')
            return finish()
        prefix = PREFIX[chosen] if pools else ''
        for name in statuses:
            if prefix + name not in body:
                # A partial group reply carries no timeout or error code per missing member.
                statuses[name] = 'unreported'
                continue
            delay = body.get(prefix + name)
            if type(delay) is int and delay >= 0:
                statuses[name] = 'success' if delay else 'failed'
                if delay:
                    delays[name] = delay
        return finish()

    def choose(self, group, node):
        if node not in self.nodes or group not in GROUPS or not self.owned():
            raise Problem("所选节点或本机内核不可用，已停止切换。")
        policies = (getattr(self, 'selection_settings', None) or self.settings).group_policies
        LocalController(replace(self.settings,group=group,group_policies=policies)).switch(node)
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

    def _claim_runtime(self, slots, key):
        file_revision(self.root / _OWNER)
        root = self.root
        root.mkdir(parents=True, exist_ok=True)
        marker = root / _OWNER
        location = _location(root)
        if file_revision(marker) is not None and not self.clear_runtime(prune=False):
            raise Problem('运行目录归属未核实，已保留原文件。请检查运行目录或恢复权限。')
        names = _runtime_names(slots, key)
        if any(_runtime_asset(p.name, names) for p in root.iterdir()):
            raise Problem('运行目录有未确认归属的同名文件，已保留原文件。请核对后重试。')
        # A copied marker cannot authorize another folder, even at the same path.
        packet = seal(json.dumps([location, slots, key, secrets.token_hex(16)]).encode())
        atomic_write(marker, packet, expected=None)
        self._runtime_owner = packet

    def clear_runtime(self, *, prune=True):
        # Closing an unstarted core must not adopt another session's files.
        # Crash recovery constructs a fresh Core with a live inspection token.
        if self._session_token is None and self._runtime_owner is None:
            return True
        root = self.root
        marker = root / _OWNER
        try:
            revision = file_revision(marker)
            if revision is None:
                return not root.exists() or not any(p.name in _FIXED for p in root.iterdir())
            packet = checked_bytes(marker, 4096)
            if not packet:
                return False
            if self._runtime_owner is not None and packet != self._runtime_owner:
                return False
            location, slots, key, nonce = json.loads(seal(packet, decrypt=True))
            if location != _location(root) or not re.fullmatch('[a-f0-9]{32}', nonce):
                return False
            names = _runtime_names(slots, key)
            clean = True
            for path in root.iterdir():
                if not _runtime_asset(path.name, names):
                    continue
                try:
                    stamp = file_revision(path)
                    if stamp is None:
                        continue
                    try:
                        data = checked_bytes(path, 64 * 1024 * 1024) if stamp[2] <= 64 * 1024 * 1024 else None
                    except OSError:
                        data = None
                    if location != _location(root) or file_revision(marker) != revision:
                        return False
                    if data is not None:
                        unlink_verified(path, stamp, data)
                    elif file_revision(path) is not None:
                        retire_owned_file(path, stamp)
                except OSError:
                    clean = False  # Keep proof and retry the remaining assets next start.
            if not clean or location != _location(root):
                return False
            unlink_verified(marker, revision, packet)
            self._runtime_owner = None
            if prune and re.fullmatch(r'inspect-[a-z0-9_]{8}', root.name):
                _remove_empty(root, location[2])
            elif (prune and root.name == 'engine' and root.parent.parent.name == 'sessions'
                  and re.fullmatch('[0-9]{1,20}', root.parent.name)):
                _remove_empty(root, location[2])
                _remove_empty(root.parent, location[1])
            return True
        except (OSError, Problem, TypeError, ValueError, KeyError):
            return False

    def close(self):
        if self.alive():
            try:
                self.child.terminate()
                try:
                    self.child.wait(4)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait(4)
            except (subprocess.TimeoutExpired, OSError) as exc:
                if self.alive():
                    # Retain both process and job handles for a later retry.
                    raise Problem('未确认内核已经退出，已保留会话。请重试断开。') from exc
        self._session_token = None
        key = (self.settings.api, self.settings.secret)
        if CONNECTIONS.get(key) is self:
            CONNECTIONS.pop(key, None)
        self.live = self.pools = None
        if self.job:
            self.job()
        self.job = self.child = None
        self.cleanup_pending = not self.clear_runtime()


def inspect(raw, root):
    root = Path(root)
    _folder_id(root)
    # TemporaryDirectory recursively removes unrecognised children on exit.
    core = Core(Path(tempfile.mkdtemp(prefix='inspect-', dir=root)))
    identity = _folder_id(core.root)
    try:
        return core.start(raw, probe=True).nodes
    finally:
        core.close()
        # A failure before the runtime claim (e.g. no free port) has no
        # assets, but can still leave the newly created empty directory.
        try:
            _remove_empty(core.root, identity)
        except OSError:
            pass
