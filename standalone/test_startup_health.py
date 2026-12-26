"""No network or OS state: feed startup the exact controller response classes."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
from threading import Lock
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch
import time

from monitor import Settings
from .backend import Backend
from .sources import Problem
from .startup_health import GROUPS, PARALLEL, StartGate, startup_delays


class StartupHealth(TestCase):
    def setUp(self):
        self.s = Settings(group=GROUPS[0])
        self.names = tuple(f'{area} {index}' for area in ('日本','美国','香港') for index in range(6))
        self.core = NS(nodes=self.names, settings=self.s, exit_map={}, source_groups=None, source_owners={})
        self.measure = self.core.delay_map = Mock(side_effect=self.probe)
        self.active = self.names[0]
        self.saved = dict.fromkeys(GROUPS, self.active)
        self.pins = [None]*len(GROUPS)
        self.progress = Mock()
        self.steps = []
        self.peer = self.enterContext(patch('standalone.windows_tun.other_tun',return_value=False))

    def probe(self, url, *, names=None):
        self.assertEqual(url, self.s.url)
        value = self.steps.pop(0)
        if isinstance(value,Exception):
            raise value
        if callable(value):
            value = value(names)
        positive, missing = value
        self.core.health_unreported = frozenset(missing)
        requested = set(names if names is not None else self.names)
        self.assertFalse((set(positive) | set(missing)) - requested)
        self.assertFalse(set(positive).intersection(missing))
        self.core.health_summary = NS(counts=Counter(success=len(positive),unreported=len(missing),
                                                      failed=len(requested.difference(positive, missing))))
        return positive

    def run_steps(self, *steps):
        self.steps.extend(steps)
        result = startup_delays(self.core, self.s.url, self.saved, self.pins, lambda:None,self.progress)
        self.assertFalse(self.steps)
        return result

    def test_five_routes_one_previous_node_one_request(self):
        outcomes,note=self.run_steps(({self.active:31},()))
        self.assertEqual(outcomes,{self.active:31})
        self.assertIn('快速恢复',note)
        self.measure.assert_called_once_with(self.s.url,names=(self.active,))

    def test_quick_start_deduplicates_pins_and_does_not_replace_them(self):
        self.pins[:3]=[self.names[1],self.names[1],self.names[2]]
        expected=tuple(dict.fromkeys([*self.pins[:3],self.active]))
        self.run_steps((dict.fromkeys(expected,44),()))
        self.measure.assert_called_once_with(self.s.url,names=expected)

    def test_dedicated_standby_is_not_probed_as_a_general_candidate_on_resume(self):
        self.saved[GROUPS[0]] = self.names[2]
        self.core.settings = replace(self.s, group_policies={GROUPS[0]:{'ssh_pair': 'a'*64}})
        results, note = self.run_steps(({self.active: 37}, ()))
        self.assertEqual(results, {self.active: 37})
        self.assertIn('单独核验 1 组', note)
        self.measure.assert_called_once_with(self.s.url, names=(self.active,))

    def test_fresh_region_evidence_precedes_matching_name(self):
        self.core.settings=replace(self.s,group_policies={GROUPS[0]:{'regions':['日本']}})
        self.core.exit_map={self.names[-1]:{'_exit':('日本',time.time()+1800)}}
        self.run_steps(({self.names[-1]:67,self.active:10},()))
        self.measure.assert_called_once_with(self.s.url)

    def test_explicit_batch_failure_does_not_retry_again(self):
        result,_=self.run_steps(({},()),({self.names[1]:59},()))
        self.assertEqual(result,{self.names[1]:59})
        self.assertEqual(self.measure.call_count,2)

    def test_transient_missed_choice_gets_one_confirmation_before_replacement(self):
        self.core.start_gate=StartGate()
        result,note=self.run_steps(({},()),({self.names[1]:59},[self.active]),({self.active:97},()))
        self.assertEqual(result,{self.active:97,self.names[1]:59})
        self.assertIn('逐个复测可用 1/1',note)
        self.assertEqual(self.measure.call_count,3)
        self.measure.assert_called_with(self.s.url,names=(self.active,))
        self.assertEqual(self.core.health_unreported,{self.active})
        self.assertEqual([a for a,_ in self.core.start_gate.measurements],
                         ['resume_check','batch_check','omitted_check'])
        self.assertEqual(self.core.start_gate.measurements[0][1].failed,1)

    def test_missing_twice_does_not_invent_a_healthy_old_choice(self):
        result,note=self.run_steps(({},()),({self.names[1]:59},[self.active]),({},()))
        self.assertEqual(result,{self.names[1]:59})
        self.assertIn('逐个复测可用 0/1',note)
        self.assertEqual(self.measure.call_count,3)

    def test_uncertain_tun_does_not_repeat_failed_fast_probe(self):
        self.peer.return_value=None
        result,_=self.run_steps(({},()),({self.names[1]:59},[self.active]))
        self.assertEqual(result,{self.names[1]:59})
        self.assertEqual(self.measure.call_count,2)

    def test_retry_is_deduplicated_and_excludes_group_specific_pair(self):
        self.saved[GROUPS[0]]=self.names[2]
        self.saved[GROUPS[1]]=self.names[3]
        self.core.settings=replace(self.s,group_policies={GROUPS[0]:{'ssh_pair':'a'*64}})
        result,_=self.run_steps(({self.names[3]:58},()),
            ({self.names[1]:25},[self.active,self.names[2],self.names[3]]),({self.active:84},()))
        self.assertEqual(result,{self.names[1]:25,self.active:84,self.names[3]:58})
        self.measure.assert_called_with(self.s.url,names=(self.active,))
        self.assertNotIn(self.names[2],result)

    def test_limit_during_confirmation_stops_automatic_selection(self):
        with self.assertRaises(Problem):
            self.run_steps(({},()),({self.names[1]:59},[self.active]),Problem('limited',status=429))
        self.assertEqual(self.measure.call_count,3)

    def test_all_omissions_without_saved_node_give_one_bounded_diverse_check(self):
        self.saved={}
        def one(names):
            self.assertEqual(len(names),PARALLEL)
            self.assertEqual(len(set(n.split()[0] for n in names)),3)
            return {names[1]:76},()
        values,note=self.run_steps(({},self.names),one)
        self.assertIn('补测可用 1/',note)
        self.assertEqual(len(values),1)
        self.assertEqual(self.core.health_summary.counts['unreported'],len(self.names))

    def test_unverified_tun_does_not_intensify_full_failure(self):
        self.saved={}
        for state in (True,None):
            with self.subTest(state=state):
                self.peer.return_value=state
                self.measure.reset_mock()
                result,note=self.run_steps(({},self.names))
                self.assertEqual((result,note),({},''))
                self.measure.assert_called_once_with(self.s.url)

    def test_missing_region_probes_only_those_eligible(self):
        self.saved={}
        self.core.settings=replace(self.s,group_policies={GROUPS[0]:{'regions':['美国']}})
        missing=self.names[6:]
        def probe(names):
            self.assertTrue(names)
            self.assertTrue(all(n.startswith('美国') for n in names))
            return {names[-1]:41},()
        values,note=self.run_steps(({self.active:14},missing),probe)
        self.assertEqual(len(values),2)
        self.assertIn('补测可用',note)

    def test_only_prior_authorized_choices_during_pause(self):
        self.core.settings=replace(self.s,paused=True)
        result,note=self.run_steps(({},()),({},self.names))
        self.assertFalse(result)
        self.assertFalse(note)
        self.assertEqual(self.measure.call_count,2)

    def test_does_not_expand_explicitly_empty_group(self):
        self.core.settings=replace(self.s,group_policies={g:{'regions':[]} for g in GROUPS})
        self.saved={}
        result,_=self.run_steps(({},self.names))
        self.assertFalse(result)
        self.measure.assert_called_once()

    def test_early_confirmation_does_not_override_a_newer_explicit_negative(self):
        self.saved[GROUPS[2]]=self.names[2]
        outcome,_=self.run_steps(({self.active:19},()),({self.names[2]:23},()))
        self.assertNotIn(self.active,outcome)

    def test_never_downgrades_a_controller_limit_to_another_request(self):
        with self.assertRaises(Problem):
            self.run_steps(Problem('limited', status=429))
        self.measure.assert_called_once()

    def test_cancel_while_quick_validation_skips_second_phase(self):
        gate=StartGate()
        def cancel(names):
            gate.cancel()
            return {},()
        self.steps.append(cancel)
        with self.assertRaisesRegex(Problem,'取消连接'):
            startup_delays(self.core,self.s.url,self.saved,self.pins,gate.check,self.progress)
        self.measure.assert_called_once()

    def test_cannot_cancel_a_publication_and_cannot_publish_a_cancellation(self):
        gate=StartGate()
        self.assertTrue(gate.cancel())
        with self.assertRaises(Problem):
            gate.seal()
        gate=StartGate()
        gate.seal()
        self.assertFalse(gate.cancel())
        gate.check()


class Persistence(TestCase):
    def setUp(self):
        self.backend=b=Backend.__new__(Backend)
        self.remember=Mock()
        b.sources=NS(remember=self.remember,picks=dict.fromkeys(GROUPS,'old'))
        self.target=dict.fromkeys(GROUPS,'selected')
        self.lock=Lock()
        b.core=self.core=NS(live=NS(lock=self.lock,failed=False),pools=NS(revision='X'),
                            last_picks=('X',self.target),nodes=['old','selected'],source_ids={'selected':2})
        self.data={g:{'now':'selected'} for g in GROUPS}
        self.data['selected']={'rw-source-id':2,'rw-revision':'X'}

    def test_store_only_latest_independently_confirmed_picks(self):
        self.assertTrue(self.backend.remember_snapshot(self.data))
        self.remember.assert_called_once_with(self.target)

    def test_stale_card_same_name_elsewhere_and_stale_bank_are_ignored(self):
        self.data[GROUPS[0]]['now']='old'
        self.assertFalse(self.backend.remember_snapshot(self.data))
        self.data[GROUPS[0]]['now']='selected'
        self.data['selected']['rw-source-id']=1
        self.assertFalse(self.backend.remember_snapshot(self.data))
        self.data['selected']['rw-source-id']=2
        self.core.pools.revision='Y'
        self.assertFalse(self.backend.remember_snapshot(self.data))
        self.remember.assert_not_called()

    def test_no_write_while_hot_update_owns_bank(self):
        with self.lock:
            self.assertFalse(self.backend.remember_snapshot(self.data))
        self.core.last_picks=None
        self.assertFalse(self.backend.remember_snapshot(self.data))
        self.remember.assert_not_called()
