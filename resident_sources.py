"""Opt-in cross-profile File sources for FlClash.

Each recipient owns its snapshot and original script association.  Selection
is by FlClash profile id, never a caption or a remembered node name.  The
catalog is derived from verified managed wrappers, not a second preferences DB.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import sqlite3
import time

import classic_multisub as multi
from file_ops import atomic_write, file_revision, retry_if_busy, unlink_verified


@dataclass(frozen=True)
class Recipient:
    profile: int
    mode: str
    sid: int | None
    schema: int
    digest: bytes = field(default=b"", repr=False)
    ready: bool = True
    local: tuple = ()
    pins: tuple = ()
    installed: bool = False
    changed: bool = False
    local_pending: bool = False
    snapshot_owner: int | None = None
    unknown_pins: bool = False

    def detach_for(self, pins):
        # A sole pin may become the active main. It still needs its own
        # dedicated routes, even though it must never import itself.
        return self.installed and not self.local and not pins

    def participates(self, pins):
        return self.detach_for(pins) or bool(self.ready and (self.pins or pins))


@dataclass(frozen=True)
class Catalog:
    recipients: tuple[Recipient, ...]
    pins: tuple
    local: tuple
    pending: bool
    local_pending: bool = False
    repair_first: bool = False

    def needs_sync(self, local, pins):
        if set(pins) != set(self.pins):
            return True
        if not self.pending:
            return False
        # Two missing ordinary copies must not make each main wait for the
        # other. Only the active main can confirm a replacement for its copy.
        if self.repair_first:
            return False
        # A new main that has not inherited the pins yet can wait for a
        # separate confirmation. A changed pin or a broken pin copy cannot.
        if self.local_pending or set(local) != set(self.local):
            return any(r.ready and (r.changed or (r.pins and set(r.pins) != set(pins)))
                       for r in self.recipients)
        return True


@dataclass(frozen=True)
class Change:
    catalog: Catalog
    profiles: tuple = field(repr=False)
    local: tuple
    pins: tuple
    note: str = field(repr=False)

    @property
    def synchronize(self):
        return self.catalog.needs_sync(self.local, self.pins)

    def check_plan(self, plan, profile):
        if (not self.catalog.recipients or self.catalog.recipients[0].profile != profile
                or plan.extra_profile_ids != self.extras(profile, self.local)):
            raise ValueError("主配置与常驻订阅预览不一致，请刷新后重新选择。")

    def keep_automatic(self, state, plan):
        """A refresh alone is not an explicit decision to keep a new override."""
        current = self.catalog.recipients[0]
        return (current.installed and not self.local and not current.local
                and (not state.private_count or (state.keep_private, state.flatten_private)
                      == (plan.keep_private, plan.flatten_private)))

    def extras(self, owner, local):
        return tuple(dict.fromkeys(i for i in (*local, *self.pins) if i != owner))

    def mark(self, payload, local, *, installed=False):
        if self.pins:
            payload.update(residentIds=list(self.pins), localIds=list(local),
                           residentDigests={str(p.identity):p.nodes_digest or p.digest.hex() for p in self.profiles
                                            if p.identity in self.pins})
            if installed:
                payload["residentOnly"] = True
        return payload

    def verify(self, root, db, profile):
        state = multi.read_state(root, db, profile)
        before, after = self.profiles, state.profiles
        # Keep checking all wrapper identities below. A download for a new
        # unmanaged main cannot change the files touched by an unpin operation.
        involved = {profile, *self.local, *self.pins}
        if self.synchronize:
            involved.update(self.catalog.pins)
            involved.update(r.profile for r in self.catalog.recipients[1:] if r.participates(self.pins))
        before = tuple(p for p in before if p.identity in involved)
        after = tuple(p for p in after if p.identity in involved)
        if (after != before or inspect_catalog(root, db, state) != self.catalog
                or self.catalog.recipients[0].profile != profile):
            raise ValueError("主订阅、附加来源或覆写已变化，请刷新后重新确认常驻订阅。")
        # Validate even when the plan is supplied outside the Tk form.
        state.selected_profiles(self.local)
        if len(set(self.pins)) != len(self.pins) or not all(
                multi._valid_id(i) and any(p.identity == i and p.node_count for p in self.profiles)
                for i in self.pins):
            raise ValueError("常驻订阅不可用，请刷新后重新选择。")
        return state


def _ids(payload, key):
    return multi._ids({"profileIds": payload.get(key, [])})


def _unavailable(root, db, state):
    """An inaccessible predecessor does not mean the wrapper has no pins."""
    import flclash_setup as setup
    _, mode, sid, schema = state
    linked = setup.active_script_id(mode, sid, schema)
    unknown = False
    if linked is not None:
        try:
            row = db.execute("SELECT label FROM scripts WHERE id=?", (linked,)).fetchone()
            unknown = bool(row and row[0] in (setup.LABEL, *setup.LEGACY_LABELS))
            source = multi.read_script(root, linked)
            if source.startswith(setup.MARKER):
                unknown = True
                payload = multi.extract_multisub_marker(source) or {}
                if setup.managed_copy_unchanged(source) and not _ids(payload, "residentIds"):
                    unknown = False
        except (OSError, ValueError):
            pass
        except sqlite3.Error:
            unknown = True
    return Recipient(*state, ready=False, unknown_pins=unknown)


def _recipient(root, db, row, schema, profile, profiles, *, current=False):
    import flclash_setup as setup
    pid = profile.identity
    mode, sid = row
    state = (pid, mode, sid, schema)
    if mode not in ("script", "standard"):
        return Recipient(*state, ready=False)
    try:
        linked = setup.active_script_id(mode, sid, schema)
        if linked is None:
            return Recipient(*state, ready=profile.available and mode == "standard")
        # inspect_profile rejects shared managed scripts in normal mode. Its
        # restore path permits detaching one reference, which a batch must not do.
        if not profile.available and db.execute("SELECT 1 FROM profiles WHERE script_id=? AND id<>?",
                                                (linked, pid)).fetchone():
            return _unavailable(root, db, state)
        # Even if the airport file is gone we can still see a verified pin,
        # and safely detach an unedited wrapper without parsing that file.
        baseline, previous = setup.inspect_profile(db, root, state, restore=not profile.available)
        source = multi.read_script(root, linked)
        digest = multi.script_revision(source, previous)
        if baseline is None:
            return Recipient(*state, digest, ready=profile.available)
        if not setup.managed_copy_unchanged(source):
            return _unavailable(root, db, state)
        # Only the active main gets a fresh template. In-place edits must
        # have a slot in our wrapper, never just in the user's chained JS.
        if not current and multi.START not in source.partition("\nconst monitorPrevious = (() => {")[0]:
            return Recipient(*state, digest, ready=False)
        payload = multi.extract_multisub_marker(source) or {}
        multi.validate_mounts(root, payload, profile=pid)
        pins = _ids(payload, "residentIds")
        local = _ids(payload, "localIds") if pins else multi._ids(payload)
        if pid in local or set(multi._ids(payload)) != (set(local) | set(pins)) - {pid}:
            raise ValueError("常驻记录与附加订阅不符。")
        digests = payload.get("residentDigests", {})
        # Older wrappers stored the raw file hash. Honour it until that file
        # changes, then migrate when the user next confirms a refreshed copy.
        changed = any(not isinstance(digests, dict) or key not in profiles or not profiles[key].node_count
                      or digests.get(str(key)) not in (profiles[key].digest.hex(),
                                                      profiles[key].nodes_digest or profiles[key].digest.hex())
                      for key in pins)
        if pins and not changed:
            try:
                # An ordinary File belongs to just this main. Its loss must
                # not trigger a rebuild of every main that shares a pin.
                changed = any(multi._existing(root, key, payload.get("snapshotOwner")) is None
                              for key in pins if key != pid)
            except (OSError, ValueError):
                # Flag a broken copy even when the source file itself did not
                # change. stage_multisub will refuse to replace a foreign file.
                changed = True
        ordinary = set(local) - set(pins)
        local_pending = current and profile.available and multi.local_snapshots_changed(
            root, profile, profiles, payload, ordinary)
        return Recipient(*state, digest, profile.available, local, pins,
                         payload.get("residentOnly") is True, changed, local_pending,
                         snapshot_owner=payload.get("snapshotOwner"))
    except (ValueError, OSError, sqlite3.Error, setup.SetupError):
        # An unrelated broken script must not disable normal per-profile use.
        return _unavailable(root, db, state)


def _cannot_keep_local(root, recipients):
    """Only consulted when a local repair and a pin update are both pending."""
    try:
        return any(multi._existing(root, key, r.snapshot_owner) is None
                   for r in recipients if r.ready for key in r.local if key not in r.pins)
    except (ValueError, OSError):
        return True  # Including a user replacement, which we must not adopt or overwrite.


def inspect_catalog(root, db, state):
    schema = db.execute("PRAGMA user_version").fetchone()[0]
    cols = {row[1] for row in db.execute("PRAGMA table_info(profiles)")}
    if not {"extend_type", "script_id"}.issubset(cols):
        return None
    rows = {k: (mode, sid) for k, mode, sid in db.execute(
        "SELECT id,extend_type,script_id FROM profiles WHERE type IN ('file','url')")}
    profiles = {p.identity:p for p in state.profiles}
    ordered = sorted(profiles, key=lambda i: i != state.current_profile_id)
    recipients = tuple(_recipient(root, db, rows[i], schema, profiles[i], profiles,
                                  current=i == state.current_profile_id) for i in ordered)
    if not recipients:
        return None
    # A newly imported profile inherits a draft, never a silent write.
    pins = next((r.pins for r in recipients if r.pins), ())
    pending = bool(pins and any(r.ready and (set(r.pins) != set(pins) or r.changed)
                                for r in recipients))
    active = recipients[0]
    repair_first = active.local_pending and pending and _cannot_keep_local(root, recipients[1:])
    return Catalog(recipients, pins, active.local if active.ready else state.extra_profile_ids,
                   pending, active.local_pending, repair_first)


def make_change(state, local, pins):
    catalog = state.resident
    if not catalog or not catalog.recipients[0].ready:
        raise ValueError("请先核对当前主配置和覆写，再设置常驻订阅。")
    state.selected_profiles(local)
    if any(not multi._valid_id(k) for k in pins) or len(set(pins)) != len(pins):
        raise ValueError("请重新选择常驻订阅。")
    profiles = {p.identity:p for p in state.profiles}
    if any(k not in profiles or not profiles[k].node_count for k in pins):
        raise ValueError("常驻订阅暂时没有本地节点，请先更新或取消常驻。")
    # FlClash moves the active profile to the front of the chooser. Retain
    # the original order for existing pins when editing another main.
    pins = tuple(k for k in catalog.pins if k in pins) + tuple(k for k in pins if k not in catalog.pins)
    sync = catalog.needs_sync(local, pins)
    affected = catalog.recipients[1:] if sync else ()
    uncertain = [profiles[r.profile].name for r in affected if r.unknown_pins]
    if uncertain and set(catalog.pins) - set(pins):
        raise ValueError("、".join(uncertain) + " 的覆写暂时无法核对，请先恢复或检查原脚本再取消常驻。")
    blocked = [profiles[r.profile].name for r in affected if not r.ready and
               set(r.pins) - set(pins) and not r.detach_for(pins)]
    if blocked:
        raise ValueError("、".join(blocked) + " 仍有单独挂载，无法核对原规则。请先更新该订阅再取消常驻。")
    others = [profiles[r.profile].name for r in affected if r.ready and
              (r.pins or pins) and not r.detach_for(pins)]
    restored = [profiles[r.profile].name for r in affected if r.detach_for(pins)]
    excluded = [profiles[r.profile].name for r in affected if not r.ready and not r.detach_for(pins)]
    labels = "、".join(profiles[k].name for k in pins) or "无（取消常驻）"
    note = f"常驻订阅 · {labels}。"
    if pins:
        note += "常驻订阅作为主配置时也保留六路分流，不重复加载自身。"
    elif catalog.recipients[0].installed:
        note += "当前主配置保留六路分流。如需移除，请点「还原原覆写」。"
    if others:
        note += ("\n同时更新 " + "、".join(others) + " 的托管覆写和附加节点快照。"
                 "未配置的主订阅将一并启用六路分流，保留原脚本和各自的勾选。")
    if restored:
        note += ("\n恢复 " + "、".join(restored) + " 启用常驻前的配置。"
                 "这些主订阅将撤销常驻时自动添加的六路分流，恢复各自原来的覆写。")
    if not sync:
        note += "\n本次仅更新当前主配置。"
        if catalog.pending:
            note += "其他主配置的常驻订阅仍待同步。"
    if excluded:
        note += "\n本次不改动不可核验的配置 · " + "、".join(excluded) + "。"
    note += "\n原订阅文件保持不变。新增主订阅时可再次应用。"
    return Change(catalog, state.profiles, local, pins, note)


def preflight(root, plan, profile):
    from subscription_summary import _profile_reader
    if not getattr(plan, "resident", None):
        return
    with _profile_reader(root) as db:
        plan.resident.check_plan(plan, profile)
        plan.resident.verify(root, db, profile)


def _replace_marker(source, payload):
    """Preserve the other profile's exact managed rules, app selections and previous JS."""
    import flclash_setup as setup
    if not setup.managed_copy_unchanged(source):
        raise ValueError("另一主配置的托管脚本已变化，未覆盖。")
    outer, sep, user = source.partition("\nconst monitorPrevious = (() => {")
    updated = multi.inject_multisub_marker(outer, payload) + sep + user
    header, _, rest = updated.partition("\n")
    body = rest.partition("\n")[2]
    digest = hashlib.sha256((header + "\n" + body).encode()).hexdigest()
    return header + "\n" + setup.CONTENT_HASH + digest + "\n" + body


