"""Pure guards for update downloads and portable upgrade scripts."""
from contextlib import contextmanager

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
UPGRADE_STATES = frozenset({"waiting", "replacing", "replaced", "rolled-back", "rolling-back",
                            "failed", "unconfirmed", "confirmed", "quarantined"})
PENDING_STATES = frozenset({"waiting", "replacing", "replaced", "unconfirmed", "rolling-back"})
UPGRADE_TIMEOUT = 24 * 3600
_TRANSITIONS = {
    "waiting": {"replacing", "replaced", "unconfirmed", "failed", "rolled-back"},
    "replacing": {"replaced", "unconfirmed", "rolled-back", "failed"},
    "replaced": {"unconfirmed", "rolled-back", "failed"},
    "unconfirmed": {"confirmed", "rolling-back", "failed"},
    "rolling-back": {"rolled-back", "failed"},
    "rolled-back": {"failed"},
}


class UpgradeConflict(OSError):
    """The durable generation or state no longer matches this actor."""


def upgrade_batch_path(path):
    # main.py consumes the short-lived notification at path. The rollback
    # process and the confirmation gate only trust this durable sibling.
    return Path(str(path) + ".batch")


@contextmanager
def _upgrade_lock(path):
    """Use the same one-byte range lock as the portable PowerShell worker."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            for attempt in range(100):
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt == 99:
                        raise
                    time.sleep(.02)
        else:
            import fcntl
            fcntl.lockf(stream, fcntl.LOCK_EX, 1)
        yield  # Closing the descriptor releases the lock even on failure.


def _record_at(path):
    from file_ops import checked_bytes
    try:
        raw = checked_bytes(path, 16384)
        if raw is None:
            return None
        data = json.loads(raw.decode("utf-8-sig"))
        if (isinstance(data, dict) and data.get("state") in UPGRADE_STATES
                and data.get("version") == 1 and isinstance(data.get("target"), str)
                and type(data.get("updated")) is int
                and re.fullmatch(r"[0-9a-f]{32}", data.get("generation", ""))):
            return data
    except (ValueError, TypeError, RecursionError):
        pass
    raise UpgradeConflict("更新批次记录损坏，请核对备份。")


def _put_record(path, record):
    from file_ops import atomic_write
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(raw) > 16384:
        raise ValueError("更新记录过长。")
    atomic_write(path, raw)


def _retired_generations(isolated):
    if not isolated:
        return set()
    seen = {isolated["generation"]}
    extra = isolated.get("retired_generations")
    if isinstance(extra, list):
        seen.update(g for g in extra if isinstance(g, str) and re.fullmatch(r"[0-9a-f]{32}", g))
    return seen


def _isolate(path, record, reason):
    # One bounded last-failure slot per installation, retaining a bounded set of
    # retired generations so an earlier quarantined batch cannot be resurrected.
    iso_path = Path(str(path) + ".isolated")
    try:
        prior = _record_at(iso_path)
    except UpgradeConflict:
        prior = None
    retired = []
    if prior:
        for gen in (*(prior.get("retired_generations") or ()), prior["generation"]):
            if isinstance(gen, str) and re.fullmatch(r"[0-9a-f]{32}", gen) and gen not in retired:
                retired.append(gen)
    if record["generation"] not in retired:
        retired.append(record["generation"])
    item = dict(record, state="quarantined", previous_state=record["state"],
                reason=reason, updated=int(time.time()), retired_generations=retired[-64:])
    _put_record(iso_path, item)
    return item


def _publish_batch(path, record):
    _put_record(upgrade_batch_path(path), record)
    try:
        _put_record(path, record)
    except OSError:
        pass  # A notification failure cannot reverse the state transition.
    return record


def quarantine_upgrade_batch(path, generation, state):
    """Explicitly retire a failed batch using the exact observed generation and state."""
    path = Path(path)
    with _upgrade_lock(path):
        old = _record_at(upgrade_batch_path(path)) or _record_at(path)
        if (not old or state not in PENDING_STATES or (old["generation"], old["state"]) != (generation, state)):
            raise UpgradeConflict("更新批次已变化，未隔离。")
        return _publish_batch(path, _isolate(path, old, "abandoned"))


def upgrade_status_path(executable):
    """Stable per-target status path outside the install directory."""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "FlClashMonitor" / "updates"
    key = hashlib.sha256(os.path.abspath(str(executable)).lower().encode("utf-16-le")).hexdigest()[:24]
    return base / f"upgrade-{key}.json"


def write_upgrade_status(path, state, generation, target, *, tag="", detail="",
                         expected_generation=None, expected_state=None):
    """Atomically advance a batch. The UI notification is a disposable projection."""
    if state not in UPGRADE_STATES:
        raise ValueError("更新状态无效。")
    if not re.fullmatch(r"[0-9a-f]{32}", str(generation or "")):
        raise ValueError("更新批次无效。")
    record = {"version": 1, "state": state, "generation": str(generation),
              "target": str(target), "tag": str(tag or ""), "detail": str(detail or ""),
              "updated": int(time.time())}
    path = Path(path)
    with _upgrade_lock(path):
        ledger = upgrade_batch_path(path)
        old = _record_at(ledger) or _record_at(path)
        if ((expected_generation is not None and (not old or old["generation"] != expected_generation))
                or (expected_state is not None and (not old or old["state"] != expected_state))):
            raise UpgradeConflict("更新批次或进度已变化，未覆盖。")
        # Quarantine is a separate, observed transition.
        if state == "quarantined":
            raise UpgradeConflict("请核对原批次后隔离。")
        if old and old["generation"] == generation:
            if (os.path.normcase(old["target"]) != os.path.normcase(str(target))
                    or old.get("tag", "") != record["tag"]):
                raise UpgradeConflict("目标程序或版本已变化。")
            if old["state"] == state and old.get("detail", "") == record["detail"]:
                return old
            if (state not in _TRANSITIONS.get(old["state"], ())
                    or (state == "confirmed" and old.get("detail", "") != record["detail"])):
                raise UpgradeConflict("更新批次状态已变化，未覆盖。")
        elif old:
            isolated = _record_at(Path(str(path) + ".isolated"))
            if (state != "waiting" or old["state"] in {"replacing", "rolling-back"}
                    or generation in _retired_generations(isolated)):
                raise UpgradeConflict("已有其他批次，未覆盖。")
            if old["state"] in PENDING_STATES:
                _isolate(path, old, "superseded")
        elif state not in {"waiting", "unconfirmed", "failed"}:
            raise UpgradeConflict("缺少原更新批次，未写入。")
        else:
            isolated = _record_at(Path(str(path) + ".isolated"))
            if generation in _retired_generations(isolated):
                raise UpgradeConflict("该更新批次已隔离，未重新激活。")
        return _publish_batch(path, record)


class _BatchStatus(dict):
    """Carry notification visibility outside the durable data and equality contract."""
    notification_path = None


def _consume_notification(status):
    """A stale reader may acknowledge only the exact durable state it saw."""
    path = getattr(status, 'notification_path', None)
    if path is None:
        return True
    try:
        with _upgrade_lock(path):
            if _record_at(upgrade_batch_path(path)) != status:
                return False
            receipt = Path(str(path) + ".seen")
            if _record_at(receipt) == status:
                return False
            _put_record(receipt, status)
    except OSError:
        # Failure to acknowledge is not evidence of a successful update.
        return True
    return True


def read_upgrade_status(path):
    """Migrate old pending notifications before the UI is allowed to consume them."""
    path = Path(path)
    ledger = upgrade_batch_path(path)
    try:
        if not ledger.exists() and not path.exists():
            return None
        with _upgrade_lock(path):
            data = _record_at(ledger)
            if data is None:
                data = _record_at(path)
                if data and data["state"] in PENDING_STATES:
                    _put_record(ledger, data)
            if data and data["state"] in PENDING_STATES:
                if time.time() - data["updated"] >= UPGRADE_TIMEOUT:
                    return _publish_batch(path, _isolate(path, data, "timeout"))
                result = _BatchStatus(data)
                result.notification_path = path
                return result
            # Terminal state is observable through the ledger after notification
            # consumption, without displaying the same warning at every launch.
            return data if path.exists() else None
    except (OSError, ValueError, TypeError):
        return None


def read_upgrade_batch(path):
    """Durable, read-only projection including consumed terminal results."""
    try:
        return _record_at(upgrade_batch_path(path))
    except OSError:
        return None


def upgrade_status_message(status, current_version):
    """Translate a persisted result without claiming success that was not observed."""
    if not status or not _consume_notification(status):
        return ""
    state = status["state"]
    if state == "quarantined":
        return "上次更新未完成，已隔离该批次。请核对程序版本和原备份，未自动替换程序。"
    if state in {"replacing", "rolling-back"}:
        return "上次更新仍在处理程序文件，请核对当前版本和备份。"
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
$BatchPath = $StatePath + '.batch'
$script:PriorState = 'waiting'
function Write-UpgradeState([string]$State, [string]$Detail = '') {
  if (-not $StatePath) { return }
  $Lock = [IO.File]::Open($StatePath + '.lock', 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
  try {
    for ($AttemptLock = 0; $AttemptLock -lt 100; $AttemptLock++) {
      try { $Lock.Lock(0, 1); break } catch {
        if ($AttemptLock -ge 99) { throw }
        Start-Sleep -Milliseconds 20
      }
    }
    $PriorPath = if ([IO.File]::Exists($BatchPath)) { $BatchPath } else { $StatePath }
    if ([IO.File]::Exists($PriorPath)) {
      $Prior = Get-Content -LiteralPath $PriorPath -Raw -Encoding UTF8 | ConvertFrom-Json
      if ($Prior.version -ne 1 -or $Prior.generation -cne $Generation -or
          $Prior.state -cne $script:PriorState -or $Prior.target -ne $Target -or
          $Prior.tag -cne $Tag) { throw 'Upgrade batch changed' }
      if ($State -eq 'rolling-back' -and $Prior.detail -cne $Detail) { throw 'Backup changed' }
    } elseif ($State -ne 'waiting') { throw 'Missing upgrade batch' }
    $Transitions = @{
      'waiting' = @('waiting','replacing','replaced','unconfirmed','failed','rolled-back')
      'replacing' = @('replaced','unconfirmed','rolled-back','failed')
      'replaced' = @('unconfirmed','rolled-back','failed')
      'unconfirmed' = @('confirmed','rolling-back','failed')
      'rolling-back' = @('rolled-back','failed')
      'rolled-back' = @('failed')
    }
    if ($State -cnotin $Transitions[$script:PriorState]) { throw 'Invalid transition' }
    $Record = [ordered]@{
      version = 1
      state = $State
      generation = $Generation
      target = $Target
      tag = $Tag
      detail = $Detail
      updated = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    }
    foreach ($Destination in @($BatchPath, $StatePath)) {
      $Tmp = $Destination + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
      try {
        $Record | ConvertTo-Json -Compress | Set-Content -LiteralPath $Tmp -Encoding UTF8
        if ([IO.File]::Exists($Destination)) { [IO.File]::Replace($Tmp, $Destination, [System.Management.Automation.Language.NullString]::Value) }
        else { [IO.File]::Move($Tmp, $Destination) }
      } catch {
        if ($Destination -eq $BatchPath) { throw }
      } finally {
        Remove-Item -LiteralPath $Tmp -Force -ErrorAction SilentlyContinue
      }
    }
    $script:PriorState = $State
  } finally {
    $Lock.Dispose()
  }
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
  Write-UpgradeState 'replacing'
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
      try { $State = Get-Content -LiteralPath $BatchPath -Raw -Encoding UTF8 | ConvertFrom-Json }
      catch { exit 5 }
      if ($State.generation -cne $Generation -or $State.state -cne 'unconfirmed' -or
          $State.target -ne $Target -or $State.detail -cne [System.IO.Path]::GetFileName($Backup)) { exit 5 }
    }
    if (-not (Test-MonitorBinary $Backup $OriginalSha256) -or
        -not (Test-MonitorBinary $Target $ExpectedSha256)) {
      exit 5
    }
    try {
      Write-UpgradeState 'rolling-back' ([System.IO.Path]::GetFileName($Backup))
      Invoke-MonitorReplace $Backup $Target $TempFile $OriginalSha256 $ExpectedSha256
    }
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
