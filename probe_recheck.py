"""Bounded controller-only diagnostics. Call recheck_failures on a worker thread."""
import hashlib
import json
from dataclasses import dataclass, field, replace
import threading
import time
from urllib.parse import urlsplit

from app_rules import AppRuleError
from monitor import (ControllerHTTPError, ProbeScopeChanged, ProbeUnavailable, RELIABILITY_ROUTES,
                     controller_backoff, group_policy, members, nested_node, nested_stamp)
from quality import (ProbeResult, ProbeSummary, QualitySnapshotChanged, node_identity,
                     probe_policy, probe_shard, probe_summary, subscription_signature)
from source_priority import LOCAL_ID


MAX_NODES = 3
MAX_CROSS_TARGETS = 2
REVIEW_BUDGET = 35  # seconds before we stop dispatching new work
_TARGETS = (
    ('Cloudflare', ('cloudflare.com', 'cloudflare-dns.com'), 'https://cp.cloudflare.com/generate_204'),
    ('Google', ('gstatic.com', 'google.com', 'googleapis.com'), 'https://www.gstatic.com/generate_204'),
    ('Apple', ('apple.com', 'icloud.com'), 'https://www.apple.com/library/test/success.html'),
)
_gate = threading.Lock()


@dataclass(frozen=True)
class RecheckResult:
    """Display-only evidence. No node names, URLs, response bodies or selectable delays."""
    status: str
    same: ProbeSummary = field(default_factory=lambda: probe_summary({}, {}))
    cross: tuple = ()  # (fixed target caption, outcome) pairs
    retry_after: int = 0
    current_status: str = ''  # Same target only. Empty when current was not measured.

    @property
    def same_ok(self):
        return self.same.counts['success']

    @property
    def cross_ok(self):
        return sum(status == 'success' for _, status in self.cross)

    def text(self):
        reason = {
            'protected': 'Claude 和 Muse 仅允许当前节点单测，已跳过复核。',
            'empty': '没有可复核的本组节点。',
            'cooldown': '本次测速目标正在冷却，未发送请求。',
            'busy': '已有复核正在进行。',
            'cancelled': '已取消复核。',
            'outdated': '连接、节点或策略已变化，本次复核结果已丢弃。',
            'denied': '控制器拒绝访问，请检查连接凭据。',
            'throttled': '控制器限流，已暂停复核。',
            'budget': '已到复核时间上限，未继续发出请求。',
            'inconclusive': '未能确认复核结果，请检查控制器。',
            'recovered': '同址复测有响应，请留意是否间歇超时。',
            'cross_only': '仅对照目标有响应，请核对原测速目标及其线路。原测速仍未连通。',
            'unreachable': '抽样复测仍未连通，请检查网络、订阅和 TUN 冲突。',
        }[self.status]
        if self.retry_after:
            reason += f'请在 {self.retry_after} 秒后再试。'
        if self.same.counts:
            reason += f' 同址可达 {self.same_ok}/{sum(self.same.counts.values())}。'
            if self.status == 'recovered' and (note := self.same.transport_note()):
                reason += note
            if self.status == 'inconclusive' and not self.same_ok:
                reason += '原测速未连通，暂无有效复测证据。'
        if self.cross:
            labels = {'success':'可达', 'timeout':'超时', 'failed':'未连通', 'skipped':'无有效读数'}
            reason += ' 交叉验证仅供诊断，' + '、'.join(f'{k} {labels[v]}' for k, v in self.cross) + '。'
        return reason


def probe_identity(meta):
    """Fence live evidence by physical source as well as the history fingerprint."""
    identity = node_identity(meta)
    return (identity, meta[LOCAL_ID]) if LOCAL_ID in meta else identity


