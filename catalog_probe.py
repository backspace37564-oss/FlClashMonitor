"""Explicit, display-only measurement of the inventory filter, never used for decisions."""
from __future__ import annotations
from dataclasses import dataclass
import math
import threading
import time

from app_rules import AppRuleError
from monitor import (REFERENCE_LIFETIME, RELIABILITY_ROUTES, ControllerHTTPError, ProbeUnavailable,
                     group_policy, members, route_cooldown_remaining)
from traffic_watch import ControllerSource
from observations import path_identity
from probe_recheck import RecheckResult, _review, review_wait
from quality import (node_identity, probe_policy, probe_shard, probe_summary,
                     quality_url_hash, QualitySnapshotChanged, subscription_signature)


def _policy(settings, group):
    return probe_policy(group_policy(settings, group))


def targets(settings, data, aliases):
    group = settings.group
    valid = set(members(data,group))
    protected = any(settings.route_bindings.get(k) == group for k in RELIABILITY_ROUTES)
    if protected:
        valid.intersection_update((data.get(group,{}).get('now'),))
    return frozenset(n for n in aliases if n in valid),protected


@dataclass(repr=False)
class Job:
    generation: int
    signature: str
    group: str
    slot: str
    names: frozenset
    stop: threading.Event
    context: tuple | None = None
    identities: tuple | None = None
    path: tuple | None = None
    source: ControllerSource | None = None
    advisory: str = ''
    policy: tuple | None = None
    partial: dict | None = None
    blocked: tuple = ()
    recheck: RecheckResult | None = None

    @property
    def caption(self):
        return '所选组' if any(c in self.group for c in ('://','?','@','=')) else self.group


