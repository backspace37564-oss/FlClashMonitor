from dataclasses import replace
from types import SimpleNamespace
import json
import unittest

from config_store import restore_candidate, _encode
from monitor import Settings, DEFAULT_ROUTE_BINDINGS
from .policy_scope import GROUPS, STAMP, choices, compatible, plan_restore, tag_changes, verify_pins
from .sources import Problem


def pool(*ids):
    entries = [dict(id=i, number=i, names=['US-test','Tokyo']) for i in ids]
    return SimpleNamespace(selected=ids, recovery_required=False, items=entries, mix={})


class BackupScope(unittest.TestCase):
    def setUp(self):
        self.s = Settings()
        self.group = GROUPS[0]
        self.policy = {self.group: {'pinned_node':'US-test','auto_switch_enabled':True}}
        self.signed = replace(self.s, group_policies=tag_changes(self.s, self.policy, pool(1)))

    def test_same_source_retains_pin_across_export_and_reorder(self):
        candidate = restore_candidate(self.s, _encode(self.signed))
        plan, note = plan_restore(self.s, candidate, pool(1, 2))
        self.assertFalse(note)
        self.assertEqual(plan.group_policies[self.group]['pinned_node'], 'US-test')
        verify_pins(plan, pool(1))
        with self.assertRaises(Problem):
            verify_pins(plan, pool(2))
        with self.assertRaises(Problem):
            verify_pins(plan, pool(2, 1))

    def test_source_mismatch_cannot_carry_permission_across_restore(self):
        candidate = restore_candidate(self.s, _encode(self.signed))
        plan, note = plan_restore(self.s, candidate, pool(2))
        self.assertIn(self.group, note)
        updated = plan.group_policies[self.group]
        self.assertFalse(updated['pinned_node'])
        self.assertFalse(updated['auto_switch_enabled'])
        self.assertNotIn(STAMP, updated)
        self.assertEqual(self.signed.group_policies[self.group]['pinned_node'], 'US-test')

    def test_legacy_backup_does_not_borrow_local_source_proof(self):
        data = json.loads(_encode(self.signed))
        data['group_policies'][self.group].pop(STAMP)
        data['group_policies'][self.group]['pinned_node'] = 'Tokyo'
        candidate = restore_candidate(self.signed, json.dumps(data).encode())
        self.assertNotIn(STAMP, candidate.group_policies[self.group])
        plan, note = plan_restore(self.signed, candidate, pool(1))
        self.assertTrue(note)
        self.assertEqual(plan.group_policies[self.group]['pinned_node'], 'US-test')
        verify_pins(plan, pool(1))

    def test_new_manual_pin_changes_scope_but_normal_edit_cannot(self):
        moved = tag_changes(self.signed, {self.group: {'pinned_node':'Tokyo'}}, pool(1))
        self.assertNotEqual(moved[self.group][STAMP], self.signed.group_policies[self.group][STAMP])
        same = tag_changes(self.signed, self.policy, pool(2))
        with self.assertRaises(Problem):
            verify_pins(replace(self.s, group_policies=same), pool(2))

    def test_classic_binding_is_mapped_before_restore(self):
        legacy = replace(self.s, route_bindings={**DEFAULT_ROUTE_BINDINGS,'google':'External','other':'DIRECT'})
        self.assertFalse(compatible(legacy))
        planned, note = plan_restore(self.s, legacy, pool(1))
        self.assertTrue(note)
        self.assertTrue(compatible(planned))
        self.assertIn(planned.route_bindings['google'], choices('google'))
        self.assertEqual(planned.route_bindings['other'], 'DIRECT')
        self.assertNotIn('DIRECT', choices('codex'))
