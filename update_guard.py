"""Pure guards for update downloads and portable upgrade scripts."""

import hashlib
import hmac
import os
import re
import uuid
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
ALLOWED_ASSET_SUFFIXES = {".exe"}
WINDOWS_RESERVED_BASENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
GITHUB_DOWNLOAD_HOSTS = {
    "github.com",
    "www.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
}
MAX_UPDATE_BYTES = 256 * 1024 * 1024


def releases_page(repo):
    if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or any(part in (".", "..") for part in repo.split("/"))):
        raise ValueError("GitHub 仓库格式应为 用户名/仓库名")
    return f"https://github.com/{repo}/releases"


def upgrade_event_name(executable):
    """Match the local install target used by UpgradeWait.iss, including non-ASCII paths."""
    key = os.path.abspath(executable).lower().encode("utf-16-le")
    return "Local\\FlClashMonitor.Upgrade." + hashlib.sha256(key).hexdigest()


def installed_build(executable):
    """Inno places an uninstaller and its companion data next to the installed EXE."""
    path = Path(executable)
    return (path.name.lower() == "flclashmonitor.exe" and
            any(marker.is_file() and marker.with_suffix(".exe").is_file()
                for marker in path.parent.glob("unins[0-9][0-9][0-9].dat")))


def release_kind(name, tag):
    match = re.fullmatch(r"FlClashMonitor(?:-(Setup|Portable))?(?:-[vV]?([0-9]+(?:\.[0-9]+){1,3}))?\.exe",
                         safe_asset_name(name), flags=re.IGNORECASE)
    if not match:
        raise ValueError("更新文件与当前产品不匹配。")
    if match[2] and match[2] != tag.lstrip("vV"):
        raise ValueError("更新文件名与发布版本号不一致。")
    return "installer" if (match[1] or "").lower() == "setup" else "portable"


def validate_release_asset(repo, tag, name, url):
    """The initial link belongs to the selected repo. Only then allow GitHub's asset CDN."""
    release_kind(name, tag)
    if not re.fullmatch(r"[vV]?[0-9]+(?:\.[0-9]+){1,3}", tag):
        raise ValueError("更新版本号格式无效。")
    parsed = urlsplit(validate_download_url(url))
    expected = urlsplit(f"{releases_page(repo)}/download/{tag}/{name}").path
    if (parsed.hostname != "github.com" or unquote(parsed.path) != expected
            or parsed.query or parsed.fragment):
        raise ValueError("更新文件与所选仓库、版本或文件名不一致。")
    return url


def safe_asset_name(name):
    text = str(name or "")
    if not ASSET_NAME_RE.fullmatch(text) or ".." in text:
        raise ValueError("更新文件名只允许字母、数字、点、下划线和连字符，且不能包含路径。")
    if text.split(".")[0].upper() in WINDOWS_RESERVED_BASENAMES:
        raise ValueError("更新文件名不能使用 Windows 保留设备名。")
    suffix = Path(text).suffix.lower()
    if suffix not in ALLOWED_ASSET_SUFFIXES:
        raise ValueError("更新文件仅支持 .exe。")
    return text


def download_dest(tmpdir, asset_name):
    suffix = Path(safe_asset_name(asset_name)).suffix.lower()
    base = Path(tmpdir).resolve()
    dest = (base / f"flclash-update-{uuid.uuid4().hex}{suffix}").resolve()
    if os.path.commonpath([base, dest]) != str(base):
        raise ValueError("更新临时路径越界。")
    return dest


