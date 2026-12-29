"""Worker-side evidence for classic inline and managed File source ordering."""
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import re
import sqlite3
import threading

import flclash_runtime

# lru_cache alone allows simultaneous misses to parse the same large file.
# Only workers use this lock. The panel consumes the already published scope.
scope_lock = threading.Lock()


def endpoint(settings):
    # Same key as classic_multisub.HydrationStatus.
    return hashlib.sha256(repr((settings.api, settings.secret)).encode()).digest()


def _protocol(value):
    kind = str(value).casefold().replace("-", "")
    return {"ss": "shadowsocks", "ssr": "shadowsocksr", "hy2": "hysteria2"}.get(kind, kind)


def _server(value):
    if not isinstance(value, str) or not value.strip():
        return None
    return hashlib.sha256(value.strip().casefold().encode()).digest()


def _inline_nodes(config):
    """Only real, unique inline proxies can explain an empty Mihomo provider."""
    import classic_multisub as multi
    rows = config.get("proxies")
    if not isinstance(rows, list):
        return {}
    seen = {row.get("name") for row in config.get("proxy-groups") or ()
            if isinstance(row, dict) and isinstance(row.get("name"), str)}
    nodes = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not multi.valid_snapshot_name(name) or name in multi._RESERVED:
            continue
        if name in seen:
            nodes.pop(name, None)
            continue
        seen.add(name)
        kind = _protocol(row.get("type"))
        server = _server(row.get("server"))
        port = row.get("port")
        if (not server or not multi.valid_snapshot_name(row.get("type")) or kind in multi._NON_FILE_NODES
                or "all" in row or row.get("provider-name") or row.get("provider")
                or not re.fullmatch(r"[0-9]{1,5}", str(port)) or not 0 < int(port) <= 65535):
            continue
        nodes[name] = (kind, server, str(port))
    return nodes


@dataclass(frozen=True, repr=False, eq=False)
class ClassicScope:
    profile: int
    endpoint: bytes
    revision: tuple = ()
    sources: tuple = ()
    inline: tuple = ()
    # None means at least one provider could not be checked for name collisions.
    # The dictionaries are shared with the worker cache, including non-resident Files.
    file_indexes: tuple | None = None
    origin_controller: tuple = ()
    runtime_digest: bytes = b""
    unavailable: frozenset = frozenset()

    def provenance(self):
        """Keep all file identities for authorization, including the runtime version."""
        return (self.profile, self.endpoint, self.revision, self.sources, self.inline,
                self.file_indexes, self.origin_controller, self.runtime_digest, self.unavailable)

    def semantic_key(self):
        # Only a verified digest can explain a new runtime file timestamp.
        # A changed Concord generation, controller or script is still significant.
        revision = self.revision
        if self.runtime_digest and len(revision) >= 5:
            runtime = revision[3]
            if isinstance(runtime, flclash_runtime.Accepted):
                runtime = (runtime.generation, runtime.digest, runtime.profile, runtime.script,
                           runtime.address, runtime.mixed_port, runtime.offset, runtime.length)
            else:
                runtime = self.runtime_digest
            revision = (*revision[:3], runtime, *revision[4:])
        return (self.profile, self.endpoint, revision, *self.provenance()[3:])

    def __eq__(self, other):
        # The selection origin carries only the profile number. Two worker
        # reads additionally fence the script, runtime config and snapshots.
        if type(other) is int:
            return self.profile == other
        if isinstance(other, ClassicScope):
            return self.provenance() == other.provenance()
        return NotImplemented

    def matches(self, settings, profile, origin):
        return (self.profile == profile and self.endpoint == endpoint(settings)
                and self.matches_origin(origin))

    def matches_origin(self, origin):
        if not origin:
            return True
        if not isinstance(origin, tuple) or len(origin) < 2 or self.profile != origin[1]:
            return False
        if self.origin_controller and (hasattr(origin, "api") or hasattr(origin, "secret_digest")):
            if self.origin_controller != (getattr(origin, "api", None), getattr(origin, "secret_digest", None)):
                return False
        return (not self.revision or not hasattr(origin, "selected")
                or len(origin) > 2 and origin[2] == self.revision[2][1:])

    def is_inline(self, name, row):
        # /proxies often omits server and port. In that case both local
        # documents must independently contain the very same endpoint.
        if (not self.inline or row.get("provider-name", "") != "" or row.get("provider")
                or "rw-source-id" in row or "rw-source-owner" in row or row.get("rw-source")
                or "all" in row or row.get("now")
                or row.get("name", name) != name):
            return False
        original, running = self.inline
        identity = original.get(name)
        if not identity or identity != running.get(name):
            return False
        # An omitted field carries less information than Mihomo's explicit "".
        # Never infer an inline owner from an unknown provider or a duplicate File name.
        if "provider-name" not in row and (
                self.file_indexes is None or any(name in nodes for nodes in self.file_indexes)):
            return False
        kind, server, port = identity
        return (_protocol(row.get("type")) == kind
                and ("server" not in row or _server(row["server"]) == server)
                and ("port" not in row or str(row["port"]) == port))

    def resident(self, provider, name, row):
        for label, pid, nodes in self.sources:
            if label != provider or name not in nodes:
                continue
            kind, server, port = nodes[name]
            if (_protocol(row.get("type")) != kind or "all" in row
                    or (row.get("server") and server and hash(str(row["server"])) != server)
                    or (row.get("port") and port and str(row["port"]) != port)):
                return None
            return pid


