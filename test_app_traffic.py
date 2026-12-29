"""Offline application path and navigation tests. No normal app launch or real profile."""
import json
import queue
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from itertools import product
from unittest.mock import Mock, patch

import app_connections as links
import app_routes as routes
import app_routes_ui as editor
import app_rules
import app_traffic as traffic
import main
import monitor
import test_app_routes as fixture
import test_regressions as reg
import traffic_watch as watch
from diagnostics import DiagnosticReport, Finding

EXE = "Browser.exe"
BINDINGS = monitor.DEFAULT_ROUTE_BINDINGS
START = 1_798_000_000


def state_for(channel="muse", first=False, installed=True):
    registry = app_rules.Registry.new(1).change(EXE, channel, first)
    expected = routes.expected_rules(main.override_script_text(monitor.Settings()), registry) if installed else ()
    return routes.AppState((1, "script", 2, 26), (1, 2, 3), "fixture", "script", "strict",
                           registry if installed else None, expected)


def model_entry(state, channel="muse", first=False, name=EXE, node="日本 A", created=START + .2, **fields):
    item = fixture.LiveRouteTest.connection(name)
    payload = next((key for key, pref, slot in state.saved.groups() if slot == channel and pref == first),
                   "") if state.installed else ""
    item.update(rule="RuleSet" if payload else "Match", rulePayload=payload,
                start=datetime.fromtimestamp(created, timezone.utc).isoformat(),
                chains=[node, BINDINGS[channel]] if channel != "direct" else ["DIRECT"])
    item.update(fields)
    return item


def observe(entries, state, offer=None, name=EXE):
    return traffic.summarize(entries, state, name, BINDINGS, offer, started=START, now=START + 1)


