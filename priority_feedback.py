"""Read-only source preference hints from already published selector snapshots."""

from dataclasses import dataclass, field
import hashlib
import time

from monitor import (candidate_pool, group_policy, local_controller_port, nested_candidate_pool,
                     nested_node, route_cooldown_remaining)
from source_priority import (ClassicScope, FIELD, FOLDS, LOCAL_ID, LOCAL_OWNER, provider_key,
                             resolve, snapshot_sources, validate_folds, validate_order)
from standalone import pair_policy


@dataclass(frozen=True)
class Feedback:
    title: str
    detail: str
    # Internal candidate names may contain private captions. Never include them in a log.
    preferred_candidates: tuple[str, ...] = field(repr=False)
    using_preferred: bool


def _classic_scope(app):
    """No classic_scope() here. File reads and probes belong to the worker."""
    if getattr(app, "_profile_confirming", False):
        return None
    s, data = app.s, app.data
    if not local_controller_port(s.api):
        return ('controller', s.api) if s.api else None
    origin = getattr(data, 'origin', None)
    if origin and (not isinstance(origin, tuple) or len(origin) < 2):
        return None
    if origin and (getattr(origin, 'api', s.api) != s.api or
                   (hasattr(origin, 'secret_digest') and
                    origin.secret_digest != hashlib.sha256(s.secret.encode('utf-8')).digest())):
        return None
    subscription = getattr(getattr(app, '_home_subscription', None), 'current', None)
    known = getattr(app, '_subscription_identity', None)
    profile = origin[1] if origin else known
    published = getattr(app, '_priority_scope', None)
    attached = getattr(data, 'priority_scope', None)
    if isinstance(attached, ClassicScope) and isinstance(published, ClassicScope) and attached != published:
        return None
    proof = attached if isinstance(attached, ClassicScope) else published
    if profile is None and isinstance(attached, ClassicScope):
        profile = attached.profile
    if (type(profile) is not int or not 0 <= profile < 2**63 or known not in (None, profile)
            or getattr(subscription, 'identity', None) not in (None, profile)):
        return None
    if isinstance(proof, ClassicScope):
        return proof if proof.matches(s, profile, origin) else None
    return profile


def _empty_file(app, scope, preferred):
    """Absence from a selector alone is not proof that a provider loaded zero rows."""
    if not isinstance(scope, (ClassicScope, int)):
        return False
    from classic_multisub import hydration_status
    report = hydration_status(app)
    if not report or report.profile_id != getattr(scope, 'profile', scope):
        return False
    loaded = {item.get('provider-name') for item in app.data.values()
              if isinstance(item.get('provider-name'), str)}
    for row in report.sources:
        if row.count != 0 or row.name in loaded:
            continue
        if provider_key(scope, row.name) == preferred:
            return True
        if (isinstance(scope, ClassicScope) and row.profile_id is not None
                and provider_key(row.profile_id, 'default') == preferred):
            if any(label == row.name and pid == row.profile_id for label, pid, _ in scope.sources):
                return True
    return False


def _independent(app, group, pool, policy):
    """Use committed bank identities, never staged owners or catalog display aliases."""
    backend = getattr(app, 'backend', None)
    core, store = getattr(backend, 'core', None), getattr(backend, 'sources', None)
    revision = getattr(getattr(core, 'pools', None), 'revision', None)
    picks = getattr(core, 'last_picks', None)
    if (not store or getattr(store, 'recovery_required', False) or not revision or not picks
            or picks[0] != revision or picks[1].get(group) != pool.current
            or getattr(getattr(core, 'live', None), 'failed', False)
            or getattr(core, 'staged_source_ids', None) is not None):
        return None
    settings = getattr(core, 'settings', None)
    if settings and (settings.api, settings.secret) != (app.s.api, app.s.secret):
        return None
    owners = getattr(getattr(core, 'source_groups', None), 'owners', {})
    state = resolve(policy, True, owners)
    if not state.order or state.blocked:
        return None
    active = set(store.selected)
    physical = getattr(core, 'source_ids', {})
    assigned = getattr(core, 'source_owners', {})
    for name in pool.members:
        row = app.data[name]
        key = row.get(LOCAL_ID)
        if (type(key) is not int or key <= 0 or key not in active or physical.get(name) != key
                or row.get('rw-revision') != revision):
            return None
        owner = owners.get(key, key)
        if (type(owner) is not int or owner <= 0 or type(row.get(LOCAL_OWNER, key)) is not int
                or row.get(LOCAL_OWNER, key) != owner or assigned.get(name, key) != owner):
            return None
    mapped = snapshot_sources(app.data, pool.members, state.order, independent=True)
    inactive = state.order[0] not in {owners.get(key, key) for key in active}
    saved = getattr(store, 'picks', {}).get(group) == pool.current
    return state.order[0], mapped, inactive, saved


