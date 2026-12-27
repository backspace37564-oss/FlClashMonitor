"""Offline only. Temporary settings, withdrawn Tk, no core or system proxy."""
from dataclasses import replace
import gc
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from config_store import decode_config, write_config_json
from monitor import Settings
from ui_kit import CardFrame, THEMES
from .group_plan import GroupPlan, region_change
from .policy_scope import fingerprint

G = Settings().route_bindings['codex']
OTHER = Settings().route_bindings['google']
LIVE = ('英国', '美国')


def settings(names, **fields):
    policy = dict(regions=list(names), **fields)
    return Settings(group=G, regions=tuple(names), group_regions={G: list(names)},
                    group_policies={G: policy, OTHER: dict(regions=['香港'])})


class RegionEdits(unittest.TestCase):
    def test_round_trip_and_lock(self):
        original = ('日本', '英国', '德国')
        proof = fingerprint('UK-A', (1, 'UK-A'))
        s = settings(original, pinned_node='UK-A', pinned_origin=proof)
        changed = replace(s, **region_change(s, G, '日本', LIVE))
        path = Path(self.enterContext(TemporaryDirectory())) / 'settings.json'
        write_config_json(path, changed)
        saved = decode_config(path.read_bytes())
        self.assertEqual(saved.regions, ('英国', '德国'))
        self.assertEqual(saved.group_regions[G], ['英国', '德国'])
        p = saved.group_policies[G]
        self.assertEqual(p['regions'], ['英国', '德国'])
        self.assertEqual((p['pinned_node'], p['pinned_origin']), ('UK-A', proof))
        self.assertEqual(saved.group_policies[OTHER]['regions'], ['香港'])
        self.assertEqual(s.group_policies[G]['regions'], list(original))
        self.assertEqual(region_change(saved, G, None, LIVE)['regions'], ('英国', '德国', '美国'))
        self.assertEqual(region_change(saved, G, '日本', LIVE, original=original)['regions'], original)
        self.assertNotIn('regions', region_change(replace(saved, group=OTHER), G, '德国', LIVE))

    def test_limits(self):
        for areas, key, offered in [
                (['英国'], '德国', LIVE), (['英国', '日本'], '日本', ()),
                (['英国'], None, ()), (['英国'], '', ())]:
            with self.subTest(areas=areas, key=key), self.assertRaises(ValueError):
                region_change(settings(areas), G, key, offered)

    def test_stable_toggle_select_all_and_explicit_clear_for_every_group(self):
        for group in Settings().known_bindings.values():
            if group == 'DIRECT':
                continue
            with self.subTest(group=group):
                s = Settings(group=group, group_policies={
                    group: dict(mode='稳住 IP', regions=['英国'], previous_multi_regions=['日本', '英国'])})
                for key, expected in [('美国', LIVE), ('英国', ('美国',)), ('美国', ()), (None, LIVE), ('', ())]:
                    s = replace(s, **region_change(s, group, key, LIVE))
                    self.assertEqual(s.regions, expected)
                    self.assertEqual(s.group_regions[group], list(expected))
                    self.assertEqual(s.group_policies[group]['regions'], list(expected))
                    self.assertNotIn('previous_multi_regions', s.group_policies[group])

    def test_chips_survive_save_and_reject_stale_actions(self):
        self.addCleanup(gc.collect)
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        store = SimpleNamespace(selected=(1,), revision=1, recovery_required=False, mix={}, picks={},
                                items=[dict(id=1, number=1, name='A', names=['UK-A', 'US-A'])])
        old = tuple(f'旧地区{i}' for i in range(40))

        def label(parent, text, *args, **kwargs):
            widget = tk.Label(parent, text=text)
            widget.pack()
            return widget

        def save(**edits):
            app.s = replace(app.s, **edits)
            return True

        app = SimpleNamespace(page_host=root, _themed_widgets=[], _card_frames=[],
                              _new_card=CardFrame, _label=label, _row=lambda *args: (), _toggle=Mock(),
                              backend=SimpleNamespace(sources=store, core=None), active_page=0,
                              inventory=SimpleNamespace(dirty=False), palette=THEMES['light'],
                              config_read_failed=False, local_task='', status=Mock(),
                              s=settings(('英国', *old), mode='稳住 IP'), save=Mock(side_effect=save))
        plan = GroupPlan(app)
        plan.open_group(G)
        self.assertTrue(plan.every.winfo_manager())
        self.assertTrue(plan.clear.winfo_manager())
        plan.chips['美国']._on_click()
        self.assertEqual(app.s.regions, ('英国', *old, '美国'))
        plan.chips['美国']._on_click()
        chip = plan.missing[old[8]]
        with patch.object(plan.missing_box, 'winfo_width', return_value=110):
            plan.wrap()
            self.assertGreater(int(chip.grid_info()['row']), 0)
            with patch.object(app, 'save', return_value=False):
                chip._on_click()
            self.assertTrue(chip._selected)
            chip._on_click()
            self.assertNotIn(old[8], app.s.regions)
            plan.present()
            self.assertIs(plan.missing[old[8]], chip)
            self.assertFalse(chip._selected)
            chip._on_click()
            self.assertEqual(app.s.regions, ('英国', *old))
        chip._on_click()
        plan.toggle('codex')
        plan.open_group(G)
        self.assertNotIn(old[8], plan.missing)
        plan.clear._on_click()
        self.assertEqual(app.s.regions, ())
        plan.every._on_click()
        self.assertEqual(set(app.s.regions), set(LIVE))
        app.save.reset_mock()
        for owner, field, value in ((app, 'local_task', 'busy'), (app, 'config_read_failed', True),
                                    (app.backend, 'core', object()), (app, 'active_page', 1)):
            with patch.object(owner, field, value):
                plan.change(old[0])
        app.inventory.dirty = True
        plan.change(old[0])
        app.inventory.dirty = False
        store.revision += 1
        plan.change(old[0])
        store.selected = ()
        plan.change(old[0])
        self.assertFalse(plan.missing)
        app.save.assert_not_called()
        root.update_idletasks()
