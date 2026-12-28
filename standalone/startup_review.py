"""Unpublished-core diagnostics. An alternate check is a new, explicitly requested operation."""
from dataclasses import replace
from monitor import candidate_pool, group_policy
from probe_recheck import recheck_failures, _TARGETS
from .sources import Problem

ALTERNATIVES = {name: url for name, _, url in _TARGETS}


class Starting:
    def __init__(self, core):
        self.core = core

    def check(self):
        if not self.core.owned() or self.core.api.owner is not self.core:
            raise ValueError('内核已变化')

    def controller(self, settings):
        self.check()
        return self.core.api


def startup_review(core, url, check):
    """Return UI-only evidence; never select a node from the comparison results."""
    source = Starting(core)
    settings = core.settings
    group = settings.route_bindings['google']
    policy = group_policy(settings, group)
    opts = replace(settings, group=group, group_policies={**settings.group_policies,
                                                       group:{**policy, 'probe_url':url}})
    data = source.controller(settings).proxies()
    pool = candidate_pool(data, group, policy)
    pin = policy.get('pinned_node')
    explicit = group in settings.group_regions or 'regions' in settings.group_policies.get(group, {})
    scope = (pin,) if pin else (pool.nodes if pool.regions else (pool.current,) if explicit else pool.members)
    if tag := policy.get('ssh_pair'):
        from .pair_policy import observed
        pair = observed(data, pool.current, tag)
        scope = tuple(n for n in scope if n in pair)
    names = tuple(name for name in scope if name in core.nodes and name in pool.members)
    def valid():
        check()
        source.check()
        return True
    return recheck_failures(opts, data, group=group, names=names, source=source, valid=valid)


class NoConnection(Problem):
    def __init__(self, detail, report=None, *, conflict=False, locked=False, unreported=False,
                 health_state=None, tested=0):
        self.health_state = health_state or ('conflict' if conflict else 'offline')
        self.conflict = conflict
        self.unreported = unreported
        self.locked = locked
        self.tested = tested
        self.review = report.status if report else ''
        self.alternate = ''
        if report:
            detail += report.text()
            if report.status == 'cross_only':
                self.alternate = next((name for name, status in report.cross
                                       if status == 'success' and name in ALTERNATIVES), '')
        title = '锁定节点未通过连通性检查，已保留锁定。' if locked else '所有节点都未通过连通性检查，'
        if unreported:
            title = '整组测速未返回节点结果，暂时无法判断线路，'
        super().__init__(title + '未启用代理。' + detail, code='no_connection')