def submenu_state(settings, data, group):
    """Fence the selected path and the other routes named in its sharing notice."""
    child = data.get(group, {}).get('now')
    if not isinstance(child, str):
        return ()
    item = data.get(child, {})
    if 'all' not in item and not item.get('now') and str(item.get('type', '')).lower() != 'selector':
        return ()
    return tuple((target, nested_stamp(data, target, child, settings))
                 for target in settings.known_bindings.values()
                 if data.get(target, {}).get('now') == child)


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf-8', 'surrogatepass')).hexdigest()


def _version(row):
    return tuple(row.get(key) for key in (
        'id', 'revision', 'version', 'rw-revision', 'rw-source-id', 'provider-revision',
        'provider_version', 'providerRevision', 'updatedAt', 'generation', 'testUrl'))


def _scope_keys(settings, data, group):
    """Depend on the target's membership, active nested path and its other active parents."""
    keys = {group}
    selected = data.get(group, {}).get('now')
    if selected:
        keys.add(selected)
    if selected and 'all' in data.get(selected, {}):
        keys.update(g for g in settings.known_bindings.values() if data.get(g, {}).get('now') == selected)
        child = data[selected]
        if child.get('now'):
            keys.add(child['now'])
    else:
        keys.update(data.get(group, {}).get('all') or ())
    return keys


def target_dependencies(settings, data, group):
    """Frozen relevant versions. Ignore history, delay counters and unrelated branches."""
    keys = _scope_keys(settings, data, group)
    members = []
    for key in sorted(k for k in keys if isinstance(k, str)):
        row = data.get(key, {})
        members.append((key, row.get('type'), _version(row), row.get('now'),
                        tuple(row.get('all') or ()), probe_identity(row)))
    shared = tuple(sorted(submenu_state(settings, data, group)))
    return _digest((members, shared))


def target_cooling(settings, url):
    # A service backoff covers that endpoint (including explicit cross-target
    # checks). Pausing the monitor is not a ban on a user-requested read.
    if not getattr(settings, 'route_cooldowns', None):
        return False
    from standalone.backend import _cooling_probe
    return _cooling_probe(settings, url)


@dataclass(frozen=True, repr=False)
class RescueIdentity:
    """Internal equality evidence. Never export this object to a view or a log."""
    slot: str
    group: str
    network: str
    controller: str
    configuration: str
    provider: str
    target: str
    dependencies: str
    capture: str

    @classmethod
    def capture_from(cls, app, slot, network_epoch, network_key=''):
        s, data = app.s, app.data
        group = s.route_bindings.get(slot, '')
        backend = getattr(app, 'backend', None)
        core = getattr(backend, 'core', None)
        pools = getattr(core, 'pools', None)
        store = getattr(backend, 'sources', None)
        active = getattr(store, 'active', None) or {}
        if not isinstance(active, dict):
            active = {'id': getattr(active, 'id', None), 'blob': getattr(active, 'blob', None)}
        selected = tuple(getattr(store, 'selected', ()))
        rows = tuple((row['id'], row.get('blob'), row.get('blob_sha256'))
                     for row in getattr(store, 'items', ()) if row['id'] in selected)
        runtime = getattr(app, 'runtime', {}) or {}
        tun = runtime.get('tun')
        policy = group_policy(s, group) if group else {}
        keys = _scope_keys(s, data, group)
        providers = {data.get(name, {}).get('provider-name') or data.get(name, {}).get('provider')
                     for name in keys}
        def relevant(name, targets):
            versions = getattr(app, name, None)
            if isinstance(versions, dict):
                return tuple(sorted((str(k), v) for k, v in versions.items() if k in targets))
            return versions
        scope = getattr(data, 'priority_scope', None) or getattr(app, '_last_file_scope', None)
        profile = getattr(getattr(app, '_startup_window', None), 'profile', None)
        config = getattr(app, '_config_revision', None)
        config = getattr(config, 'digest', config)
        return cls(slot, group,
                   _digest((network_epoch, network_key, getattr(app, '_network_epoch', None))),
                   _digest((s.api, s.secret, bool(getattr(app, 'independent', False)),
                            getattr(app, '_controller_identity', None), id(core),
                            id(getattr(core, '_session_token', None)),
                            getattr(backend, 'engine_root', None), getattr(app, 'controller_identity', None),
                            getattr(app, '_controller_epoch', None), runtime.get('controller_id'))),
                   _digest((getattr(app, 'config_content_version', None), config, getattr(profile, 'identity', None),
                            getattr(app, 'profile_identity', None), getattr(app, '_profile_identity', None),
                            getattr(app, 'config_revision', None), getattr(s, slot + '_domains', ()))),
                   _digest((active.get('id'), active.get('blob'), rows, selected,
                            getattr(store, 'revision', None) if store and not rows and not active.get('blob') else None,
                            getattr(pools, 'bank', None), getattr(pools, 'revision', None),
                            getattr(scope, 'revision', None), relevant('provider_versions', providers),
                            relevant('provider_revision', providers), relevant('_provider_versions', providers))),
                   _digest((policy.get('probe_url', s.url), getattr(s, 'timeout', None),
                            {k: v for k, v in policy.items() if k not in
                             ('monitor_enabled', 'auto_switch_enabled', 'interval')})),
                   _digest((target_dependencies(s, data, group), relevant('group_versions', keys),
                            relevant('subgroup_versions', keys))),
                   _digest((runtime.get('mode'), tun.get('enable') if isinstance(tun, dict) else None,
                            getattr(app, '_home_proxy', None), getattr(app, '_home_pac', None))))


