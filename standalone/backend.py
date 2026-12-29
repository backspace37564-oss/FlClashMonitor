"""One active local backend per desktop instance. No discovery or FlClash database."""
from dataclasses import replace
from functools import wraps
from pathlib import Path
import ctypes
from ctypes import wintypes as wt
import hashlib
import math
import json
import os
import re
import subprocess
import sys
import time
from threading import Lock
from urllib.parse import urlsplit

from file_ops import atomic_write, checked_bytes, file_revision, unlink_verified
from app_rules import AppRuleError
from monitor import _pool_areas, group_policy, DEFAULT_ROUTE_BINDINGS, route_cooldown_remaining
from subscription_summary import StartupProfile
from .engine import Core, GROUPS, ROUTES, connection_choice, inspect, prepare_registry, selection_region_note, clean_sessions
from .live import select, selection_scope
from source_priority import FIELD as SOURCE_PRIORITY, stamp as source_stamp
from .policy_scope import (compatible, connection_policy, verify_pins, preselection_label,
                           preselection_policy, selection_paused, target_sources, source_owners, staged_groups,
                           SelectionOperation, selection_operation, retain_only)
from .poolset import propose, prepare, remapped_picks, validate_transition
from exit_regions import target_areas
import app_routes
import app_rules
from .proxy import Lease, lease_pending
from .sources import Problem, Sources, catalog_guard, fetch, LIMIT
from . import pair_policy, session_pairs
from .capture_errors import CaptureProblem
from .startup_health import measure, startup_delays

DISCONNECTED = 'http://127.0.0.1:1'


def detached(settings):
    return replace(settings, api=DISCONNECTED, secret='')


def _cooling_probe(settings, url):
    """A shared or custom probe can point at a different group's cooling service."""
    if not settings.route_cooldowns:
        return False
    host = (urlsplit(url).hostname or '').lower().rstrip('.')
    for slot, group in settings.known_bindings.items():
        if not route_cooldown_remaining(settings, slot):
            continue
        domains = (*ROUTES['domains'].get(slot, ()), *getattr(settings, slot + '_domains', ()))
        for domain in domains:
            suffix = domain.lower().rstrip('.')
            if host == suffix or host.endswith('.' + suffix):
                return True
        probe = settings.group_policies.get(group, {}).get('probe_url')
        if probe and host == (urlsplit(probe).hostname or '').lower().rstrip('.'):
            return True
    return False


def _uses_listener(raw, port):
    """Only a complete read can prove that this listener is no longer needed."""
    def field(name, kind, default):
        row = raw.get(name) if name == 'AutoConfigURL' else raw[name]
        if row is None:
            return default
        if (not isinstance(row, (list, tuple)) or len(row) != 2 or row[1] not in kind
                or type(row[0]) is not type(default)):
            raise ValueError
        return row[0]

    enabled = field('ProxyEnable', (4,), 0)
    if enabled not in (0, 1):
        raise ValueError
    server = field('ProxyServer', (1, 2), '') if enabled else ''
    pac = field('AutoConfigURL', (1, 2), '')
    if enabled and not server.strip():
        raise ValueError
    # Per-protocol proxy lists, URL authorities and IPv6 loopback.
    pattern = (rf'(?:^|[=;,\s/@])(?:localhost\.?|127(?:\.\d{{1,3}}){{1,3}}|'
               rf'\[(?:::1|0:0:0:0:0:0:0:1|::ffff:127\.0\.0\.1)\]|0\.0\.0\.0)'
               rf':0*{port}(?=$|[;,\s/?#])')
    if re.search(pattern, server.strip(), re.I):
        return True
    if not pac.strip():
        return False
    # Do not mistake an unrelated query parameter for the PAC server.
    address = os.path.expandvars(pac.strip())
    parsed = urlsplit(address if '://' in address else '//' + address.lstrip('/'))
    if not parsed.hostname:
        return bool(re.search(pattern, address, re.I))
    host = parsed.hostname.rstrip('.')
    if ':' in host:
        host = '[' + host + ']'
    selected = parsed.port or {'http': 80, 'https': 443}.get(parsed.scheme)
    return bool(re.search(pattern, f'{host}:{selected}', re.I))


def _connection_edit(method):
    """Keep a staged provider and its files alive until commit or rollback."""
    @wraps(method)
    def edit(self, *args, **kwargs):
        lock = self.__dict__.setdefault('_connection_lock', Lock())
        if not lock.acquire(blocking=False):
            raise Problem('正在连接、断开或切换订阅，请稍后刷新。')
        try:
            return method(self, *args, **kwargs)
        finally:
            lock.release()
    return edit


