"""Explicit, display-only measurement of the inventory filter, never used for decisions."""
from __future__ import annotations
from dataclasses import dataclass
import math
import threading
import time

from app_rules import AppRuleError
from monitor import (REFERENCE_LIFETIME, RELIABILITY_ROUTES, ControllerHTTPError, ProbeUnavailable, controller_backoff,
                     group_policy, members, route_cooldown_remaining)
from traffic_watch import ControllerSource
from observations import path_identity
from quality import probe_shard, QualitySnapshotChanged, subscription_signature


def targets(settings, data, aliases):
    group = settings.group
    valid = set(members(data,group))
    protected = any(settings.route_bindings.get(k) == group for k in RELIABILITY_ROUTES)
    if protected:
        valid.intersection_update((data.get(group,{}).get('now'),))
    return frozenset(n for n in aliases if n in valid),protected


@dataclass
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


def worker(events, job, settings, data, cancel):
    from monitor import Controller
    def valid():
        return not cancel.is_set() and not job.stop.is_set()
    protected = job.slot in RELIABILITY_ROUTES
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
        if not matches(data):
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
        result = {node:sample for (_,node),sample in rows.items() if node in job.names}
        if (job.source and not protected and valid() and result
                and all(r.status in ('failed','timeout') for r in result.values())):
            from standalone import windows_tun
            if windows_tun.other_tun():
                job.advisory = windows_tun.CONFLICT
            else:
                # Sample the same URL under a lower load. Never report another target as a pass.
                current = data.get(job.group,{}).get('now')
                first = sorted(result,key=lambda n:(n!=current,n))[:3]
                events.put(('inventory_probe',job,'retry',None))
                retry = probe_shard(settings,((job.slot,job.group),),data,valid,factory,
                                    expected_signature=job.signature,only_nodes=first,snapshot_guard=matches)
                job.source.controller(settings)
                result.update({n:v for (_,n),v in retry.items() if n in first and v.status=='success'})
                if not any(v.status=='success' for v in result.values()):
                    job.advisory='复测仍未连通。请检查订阅、测速网址和其他代理的 TUN。'
    except AppRuleError:
        status = 'unverified'
    except QualitySnapshotChanged:
        status = 'outdated'
    except ControllerHTTPError as exc:
        if exc.status_code == 429:
            status, result = 'throttled', exc.retry_after or 60
        else:
            status = 'error'
    except ProbeUnavailable as exc:
        status, result = 'throttled', exc.retry_after or 60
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
        self.expires = math.inf
        self.progress = ''
        self._refresh_due = False

    @staticmethod
    def context_of(app):
        return (app.s.api, hash(app.s.secret), app.quality_signature,
                getattr(app, '_subscription_identity', None), getattr(app, '_probe_epoch', 0))

    def reset(self):
        self._refresh_due = self._refresh_due or bool(self.samples)
        self.samples.clear()
        self.urls.clear()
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
            self.context = context
        if now is None:
            now = time.monotonic()
        changed = {g for g,url in self.urls.items() if group_policy(app.s,g)['probe_url'] != url}
        # A later own reading (including a timeout) supersedes manual testing.
        # Deadlines are per-node and never renewed by borrowed hints or idle syncs.
        deadlines = {group: getattr(result.values, "deadlines", {})
                     for group, result in getattr(app, "route_results", {}).items()}
        self.samples = {key:item for key,item in self.samples.items()
                        if item[0]>now and key[1] not in changed and key[0] in app.data
                        and app.data[key[0]].get('id')==item[3]
                        and deadlines.get(key[1], {}).get(key[0], 0) < item[0]}
        live_groups = {g for _,g in self.samples}
        self.urls = {g:url for g,url in self.urls.items() if g in live_groups}
        self.expires = min((v[0] for v in self.samples.values()), default=math.inf)
        # A view can read and prune the cache between timer ticks. Let the next
        # tick notify all consumers even when that read removed the last entry.
        if len(self.samples) < before:
            self._refresh_due = True

    def reference_reader(self, app):
        """Current, display-only hints. Never put these samples in monitor results."""
        if not self.samples:
            return None
        self._prune(app)
        if not self.samples:
            return None
        latest = {}
        for (name, _), sample in self.samples.items():
            if (sample[2] == 'success' and sample[1] and sample[1] > 0 and
                    (name not in latest or sample[0] > latest[name][0])):
                latest[name] = sample
        def read(group, name):
            # A failure at this service must not be masked by another service's success.
            item = self.samples.get((name, group), latest.get(name))
            if item and item[2] == 'success' and item[1] and item[1] > 0:
                return item[1]
            return None
        return read

    def labels(self,app):
        self._prune(app)
        labels = {}
        for (node,group),(expires,delay,status,_) in sorted(self.samples.items(),key=lambda x:x[1][0]):
            # Other services' failures say nothing about this service. Its own reading always wins.
            if group!=app.s.group:
                if status=='success' and node not in app.values:
                    labels[node] = delay,group,status
        for (node,group),(_,delay,status,_) in self.samples.items():
            if group==app.s.group:
                labels[node] = delay,group,status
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
        wait = max(until-time.monotonic(), controller_backoff(app.s, 'snapshot'))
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
                  ControllerSource.capture(app) if pane.local else None)
        self.job = job
        self.progress = (f'「{group}」仅测当前节点。' if protected else f'「{group}」测速 0 / {len(names)}，不切换线路。')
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
                self.progress = '本轮未连通，正在降低并发抽样复测…'
                pane.tell(self.progress)
            return
        if kind=='progress':
            if (not job.stop.is_set() and job.generation==app.generation
                    and (job.context is None or job.context == self.context_of(app))):
                self.progress = f'「{job.group}」测速 {result[0]} / {result[1]}，不切换线路。'
                pane.tell(self.progress)
            return
        self.job = None
        self.progress = ''
        pane.measure_btn.set_text(pane.measure_caption())
        if app.closing:
            return
        context = self.context_of(app) if job.context is not None else None
        same_controller = job.context is None or job.context[:2] == context[:2]
        if kind=='throttled' and same_controller:
            until = time.monotonic()+result
            app._quality_blocked_until = max(getattr(app,'_quality_blocked_until',0),until)
            app.group_retry_until[job.group] = max(app.group_retry_until.get(job.group,0),until)
            text = f'控制器已暂停测速，{math.ceil(result)} 秒后再试。'
        elif (job.generation!=app.generation or app.connection_stale or job.signature!=app.quality_signature
              or (job.source is not None and job.source != ControllerSource.capture(app))
              or job.context != context or (job.identities is not None and
                  any(n not in app.data or app.data[n].get('id') != ident for n,ident in job.identities))
              or (job.path is not None and job.path != path_identity(app.data,job.group))):
            app.next_node_sync = 0
            text = '连接、出口或订阅已变化，已丢弃本轮测速。'
        elif job.stop.is_set() or kind=='cancelled':
            text = '已取消测速，保留原结果。'
        elif kind=='unverified':
            text = '无法确认本机内核或订阅，本轮结果已丢弃。请检查连接。'
        elif kind=='outdated':
            app.next_node_sync = 0
            text = '未能核对节点或出口，本轮结果已丢弃。'
        elif kind!='finished':
            text = '未读到完整测速结果。请刷新后重试。'
        else:
            self.labels(app)
            self.urls[job.group] = group_policy(app.s,job.group)['probe_url']
            ok,fail = 0,0
            expires = time.monotonic()+REFERENCE_LIFETIME
            self.expires = min(self.expires, expires)
            ids = dict(job.identities or ())
            for n in job.names:
                self.samples.pop((n,job.group),None)
                sample = result.get(n)
                if sample and sample.status in ('success','timeout','failed'):
                    success = sample.status=='success'
                    ok += int(success)
                    fail += int(not success)
                    self.samples[n,job.group] = (expires,sample.delay if success else 0,sample.status,
                                                ids.get(n))
            skipped = len(job.names)-ok-fail
            text = f'「{job.group}」测速完成，{ok} 个可达，{fail} 个未连通。'
            if skipped:
                text += f'{skipped} 个无读数。'
            text += '仅供参考，保留至本组复测，最长 10 分钟。'
            if getattr(job,'advisory',''):
                text=job.advisory
                app.status.set(text)
        if app.active_page==pane.index:
            pane.refresh(message=text)
        else:
            pane.tell(text)