def _mounts(profile, payload):
    """Bind only explicit pins to the exact owner-specific paths, never list positions."""
    import classic_multisub as multi
    if (not multi._valid_id(payload.get("snapshotOwner")) or payload["snapshotOwner"] != profile
            or not payload.get("residentIds")):
        return ()
    pins = set(multi._ids({"profileIds": payload["residentIds"]}))
    paths = multi._provider_paths(payload)
    if not pins - {profile} <= set(paths.values()):
        raise ValueError("常驻订阅与附加来源不一致")
    if "localIds" in payload:
        local = set(multi._ids({"profileIds": payload["localIds"]}))
        if profile in local or (pins | local) - {profile} != set(paths.values()):
            raise ValueError("本地附加来源已变化")
    providers = payload["providers"]
    if len(providers) != len(paths) or {item["path"] for item in providers.values()} != set(paths):
        raise ValueError("常驻文件路径不一致")
    return tuple((label, paths[entry["path"]], entry["path"])
                 for label, entry in providers.items()
                 if paths[entry["path"]] in pins and entry.get("type") == "file" and not entry.get("filter"))


def _version(root, relative):
    import classic_multisub as multi
    from local_provider import stamp
    info = multi._path(root, relative).lstat()
    if info.st_nlink != 1 or info.st_size > multi.LIMIT:
        raise ValueError("来源文件无法核验")
    return stamp(info)


def _script_revision(root, profile):
    """Read the current DB link even on a warm hit: WAL writes can leave the database stamp intact."""
    import classic_multisub as multi
    import flclash_setup as setup
    from subscription_summary import _profile_reader
    multi.guard_store(root)
    with _profile_reader(root) as db:
        state = setup.open_profile(db, {"currentProfileId": profile})
        _, mode, sid, schema = state
        if not multi._valid_id(setup.active_script_id(mode, sid, schema)):
            return None
        row = db.execute("SELECT label FROM scripts WHERE id=?", (sid,)).fetchone()
        if not row or row[0] not in (setup.LABEL, *setup.LEGACY_LABELS):
            return None
    try:
        return state, _version(root, f"scripts/{sid}.js")
    except (OSError, ValueError):
        return None  # The profile itself was verified, the optional override was not.


