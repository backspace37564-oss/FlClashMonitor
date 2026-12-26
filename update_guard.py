"""Pure guards for update downloads and portable upgrade scripts."""

import hashlib
import hmac
import json
import os
import re
import tempfile
import time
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
UPGRADE_STATES = frozenset({"waiting", "replaced", "rolled-back", "failed", "unconfirmed", "confirmed"})


def upgrade_status_path(executable):
    """Stable per-target status path outside the install directory."""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "FlClashMonitor" / "updates"
    key = hashlib.sha256(os.path.abspath(str(executable)).lower().encode("utf-16-le")).hexdigest()[:24]
    return base / f"upgrade-{key}.json"


def write_upgrade_status(path, state, generation, target, *, tag="", detail=""):
    """Atomically persist a small, URL-free upgrade state record."""
    if state not in UPGRADE_STATES:
        raise ValueError("更新状态无效。")
    if not re.fullmatch(r"[0-9a-f]{32}", str(generation or "")):
        raise ValueError("更新批次无效。")
    record = {"version": 1, "state": state, "generation": str(generation),
              "target": str(target), "tag": str(tag or ""), "detail": str(detail or ""),
              "updated": int(time.time())}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".upgrade-status-", delete=False) as fh:
        tmp = Path(fh.name)
        try:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException:
            fh.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return record


def read_upgrade_status(path):
    """Read only a valid status record; malformed state is treated as unknown."""
    try:
        data = json.loads(Path(path).read_bytes().decode("utf-8-sig"))
        if (not isinstance(data, dict) or data.get("state") not in UPGRADE_STATES
                or data.get("version") != 1 or not isinstance(data.get("generation"), str)):
            return None
        return data
    except (OSError, ValueError, UnicodeError, TypeError):
        return None


