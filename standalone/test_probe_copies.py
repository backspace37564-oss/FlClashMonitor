"""Count healthcheck dispatches with a real pool layout and an offline transport."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

import monitor
from quality import probe_shard, subscription_signature
from source_priority import LOCAL_ID, LOCAL_OWNER
from . import probe_copies
from .backend import Backend
from .engine import Core, GROUPS, LocalController
from .live import CONNECTIONS, Pools
from .policy_scope import target_sources
from .poolset import outline, source_label
from .source_groups import group_sources, wg_nodes
from .sources import Problem
from .test_source_groups import payload, wg


URL = 'https://probe.invalid/one'
A, B = '美国 甲', '美国 乙'
LOCAL = '美国 原名'
COPY = LOCAL + ' 〔2〕'
SECOND = B + ' 〔3〕'


class CopyProbes(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(monitor._provider_wait, {}, clear=True))
        self.settings = monitor.Settings(
            group='G', url=URL, route_bindings={'google':'G','codex':'C'},
            group_policies={g:dict(regions=['美国'],probe_url=URL,threshold=500) for g in ('G','C')})
        self.rows = [dict(id=11,number=1,blob='a',web=True,names=[A,B],name='同名'),
                     dict(id=22,number=2,blob='b',web=False,names=[LOCAL],name='同名',provider_key='one'),
                     dict(id=33,number=3,blob='c',web=False,names=[B],name='同名',provider_key='two')]
        self.content = [payload(wg(1,A),wg(2,B)),payload(wg(1,LOCAL)),payload(wg(2,B))]
        self.core = core = Core.__new__(Core)
        core.settings, core.owned = self.settings, Mock(return_value=True)
        core.pools = pools = Pools.__new__(Pools)
        pools.revision, pools.bank, pools.layouts = 'epoch', 'nodes', {}
        pools.capacity, pools.core = 4, core
        core.source_groups = self.groups()
        core.source_ids = self.bank('nodes')
        core.nodes = tuple(core.source_ids)
        core.api = Mock()
        self.data = {}
        for name, source in core.source_ids.items():
            original = pools.layouts['nodes'][name][3]
            self.data[name] = {'type':'WireGuard', 'id':name, LOCAL_ID:source,
                               LOCAL_OWNER:core.source_groups.owner(source),
                               'rw-revision':'epoch', 'rw-original':original}
        for g, current in [('G',COPY),('C',A)]:
            self.data[g] = dict(type='Selector',now=current,all=list(core.nodes))
        core.api.proxies.return_value = self.data
        self.calls = []
        self.codes = {}
        self.enterContext(patch.dict(CONNECTIONS,{(self.settings.api,self.settings.secret):core}))
        self.enterContext(patch.object(monitor.Controller,'request',side_effect=self.transport))
        core.api.request.side_effect = self.transport

    def groups(self, **changes):
        docs = dict(zip(('a','b','c'),self.content),**changes)
        evidence = {p['blob']: wg_nodes(docs[p['blob']],p['names']) for p in self.rows}
        return group_sources(self.rows,evidence)

    def bank(self, bank, excluded=None):
        names, _ = outline(self.rows,(11,22,33),excluded or {})
        packets = [(source_label(p),names[p['id']],raw) for p,raw in zip(self.rows,self.content)]
        # Exercise the production mapping without ever writing a provider file.
        self.packets = packets
        self.core.root = Path('work')
        with patch('standalone.live.atomic'):
            self.core.pools.write(bank,packets,refresh=False)
        return target_sources(NS(items=self.rows),{},packets)

    def transport(self, method, path, **kwargs):
        self.assertEqual(method,'GET')
        self.assertTrue(path.endswith('/healthcheck'),path)
        wire = unquote(path.split('/')[-2])
        name, = [n for layout in self.core.pools.layouts.values()
                 for n,row in layout.items() if row[1] == wire]
        self.calls.append((name,kwargs['params']['url']))
        code = self.codes.get(name,200)
        return NS(status_code=code,headers={'Retry-After':'17'},json=lambda:{'delay':30})

    def api(self, settings):
        api = LocalController(settings)
        api.proxies = Mock(return_value=self.data)
        api.switch = Mock(side_effect=AssertionError('must not switch'))
        return api

    def calls_by_name(self):
        return Counter(n for n,_ in self.calls)

    def test_cold_start_pin_probes_physical_copy_and_fans_out_both_pairs(self):
        self.settings.group_policies['G']['pinned_node'] = COPY
        before = deepcopy((self.data,self.core.source_ids,self.core.pools.layouts))
        self.assertEqual(self.core.delay_map(URL),dict.fromkeys(self.core.nodes,30))
        self.assertEqual(self.calls_by_name(),{COPY:1,B:1})
        self.assertEqual(self.core.health_summary.counts,{'success':4})
        self.assertEqual(before,(self.data,self.core.source_ids,self.core.pools.layouts))
        self.assertEqual(self.settings.group_policies['G']['pinned_node'],COPY)

    def test_staged_layout_uses_new_proof_and_never_reintroduces_excluded_members(self):
        core = self.core
        core.staged_source_ids = self.bank('reserve',{'11':[A]})
        core.staged_source_groups = self.groups()
        core.staged_probe_pins = (SECOND,)
        def check():
            self.calls.clear()
            result = core.delay_map(URL,bank='reserve',names=tuple(core.staged_source_ids))
            self.assertEqual(result,{B:30,COPY:30,SECOND:30})
        check()
        self.assertEqual(self.calls_by_name(),{COPY:1,SECOND:1})
        core.staged_source_groups = self.groups(c=payload(dict(wg(2,B),mtu=1400)))
        check()
        self.assertEqual(self.calls_by_name(),{COPY:1,B:1,SECOND:1})
        self.assertEqual(core.source_groups.owners,{22:11,33:11})
        core.api.proxies.assert_not_called()

    def test_never_merge_by_owner_caption_protocol_or_manual_group(self):
        core = self.core
        self.rows[1]['display_parent'] = 11
        core.source_groups = self.groups(b=payload(dict(wg(1,LOCAL),udp=False))).with_manual(self.rows)
        self.data[SECOND]['type'] = 'Trojan'
        core.delay_map(URL)
        self.assertEqual(self.calls_by_name(),dict.fromkeys(core.nodes,1))
        self.calls.clear()
        self.data[SECOND]['type'] = 'WireGuard'
        self.data[SECOND]['rw-original'] = A
        self.shard()
        self.assertEqual(self.calls_by_name(),dict.fromkeys(core.nodes,1))

    def test_missing_or_disagreeing_proof_disables_sharing_even_with_old_aliases(self):
        self.core.source_groups.signatures.pop((22,LOCAL))
        self.core.source_groups.signatures[33,B] = b'x'*32
        self.core.delay_map(URL)
        self.assertEqual(self.calls_by_name(),dict.fromkeys(self.core.nodes,1))
        self.calls.clear()
        self.shard()
        self.assertEqual(self.calls_by_name(),dict.fromkeys(self.core.nodes,1))

    def test_hot_install_uses_proposed_folds_without_retargeting_either_physical_pin(self):
        core, pools = self.core, self.core.pools
        backend = Backend.__new__(Backend)
        backend.core, backend.selection_cancel, backend.root = core, None, core.root
        backend.engine_root = core.root/'sessions'/'11'/'engine'
        old = core.source_groups = self.groups(a=payload(dict(wg(1,A),mtu=1500),wg(2,B)))
        self.assertNotIn(22,old.owners)
        core.expected, core.state = (), Mock()
        backend.sources = NS(items=self.rows,source_groups=old,
                             read=lambda row:('',self.content[self.rows.index(row)]))
        pins = dict.fromkeys(GROUPS,COPY)
        pins[GROUPS[-1]] = A
        settings = replace(self.settings,group_policies={g:dict(pinned_node=p) for g,p in pins.items()})
        core.live = NS(lock=nullcontext(),failed=False,settings=settings,
                       raw=NS(configs=lambda:{'mode':'rule'}))
        self.bank('reserve')
        current = dict.fromkeys(GROUPS,pools.wire('nodes',A)[1])
        pools.stage = Mock(return_value=('reserve',core.nodes))
        pools.staged, pools.raw_picks = nullcontext, current.copy
        core.picks = lambda:{g:next(n for n in core.nodes if pools.wire(pools.bank,n)[1]==wire)
                             for g,wire in current.items()}
        target = dict(id=11,blob='epoch2',count=4,picks=pins)
        replacement = (dict(self.rows[0],blob='new'),self.content[0])
        commit = Mock()
        with (patch('standalone.backend.prepare_registry',return_value={}),
              patch('standalone.backend.app_rules.load_registry',return_value={}),
              patch('standalone.backend.app_routes.inspect_live'),
              patch('standalone.backend.target_areas',return_value={}),
              patch('standalone.backend.select',side_effect=lambda api,g,n:current.__setitem__(g,n))):
            self.codes[COPY] = 504
            with self.assertRaisesRegex(Problem,'锁定'):
                backend._install(target,self.packets,commit,settings,replacement=replacement)
            commit.assert_not_called()
            self.assertIs(core.source_groups,old)
            self.assertIsNone(core.staged_source_ids)
            self.assertEqual(pools.bank,'nodes')
            self.assertEqual(self.calls_by_name(),{COPY:1,B:1})
            self.calls.clear()
            self.codes.clear()
            backend._install(target,self.packets,commit,settings,replacement=replacement)
        commit.assert_called_once_with(pins)
        self.assertEqual(core.picks(),pins)
        self.assertEqual(self.calls_by_name(),{COPY:1,B:1})
        self.assertEqual(core.source_ids[COPY],22)
        self.assertEqual(core.source_owners[COPY],11)
        self.assertIsNone(core.staged_source_ids)
        self.assertIsNone(core.staged_source_groups)

    def test_controller_failure_and_timeout_apply_to_exactly_the_requested_copies(self):
        core = self.core
        self.codes[A] = 504
        self.assertEqual(core.delay_map(URL),{B:30,SECOND:30})
        self.assertEqual(core.health_summary.counts,{'success':2,'timeout':2})
        self.calls.clear()
        self.codes[A] = 429
        with self.assertRaises(Problem) as error:
            core.delay_map(URL,names=(A,COPY))
        self.assertEqual(error.exception.status,429)
        self.assertEqual(core.health_summary.counts,{'throttled':2})
        self.assertEqual(self.calls,[(A,URL)])

    def test_monitor_reuses_current_confirmation_and_preserves_pin(self):
        self.settings.group_policies['G']['pinned_node'] = COPY
        self.codes[COPY] = 504
        api = self.api(self.settings)
        result = monitor.check(api,self.data,lambda:True,lambda _:None)
        self.assertEqual(self.calls_by_name(),{COPY:2,B:1})
        self.assertEqual(result.values,{A:None,COPY:None,B:30,SECOND:30})
        self.assertEqual(result.current,COPY)
        api.switch.assert_not_called()

    def test_concurrent_groups_share_one_round_but_not_different_targets(self):
        def run():
            self.calls.clear()
            with patch.object(monitor,'Controller',side_effect=self.api):
                results = monitor.check_groups(self.settings,('G','C'),self.data,lambda:True,
                                               lambda _:None,allow_switch=False)
            for group, result in results.items():
                self.assertFalse(result.error,result.error)
                self.assertEqual(result.current,self.data[group]['now'])
                self.assertEqual(result.values,dict.fromkeys(self.core.nodes,30))
        run()
        self.assertEqual(len(self.calls),2)
        self.settings.group_policies['C']['probe_url'] = URL+'?other'
        run()
        self.assertEqual(Counter(url for _,url in self.calls),{URL:2,URL+'?other':2})
        self.settings.group_policies['C'].update(probe_url=URL,threshold=900)
        run()
        self.assertEqual(len(self.calls),4)

    def test_stale_bank_result_is_not_attached_to_new_same_name_node(self):
        api = self.api(self.settings)
        monitor.bind_probe_snapshot(api,self.data)
        def changed(*args,**kwargs):
            response = self.transport(*args,**kwargs)
            self.core.pools.revision = 'replacement'
            return response
        with patch.object(monitor.Controller,'request',side_effect=changed):
            with self.assertRaises(monitor.ProbeUnavailable):
                api.delay(COPY)
            with self.assertRaises(monitor.ProbeUnavailable):
                api.delay(A)
        self.assertEqual(self.calls,[(COPY,URL)])

    def test_classic_ignores_independent_lookalike_metadata(self):
        api = NS(s=self.settings,owner=self.core,delay=Mock(return_value=32))
        result = monitor.check(api,self.data,lambda:True,lambda _:None,allow_switch=False)
        self.assertEqual(api.delay.call_count,4)
        self.assertEqual(result.values,dict.fromkeys(self.core.nodes,32))

    def shard(self, **kw):
        return probe_shard(self.settings,(('google','G'),),self.data,lambda:True,self.api,
                           expected_signature=subscription_signature(self.data,self.settings.route_bindings),
                           **kw)

    def test_quality_filter_and_serial_review_do_not_expand_authorized_names(self):
        report = Mock()
        results = self.shard(report=report)
        self.assertEqual(len(self.calls),2)
        self.assertEqual(set(results),{('google',n) for n in self.core.nodes})
        self.assertIs(results['google',A],results['google',COPY])
        report.assert_called_with(4,4)
        self.calls.clear()
        results = self.shard(only_nodes=(A,COPY,SECOND),skip_nodes=(COPY,))
        self.assertEqual(self.calls_by_name(),{A:1,SECOND:1})
        self.assertEqual(set(results),{('google',A),('google',SECOND)})
        self.calls.clear()
        results = self.shard(only_nodes=(COPY,A),review_timeout_ms=2500)
        self.assertEqual(self.calls,[(COPY,URL)])
        self.assertEqual(len(results),2)

    def test_quality_throttle_covers_both_peers_without_leaking_unrequested_names(self):
        self.codes[COPY] = 429
        with self.assertRaises(monitor.ProbeUnavailable) as caught:
            self.shard(only_nodes=(A,COPY))
        self.assertEqual(set(caught.exception.blocked_nodes),{A,COPY})
        self.assertEqual(self.calls,[(COPY,URL)])
        self.assertFalse(caught.exception.partial_results)

    def test_same_digest_is_serialized_across_independent_targets_and_staged_pool(self):
        core = self.core
        core.staged_source_ids = self.bank('reserve')
        core.staged_source_groups = self.groups()
        api = self.api(self.settings)
        entered, release, dispatched = threading.Event(),threading.Event(),threading.Event()
        waiting = threading.Event()
        guard = probe_copies.guard
        def observe(groups, token):
            lock = guard(groups, token)
            if token == (11,A):
                self.assertTrue(lock.locked())
                waiting.set()
            return lock
        def blocking(*args,**kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return self.transport(*args,**kwargs)
        def staged(*args,**kwargs):
            dispatched.set()
            return self.transport(*args,**kwargs)
        core.api.request.side_effect = staged
        with (patch.object(monitor.Controller,'request',side_effect=blocking),
              patch.object(probe_copies,'guard',side_effect=observe), ThreadPoolExecutor(2) as pool):
            first = pool.submit(api.delay,COPY)
            self.assertTrue(entered.wait(2))
            second = pool.submit(core.delay_map,URL+'?second',bank='reserve',names=[A,COPY])
            try:
                self.assertTrue(waiting.wait(2))
                self.assertFalse(dispatched.is_set())
            finally:
                release.set()
            self.assertEqual(first.result(),30)
            self.assertEqual(second.result(),{A:30,COPY:30})
            self.assertTrue(dispatched.is_set())
        self.assertEqual(self.calls,[(COPY,URL),(A,URL+'?second')])


if __name__ == '__main__':
    unittest.main()
