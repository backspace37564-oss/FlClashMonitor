"""The standby editor uses exactly the policy checked by the live worker."""
from dataclasses import dataclass
from tkinter import messagebox

from monitor import candidate_pool, group_policy, route_cooldown_remaining
from source_priority import FIELD as ORDER
from . import pair_policy, session_pairs


@dataclass(frozen=True)
class PairView:
    group: str
    active: bool
    label: str
    note: str
    tag: str
    current: str = ''
    other: str = ''
    revision: str = ''
    ready: bool = False


def view(app, group):
    if not group or not app.independent:
        return None
    policy = group_policy(app.s, group)
    saved = policy.get(pair_policy.FIELD)
    core = getattr(getattr(app, 'backend', None), 'core', None)
    data = getattr(app, 'data', {}) or {}
    current = data.get(group, {}).get('now')
    pairs = session_pairs.current(core)
    proof = pair_policy.partner(pairs, current)
    if not saved and not (proof and pair_policy.allowed(app.s, group)):
        return None
    if not proof or (saved and proof.tag != saved):
        return PairView(group, True, '解除同机备用', '同机备用已绑定。连接时会重新核对这对会话。', saved)
    tag = saved or proof.tag
    revision = getattr(getattr(core, 'pools', None), 'revision', None)
    ready = False
    if (not revision or getattr(app, 'connection_stale', False) or not app._live()
            or any(data.get(n, {}).get('rw-revision') != revision for n in (current, proof.other))):
        note = '请刷新当前线路，再核对同机备用。'
    elif policy.get(ORDER):
        note = '已指定主备来源。如需只在两条会话间切换，请先重置来源顺序。'
    elif policy.get('pinned_node'):
        note = '锁定节点时不自动换会话。'
    elif not pair_policy.scoped(pairs, current, app.s, group, {**policy, pair_policy.FIELD: tag},
                                candidate_pool(data, group, policy).nodes):
        note = '请先勾选两条会话所在的地区，核对后再启用。'
    else:
        ready = True
        cooling = any(route_cooldown_remaining(app.s, slot) for slot, target in app.s.known_bindings.items()
                      if target == group)
        mode = ('可启用' if not saved else '已暂停' if app.s.paused else
                '仅手动' if not policy['auto_switch_enabled'] else '冷却中' if cooling else '已启用')
        note = f'同机备用{mode} · 当前 {current}，备用 {proof.other}。仅适用于 TCP。'
    return PairView(group, bool(saved), '解除同机备用' if saved else '启用同机备用',
                    note, tag, current, proof.other, revision or '', ready)


def toggle(panel):
    app = panel.app
    state = panel.pair_view

    def valid():
        return (state is not None and (state.active or state.ready)
                and not any(getattr(app, k, False) for k in (
                    'config_read_failed', 'local_task', 'busy', 'runtime_busy', 'override_cancel', 'closing'))
                and state == view(app, panel.group()))

    if not valid():
        panel.refresh()
        app.display('线路已变化或正在核验。请等待刷新后重试。', '#deab22')
        return
    name = state.group
    options = app.s
    if not state.active:
        message = (f'「{name}」将开启定时测速和本组自动切换。\n\n'
                   f'当前会话　{state.current}\n备用会话　{state.other}\n\n'
                   '当前会话连续两次测速失败，且备用测通时才切换。不会按速度抢回，也不会换到第三个节点。'
                   '现有连接可能仍走原会话。两条会话不保证公网 IP 一致。\n\n'
                   '总暂停、冷却和节点锁定仍有效。是否启用？')
        if not messagebox.askyesno('启用同机备用', message, default='no', parent=app.root):
            return
    if options != app.s or not valid():
        panel.refresh()
        app.display('确认期间线路或设置已变化，未更改主备。', '#deab22')
        return
    policy = group_policy(options, name)
    if state.active:
        policy.pop(pair_policy.FIELD, None)
        policy['auto_switch_enabled'] = False
        note = '已解除同机备用，并关闭本组自动切换。'
    else:
        policy.update({pair_policy.FIELD: state.tag, 'monitor_enabled': True, 'auto_switch_enabled': True})
        note = '已启用同机备用，当前节点保持不变。'
    if app.save(group_policies={**options.group_policies, name: policy}):
        panel.refresh()
        if panel.on_saved:
            panel.on_saved()
        app.display(note, '#219b67')
