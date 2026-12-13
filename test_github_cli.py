"""Offline checks of the optional GitHub CLI integration. Never start a real CLI."""

import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import config_store
import github_cli
import monitor
from github_cli import AccountState
from monitor import Settings

REPO = "owner/test"
NAME = "FlClashMonitor-Setup-v4.0.0.exe"
URL = f"https://github.com/{REPO}/releases/download/v4.0.0/{NAME}"
RELEASE = {"tag_name": "v4.0.0", "body": "Notes",
           "assets": [{"name": NAME, "browser_download_url": URL, "size": 47, "digest": "sha256:" + "7" * 64}]}


def reply(data, remaining=17, status=200, stderr=b"", headers=True, sep=b"\r\n"):
    lines = [f"HTTP/2.0 {status} Response"]
    if headers:
        lines += ["x-ratelimit-limit: 5000", f"X-RateLimit-Remaining: {remaining}",
                  f"X-Ratelimit-Reset: {int(time.time()) + 600}"]
    lines += ["Set-Cookie: never-display-this"]
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    raw = sep.join(v.encode() for v in lines) + sep * 2 + body
    return SimpleNamespace(returncode=int(status != 200), stdout=raw, stderr=stderr)


class GitHubCliTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("monitor._GITHUB_API_RETRY_AT", 0.0))
        self.get = self.enterContext(patch("monitor._github_get", side_effect=AssertionError("unexpected HTTP")))
        self.which = self.enterContext(patch("github_cli._find_gh", return_value=r"C:\GitHub CLI\gh.exe"))
        self.run = self.enterContext(patch("github_cli.subprocess.run", return_value=reply(RELEASE)))
        self.enterContext(patch("monitor._github_proxies", return_value=("http://127.0.0.1:17777",)))

    def test_opt_in_is_boolean_and_never_granted_by_old_preferences(self):
        self.assertFalse(Settings().use_github_cli)
        self.assertFalse(monitor.load_settings({"extra": {"use_github_cli": True}}).use_github_cli)
        for value in (1, "true", {}, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                monitor.load_settings({"use_github_cli": value})
        self.assertTrue(monitor.load_settings({"use_github_cli": True}).use_github_cli)

    def test_local_opt_in_survives_restart_but_cannot_be_granted_by_restore(self):
        enabled = Settings(use_github_cli=True)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            config_store.write_config_json(path, enabled)
            data = path.read_bytes()
            self.assertTrue(config_store.decode_config(data).use_github_cli)
            self.assertFalse(config_store.restore_candidate(Settings(), data).use_github_cli)
            self.assertTrue(config_store.restore_candidate(enabled, b'{"interval": 60}').use_github_cli)
            self.assertFalse(config_store.restore_candidate(enabled, b'{"update_repo":"other/repo"}').use_github_cli)
            self.assertEqual([k for k in json.loads(data) if "github" in k], ["use_github_cli"])

    def test_public_and_startup_checks_do_not_run_gh_or_query_account(self):
        self.get.side_effect = None
        self.get.return_value = SimpleNamespace(status_code=302, headers={"Location": f"/{REPO}/releases/tag/v4.0.0"})
        notice = monitor.check_github_update(REPO, "3.2.0", notice_only=True, use_github_cli=True)
        self.assertEqual(notice.tag, "v4.0.0")
        self.assertFalse(notice.download_url)
        self.get.return_value = Mock(status_code=200, headers={})
        self.get.return_value.json.return_value = RELEASE
        self.assertTrue(monitor.check_github_update(REPO, "3.2.0").digest)
        self.which.assert_not_called()
        self.run.assert_not_called()

    def test_one_read_only_request_returns_the_release_and_account_quota(self):
        with patch.dict(os.environ, {"GH_TOKEN": "sentinel", "GITHUB_TOKEN": "sentinel",
                                     "GH_HOST": "other.invalid", "GH_DEBUG": "api", "NO_PROXY": "*"}):
            states = []
            info = monitor.check_github_update(REPO, "3.2.0", prefer_installer=True, use_github_cli=True,
                                               account_callback=states.append)
        self.assertEqual((info.tag, info.asset_name, info.download_url, info.size), ("v4.0.0", NAME, URL, 47))
        self.assertEqual((states[0].code, states[0].remaining, states[0].limit), ("ok", 17, 5000))
        self.assertIn("重置", states[0].message())
        self.assertNotIn("never-display", repr(states))
        self.run.assert_called_once()
        args, kw = self.run.call_args
        self.assertEqual(args[0][:8], [r"C:\GitHub CLI\gh.exe", "api", "--hostname", "github.com",
                                       "--method", "GET", "--include", "/repos/owner/test/releases/latest"])
        self.assertNotIn("auth", args[0])
        self.assertFalse(kw["shell"])
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertLessEqual(kw["timeout"], 12)
        self.assertEqual(kw["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertEqual(kw["env"]["HTTPS_PROXY"], "http://127.0.0.1:17777")
        for name in ("GH_DEBUG", "GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "NO_PROXY"):
            self.assertNotIn(name, kw["env"])
        self.get.assert_not_called()

    def test_exact_channel_must_exist_in_authenticated_release(self):
        info = monitor.check_github_update(REPO, "3.2.0", prefer_installer=False, use_github_cli=True)
        self.assertFalse(info.asset_name or info.digest or info.download_url)
        self.get.assert_not_called()

    def test_anonymous_cooldown_does_not_block_the_account_or_consume_its_budget(self):
        with patch.object(monitor, "_GITHUB_API_RETRY_AT", time.monotonic() + 1800):
            self.assertEqual(monitor.check_github_update(REPO, "3.2.0", use_github_cli=True).asset_name, NAME)
            self.run.assert_called_once()
        self.get.assert_not_called()

    def test_401_429_timeout_and_missing_cli_fall_back_and_never_expose_output(self):
        public = Mock(status_code=200, headers={})
        public.json.return_value = RELEASE
        self.get.side_effect = None
        self.get.return_value = public
        for outcome, code in (
            (reply(b"never-display", status=401), "login"),
            (reply(b"never-display", status=403, remaining=0), "limited"),
            (reply(b"never-display", status=429), "limited"),
            (reply({}, status=400, stderr=b"gh auth login: never-display"), "login"),
            (reply(b"invalid", status=200), "error"),
            (reply(b"x" * 2200000), "error"),
            (subprocess.TimeoutExpired("never-display", 1), "error"),
            (PermissionError("never-display"), "error"),
            (None, "missing"),
        ):
            with self.subTest(code=code):
                self.which.return_value = "gh.exe" if outcome is not None else None
                self.run.side_effect = [outcome]
                states = []
                info = monitor.check_github_update(REPO, "3.2.0", use_github_cli=True, account_callback=states.append)
                self.assertEqual(info.digest, RELEASE["assets"][0]["digest"])
                self.assertEqual(states[0].code, code)
                self.assertIn("免登录", states[0].message())
                self.assertNotIn("never-display", str(states) + states[0].message())
                self.assertEqual(monitor._GITHUB_API_RETRY_AT, 0)

    def test_account_and_public_limit_use_same_official_web_verification(self):
        self.run.return_value = reply({}, remaining=0, status=403)
        self.get.side_effect = [
            SimpleNamespace(status_code=403, headers={"X-RateLimit-Remaining": "0"}),
            SimpleNamespace(status_code=302, headers={"Location": f"/{REPO}/releases/tag/v4.0.0"}),
            SimpleNamespace(status_code=200, text=f'<li><a href="{URL}">{NAME}</a><span>sha256:{"2"*64}</span></li>'),
        ]
        states = []
        info = monitor.check_github_update(REPO, "3.2.0", use_github_cli=True, account_callback=states.append)
        self.assertTrue(states[0].cooling)
        self.assertEqual(info.digest, "sha256:" + "2" * 64)
        self.assertTrue(info.is_installer)
        self.assertEqual(self.get.call_count, 3)

    def test_quota_read_uses_rate_limit_and_accepts_json_when_headers_absent(self):
        quota = {"limit": 5000, "remaining": 4817, "reset": int(time.time()) + 1200}
        self.run.return_value = reply(quota, headers=False, sep=b"\n")
        status, data = monitor.github_account()
        self.assertIsNone(data)
        self.assertEqual((status.remaining, status.limit), (4817, 5000))
        self.assertIn("4,817", status.message())
        self.assertIn("/rate_limit", self.run.call_args.args[0])
        self.assertNotIn("/repos/", str(self.run.call_args.args))
        self.run.return_value = reply({"limit": 60, "remaining": 999, "reset": 0}, headers=False)
        self.assertEqual(monitor.github_account()[0].code, "error")

    def test_rejects_invalid_repo_before_cli_invocation(self):
        for value in ("evil.example/more/paths", "user/repo?access=oops", "../bad", "", "--jq ../abc", "x/a\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                github_cli.query_account(value)
        self.run.assert_not_called()

    def test_no_stale_or_conflicting_account_hash_is_downgraded(self):
        asset = {**RELEASE["assets"][0], "digest": "bad value"}
        self.run.return_value = reply({**RELEASE, "assets": [asset]})
        with self.assertRaisesRegex(ValueError, "SHA256"):
            monitor.check_github_update(REPO, "3.2.0", use_github_cli=True)
        self.get.assert_not_called()

    def test_quota_cooling_expires_and_reports_last_success(self):
        with patch.object(github_cli.time, "time", return_value=1700000000):
            self.assertFalse(AccountState("ok", 3, 5000, 1700001000).cooling)
            self.assertTrue(AccountState("limited", 0, 5000, 1700001000).cooling)
            old = AccountState("limited", 0, 5000, 1699999990)
            self.assertFalse(old.cooling)
            self.assertIn("请刷新", old.message())

    def test_authenticated_update_uses_only_public_cdn_download_without_cli(self):
        from hashlib import sha256

        payload = b"app-payload"
        checksum = "sha256:" + sha256(payload).hexdigest()
        asset = {**RELEASE["assets"][0], "digest": checksum, "size": len(payload)}
        self.run.return_value = reply({**RELEASE, "assets": [asset]})
        info = monitor.check_github_update(REPO, "3.2.0", use_github_cli=True)
        resp = Mock(status_code=200, headers={"Content-Length": str(len(payload))})
        resp.iter_content.return_value = [payload]
        self.get.side_effect = None
        self.get.return_value = resp
        with TemporaryDirectory() as folder:
            dest = Path(folder) / "example.exe"
            monitor.download_update(info.download_url, dest, expected_digest=info.digest, expected_size=info.size)
            self.assertEqual(dest.read_bytes(), payload)
        self.run.assert_called_once()
        self.get.assert_called_once_with(URL, timeout=20, stream=True, allow_redirects=False)
