"""Validated, atomic settings storage. No controller or UI side effects."""

from dataclasses import asdict, fields, replace
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile

from monitor import Settings, load_settings, validated, validate_route_domains


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _encode(settings):
    values = asdict(validated(settings))
    extra = values.pop("extra")
    # Never let an extension field override a known value, even after migration.
    payload = {**extra, **values}
    collisions = {key: value for key, value in extra.items() if key in values}
    if collisions:
        payload["extra"] = collisions
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def decode_config(data, *, for_restore=False):
    try:
        raw = json.loads(data.decode("utf-8-sig"))
        if for_restore and (not isinstance(raw, dict) or
                            not any(f.name in raw for f in fields(Settings) if f.name != "extra")):
            raise ValueError("文件中没有可识别的监控设置")
        return load_settings(raw)
    except (RecursionError, OverflowError, TypeError, AttributeError) as exc:
        raise ValueError("配置结构无效，请检查备份文件") from exc


def write_config_json(path, settings):
    encoded = _encode(settings)
    if path.exists():
        try:
            previous = path.read_bytes()
            decode_config(previous)
        except (ValueError, OSError) as exc:
            raise ValueError("现有配置损坏，已停止覆盖并保留原文件。可在设置中恢复 config.backup.json。") from exc
        if encoded == previous:
            return
        atomic_write(path.with_suffix(".backup.json"), previous)
    atomic_write(path, encoded)


def restore_candidate(current, data):
    candidate = decode_config(data, for_restore=True)
    exclusions = tuple(dict.fromkeys((*candidate.domestic_domain_exclusions,
                                      *current.domestic_domain_exclusions)))
    domains = tuple(domain for domain in candidate.domestic_domains if domain not in exclusions)
    # History of deployed rules belongs to the running installation, never to a backup.
    return validate_route_domains(validated(replace(
        candidate, domestic_domains=domains, domestic_domain_exclusions=exclusions,
        domestic_probe_domains=tuple(d for d in candidate.domestic_probe_domains if d in domains),
        applied_domestic_domains=current.applied_domestic_domains,
        domestic_rules_verified=False,
        extra={**current.extra, **candidate.extra},
    )))


def install_backup(path, current, candidate):
    """Only for a confirmed restore. Preserve even unreadable bytes and the last good backup."""
    encoded = _encode(candidate)
    decode_config(encoded, for_restore=True)
    previous = path.read_bytes() if path.exists() else _encode(current)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    archive = path.with_name(f"config.pre-restore-{stamp}.json")
    if archive.exists():
        raise ValueError("备份文件已存在，请重试")
    atomic_write(archive, previous)
    atomic_write(path, encoded)
    return archive