def cleanup(root, profile, keep=()):
    """A detached main must never remove another main's snapshot."""
    try:
        directory = multi._path(root, multi.DIRECTORY)
        files = tuple(directory.glob(f"sub_*_on_{profile}.yaml"))
    except (OSError, ValueError):
        return
    for path in files:
        try:
            pid = int(path.name.split("_")[1])
            if pid not in keep and path == multi._provider_file(root, pid, profile):
                revision = file_revision(path)
                expected = multi._existing(root, pid, profile)
                if expected is not None:
                    retry_if_busy(lambda: unlink_verified(path, revision, expected))
        except (ValueError, OSError):
            continue
    multi._remove_empty_directory(root)


class CommitConflict(RuntimeError):
    """The database may already be durable. Never enter the pre-commit undo path."""

    def __init__(self, committed):
        self.committed = committed
        super().__init__(("数据库已提交，但文件或数据库随后发生变化或无法核实。" if committed
                          else "数据库提交结果无法核实。") +
                         "已保留当前文件和备份，请核对订阅及覆写后再操作。")


def commit_checked(db, *batches):
    """A single SQLite commit with checks on both sides of its irreversible boundary."""
    version = db.execute("PRAGMA data_version").fetchone()
    for batch in batches:
        batch.check()
    try:
        db.commit()
    except Exception as exc:
        # An exception after COMMIT (e.g. a wrapper's cleanup) is not proof of failure.
        try:
            pending = db.in_transaction
        except Exception:
            pending = False
        if pending:
            raise
        raise CommitConflict(None) from exc
    try:
        for batch in batches:
            batch.check()
        if db.execute("PRAGMA data_version").fetchone() != version:
            raise OSError("数据库已被其他连接修改。")
    except Exception as exc:
        raise CommitConflict(True) from exc


