"""No Tk root or sockets. Only the disposable fixture store and in-memory controller."""
from contextlib import closing
from dataclasses import replace
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
import yaml

import classic_multisub as multi
import test_classic_multisub as fixtures
from all_nodes import profile_lines
from subscription_summary import Profile, Subscription, Subscriptions, read_subscriptions, catalog_others
from subscription_strip import profile_tiles


MAIN, EXTRA, AMAZON = fixtures.MAIN, fixtures.EXTRA, fixtures.AMAZON
FIRST, SECOND = "一毛机场", "AMAZON"


class ProviderRecovery(fixtures.ClassicStoreFixture):
    def setUp(self):
        super().setUp()
        self.guard = multi.HydrationGuard()
        self.clock = self.enterContext(patch.object(multi.time, "monotonic", return_value=0))

    def sync(self, now, **kwargs):
        self.clock.return_value = now
        return self.guard.check(self.settings, root=self.root, controller=lambda _: self.api, **kwargs)

    def visible(self):
        data = {n["name"]: n for n in self.config["proxies"]}
        for source, row in self.live.items():
            data.update({n["name"]: dict(n, **{"provider-name": source}) for n in row["proxies"]})
        return data

    def test_loss_after_success_same_profile_and_config_reloads_only_empty_file(self):
        self.rewritten((EXTRA, AMAZON))
        before = self.snapshot()
        self.assertEqual(len(self.visible()), 53)
        self.sync(0, snapshot=self.visible())
        self.assertEqual(len(self.visible()), 85)
        self.assertIsNone(self.sync(5, snapshot=self.visible()))
        self.assertEqual(self.api.provider_rows.call_count, 2)
        self.live[FIRST]["proxies"] = []
        self.assertEqual(len(self.visible()), 63)
        self.assertEqual(self.sync(10, snapshot=self.visible()).hydrated, {FIRST: 22})
        self.assertEqual(len(self.visible()), 85)
        self.live[SECOND]["proxies"] = []
        self.assertEqual(self.sync(15, snapshot=self.visible()).hydrated, {SECOND: 10})
        self.assertEqual(self.api.request.call_count, 4)
        self.assertEqual(self.snapshot(), before)

    def test_periodic_check_catches_loss_when_group_visibility_never_changes(self):
        self.rewritten()
        self.sync(0)
        self.sync(5, snapshot={})  # Filtered group: the File itself still contains 22.
        reads = self.api.provider_rows.call_count
        for now in (10, 15, 30, 55):
            self.sync(now, snapshot={})
        self.assertEqual(self.api.provider_rows.call_count, reads)
        self.assertEqual(self.api.request.call_count, 1)
        self.live[FIRST]["proxies"] = []
        self.assertEqual(self.sync(65, snapshot={}).hydrated, {FIRST: 22})

    def test_unmanaged_plain_profile_never_reads_controller_even_on_refresh(self):
        self.settings = fixtures.setup.Settings(api="http://127.0.0.1:9090", secret="fixture")
        self.api = Mock()
        (self.root / "config.yaml").write_text("mode: rule", encoding="utf-8")
        for now in (0, 5, 60, 600, 900):
            self.sync(now, snapshot={}, force=now == 600, reconnected=now == 900)
        self.assertFalse(self.guard.managed)
        self.assertIsNone(self.guard.status)
        self.assertEqual(self.api.mock_calls, [])

    def test_empty_puts_stop_writing_but_external_recovery_rearms(self):
        self.rewritten()
        self.api.request.side_effect = None
        for now in (0, 1, 2, 6, 7, 60, 600):
            self.sync(now, reconnected=True)
        self.assertEqual(self.api.request.call_count, 2)
        self.assertEqual(self.guard.status.sources[0].count, 0)
        self.assertIn("补载附加来源", self.guard.status.reason)
        self.live[FIRST]["proxies"] = fixtures.nodes(1)
        self.sync(660)
        self.assertEqual(self.guard.status.sources[0].count, 1)
        self.api.request.side_effect = self.reload
        self.live[FIRST]["proxies"] = []
        self.assertEqual(self.sync(720).hydrated, {FIRST: 22})

    def test_transient_failures_back_off_and_recover_without_manual_refresh(self):
        self.rewritten()
        self.api.request.side_effect = requests.Timeout("secret-fixture")
        for now in (0, 1, 5, 6, 30, 34):
            self.sync(now)
        self.assertEqual(self.api.request.call_count, 2)
        self.assertNotIn("secret-fixture", repr(self.guard.status))
        self.api.request.side_effect = self.reload
        self.assertEqual(self.sync(35).hydrated, {FIRST: 22})
        self.live[FIRST]["proxies"] = []
        self.assertEqual(self.sync(36, reconnected=True).hydrated, {FIRST: 22})

    def test_never_loaded_file_retries_after_slow_start_without_rewriting_snapshot(self):
        self.rewritten()
        before = self.snapshot()
        self.live[FIRST]["updatedAt"] = "0001-01-01T00:00:00Z"
        self.api.request.side_effect = None
        for now in (0, 5, 10, 34):
            self.sync(now)
        self.assertEqual(self.api.request.call_count, 2)
        self.assertIn("自动重试", self.guard.status.reason)
        self.api.request.side_effect = self.reload
        self.assertEqual(self.sync(35).hydrated, {FIRST: 22})
        self.assertEqual(self.snapshot(), before)

    def test_new_zero_timestamp_releases_read_only_but_real_update_does_not(self):
        self.rewritten()
        self.live[FIRST]["updatedAt"] = "2026-12-27T13:04:55Z"
        self.api.request.side_effect = None
        for now in (0, 5, 65):
            self.sync(now)
        self.assertEqual(self.api.request.call_count, 2)
        self.live[FIRST]["updatedAt"] = "0001-01-01T00:00:00.000+00:00"
        self.api.request.side_effect = self.reload
        self.assertEqual(self.sync(125).hydrated, {FIRST: 22})

    def test_retry_before_first_summary_hides_counts_and_rejects_conflicting_identity(self):
        self.rewritten()
        self.sync(0)
        app = SimpleNamespace(s=self.settings, _hydration=self.guard, data=self.visible(), launch=Mock())
        self.assertIn("待核实", multi.hydration_hint(app))
        self.assertNotIn("22", multi.hydration_hint(app))
        multi.retry_hydration(app)
        app.launch.assert_called_once_with("refresh")
        app._subscription_identity = AMAZON
        self.assertIsNone(multi.hydration_status(app))
        multi.retry_hydration(app)
        app.launch.assert_called_once()

    def test_summary_shows_only_verified_mounted_file_without_borrowing_usage(self):
        self.rewritten((AMAZON,))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO profiles(id,type,label,extend_type) VALUES(7,'file','未挂载','standard')")
            db.execute("UPDATE profiles SET subscription_info=? WHERE id=?",
                       ('{"upload":1,"download":2,"total":3}', AMAZON))
        settings = replace(self.settings, secret=fixtures.setup.read_preferences(self.root)[2]["secret"])
        before = self.snapshot()
        result = read_subscriptions(settings, self.root)
        self.assertEqual([p.identity for p in result.others], [EXTRA, AMAZON])
        self.assertTrue(result.others[-1].local)
        self.assertEqual(result.others[-1].usage, Subscription())
        self.assertEqual(read_subscriptions(settings, self.root, all_profiles=False).others, ())
        self.assertEqual(self.snapshot(), before)
        script = self.root / "scripts" / f"{fixtures.setup.check_current_profile(self.root)[2]}.js"
        script.write_text(self.source() + "// externally edited", encoding="utf-8")
        result = read_subscriptions(settings, self.root)
        self.assertEqual([p.identity for p in result.others], [EXTRA])
        self.assertEqual(result.current.identity, MAIN)

    def test_saved_local_profile_is_visible_without_activation_or_quota(self):
        settings = fixtures.setup.Settings(api="http://"+fixtures.setup.CONTROLLER,secret="")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET subscription_info=? WHERE id=?",
                       ('{"upload":99,"download":2,"total":200,"expire":2000000000}', AMAZON))
        before = self.snapshot()
        summary = read_subscriptions(settings, self.root)
        self.assertEqual([p.identity for p in summary.others], [EXTRA])
        self.assertEqual([p.identity for p in catalog_others(summary)], [EXTRA, AMAZON])
        self.assertEqual(catalog_others(summary)[1].usage, Subscription())
        self.assertEqual(catalog_others(read_subscriptions(settings,self.root,all_profiles=False)), ())
        tile=profile_tiles(summary)[2]
        self.assertEqual((tile.label, tile.checked, tile.badge), ('#4001 AMAZON', False, ''))
        self.assertIn('无订阅日期', tile.note)
        self.assertIn('其他配置 · #4001 AMAZON', profile_lines(summary))
        self.assertEqual(self.snapshot(), before)

    def test_manual_refresh_respects_shared_retry_after(self):
        self.rewritten()
        self.api.request.side_effect = multi.ControllerHTTPError(429, 45)
        with patch("monitor._provider_wait", {}):
            self.sync(0)
            self.api.request.side_effect = self.reload
            self.sync(10, force=True)
            self.sync(44)
            self.assertEqual(self.api.provider_rows.call_count, 1)
            self.assertEqual(self.api.request.call_count, 1)
            self.assertEqual(self.sync(45).hydrated, {FIRST: 22})

    def test_provider_read_failure_discards_previous_counts_and_recovers(self):
        self.rewritten()
        self.sync(0)
        self.api.provider_rows.side_effect = requests.Timeout("secret-fixture")
        self.sync(60)
        self.assertEqual(self.guard.status.sources, ())
        self.assertNotIn("22", self.guard.status.short_hint())
        self.assertNotIn("secret-fixture", self.guard.status.short_hint())
        self.api.provider_rows.side_effect = None
        self.sync(65)
        self.assertEqual(self.guard.status.sources[0].count, 22)
        self.api.request.assert_called_once()

    def test_only_path_conflict_does_not_schedule_automatic_retry(self):
        self.rewritten()
        self.caches[FIRST].write_bytes(b"foreign")
        self.sync(0)
        self.assertIsNone(self.guard.retry_at)
        self.sync(600)
        self.api.provider_rows.assert_called_once()
        self.api.request.assert_not_called()
        self.assertEqual(self.caches[FIRST].read_bytes(), b"foreign")

    def test_invalid_nonempty_rows_cannot_trigger_put_or_be_counted(self):
        self.rewritten()
        for row in ({"name": "占位", "type": "Compatible"}, {"name": "bad"},
                    {"name": "x", "type": "ss", "provider-name": "other"},
                    {"name": "x", "type": "ss", "all": []}):
            self.live[FIRST]["proxies"] = [row]
            self.sync(0, force=True)
            self.assertIsNone(self.guard.status.sources[0].count)
            self.assertFalse(self.guard.loaded)
            self.assertIn("待核实", self.guard.status.short_hint())
        self.api.request.assert_not_called()

    def test_foreign_cache_blocked_per_source_until_explicit_refresh(self):
        self.rewritten((EXTRA, AMAZON))
        cache = self.caches[FIRST]
        cache.write_bytes(b"not ours")
        with patch.object(multi, "_reload_file", wraps=multi._reload_file) as reload_file:
            self.assertEqual(self.sync(0).hydrated, {SECOND: 10})
            self.assertEqual(cache.read_bytes(), b"not ours")
            self.assertIn("未覆盖", self.guard.status.reason)
            self.live[SECOND]["proxies"] = []
            self.assertEqual(self.sync(60).hydrated, {SECOND: 10})
            self.sync(120, reconnected=True)
            self.assertEqual([c.args[2] for c in reload_file.call_args_list], [FIRST, SECOND, SECOND])
            self.assertEqual(cache.read_bytes(), b"not ours")
            cache.unlink()
            self.assertEqual(self.sync(121, force=True).hydrated, {FIRST: 22})

    def test_actual_count_and_mounted_snapshot_are_independent_of_profile_and_draft(self):
        self.rewritten((EXTRA, AMAZON))
        self.profile(EXTRA).write_text(yaml.safe_dump({"proxies": fixtures.nodes(2)}), encoding="utf-8")
        self.live[FIRST]["proxies"] = fixtures.nodes(7)
        self.api.request.side_effect = None
        self.sync(0)
        status = self.guard.status
        self.assertEqual([(s.profile_id, s.count, s.expected) for s in status.sources],
                         [(EXTRA, 7, 22), (AMAZON, 0, 10)])
        self.assertIn("已载入 7", status.short_hint())
        self.assertIn("已载入 7 / 32 个节点", status.short_hint())
        self.assertTrue(status.needs_check)
        self.assertIn("1 份为空", status.short_hint())
        self.api.request.assert_called_once_with("PUT", "/providers/proxies/AMAZON", timeout=6)
        summary = Subscriptions(Profile(MAIN, "主配置", Subscription()),
                                tuple(Profile(i, "同名", Subscription()) for i in (AMAZON, EXTRA)))
        rows = profile_tiles(summary, (EXTRA, AMAZON), status)
        self.assertEqual([t.badge for t in rows], ["主配置", "为空", "部分载入"])
        self.assertIn('7 / 22', rows[2].hint)
        self.assertIn('0 / 10', rows[1].hint)
        self.assertEqual(profile_lines(summary, status=status)[1:], ("已挂载 · #4001 同名", "已挂载 · #4000 同名"))
        app = SimpleNamespace(data=self.visible(), s=self.settings, _home_subscription=summary,
                              _hydration=self.guard, launch=Mock(), apply_classic_multisub=Mock())
        self.assertEqual(multi.hydration_hint(app), status.short_hint())
        multi.retry_hydration(app)
        app.launch.assert_called_once_with("refresh")
        app.apply_classic_multisub.assert_not_called()
        self.api.request.side_effect = self.reload
        self.sync(1, force=True)
        self.assertIn("数量有差异", multi.hydration_hint(app))
        self.assertEqual(self.guard.status.sources[0].count, 7)

    def test_stale_or_unrelated_connection_cannot_reuse_count_or_retry(self):
        self.rewritten()
        self.sync(0)
        app = SimpleNamespace(s=self.settings, _hydration=self.guard, data=self.visible(),
                              _subscription_identity=MAIN, launch=Mock())
        self.assertIn("22", multi.hydration_hint(app))
        for changes in (dict(connection_stale=True), dict(independent=True), dict(data={}),
                        dict(_subscription_identity=AMAZON), dict(override_cancel=object()),
                        dict(s=replace(self.settings, secret="other")),
                        dict(s=replace(self.settings, api="https://example.invalid:443"))):
            other = SimpleNamespace(**(vars(app) | changes))
            self.assertEqual(multi.hydration_hint(other), "")
            multi.retry_hydration(other)
        app.launch.assert_not_called()
        self.api.reset_mock()
        self.settings = replace(self.settings, api="https://example.invalid:443")
        self.sync(1, force=True)
        self.assertIsNone(self.guard.status)
        self.assertEqual(self.api.mock_calls, [])

    def test_switching_active_profile_clears_prior_status(self):
        self.rewritten()
        self.sync(0)
        prefs, config, _ = fixtures.setup.read_preferences(self.root)
        config["currentProfileId"] = AMAZON
        self.prefs.write_text(fixtures.setup.encode_preferences(prefs, config), encoding="utf-8")
        self.api.reset_mock()
        self.sync(1)
        self.assertIsNone(self.guard.status)
        self.assertEqual(self.api.mock_calls, [])