def upgrade_status_message(status, current_version):
    """Translate a persisted result without claiming success that was not observed."""
    if not status:
        return ""
    state = status["state"]
    version = str(current_version or "").lstrip("vV")
    tag = str(status.get("tag") or "").lstrip("vV")
    if state in {"waiting", "replaced"} and tag and tag == version:
        # The running build matches the requested release.
        return ""
    if state == "confirmed":
        return ""
    if state == "unconfirmed":
        if status.get("detail") == "installer":
            return "上次安装更新未确认启动。请核对当前版本，必要时重新运行安装包。"
        name = status.get("detail")
        if not isinstance(name, str) or not re.fullmatch(r"[\w .()\[\]&-]{1,215}\.[0-9a-f]{32}\.backup", name):
            name = "*.backup"
        return f"上次便携更新未确认启动。请核对当前版本，程序目录中的备份为 {name}。"
    if state == "waiting":
        return "上次更新仍在等待或未能确认，请核对当前版本后再试。"
    if state == "replaced":
        return "上次更新已替换程序，但启动结果未能确认。若当前运行正常可继续使用。"
    if state == "failed" and status.get("detail") == "rollback-launch-failed":
        return "上次更新已恢复原程序文件，但未能自动启动。可在「设置」中重新检查更新。"
    if state == "rolled-back":
        return "上次便携版更新失败，已自动恢复原版本。可在「设置」中重新检查更新。"
    return "上次更新失败，已保留原程序。请重新检查更新后再试。"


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
    return r"""param([int]$PidToWait, [string]$Installer, [string]$Target, [string]$ExpectedSha256, [string]$OriginalSha256, [string]$StatePath, [string]$Generation, [string]$Tag)
$ErrorActionPreference = 'Stop'
$ScriptDigest = $env:FLCLASHMONITOR_SCRIPT_SHA256
$env:FLCLASHMONITOR_SCRIPT_SHA256 = $null
$Download = $env:FLCLASHMONITOR_DOWNLOAD
$env:FLCLASHMONITOR_DOWNLOAD = $null
function Write-UpgradeState([string]$State, [string]$Detail = '') {
  if (-not $StatePath) { return }
  try {
    $Record = [ordered]@{
      version = 1
      state = $State
      generation = $Generation
      target = $Target
      tag = $Tag
      detail = $Detail
      updated = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    }
    $Tmp = $StatePath + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
      $Record | ConvertTo-Json -Compress | Set-Content -LiteralPath $Tmp -Encoding UTF8
      Move-Item -LiteralPath $Tmp -Destination $StatePath -Force
    } finally {
      Remove-Item -LiteralPath $Tmp -Force -ErrorAction SilentlyContinue
    }
  } catch {}
}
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
function Test-SameUpgradeMetadata([string]$First, [string]$Second) {
  # A restricted Windows token may be able to rename the two files but
  # unable to reapply an identical inherited DACL. Never drop custom ACLs,
  # attributes or named streams to make a replacement succeed.
  if ([IO.Path]::GetDirectoryName($First) -cne [IO.Path]::GetDirectoryName($Second)) { return $false }
  $Sections = [System.Security.AccessControl.AccessControlSections]'Access, Owner, Group'
  $Descriptor = $null
  foreach ($Path in @($First, $Second)) {
    $Item = Get-Item -LiteralPath $Path -Force
    if ($Item.LinkType -or $Item.Attributes -notin 'Normal', 'Archive') { return $false }
    $Streams = @(Get-Item -LiteralPath $Path -Stream * -Force)
    if ($Streams.Count -ne 1 -or $Streams[0].Stream -cne ':$DATA') { return $false }
    $Acl = [System.IO.File]::GetAccessControl($Path, $Sections)
    if ($Acl.AreAccessRulesProtected -or
        $Acl.GetAccessRules($true, $false, [System.Security.Principal.SecurityIdentifier]).Count) { return $false }
    $Sddl = $Acl.GetSecurityDescriptorSddlForm($Sections)
    if ($Descriptor -and $Descriptor -cne $Sddl) { return $false }
    $Descriptor = $Sddl
  }
  return $true
}
if ($StatePath -and ($Generation -cnotmatch '^[0-9a-f]{32}$' -or $Tag -notmatch '^v?[0-9]+(\.[0-9]+){1,3}$')) {
  exit 6
}
Write-UpgradeState 'waiting'
for ($i = 0; $i -lt 240; $i++) {
  if (-not (Get-Process -Id $PidToWait -ErrorAction SilentlyContinue)) { break }
  Start-Sleep -Milliseconds 250
}
if (Get-Process -Id $PidToWait -ErrorAction SilentlyContinue) {
  Write-UpgradeState 'failed'
  exit 2
}
if (-not (Test-MonitorBinary $Target $OriginalSha256)) {
  Write-UpgradeState 'failed'
  exit 4
}
$TempFile = $Target + '.' + [guid]::NewGuid().ToString('N') + '.new'
$Backup = $Target + '.' + [guid]::NewGuid().ToString('N') + '.backup'
$Replaced = $false
$LaunchFailed = $false
$Directory = Split-Path -Parent $Target
try {
  Copy-Item -LiteralPath $Installer -Destination $TempFile
  if (-not (Test-MonitorBinary $TempFile $ExpectedSha256)) { throw 'Digest mismatch' }
  function Invoke-MonitorReplace($Source, $Destination, $Prior, $SourceDigest, $DestinationDigest) {
    try {
      [System.IO.File]::Replace($Source, $Destination, $Prior)
    } catch {
      if (($_.Exception.GetBaseException().HResult -band 65535) -ne 5 -or
          [System.IO.File]::Exists($Prior) -or
          -not (Test-SameUpgradeMetadata $Source $Destination) -or
          -not (Test-MonitorBinary $Source $SourceDigest) -or
          -not (Test-MonitorBinary $Destination $DestinationDigest)) { throw }
      [System.IO.File]::Replace($Source, $Destination, $Prior, $true)
    }
  }
  # The one-file bootloader can outlive its Python child while cleaning up.
  for ($attempt = 0; $attempt -lt 40; $attempt++) {
    if (-not (Test-MonitorBinary $Target $OriginalSha256)) { throw 'Target changed' }
    try {
      Invoke-MonitorReplace $TempFile $Target $Backup $ExpectedSha256 $OriginalSha256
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
  if (-not (Test-MonitorBinary $Backup $OriginalSha256)) { throw 'Unexpected backup' }
  if ($StatePath) {
    Write-UpgradeState 'unconfirmed' ([System.IO.Path]::GetFileName($Backup))
    $env:FLCLASHMONITOR_UPGRADE = $Generation
  }
  try {
    $Process = Start-Process -FilePath $Target -WorkingDirectory $Directory -WindowStyle Hidden -PassThru
  } catch {
    $LaunchFailed = $true
    throw
  }
  # A live process, missing acknowledgement or unreadable exit status is not
  # evidence of failure. Never replace its executable on that basis.
  if ($Process.WaitForExit(3500) -and $null -ne $Process.ExitCode -and $Process.ExitCode -ne 0) {
    $LaunchFailed = $true
    throw 'Startup failed'
  }
} catch {
  if ($Replaced) {
    if (-not $LaunchFailed) { exit 5 }
    if ($StatePath) {
      # A later attempt or the new app may already have confirmed this launch.
      try { $State = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json }
      catch { exit 5 }
      if ($State.generation -cne $Generation -or $State.state -cne 'unconfirmed' -or
          $State.target -ne $Target -or $State.detail -cne [System.IO.Path]::GetFileName($Backup)) { exit 5 }
    }
    if (-not (Test-MonitorBinary $Backup $OriginalSha256) -or
        -not (Test-MonitorBinary $Target $ExpectedSha256)) {
      exit 5
    }
    try { Invoke-MonitorReplace $Backup $Target $TempFile $OriginalSha256 $ExpectedSha256 }
    catch { exit 5 }
  }
  if (Test-MonitorBinary $Target $OriginalSha256) {
    $env:FLCLASHMONITOR_UPGRADE = $null
    Write-UpgradeState 'rolled-back'
    try {
      Start-Process -FilePath $Target -ArgumentList '--update-rolled-back' -WorkingDirectory $Directory -WindowStyle Hidden
    } catch {
      Write-UpgradeState 'failed' 'rollback-launch-failed'
    }
  } else {
    Write-UpgradeState 'failed'
  }
  exit 3
} finally {
  Remove-Item -LiteralPath $TempFile -Force -ErrorAction SilentlyContinue
}
# Only clean files created by this generation in the monitor's download directory.
if ($StatePath -and $env:LOCALAPPDATA -and $ScriptDigest -cmatch '^[0-9a-f]{64}$') {
  try {
    $CacheItem = Get-Item -LiteralPath ([System.IO.Path]::Combine($env:LOCALAPPDATA, 'FlClashMonitor', 'updates')) -Force
    if (-not ($CacheItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
      $Cache = $CacheItem.FullName
      $OwnedScript = [System.IO.Path]::Combine($Cache, 'flclash_upgrade_' + $Generation + '.ps1')
      $ScriptItem = Get-Item -LiteralPath $OwnedScript -Force -ErrorAction SilentlyContinue
      if ($ScriptItem -and -not ($ScriptItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -and
          $PSCommandPath -eq $OwnedScript -and (Test-MonitorBinary $OwnedScript $ScriptDigest)) {
        $InstItem = if ($Installer) { Get-Item -LiteralPath $Installer -Force -ErrorAction SilentlyContinue } else { $null }
        $DownItem = if ($Download) { Get-Item -LiteralPath $Download -Force -ErrorAction SilentlyContinue } else { $null }
        $TargetItem = if ($Target) { Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue } else { $null }
        $TargetPath = if ($TargetItem) { $TargetItem.FullName } else { $Target }
        if ($InstItem -and $DownItem -and
            -not ($InstItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -and
            $InstItem.FullName -eq $DownItem.FullName -and
            [System.IO.Path]::GetDirectoryName($InstItem.FullName) -eq $Cache -and
            $InstItem.Name -cmatch '^flclash-update-[0-9a-f]{32}\.exe$' -and
            $InstItem.FullName -ne $TargetPath -and (Test-MonitorBinary $InstItem.FullName $ExpectedSha256)) {
          [System.IO.File]::Delete($InstItem.FullName)
        }
        if (Test-MonitorBinary $OwnedScript $ScriptDigest) { [System.IO.File]::Delete($OwnedScript) }
      }
    }
  } catch {
    # Cleanup failures must not change the launch result or touch the backup.
  }
}
"""
