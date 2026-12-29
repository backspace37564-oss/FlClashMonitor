"""Runtime adapters for the private Mihomo process only. Never write a FlClash config."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
import threading
import time
import requests
from urllib.parse import quote

import app_routes
import app_rules
from monitor import Controller, DEFAULT_ROUTE_BINDINGS, validate_route_domains, validated
from .sources import Problem
from file_ops import atomic_write as atomic

DOMAINS = ('domestic', 'codex', 'claude', 'muse')
GROUPS = tuple(g for g in DEFAULT_ROUTE_BINDINGS.values() if g != 'DIRECT')
SLOTS = {k: 'RW-slot-' + k for k in DEFAULT_ROUTE_BINDINGS if k != 'domestic'}
SETS = {k: 'RW-domains-' + k for k in DOMAINS}
CONNECTIONS = {}
_selection_check = ContextVar('independent_selection_check', default=None)


@contextmanager
def selection_scope(check):
    token = _selection_check.set(check)
    try:
        check()
        yield
    finally:
        _selection_check.reset(token)


def check_stage():
    check = _selection_check.get()
    if check:
        check()



def checked_put(api, path, **kwargs):
    if api.request('PUT', path, timeout=5, **kwargs).status_code != 204:
        raise Problem('核心没有确认更新，请重新核对。')


def select(api, group, node):
    checked_put(api, '/proxies/' + quote(group, safe=''), json={'name':node})


def domains(settings, slot):
    return tuple(dict.fromkeys(getattr(settings, slot + '_domains')))


def encoded(settings, slot):
    return ''.join('DOMAIN-SUFFIX,' + d + '\n' for d in domains(settings, slot)).encode() or b'# empty\n'


def provider(name):
    return {'type':'file', 'format':'text', 'behavior':'classical', 'path':'./rw-' + name + '.list'}


class LiveRules:
    """Fixed rule order, mutable file sets. Verify the actual providers before
    presenting expanded rows to the existing route and application audits.
    """
    def __init__(self, core, config, registry, make_rules, google):
        self.core = core
        self.raw = Controller(core.settings)
        self.names = tuple(registry.paths())
        self.activate(core.root, registry)
        s = core.settings
        self.settings = s
        self.make_rules = make_rules
        self.lock = threading.RLock()
        self.failed = False
        # Include an empty slot even if a user removed all domains of one service.
        model = replace(s, route_bindings={**SLOTS, 'domestic':'DIRECT'},
                        **{k+'_domains':(k+'.routewatch.invalid',) for k in DOMAINS})
        _, rows = make_rules(model, registry)
        for slot, name in SETS.items():
            marker = 'DOMAIN-SUFFIX,' + slot + '.routewatch.invalid,'
            rows = [r.replace(marker, 'RULE-SET,'+name+',', 1) if r.startswith(marker) else r
                    for r in rows]
            atomic(self.file(name), encoded(s, slot))
        config['rules'] = rows
        config['rule-providers'] = {name:provider(name) for name in (*SETS.values(), *self.names)}
        for name in self.names:
            self.mirror(name, refresh=False)
        for key, alias in SLOTS.items():
            choices = [*GROUPS] + (['DIRECT'] if key == 'other' else [])
            if s.route_bindings[key] not in choices:
                raise Problem('独立代理仅能绑定内置策略组。')
            config['proxy-groups'].append({'name':alias, 'type':'select', 'hidden':True,
                'proxies':choices, 'default-selected':s.route_bindings[key]})
        for item in config['listeners']:
            if item.get('rule') == 'codex-routing':
                config['sub-rules'] = {'codex-routing':[
                    'RULE-SET,'+SETS['domestic']+',DIRECT',
                    'RULE-SET,'+SETS['codex']+','+SLOTS['codex'],
                    *['DOMAIN-SUFFIX,'+host+','+SLOTS['google'] for host in google],
                    'MATCH,'+SLOTS['codex']]}
            elif item.get('proxy'):
                key = 'google' if item['name']=='antigravity' else item['name']
                item['proxy'] = SLOTS[key]

    def file(self, name):
        return self.core.root / ('rw-' + name + '.list')

    def activate(self, root, registry):
        self.root = root
        self.files = registry.paths()
        if len(self.files) != len(self.names):
            raise Problem('应用规则结构已变化，无法直接切换。')
        self.physical = dict(zip(self.files, self.names))
        self.logical = dict(zip(self.names, self.files))

    def refresh(self, name):
        checked_put(self.raw, '/providers/rules/' + quote(name, safe=''))

    def mirror(self, name, *, refresh=True):
        # Persistent application rules stay in their own subscription folder.
        raw = app_rules.safe_file(self.root, self.files[name]).read_bytes()
        if not app_rules._owned(name, raw):
            raise Problem('应用分流记录已改变，请重新同步。')
        physical = self.physical[name]
        atomic(self.file(physical), raw)
        if refresh:
            self.refresh(physical)

    def providers(self):
        info = self.raw.rule_providers()
        for key, name in self.physical.items():
            item = info.pop(name, None)
            if item is not None:
                info[key] = dict(item, name=key)
        return info

    def check_sets(self, settings):
        info = self.raw.rule_providers()
        for slot, name in SETS.items():
            item = info.get(name, {})
            path = self.file(name)
            try:
                when = datetime.fromisoformat(item['updatedAt'].replace('Z','+00:00'))
                ok = (when.tzinfo and when.timestamp()+.001 >= path.stat().st_mtime
                      and item.get('ruleCount') == len(domains(settings, slot))
                      and item.get('vehicleType') == 'File' and item.get('format') == 'TextRule'
                      and item.get('behavior') == 'Classical' and path.read_bytes() == encoded(settings, slot))
            except (OSError, KeyError, ValueError, TypeError, AttributeError):
                ok = False
            if not ok:
                raise Problem('核心未加载完整的分流域名，请重新应用。')

    def rows(self):
        with self.lock:
            self.check_sets(self.settings)
            table = self.raw.raw_proxies()
            targets = {alias:table.get(alias, {}).get('now') for alias in SLOTS.values()}
            if any(targets[alias] != self.settings.route_bindings[slot] for slot, alias in SLOTS.items()):
                raise Problem('运行中的通道与预期不符，已暂停分流写入。')
            by_name = {v:k for k,v in SETS.items()}
            result, seen = [], []
            for raw in self.raw.raw_rules():
                row = dict(raw, proxy=targets.get(raw.get('proxy'), raw.get('proxy')))
                name = row.get('payload')
                if app_routes._kind(row) == 'ruleset' and name in by_name:
                    slot = by_name[name]
                    seen.append(slot)
                    result.extend(dict(row, type='DomainSuffix', payload=d)
                                  for d in domains(self.settings, slot))
                else:
                    if app_routes._kind(row) == 'ruleset' and name in self.logical:
                        row['payload'] = self.logical[name]
                    result.append(row)
            if tuple(seen) != DOMAINS:
                raise Problem('分流规则顺序不完整。')
            return result

    def verify(self):
        app_routes._check_order(self.core.state(), self.rows())

    def change(self, settings):
        candidate = validate_route_domains(validated(settings))
        core = self.core
        with self.lock:
            if self.failed or not core.owned():
                raise Problem('请重新连接后再修改分流。')
            if self.raw.configs().get('mode') != 'rule':
                raise Problem('请先切回规则分流，再点「立即应用分流」。')
            old = self.settings
            if (candidate.api,candidate.secret) != (old.api,old.secret):
                raise Problem('控制器已变化，请重新连接后再应用分流。')
            registry = app_rules.load_registry(self.root, 1)
            expected = self.make_rules(candidate, registry)[0]
            self.verify()
            changed = [slot for slot in DOMAINS if domains(old,slot) != domains(candidate,slot)]
            bindings = [k for k in SLOTS if old.route_bindings[k] != candidate.route_bindings[k]]
            if any(candidate.route_bindings[k] not in GROUPS and
                   (k != 'other' or candidate.route_bindings[k] != 'DIRECT') for k in bindings):
                raise Problem('请选择内置策略组。')
            previous = core.expected
            undo = []
            try:
                # Install additions before removing rules. Never reload /configs.
                for slot in sorted(changed, key=lambda k: len(domains(candidate,k)) < len(domains(old,k))):
                    name = SETS[slot]
                    undo.append(('set', slot))
                    atomic(self.file(name), encoded(candidate, slot))
                    self.refresh(name)
                for key in bindings:
                    undo.append(('slot', key))
                    select(self.raw, SLOTS[key], candidate.route_bindings[key])
                self.settings, core.expected = candidate, expected
                self.verify()
                core.settings = candidate
                for listener in core.listeners:
                    if 'proxy' in listener:
                        key = 'google' if listener['name'] == 'antigravity' else listener['name']
                        listener['proxy'] = candidate.route_bindings[key]
            except Exception as error:
                self.settings, core.expected = old, previous
                try:
                    for kind, key in reversed(undo):
                        if kind == 'slot':
                            select(self.raw, SLOTS[key], old.route_bindings[key])
                        else:
                            atomic(self.file(SETS[key]), encoded(old,key))
                            self.refresh(SETS[key])
                    self.verify()
                except Exception:
                    self.failed = True
                    raise Problem('无法核实原分流，已暂停自动操作，请断开并重连。') from error
                raise Problem('应用失败，已核对并恢复原分流。可点击「立即应用分流」重试。') from error

BANKS = ('nodes','reserve')
PREFIX = {'nodes':'RW-A:', 'reserve':'RW-B:'}
HEALTH = {'nodes':'RW-test-A','reserve':'RW-test-B'}
HIDDEN = set(HEALTH.values()) | set(SLOTS.values())
# File providers cannot start empty. This local-only sentinel is never made
# available for selection. REJECT is the fallback for every public selector.
EMPTY = b'proxies:\n  - {name: idle, type: http, server: 127.0.0.1, port: 1}\n'


class ProviderPending(Problem):
    """The controller may be reachable before its file providers populate."""


class Pools:
    def __init__(self, core, config):
        self.core = core
        self.bank = 'nodes'
        self.revision = ''
        self.capacity = max(4, getattr(core, 'source_slots', 0))
        self.layouts = {}
        template = config['proxy-providers']['nodes']
        keys = [self.key(b,i) for b in BANKS for i in range(self.capacity)]
        for group in config['proxy-groups']:
            group.update(proxies=['REJECT'], use=keys)
        for bank in BANKS:
            for i in range(self.capacity):
                name = self.key(bank,i)
                config['proxy-providers'][name] = dict(template, path='./'+name+'.yaml',
                    override={'additional-prefix':self.prefix(bank,i)})
                if i or bank=='reserve':
                    atomic(core.root/(name+'.yaml'), EMPTY)
            config['proxy-groups'].append({'name':HEALTH[bank], 'type':'select', 'hidden':True,
                                          'use':[bank]})

    @staticmethod
    def key(bank, i):
        return bank + ('-'+str(i) if i else '')

    @staticmethod
    def prefix(bank, i):
        return PREFIX[bank][:-1] + (str(i) if i else '') + ':'

    def write(self, bank, raw, *, refresh):
        packets = raw if isinstance(raw, list) else [('', {}, raw)]
        if len(packets) > self.capacity:
            raise Problem('本次添加的订阅较多，请先断开，再应用选择并连接。')
        public = {}
        for i,(label,names,content) in enumerate(packets):
            key = self.key(bank,i)
            for name, original in names.items():
                public[name] = (key, self.prefix(bank,i)+original, label, original)
            check_stage()
            atomic(self.core.root/(key+'.yaml'), content)
            if refresh:
                check_stage()
                checked_put(self.core.live.raw, '/providers/proxies/'+key)
                check_stage()
        # Do not retain decrypted source contents in the index.
        self.layouts[bank] = public

    def wire(self, bank, name):
        layout = self.layouts.get(bank)
        return layout[name][:2] if layout else (bank, PREFIX[bank]+name)

    def snapshot(self, data, bank):
        layout = self.layouts.get(bank)
        if layout:
            expected = {row[1] for row in layout.values()}
            if any(not expected.issubset(data.get(g,{}).get('all', ())) for g in GROUPS):
                raise ProviderPending('正在读取所选订阅。')
            return tuple(layout)
        prefix = PREFIX[bank]
        listed = data.get(HEALTH[bank],{}).get('all') or ()
        names = tuple(n[len(prefix):] for n in listed if n.startswith(prefix))
        if not names:
            raise ProviderPending('内核正在载入订阅节点，请稍后重试。')
        if any(n in (*GROUPS, *HIDDEN, 'GLOBAL','DIRECT','REJECT','PASS','COMPATIBLE',
                                  'REJECT-DROP') or not n.strip() for n in names):
            raise Problem('节点名称为空或与内置通道冲突，请更换订阅。')
        return names

    def present(self, data, providers, valid_name):
        bank = self.bank
        prefix = PREFIX[bank]
        names = self.snapshot(data,bank)
        layout = self.layouts.get(bank) or {}
        aliases = {info[1]:name for name,info in layout.items()}
        prefixes = tuple(self.prefix(b,i) for b in BANKS for i in range(self.capacity))
        visible = {k:v for k,v in data.items() if k not in HIDDEN and not k.startswith(prefixes)}
        for group in GROUPS:
            row = visible[group]
            now = row['now']
            selected = (aliases.get(now, now) if layout else
                        now[len(prefix):] if now.startswith(prefix) else now)
            members = set(row.get('all') or ())
            if any(self.wire(bank,n)[1] not in members for n in names):
                raise ProviderPending('正在更新节点列表，请稍后重试。')
            visible[group] = dict(row, all=list(names), now=selected)
        if 'GLOBAL' in visible:
            visible['GLOBAL'] = dict(visible['GLOBAL'], all=[n for n in visible['GLOBAL'].get('all',[])
                                      if n not in HIDDEN and not n.startswith(prefixes)])
        for key in {row[0] for row in layout.values()} or (bank,):
            for item in providers.get(key,{}).get('proxies') or ():
                wire = item.get('name','')
                if layout:
                    name = aliases.get(wire)
                    if name is None or layout[name][0] != key:
                        continue
                else:
                    if not wire.startswith(prefix):
                        continue
                    name = wire[len(prefix):]
                if (not valid_name(name) or not valid_name(item.get('type')) or name in visible
                        or name in HIDDEN or name in GROUPS or name.startswith(prefixes)):
                    raise Problem('订阅包含重复、保留或无效的节点名。')
                visible[name] = dict(item, name=name, **{'provider-name':'nodes', 'rw-revision':self.revision})
                if layout:
                    visible[name].update({'rw-source':layout[name][2], 'rw-original':layout[name][3]})
        if not set(names).issubset(visible):
            raise ProviderPending('未读取到完整的订阅节点。')
        return visible

    def raw_picks(self):
        data = self.core.live.raw.raw_proxies()
        return {g:data[g]['now'] for g in GROUPS}

    def choose(self, group, node):
        if self.core.live.failed or group not in GROUPS or node not in self.core.nodes or not self.core.owned():
            raise Problem('订阅已变化，请重新选择。')
        select(self.core.live.raw, group, self.wire(self.bank, node)[1])

    @contextmanager
    def staged(self):
        # The idle bank may still serve old requests. Never force an empty
        # provider reload during teardown (B18). Rewrite it on the next stage.
        # A retired or rejected subscription must not remain as a second
        # plaintext cache. The next stage always rewrites this file before PUT.
        try:
            yield
        finally:
            if not self.core.live.failed:
                idle = 'nodes' if self.bank == 'reserve' else 'reserve'
                self.layouts.pop(idle, None)
                for i in range(self.capacity):
                    try:
                        atomic(self.core.root/(self.key(idle,i)+'.yaml'), EMPTY)
                    except OSError:
                        # Core.close also clears any staging files.
                        pass

    def stage(self, raw, expected_count):
        # Legacy rows can have only a count. Indexed rows must identify the
        # precise public members before any health request or selector write.
        expected = None if isinstance(expected_count, int) else set(expected_count)
        if expected is not None:
            expected_count = len(expected)
        bank = 'nodes' if self.bank == 'reserve' else 'reserve'
        api = self.core.live.raw
        self.write(bank, raw, refresh=True)
        deadline = time.monotonic() + 3
        failures = 0
        while self.core.alive():
            check_stage()
            try:
                data = api.raw_proxies()
                check_stage()
                names = self.snapshot(data, bank)
            except (requests.ConnectionError, requests.Timeout) as exc:
                # Only repeat an idempotent status read, never the provider or selector PUT.
                failures += 1
                if failures >= 3 or time.monotonic() + .085 >= deadline:
                    raise Problem('读取新节点时本机内核没有响应，已保留原订阅。请刷新连接状态。') from exc
                time.sleep(.085)
                continue
            except ProviderPending:
                names = ()
            staged = {self.wire(bank,name)[1] for name in names}
            if (len(staged) == len(names) == expected_count and names
                    and (expected is None or set(names) == expected)
                    and all(staged.issubset(data.get(g, {}).get('all') or ()) for g in GROUPS)):
                return bank, names
            if time.monotonic() >= deadline:
                break
            time.sleep(.085)
        raise Problem('未确认五组都已载入新节点，已保留原订阅。')