class Backend:
    def __init__(self, root, registry=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lease = Lease(self.root, registry)
        try:
            self.recovery_note = self.lease.release()
        except (OSError, Problem, ValueError, TypeError, KeyError):
            self.recovery_note = '上次系统代理未能还原，已保留原记录。请到「连接与订阅」重试还原。'
        self._lease_tag = None
        self._verify_listener = None
        self._listener_claim = None
        self._read_listener_claim()
        self.sources = Sources(self.root)
        self._connection_lock = Lock()
        self.selection_cancel = None
        self.selection_valid = None
        self.start_status = ''
        self.start_gate = None
        self._selection_epoch = object()
        self.core = None
        self._closing_core = None
        self.engine_root = self.root/'offline'
        self.guard = registry is None
        self._fetch_cooldowns = {}
        if clean_sessions(self.root):
            self.recovery_note += ' 部分运行文件归属或占用情况待核对，已保留原文件。'

    def app_controller(self, settings):
        core = self.core
        if (core is None or not core.live or core.live.failed or core.live.root != self.engine_root
                or not settings.secret or (settings.api, settings.secret) != (core.settings.api, core.settings.secret)
                or core.api.owner is not core or not core.owned() or self.core is not core):
            raise AppRuleError('本机内核或订阅已变化，请重新连接并刷新应用分流。')
        return core.api

    def state(self, root):
        core = self.core
        if core is None or not core.live or core.live.root != root or self.engine_root != root:
            raise AppRuleError("请先在「连接与订阅」启动本机代理。")
        return core.state()

    def listeners(self):
        core = self.core
        return list(core.listeners) if core and core.owned() else []

    def profile(self, settings):
        core = self.core
        p = self.sources.active
        if (not core or not p or not core.live or not core.pools or not core.child
                or (core.settings.api, core.settings.secret) != (settings.api, settings.secret)
                or not core.owned() or core.live.failed):
            return StartupProfile()
        return StartupProfile(p['id'], (core.pools.revision,core.child.pid), self.sources.picks.copy())

    def add(self, name='', link='', file=None, old=None, *, settings=None, keep_selection=False,
            snapshot=None, preview=False, review=None, rollback=False):
        epoch = getattr(self, '_selection_epoch', None)
        revision = getattr(self.sources, 'revision', None)
        existing = None
        if ((preview or review is not None or rollback) and not old
                or (preview and review is not None)
                or (rollback and (snapshot is not None or file is not None))):
            raise Problem('请重新选择要更新的订阅。')
        if sum((bool(link), file is not None, snapshot is not None)) > 1:
            raise Problem('请一次选择一种订阅来源。')
        if old is not None:
            if old not in self.sources.items:
                raise Problem("订阅已变化，请重新选择。")
            if (link or (snapshot is not None and (old['web'] or snapshot.online or not snapshot.matches(old)))
                    or (file is not None and old['web'])
                    or (not rollback and not old['web'] and snapshot is None and
                        ('provider_key' in old or 'profile_id' in old))):
                raise Problem('更新来源与原订阅不符，请重新核对。')
            name = old['name']
            link, existing = self.sources.read(old)
        if review is not None:
            checked, checked_header = review.unpack(self.sources, old)
            if review.rollback != rollback:
                raise Problem('操作与预检不一致。')
        if rollback:
            raw, header = self.sources.previous_version(old), ''
        elif snapshot is not None:
            from .flcache import read
            snapshot, link, raw = read(snapshot)
            name, header = name.strip() or snapshot.label, ''
        elif file is not None:
            from .flcache import read_local
            raw, header = read_local(file), ''
        elif review is not None:
            raw, header = checked, checked_header
        else:
            key = hashlib.sha256(link.strip().encode('utf-8')).hexdigest()
            now = time.monotonic()
            for expired_key in [k for k, ts in self._fetch_cooldowns.items() if ts <= now]:
                self._fetch_cooldowns.pop(expired_key, None)
            until = self._fetch_cooldowns.get(key, 0.0)
            if until > now:
                wait = max(1, int(math.ceil(until - now)))
                raise Problem(f"订阅服务器正在冷却，请在 {wait} 秒后重试。",
                              code='cooldown', retry_after=wait, retryable=True)
            try:
                raw, header = fetch(link)
            except Problem as exc:
                delay = exc.retry_after
                if exc.retryable and delay is None and exc.code == 'rate_limited':
                    delay = 30
                if exc.retryable and delay and delay > 0:
                    self._fetch_cooldowns[key] = time.monotonic() + delay
                raise
            self._fetch_cooldowns.pop(key, None)
        if review is not None and (raw != checked or header != checked_header):
            raise Problem('预检后订阅内容已变化，请重新确认。')
        return self._save_download(name, link, raw, header, old, existing, epoch, revision,
                                   settings, keep_selection, snapshot, preview, review, rollback)

    @_connection_edit
    def _save_download(self, name, link, raw, header, old, existing, epoch, revision,
                       settings, keep_selection, snapshot, preview, review, rollback):
        if epoch is not getattr(self, '_selection_epoch', None) or revision != getattr(self.sources, 'revision', None):
            raise Problem('读取期间连接或订阅目录已变化，请刷新后重试。')
        active_update = bool(not preview and self.core and old and old['id'] in self.sources.selected)
        if old and old not in self.sources.items:
            raise Problem("订阅已变化，请重新选择。")
        if active_update:
            self._remember_current()
            old = self._row(old)
        if not preview and old and raw == existing and snapshot is None and not rollback:
            return self.sources.refresh_metadata(old, header, check=self._check_selection)
        if not preview and old and old['id'] in self.sources.selected and not old.get('names'):
            self.index_names(set(self.sources.selected))
            old = self._row(old)
        return self.sources.save(name,link,raw,header,lambda data:inspect(data,self.root),old,snapshot=snapshot,
            preview=preview,rollback=rollback,review=review,check=self._check_selection,
            activate=self.core is None and not keep_selection, settings=settings or getattr(self.core, "settings", None),
            install=(lambda item, data, commit: self._refresh_selected(item, data, commit, settings))
                    if active_update else None)

    def preview_update(self, old, settings, *, choice=None, rollback=False):
        from .flcache import LocalFile
        if not old['web'] and not rollback and choice is None:
            raise Problem('请先确认本地文件来源。')
        return self.add(old=old, settings=settings, preview=True, rollback=rollback,
                        **({'file':choice} if isinstance(choice,LocalFile) else {'snapshot':choice}))

    def apply_update(self, old, review, settings, *, choice=None):
        from .flcache import LocalFile
        if not old['web'] and not review.rollback and choice is None:
            raise Problem('请重新选择本地副本。')
        return self.add(old=old, settings=settings, review=review, rollback=review.rollback,
                        **({'file':choice} if isinstance(choice,LocalFile) else {'snapshot':choice}))

    def _refresh_selected(self, item, raw, commit, settings):
        replacement = item, raw
        if self.sources.mix:
            item, raw = prepare(self.sources, self.sources.mix, replacement=item)
        self._install(item, raw, commit, settings, replacement=replacement)

    def _row(self, old):
        for item in self.sources.items:
            if item['id'] == old['id'] and item['blob'] == old['blob']:
                return item
        raise Problem('订阅已变化，请刷新后重试。')

    @_connection_edit
    def delete(self, item, *, settings):
        if item['id'] in self.sources.selected and (self.core or self.sources.mix):
            raise Problem('请先切换订阅或断开，再删除正在使用的订阅。')
        self.sources.delete(item, settings=settings, check=self._check_selection,
                            inspect=lambda raw: inspect(raw, self.root))

    @_connection_edit
    def restore_catalog(self, plan, *, empty=False):
        if self.core:
            raise Problem('请先断开本机连接。')
        return self.sources.restore_index(plan, lambda raw: inspect(raw, self.root), empty=empty)

    def index_names(self, ids=None):
        """Upgrade old encrypted indexes on demand, outside the Tk thread."""
        store = self.sources
        revision = store.revision
        items = [p if p.get('names') or (ids is not None and p['id'] not in ids)
                 else dict(p, names=list(inspect(store.read(p)[1], self.root)))
                 for p in store.items]
        if items != store.items:
            store.commit(items, store.data['active'], expected=revision)

    @_connection_edit
    def mix_sources(self, ids, excluded, settings, *, expected=None):
        store = self.sources
        if expected is not None and tuple((p['id'],p['blob']) for p in store.items) != expected:
            raise Problem('订阅已更新，请刷新列表后重新勾选。')
        if self.core:
            self._remember_current()
        revision = getattr(store, 'revision', None)
        mix = propose(store, ids, excluded, settings)
        # The inventory passes the names even when the last checkbox was removed.
        # Do not mistake a switch (the source is merely absent) for an explicit clear.
        removed = set(store.selected).difference(mix['ids'])
        cleared = {p['id'] for p in store.items if p['id'] in removed and p.get('names')
                   and set(p['names']).issubset(excluded.get(str(p['id']), ()))}
        self._apply_mix(mix, settings, revision, cleared=cleared)

    def _review_manual_switch(self, settings, mix, target, files, retained, revision,
                              temporary, restoring, approval):
        """Preview only dislodged picks. Don't unpause even briefly or trust a same-name origin."""
        from .preflight import ManualSwitch, ManualSwitchRequired
        from .resident import plan_key
        store = self.sources
        lost = tuple(g for g in GROUPS if store.picks.get(g) and not retained.get(g))
        stale = '订阅、选点或暂停状态已变化，未切换。请重新核对。'
        if not settings or not settings.paused or not lost:
            if approval is not None:
                raise Problem(stale)
            return ()
        groups = staged_groups(store)
        physical = target_sources(store, target, files)
        owners = source_owners(store, physical, groups)
        areas = target_areas(store, target, files)
        initial = []
        for group in lost:
            policy = group_policy(settings, group)
            if policy.get('pinned_node') or policy.get(pair_policy.FIELD):
                raise Problem(f'「{group}」已锁定节点或同机主备，不能移除原节点。请先核对主备来源。')
            if selection_paused(settings, group, groups, manual_initial=True):
                raise Problem(f'「{group}」已暂停换点，服务冷却中或来源待核对。已保留原选择。')
            saved = target['picks'].get(group)
            policy = connection_policy(settings, group, saved, physical, areas,
                                       groups=groups, manual_initial=True)
            pick = connection_choice(tuple(physical), _pool_areas(policy), areas, saved,
                                     paused=False, source_order=policy.get(SOURCE_PRIORITY, ()), sources=owners)
            if not pick:
                raise Problem(f'「{group}」在新订阅中没有符合已选地区和来源的节点。已保留原选择。')
            if not self.core:
                initial.append((group, pick))
        snapshot = (id(self.core), revision, plan_key(store), tuple(sorted(store.picks.items())),
                    tuple(mix['ids']), tuple(sorted(target['picks'].items())), settings)
        proposal = ManualSwitch(mix['ids'][0], temporary, restoring, lost, self.core is not None,
                                snapshot, tuple(initial))
        if approval is None:
            raise ManualSwitchRequired(proposal)
        if approval != proposal:
            raise Problem(stale)
        if initial:
            target['picks'] = {**target['picks'], **dict(initial)}
        return lost

    def _apply_mix(self, mix, settings, revision, *, residents=None, single=False, switching=False,
                   temporary=False, cleared=(), restoring=False, approval=None):
        # Caller holds _connection_lock. Install and publish the flag and selection together.
        from .preflight import verify_mix_resume
        from .resident import saved_picks, scope_for
        store = self.sources
        primary = mix['ids'][0]
        if single:
            target = next(p for p in store.items if p['id'] == primary)
            files = store.read(target)[1]
            target = dict(target, picks=mix['picks'])
        else:
            target, files = prepare(store, mix)
        retained = target['picks']
        operation = selection_operation(connected=True, switching=switching, restoring=restoring)
        if settings is not None and operation is SelectionOperation.INCREMENTAL:
            for group in store.picks:
                if not retained.get(group) and retain_only(settings, group, operation):
                    raise Problem(f'「{group}」已暂停，新的范围无法保留原节点。请先手动选择节点或切换主订阅。')
        changing = bool(switching and self.core and primary != store.data['active'])
        if single or (residents is not None and (primary != store.data['active'] or scope_for(store, primary))):
            # Prefer a surviving physical choice, then the new primary's own saved node.
            row = next(p for p in store.items if p['id'] == primary)
            saved = saved_picks(store, row, mix['excluded'].get(str(primary), ()))
            target['picks'] = {**saved, **retained}
        if restoring:
            from .resident import previous_picks
            # Only a live, physically remapped pick outranks the frozen plan.
            # Offline manual confirmations have already updated previous_mix.
            frozen = previous_picks(store, mix)
            target['picks'] = {**target['picks'], **frozen, **(retained if self.core else {})}
        manual = ()
        if switching and (approval is not None or (settings and settings.paused)):
            manual = self._review_manual_switch(settings, mix, target, files, retained, revision,
                                                temporary, restoring, approval)
        if settings is not None and (not self.core or residents is not None or single):
            # A dormant pick never proves that the old paused origin survived.
            verify_mix_resume(settings, store.picks, retained, groups=staged_groups(store),
                              changing_primary=changing, manual_groups=manual)

        def commit(picks):
            rows = store.items
            if single:
                rows = [dict(p, picks=dict(picks)) if p['id'] == primary else p for p in rows]
            selection = {} if single else dict(mix, picks=dict(picks))
            options = {} if residents is None else {'residents': residents}
            if temporary and self.core:
                options['confirmed'] = picks
            store.commit(rows, primary, mix=selection, expected=revision, temporary=temporary,
                         cleared=cleared, **options)

        if not self.core:
            if pair_policy.bindings(settings):
                pairs = session_pairs.discover(target, files, target_sources(store,target,files), store.items)
                pair_policy.verify_picks(settings, pairs, target['picks'])
            self._check_selection()
            commit(target['picks'])
        else:
            if revision != getattr(store, 'revision', None):
                raise Problem('订阅目录已变化，未覆盖新的选择。请刷新后重试。')
            # Only a user changing primary can require a new node during cooldown.
            # A retained resident must not rotate merely because its probe failed.
            options = {}
            # Keep installer adapters source-compatible. This intent belongs
            # to the staged target only and is never saved to the catalog.
            target = dict(target, selection_operation=operation)
            if manual:
                options['manual_initial'] = manual
            if changing:
                reselect = {g for slot, g in settings.known_bindings.items()
                            if g in GROUPS and g not in retained and route_cooldown_remaining(settings, slot)}
                if reselect:
                    options['reselect'] = reselect
            self._install(target, files, commit, settings, **options)

    @_connection_edit
    def set_resident(self, item, enabled, settings, *, expected=None):
        from .resident import change
        store = self.sources
        revision = store.revision
        if (type(enabled) is not bool or item not in store.items or type(item['id']) is not int
                or (expected is not None and expected != revision)):
            raise Problem('订阅目录已变化，请刷新后重新选择常驻来源。')
        key = item['id']
        if enabled == (key in store.resident_ids):
            return
        residents, ids, added = change(store, key, enabled)
        if tuple(ids) == store.selected:
            # Already checked manually, currently primary, or omitted by an explicit plan.
            self._check_selection()
            store.commit(store.items, store.data['active'], expected=revision, residents=residents)
            return
        self._resident_mix(ids, added, residents, settings, revision)

    @_connection_edit
    def restore_previous(self, settings, *, expected, approval=None):
        from .resident import plan_key
        store = self.sources
        revision = store.revision
        previous = store.data.get('previous_mix')
        if not previous or expected != plan_key(store):
            raise Problem('之前的组合已变化，请刷新后再试。')
        self._resident_mix(previous['ids'], previous.get('resident_added', ()), store.resident_ids,
                           settings, revision, switching=True, previous=previous, approval=approval)

    def _resident_mix(self, ids, added, residents, settings, revision, *, switching=False, previous=None,
                      approval=None):
        from .resident import plan_key, selection
        store = self.sources
        self._check_selection()
        with catalog_guard(store, revision):
            plan = plan_key(store)
            needed = set(store.selected).union(ids)
        if any(not p.get('names') for p in store.items if p['id'] in needed):
            self.index_names(needed)
        if self.core:
            self._remember_current()
            settings = settings or self.core.settings
        revision = store.revision
        if plan != plan_key(store):
            raise Problem('订阅目录已变化，未覆盖新的选择。请刷新后重试。')
        mix, single = selection(store, ids, added, settings, switching=switching, previous=previous)
        if previous:
            # An explicit checkbox plan remains a plan, even for a single full row.
            single = False
            if not previous.get('resident_single'):
                mix.pop('resident_single', None)
        self._check_selection()
        self._apply_mix(mix, settings, revision, residents=residents, single=single,
                        switching=switching, restoring=bool(previous), approval=approval)

    def import_snapshot(self, selection, name="", *, keep_selection=True, old=None, settings=None):
        return self.add(name, snapshot=selection, old=old, settings=settings, keep_selection=keep_selection)

    def _remember_current(self):
        core = self.core
        revision = getattr(self.sources, 'revision', None)
        if not core or not core.owned() or core.live.failed:
            raise Problem("本机代理状态未确认，请重连后再试。")
        picks = core.picks()
        if set(picks) != set(GROUPS):
            raise Problem("未读到所有分组的实际节点，已取消切换。")
        pair_policy.verify_picks(getattr(core, 'selection_settings', None) or getattr(core, 'settings', None),
                                 session_pairs.current(core), picks)
        with catalog_guard(self.sources, revision):
            self.sources.remember(picks)
        return picks

    def remember_snapshot(self, data):
        """Write a UI selection only if the active bank independently confirms it."""
        connection = getattr(self, '_connection_lock', None)
        if connection is not None and not connection.acquire(blocking=False):
            return False
        try:
            return self._remember_snapshot(data)
        finally:
            if connection is not None:
                connection.release()

    def _remember_snapshot(self, data):
        expected = getattr(self.sources, 'revision', None)
        core = self.core
        lock = core.live.lock if core and core.live else None
        if lock is None or not lock.acquire(blocking=False):
            return False
        try:
            if core is not self.core or not core.pools or not core.live or core.live.failed or not core.last_picks:
                return False
            revision, confirmed = core.last_picks
            if not revision or core.pools.revision != revision:
                return False
            picks = {g:data.get(g, {}).get('now') for g in GROUPS}
            if confirmed != picks or picks == self.sources.picks:
                return False
            try:
                pair_policy.verify_picks(getattr(core, 'selection_settings', None) or getattr(core, 'settings', None),
                                         session_pairs.current(core), picks)
            except Problem:
                return False
            for name in picks.values():
                row = data.get(name, {})
                if (name not in core.nodes or row.get('rw-revision') != revision
                        or name not in core.source_ids or row.get('rw-source-id') != core.source_ids[name]):
                    return False
            with catalog_guard(self.sources, expected):
                self.sources.remember(picks)
            return True
        finally:
            lock.release()

    @_connection_edit
    def use(self, target, settings, *, keep_residents=True, approval=None):
        from .resident import can_use, primary_ids, scope_for
        revision = self.sources.revision
        if (target not in self.sources.items or type(target['id']) is not int
                or type(keep_residents) is not bool):
            raise Problem("订阅已改变，请重新选择。")
        if not can_use(self.sources, target, keep_residents):
            if approval is not None:
                raise Problem("当前订阅已变化，请重新核对后再切换。")
            return
        residents = self.sources.resident_ids
        if keep_residents and (residents or scope_for(self.sources, target['id'])):
            ids = primary_ids(self.sources, target['id'])
            self._resident_mix(ids, ids[1:], residents, settings, revision, switching=True, approval=approval)
            return
        if not self.core and approval is None and not (settings and settings.paused and self.sources.picks):
            self.sources.select(target, inspect=lambda raw: inspect(raw, self.root), settings=settings,
                                check=self._check_selection, temporary=not keep_residents)
            return
        if any(not row.get('names') for row in self.sources.items
               if row['id'] in (*self.sources.selected, target['id'])):
            self.index_names(set(self.sources.selected) | {target['id']})
        if self.core:
            self._remember_current()
        revision = self.sources.revision
        target = self._row(target)
        settings = settings or self.core.settings
        ids = [target['id']]
        before, after = validate_transition(self.sources, self.sources.items, ids, {}, settings)
        mix = dict(ids=ids, excluded={}, picks=remapped_picks(self.sources.picks, before, after))
        self._apply_mix(mix, settings, revision, single=True, switching=True,
                        temporary=not keep_residents, approval=approval)

    def _stage(self, status):
        self.start_status = status

    def _check_selection(self):
        gate = getattr(self, 'start_gate', None)
        if gate:
            gate.check()
        cancel = getattr(self, 'selection_cancel', None)
        if cancel is not None and cancel.is_set():
            raise Problem('选点设置已变化，已取消本次操作。请核对暂停状态和节点后重试。', code='cancelled')
        authorized = getattr(self, 'selection_valid', None)
        if authorized is not None and not authorized():
            raise Problem('磁盘设置已变化，已停止操作。请重新读取配置后再试。', code='cancelled')

    def _install(self, target, raw, commit, settings, *, replacement=None, reselect=(), manual_initial=()):
        operation = target.get('selection_operation', SelectionOperation.INCREMENTAL)
        core = self.core
        revision = getattr(self.sources, 'revision', None)
        live, pools = core.live, core.pools
        settings = settings or core.settings
        epoch = getattr(self, '_selection_epoch', None)
        token = getattr(core, '_session_token', None)
        cancel = getattr(self, 'selection_cancel', None)
        authorized = getattr(self, 'selection_valid', None)

        def check():
            if (self.core is not core or core.live is not live or core.pools is not pools
                    or getattr(core, '_session_token', None) is not token
                    or getattr(self, '_selection_epoch', None) is not epoch
                    or getattr(self, 'selection_cancel', None) is not cancel
                    or getattr(self, 'selection_valid', None) is not authorized):
                raise Problem('连接已变化，已取消本次切换。', code='cancelled')
            self._check_selection()

        with live.lock, selection_scope(check), pools.staged():
            if not core.owned() or live.failed or live.raw.configs().get('mode') != 'rule':
                raise Problem("请先确认内核在线并切回规则分流。")
            if (settings.api, settings.secret) != (core.settings.api, core.settings.secret):
                raise Problem("连接已变化，已取消切换。")
            if any(getattr(settings, key) != getattr(live.settings, key) for key in
                   ('route_bindings','domestic_domains','codex_domains','claude_domains','muse_domains')):
                raise Problem("分流尚未生效，请先在设置中点击「立即应用分流」。")
            root = self.root/'sessions'/str(target['id'])/'engine'
            registry = prepare_registry(root)
            old_app = app_rules.load_registry(self.engine_root, 1)
            app_routes.inspect_live(self.engine_root, core.api, core.state())
            start = pools.raw_picks()
            if manual_initial and core.picks() != self.sources.picks:
                raise Problem('确认后选点已改变，未切换订阅。请重新核对。')
            areas_map = target_areas(self.sources,target,raw)
            physical = target_sources(self.sources, target, raw)
            groups = staged_groups(self.sources, replacement)
            owners = source_owners(self.sources, physical, groups)
            rows = self.sources.items
            if replacement:
                rows = [replacement[0] if r['id'] == replacement[0]['id'] else r for r in rows]
            pairs = session_pairs.discover(target, raw, physical, rows)
            pair_policy.verify_picks(settings, pairs, target['picks'])
            if physical and len(physical) != target['count']:
                raise Problem('订阅目录与节点数量不一致，请先更新订阅。')
            if _cooling_probe(settings, settings.url):
                raise Problem('测速网址指向正在冷却的服务。请更换测速网址，或等冷却结束后再试。')
            check()
            bank, names = pools.stage(raw, physical or target['count'])
            check()
            # Staged probes and routing share the proposed catalog. The active
            # source map is published only after all selectors are confirmed.
            core.staged_source_groups = groups
            core.staged_source_ids = physical
            core.staged_probe_pins = tuple(p.get('pinned_node') for p in settings.group_policies.values())
            try:
                delays = core.delay_map(settings.url, bank=bank, names=names)
            finally:
                core.staged_source_groups = None
                core.staged_source_ids = None
                core.staged_probe_pins = ()
            check()
            if revision != getattr(self.sources, 'revision', None):
                raise Problem('检查期间订阅目录已变化，已取消切换。')
            picks = {}
            recovered_pairs = []
            for group in GROUPS:
                policy = group_policy(settings, group)
                if policy.get(pair_policy.FIELD):
                    # A cooled service cannot authorize a standby probe or a rotation.
                    # Keep only the approved current session, checked by the shared probe.
                    cooling = _cooling_probe(settings, policy['probe_url'])
                    if cooling and target['picks'].get(group) not in delays:
                        raise Problem(group+' 的测速服务正在冷却，且当前会话未测通，已保留原订阅。')
                    picks[group] = pair_policy.select(
                        core, pairs, target['picks'].get(group), settings, group, policy, names, areas_map,
                        paused=selection_paused(settings, group, groups), check=check,
                        bank=bank, probe=not cooling)
                    if picks[group] != target['picks'].get(group):
                        recovered_pairs.append(group)
                    continue
                saved_pick = target['picks'].get(group)
                prior_pick = (getattr(self.sources, 'picks', None) or {}).get(group)
                group_op = (SelectionOperation.INITIAL
                            if operation is SelectionOperation.INCREMENTAL and not saved_pick and not prior_pick
                            else operation)
                policy = connection_policy(settings, group, saved_pick, delays, areas_map,
                                           groups=groups, changing_primary=group in reselect,
                                           manual_initial=group in manual_initial, operation=group_op)
                pin = policy.get('pinned_node')
                areas = _pool_areas(policy)
                if pin:
                    if pin not in names or pin not in delays:
                        raise Problem(group+" 的锁定节点缺失或不可达，已保留原订阅。")
                    picks[group] = pin
                else:
                    saved = saved_pick
                    paused = selection_paused(settings, group, groups, changing_primary=group in reselect,
                                              manual_initial=group in manual_initial, operation=group_op)
                    if paused and not saved:
                        raise Problem(group+' 已暂停自动换点，新范围没有可恢复的选点，已保留原订阅。')
                    chosen = connection_choice(names, areas, areas_map, saved,
                                               paused=paused, delays=delays, stable=policy['mode'] == '稳住 IP',
                                               source_order=policy.get(SOURCE_PRIORITY, ()), sources=owners)
                    if chosen is None:
                        raise Problem(group+" 在指定范围内暂无可用节点，已保留原订阅。")
                    picks[group] = chosen
            if (not core.owned() or start != pools.raw_picks() or live.raw.configs().get('mode') != 'rule'
                    or app_rules.load_registry(self.engine_root,1) != old_app
                    or app_rules.load_registry(root,1) != registry):
                raise Problem("检查期间连接或规则已改变，已取消切换。")
            previous = self.engine_root, core.expected, pools.bank, pools.revision, core.nodes
            desired = {g:pools.wire(bank,name)[1] for g,name in picks.items()}
            def apply_apps(path, app):
                live.activate(path, app)
                for name in live.files:
                    live.mirror(name)
                self.engine_root = path
                core.expected = live.make_rules(live.settings,app)[0]

            check()
            try:
                if root != self.engine_root:
                    apply_apps(root, registry)
                for group, name in desired.items():
                    check()
                    select(live.raw, group, name)
                    check()
                pools.bank, pools.revision, core.nodes = bank, target['blob'], names
                if pools.raw_picks() != desired or core.picks() != picks:
                    raise Problem("核心未确认所有选点。")
                app_routes.inspect_live(root, core.api, core.state())
                check()
                with catalog_guard(self.sources, revision):
                    check()
                    commit(picks)
                    core.session_pair_rows = self.sources.items
                core.exit_map = areas_map
                core.source_ids, core.source_owners = physical, owners
                core.source_groups = groups
                core.session_pairs = pairs
                core.selection_settings = settings
            except Exception as exc:
                old_root, core.expected, pools.bank, pools.revision, core.nodes = previous
                try:
                    if root != old_root:
                        apply_apps(old_root, old_app)
                    for group, name in start.items():
                        select(live.raw, group, name)
                    if start != pools.raw_picks():
                        raise Problem("未确认原节点。")
                    app_routes.inspect_live(old_root, core.api, core.state())
                except Exception:
                    live.failed = True
                    for group in GROUPS:
                        try:
                            select(live.raw, group, 'REJECT')
                        except Exception:
                            pass
                    raise Problem("回退无法核验，已暂停切换。请断开后重新连接。") from exc
                raise Problem("切换失败，已恢复并核对原订阅、应用规则和各组选点。") from exc
            core.health_delays = delays
            detail = pair_policy.recovery_note(recovered_pairs) or '已核验各组节点'
            core.selection_note = ' · '.join(filter(None, (
                detail, '原连接保留', selection_region_note(settings, picks, areas_map))))

    def preselection_stamp(self, settings, group):
        """Capture with the rendered rows. Do not recreate it on click."""
        policy = group_policy(settings, group)
        return (self._selection_epoch, self.sources.revision, preselection_policy(settings, group),
                source_stamp(policy), policy.get(pair_policy.FIELD))

    def preselect(self, settings, group, source_id, name, *, expected):
        if not self._connection_lock.acquire(blocking=False):
            raise Problem('正在连接、断开或保存预选，请稍后刷新。')
        try:
            store = self.sources

            def check():
                self._check_selection()
                if self.core is not None or self._lease_tag is not None:
                    raise Problem('请先断开连接，在线时请使用正常切换。')
                if store.recovery_required or not store.active:
                    raise Problem('请先恢复目录或启用订阅。')
                if expected != self.preselection_stamp(settings, group):
                    raise Problem('订阅、策略或连接状态已变化，请刷新后重选。')

            check()
            if group_policy(settings, group).get(pair_policy.FIELD):
                raise Problem('请先到「全部节点 → 主备来源」解除同机备用，再更换预选。')
            label = preselection_label(settings, group, store, source_id, name)
            store.verify_node(source_id, name, lambda raw: inspect(raw, self.root))
            check()
            with catalog_guard(store, expected[1]):
                previous = store.picks.get(group)
                store.remember({**store.picks, group: label}, group=group)
            return dict(group=group, source_id=source_id, name=name, label=label,
                        previous=previous, changed=previous != label, warning=store.backup_warning)
        finally:
            self._connection_lock.release()

    def connect(self, settings, *, dedicated=True, alternate='', individual=False):
        from .startup_review import ALTERNATIVES
        if individual and (alternate or not dedicated):
            raise Problem('请按原测速目标逐个检查。')
        if alternate and alternate not in ALTERNATIVES:
            raise Problem('对照目标已变化。请重新检查。')
        with self._connection_lock:
            self._selection_epoch = object()
            self._finish_close()
            self._stage('正在核对订阅和上次选点')
            try:
                return self._connect(settings, dedicated=dedicated, alternate=alternate, individual=individual)
            finally:
                self._stage('')

    def _connect(self, settings, *, dedicated, alternate='', individual=False):
        self._check_selection()
        revision = getattr(self.sources, 'revision', None)
        item = self.sources.active
        if self.core or not item:
            raise Problem("请先选择一份订阅。")
        self.engine_root = self.root/'sessions'/str(item['id'])/'engine'
        core = Core(self.engine_root, settings)
        core.start_gate = getattr(self, 'start_gate', None)
        if not compatible(settings):
            raise Problem("策略组与本机通道不一致，请在设置中选择内置策略组。")
        verify_pins(settings, self.sources)
        try:
            core.source_slots = len(self.sources.items)+2
            if self.sources.mix:
                item, raw = prepare(self.sources, self.sources.mix)
            else:
                raw = self.sources.read(item)[1]
            core.exit_map = target_areas(self.sources,item,raw)
            core.source_ids = target_sources(self.sources, item, raw)
            core.session_pairs = session_pairs.discover(item, raw, core.source_ids, self.sources.items)
            core.session_pair_rows = self.sources.items
            pair_policy.verify_picks(settings, core.session_pairs, item['picks'])
            core.source_store = self.sources
            core.source_groups = staged_groups(self.sources)
            core.source_owners = source_owners(self.sources, core.source_ids, core.source_groups)
            self._stage('正在启动本机内核')
            core.start(raw, item['picks'], dedicated=dedicated, check_selection=self._check_selection)
            self._check_selection()
            if (core.source_ids and (set(core.nodes) != set(core.source_ids)
                    or len(core.nodes) != item.get('count', len(core.source_ids)))):
                raise Problem('内核载入的节点与订阅目录不符，请刷新后重试。')
            if getattr(self.sources, 'revision', None) != revision:
                raise Problem('启动期间订阅目录已变化，请重新连接。')
            core.pools.revision = item['blob']
            picks = core.picks()
            initial = not item['picks']
            saved = dict(item['picks'])
            # A lock constrains candidate selection, it is not a health check.
            pins = tuple(group_policy(settings,g).get('pinned_node') for g in GROUPS)
            locked = tuple(dict.fromkeys(pins)) if dedicated and all(pins) else ()
            if locked and not set(locked).issubset(core.nodes):
                raise Problem('锁定节点不在当前订阅中，未启动代理。请核对勾选和锁定。')
            from .startup_review import ALTERNATIVES, NoConnection, startup_review
            probe_url = ALTERNATIVES.get(alternate, settings.url)
            recheck = ''
            delays = None
            scoped_delays = None
            if dedicated or individual:
                cooled = _cooling_probe(settings, probe_url)
                cached = {n: ms for n, ms in (getattr(core, 'health_delays', {}) or {}).items()
                          if n in core.nodes and type(ms) is int and ms > 0}
                if cooled and cached and not individual and set(locked).issubset(cached):
                    delays = cached
                elif locked or individual:
                    if cooled:
                        raise Problem('测速网址指向正在冷却的服务。请更换测速网址，或等冷却结束后再试。',
                                      code='cooldown', retryable=True)
                    self._stage(f'正在逐个验证 {len(locked or core.nodes)} 个节点')
                    delays = measure(core, 'single_check', probe_url, names=locked or core.nodes)
                elif not cooled:
                    delays, recheck = startup_delays(core, probe_url, saved, pins, self._check_selection, self._stage)
                else:
                    # A private group URL must never become the global batch
                    # target. Probe only a node authorized for that group and
                    # deduplicate identical (target, physical node) requests.
                    requests = {}
                    group_urls = {}
                    for group in GROUPS:
                        url = settings.group_policies.get(group, {}).get('probe_url')
                        if not url or _cooling_probe(settings, url):
                            continue
                        policy = group_policy(settings, group)
                        name = policy['pinned_node'] or connection_choice(
                            core.nodes, _pool_areas(policy), core.exit_map, saved.get(group),
                            paused=selection_paused(settings, group, core.source_groups,
                                                    operation=selection_operation(saved=bool(saved.get(group)))),
                            source_order=policy.get(SOURCE_PRIORITY, ()), sources=core.source_owners)
                        if name and name in core.nodes:
                            requests.setdefault(url, {})[name] = None
                            group_urls[group] = (url, name)
                    if not requests:
                        raise Problem('测速网址指向正在冷却的服务。请更换测速网址，或等冷却结束后再试。',
                                      code='cooldown', retryable=True)
                    by_url = {}
                    for url, nodes in requests.items():
                        self._check_selection()
                        readings = measure(core, 'single_check', url, names=tuple(nodes))
                        by_url[url] = {n: ms for n, ms in readings.items()
                                       if n in nodes and type(ms) is int and ms > 0}
                    scoped_delays = {
                        g: ({n: by_url[u][n]} if n in by_url.get(u, {}) else {})
                        for g, (u, n) in group_urls.items()
                    }
                    delays = {n: ms for vals in by_url.values() for n, ms in vals.items()}
                    # No automatic startup review may retry the blocked default.
                    recheck = '已避开冷却中的测速服务，按组核对指定节点'
            report = getattr(core, 'health_summary', None) if dedicated else None
            failures = report.text() if report and len(delays) < sum(report.counts.values()) else ''
            if recheck:
                failures = ('批量测速' + failures + ' · ' if failures else '') + recheck
            if delays is not None and not delays:
                missing = bool(report and report.counts.get('unreported') == len(core.nodes))
                from . import windows_tun
                external = windows_tun.other_tun()
                if external is not False:
                    raise NoConnection((failures + '。' if failures else '') +
                                         (windows_tun.CONFLICT if external else windows_tun.UNKNOWN),
                                         conflict=True, locked=bool(locked), unreported=missing,
                                         health_state='offline_external' if external else 'offline_unverified')
                if missing:
                    self._check_selection()
                    raise NoConnection(failures, unreported=True)
                review = None
                if report and not alternate and not _cooling_probe(settings, probe_url):
                    try:
                        review = startup_review(core, probe_url, self._check_selection)
                    except (ValueError, OSError, RuntimeError, KeyError, TypeError):
                        pass
                self._check_selection()
                raise NoConnection((failures + '。' if failures else '') +
                                   ('' if review else '请检查订阅、测速网址和网络。'), review,
                                   locked=bool(locked), tested=len(locked or core.nodes))
            if delays is not None:
                core.health_delays = dict(delays)
            self._stage('正在确认各组选点')
            changed = []
            recovered_pairs = []
            self._check_selection()
            expected = dict(picks)
            for group, node in picks.items():
                previous = saved.get(group) or (node if settings.paused else None)
                policy = group_policy(settings, group)
                if policy.get(pair_policy.FIELD):
                    cooling = dedicated and _cooling_probe(settings, policy['probe_url'])
                    if cooling and saved.get(group) not in delays:
                        raise Problem(group + ' 的测速服务正在冷却，当前会话未测通。请更换测速网址或稍后重试。',
                                      code='cooldown', retryable=True)
                    chosen = pair_policy.select(
                        core, core.session_pairs, saved.get(group), settings, group, policy, core.nodes,
                        core.exit_map, paused=selection_paused(settings, group, core.source_groups),
                        check=self._check_selection, probe=dedicated and not cooling)
                    if chosen != node:
                        self._check_selection()
                        core.choose(group, chosen)
                        expected[group] = chosen
                        changed.append(group)
                        recovered_pairs.append(group)
                    continue
                operation = selection_operation(saved=bool(saved.get(group)))
                group_delays = scoped_delays.get(group) if scoped_delays is not None else delays
                policy = connection_policy(settings, group, previous,
                                           core.nodes if group_delays is None else group_delays, core.exit_map,
                                           groups=core.source_groups, operation=operation)
                pin = policy.get('pinned_node')
                areas = _pool_areas(policy)
                if pin:
                    if pin not in core.nodes:
                        raise Problem("订阅没有已锁定的节点，请使用原订阅解除锁定再切换。")
                    if group_delays is not None and pin not in group_delays:
                        raise Problem(f'{group} 的锁定节点未通过连通性检查，未启用代理。请重试或在设置中解除锁定。')
                    if node != pin:
                        self._check_selection()
                        core.choose(group,pin)
                        expected[group] = pin
                elif group_delays is not None:
                    # Only a saved choice is a preference, not the provisional Core.start pick.
                    chosen = connection_choice(core.nodes, areas, core.exit_map, previous,
                                               paused=selection_paused(settings, group, core.source_groups,
                                                                       operation=operation),
                                               delays=group_delays, stable=policy['mode'] == '稳住 IP',
                                               source_order=policy.get(SOURCE_PRIORITY, ()),
                                               sources=core.source_owners)
                    if chosen is None:
                        if areas:
                            raise Problem("已选地区没有可用节点："+'、'.join(areas)+"。未启用代理。")
                        raise Problem("所有节点都未通过连通性检查，未启用代理。请更新订阅或检查网络。")
                    if chosen != node:
                        self._check_selection()
                        core.choose(group,chosen)
                        expected[group] = chosen
                    if previous is not None and chosen != previous:
                        changed.append(group)
            if delays is not None:
                core.selection_note = ('' if recovered_pairs and len(recovered_pairs) == len(changed) else
                                       f"已核验 {len(locked)} 个锁定节点，保留各组选点" if locked else
                                       f"已从 {len(delays)} 个可用节点中自动选择" if initial else
                                       "已按地区和连通性重新选点" if any(expected[g] in core.exit_map for g in changed) else
                                       f"上次选点失效或越界，已从 {len(delays)} 个可用节点中自动切换" if changed else
                                       "已核验预选，其余组已自动选择" if len(saved) < len(GROUPS) else
                                       "上次选点已验证可用")
            core.selection_note = ' · '.join(filter(None, (
                pair_policy.recovery_note(recovered_pairs), core.selection_note, failures,
                selection_region_note(settings, expected, core.exit_map))))
            actual = core.picks()
            data = core.api.proxies()
            self._check_selection()
            if actual != expected or set(actual) != set(GROUPS) or any(
                    data.get(g, {}).get('now') != n or n not in data[g].get('all', ())
                    for g, n in actual.items()):
                raise Problem('内核未确认全部通道的节点，未保存选点。请重新连接。')
            self._check_selection()
            if not core.owned():
                raise Problem('内核归属已变化，未保存选点。请重新连接。')
            from .takeover import Capture
            core.capture = Capture(self, core)
            with catalog_guard(self.sources, revision):
                if hasattr(self.sources, '_unchanged'):
                    self.sources._unchanged()
                if core.start_gate:
                    core.start_gate.seal()
                    core.start_gate = None
                self.sources.remember(actual)
                core.session_pair_rows = self.sources.items
                self.core = core
            return core.settings, data
        except BaseException:
            self._closing_core = core
            self._finish_close()
            raise

    def _finish_close(self):
        pending = getattr(self, '_closing_core', None)
        if pending is not None:
            pending.close()
            self._closing_core = None

    def _listener_note(self, message=''):
        previous = getattr(self, '_listener_warning', '')
        self.recovery_note = (getattr(self, 'recovery_note', '').replace(previous, '').strip()
                              + ' ' + message).strip()
        self._listener_warning = message

    def _read_listener_claim(self):
        self._damaged_listener = None
        path = self.root / 'proxy-listener.json'
        try:
            revision = file_revision(path)
            if revision is None:
                return
            try:
                if revision[2] > 512:
                    raise ValueError
                raw = checked_bytes(path, 512)
                if raw is None or revision != file_revision(path):
                    raise OSError
                port, tag = json.loads(raw)
                if type(port) is not int or not 0 < port <= 65535 or not re.fullmatch('[0-9a-f]{64}', tag):
                    raise ValueError
            except (ValueError, TypeError, RecursionError):
                self._damaged_listener = revision
                self._listener_note('上次代理归属记录损坏。请核对 Windows 代理和 PAC 后隔离损坏记录。')
                return
            self._listener_claim = (port, tag)
            self._verify_unused(port)
            self._retire_listener(port)
        except (OSError, Problem):
            self._listener_note('上次代理归属待核对。请检查 Windows 手动代理和 PAC，恢复配置后重新核对，仍可仅启动本机端口。')

    @_connection_edit
    def archive_listener_claim(self, *, confirmed=False):
        """Explicit quarantine does not restore the network or authorize registry writes."""
        from .engine import retire_owned_file
        revision = getattr(self, '_damaged_listener', None)
        if confirmed is not True or not revision or self._listener_claim or self.core or self._lease_tag:
            raise CaptureProblem('proxy_unknown', '请先断开并明确核对 Windows 代理和 PAC。')
        path = self.root / 'proxy-listener.json'
        try:
            if lease_pending(self.lease.path):
                raise OSError
            retire_owned_file(path, revision, archive=path.with_suffix('.' + os.urandom(8).hex() + '.invalid'))
        except OSError:
            raise CaptureProblem('proxy_unknown', '记录已变化或仍有租约，请重新核对。') from None
        self._damaged_listener = None
        self._listener_note()
        return '已隔离损坏的端口记录，未修改 Windows 代理或 PAC。'

    def _verify_unused(self, port):
        try:
            raw = self.lease.registry.read()
            referenced = _uses_listener(raw, port)
            if not referenced and raw != self.lease.registry.read():
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError, Problem) as exc:
            raise CaptureProblem('proxy_unknown', '无法核对 Windows 手动代理和 PAC，已保留内核。'
                                 '请恢复读取权限后重新核对或重试断开。') from exc
        if referenced:
            raise CaptureProblem('restore_pending', '系统代理或 PAC 仍指向本机端口，已保留内核。'
                                 '请恢复 Windows 代理配置后重新核对，再重试断开。')

    def _retire_listener(self, port):
        claim = getattr(self, '_listener_claim', None)
        if claim and claim[0] == port:
            try:
                path = self.root / 'proxy-listener.json'
                revision = file_revision(path)
                if revision:
                    raw = checked_bytes(path, 512)
                    if not raw or json.loads(raw) != list(claim):
                        raise OSError
                    unlink_verified(path, revision, raw)
                self._listener_claim = None
                self._listener_note()
            except (OSError, ValueError, TypeError):
                self._listener_note('端口已解除引用，旧归属记录待核对。')

    def recheck_listener(self):
        core = self.core
        claim = getattr(self, '_listener_claim', None)
        if claim and (not core or claim[0] != core.port):
            self._verify_unused(claim[0])
            self._retire_listener(claim[0])
        if core and (getattr(self, '_verify_listener', None) is core or
                     (claim and claim[0] == core.port)):
            self._verify_listener = core
            self._verify_unused(core.port)
            self._listener_note()
        elif not claim and getattr(self, '_listener_warning', '') and not getattr(self, '_damaged_listener', None):
            self._read_listener_claim()

    def take_proxy(self):
        core = self.core
        if not core or not core.port or not core.owned():
            raise CaptureProblem('local_owner', "请先启动并核对本机代理。")

        def prepare(tag):
            if self.guard:
                self._start_guard(tag)
            if self.core is not core or not core.owned():
                raise CaptureProblem('local_owner', "未确认端口归属，未修改系统代理。")
            if isinstance(getattr(self.lease, 'path', None), Path):
                claim = (core.port, tag)
                atomic_write(self.root / 'proxy-listener.json', json.dumps(claim).encode())
                self._listener_claim = claim
            self._verify_listener = core
            self._lease_tag = tag

        try:
            self.lease.acquire(core.port, prepare)
        except Exception:
            if not self.lease.path.exists():
                self._lease_tag = None
            raise
        if self.core is not core or not core.owned():
            self.release_proxy()
            raise CaptureProblem('local_owner', "启用期间无法确认端口归属，已停止接管。")

    def release_proxy(self, *, resume_if=None):
        tag = self._lease_tag
        if tag is None:
            self.recheck_listener()
            return '未接管此代理，已保留现状。' if lease_pending(self.lease.path) else ''
        core = self.core
        # A missing record is reported separately from a verified release.
        # The durable claim also covers a crash between acquire and return.
        note = (self.lease.release(tag) if resume_if is None
                else self.lease.release(tag, resume_if=resume_if))
        self._lease_tag = None
        pending = lease_pending(self.lease.path)
        if note or pending:
            self._verify_listener = core
        self.recheck_listener()
        return note or ('代理租约已变化，已保留现状。' if pending else '')

    def release_before_shutdown(self):
        """A port-only session without a claim needs no WinInet permission."""
        if self.core and lease_pending(self.lease.path):
            self._verify_listener = self.core
        return self.release_proxy()

    def _start_guard(self, tag):
        self._guard_process = _start_guard(tag)
        if not self.core.owned():
            raise CaptureProblem('local_owner', "内核已断开，未修改系统代理。")

    def disconnect(self):
        # Invalidate a running stage before waiting for its edit lock. Its
        # workers have no right to publish into the following connection.
        self._selection_epoch = object()
        if not self._connection_lock.acquire(timeout=2):
            raise Problem('正在收尾已发出的请求，已取消切换。请重试断开。', code='cancelled', retryable=True)
        try:
            self._selection_epoch = object()
            self._finish_close()
            return self._disconnect()
        finally:
            self._connection_lock.release()

    def _disconnect(self):
        core = self.core
        note = self.release_before_shutdown()
        if core:
            try:
                if core.owned() and core.live and not core.live.failed:
                    revision = getattr(self.sources, 'revision', None)
                    picks = core.picks()
                    if set(picks) == set(GROUPS):
                        pair_policy.verify_picks(getattr(core, 'selection_settings', None) or core.settings,
                                                 session_pairs.current(core), picks)
                        with catalog_guard(self.sources, revision):
                            self.sources.remember(picks)
            except Exception:
                note = (note+" 本次节点选择未能保存，已保留上一次选择。").strip()
            finally:
                try:
                    if core.owned() and (core.api.configs().get('tun') or {}).get('enable') is True:
                        core.api.set_tun(False)
                except Exception:
                    note = (note+' 关闭内核前未能核对 TUN，请检查网络是否已恢复。').strip()
                # Saving picks and closing TUN can take time. Check the port
                # again immediately before terminating a former lease owner.
                self.recheck_listener()
                core.close()
                self.core = None
                self._verify_listener = None
                if getattr(self, '_listener_claim', None):
                    self._retire_listener(core.port)
        return note


