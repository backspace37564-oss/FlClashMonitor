"""Validated, atomic settings storage. No controller or UI side effects."""

from contextlib import contextmanager
import copy
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import NamedTuple

from file_ops import atomic_write, retry_if_busy
from monitor import MODES, Settings, load_settings, normalize_cooldowns, validated, validate_route_domains


class ConfigConflictError(OSError):
    """The caller must reload the settings before retrying a change."""


@dataclass(frozen=True, slots=True)
class ConfigRevision:
    """Exact file content identity. Metadata is only a polling shortcut."""
    _digest: bytes | None = field(repr=False)
    _stamp: tuple | None = field(default=None, repr=False, compare=False)

    @property
    def exists(self):
        return self._digest is not None


class ConfigSnapshot(NamedTuple):
    settings: Settings
    revision: ConfigRevision

    def __repr__(self):
        return f"ConfigSnapshot(exists={self.revision.exists})"


_MISSING = ConfigRevision(None)
_UNGUARDED = object()
_CONFLICT = "磁盘配置已发生变化，请重新读取配置后再试。"
_BUSY = "另一进程正在保存配置，请重新读取配置后再试。"


def _stat_key(path):
    info = retry_if_busy(path.stat)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_disk(path, cached=None):
    # Never pair bytes from an old file with the replacement's stat key.
    try:
        for _ in range(3):
            try:
                stamp = _stat_key(path)
            except FileNotFoundError:
                return None, _MISSING
            if cached is not None and cached._stamp == stamp:
                return None, cached
            try:
                data = retry_if_busy(path.read_bytes)
                if _stat_key(path) == stamp and len(data) == stamp[2]:
                    return data, ConfigRevision(sha256(data).digest(), stamp)
            except FileNotFoundError:
                continue
    except OSError as exc:
        raise OSError("现有配置暂时无法读取，未覆盖文件。请检查文件占用或读取权限。") from exc
    raise ConfigConflictError(_CONFLICT)


def config_revision(path, cached=None, *, force=False):
    """Poll with a previous revision. Force a fresh digest before acting on policy.

    Invalid JSON still has a revision so a confirmed restore can guard it.
    Only a missing file yields exists=False. I/O failures propagate.
    """
    return _read_disk(Path(path), None if force else cached)[1]


def _decode_existing(data):
    try:
        return decode_config(data)
    except ValueError:
        # Validation errors can quote user input. Keep them out of the error chain.
        pass
    raise ValueError("现有配置损坏，已停止覆盖并保留原文件。可在设置中恢复 config.backup.json。")


def read_config_snapshot(path):
    """Return (settings, revision) derived from one stable read, including first use."""
    data, revision = _read_disk(Path(path))
    try:
        return ConfigSnapshot(Settings() if data is None else _decode_existing(data), revision)
    except ValueError as exc:
        exc.revision = revision
        raise


def _lock_path(path):
    return path.with_name(f".{path.name}.lock")


def write_user_export(path, config, data):
    """Keep support files and manual backups away from the monitor's live data."""
    target = Path(path).resolve()
    protected = (config, config.with_suffix(".backup.json"), config.with_name("quality_history.json"),
                 _lock_path(config))
    for item in protected:
        if target == item.resolve() or (target.exists() and item.exists() and target.samefile(item)):
            raise ValueError("这是监控器正在使用的文件，请选择其他文件")
    if target.parent == config.parent.resolve() and target.name.lower().startswith("config.pre-restore-"):
        raise ValueError("这是配置恢复前的存档，请选择其他文件")
    atomic_write(target, data)


def export_settings(path, config, settings):
    write_user_export(path, config, _encode(settings))


def _encode(settings):
    values = asdict(validated(settings))
    extra = values.pop("extra")
    # Never let an extension field override a known value, even after migration.
    payload = {**extra, **values}
    collisions = {key: value for key, value in extra.items() if key in values or key == "extra"}
    if collisions:
        payload["extra"] = collisions
    try:
        return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    except UnicodeEncodeError:
        pass
    raise ValueError("配置中含无效的 Unicode 字符，请检查设置。")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("配置中有重复的字段名，请检查文件")
        result[key] = value
    return result