@lru_cache(maxsize=4)
def _bindings(root, state, script_stamp):
    """Keep the existing managed-script validator authoritative on each revision."""
    import classic_multisub as multi
    active = multi._active_mounts(root, state[0])
    if not active:
        return ()
    if active[:2] != (state, script_stamp):
        raise ValueError("托管覆写已变化")
    payload = multi.extract_multisub_marker(multi.read_script(root, state[2])) or {}
    bindings = _mounts(state[0], payload)
    if any(active[2].get(label) != payload["providers"][label] for label, _, _ in bindings):
        raise ValueError("常驻来源已变化")
    # Local attachments can invalidate an inline name but cannot grant a resident key.
    # Use only the paths already checked by _active_mounts, never arbitrary runtime paths.
    pins = set(bindings)
    owner = payload.get("snapshotOwner")
    mounts = []
    for label, entry in active[2].items():
        path = entry.get("path")
        if path in active[3]:
            pid = active[3][path]
            mounts.append((label, pid, path, owner, (label, pid, path) in pins))
    return tuple(mounts)


@lru_cache(maxsize=4)
def _profile_index(root, profile, version):
    import classic_multisub as multi
    try:
        config = multi._config(multi._read(multi._path(root, f"profiles/{profile}.yaml")))
        original = config.get("proxy-providers", {})
    except ValueError:
        return None
    return (frozenset(original), _inline_nodes(config)) if isinstance(original, dict) else None


@lru_cache(maxsize=4)
def _runtime_index(root, profile, controller, version):
    import classic_multisub as multi
    from flclash_setup import separate_host_port
    from monitor import parse_yaml_controller
    try:
        runtime = flclash_runtime.read(root, version, profile=profile)
        config = multi._config(runtime)
        raw = runtime.decode("utf-8-sig")
        address = parse_yaml_controller(raw)
        host_port = None
        if address == ("", ""):
            # Cache only the shape. The active subscription's HostSettings
            # must still match on every hit, including a retry after rotation.
            host_port = separate_host_port(raw, config, version)
            if host_port is None:
                return None
        elif (isinstance(version, flclash_runtime.Accepted) or not address[0]
              or hashlib.sha256(repr(address).encode()).digest() != controller):
            return None
        providers = config.get("proxy-providers", {})
    except ValueError:
        return None
    if not isinstance(providers, dict):
        return None
    # Some old runtime exports omit the proxy list entirely. Distinguish
    # that from an explicit list with no matching inline endpoint.
    inline = _inline_nodes(config) if "proxies" in config else None
    if not providers:
        return {}, inline, 0, host_port, hashlib.sha256(runtime).digest()
    targets = Counter(root / entry["path"] for entry in providers.values()
                      if isinstance(entry, dict) and isinstance(entry.get("path"), str))
    directory = multi._path(root, f"profiles/providers/{profile}/proxies")
    files = {}
    for label, entry in providers.items():
        if (not isinstance(entry, dict) or entry.get("type") != "file"
                or entry.get("url") or entry.get("filter") or not isinstance(entry.get("path"), str)):
            continue
        override = entry.get("override") or {}
        if not isinstance(override, dict) or any(override.get(k) for k in (
                "additional-prefix", "additional-suffix", "proxy-name")):
            continue
        cache = root / entry["path"]
        if targets[cache] != 1:
            continue
        if cache.parent == directory and re.fullmatch(r"[0-9A-Fa-f]{32}", cache.name):
            files[label] = cache.relative_to(root).as_posix()
        elif entry["path"].startswith(f"./{multi.DIRECTORY}/"):
            files[label] = entry["path"]
    return files, inline, len(providers), host_port, hashlib.sha256(runtime).digest()


@lru_cache(maxsize=3)
def _profile_files(root, profile):
    # Retain only the current revision of each selected File. A fixed global
    # entry limit would cause every scan to miss when a selection exceeds it.
    return {}


def _snapshot(root, owner, pid):
    """One changed File must not force parsing every other approved YAML."""
    import classic_multisub as multi
    try:
        raw = multi._existing(root, pid, owner)
        if raw is None:
            raise FileNotFoundError()
        nodes = {}
        for row in multi._nodes(multi._config(raw)):
            if row["name"] in nodes:
                return None
            nodes[row["name"]] = (_protocol(row["type"]), hash(str(row["server"])) if row.get("server") else None,
                                  str(row.get("port") or ""))
        return (nodes, hashlib.sha256(raw).digest()) if nodes else None
    except ValueError:
        return None