def worker(events, job, settings, data, cancel):
    from monitor import Controller
    def valid():
        return not cancel.is_set() and not job.stop.is_set()
    protected = job.slot in RELIABILITY_ROUTES or any(
        settings.route_bindings.get(k) == job.group for k in RELIABILITY_ROUTES)
    policy = _policy(settings, job.group)
    def verified(rows):
        return {node: sample for (slot, node), sample in rows.items()
                if slot == job.slot and node in job.names and quality_url_hash(sample.url) == policy[0]}
    path = job.path if job.path is not None else (path_identity(data, job.group) if protected else ())
    def matches(fresh):
        return not protected or (path and not route_cooldown_remaining(settings, job.slot)
                and path_identity(fresh, job.group) == path
                and fresh.get(job.group,{}).get('now') in job.names and len(job.names) == 1)
    def report(done,total):
        if done==total or done%max(1,total//30)==0:
            events.put(('inventory_probe', job, 'progress', (done,total)))
    status, result = 'finished', {}
    try:
        if (job.policy is not None and job.policy != policy) or not matches(data):
            raise QualitySnapshotChanged(data)
        if not valid():
            status = 'cancelled'
            return
        # Use a private controller for the group's URL, threshold and probe snapshot.
        factory = type(job.source.controller(settings)) if job.source else Controller
        rows = probe_shard(settings,((job.slot,job.group),),data,valid,factory,
                           expected_signature=job.signature,only_nodes=job.names,report=report,
                           snapshot_guard=matches)
        if not valid():
            status = 'cancelled'
            return
        if job.source:
            job.source.controller(settings)
        result = verified(rows)
        if (not protected and valid() and result and result.keys() == job.names
                and all(r.status in ('failed','timeout') for r in result.values())):
            events.put(('inventory_probe',job,'retry',None))
            review, recovered = _review(settings, data, job.group, job.names, job.source,
                                        valid, probe_shard, slot=job.slot, signature=job.signature)
            job.recheck = review
            if review.status in ('denied', 'throttled'):
                job.partial = result
                status, result = review.status, review.retry_after
            elif review.status in ('cancelled', 'outdated') or not valid():
                status, result = ('cancelled' if not valid() else review.status), {}
            else:
                result.update(recovered)
                job.advisory = review.text()
                if job.source and review.status in ('unreachable', 'cross_only', 'inconclusive'):
                    from standalone import windows_tun
                    if windows_tun.other_tun():
                        job.advisory += windows_tun.CONFLICT
    except AppRuleError:
        status = 'unverified'
    except QualitySnapshotChanged:
        status = 'outdated'
    except (ControllerHTTPError, ProbeUnavailable) as exc:
        if (getattr(exc, 'status_code', None) in (401, 403)
                or any(code in str(exc) for code in ('HTTP 401', 'HTTP 403'))):
            status, result = 'denied', exc.retry_after or 60
        elif isinstance(exc, ControllerHTTPError) and exc.status_code != 429:
            status = 'error'
        else:
            # Keep the retry deadline even if a final read invalidated the samples.
            status = 'throttled'
            if valid() and not getattr(exc, 'unverified', False):
                partial = verified(getattr(exc, 'partial_results', {}))
                if result:  # A limited low-load retry cannot discard the original round.
                    partial = {n:v for n,v in partial.items() if v.status == 'success'}
                job.partial = {**result, **partial}
                job.blocked = getattr(exc, 'blocked_nodes', ())
            result = exc.retry_after or 60
    except Exception:
        status = 'error'
    finally:
        events.put(('inventory_probe',job,status,result))
        events.put(('done',job.generation))


class CatalogProbe:
    """The host owns the network operation. UI-only readings expire independently of policies."""
    def __init__(self,pane):
        self.pane = pane
        self.job = None
        self.context = None
        self.samples = {}
        self.urls = {}
        self.last_summary = None
        self.last_recheck = None
        self.expires = math.inf
        self.progress = ''
        self._refresh_due = False

    @staticmethod
    def context_of(app):
        return (app.s.api, hash(app.s.secret), app.quality_signature,
                getattr(app, '_subscription_identity', None), getattr(app, '_probe_epoch', 0),
                ControllerSource.capture(app) if getattr(app, 'independent', False) else None)

    def reset(self):
        self._refresh_due = self._refresh_due or bool(self.samples)
        self.samples.clear()
        self.urls.clear()
        self.last_summary = None
        self.last_recheck = None
        self.context = None
        self.expires = math.inf
        if self.job:
            self.job.stop.set()

    def expire(self, now):
        if self._refresh_due or now >= self.expires:
            self._prune(self.pane.app, now)
            self._refresh_due = False
            if self.pane.app.active_page == self.pane.index and self.pane.job is None:
                self.pane.queue()
            return True
        return False

    def _prune(self, app, now=None):
        before = len(self.samples)
        context = self.context_of(app)
        if self.context != context or app.connection_stale:
            self.samples.clear()
            self.urls.clear()
            self.last_summary = None
            self.last_recheck = None
            self.context = context
        if now is None:
            now = time.monotonic()
        changed = {g for g,policy in self.urls.items() if _policy(app.s,g) != policy}
        protected = {app.s.route_bindings.get(k) for k in RELIABILITY_ROUTES}
        # A later own reading (including a timeout) supersedes manual testing.
        # Deadlines are per-node and never renewed by borrowed hints or idle syncs.
        deadlines = {group: getattr(result.values, "deadlines", {})
                     for group, result in getattr(app, "route_results", {}).items()}
        self.samples = {key:item for key,item in self.samples.items()
                        if item[0]>now and key[1] not in changed and key[0] in app.data
                        and app.data[key[0]].get('id')==item[3]
                        and (len(item) == 4 or node_identity(app.data[key[0]]) == item[4])
                        and (key[1] not in protected or app.data.get(key[1],{}).get('now') == key[0])
                        and deadlines.get(key[1], {}).get(key[0], 0) < item[0]}
        live_groups = {g for _,g in self.samples}
        self.urls = {g:url for g,url in self.urls.items() if g in live_groups}
        self.expires = min((v[0] for v in self.samples.values()), default=math.inf)
        # A view can read and prune the cache between timer ticks. Let the next
        # tick notify all consumers even when that read removed the last entry.
        if len(self.samples) < before:
            self.last_summary = None
            self.last_recheck = None
            self._refresh_due = True

    def _reader(self, app):
        """Both inventory labels and route hints must apply the same borrowing rules."""
        settings, context = app.s, self.context
        protected = {settings.route_bindings.get(k) for k in RELIABILITY_ROUTES}
        policies, members_by_group = {}, {}
        def policy(group):
            if group not in policies:
                policies[group] = _policy(settings, group)
            return policies[group]

        latest = {}
        for (name, group), sample in self.samples.items():
            if group in protected or sample[2] != 'success':
                continue
            key = name, policy(group)
            if key not in latest or sample[0] > latest[key][0]:
                latest[key] = sample[0], group

        def read(group, name):
            if app.connection_stale or app.s is not settings or self.context_of(app) != context:
                return None
            source = group
            if (name, group) not in self.samples:
                if group in protected or (name, policy(group)) not in latest:
                    return None
                if group in app.data:
                    if group not in members_by_group:
                        members_by_group[group] = set(members(app.data, group))
                    if name not in members_by_group[group]:
                        return None
                source = latest[name, policy(group)][1]
            # Resolve against the live cache. A reset, timeout or expiry retires
            # the hint even if a caller retained this reader across a refresh.
            item = self.samples.get((name, source))
            if (not item or item[0] <= time.monotonic() or name not in app.data
                    or app.data[name].get('id') != item[3]
                    or (len(item) > 4 and node_identity(app.data[name]) != item[4])
                    or (source in protected and app.data.get(source, {}).get('now') != name)):
                return None
            return item[1], source, item[2]
        return read

    def reference_reader(self, app):
        """Current, display-only hints. Never put these samples in monitor results."""
        self._prune(app)
        if not self.samples:
            return None
        lookup = self._reader(app)
        def read(group, name):
            item = lookup(group, name)
            return item[0] if item and item[2] == 'success' and item[0] > 0 else None
        return read

    def labels(self,app):
        self._prune(app)
        labels = {}
        lookup = self._reader(app)
        for node in {name for name, _ in self.samples}:
            item = lookup(app.s.group, node)
            if item and (item[1] == app.s.group or node not in app.values):
                labels[node] = item
        return labels

    def press(self):
        pane,app = self.pane,self.pane.app
        if self.job:
            self.job.stop.set()
            self.progress = '正在取消，等待已发出的请求结束…'
            pane.tell(self.progress)
            return
        if isinstance(getattr(getattr(pane,'geo',None),'stop',None),threading.Event):
            pane.tell('请先等待地区识别结束。')
            return
        if app.config_read_failed or app.connection_stale or not app.data or (pane.local and not app._live()):
            pane.tell('请先连接并刷新节点。')
            return
        if app.busy or app._restore_blocked() or app.diagnostic_waiting or app.runtime_loading:
            pane.tell('正在核对线路，请待当前操作完成后测速。')
            return
        if pane.dirty:
            pane.tell('请先应用或撤销勾选，再测已加载的节点。')
            return
        group = app.s.group
        until = max(app.group_retry_until.get(group,0),getattr(app,'_quality_blocked_until',0),
                    app.monitor_retry_at)
        wait = max(until-time.monotonic(), review_wait(app.s))
        if wait>0:
            pane.tell(f'控制器正在等待重试，请在 {math.ceil(wait)} 秒后再测。')
            return
        pane.refresh()
        if pane.local and (not app._live() or any(not p.get('names') for p in app.backend.sources.items)):
            pane.tell('正在核对订阅目录，请完成后再测速。')
            return
        slot = next((s for s in RELIABILITY_ROUTES if app.s.route_bindings.get(s) == group),
                    app.route_for_group(group) or 'other')
        remaining = route_cooldown_remaining(app.s,slot) if slot in RELIABILITY_ROUTES else 0
        if remaining > 0:
            pane.tell(f'该线路正在冷却，{math.ceil(remaining)} 秒后再测。')
            return
        names,protected = targets(app.s,app.data,pane.live.values())
        if not names:
            pane.tell('此组只测当前节点。请清空筛选。' if protected else '筛选结果中没有已加载的本组节点。')
            return
        if not pane._id_context or pane._id_context[:2] != (app.generation,group):
            pane.tell('策略组已变化，请重新筛选后测速。')
            return
        job = Job(app.generation, subscription_signature(app.data,app.s.route_bindings),
                  group,slot,names,threading.Event(), self.context_of(app),
                  tuple((n,app.data[n].get('id')) for n in names),
                  path_identity(app.data,group) if protected else None,
                  ControllerSource.capture(app) if pane.local else None, policy=_policy(app.s, group))
        self.job = job
        self.progress = (f'「{job.caption}」仅测当前节点。' if protected else
                         f'「{job.caption}」测速 0 / {len(names)}，不切换线路。')
        app.busy = True
        app.active_worker_generation = app.generation
        app.last_launch_kind = 'inventory'
        pane.measure_btn.set_text('取消测速' if not pane._tight else '取消')
        pane.tell(self.progress)
        try:
            threading.Thread(target=worker,args=(app.events,job,app.s,app.data,app.cancel),
                             daemon=True,name='catalog-probe').start()
        except RuntimeError:
            self.finish(job,'error',{})
            app.accept(('done',job.generation))

    def finish(self,job,kind,result):
        if self.job is not job:
            return
        pane, app = self.pane, self.pane.app
        if kind=='retry':
            if not job.stop.is_set() and job.generation==app.generation:
                self.progress = '本轮未连通，正在逐个复测代表节点。其他目标仅供诊断。'
                pane.tell(self.progress)
            return
        if kind=='progress':
            if (not job.stop.is_set() and job.generation==app.generation
                    and (job.context is None or job.context == self.context_of(app))):
                self.progress = f'「{job.caption}」测速 {result[0]} / {result[1]}，不切换线路。'
                pane.tell(self.progress)
            return
        self.job = None
        self.progress = ''
        pane.measure_btn.set_text(pane.measure_caption())
        if app.closing:
            return
        context = self.context_of(app) if job.context is not None else None
        same_controller = job.context is None or job.context[:2] == context[:2]
        limited = kind == 'throttled' and same_controller
        if limited or (kind == 'denied' and same_controller):
            until = time.monotonic()+result
            app._quality_blocked_until = max(getattr(app,'_quality_blocked_until',0),until)
            app.group_retry_until[job.group] = max(app.group_retry_until.get(job.group,0),until)
        if (job.generation!=app.generation or app.connection_stale or job.signature!=app.quality_signature
              or (job.source is not None and job.source != ControllerSource.capture(app))
              or job.context != context or (job.identities is not None and
                  any(n not in app.data or app.data[n].get('id') != ident for n,ident in job.identities))
              or (job.policy is not None and (job.policy != _policy(app.s,job.group)
                  or job.signature != subscription_signature(app.data,app.s.route_bindings)))
              or (job.path is not None and job.path != path_identity(app.data,job.group))):
            app.next_node_sync = 0
            text = '连接、出口或订阅已变化，已丢弃本轮测速。'
        elif job.stop.is_set() or kind=='cancelled':
            text = '已取消测速，保留原结果。'
        elif kind == 'denied':
            self.last_recheck = job.recheck
            text = f'控制器拒绝访问，请检查连接凭据。{math.ceil(result)} 秒后可重试。'
        elif kind=='unverified':
            text = '无法确认本机内核或订阅，本轮结果已丢弃。请检查连接。'
        elif kind=='outdated':
            app.next_node_sync = 0
            text = '未能核对节点或出口，本轮结果已丢弃。'
        elif limited and job.partial is None:
            text = f'控制器限流，{math.ceil(result)} 秒后再试。未核验的结果已丢弃。'
        elif kind!='finished' and not limited:
            text = '未读到完整测速结果。请刷新后重试。'
        else:
            self._prune(app)
            self.urls[job.group] = _policy(app.s,job.group)
            statuses = {}
            readings = job.partial if limited else result
            expires = time.monotonic()+REFERENCE_LIFETIME
            self.expires = min(self.expires, expires)
            for n in sorted(job.names):
                self.samples.pop((n,job.group),None)
                sample = readings.get(n)
                statuses[n] = 'throttled' if limited and (not job.blocked or n in job.blocked) else 'skipped'
                if (not sample or sample.status not in ('success','timeout','failed')
                        or (job.policy and quality_url_hash(sample.url) != job.policy[0])
                        or (sample.status == 'success' and (type(sample.delay) is not int or sample.delay <= 0))):
                    continue
                statuses[n] = sample.status
                meta = app.data[n]
                delay = sample.delay if sample.status == 'success' else 0
                self.samples[n,job.group] = (expires, delay, sample.status, meta.get('id'), node_identity(meta))
            self.last_summary = probe_summary(statuses, app.data)
            self.last_recheck = job.recheck
            title = f'控制器限流，{math.ceil(result)} 秒后再试' if limited else '测速完成'
            text = f'「{job.caption}」{title} · {self.last_summary.text()}。'
            text += job.advisory or '手测仅供参考，最长保留 10 分钟。'
            if getattr(app, 'status', None) is not None:
                app.status.set(text)
        if app.active_page==pane.index:
            pane.refresh(message=text)
        else:
            pane.tell(text)
