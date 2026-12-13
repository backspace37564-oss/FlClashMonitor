"""Optional, non-interactive GitHub CLI reads. Never request or forward a token."""

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from update_guard import releases_page

_RELEASE_FIELDS = (
    '{tag_name,body:((.body // "")[:4096]),'
    'assets:[.assets[]|{name,browser_download_url,digest,size}]}'
)
_QUOTA_FIELDS = ".resources.core | {limit,remaining,reset}"


@dataclass(frozen=True)
class AccountState:
    code: str
    remaining: int = -1
    limit: int = 0
    reset: int = 0

    @property
    def cooling(self):
        return (self.remaining == 0 or self.code == "limited") and self.reset > time.time()

    def message(self):
        if self.code == "disabled":
            return "免登录更新 · 开启后仅使用本机 gh 查询 GitHub，不保存令牌。"
        if self.code == "pending":
            return "正在通过本机 GitHub CLI 查询账号额度…"
        if self.code == "idle":
            return "已启用本机 GitHub CLI，点「刷新额度」检查授权。"
        if self.code == "missing":
            return "未找到 GitHub CLI，已用免登录更新。安装 gh 后刷新额度。"
        if self.code == "login":
            return "未登录或授权已失效，已用免登录更新。在终端运行 gh auth login --web 后刷新。"
        if self.code == "limited" or self.remaining == 0:
            label = "账号限额 · 免登录更新"
        elif self.code == "ok":
            label = "账号已授权"
        else:
            return "GitHub CLI 查询失败，已用免登录更新。请检查网络或登录状态后刷新。"
        if self.limit:
            label += f" · 剩余 {self.remaining:,} / {self.limit:,} 次"
        if self.reset:
            if self.reset <= time.time():
                return label + " · 已到重置时间，请刷新"
            label += f" · {datetime.fromtimestamp(self.reset):%H:%M:%S} 重置"
        return label


def _find_gh():
    if os.name != "nt":
        return shutil.which("gh")
    # Exclude the executable's working directory, archives and relative PATH entries.
    locations = []
    for key, path in (("ProgramFiles", "GitHub CLI"), ("ProgramW6432", "GitHub CLI"),
                      ("LOCALAPPDATA", "Microsoft/WinGet/Links"),
                      ("LOCALAPPDATA", "Programs/GitHub CLI")):
        if os.environ.get(key):
            locations.append(Path(os.environ[key]) / path)
    locations.extend(Path(entry.strip('"')) for entry in os.get_exec_path() if entry)
    cwd = Path.cwd().resolve()
    for directory in locations:
        try:
            if not directory.is_absolute() or directory.drive.startswith("\\\\"):
                continue
            binary = directory / "gh.exe"
            if binary.is_file() and directory.resolve() != cwd:
                target = binary.resolve(strict=True)
                if target.name.lower() == "gh.exe" and target.parent != cwd and not target.drive.startswith("\\\\"):
                    return str(target)
        except (OSError, RuntimeError):
            continue
    return None


def _cli_environment(proxy):
    # Ask gh to use its own selected github.com login, not an unrelated CI token,
    # redirected host, debug trace, pager or a proxy other than the updater's.
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("GH_", "GITHUB_"))
        and k.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "NO_COLOR", "CLICOLOR_FORCE"}
    }
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
               NO_COLOR="1")
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy)
    return env


def _quota(values):
    try:
        remaining, limit, reset = (int(values[key]) for key in ("remaining", "limit", "reset"))
        if 0 <= remaining <= limit and 0 < limit < 10**9 and 0 < reset < 2**32:
            return remaining, limit, reset
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return -1, 0, 0


def _parse_reply(result, *, release):
    # Keep no headers or stderr in the UI, logs or settings.
    if len(result.stdout) > 2 * 1024 * 1024:
        return AccountState("error"), None
    head, _, body = result.stdout.replace(b"\r\n", b"\n").partition(b"\n\n")
    match = re.match(rb"HTTP/[0-9.]+ ([0-9]{3})\b", head)
    status = int(match[1]) if match else 0
    limits = {key.decode().lower(): value for key, value in re.findall(
        rb"^x-ratelimit-(remaining|limit|reset):[ \t]*(\d+)[ \t]*$", head, re.MULTILINE | re.IGNORECASE)}
    quota = _quota(limits)
    if status == 401 or (result.returncode and b"gh auth login" in (result.stderr or b"").lower()):
        return AccountState("login"), None
    if status == 429 or (status == 403 and quota[0] == 0):
        return AccountState("limited", *quota), None
    if result.returncode or status != 200:
        return AccountState("error"), None
    data = json.loads(body)
    if not isinstance(data, dict):
        return AccountState("error"), None
    if release:
        if not isinstance(data.get("assets"), list) or not isinstance(data.get("tag_name"), str):
            return AccountState("error"), None
    elif not quota[1]:
        quota = _quota(data)
    if not quota[1] and not release:
        return AccountState("error"), None
    return AccountState("ok", *quota), data if release else None


def query_account(repo=None, *, proxy=None, timeout=10):
    """Use the active CLI login for read-only release metadata or the core rate limit."""
    if repo is not None:
        releases_page(repo)
    try:
        binary = _find_gh()
        if not binary:
            return AccountState("missing"), None
        endpoint = f"/repos/{repo}/releases/latest" if repo is not None else "/rate_limit"
        command = [binary, "api", "--hostname", "github.com", "--method", "GET", "--include",
                   endpoint, "--jq", _RELEASE_FIELDS if repo is not None else _QUOTA_FIELDS]
        result = subprocess.run(
            command, env=_cli_environment(proxy), stdin=subprocess.DEVNULL, capture_output=True,
            shell=False, check=False, timeout=min(12, max(1, timeout)),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return _parse_reply(result, release=repo is not None)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError):
        return AccountState("error"), None