def clear_cache():
    for cached in (_bindings, _profile_index, _runtime_index, _profile_files):
        cached.cache_clear()


def read_scope(root, settings, profile):
    """Worker only. A failed optional attribution preserves profile-local ordering."""
    import classic_multisub as multi
    controller = endpoint(settings)
    plain = ClassicScope(profile, controller)
    if not multi._valid_id(profile) or not multi._local_endpoint(settings):
        return plain
    try:
        script = _script_revision(root, profile)
        sid, script_stamp, bindings = None, None, ()
        if script:
            state, script_stamp = script
            sid = state[2]
            try:
                bindings = _bindings(root, state, script_stamp)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
                pass  # Never grant File priority from an invalid marker.
        main = _version(root, f"profiles/{profile}.yaml")
        runtime = flclash_runtime.revision(root)
        if isinstance(runtime, flclash_runtime.Accepted) and sid is not None and runtime.script != sid:
            return plain
        live = _runtime_index(root, profile, controller, runtime)
        if not live:
            return plain
        saved = _profile_index(root, profile, main)
        if not saved:
            return plain
        files, running, provider_count, host_port, runtime_digest = live
        running = running or {}
        original, configured = saved

        previous = _profile_files(root, profile)
        # A temporary name collision removes authority, not the parsed file.
        # Only a fresh match below can place a source in the returned scope.
        checked = {}
        sources, snapshots, expected, indexes = [], [], [], []
        unavailable = {label for label, *_ in bindings}
        for label, pid, path, owner, pinned in bindings:
            if not pinned and not (configured and running):
                continue
            key = (owner, pid)
            if key in previous:
                checked[key] = previous[key]
            cache = files.get(label)
            if label in original or not cache or (cache.startswith("./") and cache != path):
                continue
            try:
                version = _version(root, path[2:])
                old_version, proof, old_cache, old_digest = previous.get(key, (None, None, None, None))
                if version != old_version:
                    proof = _snapshot(root, owner, pid)
                checked[key] = (version, proof, None, None)
                if not proof:
                    continue
                nodes, digest = proof
                # The temporary link is normally absent. If a residual
                # cache exists, hash it only once per distinct revision.
                try:
                    residual = _version(root, cache) if cache != path else None
                except FileNotFoundError:
                    residual = None
                if residual:
                    cache_key = (cache, residual)
                    actual = (old_digest if cache_key == old_cache else
                              hashlib.sha256(multi._read(multi._path(root, cache))).digest())
                    checked[key] = (version, proof, cache_key, actual)
                    if actual != digest:
                        continue
                    expected.append((cache, residual))
                expected.append((path[2:], version))
                snapshots.append((pid, version, residual))
                indexes.append(nodes)
                unavailable.discard(label)
                if pinned:
                    sources.append((label, pid, nodes))
            except (OSError, ValueError):
                checked.pop(key, None)
                continue
        # Recheck the first source after the last (possibly slow) parse.
        if (all(_version(root, path) == version for path, version in expected)
                and (sid is None or script_stamp == _version(root, f"scripts/{sid}.js"))
                and main == _version(root, f"profiles/{profile}.yaml")
                and runtime == flclash_runtime.revision(root)):
            if host_port is not None:
                from flclash_setup import host_controller
                if host_controller(root, host_port, profile, runtime) != (settings.api, settings.secret):
                    return plain
            previous.clear()
            previous.update(checked)
            revision = (sid, script_stamp, main, runtime, tuple(snapshots))
            verified = tuple(indexes) if len(indexes) == provider_count else None
            origin_controller = settings.api, hashlib.sha256(settings.secret.encode("utf-8")).digest()
            return ClassicScope(profile, controller, revision, tuple(sources), (configured, running),
                                verified, origin_controller, runtime_digest, frozenset(unavailable))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        pass
    return plain
