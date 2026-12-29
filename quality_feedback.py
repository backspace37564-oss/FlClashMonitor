"""Per-target scan summaries. Never persist URLs, node identities or arbitrary messages."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
import time

from file_ops import atomic_write
from local_provider import plain_path


SLOTS = {'google': 'Google', 'codex': 'Codex', 'other': '其他流量'}
START_CHECKS = {'resume_check': '复测上次选点', 'batch_check': '启动批量测速',
                'single_check': '启动逐个测速', 'omitted_check': '补测上次选点',
                'extra_check': '补测缺少结果的组', 'pair_check': '同机主备核验'}
ACTIONS = {'start':'启动内核', 'stop':'断开内核', 'take':'启用系统代理', 'release':'还原系统代理',
           'port':'仅本机端口', 'mix':'应用节点选择', 'runtime':'更改运行设置', 'rules':'更新分流',
           'add':'导入订阅', 'cached':'导入副本', 'refresh':'更新订阅', 'select':'选择订阅',
           'quality':'质量评估', 'switch':'切换节点', 'elevate':'申请授权', 'review':'网络急救',
           'handoff':'交给本软件', 'keep':'保留或还给 FlClash', 'archive':'归档交接记录',
           'rollback':'接管失败后核对', 'capture_check':'核对接管状态', **START_CHECKS}
CAPTURE_STATES = {
    'started_external':'本机端口已就绪，FlClash 正在使用 TUN',
    'started_unverified':'本机端口已就绪，FlClash 状态待核对',
    'offline_external':'启动测速未通过，检测到 FlClash TUN 开启',
    'offline_unverified':'启动测速未通过，FlClash 状态未确认',
    'external_tun':'FlClash 正在使用 TUN', 'external_unknown':'无法确认 FlClash 归属或 TUN 状态',
    'external_owner':'FlClash 进程或端口归属未核实',
    'external_write':'FlClash TUN 切换结果未确认',
    'external_proxy':'系统使用外部代理或 PAC', 'pac_active':'系统已有 PAC 自动配置',
    'local_owner':'本机端口归属未确认', 'lease_changed':'系统代理归属已变化',
    'capture_changed':'确认期间接管状态已变化', 'capture_denied':'读写权限不足，请核对系统代理和数据目录权限',
    'capture_unknown':'接管状态未确认', 'proxy_unknown':'系统代理结果待核对', 'guard_failed':'异常退出时的代理还原保护未就绪',
    'restore_pending':'未确认还原，请核对系统代理和 TUN', 'restored':'已核实原接管状态',
    'proxy_released':'已撤销本次系统代理设置',
    'handoff_pending':'交接记录待处理，请到接管中心核对',
    'handoff_unknown':'交接结果待核对', 'archive_unknown':'未确认归档，请重新核对交接记录',
    'handoff_admin':'交接当前 FlClash TUN 需要管理员权限',
    'admin_required':'开启独立 TUN 需要管理员授权', 'uac_declined':'未获得管理员授权，原连接已保留',
    'uac_unknown':'授权交接未完成，请核对原连接',
    'capture_timeout':'等待接管状态超时，请重新核对', 'denied':'控制器拒绝访问',
    'tun_unknown':'TUN 状态未确认', 'tun_mismatch':'TUN 回读与请求不符',
}
STATES = {'ok':'完成', 'error':'未完成', 'unknown':'未确认', 'paused':'暂停', 'limited':'限流',
          'offline':'启动测速未通过', 'conflict':'外部接管待核对', 'lost':'内核连接中断',
          **CAPTURE_STATES,
          'not_rule':'未使用规则模式', 'no_pool':'范围内没有候选节点',
          'cross_only':'仅对照目标有响应', 'unreachable':'抽样复测未连通',
          'current':'当前节点复测有响应', 'candidate':'候选有响应，当前节点未确认',
          'current_failed':'当前节点未连通，候选有响应',
          'sparse':'可达节点很少', 'incomplete':'部分读数无效', 'partial':'部分节点未连通'}
LIMIT = 64


@dataclass(frozen=True)
class Batch:
    slots: tuple
    success: int
    timeout: int
    failed: int
    skipped: int

    @property
    def tested(self):
        return self.success + self.timeout + self.failed

    @property
    def observed_outage(self):
        return self.tested > 0 and self.success == 0

    @property
    def total(self):
        return self.tested + self.skipped

    @property
    def none_reachable(self):
        return self.observed_outage and not self.skipped

    @property
    def sparse(self):
        # A diagnostic hint only. Small pools or missing samples are inconclusive.
        return not self.skipped and self.total >= 10 and 0 < self.success * 10 <= self.total

    @property
    def state(self):
        if self.skipped:
            return 'incomplete'
        if self.none_reachable:
            return 'error'
        if self.sparse:
            return 'sparse'
        return 'partial' if self.success < self.total else 'ok'

    def caption(self):
        suffix = f'，实测 {self.tested}，跳过 {self.skipped}' if self.skipped else ''
        return '/'.join(SLOTS[s] for s in self.slots) + f' {self.success}/{self.total}' + suffix


class Scan:
    """An interrupted batch can finish later. Count each final member status once."""
    def __init__(self):
        self.pending = {}
        self.batches = []
        self.failed_current = {}

    def add(self, route, node, status):
        if route in SLOTS:
            self.pending.setdefault(route, {})[node] = status

    def finish_batch(self, current=None):
        # Equal counts alone do not prove that two groups measured the same nodes.
        groups = []
        for slot in SLOTS:
            rows = self.pending.get(slot)
            if not rows:
                continue
            node = (current or {}).get(slot)
            if node and rows.get(node) in ('failed', 'timeout'):
                self.failed_current[slot] = node
            for shared, statuses in groups:
                if statuses == rows:
                    shared.append(slot)
                    break
            else:
                groups.append(([slot], rows))
        self.pending.clear()
        finished = []
        for slots, statuses in groups:
            c = Counter(statuses.values())
            finished.append(Batch(tuple(slots), c['success'], c['timeout'], c['failed'], c['skipped']))
        self.batches.extend(finished)
        return finished

    def review_slot(self, eligible, current):
        """Only revisit a sparse group if the same selected node itself failed."""
        for all_failed in (True, False):
            for batch in self.batches:
                if batch.total < 2 or not (batch.none_reachable if all_failed else batch.sparse):
                    continue
                for slot in batch.slots:
                    if slot in eligible and (all_failed or (slot in self.failed_current
                                               and self.failed_current[slot] == current.get(slot))):
                        return slot
        return ''

    def summary(self):
        return ' · '.join(b.caption() for b in self.batches)


def _flag(value):
    return int(value) if type(value) is bool else -1


def _row(record):
    # Validate the file again on load. A malformed record must never supply UI text.
    if not isinstance(record, list) or len(record) != 7:
        return None
    stamp, action, state, tun, proxy, slots, counts = record
    if (type(stamp) is not int or not 946684800 <= stamp < 4102444800
            or not isinstance(action,str) or action not in ACTIONS
            or not isinstance(state,str) or state not in STATES
            or any(type(v) is not int or v not in (-1,0,1) for v in (tun,proxy))
            or not isinstance(slots,list) or len(slots)>3
            or any(not isinstance(v,str) or v not in SLOTS for v in slots)
            or (action == 'review' and len(slots) > 1)
            or (action in START_CHECKS and slots)
            or not isinstance(counts,list)
            or len(counts) != (4 if (slots and action != 'review') or action in START_CHECKS else 0)
            or any(type(v) is not int or not 0 <= v <= 1000000 for v in counts)):
        return None
    time_text = datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M:%S')
    context = {-1:'未知', 0:'关', 1:'开'}
    name, measure, reason = '—', '—', STATES[state]
    if slots:
        name = '/'.join(SLOTS[s] for s in slots)
    if counts:
        measure = f'{counts[0]}/{sum(counts)} 可达'
        prefix = reason + ' · ' if state in ('incomplete','sparse') else ''
        pending = '未确认' if action in START_CHECKS else '跳过'
        reason = prefix + f'超时 {counts[1]} · 未连通 {counts[2]} · {pending} {counts[3]}'
    if tun != -1 or proxy != -1:
        reason += f' · 上次读取 TUN {context[tun]}，系统代理{context[proxy]}'
    return ((time_text, ACTIONS[action], name, measure, reason),
            'normal' if state in ('ok', 'current', 'restored', 'proxy_released', 'started_external') else 'error')


class History:
    """Small local journal independent of the live controller and expiring quality scores."""
    def __init__(self, root):
        self.path = root / 'health-events.json'
        self.records = []
        self.saved = True
        try:
            if self.path.exists():
                if not plain_path(root,self.path):
                    raise ValueError
                with self.path.open('rb') as stream:
                    raw = stream.read(32769)
                if len(raw) > 32768:
                    raise ValueError
                records = json.loads(raw)
                if not isinstance(records,list):
                    raise ValueError
                self.records = [r for r in records[-LIMIT:] if _row(r)]
        except (OSError, ValueError, RecursionError, OverflowError):
            self.saved = False

    def rows(self):
        return [_row(r) for r in self.records]

    def _save(self):
        try:
            if self.path.exists() and not plain_path(self.path.parent,self.path):
                raise ValueError
            atomic_write(self.path, json.dumps(self.records, separators=(',',':')).encode(), durable=False)
            self.saved = True
        except (OSError, ValueError):
            self.saved = False

    def append(self, action, state, tun=None, proxy=None, batch=None, *, slot=''):
        counts = [batch.success,batch.timeout,batch.failed,batch.skipped] if batch else []
        slots = list(batch.slots) if batch else ([slot] if slot else [])
        data = [int(time.time()),action,state,_flag(tun),_flag(proxy),slots,counts]
        row = _row(data)
        if row:
            self.records = [*self.records[-(LIMIT-1):],data]
            self._save()
        return row

    def clear(self):
        self.records.clear()
        self._save()
