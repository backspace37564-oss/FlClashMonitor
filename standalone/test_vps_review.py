"""Offline regressions for policy changes across SSH standby entry points.

Run from the repository root with python -B -m unittest standalone.test_vps_review.
Only in-memory catalogs, controller replies and selector writes are used.
"""
from contextlib import nullcontext, suppress
from dataclasses import replace
import json
from pathlib import PurePath
from threading import Lock, RLock
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

import config_store
import monitor
import network_rescue
from quality import ProbeResult
from traffic_watch import ControllerSource
from . import backend, pair_policy, session_pairs
from .flcache import LocalFile
from .live import Pools, PREFIX
from .policy_scope import GROUPS, plan_restore
from .sources import Problem, Sources
from .startup_review import startup_review


GROUP = monitor.DEFAULT_ROUTE_BINDINGS['codex']
A, B, THIRD = 'Tokyo-SSH', 'Tokyo-SSH-B', 'Tokyo-Other'
NAMES = (A, B, THIRD)
URL = 'https://route.invalid/check'


def packet(names):
    return json.dumps({'proxies': [
        dict(name=n, type='ssh', server='other.invalid' if n == THIRD else 'pair.invalid',
             port=22, username='fixture', password='fixture', **{'host-key': ['fixture-key']})
        for n in names]}).encode()


class Catalog(Sources):
    """Keep Sources' index, selection, verification and commit logic, with no storage."""
    def __init__(self):
        row = dict(id=1, number=1, name='Fixture', names=list(NAMES), count=len(NAMES),
                   web=False, blob='a' * 32, blob_sha256='a' * 64, usage={}, picks=dict.fromkeys(GROUPS, A))
        self.data = dict(items=[row], active=1)
        self.recovery_required = False
        self.backup_warning = ''
        self._stamp = b'initial'
        self._groups_cache = None
        self._wg_evidence = {}
        self._legacy_digests = {}
        self.folder = PurePath('memory')

    def _read_blob(self, item, *, previous=False):
        return '', packet(item['names']), item['blob_sha256']

    def _unchanged(self):
        pass

    def _publish(self, data):
        self.data = data
        self._stamp += b'.'


def settings(**fields):
    policy = dict(regions=['日本'], monitor_enabled=True, auto_switch_enabled=True,
                  probe_url=URL)
    policy.update(fields)
    return monitor.Settings(group=GROUP, url=URL, group_policies={GROUP: policy})


def snapshot(group=GROUP, current=A, pairs=None):
    data = {g: dict(type='Selector', now=current if g == group else A, all=list(NAMES)) for g in GROUPS}
    data.update({n: {'type': 'SSH', 'rw-source-id': 1, 'rw-revision': 'current'} for n in NAMES})
    for name, partner in (pairs or {}).items():
        data[name]['_rw_pair'] = (partner.tag, partner.other)
    return data