def _kernel():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.CreateEventW.argtypes = (wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR)
    kernel.CreateEventW.restype = wt.HANDLE
    kernel.OpenEventW.argtypes = (wt.DWORD, wt.BOOL, wt.LPCWSTR)
    kernel.OpenEventW.restype = wt.HANDLE
    kernel.SetEvent.argtypes = (wt.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wt.HANDLE,wt.DWORD)
    kernel.WaitForSingleObject.restype = wt.DWORD
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    return kernel


def _ready_name(tag):
    return 'Local\\RouteWatch.Ready.'+tag


def _start_guard(tag, *, executable=None, env=None, classic=False):
    """No WinINet writes until the child holds a handle to this exact process."""
    lib = _kernel()
    event = lib.CreateEventW(None, True, False, _ready_name(tag))
    if not event:
        raise CaptureProblem('guard_failed', "无法准备异常还原，未更改系统代理。")
    try:
        args = [executable or sys.executable]
        if not executable and not getattr(sys, 'frozen', False):
            args.append(str(Path(__file__).resolve().parent.parent/'routewatch.py'))
        child = subprocess.Popen([*args,'--classic-proxy-guard' if classic else '--proxy-guard',str(os.getpid()),tag],stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW,
                                 env=dict(env or os.environ,PYINSTALLER_RESET_ENVIRONMENT='1'))
        for _ in range(150):
            result = lib.WaitForSingleObject(event,100)
            if child.poll() is not None or result not in (0,258):
                break
            if result == 0:
                return child
        raise CaptureProblem('guard_failed', "异常还原未就绪，未更改系统代理。可使用本机端口。")
    finally:
        lib.CloseHandle(event)


def guard(root, pid, tag):
    """Watch only one generation. A failed OpenProcess is not evidence of exit."""
    lib = _kernel()
    handle = lib.OpenProcess(0x100000,False,pid)
    if not handle:
        return
    lease = Lease(root)
    try:
        if hashlib.sha256(lease.path.read_bytes()).hexdigest() != tag:
            return
        event = lib.OpenEventW(0x0002,False,_ready_name(tag))
        if not event:
            return
        try:
            if lib.WaitForSingleObject(handle,0)!=258 or not lib.SetEvent(event):
                return
        finally:
            lib.CloseHandle(event)
        while hashlib.sha256(lease.path.read_bytes()).hexdigest()==tag:
            result = lib.WaitForSingleObject(handle,1000)
            if result == 0:
                lease.release(expected_tag=tag)
                break
            if result != 258:
                break
    except FileNotFoundError:
        pass
    finally:
        lib.CloseHandle(handle)