def diff_identity(before, after):
    if before == after:
        return ''
    if not isinstance(before, RescueIdentity) or not isinstance(after, RescueIdentity):
        return 'identity_changed'
    for field_name, reason in (('slot', 'group_changed'), ('group', 'group_changed'),
                               ('network', 'network_changed'), ('controller', 'controller_changed'),
                               ('provider', 'provider_changed'), ('target', 'target_changed'),
                               ('dependencies', 'dependency_changed'), ('configuration', 'configuration_changed'),
                               ('capture', 'capture_changed')):
        if getattr(before, field_name) != getattr(after, field_name):
            return reason
    return ''


def representative_nodes(data, group, names=None):
    """Current visible member first, then prefer unseen sources and protocols."""
    allowed = set(members(data, group))
    if names is not None:
        allowed.intersection_update((names,) if isinstance(names, str) else names)
    current = data.get(group, {}).get('now')
    kinds = {}
    for name in sorted(allowed):
        meta = data[name]
        source = meta.get('rw-source') or meta.get('provider-name') or meta.get('provider') or ''
        # A caption (or folded owner) can be common to several subscriptions.
        physical = meta.get(LOCAL_ID)
        kinds[name] = (physical if type(physical) is int else str(source),
                       str(meta.get('type') or '').casefold())
    chosen, sources, protocols, pairs = [], set(), set(), set()
    def priority(name):
        source, protocol = kinds[name]
        new_source = bool(source) and source not in sources
        new_protocol = bool(protocol) and protocol not in protocols
        return (name == current, new_source + new_protocol, new_source, kinds[name] not in pairs)
    while kinds and len(chosen) < MAX_NODES:
        name = max(kinds, key=priority)
        pair = kinds.pop(name)
        chosen.append(name)
        sources.add(pair[0])
        protocols.add(pair[1])
        pairs.add(pair)
    return chosen


def review_wait(settings):
    """Seconds left before a new diagnostic request may start on this controller."""
    return max(controller_backoff(settings, key) for key in ('snapshot', 'health', 'recheck', 'recheck_auth'))


def _pause(settings, error):
    code = getattr(error, 'status_code', None)
    denied = code in (401, 403) or any(key in str(error) for key in ('HTTP 401', 'HTTP 403'))
    if not denied and code != 429 and not isinstance(error, ProbeUnavailable):
        return RecheckResult('inconclusive')
    scope = 'recheck_auth' if denied else 'recheck'
    wait = controller_backoff(settings, scope, error.retry_after or 60)
    return RecheckResult('denied' if denied else 'throttled', retry_after=wait)