def validate_download_url(url):
    text = str(url or "")
    if any(ord(ch) < 32 or ch.isspace() or ch == "\\" for ch in text):
        raise ValueError("更新下载地址包含非法字符。")
    parsed = urlsplit(text)
    if parsed.port not in (None, 443):
        raise ValueError("更新下载地址仅允许 HTTPS 默认端口。")
    if (parsed.scheme != "https" or parsed.hostname not in GITHUB_DOWNLOAD_HOSTS
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("更新下载地址必须是 GitHub 的 HTTPS 链接。")
    if ".." in unquote(parsed.path):
        raise ValueError("更新下载地址路径越界。")
    return text


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_digest(digest):
    text = str(digest or "").strip().lower()
    text = text.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise ValueError("更新校验值必须是 SHA256。")
    return text


class _ReleaseRows(HTMLParser):
    """Read only GitHub's expanded-assets list, never Markdown release notes."""

    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix
        self.files = {}
        self._row = None

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self._row = (set(), set())
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            href = href.removeprefix("https://github.com")
            if href.startswith(self.prefix):
                name = href[len(self.prefix):]
                if not ASSET_NAME_RE.fullmatch(name):
                    return
                self.files.setdefault(name, "")
                if self._row is not None:
                    self._row[0].add(name)
        elif tag == "clipboard-copy":
            self._digest(dict(attrs).get("value") or "")

    def handle_data(self, data):
        self._digest(data.strip())

    def _digest(self, text):
        if self._row is not None and text.lower().startswith("sha256:"):
            self._row[1].add("sha256:" + normalize_digest(text))

    def handle_endtag(self, tag):
        if tag != "li" or self._row is None:
            return
        names, digests = self._row
        self._row = None
        if not names or not digests:
            return
        if len(names) != 1 or len(digests) != 1:
            raise ValueError("发布页中的文件与 SHA-256 无法一一对应，已停止更新。")
        name, digest = next(iter(names)), next(iter(digests))
        if self.files[name] and self.files[name] != digest:
            raise ValueError("同一文件存在不同的 SHA-256，已停止更新。")
        self.files[name] = digest


def release_page_assets(repo, tag, html):
    """Keep a missing hash empty. Do not borrow a hash from a neighbouring file."""
    if len(html) > 2 * 1024 * 1024:
        raise ValueError("GitHub 发布文件列表过大，已停止检查。")
    parser = _ReleaseRows(f"/{repo}/releases/download/{tag}/")
    parser.feed(html)
    parser.close()
    return parser.files


def verify_file_digest(path, digest):
    expected = normalize_digest(digest)
    actual = sha256_file(path)
    if not hmac.compare_digest(actual, expected):
        raise ValueError("更新文件 SHA256 校验失败，已停止安装。")
    return actual


def upgrade_script_text():
    """Run only after the old process exits. Arguments are never interpolated."""
    return """param([int]$PidToWait, [string]$Installer, [string]$Target, [string]$ExpectedSha256, [string]$OriginalSha256)
$ErrorActionPreference = 'Stop'
function Test-MonitorBinary([string]$Path, [string]$Expected) {
  if (-not [System.IO.File]::Exists($Path)) { return $false }
  $Hash = [System.Security.Cryptography.SHA256]::Create()
  $Stream = $null
  try {
    $Stream = [System.IO.File]::OpenRead($Path)
    $Digest = [System.BitConverter]::ToString($Hash.ComputeHash($Stream)).Replace('-', '')
    return $Digest -eq $Expected
  } finally {
    if ($null -ne $Stream) { $Stream.Dispose() }
    $Hash.Dispose()
  }
}
for ($i = 0; $i -lt 240; $i++) {
  if (-not (Get-Process -Id $PidToWait -ErrorAction SilentlyContinue)) { break }
  Start-Sleep -Milliseconds 250
}
if (Get-Process -Id $PidToWait -ErrorAction SilentlyContinue) { exit 2 }
if (-not (Test-MonitorBinary $Target $OriginalSha256)) { exit 4 }
$TempFile = $Target + '.' + [guid]::NewGuid().ToString('N') + '.new'
$Backup = $TempFile + '.backup'
$Replaced = $false
$Directory = Split-Path -Parent $Target
try {
  Copy-Item -LiteralPath $Installer -Destination $TempFile
  if (-not (Test-MonitorBinary $TempFile $ExpectedSha256)) { throw 'Digest mismatch' }
  # The one-file bootloader can outlive its Python child while cleaning up.
  for ($attempt = 0; $attempt -lt 40; $attempt++) {
    if (-not (Test-MonitorBinary $Target $OriginalSha256)) { throw 'Target changed' }
    try {
      [System.IO.File]::Replace($TempFile, $Target, $Backup)
      $Replaced = $true
      break
    } catch {
      $Code = $_.Exception.GetBaseException().HResult -band 65535
      if ($attempt -ge 39 -or $Code -notin 5, 32, 33 -or [System.IO.File]::Exists($Backup)) { throw }
      Start-Sleep -Milliseconds 250
      if (-not (Test-MonitorBinary $TempFile $ExpectedSha256)) { throw 'Staged file changed' }
    }
  }
  if (-not (Test-MonitorBinary $Target $ExpectedSha256)) { throw 'Unexpected replacement' }
  $Process = Start-Process -FilePath $Target -WorkingDirectory $Directory -WindowStyle Hidden -PassThru
  if ($Process.WaitForExit(3500) -and $Process.ExitCode -ne 0) { throw 'Startup failed' }
  Remove-Item -LiteralPath $Backup -Force -ErrorAction SilentlyContinue
} catch {
  if ($Replaced) {
    if (-not (Test-MonitorBinary $Backup $OriginalSha256)) { exit 5 }
    [System.IO.File]::Replace($Backup, $Target, $TempFile)
  }
  if (Test-MonitorBinary $Target $OriginalSha256) {
    Start-Process -FilePath $Target -ArgumentList '--update-rolled-back' -WorkingDirectory $Directory -WindowStyle Hidden
  }
  exit 3
} finally {
  Remove-Item -LiteralPath $TempFile -Force -ErrorAction SilentlyContinue
}
Remove-Item -LiteralPath $Installer -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""