def _restored(app, group, current, result):
    # The remembered pick is updated after a manual change, too. Only the
    # confirmed startup switch identifies the reason for this selection.
    change = getattr(result, 'switch', None)
    return (not app.independent and not getattr(app.data, 'manual', False)
            and change is not None and result.group == group and not result.error
            and not result.retry_after and result.current == current == change.new
            and change.old != current and change.reason.startswith('启动时恢复上次选点 · '))


def status(app, group) -> Feedback | None:
    """Return a display hint or None. Candidates are in-scope names, never tested winners."""
    s, data = getattr(app, 's', None), getattr(app, 'data', None)
    if not s or not data or not group or group in ('GLOBAL', 'REJECT', 'DIRECT'):
        return None
    raw = s.group_policies.get(group, {})
    if not raw.get(FIELD) or raw.get(pair_policy.FIELD) or raw.get('awaiting_initial_regions'):
        return None
    slots = [slot for slot, bound in s.known_bindings.items() if bound == group]
    if (len(slots) != 1 or slots[0] == 'domestic'
            or str(data.get(group, {}).get('type', '')).lower() != 'selector'
            or any(getattr(app, key, False) for key in (
                'connection_stale', 'config_read_failed', '_watch_degraded', '_home_failed_runtime',
                'connection_loss', '_port_misses', 'local_task', 'changing_live', 'closing'))
            or getattr(app, 'override_cancel', None) is not None or group in getattr(data, 'unverified', ())):
        return None
    slot = slots[0]
    mode = (getattr(app, 'runtime', None) or {}).get('mode')
    finding = getattr(app, 'route_evidence', {}).get(slot)
    result = getattr(app, 'route_results', {}).get(group)
    if (mode not in (None, '', 'rule') or slot in getattr(app, 'route_conflicts', {})
            or getattr(finding, 'level', None) == 'error'
            or (slot == 'other' and getattr(app, 'live_other_target', '') not in ('', None, group))
            or getattr(result, 'pending', None)):
        return None
    try:
        order = validate_order(raw[FIELD])
        validate_folds(raw.get(FOLDS, ()))
    except ValueError:
        return None
    if not hasattr(app, 'independent') or type(order[0]) is not (int if app.independent else str):
        return None
    policy = group_policy(s, group)
    pool = (nested_candidate_pool(data, group, policy, s) if nested_node(data, group, s)
            else candidate_pool(data, group, policy))
    if not pool.current or pool.current not in pool.members:
        return None
    if app.independent:
        verified = _independent(app, group, pool, policy)
        if not verified:
            return None
        preferred, mapped, inactive, saved = verified
    else:
        order = resolve(policy, False).order
        scope = _classic_scope(app)
        if not order or scope is None:
            return None
        preferred = order[0]
        mapped = snapshot_sources(data, pool.members, order, scope)
        inactive = False
        origin = getattr(data, 'origin', None)
        saved = getattr(origin, 'selected', {}).get(group) == pool.current
    if pool.current not in mapped:
        return None
    using = mapped[pool.current] == preferred
    candidates = tuple(n for n in pool.nodes if mapped.get(n) == preferred)
    pinned = policy['pinned_node']
    if pinned and pinned != pool.current:
        return None
    if using:
        monitoring = (mode == 'rule' and getattr(finding, 'level', None) == 'ok'
                      and policy['monitor_enabled'] and not route_cooldown_remaining(s, slot)
                      and getattr(app, 'group_retry_until', {}).get(group, 0) <= time.monotonic())
        title = '首选来源 · 监控中' if monitoring else '正在用首选'
        detail = '本组当前出口来自首选来源。'
    elif inactive:
        title, detail = '首选来源未启用', '本组正在用备用，首选来源不在已启用的订阅中。'
    elif preferred not in mapped.values():
        if not app.independent and _empty_file(app, scope, preferred):
            title, detail = '首选来源暂未载入', '本组正在用备用，最近核对的首选来源为 0 个节点。'
        elif len(mapped) != len(pool.members):
            return None
        else:
            title, detail = '本组未见首选来源', '本组正在用备用，当前组内没有匹配首选来源的节点。'
    else:
        title = '正在用备用'
        if _restored(app, group, pool.current, result):
            title += ' · 上次出口已恢复'
        detail = '当前出口与已保存选点一致。' if saved else ''
        if candidates:
            detail += f'已选地区有 {len(candidates)} 个首选节点。设置首选只调整选点顺序，不会立即切回。'
        elif pool.regions:
            detail += '首选来源在本组已选地区没有候选。'
        else:
            detail += '本组尚未选择候选地区。'
    if pool.regions and pool.current not in pool.nodes:
        detail += '当前出口不在已选地区。'
    if pinned:
        detail += '当前节点已锁定。'
    elif s.paused:
        detail += '自动切换已暂停。'
    elif not policy['monitor_enabled']:
        detail += '本组仅手动测速。'
    elif not policy['auto_switch_enabled']:
        detail += '日常自动换点已关闭。'
    return Feedback(title, detail, candidates, using)