class TrafficPathsTest(unittest.TestCase):
    def test_all_channels_both_priorities_verified_by_rule_and_chain(self):
        for slot, first in product(app_rules.CHANNELS, (True, False)):
            with self.subTest(slot=slot, first=first):
                state = state_for(slot, first)
                entry = model_entry(state, slot, first)
                result = observe([entry], state)
                self.assertEqual((result.total, result.fresh, result.count("match")), (1, 1, 1))
                text = traffic.describe(result, {"日本 A": {"type": "VMess"}}, secret="test")
                self.assertIn(traffic.SLOTS[slot], text)
                self.assertEqual("日本 A" in text, slot != "direct")
                for edit in ({"rulePayload": "FMApp-foreign"}, {"rule": "Match"}, {"rulePayload": None},
                             {"chains": ["出口", BINDINGS["other"] if slot != "other" else BINDINGS["muse"]]},
                             {"chains": []}, {"chains": None}, {"chains": [entry["chains"][-1]] * 2}):
                    self.assertEqual(observe([{**entry, **edit}], state).count("match"), 0)

    def test_shared_rule_set_counts_only_the_selected_application(self):
        for first in (True, False):
            state = state_for("muse", first)
            saved = state.saved.change("Reader.exe", "muse", first)
            state = replace(state, saved=saved,
                            expected=routes.expected_rules(main.override_script_text(monitor.Settings()), saved))
            self.assertEqual(len(list(saved.groups())), len(app_rules.CHANNELS) * 2)
            web = model_entry(state, first=first)
            other = model_entry(state, first=first, name="Reader.exe", node="美国 B")
            self.assertEqual(web["rulePayload"], other["rulePayload"])
            for name, entry in ((EXE, web), ("reader.EXE", other)):
                report = observe([web, other], state, name=name)
                self.assertEqual(report.count("match"), 1)
                self.assertEqual(report.flows, observe([entry], state, name=name).flows)
            shadow = ("ruleset", web["rulePayload"], "unexpected")
            self.assertFalse(observe([web], replace(state, expected=(shadow, *state.expected))).count("match"))
            self.assertEqual(observe([web], replace(state, expected=(*state.expected, shadow))).count("match"), 1)

    def test_no_secret_never_discloses_a_local_node_label(self):
        state = state_for()
        result = observe([model_entry(state)], state)
        for secret in (None, "", "日本"):
            self.assertNotIn("日本 A", traffic.describe(result, {"日本 A": {"type": "VMess"}}, secret))

    def test_normal_vs_application_first_and_direct_exceptions(self):
        for first in (False, True):
            state = state_for(first=first)
            for slot, kind, value in (("codex", "DomainSuffix", "chatgpt.com"),
                                      ("google", "GeoSite", "google"), ("claude", "DomainSuffix", "anthropic.com")):
                entry = model_entry(state, slot, rule=kind, rulePayload=value)
                self.assertEqual(observe([entry], state).count("other" if first else "priority"), 1)
            for kind, value in (("IP-CIDR", "127.0.0.0/8"), ("IPCIDR6", "::1/128"),
                                ("Domain", "localhost"), ("DomainSuffix", "deepseek.com")):
                entry = model_entry(state, "direct", rule=kind, rulePayload=value)
                self.assertEqual(observe([entry], state).count("priority"), 1)

    def test_follow_original_or_not_installed_never_confirms_an_assignment(self):
        for installed in (False, True):
            state = state_for(None, installed=installed)
            e = model_entry(state, "other", rule="Match", rulePayload="")
            result = observe([e], state)
            self.assertEqual((result.count("match"), result.count("follow")), (0, 1))
            self.assertIsNone(result.retained)

    def test_direct_leaf_nested_lanes_and_mismatch(self):
        state = state_for()
        item = model_entry(state)
        result = observe([{**item, "chains": ["DIRECT", BINDINGS["muse"]]}], state)
        self.assertIn("实际直连", traffic.describe(result, {}))
        path = ["美国 A", BINDINGS["other"], BINDINGS["muse"]]
        self.assertEqual(observe([{**item, "chains": path}], state).count("nested"), 1)
        entry = model_entry(state, "google", rulePayload=item["rulePayload"])
        self.assertEqual(observe([entry], state).count("other"), 1)
        self.assertIn("与设置不同", traffic.describe(observe([entry], state), {}))

    def test_inbound_protocols_ports_and_malformed_metadata(self):
        state = state_for()
        for kind, inbound, port in (("Tun", "DEFAULT-TUN", "0"), ("HTTP", "DEFAULT-HTTP", "7890"),
                                    ("HTTPS", "DEFAULT-MIXED", 7890), ("Socks5", "DEFAULT-SOCKS", "9898")):
            entry = model_entry(state)
            entry["metadata"].update(type=kind, inboundName=inbound, inboundPort=port)
            self.assertEqual(observe([entry], state).count("match"), 1)
        for port, listener in ((17890, "antigravity"), (17891, "codex"), (17892, "claude"), (17893, "muse")):
            entry = model_entry(state)
            entry["metadata"].update(inboundName=listener, inboundPort=str(port))
            self.assertEqual(observe([entry], state).count("dedicated"), 1)
        for patch_data in ({"inboundName": "proxy"}, {"inboundPort": None}, {"type": "Fake"},
                           {"processPath": "C:/private.exe"}, {"network": ["tcp"]}, {"inboundPort": 17890},
                           {"inboundPort": True}, {"inboundPort": "-1"}, {"inboundPort": 70000},
                           {"inboundPort": "A" * 1024}):
            entry = model_entry(state)
            entry["metadata"].update(patch_data)
            self.assertEqual(observe([entry], state).count("unknown"), 1)
            self.assertFalse(links.eligible([entry], state, EXE, False))

    def test_no_names_no_sample_incomplete_and_duplicate_identity(self):
        state = state_for()
        entries = [model_entry(state, name=n) for n in ("another.exe", "", "Browser Helper.exe", "XBrowser.exe")]
        self.assertEqual(observe(entries, state).total, 0)
        self.assertIn("暂未看到", traffic.describe(observe([], state), {}))
        self.assertIn("不完整", traffic.describe(observe([{}, 4], state), {}))
        e = model_entry(state)
        for broken in (None, [e] * 2, [{}] * 4097):
            with self.assertRaises(app_rules.AppRuleError):
                observe(broken, state)

    def test_untrusted_node_labels_are_not_shown_raw_or_queued(self):
        state = state_for()
        for hidden in ("bad.example", "https://login:password@example.org", "C:\\Sensitive\\name",
                       "2001:db8::1", "127.0.0.1", "bad\nname", "X" * 28, "fake-secret",
                       "unlisted", "selector", "🇨🇳\u202eunsafe"):
            e = model_entry(state, node=hidden)
            e["metadata"].update(host="private.local", sourceIP="10.1.2.3", processPath="C:/PRIVATE/" + EXE)
            result = observe([e], state)
            proxies = {} if hidden == "unlisted" else {hidden: {"type": "Selector" if hidden == "selector" else "VMess"}}
            view = traffic.describe(result, proxies, secret="fake-secret") + repr(result)
            for needle in (hidden, "private.local", "PRIVATE", "10.1.2.3", e["id"], e["rulePayload"], EXE):
                self.assertNotIn(needle, view)

    def test_new_requires_observable_start_inside_window(self):
        state = state_for()
        result = observe([model_entry(state, created=stamp) for stamp in (START - 30, START, START + .1, START + 4)]
                         + [model_entry(state, start=s) for s in ([], "bad", "2026-12-14T12:45:00")], state)
        self.assertEqual((result.total, result.fresh), (7, 1))

    def test_same_name_different_installations_dont_offer_disconnect(self):
        state = state_for()
        items = [model_entry(state, name=EXE), model_entry(state, name=EXE.upper())]
        items[1]["metadata"]["processPath"] = "D:/Other/" + EXE
        self.assertTrue(observe(items, state).multiple_paths)
        self.assertFalse(links.eligible(items, state, EXE, False))
        candidate = state.edit(EXE, "google")
        self.assertIsNone(links.capture(Mock(connection_snapshot=lambda: items), state, candidate, (EXE, False)))

    def test_old_requires_exact_identity_and_scope_not_simply_a_different_channel(self):
        old = state_for("codex")
        old_entry = model_entry(old, "codex", created=START-1)
        new = replace(old, saved=old.edit(EXE, "muse"))
        api = Mock(connection_snapshot=lambda: [old_entry])
        offer = links.capture(api, old, new.saved, (EXE, False))
        self.assertTrue(offer.valid(new))
        result = observe([old_entry, model_entry(new)], new, offer)
        self.assertEqual((result.count("match"), result.count("old"), result.retained), (1, 1, (0,)))
        self.assertFalse(offer.valid(replace(new, stamp=(4, 5, 6))))
        self.assertFalse(offer.valid(replace(new, script="reinstalled")))
        self.assertFalse(offer.valid(replace(new, controller="server2")))
        for edit in ({"chains": ["different", BINDINGS["codex"]]},
                     {"metadata": {**old_entry["metadata"], "inboundPort": 8888}},
                     {"metadata": {**old_entry["metadata"], "host": "different.invalid"}}):
            result = observe([{**old_entry, **edit}], new, offer)
            self.assertEqual((result.count("old"), result.retained), (0, ()))
        self.assertIsNone(observe([old_entry], new, replace(offer, captured=0)).retained)

    def test_empty_controller_null_is_not_a_failed_read(self):
        api = monitor.Controller(monitor.Settings(api="http://127.0.0.1:9090"))
        empty = {"downloadTotal": 0, "uploadTotal": 0, "memory": 123, "connections": None}
        for payload, expected in ((empty, []), ({"connections": []}, []), ({}, None),
                                  ({"connections": None}, None), ({"wrong": 1}, None),
                                  ({**empty, "memory": True}, None), ({**empty, "connections": [{}]*4097}, None)):
            with patch.object(api, "request") as read:
                read.return_value.__enter__.return_value.iter_content.return_value = [json.dumps(payload).encode()]
                self.assertEqual(api.connection_snapshot(), expected)
                read.assert_called_once_with("GET", "/connections", timeout=1.5, stream=True)