def _merge_backup(current, raw):
    """Fill fields missing from older exports without moving credentials or regions."""
    base = asdict(current)
    merged = {**base, **raw}
    legacy_extra = raw.get("extra", {})
    if not isinstance(legacy_extra, dict):
        raise ValueError("扩展配置需为 JSON 对象")
    # asdict(current) already detached nested mutable extension values.
    # Incoming values belong to the newly decoded backup.
    merged["extra"] = {**base["extra"], **legacy_extra}
    # Modern exports serialize ordinary unknown extensions at the top level.
    # Do not let a current shadow value obscure an incoming top-level field.
    for key in raw.keys() - base.keys():
        merged["extra"].pop(key, None)
    # Only the incoming backup may migrate legacy presentation fields.
    for key in ("theme", "theme_mode", "view_mode", "reduce_motion", "hide_timeout"):
        if key not in raw and key in legacy_extra:
            merged[key] = legacy_extra[key]
            merged["extra"].pop(key, None)
    if "api" not in raw:
        merged["secret"] = current.secret
    elif raw["api"] != current.api and "secret" not in raw:
        merged["secret"] = ""
    if raw.get("group", current.group) != current.group and "regions" not in raw:
        merged["regions"] = ()
    if "domestic_domains" in raw and "domestic_defaults_version" not in raw:
        merged.pop("domestic_defaults_version", None)
    if "probe_panel_expanded" in raw and "probe_panel_schema" not in raw:
        merged.pop("probe_panel_schema", None)
    for key in ("route_bindings", "group_modes", "group_regions", "group_policies"):
        if not isinstance(merged[key], dict):
            raise ValueError(f"{key} 需为 JSON 对象")
        if key in raw:
            merged[key] = {**base[key], **raw[key]}
    # Older backups can contain both a focused policy and maps for other
    # selectors. Per-group fields take precedence over the focused defaults.
    legacy = {}
    focused = merged["group"]
    if isinstance(focused, str) and focused.strip():
        legacy[focused] = {key: raw[key] for key in ("regions", "interval", "threshold", "speed_delta")
                           if key in raw}
        if "regions" in raw and focused not in raw.get("group_regions", {}):
            merged["group_regions"][focused] = raw["regions"]
    for group, regions in raw.get("group_regions", {}).items():
        legacy.setdefault(group, {})["regions"] = regions
    for group, mode in raw.get("group_modes", {}).items():
        if mode in MODES:
            legacy.setdefault(group, {})["mode"] = mode

    # A backup must not borrow automatic write permission from a different
    # controller, or from a modern policy when importing its legacy equivalent.
    policies = merged["group_policies"]
    incoming = raw.get("group_policies", {})
    if isinstance(focused, str) and legacy.get(focused):
        policies.setdefault(focused, {})
    for group in policies:
        policy = incoming.get(group, {})
        if not isinstance(policy, dict):
            raise ValueError("策略组托管项需为具名 JSON 对象")
        if group in incoming or legacy.get(group) or merged["api"] != current.api:
            policies[group] = {**base["group_policies"].get(group, {}), **legacy.get(group, {}),
                               "auto_switch_enabled": False, **policy}
            if "pinned_node" in policy and "pinned_origin" not in policy:
                # A pin from an old backup has not proved its source identity.
                policies[group].pop("pinned_origin", None)
            if "awaiting_initial_regions" not in policy and (
                    "regions" in policy or "regions" in legacy.get(group, {}) or merged["api"] != current.api):
                policies[group].pop("awaiting_initial_regions", None)
            # Old backups never carried a separate, restorable multi-area choice.
            if ("previous_multi_regions" not in policy and
                    ({"mode", "regions"} & (policy.keys() | legacy.get(group, {}).keys())
                     or merged["api"] != current.api)):
                policies[group].pop("previous_multi_regions", None)
    return merged


