"""Bounded controller-only diagnostics. Call recheck_failures on a worker thread."""
from dataclasses import dataclass, field, replace
import threading
import time
from urllib.parse import urlsplit

from app_rules import AppRuleError
from monitor import (ControllerHTTPError, ProbeUnavailable, RELIABILITY_ROUTES,
                     controller_backoff, group_policy, members)
from quality import (ProbeResult, ProbeSummary, QualitySnapshotChanged, node_identity,
                     probe_policy, probe_shard, probe_summary, subscription_signature)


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
            if self.status == 'inconclusive' and not self.same_ok:
                reason += '原测速未连通，暂无有效复测证据。'
        if self.cross:
            labels = {'success':'可达', 'timeout':'超时', 'failed':'未连通', 'skipped':'无有效读数'}
            reason += ' 交叉验证仅供诊断，' + '、'.join(f'{k} {labels[v]}' for k, v in self.cross) + '。'
        return reason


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
        kinds[name] = str(source), str(meta.get('type') or '').casefold()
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
    writes or changes to settings. A missing names filter means all direct members
    are eligible for sampling. An empty filter never widens the scope.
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
    except (ControllerHTTPError, ProbeUnavailable) as exc:
        return _pause(settings, exc), {}
    except (QualitySnapshotChanged, AppRuleError):
        return RecheckResult('outdated'), {}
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
    current = data[group].get('now')
    signature = signature or subscription_signature(data, settings.route_bindings)
    identities = {n: node_identity(data[n]) for n in chosen}
    factory = type(source.controller(settings)) if source else Controller

    def active():
        if valid is not None and not valid():
            return False
        if source:
            source.check()
        return time.monotonic() < deadline

    def matches(snapshot):
        return (snapshot.get(group, {}).get('now') == current
                and probe_policy(group_policy(settings, group)) == probe_policy(policy)
                and all(node_identity(snapshot.get(n, {})) == key for n, key in identities.items()))

    def check(config, selected, timeout):
        rows = shard(config, ((slot, group),), data, active, factory, expected_signature=signature,
                     only_nodes=selected, snapshot_guard=matches, review_timeout_ms=timeout)
        url = group_policy(config, group)['probe_url']
        return {n: item for (route, n), item in rows.items()
                if route == slot and n in selected and isinstance(item, ProbeResult) and item.url == url
                and (item.status in ('failed', 'timeout') or (item.status == 'success'
                     and type(item.delay) is int and 0 < item.delay <= 600000))}

    same = check(settings, chosen, 8000)
    summary = probe_summary({n: same[n].status if n in same else 'skipped' for n in chosen}, data)
    cross = []
    status = 'recovered' if summary.counts['success'] else 'inconclusive'
    if not summary.counts['success'] and not summary.counts['skipped']:
        for caption, domains, url in _TARGETS:
            if any(host == domain or host.endswith('.' + domain) for domain in domains):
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
    if not matches(data) or subscription_signature(data, settings.route_bindings) != signature:
        return RecheckResult('outdated'), {}
    return RecheckResult(status, summary, tuple(cross)), {n: r for n, r in same.items() if r.status == 'success'}