class LocalReadTest(unittest.TestCase):
    setUp = fixture.LiveRouteTest.setUp
    install = fixture.LiveRouteTest.install
    configure = fixture.LiveRouteTest.configure

    def test_preflight_cancellation_profile_drift_and_mode_loss(self):
        self.install()
        api, state = self.api, self.state
        api.connection_snapshot = Mock(return_value=[])
        for invalid in (replace(state, controller="other"), replace(state, stamp=()), replace(state, profile=(2,))):
            with self.assertRaises(app_rules.AppRuleError):
                routes.read_app_connections(self.root, api, invalid, lambda: False)
        with self.assertRaises(app_rules.AppRuleError):
            routes.read_app_connections(self.root, api, state, lambda: True)
        api.connection_snapshot.assert_not_called()
        self.assertEqual(routes.read_app_connections(self.root, api, state, lambda: False), [])
        self.assertEqual(api.refreshes, [])
        api.runtime["mode"] = "global"
        with self.assertRaises(app_rules.AppRuleError):
            routes.read_app_connections(self.root, api, state, lambda: False)
        api.runtime["mode"] = "rule"
        api.connection_snapshot.side_effect = lambda: self.configure(2) or []
        with self.assertRaises(app_rules.AppRuleError):
            routes.read_app_connections(self.root, api, state, lambda: False)

    def test_no_opt_in_can_read_when_identification_is_already_available(self):
        state = routes.read_state(self.root)
        api = Mock(s=self.s, connection_snapshot=Mock(return_value=[]))
        api.configs.return_value = {"mode": "rule", "find-process-mode": "always"}
        self.assertEqual(routes.read_app_connections(self.root, api, state, lambda: False), [])
        api.configs.return_value["find-process-mode"] = "off"
        with self.assertRaisesRegex(app_rules.AppRuleError, "进程识别"):
            routes.read_app_connections(self.root, api, state, lambda: False)
        api.connection_snapshot.assert_called_once()
        self.assertEqual(state, routes.read_state(self.root))
        api.patch_configs.assert_not_called()

    def test_cancel_during_sample_and_untrusted_controller_errors(self):
        self.install()
        token = threading.Event()
        events = queue.Queue()
        lock = threading.Lock()
        args = events, token, lock, self.s, self.state, EXE, None, time.time(), time.monotonic() + 30
        with patch.object(watch, "Controller", return_value=self.api):
            self.api.connection_snapshot = lambda: token.set() or []
            watch.sample_loop(*args)
            self.assertTrue(events.empty())
            self.assertFalse(lock.locked())
            token.clear()
            self.api.connection_snapshot = Mock(side_effect=ValueError("sensitive.invalid password"))
            watch.sample_loop(*args)
            message = events.get_nowait()
            self.assertEqual(message[:3], ("app_traffic", token, None))
            self.assertNotIn("sensitive", message[3])
            self.assertFalse(lock.locked())
            self.assertEqual(self.api.refreshes, [])

    def test_busy_sample_retires_without_accessing_the_controller(self):
        lock, token, events = Mock(), threading.Event(), queue.Queue()
        lock.acquire.return_value = False
        with patch.object(watch, "Controller") as create:
            watch.sample_loop(events, token, lock, self.s, state_for(), EXE, None, time.time(), time.monotonic() + 30)
            self.assertIn("尚未结束", events.get_nowait()[-1])
            lock.acquire.assert_called_once_with(timeout=1)
            lock.release.assert_not_called()
            create.assert_not_called()

    def test_all_64_old_connections_are_gone_only_read_once(self):
        self.install()
        items = [model_entry(self.state) for _ in range(links.MAX_CLOSE)]
        self.api.connection_snapshot = lambda: items
        after = routes.apply_live(self.root, self.api, self.state, self.saved.change(EXE, "other"))
        self.assertEqual(len(after.previous.identities), links.MAX_CLOSE)
        self.api.close_application_connection = Mock()
        self.api.connection_snapshot = Mock(return_value=[model_entry(after.state, channel="other")])
        result = routes.disconnect_previous(self.root, self.api, after.state, after.previous)
        self.assertIn("未发送", result)
        self.api.close_application_connection.assert_not_called()
        self.api.connection_snapshot.assert_called_once_with()

    def test_no_delete_after_offer_timeout_during_match(self):
        self.install()
        item = model_entry(self.state)
        self.api.connection_snapshot = lambda: [item]
        after = routes.apply_live(self.root, self.api, self.state, self.saved.change(EXE, "other"))
        self.api.close_application_connection = Mock()
        original = links.matching
        fake_now = time.monotonic()
        def late(*args):
            nonlocal fake_now
            current = original(*args)
            fake_now += links.MAX_AGE + 2
            return current
        with patch.object(routes, "matching", side_effect=late), patch("time.monotonic", side_effect=lambda: fake_now):
            routes.disconnect_previous(self.root, self.api, after.state, after.previous)
        self.api.close_application_connection.assert_not_called()