def recheck_failures(settings, data, *, group=None, names=None, source=None, valid=None):
    """Probe up to three members of one group, then at most two independent targets.

    Pass ControllerSource.capture(app) for the independent core, and a zero-argument
    valid() that stays true only for the originating session. No switches, history
    writes or changes to settings. A missing names filter permits direct members
    or just the verified current leaf of a manual submenu. An empty filter
    never widens the scope.
    """
    group = settings.group if group is None else group
    report, _ = _review(settings, data, group, names, source, valid, probe_shard)
    return report


def _review(settings, data, group, names, source, valid, shard, *, slot=None, signature=None):
    """Only the inventory caller may consume verified original-target successes."""
    if slot in RELIABILITY_ROUTES or any(settings.route_bindings.get(k) == group for k in RELIABILITY_ROUTES):
        return RecheckResult('protected'), {}
    if not _gate.acquire(blocking=False):
        return RecheckResult('busy'), {}
    try:
        return _run(settings, data, group, names, source, valid, shard, slot, signature)
    except (QualitySnapshotChanged, ProbeScopeChanged, AppRuleError):
        return RecheckResult('outdated'), {}
    except (ControllerHTTPError, ProbeUnavailable) as exc:
        return _pause(settings, exc), {}
    except Exception:
        # A provider can disappear mid-request. Never reflect raw exception
        # text or request URLs into the rescue report.
        return RecheckResult('inconclusive'), {}
    finally:
        _gate.release()


