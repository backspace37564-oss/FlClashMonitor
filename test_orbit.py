"""Dashboard contracts. Never open a real profile, proxy, network or desktop session."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import desk_preferences
import monitor
import orbit_art
import orbit_picker
import test_regressions as reg
from traffic_panel import Reading


class OrbitModel(unittest.TestCase):
    def test_import_tiles_only_on_an_idle_empty_orbit_dashboard(self):
        from landing import offline
        from test_home_continuity import CATALOG
        empty = replace(CATALOG, live=False, sources=0, total=0, selected=0, regions=())
        for width in (384, 612, 800):
            for orbit, catalog, show in ((True, empty, True), (False, empty, False),
                                         (True, replace(empty, recovery=True), False),
                                         (True, replace(empty, task="导入中"), False)):
                with self.subTest(width=width, orbit=orbit, task=catalog.task,
                                  recovery=catalog.recovery), patch('landing.draw_globe'):
                    surface = Mock(orbit=orbit, _density=0, _palette=dict(
                        chart="blue", card="white", card_hover="silver", border="gray",
                        muted="gray", success="green"))
                    surface._planet.return_value = width * .6
                    offline(surface, width, 12, catalog)
                    tiles = [c.args for c in surface._face.call_args_list]
                    self.assertEqual([t[0] for t in tiles],
                                     ["desk-import/link", "desk-import/file", "desk-import/cache"] if show else [])
                    self.assertEqual(surface._planet.called, orbit)
                    for i, (_, left, top, right, bottom, *_) in enumerate(tiles):
                        self.assertTrue(0 <= left < right <= width and top < bottom)
                        for _, x, y, x2, y2, *_ in tiles[:i]:
                            self.assertTrue(left >= x2 or x >= right or top >= y2 or y >= bottom)

    def test_offline_import_shortcuts_use_original_commands_and_never_connect(self):
        from standalone.desktop import Desktop
        source = SimpleNamespace(items=[])
        app = SimpleNamespace(
            active_page=5, backend=SimpleNamespace(sources=source, core=None),
            home=SimpleNamespace(surface=SimpleNamespace(_session_revision=42)),
            closing=False, _can_import=Mock(return_value=True), _session_revision=lambda:42,
            cache_options=[], cache_choice=Mock(), link_entry=Mock(), _toggle_cache=Mock(),
            _toggle=Mock(), _import_file=Mock(), _import_link=Mock())
        app.select_page = Mock(side_effect=lambda i:setattr(app, "active_page", i))
        for key in ("link", "file", "cache"):
            app.active_page = 5
            Desktop._home_import(app, key)
            self.assertEqual(app.active_page, 6)
        app._import_file.assert_called_once_with()
        app._toggle_cache.assert_called_once_with()
        app._import_link.assert_not_called()
        app._toggle.assert_not_called()
        app.active_page = 5
        app.home.surface._session_revision = 41
        Desktop._home_import(app, "file")
        app.home.surface._session_revision = 42
        source.items.append({"id": 1})
        Desktop._home_import(app, "file")
        self.assertEqual(app.active_page, 5)
        app._import_file.assert_called_once_with()

    def test_artwork_works_offline_for_both_plates_at_each_scale(self):
        for theme in (True, False):
            for place in ("日本", "韩国", "美国", "加拿大", "", "未识别"):
                route = orbit_art.projection(place)
                for t in range(101):
                    self.assertTrue(all(0 < p < 1 for p in orbit_art.point(route, t/100)))
                bed = "#141420" if theme else "#f7f8ff"
                img = orbit_art.scene(360, 164, 14, theme, bed, route, True)
                self.assertEqual(img.size, (360, 164))
                self.assertGreater(len(img.getcolors(100000)), 128)
                idle = orbit_art.scene(360, 164, 14, theme, bed, route, False)
                self.assertNotEqual(img.tobytes(), idle.tobytes())

    def test_monotone_curve_never_invents_a_peak_or_negative_rate(self):
        from orbit_chart import axis_labels
        self.assertEqual(axis_labels(24*1024**2), ("24 MiB/s", "16", "8", "0"))
        self.assertEqual(axis_labels(1), ("1 B/s", "0.7", "0.3", "0"))
        values = [(0, 3), (22, 50), (35, 2), (94, 2), (114, 8), (204, 100)]
        path = orbit_art._spline(values)
        self.assertLess(len(values), len(path))
        for (a, low), (b, high) in zip(values, values[1:]):
            self.assertIn((a, low), path)
            self.assertTrue(all(min(low, high) <= v <= max(low, high)
                                for x, v in path if a <= x <= b))
        self.assertEqual(path[-1], values[-1])
        self.assertEqual(orbit_art.peak_for(()), 1)
        for rate in [0, .5, 5, 48, 129, 1024, 32*1024**3+1]:
            self.assertGreaterEqual(orbit_art.peak_for([(0, rate, rate/3)]), max(1, rate))

    def test_existing_prefs_can_switch_back_without_changing_data_or_opt_ins(self):
        # Use a temporary preference store. These tests are about view migration,
        # not the Windows key provider.
        with TemporaryDirectory() as directory, patch.object(
                desk_preferences, "seal", side_effect=lambda data, **_: data):
            old = desk_preferences.Preferences(directory)
            old.set("density", "compact")
            old.set("gesture", "single")
            old.set("start", "groups")
            old.toggle_star("1"*64)
            # v5.0.x did not have a dashboard field.
            import json
            doc = json.loads(old.path.read_bytes())
            doc["values"].pop("dashboard", None)
            old.path.write_text(json.dumps(doc), encoding="utf-8")
            before = old.path.read_bytes()
            fresh = desk_preferences.Preferences(Path(directory))
            self.assertFalse(fresh.warning)
            self.assertEqual(fresh.path.read_bytes(), before)
            self.assertEqual(fresh.values["dashboard"], "orbit")
            self.assertEqual(fresh.values["traffic"], "off")
            fresh.set("dashboard", "classic")
            restored = desk_preferences.Preferences(directory)
            self.assertEqual(restored.values, {**old.values, "dashboard": "classic"})
            self.assertEqual(restored.stars, old.stars)
            restored.set("dashboard", "orbit")
            restored.undo()
            self.assertEqual(restored.values["dashboard"], "classic")
            restored.cards_home()
            self.assertEqual(restored.values["dashboard"], "orbit")
            self.assertEqual(restored.values["traffic"], "graph")
            self.assertEqual(restored.values["gesture"], "single")
            self.assertEqual(restored.stars, old.stars)


class OrbitUI(unittest.TestCase):
    setUpClass = classmethod(reg.PanelIntegrationTest.setUpClass.__func__)
    _release_widgets = classmethod(reg.PanelIntegrationTest._release_widgets.__func__)
    drain_events = reg.PanelIntegrationTest.drain_events

    def setUp(self):
        reg.PanelIntegrationTest.setUp(self)
        app = self.app
        app.s.group_policies[app.s.group] = dict(
            auto_switch_enabled=True, monitor_enabled=True, regions=["日本", "美国"])
        app.s.group_regions[app.s.group] = ["日本", "美国"]
        data = reg.example_data()
        self.first, self.second = "日本 · 主线", "美国 · 备用"
        data[app.s.group] = reg.selector(self.first, self.second, "英国 · 池外")
        for name in data[app.s.group]["all"]:
            data[name] = {"type": "Vless", "provider-name": "source"}
        data[self.first]["_exit"] = "美国", time.time() + 3600
        app.apply_node_snapshot(data)
        app.select_page(5)
        app._refresh_home()
        self.h = app.home.surface
        self.h.remember = None
        self.h.set_dashboard("orbit")
        self.h.set_animation_enabled(False)
        self.h.traffic_mode = "off"
        self.h.route_first = False
        self.h.tools = False
        self.h.expanded = False
        self.h.activate("pick/codex")
        self.addCleanup(self._reset)
        self.paint()

    def _reset(self):
        if self.app.home.picker:
            self.app.home.picker.dismiss(immediate=True, focus=False)
        self.h.traffic = Reading()

    def paint(self, width=1080):
        self.h.paint(round(self.h.scale * width), 760)

    def text(self):
        return [self.h.itemcget(k, "text") for k in self.h.find_all() if self.h.type(k) == "text"]

    def test_measured_region_beats_caption_without_starting_a_probe(self):
        self.assertTrue(self.h.model.line("codex").measured)
        self.assertEqual(self.h.model.line("codex").area, "美国")
        self.app.data[self.first]["_exit"] = "美国", 0
        with patch.object(self.app, "launch") as worker:
            self.app._refresh_home()
            self.paint()
            self.assertFalse(self.h.model.line("codex").measured)
            self.assertEqual(self.h.model.line("codex").area, "日本")
            worker.assert_not_called()

    def test_both_dashboards_expose_all_services_and_have_separate_hit_rectangles(self):
        h = self.h
        for theme in ("dark", "light"):
            self.app.apply_theme(theme)
            for style in ("classic", "orbit"):
                h.set_dashboard(style)
                for width in (342, 528, 609, 610, 719, 764, 899, 900, 1200):
                    with self.subTest(theme=theme, style=style, width=width):
                        self.paint(width)
                        self.assertTrue({"quick", "pause", "measure", "observe", "rescue", "details",
                                         *("pick/"+k for k in monitor.ROUTE_ORDER)} <= h.hits.keys())
                        if style == "orbit":
                            self.assertIn("hero/pick-node", h.hits)
                            self.assertIn("hero/mode", h.hits)
                            self.assertNotIn("period/30", h.hits)
                        hits = list(h.hits.items())
                        for i, (key, (x, y, r, b)) in enumerate(hits):
                            self.assertTrue(0 <= x < r <= width+1 and y < b, key)
                            for other, (a, c, d, e) in hits[:i]:
                                self.assertTrue(r <= a or d <= x or b <= c or e <= y, (key, other))

    def test_toolbar_keeps_pin_control_distinct_from_primary_action(self):
        h = self.h
        line = h.model.line(h.slot)
        locked = replace(line, controls=replace(line.controls, locked=True))
        h.present(replace(h.model, lines=tuple(locked if r == line else r for r in h.model.lines)))
        self.paint()
        self.assertIn("hero/controls", h.hits)
        self.assertIn("hero/mode", h.hits)
        self.assertNotIn("hero/pick-node", h.hits)
        self.assertIsNone(orbit_picker.choices(self.app, "codex"))
        h.activate("hero/mode")
        self.assertTrue(h.tools)
        self.paint()
        self.assertLess(h.hits["lock"][3], h.hits["pick/codex"][1])
        h.activate("hero/controls")
        self.assertFalse(h.tools)
        h.activate("controls")
        self.paint()
        self.assertGreater(h.hits["lock"][1], h.hits["pick/codex"][3])

    def test_clicking_a_service_is_preview_only_even_when_automatic(self):
        h, app = self.h, self.app
        original = app.s.group
        with patch.object(app, "launch") as work, patch.object(app, "manual_node") as switch:
            for slot in ["google", "codex", "google", "other", "domestic", "codex"]:
                h.activate("pick/"+slot)
                self.paint()
                self.assertEqual((app.s.group, h.slot), (original, slot))
                if slot == "domestic":
                    self.assertNotIn("hero/pick-node", h.hits)
                    self.assertIn("hero/manage", h.hits)
            work.assert_not_called()
            switch.assert_not_called()

    def test_switch_supports_intermediate_frames_and_immediate_reduced_motion(self):
        h = self.h
        self.assertIn("pause", h.hits)
        self.assertTrue({"switch-track", "switch-thumb"} <= h._live_slots.keys())
        h._paint_track(.5)
        h._stretch_knob(3.)
        h._paint_knob(.23)
        h.present(replace(h.model, paused=True))
        self.paint()
        self.assertEqual((h._track_mix, h._knob, h._knob_stretch), (0., 0., 0.))
        # Deleting the previous animated frame must not release the replacement's
        # track. This used to fail on the next reversal following an idle paint.
        slots = (h._live_slots["switch-track"], h._live_slots["switch-thumb"])
        h._paint_track(.46)
        h._stretch_knob(2.)
        h._paint_knob(.45)
        h._stop_switch()
        self.paint()
        self.assertIs(h._live_slots["switch-track"], slots[0])
        self.assertIs(h._live_slots["switch-thumb"], slots[1])
        h._paint_track(.56)
        h._stretch_knob(2.)
        h.set_animation_enabled(False)
        self.assertIsNone(h._arc_sprite)
        self.assertIsNone(h._arc_progress)

    def test_period_change_and_rate_refresh_do_not_rebuild_the_rest(self):
        h = self.h
        h.traffic_mode = "graph"
        h.traffic = Reading((600, 120, 2), (120, 16), ((0, 120, 16), (30, 80, 15), (60, 90, 10)), "")
        for order in (False, True):
            h.route_first = order
            h.activate("period/60")
            self.paint()
            h.activate("period/15")
            self.paint()
            self.assertEqual(h._graph_hit[-2], ((60, 90, 10),))
            self.assertEqual(h._graph_hit[-1], 15)
            controls = dict(h.hits)
            old = set(h.find_all())-set(h.find_withtag("traffic-reading"))
            labels = len(h.find_withtag("traffic-reading"))
            h.traffic = replace(h.traffic, rates=(121 if order else 122, 22))
            self.paint()
            self.assertEqual(old, set(h.find_all())-set(h.find_withtag("traffic-reading")))
            self.assertEqual(len(h.find_withtag("traffic-reading")), labels)
            self.assertEqual(controls, h.hits)
        h.traffic_mode = "off"
        self.paint()
        self.assertIsNone(h._graph_hit)
        self.assertFalse(h.find_withtag("traffic-reading"))

    def _open(self):
        self.h.activate("hero/pick-node")
        picker = self.app.home.picker
        self.assertIsNotNone(picker.scope)
        self.assertNotIn("英国 · 池外", picker.scope.names)
        picker.query.set("备用")
        self.assertEqual([r.key for r in picker.listbox.rows], [self.second])
        picker.listbox.choose(0)
        return picker

    def test_accelerated_picker_shares_native_checks_and_submits_once(self):
        from orbit_protocol import DashboardSession
        app = self.app
        app._refresh_home()
        view = DashboardSession(app)
        def send(seq, kind, **kw):
            view.handle(dict(type=kind, slot=self.h.slot, seq=seq, revision=view.revision, **kw))
        view.state()
        with patch.object(app, 'manual_node') as change:
            send(1, 'action', key='pick-node')
            options = view.responses.pop()
            self.assertEqual(options['type'], 'options')
            pick = next(row for row in options['items'] if row['name']==self.second)
            self.assertNotIn("英国 · 池外", [r['name'] for r in options['items']])
            app.s.group_policies[app.s.group]['pinned_node'] = self.first
            send(2, 'commit', picker=options['picker'], index=pick['id'])
            change.assert_not_called()
            app.s.group_policies[app.s.group].pop('pinned_node')
            app._refresh_home()
            view.state()
            send(3, 'action', key='pick-node')
            current = view.responses.pop()
            self.assertEqual(current['type'], 'options')
            idx = next(row['id'] for row in current['items'] if row['name']==self.second)
            send(4, 'commit', picker=current['picker'], index=idx)
            send(5, 'commit', picker=current['picker'], index=idx)
            change.assert_called_once_with(self.second)

    def test_picker_preselection_is_local_rechecks_identity_and_dispatches_once(self):
        with patch.object(self.app, "manual_node") as switch:
            panel = self._open()
            switch.assert_not_called()
            self.app.data[self.second]["provider-name"] = "other"
            panel.commit()
            switch.assert_not_called()
            self.assertIsNone(panel.scope)
            self.paint()
            panel = self._open()
            panel.commit()
            panel.commit()
            switch.assert_called_once_with(self.second)

    def test_stale_pending_pick_cannot_be_applied_across_session_pin_or_filter(self):
        app = self.app
        with patch.object(app, "manual_node") as switch:
            p = self._open()
            p.query.set("没有这个节点")
            p.commit()
            self.assertFalse(p.listbox.rows)
            self.assertTrue(p.confirm_btn._disabled)
            p.dismiss(immediate=True)
            self.paint()
            p = self._open()
            with patch.object(app, "_session_revision", return_value=999999):
                p.guard()
            self.assertIsNone(p.scope)
            self.paint()
            p = self._open()
            app.s.group_policies[app.s.group]["pinned_node"] = self.first
            p.commit()
            self.assertIsNone(p.scope)
            self.assertFalse(p.listbox.rows)
            switch.assert_not_called()

    def test_self_check_guide_yields_to_pending_and_historical_reports(self):
        app = self.app
        from datetime import datetime
        from diagnostics import DiagnosticReport
        guide = app.diagnostic_guide
        with patch.object(app, "diagnostic_report", None), patch.object(app, "_diagnostic_snapshot", None):
            app._render_diagnostic_text()
            self.assertTrue(guide._active)
            app.diagnostic_waiting = True
            app._render_diagnostic_text()
            self.assertFalse(guide._active)
            app.diagnostic_waiting = False
            app._render_diagnostic_text(snapshot=DiagnosticReport(datetime.now(), (), review="历史结果"))
            self.assertFalse(guide._active)
            self.assertIn("历史结果", app.diagnostic_text.get("1.0", "end"))

    def test_check_guide_follows_connection_availability_and_cancels_stale_press(self):
        app = self.app
        full, routes, _ = app.diagnostic_guide.cards
        app._set_quick(text="一键自查", state="normal")
        self.assertEqual(full.action, "完整自查")
        self.assertFalse(routes._disabled)
        full._state(down=True)
        app._set_quick(text="一键连接", state="normal")
        self.assertEqual(full.action, "连接并自查")
        self.assertFalse(full._down)
        self.assertTrue(routes._disabled)
        with patch.object(app.routes_check_btn, "_on_click") as run:
            routes._invoke()
            run.assert_not_called()
            app._set_quick(text="一键自查", state="normal")
            routes._invoke()
            run.assert_called_once_with()
