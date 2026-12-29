"""Headless quality button, timer and profile handoff regressions."""
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest import TestCase, main
from unittest.mock import Mock, patch
import time

import test_profile_switch_boundary as boundary
from resident_priority import ClassicScope, endpoint
from ui_kit import PillButton


ALL = ["google", "codex", "other"]


class QualityRequestHandoff(TestCase):
    def setUp(self):
        # Share the isolated controller and worker queue without inheriting
        # the rest of the profile suite or creating any Tk objects.
        self.ui = boundary.ProfileSwitchBoundary()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.app = self.ui.app
        self.ui.quality_routes(())
        self.app.s = replace(self.app.s, quality_panel_expanded=True)
        self.app._settings_key = ""
        self.app._recovery_focus = "quality"
        self.app._recovery_confirming = False
        self.app.home.surface.slot = "google"
        self.app.observation = NS(slot="google")

    def click(self, *, footer=False):
        app = self.app
        app.active_page = 0
        if footer:
            self.assertEqual(app._recovery_target().scope, "quality")
        button = NS(_disabled=False, _refresh=Mock(), _command=app.recover if footer else app.launch_quality_evaluation,
                    winfo_rootx=lambda: 0, winfo_rooty=lambda: 0, winfo_width=lambda: 100, winfo_height=lambda: 30)
        button._press_depth = lambda: PillButton._press_depth(button)
        event = NS(num=1, x_root=10, y_root=10)
        PillButton._on_press(button, event)
        PillButton._on_click(button, event)

    def quota(self, identity):
        self.app.active_page = 5
        self.ui.read_profile(identity)

    def sync(self, identity, *, interrupted=False):
        ui = self.ui
        origin = ui.origin._replace(profile=identity)
        ui.read_origin.return_value = origin
        ui.scope.return_value = ClassicScope(identity, endpoint(self.app.s))
        if interrupted:
            ui.read_origin.side_effect = [origin, None]
        try:
            self.app.launch("sync")
            ui.complete()
        finally:
            ui.read_origin.side_effect = None

    def run_sync_and_retry(self, identity):
        # Leave node sync, runtime reads and scan retries to the actual timer.
        app = self.app
        app._last_clock_second, app._last_clock_state = 0, None
        app._refresh_countdown = Mock()
        self.ui.read_origin.return_value = self.ui.origin._replace(profile=identity)
        self.ui.scope.return_value = ClassicScope(identity, endpoint(app.s))
        start = time.monotonic()
        with patch("main.time.monotonic") as clock, patch("main.check_groups", return_value={}):
            for seconds in (1, 4, 8, 13, 16, 20):
                clock.return_value = start + seconds
                app._schedule_background()
                for _ in range(len(self.ui.jobs)):
                    self.ui.complete()
                if seconds < 15:
                    self.assertFalse(self.ui.recorded_routes(), "尚未到提示的续测时间")
        self.assertFalse(app.busy or app.quality_pending)

    def test_multiple_clicks_in_one_manual_scan_do_not_create_a_second_sample(self):
        self.click()
        self.click()
        self.click(footer=True)
        self.ui.complete()
        self.ui.quality_tick(time.monotonic() + 5)
        self.assertEqual(self.ui.api.group_delay.call_count, 1)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)
        self.assertFalse(self.app.quality_pending)

    def test_footer_during_automatic_scan_queues_one_manual_scan(self):
        self.ui.quality_routes(("google",))
        self.app.launch_quality_evaluation(automatic=True)
        self.click(footer=True)
        self.click(footer=True)
        self.ui.complete()
        self.assertEqual(self.ui.recorded_routes(), ["google"])
        self.ui.quality_tick(time.monotonic() + 5)
        self.assertCountEqual(self.ui.recorded_routes(), ["google", *ALL])

    def test_manual_scan_retries_on_new_members_of_the_same_profile(self):
        self.click()
        self.ui.replace_controller_member()
        self.ui.complete()
        self.assertFalse(self.ui.recorded_routes())
        self.assertTrue(self.app.quality_pending)
        self.run_sync_and_retry(41)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)
        self.assertEqual({c.args[2] for c in self.app.quality_store.record.call_args_list}, {boundary.TARGET})

    def test_background_scan_does_not_turn_manual_after_a_runtime_id_change(self):
        self.ui.quality_routes(("google",))
        self.app.launch_quality_evaluation(automatic=True)
        self.ui.rows[boundary.NODE]["id"] = "new"
        self.ui.complete()
        self.sync(41)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertEqual(self.ui.recorded_routes(), ["google"])

    def test_click_during_background_scan_survives_runtime_id_change(self):
        self.ui.quality_routes(("google",))
        self.app.launch_quality_evaluation(automatic=True)
        self.click()
        self.ui.rows[boundary.NODE]["id"] = "new"
        self.ui.complete()
        self.sync(41)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)

    def test_temporary_unreadable_origin_keeps_click_for_same_pending_profile(self):
        self.quota(42)
        self.click()
        self.sync(42, interrupted=True)
        self.assertFalse(self.ui.recorded_routes())
        self.sync(42)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)

    def test_another_confirmed_profile_drops_the_pending_click(self):
        self.quota(42)
        self.click()
        self.sync(42, interrupted=True)
        self.sync(43)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertFalse(self.ui.recorded_routes())
        self.assertFalse(self.app.quality_pending)

    def test_runtime_read_failure_while_waiting_does_not_drop_the_new_click(self):
        self.quota(42)
        self.click()
        self.ui.api.configs.side_effect = OSError("temporarily offline")
        self.app.refresh_runtime()
        self.ui.complete()
        self.ui.api.configs.side_effect = None
        self.app.refresh_runtime()
        self.ui.complete()
        self.sync(42)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)

    def test_changed_members_followed_by_different_profile_cannot_inherit_manual_scope(self):
        self.click()
        self.ui.replace_controller_member()
        self.ui.complete()
        self.run_sync_and_retry(42)
        self.assertFalse(self.ui.recorded_routes())

    def test_new_click_after_old_worker_cancelled_is_not_coalesced_with_it(self):
        self.click()
        late = self.ui.hold_replies()
        self.app.invalidate()
        self.click()
        for reply in late:
            self.app._handle_event(reply)
        self.assertFalse(self.ui.recorded_routes())
        self.ui.quality_tick(self.app.quality_next_due + 1)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)

    def test_cancelled_worker_does_not_swallow_a_click_on_the_new_profile(self):
        self.click()
        late = self.ui.hold_replies()
        self.quota(42)
        self.click()
        for reply in late:
            self.app._handle_event(reply)
        self.assertFalse(self.ui.recorded_routes())
        self.ui.replace_controller_member()
        self.sync(42)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertCountEqual(self.ui.recorded_routes(), ALL)
        self.assertEqual({c.args[2] for c in self.app.quality_store.record.call_args_list}, {boundary.TARGET})

    def test_old_snapshot_change_cannot_requeue_manual_scan_after_profile_switch(self):
        self.click()
        self.ui.replace_controller_member()
        late = self.ui.hold_replies()
        self.quota(42)
        for reply in late:
            self.app._handle_event(reply)
        self.sync(42)
        self.ui.quality_tick(time.monotonic() + 16)
        self.assertFalse(self.ui.recorded_routes())


if __name__ == "__main__":
    main()
