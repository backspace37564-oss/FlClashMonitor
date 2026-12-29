"""Read mounted File snapshots for classic exit scans, never for library import."""
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
import sqlite3

import classic_multisub as multi
import flclash_runtime
import flclash_setup as setup
import resident_priority as evidence
from monitor import local_controller_port
from subscription_summary import _profile_id


_UNAVAILABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error)


@dataclass(frozen=True, repr=False)
class Managed:
    root: Path
    identity: int
    provider_name: str
    source: int
    owner: int | None
    revision: tuple
    version: tuple
    cache: str
    content: bytes
    signature: bytes
    nodes: dict = field(compare=False)
    aliases: dict = field(compare=False, default_factory=dict)

    def path(self, root):
        return multi._provider_file(root, self.source, self.owner)

    def matches(self, name, row, scope):
        if (name not in self.nodes or row.get('provider-name') != self.provider_name
                or 'all' in row or row.get('name', name) != name):
            return False
        if scope is not None:
            state, script, main, runtime, controller, _ = self.revision
            if (not isinstance(scope, evidence.ClassicScope) or scope.profile != self.identity
                    or scope.endpoint != controller or len(scope.revision) != 5
                    or scope.revision[:4] != (state[2], script, main, runtime)):
                return False
            if any(pid == self.source and version != self.version
                   for pid, version, _ in scope.revision[4]):
                return False
        kind, server, port = self.nodes[name]
        return ((not row.get('type') or evidence._protocol(row['type']) == kind)
                and (not row.get('server') or server == hash(str(row['server'])))
                and (not row.get('port') or port == str(row['port'])))

    def bytes(self, root):
        raw = multi._existing(root, self.source, self.owner)
        if not raw or hashlib.sha256(raw).digest() != self.content:
            raise ValueError('附加节点快照已变化。')
        self.check_cache(root)
        return raw

    def check_cache(self, root):
        # A residual rewritten cache is not an alternate source of authority.
        # Reject a different file even if its name and node count match.
        try:
            residual = multi._read(root / self.cache)
        except FileNotFoundError:
            return
        if hashlib.sha256(residual).digest() != self.content:
            raise ValueError('附加节点缓存与快照不一致。')


def _aliases(root, source, nodes):
    """Recover only disambiguations proven by the original subscription in snapshot order."""
    if not any(name.startswith('[') for name in nodes):
        return {}
    try:
        raw = multi._read(multi._path(root, f'profiles/{source}.yaml'))
        originals = list(multi._nodes(multi._config(raw)))
    except _UNAVAILABLE:
        return {}
    if len(originals) != len(nodes):
        return {}
    aliases = {}
    for original, (name, identity) in zip(originals, nodes.items()):
        base = original['name'].strip()
        if name == base:
            continue
        # A native "[HK] Tokyo" stays intact. A subscription may itself
        # have brackets in its title, or require a numbered collision suffix.
        if (not re.fullmatch(r'\[.+\] ' + re.escape(base) + r'(?: \([0-9]+\))?', name)
                or identity != (evidence._protocol(original['type'].strip()),
                                hash(str(original['server'])) if original.get('server') else None,
                                str(original.get('port') or ''))):
            return {}
        aliases[name] = base
    return aliases


def local_index(settings, opt, raw, runtime):
    """Index a main profile or an ordinary File once, keeping no raw node settings."""
    from standalone.flcache import FileSnapshot
    config = multi._config(raw)
    nodes = evidence._inline_nodes(config)
    if isinstance(opt, FileSnapshot):
        return nodes
    root = setup.find_client_root()
    live = evidence._runtime_index(root, opt.identity, evidence.endpoint(settings), runtime)
    if not live:
        return {}
    _, running, _, port, *_ = live
    if port is not None and setup.host_controller(root, port, opt.identity, runtime) != (
            settings.api, settings.secret):
        return {}
    if running is None and not isinstance(runtime, flclash_runtime.Accepted):
        return nodes
    return {name: node for name, node in nodes.items() if running and running.get(name) == node}


