"""One health check per verified WireGuard copy set, without changing routing IDs."""
from concurrent.futures import Future
from contextlib import nullcontext
import threading
import weakref

from source_priority import LOCAL_ID


def has_copies(groups):
    """Include measurement-only peers when refreshing or revoking a live snapshot."""
    return bool(getattr(groups, 'copies', None) or getattr(groups, 'probe_keys', None))


def copy_sets(groups):
    """Unite full and mixed peers for conflict checks without modifying the display groups."""
    shared = getattr(groups, 'probe_keys', {})
    if not shared:
        return groups.copies.items()
    peers = {owner: list(tokens) for owner, tokens in groups.copies.items()}
    for token, owner in shared.items():
        if token != owner:
            peers.setdefault(owner, [owner]).append(token)
    return peers.items()


def copy_key(groups, token):
    """Only a verified node pair is proof. A common source owner is insufficient."""
    if not has_copies(groups):
        return None
    shared = getattr(groups, 'probe_keys', {})
    if token in shared:
        owner = shared[token]
        if shared.get(owner) != owner:
            return None
    else:
        owner = groups.aliases.get(token, token)
        members = groups.copies.get(owner, ())
        if len(members) < 2 or token not in members or owner not in members:
            return None
    signatures = getattr(groups, 'signatures', {})
    digest = signatures.get(token)
    original = signatures.get(owner)
    if type(digest) is bytes and len(digest) == 32 and type(original) is bytes and digest == original:
        return owner


def layout_token(physical, layout, name):
    source = physical.get(name)
    if type(source) is not int or not isinstance(layout, dict):
        return None
    if not layout and isinstance(name, str) and name:
        return source, name
    row = layout.get(name)
    if isinstance(row, (list,tuple)) and len(row) == 4 and isinstance(row[3], str):
        return source, row[3]


def bank_keys(groups, tokens, metadata, revision, *, staged=False):
    """A staged bank only has its proposed layout. Active rows must corroborate it."""
    if not has_copies(groups) or not isinstance(metadata, dict) or (not staged and not revision):
        return {}
    keys = {}
    for name, token in tokens.items():
        if token is None:
            continue
        row = metadata.get(name, {})
        if not isinstance(row, dict) or str(row.get('type', 'wireguard' if staged else '')).lower() != 'wireguard':
            continue
        if not staged and (type(row.get(LOCAL_ID)) is not int or row.get('rw-revision') != revision
                           or (row[LOCAL_ID], row.get('rw-original')) != token):
            continue
        key = copy_key(groups, token)
        if key is not None:
            keys[name] = key
    return keys


def runtime_keys(api, rows):
    """Resolve physical IDs and original names only from the independent snapshot."""
    if getattr(api, 'independent_controller', False) is not True:
        return {}
    core = getattr(api, 'owner', None)
    groups = getattr(core, 'source_groups', None)
    if not has_copies(groups):
        return {}
    pools = getattr(core, 'pools', None)
    physical = getattr(core, 'source_ids', None)
    layouts = getattr(pools, 'layouts', None)
    layout = layouts.get(getattr(pools, 'bank', None)) if isinstance(layouts, dict) else None
    if not layout or not isinstance(physical, dict):
        return {}
    tokens = {name: layout_token(physical, layout, name) for name in rows if name in physical}
    return bank_keys(groups, tokens, rows, getattr(pools, 'revision', None))


def batches(names, keys, preferred=()):
    """Partition only requested members. Never add an excluded copy to a probe."""
    members = {}
    for name in names:
        members.setdefault(keys.get(name, name), []).append(name)
    if not keys:
        return members
    priority = tuple(dict.fromkeys(name for name in preferred if name))

    def representative(rows):
        if len(rows) == 1:
            return rows[0]
        return next((name for name in priority if name in rows), rows[0])

    return {representative(rows):rows for rows in members.values()}


class ProbeRound:
    """Share one policy's result between concurrent groups only for this pass."""
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def run(self, key, action):
        with self.lock:
            job = self.jobs.get(key)
            if job is None:
                job = self.jobs[key] = Future()
                leader = True
            else:
                leader = False
        if leader:
            try:
                job.set_result(action())
            except BaseException as exc:
                job.set_exception(exc)
        return job.result()


# Independent operations (manual check, another policy, staged bank) must not
# run the same tunnel concurrently. Never reuse results across these operations.
_locks = weakref.WeakValueDictionary()
_lock = threading.Lock()


def guard(groups, token):
    signature = getattr(groups, 'signatures', {}).get(token)
    if not signature:
        return nullcontext()
    with _lock:
        lock = _locks.get(signature)
        if lock is None:
            lock = _locks[signature] = threading.Lock()
        return lock