class AppViewTest(unittest.TestCase):
    setUpClass = classmethod(reg.PanelIntegrationTest.setUpClass.__func__)
    _release_widgets = classmethod(reg.PanelIntegrationTest._release_widgets.__func__)
    drain_events = reg.PanelIntegrationTest.drain_events
    _apps = reg.PanelIntegrationTest._apps

    def setUp(self):
        reg.PanelIntegrationTest.setUp(self)
        self.app.search.set("")
        self.app.values = {}
        self.original = self.file.read_bytes()
        self.app._apply_view_mode_visibility()

    def open(self):
        _, panel, state = self._apps()
        panel.open()
        self.drain_events()
        panel.name.set(EXE)
        panel.pick()
        self.assertTrue(panel.watch.box.winfo_manager())
        self.assertEqual(panel.channel.get(), "Muse / Meta")
        return panel, state

    def start_read(self, panel):
        with patch.object(watch, "threading") as workers:
            workers.Event.side_effect = threading.Event
            panel.watch.toggle()
            workers.Thread.return_value.start.assert_called_once()
        self.assertIsNotNone(panel.watch.token)
        return panel.watch.token

    def test_selection_or_paste_must_not_apply_a_different_app_draft(self):
        panel, state = self.open()
        panel.channel.set("Claude")
        panel.priority.set(editor.FIRST)
        panel.edited_choice()
        self.assertIn("未应用", panel.watch.caption.cget("text"))
        self.assertIn("Muse", panel.watch.caption.cget("text"))
        panel.name_var.set("Demo.exe")
        self.assertEqual((panel.channel.get(), panel.priority.get()), ("选择通道", editor.NORMAL))
        self.assertTrue(panel.action._disabled)
        with patch.object(editor, "apply_live") as write:
            panel.submit()
            write.assert_not_called()
        panel.name.set(EXE)
        self.assertEqual(panel.channel.get(), "Muse / Meta")
        self.assertEqual(panel.state, state)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_correcting_a_typo_recovers_the_same_app_and_its_draft(self):
        panel, _ = self.open()
        panel.channel.set("Claude")
        panel.edited_choice()
        self.assertFalse(panel.action._disabled)
        panel.name_var.set("Browser.ex")
        self.assertTrue(panel.action._disabled)
        self.assertFalse(panel.watch.box.winfo_manager())
        panel.name_var.set(EXE)
        self.assertTrue(panel.watch.box.winfo_manager())
        self.assertFalse(panel.action._disabled)
        self.assertEqual(panel.channel.get(), "Claude")
        self.assertIn("未应用", panel.watch.caption.cget("text"))

    def test_selected_row_follows_input_and_refresh_never_commits_draft(self):
        panel, state = self.open()
        updated = replace(state, saved=state.edit("Reader.exe", "codex", True))
        panel.accept(panel.ticket, self.app.s, updated, "", (), "")
        self.root.update()
        browser, reader = panel.table.get_children()
        self.assertEqual(panel.table.selection(), (browser,))
        panel.name_var.set("reader.EXE")
        self.root.update()
        self.assertEqual(panel.table.selection(), (reader,))
        self.assertEqual(panel.channel.get(), editor.LABELS["codex"])
        panel.channel.set("Claude")
        panel.edited_choice()
        panel.accept(panel.ticket, self.app.s, updated, "", (), "")
        self.root.update()
        self.assertEqual(panel.channel.get(), "Claude")
        self.assertEqual(panel.table.selection(), (panel.table.get_children()[1],))
        panel.name_var.set("Demo.exe")
        self.root.update()
        self.assertFalse(panel.table.selection())
        self.assertTrue(panel.action._disabled)
        panel.table.selection_set(panel.table.get_children()[0])
        self.root.update()
        self.assertEqual(panel.name_var.get(), EXE)
        self.assertEqual(panel.channel.get(), editor.LABELS["muse"])
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_discard_returns_to_saved_rule_or_placeholder_without_changing_readings(self):
        panel, state = self.open()
        with patch.object(editor, "apply_live") as write:
            for name, expected in ((EXE, "Muse / Meta"), ("Demo.exe", "选择通道")):
                panel.name_var.set(name)
                token = self.start_read(panel)
                panel.channel.set("Claude")
                panel.priority.set(editor.FIRST)
                panel.edited_choice()
                self.assertTrue(panel.watch.discard.winfo_manager())
                self.assertIn("未应用", panel.watch.caption.cget("text"))
                panel.watch.discard._command()
                self.assertFalse(panel.watch.discard.winfo_manager())
                self.assertNotIn("未应用", panel.watch.caption.cget("text"))
                self.assertIs(token, panel.watch.token)
                self.assertFalse(token.is_set())
                self.assertEqual((panel.channel.get(), panel.priority.get()), (expected, editor.NORMAL))
                self.assertTrue(panel.action._disabled)
                panel.watch.stop()
            write.assert_not_called()
        self.assertEqual(panel.state, state)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_refresh_displays_external_save_and_preserves_only_non_conflicting_draft(self):
        panel, state = self.open()
        panel.channel.set("Claude")
        panel.edited_choice()
        panel.reload()
        self.drain_events()
        self.assertTrue(panel.edited)
        self.assertEqual(panel.channel.get(), "Claude")
        changed = replace(state, saved=state.edit(EXE, "google", True))
        panel.accept(panel.ticket, self.app.s, changed, "", (), "")
        self.assertFalse(panel.edited)
        self.assertEqual(panel.channel.get(), editor.LABELS["google"])
        self.assertEqual(panel.priority.get(), editor.FIRST)
        self.assertIn("重新载入", panel.summary.cget("text"))
        panel.accept(panel.ticket, self.app.s, state, "", (), "")
        self.assertEqual(panel.channel.get(), "Muse / Meta")

    def test_background_read_failure_unlocks_editor_without_printing_details(self):
        panel, state = self.open()
        with patch.object(editor, "_read", side_effect=AssertionError("sensitive.invalid")):
            panel.reload()
            self.drain_events()
        self.assertFalse(panel.loading or panel.writing)
        self.assertNotIn("sensitive", panel.summary.cget("text"))
        self.assertIn("刷新", panel.summary.cget("text"))
        self.assertFalse(panel.watch.box.winfo_manager())
        panel.reload()
        self.drain_events()
        self.assertEqual(panel.state, state)
        self.assertFalse(panel.issue)

    def test_check_app_button_and_new_mismatch_use_route_check_only(self):
        panel, state = self.open()
        app, view = self.app, panel.watch
        self.assertEqual(app.recovery_button.label.cget("text"), "检查应用分流")
        with patch.object(app, "check_routing") as check, patch.object(app, "launch") as launch:
            app.recovery_button._command()
            check.assert_called_once()
            token = self.start_read(panel)
            view.accept(token, observe([model_entry(state, "google", created=START - 100)], state), "")
            self.assertFalse(view.review.winfo_manager())
            view.accept(token, observe([model_entry(state, "google")], state), "")
            self.assertTrue(view.review.winfo_manager())
            view.review._command()
            self.assertTrue(token.is_set())
            self.assertEqual(check.call_count, 2)
            launch.assert_not_called()
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_reset_clears_finished_result_too(self):
        panel, state = self.open()
        view = panel.watch
        token = self.start_read(panel)
        view.accept(token, observe([model_entry(state)], state), "")
        view.stop()
        self.assertIn("已结束", view.result.cget("text"))
        self.app._reset_connection()
        self.assertFalse(view.result.cget("text"))
        self.assertFalse(view.review.winfo_manager())

    def test_name_change_close_hidden_page_and_mode_change_discard_old_sample(self):
        panel, state = self.open()
        view = panel.watch
        sample = observe([model_entry(state)], state)
        for action in ("name", "page", "revision", "load", "close", "server"):
            with self.subTest(action=action):
                self.app.select_page(0)
                if not panel.expanded:
                    panel.open()
                    self.drain_events()
                panel.name.set(EXE)
                original = self.app.s
                token = self.start_read(panel)
                if action == "name":
                    panel.name.set("Another.exe")
                elif action == "page":
                    self.app.select_page(1)
                elif action == "revision":
                    self.app.runtime_revision += 1
                elif action == "load":
                    panel.reload()
                    self.drain_events()
                elif action == "server":
                    self.app.s = replace(original, api="http://127.0.0.1:9292")
                else:
                    panel.close()
                self.app._handle_event(("app_traffic", token, sample, ""))
                self.assertTrue(token.is_set())
                self.assertFalse(view.result.cget("text"))
                self.assertIsNone(view.timer)
                self.app.s = original

    def test_read_only_window_has_deadline_and_clears_history_on_switch(self):
        panel, state = self.open()
        token = self.start_read(panel)
        view = panel.watch
        self.assertFalse(self.app.runtime_busy or panel.writing)
        self.app._handle_event(("app_traffic", token, observe([], state), ""))
        self.assertIn("暂未看到", view.result.cget("text"))
        self.app._handle_event(("app_traffic", token, observe([model_entry(state)], state), ""))
        self.assertIn("按设置", view.result.cget("text"))
        self.assertIn("本轮新建 1 条", view.result.cget("text"))
        self.app._handle_event(("app_traffic", token, observe([], state), ""))
        self.assertIn("上次可见", view.result.cget("text"))
        view.until = time.monotonic()-1
        self.app._handle_event(("app_traffic", token, observe([], state), ""))
        self.assertIsNone(view.timer)
        self.assertTrue(token.is_set())
        self.assertIn("已结束", view.result.cget("text"))
        panel.name.set("Second.exe")
        self.assertEqual(view.result.cget("text"), "")
        self.assertEqual(self.original, self.file.read_bytes())

    def test_old_read_error_does_not_override_a_new_run(self):
        panel, _ = self.open()
        first = self.start_read(panel)
        panel.watch.toggle()
        second = self.start_read(panel)
        self.app._handle_event(("app_traffic", first, None, "旧错误"))
        self.assertNotIn("旧错误", panel.watch.result.cget("text"))
        self.app._handle_event(("app_traffic", second, None, "请稍后再试"))
        self.assertIsNone(panel.watch.token)
        self.assertIn("请稍后再试", panel.watch.result.cget("text"))
        self.assertFalse(self.app.runtime_busy)

    def test_sampling_may_only_shrink_offer_and_refresh_does_not_reset_expiry(self):
        panel, state = self.open()
        items = [model_entry(state) for _ in range(3)]
        offer = links.capture(Mock(connection_snapshot=lambda: items), state, state.saved, (EXE, False))
        self.assertIsNotNone(offer)
        offer = replace(offer, captured=time.monotonic()-50)
        panel.accept(panel.ticket, self.app.s, state, "", (), "切换完成", offer)
        panel.reload()
        self.drain_events()
        self.assertAlmostEqual(panel.previous.captured, offer.captured)
        self.assertTrue(panel.disconnect.winfo_manager())
        token = self.start_read(panel)
        for subset, count in ((items[:2], 2), (items, 2), (items[1:], 1), ([], 0), (items, 0)):
            record = observe(subset, state, offer)
            self.app._handle_event(("app_traffic", token, record, ""))
            self.assertEqual(len(panel.previous.identities) if panel.previous else 0, count)
        self.assertFalse(panel.disconnect.winfo_manager())
        self.assertFalse(self.app.runtime_busy)

    def test_click_home_shortcut_does_not_switch_monitor_group_or_begin_a_read(self):
        app, pane, _ = self._apps()
        before = app.s
        app.select_page(5)
        home = app.home.surface
        for dashboard, shortcut in (("classic", "pick-other"), ("orbit", "pick/other")):
            home.set_dashboard(dashboard)
            for width in (342, 577, 590, 768, 960):
                home.paint(round(width*home.scale), 780)
                self.assertIn("applications", home.hits)
                a,b,c,d = home.hits["applications"]
                u,v,x,y = home.hits[shortcut]
                self.assertTrue(d <= v or c <= u or x <= a or y <= b)
        with patch.object(app, "activate_group") as change:
            home.activate("applications")
            self.drain_events()
            change.assert_not_called()
        self.assertTrue(pane.expanded)
        self.assertEqual(app.active_page, 0)
        self.assertEqual(app.s, before)
        self.assertIsNone(pane.watch.token)
        with patch.object(app, "activate_group") as change:
            app.route_cards["other"]._command()
            self.assertFalse(pane.expanded)
            change.assert_called_once_with(app.s.route_bindings["other"])

    def test_diagnostic_group_link_and_app_link_do_not_open_each_other(self):
        app, pane, _ = self._apps()
        app.show_diagnostics(DiagnosticReport(datetime.now(), (Finding("其他流量", "warning", "查看线路", "other"),)))
        with patch.object(app, "activate_group") as change:
            app._diagnostic_route("other")
            change.assert_called_once_with(app.s.route_bindings["other"])
            self.assertFalse(pane.expanded)
            app.show_diagnostics(DiagnosticReport(datetime.now(), (Finding("应用分流", "warning", "检查规则", "apps"),)))
            app.diagnostic_next()
            self.drain_events()
            self.assertTrue(pane.expanded)
            self.assertEqual(change.call_count, 1)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_automatic_group_guidance_names_selected_route(self):
        app = self.app
        app.data[app.s.route_bindings["google"]] = {**reg.selector("日本 1"), "type": "URLTest"}
        app.focus_route("google")
        self.assertIn("Google", app.status.get())
        self.assertNotIn("其他流量", app.status.get())
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_opening_diagnostics_again_does_not_run_or_discard_results(self):
        app = self.app
        report = DiagnosticReport(datetime.now(), (Finding("虚拟网卡", "ok", "已读取"),), routing_only=True)
        app.show_diagnostics(report)
        app.select_page(5)
        with patch.object(app, "start_diagnostics") as start, patch.object(app, "bind_flclash") as bind:
            app.nav_items[3]._command()
            self.assertEqual(app.active_page, 3)
            self.assertIs(app.diagnostic_report, report)
            self.assertIn(report.time.strftime("%H:%M:%S"), app.diagnostic_title.get())
            self.assertFalse(app.hero_card.winfo_manager())
            start.assert_not_called()
            bind.assert_not_called()
            app._set_quick(text="一键自查", state="normal")
            with patch.object(main, "CONFIG", self.file), patch.object(app, "_repair_draft", return_value=False):
                app.s = replace(app.s, api="http://127.0.0.1:9090")
                app.routes_check_btn._command()
                start.assert_called_once_with(routing_only=True)
                start.reset_mock()
                app.full_check_btn._command()
                start.assert_called_once_with()
            app._set_quick(text="检查分流…", state="disabled")
            self.assertTrue(app.routes_check_btn._disabled and app.full_check_btn._disabled)
            app._set_quick(text="一键自查", state="normal")
            self.assertFalse(app.routes_check_btn._disabled or app.full_check_btn._disabled)
        self.assertEqual(self.file.read_bytes(), self.original)

    def configure_pool(self, mode):
        app = self.app
        app.s = replace(app.s, view_mode=mode, group_policies={}, regions=("日本",), hide_timeout=False)
        app._apply_view_mode_visibility()
        app.group.set(app.s.group)
        app.current = app.data[app.s.group]["now"]
        app.values = {}
        app.render()
        self.root.update_idletasks()
        return app

    def test_empty_actions_are_contextual_and_never_add_regions(self):
        for mode in ("cards", "table"):
            app = self.configure_pool(mode)
            app.search.set("  not-here  ")
            app.render()
            self.assertEqual(app._empty_reason, "search")
            app.empty_action._command()
            app.render()
            self.assertFalse(app.node_empty.winfo_manager())
            app.s = replace(app.s, regions=(), group_regions={}, group_policies={})
            app.render()
            self.assertEqual(app._empty_reason, "regions")
            app.empty_action._command()
            self.assertIs(app._controls_focus, app.region_head)
            self.assertEqual(app.s.regions, ())
            app.connection_stale = True
            app.render()
            self.assertEqual(app._empty_reason, "connection")
            app.connection_stale = False
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_name_search_temporarily_reveals_timeout_and_explains_unresolved_members(self):
        for mode in ("cards","table"):
            app = self.configure_pool(mode)
            app.s = replace(app.s,hide_timeout=True,group_regions={})
            app.data["Tokyo-Lab"]={"type":"WireGuard"}
            app.data[app.s.group]=reg.selector("Tokyo-Lab","Tokyo-Pending")
            app.values={"Tokyo-Lab":None}
            app.search.set(" tokyo-lab ")
            app.render()
            self.assertIn("含超时", app.stats.get())
            if mode=="table":
                self.assertTrue(app.table.exists("Tokyo-Lab"))
            app.search.set("Tokyo-Pending")
            app.render()
            self.assertEqual(app._empty_reason,"provider")
            with patch.object(app,"launch") as launch:
                app.empty_action._command()
                launch.assert_called_once_with("refresh")
            app.s = replace(app.s,regions=("美国",))
            app.search.set("Tokyo-Lab")
            app.render()
            self.assertIn("日本", app.empty_note.cget("text"))
            self.assertEqual(app.s.regions,("美国",))
            self.assertTrue(app.s.hide_timeout)

    def test_timeouts_need_explicit_action_and_search_space_is_ignored(self):
        app = self.configure_pool("cards")
        app.s = replace(app.s, hide_timeout=True)
        app.search.set(" 日本 ")
        app.values = {app.current: None}
        app.render()
        self.assertEqual(app._empty_reason, "timeouts")
        self.assertTrue(app.s.hide_timeout)
        with patch.object(app, "toggle_hide_timeout") as toggle:
            app.empty_action._command()
            toggle.assert_called_once()
            self.assertFalse(app.hide_timeout_var.get())

    def test_locate_current_respects_filters_and_never_selects_a_new_proxy(self):
        for mode in ("cards", "table"):
            app = self.configure_pool(mode)
            names = [f"日本 {i}" for i in range(240)]
            app.data.update({n: {"type": "Vless"} for n in names})
            app.data[app.s.group] = reg.selector(*names)
            app.data[app.s.group]["now"] = app.current = names[-1]
            app.render()
            with patch.object(app, "manual_node") as switch, patch.object(app, "save") as save:
                app.locate_current()
                self.assertIn("已定位", app.status.get())
                if mode == "table":
                    self.assertEqual(app.table.selection(), (app.current,))
                else:
                    self.assertGreater(app.card_grid.canvas.yview()[0], 0)
                app.search.set("不匹配")
                app.locate_current()
                self.assertEqual(app.search.get(), "不匹配")
                self.assertIn("搜索", app.status.get())
                self.assertEqual(app.locate_btn.label.cget("text"), "恢复筛选")
                app.locate_current()
                self.assertEqual(app._empty_reason, "search")
                self.assertEqual(app.search.get(), "不匹配")
                self.assertEqual(app.locate_btn.label.cget("text"), "定位当前")
                app.search.set("")
                app.s = replace(app.s, hide_timeout=True)
                app.values = {app.current: None}
                app.render()
                app.locate_current()
                self.assertIn("隐藏超时", app.status.get())
                self.assertTrue(app.s.hide_timeout)
                self.assertIsNotNone(app._reveal_current)
                app.data[app.s.group]["now"] = app.current = names[1]
                app.render()
                self.assertIsNone(app._reveal_current)
                app.s = replace(app.s, regions=("美国",), group_regions={}, group_policies={})
                app.render()
                app.locate_current()
                self.assertIn("不在候选列表", app.status.get())
                self.assertIsNone(app._reveal_current)
                self.assertEqual(app.s.regions, ("美国",))
                switch.assert_not_called()
                save.assert_not_called()
            app.search.set("")
        self.assertEqual(self.file.read_bytes(), self.original)