class Batch(multi.LargeFileBatch):
    """All JS writes share the active profile's database transaction and File rollback."""
    def __init__(self, root):
        super().__init__()
        self.root = root
        self.retired = []
        self.backups = []
        self.keep = {}

    def _publish(self, path, data, **options):
        atomic_write(path, data, **options)

    def finish(self):
        import flclash_setup as setup
        for backup in self.backups:
            setup._discard_backup(backup)
        for sid, blob, revision in self.retired:
            try:
                path = multi._path(self.root, f"scripts/{sid}.js")
                retry_if_busy(lambda: unlink_verified(path, revision, blob))
            except (OSError, ValueError):
                continue
        for pid, keep in self.keep.items():
            cleanup(self.root, pid, keep)

    def _write(self, sid, old, source):
        path = multi._path(self.root, f"scripts/{sid}.js")
        self.write(path, old, source.encode("utf-8"))

    def apply(self, db, change, template, providers, active_script):
        import flclash_setup as setup
        if not change.synchronize:
            return
        root = self.root
        profiles = {p.identity: p for p in change.profiles}
        for row in change.catalog.recipients[1:]:
            pid = row.profile
            detach = row.detach_for(change.pins)
            if not row.participates(change.pins):
                continue
            current = (pid, row.mode, row.sid, row.schema)
            baseline, previous = setup.inspect_profile(db, root, current, restore=not row.ready)
            sid = row.sid
            old = None
            if baseline is not None:
                old = multi._read(multi._path(root, f"scripts/{sid}.js"))
                text = old.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
                if multi.script_revision(text, previous) != row.digest:
                    raise ValueError("另一份订阅的覆写已变化，请重新确认。")
            if detach:
                if baseline is None:
                    raise ValueError("无法核实该订阅的原覆写，请重新确认。")
                try:
                    _, backup = setup._sync_selections(db, root, current, text, "", None)
                except setup.SetupError as exc:
                    # A missing optional backup leaves the user's picks intact.
                    # Corruption, access failures and selection conflicts still abort.
                    if not isinstance(exc.__cause__, FileNotFoundError):
                        raise
                    backup = None
                if backup is not None:
                    self.backups.append(backup)
                db.execute("UPDATE profiles SET extend_type=?, script_id=? WHERE id=?", (*baseline, pid))
                if db.execute("DELETE FROM scripts WHERE id=? AND NOT EXISTS "
                              "(SELECT 1 FROM profiles WHERE script_id=?)", (sid, sid)).rowcount:
                    path = multi._path(root, f"scripts/{sid}.js")
                    self.retired.append((sid, old, self.watch(path, old)))
                self.keep[pid] = ()
                continue
            local = row.local
            ids = change.extras(pid, local)
            # This confirmation refreshes pins only. A recipient's ordinary
            # selections may still be using an older, independently loaded copy.
            refresh = tuple(key for key in ids if key in change.pins)
            prior = multi.extract_multisub_marker(text) if local and baseline is not None else None
            data = multi.read_state(root, db, pid, selected=refresh)
            if ((row.digest and row.digest != data.script_revision) or
                    any(profiles.get(p.identity) != p for p in data.profiles)):
                raise ValueError("其他订阅的节点或覆写已变化，请刷新后重新确认。")
            plan = data.make_plan(refresh, data.keep_private, data.flatten_private)
            payload = multi.stage_multisub(root, data, plan, providers, scoped=True, prior_mounts=prior)
            if tuple(payload["profileIds"]) != ids:
                raise ValueError("原有挂载与确认的订阅不符，请刷新后重试。")
            change.mark(payload, local, installed=baseline is None or row.installed)
            multi.validate_mounts(root, payload, profile=pid)
            self.keep[pid] = ids
            if baseline is not None:
                source = _replace_marker(text, payload)
                self._write(sid, old, source)
                db.execute("UPDATE scripts SET last_update_time=? WHERE id=?", (int(time.time()), sid))
                continue
            if setup.legacy_route_template(previous):
                setup._check_legacy_input(multi._read(multi._path(root, f"profiles/{pid}.yaml")))
            body = multi.inject_multisub_marker(template, payload)
            source = setup.merged_script(pid, row.mode, row.sid, previous, body)
            sid = time.time_ns() // 1000
            while sid == active_script or multi._path(root, f"scripts/{sid}.js").exists() or db.execute(
                    "SELECT 1 FROM scripts WHERE id=?", (sid,)).fetchone():
                sid += 1
            self._write(sid, None, source)
            db.execute("INSERT INTO scripts (id,label,last_update_time) VALUES (?,?,?)",
                       (sid, setup.LABEL, int(time.time())))
            db.execute("UPDATE profiles SET extend_type='script',script_id=? WHERE id=?", (sid, pid))
