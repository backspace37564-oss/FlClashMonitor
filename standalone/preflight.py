"""Read an existing offline backend. No core, decryption, repair or proxy access."""
from dataclasses import dataclass, field
from hashlib import file_digest
import os
import stat

from monitor import region
from source_priority import resolve
from .policy_scope import (GROUPS, STAMP, compatible, connection_policy, fingerprint,
                           preselection_policy, selection_paused)
from .poolset import outline
from .source_groups import SourceGroups, cached
from .sources import Problem


@dataclass(frozen=True)
class Issue:
    code: str
    level: str
    page: str
    detail: str
    group: str = ''
    source_id: int | None = None


def _state(path):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(s.st_mode) or getattr(s, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _digest(path, seen, *, verify=True):
    seen[path] = _state(path)
    if seen[path] is None:
        return None
    if not seen[path][2]:
        return b''
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').digest() if verify else stream.read(1)


@dataclass(frozen=True)
class ManualSwitch:
    """One UI decision for one staged main subscription. Never a stored preference."""
    primary: int
    temporary: bool
    restoring: bool
    affected: tuple
    online: bool
    # No subscription or controller credentials in the prompt or repr.
    snapshot: tuple = field(repr=False)
    preselected: tuple = field(default=(), repr=False)


class ManualSwitchRequired(Problem):
    def __init__(self, proposal):
        self.proposal = proposal
        super().__init__('自动换点已暂停。原选点不在新范围内，请确认是否只为本次切换选点。',
                         code='manual_switch')


def verify_mix_resume(settings, previous, proposed, *, groups=None, changing_primary=False,
                      manual_groups=()):
    """Before offline commit, require paused picks to survive propose's origin remap."""
    for group in GROUPS:
        # propose already checked pins. A surviving pick may have lost its source suffix.
        if (group not in manual_groups and previous.get(group) and not proposed.get(group)
                and selection_paused(settings, group, groups, changing_primary=changing_primary)
                and not settings.group_policies.get(group, {}).get('pinned_node')):
            raise Problem(f'「{group}」已暂停换点。新的勾选会移除上次选点。'
                          '请保留原节点，或在「连接与订阅」手动选择主订阅。')


def needs_preselection(settings, group, saved, origins, area_map, *, groups=None):
    """Use the startup guard even when changing the mix removed the saved label."""
    if not selection_paused(settings, group, groups):
        return False
    try:
        connection_policy(settings, group, saved, origins, area_map, groups=groups)
    except Problem:
        return True
    return False


def _policies(store, settings, origins):
    from exit_regions import selection
    groups = cached(store)
    area_map = selection(store, origins, groups=groups or SourceGroups())
    places = {name: region(name,area_map) for name in origins}
    available = set(places.values())
    # Core initializes all selectors, but an unused one has no region editor.
    bound = settings.known_bindings.values()
    for group in GROUPS:
        _, _, pin, proof, areas, explicit = preselection_policy(settings, group)
        saved = store.picks.get(group)
        missing = group in store.picks and saved not in origins
        order = resolve(settings.group_policies.get(group, {}), True, getattr(groups, 'owners', None))
        if order.blocked and groups is None:
            yield Issue('source.unverified', 'warning', 'groups', '来源归属尚未核对，请先确认主备来源。', group)
        if pin:
            if pin not in origins:
                yield Issue('pin.missing', 'error', 'routes', '锁定节点不在勾选范围，请解除锁定或恢复勾选。', group)
            elif STAMP not in settings.group_policies[group]:
                yield Issue('pin.legacy', 'warning', 'routes', '旧锁定仅凭名称匹配，无法区分同名来源。请解除后重新核对。', group)
            elif proof != fingerprint(pin, origins[pin]):
                yield Issue('pin.origin', 'error', 'routes', '锁定来源与当前节点不符，请恢复原组合或解除锁定。', group)
            elif group in bound and (areas or explicit) and places[pin] not in areas:
                yield Issue('pin.region', 'warning', 'routes', '锁定优先于候选地区，请核对是否仍要保留锁定。', group)
        elif group in bound and explicit and not areas:
            keep = saved in origins
            detail = ('只保留原选点，不会自动改选。' if keep else '没有可保留的选点，请先选择地区再连接。')
            yield Issue('regions.empty', 'warning' if keep else 'error', 'groups', '候选地区已清空。' + detail, group)
        elif needs_preselection(settings, group, saved, origins, area_map, groups=groups):
            page = 'groups' if group in bound else 'routes'
            reason = ('来源归属已变化' if order.blocked and groups is not None else
                      '自动切换已暂停' if settings.paused else '通道冷却中')
            action = '请先预选节点。' if page == 'groups' else '请核对通道绑定。'
            yield Issue('pick.paused', 'error', page, reason + '，当前范围内没有可恢复的选点。' + action, group)
        elif group not in bound:
            if areas and available.isdisjoint(areas):
                yield Issue('regions.none', 'error', 'routes', '未绑定的内置组仍需初始化。请先恢复绑定再调整地区，或补选对应节点。', group)
        elif areas and available.isdisjoint(areas):
            yield Issue('regions.none', 'error', 'groups', '当前没有' + '、'.join(areas)
                        + '节点。请调整候选地区，或在全部节点补选后应用。', group)
        elif areas and saved in places and places[saved] not in areas:
            yield Issue('pick.outside', 'warning', 'groups', '上次选点已超出所选地区，连接时会在所选地区内重选。', group)
        elif missing:
            yield Issue('pick.missing', 'warning', 'inventory', '上次选点已失效。连接时将重新选点，也可提前预选。', group)


def _scan(store, settings, seen):
    if store.recovery_required:
        yield Issue('catalog.recover', 'error', 'sources', '目录需要恢复，请先查看恢复方案，保留旧文件。')
        return
    if _digest(store.index, seen) != store.revision:
        yield Issue('catalog.changed', 'error', 'sources', '磁盘目录与当前列表不一致，请保留现有文件，核对目录后重开软件。')
        return
    if store.revision is not None:
        try:
            seen[store.sync_marker] = _state(store.sync_marker)
            bad = (store.backup_warning or seen[store.sync_marker] is not None
                   or _digest(store.backup, seen) != store.revision)
        except OSError:
            bad = True
        if bad:
            yield Issue('catalog.mirror', 'warning', 'sources', '恢复副本未确认同步，请检查磁盘空间和权限，保留主目录。')
    valid_routes = compatible(settings)
    if not valid_routes:
        yield Issue('routes.invalid', 'error', 'routes', '专用通道须分别绑定内置组，国产模型必须直连，其他流量可直连。')
    if not store.active:
        yield Issue('catalog.empty', 'info', 'sources', '尚无已启用订阅，请先导入并选择。')
        return
    selected = set(store.selected)
    blocked = False
    for row in store.items:
        key = row['id']
        if key not in selected:
            # Inventory indexes every unnamed legacy row. Never open an inactive payload.
            if not row.get('names'):
                try:
                    path = store.file(row)
                    state = seen[path] = _state(path)
                except (OSError, Problem):
                    state = None
                if not state or not state[2]:
                    yield Issue('inventory.legacy', 'warning', 'sources',
                                '未启用的旧订阅文件缺失、为空或不可访问，会阻止加载全部节点。请核对原文件。', source_id=key)
            continue
        try:
            path = store.file(row)
            digest = _digest(path, seen, verify='blob_sha256' in row)
        except (OSError, Problem):
            digest = None
        if not digest:
            blocked = True
            yield Issue('file.unreadable', 'error', 'sources', '已选文件缺失、为空或无法读取，请核对文件及权限。', source_id=key)
        elif 'blob_sha256' in row and digest.hex() != row['blob_sha256']:
            blocked = True
            yield Issue('file.mismatch', 'error', 'sources', '密文与目录记录不符，请恢复对应文件或重新导入。', source_id=key)
        elif not row.get('names'):
            blocked = True
            yield Issue('file.names', 'warning', 'inventory', '旧目录缺少节点列表，请打开全部节点完成索引后重查。', source_id=key)
        elif 'blob_sha256' not in row:
            yield Issue('file.legacy', 'info', 'sources', '旧文件暂无摘要，无法核对历史归属。请确认来源后再预选。', source_id=key)
    if blocked:
        return
    try:
        _, origins = outline(store.items, store.selected, store.mix.get('excluded', {}))
    except Problem:
        yield Issue('pool.invalid', 'error', 'inventory', '请检查勾选来源、空分组和显示名冲突，每份至少保留一个节点。')
        return
    if not valid_routes:
        return
    yield from _policies(store, settings, origins)


def check(backend, settings):
    """Return issues for the committed offline selection only."""
    def busy():
        return backend._connection_lock.locked() or backend.core is not None or backend._lease_tag is not None

    if busy():
        return (Issue('session.busy', 'warning', 'sources', '连接或任务尚未结束，请确认断开后重查。'),)
    store = backend.sources
    token = backend._selection_epoch, store.revision
    seen = {}
    try:
        if os.name == 'nt':
            from ctypes import windll
            root = store.folder.anchor
            if len(root) != 3 or windll.kernel32.GetDriveTypeW(root) not in (2, 3, 6):
                raise OSError
        for folder in (*reversed(store.folder.parents), store.folder):
            try:
                attrs = folder.lstat()
            except FileNotFoundError:
                break
            if stat.S_ISLNK(attrs.st_mode) or getattr(attrs, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError
        issues = list(_scan(store, settings, seen))
        if (busy() or store is not backend.sources or token != (backend._selection_epoch, store.revision)
                or any(_state(p) != state for p, state in seen.items())):
            return (Issue('session.changed', 'warning', 'sources', '检查期间连接或文件变化，结果已作废，请重新自查。'),)
    except OSError:
        return (Issue('catalog.io', 'error', 'sources', '无法核对目录，请确认使用本地目录并检查读取权限。'),)
    return tuple(sorted(issues, key=lambda f: ('error', 'warning', 'info').index(f.level)))