def _run(settings, data, group, names, source, valid, shard, slot, signature):
    from monitor import Controller

    if valid is not None and not valid():
        return RecheckResult('cancelled'), {}
    wait = review_wait(settings)
    if wait:
        status = 'denied' if controller_backoff(settings, 'recheck_auth') else 'throttled'
        return RecheckResult(status, retry_after=wait), {}
    # The inventory passes a slot and may consume recovered readings. Keep that
    # path direct-only. First aid can observe one leaf through its real parent.
    submenu = submenu_state(settings, data, group) if slot is None else ()
    first_aid = slot is None
    leaf = nested_node(data, group, settings) if submenu else ''
    selection = data.get(group, {}).get('now')
    if submenu:
        allowed = (names,) if isinstance(names, str) else names
        chosen = [leaf] if leaf and (allowed is None or leaf in allowed) else []
    else:
        chosen = representative_nodes(data, group, names)
    if not chosen:
        return RecheckResult('empty'), {}
    deadline = time.monotonic() + REVIEW_BUDGET
    policy = group_policy(settings, group)
    target = urlsplit(policy['probe_url'])
    host = (target.hostname or '').lower().rstrip('.')
    if (not host or target.scheme not in ('http', 'https')
            or target.username is not None or target.password is not None):
        return RecheckResult('inconclusive'), {}
    slot = slot or next((k for k, v in settings.route_bindings.items() if v == group), 'other')
    current = leaf or selection
    dependencies = target_dependencies(settings, data, group)
    source_core = getattr(source, 'core', None)
    session = getattr(source_core, '_session_token', None)
    bank = getattr(getattr(source_core, 'pools', None), 'bank', None)
    class ScopedSnapshot(dict):
        pass

    def scoped(snapshot):
        view = ScopedSnapshot((k, snapshot[k]) for k in _scope_keys(settings, snapshot, group) if k in snapshot)
        view.original = snapshot
        return view

    signature = signature or subscription_signature(scoped(data) if first_aid else data, settings.route_bindings)
    identities = {n: probe_identity(data[n]) for n in chosen}
    factory = type(source.controller(settings)) if source else Controller

    def cooling(url):
        live_guard = getattr(valid, '__dict__', {}).get('target_cooling')
        return live_guard(url) if live_guard is not None else target_cooling(settings, url)

    def active():
        if valid is not None and not valid():
            return False
        if source:
            source.check()
            if (getattr(source_core, '_session_token', None) is not session
                    or getattr(getattr(source_core, 'pools', None), 'bank', None) != bank):
                raise ProbeScopeChanged('复查时内核会话或节点池已变化。')
        return time.monotonic() < deadline

    if first_aid:
        # Keep quality.probe_shard's normal before/after checks intact. Only
        # this display-only controller projects fresh snapshots to the closure.
        class ScopedController(factory):
            def proxies(self):
                snapshot = super().proxies()
                if target_dependencies(settings, snapshot, group) != dependencies:
                    raise QualitySnapshotChanged(snapshot)
                return scoped(snapshot)
        factory = ScopedController

    def matches(snapshot):
        if isinstance(snapshot, ScopedSnapshot):
            snapshot = snapshot.original
        return (target_dependencies(settings, snapshot, group) == dependencies
                and snapshot.get(group, {}).get('now') == selection
                and (not leaf or submenu_state(settings, snapshot, group) == submenu)
                and probe_policy(group_policy(settings, group)) == probe_policy(policy)
                and all(n in snapshot and probe_identity(snapshot[n]) == key for n, key in identities.items()))

    def check(config, selected, timeout):
        if not matches(data):
            raise QualitySnapshotChanged(data)
        effective = group_policy(config, group)
        url = effective['probe_url']
        # probe_shard requires direct membership. Use the actual child without
        # rewriting the snapshot, inheriting the route's own URL for this call.
        if leaf:
            config = replace(config, group_policies={**config.group_policies, selection: effective})
        def available():
            return active() and not cooling(url)

        rows = shard(config, ((slot, selection if leaf else group),), data, available, factory,
                     expected_signature=signature, only_nodes=selected, snapshot_guard=matches,
                     review_timeout_ms=timeout)
        if not matches(data):
            raise QualitySnapshotChanged(data)
        return {n: item for (route, n), item in rows.items()
                if route == slot and n in selected and isinstance(item, ProbeResult) and item.url == url
                and (item.status in ('failed', 'timeout') or (item.status == 'success'
                     and type(item.delay) is int and 0 < item.delay <= 600000))}

    if cooling(policy['probe_url']):
        return RecheckResult('cooldown'), {}
    same = check(settings, chosen, 8000)
    summary = probe_summary({n: same[n].status if n in same else 'skipped' for n in chosen}, data)
    cross = []
    status = 'recovered' if summary.counts['success'] else 'inconclusive'
    if not summary.counts['success'] and not summary.counts['skipped']:
        for caption, domains, url in _TARGETS:
            if cooling(url) or any(host == domain or host.endswith('.' + domain) for domain in domains):
                continue
            if len(cross) == MAX_CROSS_TARGETS or not active():
                break
            # Copy just the effective group's policy. No original query, headers
            # or controller response can be carried into a comparison URL.
            policies = {**settings.group_policies, group: {**policy, 'probe_url': url}}
            control = replace(settings, group_policies=policies)
            node = chosen[len(cross) % len(chosen)]
            reading = check(control, [node], 3500).get(node)
            cross.append((caption, reading.status if reading else 'skipped'))
        if any(outcome == 'success' for _, outcome in cross):
            status = 'cross_only'
        elif cross and all(outcome in ('timeout', 'failed') for _, outcome in cross):
            status = 'unreachable'
    if not active():
        return RecheckResult('cancelled' if valid is not None and not valid() else 'budget'), {}
    if source:
        source.controller(settings)
    if not matches(data) or subscription_signature(scoped(data) if first_aid else data, settings.route_bindings) != signature:
        return RecheckResult('outdated'), {}
    result = RecheckResult(status, summary, tuple(cross),
                           current_status=same[current].status if current in same else '')
    return result, {} if leaf else {n: r for n, r in same.items() if r.status == 'success'}