def local_match(nodes, name, row):
    """An omitted controller field is common on older clients. A contradiction is not."""
    if name not in nodes or 'all' in row or row.get('name', name) != name:
        return False
    kind, server, port = nodes[name]
    return ((not row.get('type') or evidence._protocol(row['type']) == kind)
            and (not row.get('server') or evidence._server(row['server']) == server)
            and (not row.get('port') or str(row['port']) == port))


def _current(root, settings, profile, revision, *, observed=None):
    state, script, main, runtime, controller, host_port = revision
    if (controller != evidence.endpoint(settings)
            or evidence._script_revision(root, profile) != (state, script)
            or evidence._version(root, f'profiles/{profile}.yaml') != main
            or (observed if observed is not None else flclash_runtime.revision(root)) != runtime):
        return False
    if host_port is not None:
        return setup.host_controller(root, host_port, profile, runtime) == (settings.api, settings.secret)
    return _profile_id(settings, root, local_controller_port(settings.api)) == profile


def merge(root, settings, profile, records):
    """Use all managed subscriptions, including non-resident and one-node sources."""
    try:
        active = multi._active_mounts(root, profile)
        if not active:
            return
        state, script, entries, ids = active
        mounted = {label: item['path'] for label, item in entries.items() if item['path'] in ids}
        if not mounted:
            return
        for label in mounted:
            records.pop(label, None)
        runtime = flclash_runtime.revision(root)
        if isinstance(runtime, flclash_runtime.Accepted) and runtime.script != state[2]:
            return
        controller = evidence.endpoint(settings)
        main = evidence._version(root, f'profiles/{profile}.yaml')
        saved = evidence._profile_index(root, profile, main)
        live = evidence._runtime_index(root, profile, controller, runtime)
        if not saved or not live:
            return
        original, _ = saved
        files, _, _, host_port, *_ = live
        revision = state, script, main, runtime, controller, host_port
        if not _current(root, settings, profile, revision):
            return
        checked = {}
        for label, relative in mounted.items():
            cache = files.get(label)
            if (not cache or label == 'default' or label in original or entries[label].get('filter')
                    or cache.startswith('./') and cache != relative):
                continue
            source = ids[relative]
            shared = f'./{multi.DIRECTORY}/{multi._snapshot_stem(source)}.yaml'
            owner = None if relative == shared else profile
            try:
                version = evidence._version(root, relative[2:])
                proof = evidence._snapshot(root, owner, source)
                if not proof:
                    continue
                nodes, content = proof
                # Only a digest persists. A new endpoint under the same display
                # name, a different main profile or a new snapshot cannot inherit it.
                key = ('mounted', root, profile, controller, label, owner, source, content)
                opt = Managed(root, profile, label, source, owner, revision, version, cache, content,
                              hashlib.sha256(repr(key).encode()).digest(), nodes, _aliases(root, source, nodes))
                opt.check_cache(root)
                if evidence._version(root, relative[2:]) != version:
                    continue
                checked[label] = opt
            except _UNAVAILABLE:
                continue
        if _current(root, settings, profile, revision):
            records.update(checked)
    except _UNAVAILABLE:
        # A missing or pending override must not disable the main subscription.
        return


def read(settings, opt):
    """Recheck the active mapping on both sides of the bounded, read-only load."""
    from standalone import flcache
    if not isinstance(opt, Managed):
        return flcache.read(opt)[2]
    root = setup.find_client_root()
    from local_provider import stamp
    if root == opt.root and _current(root, settings, opt.identity, opt.revision):
        raw = opt.bytes(root)
        if (stamp(opt.path(root).lstat()) == opt.version
                and _current(root, settings, opt.identity, opt.revision)):
            return raw
    raise ValueError('订阅或运行配置已变化。')


def current(root, settings, records, runtime):
    """Validate cached identities once per inventory read, never once per node."""
    try:
        managed = [opt for opt in records.values() if isinstance(opt, Managed)]
        if managed:
            first = managed[0]
            for opt in managed:
                opt.bytes(root)
            return _current(root, settings, first.identity, first.revision, observed=runtime)
        return True
    except _UNAVAILABLE:
        return False