def decode_config(data, *, for_restore=False, current=None):
    try:
        raw = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_object)
        if for_restore and (not isinstance(raw, dict) or
                            not any(f.name in raw for f in fields(Settings) if f.name != "extra")):
            raise ValueError("文件中没有可识别的监控设置")
        # Reject non-finite numbers and isolated surrogate code points even in
        # unknown fields. An unreadable previous file must never be overwritten.
        json.dumps(raw, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if for_restore and current is not None:
            raw = _merge_backup(current, raw)
        return load_settings(raw)
    except json.JSONDecodeError as exc:
        message = f"配置 JSON 格式无效（第 {exc.lineno} 行，第 {exc.colno} 列）"
    except UnicodeError:
        message = "配置编码无效，请使用 UTF-8"
    except (RecursionError, OverflowError, TypeError, AttributeError):
        message = "配置结构无效，请检查备份文件"
    # JSONDecodeError.doc and UnicodeError.object may contain the entire config.
    raise ValueError(message)


def _checked_disk(path, expected):
    data, revision = _read_disk(path)
    if expected is None:
        expected = _MISSING
    if expected is not _UNGUARDED and revision != expected:
        raise ConfigConflictError(_CONFLICT)
    return data, revision


@contextmanager
def _writer(path, revision):
    # Serialize cooperating writers across the final compare/replace gap.
    # An editor outside this protocol is still checked by atomic_write.
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            # Exclusive create, automatically removed on close or process exit.
            fd = os.open(_lock_path(path), os.O_CREAT | os.O_EXCL | os.O_TEMPORARY | os.O_RDWR, 0o600)
        else:
            fd = os.open(path.parent, os.O_RDONLY)
    except FileExistsError:
        raise ConfigConflictError(_BUSY) from None
    try:
        if os.name != "nt":
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ConfigConflictError(_BUSY) from None
        # Recheck under the lock before rotating any backup or archive.
        _checked_disk(path, revision)
        yield
    finally:
        os.close(fd)


def _publish(path, encoded, previous, expected):
    try:
        atomic_write(path, encoded, expected=previous)
    except OSError as exc:
        # Distinguish a concurrent edit during backup/staging from a disk error.
        if expected is not _UNGUARDED:
            if previous is None and isinstance(exc, FileExistsError):
                raise ConfigConflictError(_CONFLICT) from None
            _checked_disk(path, expected)
        raise
    # A later edit must never be adopted as the revision of our settings.
    try:
        data, revision = _read_disk(path)
        if data == encoded:
            return revision
    except OSError:
        pass  # The commit succeeded. Leave the stat cache empty for the next poll.
    return ConfigRevision(sha256(encoded).digest())


def write_config_json(path, settings, *, expected=_UNGUARDED):
    """Return the published revision. Omit expected for legacy writes, None for create-only."""
    path = Path(path)
    encoded = _encode(settings)
    previous, revision = _checked_disk(path, expected)
    if previous is not None:
        _decode_existing(previous)
        if encoded == previous:
            return revision
    with _writer(path, revision):
        if previous is not None:
            atomic_write(path.with_suffix(".backup.json"), previous)
        return _publish(path, encoded, previous, expected)


def restore_candidate(current, data):
    candidate = decode_config(data, for_restore=True, current=current)
    # Restoring an old file cannot end a newer service cooldown.
    cooldowns = dict(candidate.route_cooldowns)
    active = normalize_cooldowns(current.route_cooldowns)
    for slot, expiry in active.items():
        if not slot.endswith(":kind") and expiry >= cooldowns.get(slot, 0):
            cooldowns[slot] = expiry
            kind = slot + ":kind"
            cooldowns.pop(kind, None)
            if kind in active:
                cooldowns[kind] = active[kind]
    exclusions = tuple(dict.fromkeys((*candidate.domestic_domain_exclusions,
                                      *current.domestic_domain_exclusions)))
    domains = tuple(domain for domain in candidate.domestic_domains if domain not in exclusions)
    # History of deployed rules belongs to the running installation, never to a backup.
    return validate_route_domains(validated(replace(
        candidate, domestic_domains=domains, domestic_domain_exclusions=exclusions,
        # A backup cannot opt this machine into using a local GitHub account.
        use_github_cli=current.use_github_cli and candidate.update_repo == current.update_repo,
        domestic_probe_domains=tuple(d for d in candidate.domestic_probe_domains if d in domains),
        applied_domestic_domains=current.applied_domestic_domains,
        domestic_rules_verified=False,
        # Preserve newer local extensions on collision while keeping full deep-copy isolation.
        route_cooldowns=cooldowns, extra={**candidate.extra, **copy.deepcopy(current.extra)},
    )))


def install_backup(path, current, candidate, *, expected=_UNGUARDED, return_revision=False):
    """Archive even malformed bytes. Optionally return (archive, published revision)."""
    path = Path(path)
    encoded = _encode(candidate)
    decode_config(encoded, for_restore=True)
    previous, revision = _checked_disk(path, expected)
    with _writer(path, revision):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        archive = path.with_name(f"config.pre-restore-{stamp}.json")
        if archive.exists():
            raise ValueError("备份文件已存在，请重试")
        atomic_write(archive, previous if previous is not None else _encode(current), expected=None)
        revision = _publish(path, encoded, previous, expected)
        return (archive, revision) if return_revision else archive