class Review(TestCase):
    def setUp(self):
        self.store = store = Catalog()
        self.b = b = object.__new__(backend.Backend)  # Bypass Lease and disk initialization.
        b.sources, b.core, b.root = store, None, store.folder
        b._connection_lock, b._selection_epoch = Lock(), object()
        b._lease_tag = b.selection_cancel = b.selection_valid = b.start_gate = None
        self.pairs = session_pairs.discover(store.active, packet(NAMES), dict.fromkeys(NAMES, 1), store.items)
        self.assertEqual(set(self.pairs), {A, B})
        self.tag = self.pairs[A].tag
        self.bound = settings(ssh_pair=self.tag)

    def test_backup_cannot_enable_standby_without_local_opt_in(self):
        local = backend.detached(settings(auto_switch_enabled=False))
        backup = json.dumps({'group_policies': self.bound.group_policies}).encode()
        candidate = config_store.restore_candidate(local, backup)
        restored, _ = plan_restore(local, backend.detached(candidate), self.store)
        self.assertFalse(monitor.group_policy(restored, GROUP).get(pair_policy.FIELD),
                         'Restoring a backup granted a valid pair without local approval')

    def test_unbound_preselection_with_valid_config_still_works(self):
        initial = settings()
        stamp = self.b.preselection_stamp(initial, GROUP)
        self.b.selection_valid = lambda: True
        with patch.object(backend, 'inspect', return_value=NAMES):
            self.b.preselect(initial, GROUP, 1, THIRD, expected=stamp)
        self.assertEqual(self.store.picks[GROUP], THIRD)

    def test_preselection_revoked_during_provider_verification(self):
        initial = settings()
        stamp = self.b.preselection_stamp(initial, GROUP)
        # The worker retains its old Settings object while the config revision changes.
        authorized = True
        self.b.selection_valid = lambda: authorized

        def inspect(raw, root):
            nonlocal authorized
            authorized = False
            return NAMES

        with patch.object(backend, 'inspect', inspect), suppress(Problem):
            self.b.preselect(initial, GROUP, 1, THIRD, expected=stamp)
        self.assertEqual(self.store.picks[GROUP], A, 'Preselection committed after authorization expired')

    def test_pair_enabled_during_preselection_invalidates_rendered_stamp(self):
        initial = settings()
        stamp = self.b.preselection_stamp(initial, GROUP)

        def inspect(raw, root):
            # A change to the pair alone leaves source order, pin and regions intact.
            initial.group_policies[GROUP][pair_policy.FIELD] = self.tag
            return NAMES

        with patch.object(backend, 'inspect', inspect), suppress(Problem):
            self.b.preselect(initial, GROUP, 1, THIRD, expected=stamp)
        self.assertEqual(self.store.picks[GROUP], A, 'The old preselection crossed the new pair boundary')

    def test_offline_selection_checks_revision_again_at_publication(self):
        other = dict(self.store.active, id=2, number=2, name='Copy', blob='b' * 32,
                     blob_sha256='b' * 64)
        self.store.data['items'].append(other)
        self.b.selection_valid = lambda: False
        with self.assertRaisesRegex(Problem, '磁盘设置'):
            self.b.use(other, settings())
        self.assertEqual(self.store.active['id'], 1)

    def test_failure_notice_contains_stage_without_reflecting_private_strings(self):
        import errno
        import requests
        from .desktop import _operation_error
        secret = 'https://private.invalid/link?secret=123'
        for error, hint in ((requests.Timeout(secret), '超时'),
                            (requests.ConnectionError(secret), '中断'),
                            (OSError(errno.ENOSPC, secret), '空间'),
                            (PermissionError(secret), '权限'),
                            (FileNotFoundError(secret), '文件'),
                            (monitor.ControllerHTTPError(403), 'HTTP 403'),
                            (KeyError(secret), '不完整'),
                            (RuntimeError(secret), '自查')):
            note = _operation_error('mix', error)
            self.assertIn('应用勾选', note)
            self.assertIn(hint, note)
            self.assertNotIn('private', note)

    def test_offline_mix_cannot_remove_only_the_standby(self):
        with suppress(Problem):
            self.b.mix_sources([1], {'1': [B]}, self.bound)
        self.assertNotIn(B, self.store.mix.get('excluded', {}).get('1', ()),
                         'Next startup cannot validate the pair after this offline commit')

    def test_bound_region_card_and_selector_candidates_agree(self):
        data = snapshot(pairs=self.pairs)
        policy = monitor.group_policy(self.bound, GROUP)
        chosen = monitor.candidate_pool(data, GROUP, policy)
        self.assertEqual(set(chosen.nodes), {A,B})
        self.assertIn(THIRD, chosen.members)
        self.assertEqual(set(monitor.candidate_pool(data, GROUP, monitor.group_policy(settings(), GROUP)).nodes),
                         set(NAMES))

    def test_offline_use_cannot_replace_approved_origin_with_identical_labels(self):
        other = dict(self.store.active, id=2, number=2, name='Copy', blob='b' * 32,
                     blob_sha256='b' * 64)
        self.store.items.append(other)
        copy = session_pairs.discover(other, packet(NAMES), dict.fromkeys(NAMES, 2), self.store.items)
        self.assertNotEqual(copy[A].tag, self.tag)
        with suppress(Problem):
            self.b.use(other, self.bound)
        self.assertEqual(self.store.selected, (1,), 'Unapproved source replaced the approved pair on disk')

    def test_current_bank_readback_cannot_persist_a_third_session_for_restart(self):
        # A controller readback proves what is selected, not permission to replace
        # the last valid resume point of a group with a restricted pair.
        observed = {**self.store.picks, GROUP: THIRD}
        self.b.core = NS(settings=self.bound, session_pairs=self.pairs, nodes=NAMES,
                         live=NS(lock=Lock(), failed=False), pools=NS(revision='current'),
                         source_ids=dict.fromkeys(NAMES, 1), last_picks=('current', observed))
        data = snapshot(current=THIRD, pairs=self.pairs)
        self.b.remember_snapshot(data)
        self.assertEqual(self.store.picks[GROUP], A, 'Readback replaced the only valid resume point')

    def _mixed_backup(self):
        # A single-source selection can be dormant while a checked subset is in use.
        self.b.mix_sources([1], {'1': [THIRD]}, self.bound)
        self.store.remember({**self.store.picks, GROUP: B})
        self.assertEqual((self.store.picks[GROUP], self.store.active['picks'][GROUP]), (B, A))

    def test_offline_return_to_full_source_preserves_paused_session(self):
        self._mixed_backup()
        with suppress(Problem):
            self.b.use(self.store.active, replace(self.bound, paused=True))
        self.assertEqual(self.store.picks[GROUP], B, 'Dormant A replaced the paused B before restart')

    def _hot_return(self, settings_now):
        self._mixed_backup()
        store, b = self.store, self.b
        selected = {g: PREFIX['nodes'] + n for g, n in store.picks.items()}
        writes = []

        def select(raw, group, node):
            writes.append((group, node))
            selected[group] = node

        pools = object.__new__(Pools)
        pools.bank, pools.revision = 'nodes', 'current'
        pools.layouts = {'nodes': {n: ('nodes', PREFIX['nodes'] + n, 'Fixture · 1', n) for n in (A, B)}}
        pools.staged, pools.raw_picks = nullcontext, selected.copy
        pools.stage = lambda raw, count: ('reserve', NAMES)

        def picks():
            return {g: n.removeprefix(PREFIX[pools.bank]) for g, n in selected.items()}

        live = NS(settings=settings_now, failed=False, lock=RLock(),
                  raw=NS(configs=lambda: {'mode': 'rule'}))
        b.engine_root = b.root / 'sessions' / '1' / 'engine'
        b.core = NS(live=live, pools=pools, settings=settings_now, session_pairs=self.pairs,
                    api=object(), state=dict, owned=lambda: True, picks=picks,
                    nodes=(A, B), expected=(), health_summary=None, health_unreported=(),
                    delay_map=lambda url, *, names, bank: {n: 12 if n == A else 70 for n in names})
        with (patch.object(backend, 'prepare_registry', return_value={}),
              patch.object(backend.app_rules, 'load_registry', return_value={}),
              patch.object(backend.app_routes, 'inspect_live'),
              patch.object(backend, 'select', select), suppress(Problem)):
            b.use(store.active, settings_now)
        self.assertNotIn((GROUP, PREFIX['reserve'] + A), writes, 'A dormant selection displaced the healthy B')
        self.assertEqual((picks()[GROUP], store.picks[GROUP]), (B, B))

    def test_hot_return_during_cooldown_preserves_b(self):
        self._hot_return(replace(self.bound, route_cooldowns={'codex': 4102444800}))

    def test_hot_return_does_not_race_healthy_b_even_without_cooldown(self):
        self._hot_return(self.bound)

    def test_hot_return_with_monitoring_disabled_preserves_b(self):
        self._hot_return(settings(ssh_pair=self.tag, monitor_enabled=False))

    def test_hot_return_with_automatic_switching_disabled_preserves_b(self):
        self._hot_return(settings(ssh_pair=self.tag, auto_switch_enabled=False))

    def test_hot_return_respects_pin_to_current_b(self):
        self._hot_return(settings(ssh_pair=self.tag, pinned_node=B))

    def test_malformed_second_provider_reply_cannot_confirm_first_timeout(self):
        # Exercise the real provider response decoder, not a precomputed health summary.
        core = object.__new__(backend.Core)
        core.settings, core.nodes, core.owned = self.bound, NAMES, lambda: True
        core.health_summary, core.health_unreported = None, frozenset()
        pools = core.pools = object.__new__(Pools)
        pools.bank, pools.revision, pools.layouts = 'nodes', 'current', {}
        request = Mock(side_effect=[
            NS(status_code=504),
            NS(status_code=200, json=lambda: {'delay': False}),
            NS(status_code=200, json=lambda: {'delay': 15}),
        ])
        core.api = NS(proxies=snapshot, request=request)
        with self.assertRaises(Problem):
            pair_policy.select(core, self.pairs, A, self.bound, GROUP,
                               monitor.group_policy(self.bound, GROUP), NAMES, {},
                               paused=False, check=lambda: None)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])

    def test_reviewed_local_update_cannot_remove_bound_standby(self):
        # A is still present, so the usual selected-name guard alone will pass.
        names = (A, THIRD)
        choice = LocalFile(self.store.folder / 'fixture.yaml', ())
        with (patch('standalone.flcache.read_local', return_value=packet(names)),
              patch.object(backend, 'inspect', return_value=names),
              patch('standalone.sources.os') as os_api,
              patch('standalone.subscription_update.seal', lambda data, **kw: data),
              patch('standalone.sources.seal', return_value=b'fixture'),
              patch('standalone.sources.atomic'),
              patch.object(self.store, '_stage_previous'),
              patch.object(self.store, '_cleanup_blob')):
            os_api.path.lexists.return_value = False
            with suppress(Problem):
                old = self.store.active
                review = self.b.preview_update(old, self.bound, choice=choice)
                self.assertEqual(review.removed, 1)
                self.b.apply_update(old, review, self.bound, choice=choice)
        self.assertIn(B, self.store.active['names'], 'Offline update stranded the saved pair')

    def _diagnostic_core(self, opts):
        # Let both probe_recheck and quality.probe_shard filter the real request list.
        data = snapshot(opts.group, pairs=self.pairs)
        core = NS(settings=opts, session_pairs=self.pairs, nodes=NAMES, owned=lambda: True,
                  pools=NS(revision='current'))
        tested = []

        class OfflineController:
            independent_controller = True

            def __init__(self, s):
                self.s, self.owner = s, core

            def configs(self):
                return {'mode': 'rule', 'tun': {'enable': False}}

            def proxies(self):
                return data

            def delay_result(self, name, *, url, timeout_ms):
                tested.append(name)
                if name == THIRD:
                    return ProbeResult('success', 12, 'node', url)
                return ProbeResult('failed', None, 'node', url)

        core.api = OfflineController(opts)
        return core, tested

    def test_rescue_cannot_claim_recovery_from_unrelated_third_node(self):
        owner, tested = self._diagnostic_core(self.bound)
        source = ControllerSource(NS(core=owner, engine_root=None, app_controller=type(owner.api)),
                                  owner, None, 'current')
        with (patch.object(network_rescue, 'read_windows_proxy_state', return_value={}),
              patch.object(network_rescue, 'endpoint', return_value=None),
              patch.object(network_rescue, 'describe', return_value=('off', ''))):
            advice = network_rescue.sample(self.bound, owner.api.proxies(), 'codex', source, lambda: True, False)
        self.assertIn(A, tested)
        self.assertNotIn(THIRD, tested, f'Unrelated success was counted as {advice.evidence!r}')
        self.assertNotEqual(advice.evidence, 'current_failed')

    def test_failed_start_review_does_not_expand_explicitly_empty_google_pool(self):
        google = monitor.DEFAULT_ROUTE_BINDINGS['google']
        opts = monitor.Settings(group=google, url=URL, group_policies={google: {'regions': []}})
        core, tested = self._diagnostic_core(opts)
        report = startup_review(core, URL, lambda: None)
        self.assertFalse(set(tested) - {A}, f'Cleared Google scope probed {tested}')
        self.assertNotEqual(getattr(report, 'status', None), 'recovered')

    def test_mixed_other_preserves_selected_manual_submenu(self):
        # A profile reload exposes a direct node alongside the selected manual child.
        # nested_node rejects this tree, which must not enable a flat race for Other.
        group = monitor.DEFAULT_ROUTE_BINDINGS['other']
        child = 'Tokyo region'
        opts = monitor.Settings(group=group, group_policies={group: dict(
            regions=['日本'], monitor_enabled=True, auto_switch_enabled=True, probe_url=URL)})
        before = {n: {'type': 'SSH'} for n in NAMES}
        before[group] = dict(type='Selector', now=child, all=[child, THIRD])
        before[child] = dict(type='Selector', now=A, all=[A, B])
        after = {**before, group: {**before[group], 'now': THIRD}}
        api = NS(s=opts, independent_controller=False, switch=Mock(),
                 delay=lambda n: 10 if n == THIRD else None, proxies=Mock(side_effect=[before, after]))
        with suppress(monitor.ProbeUnavailable):
            monitor.check(api, before, lambda: True, lambda message: None)
        api.switch.assert_not_called()
