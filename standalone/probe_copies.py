"""One health check per verified WireGuard copy set, without changing routing IDs."""
from concurrent.futures import Future
from contextlib import nullcontext
import threading
import weakref

from source_priority import LOCAL_ID


def copy_key(groups, token):
    """Only a verified node pair is proof. A common source owner is insufficient."""
    if not groups or not getattr(groups, 'copies', None):
        return None
    owner = groups.aliases.get(token, token)
    members = groups.copies.get(owner, ())
    signatures = getattr(groups, 'signatures', {})
    digest = signatures.get(token)
    if not isinstance(digest, bytes) or len(digest) != 32 or digest != signatures.get(owner):
        return None
    if len(members) > 1 and token in members and owner in members:
        return owner


def layout_token(physical, layout, name):
    source = physical.get(name)
    if type(source) is not int or not isinstance(layout, dict):
        return None
    row = layout.get(name)
    if isinstance(row, (list,tuple)) and len(row) == 4 and isinstance(row[3], str):
        return source, row[3]


def runtime_keys(api, rows):
    """Resolve physical IDs and original names only from the independent snapshot."""
    if getattr(api, 'independent_controller', False) is not True:
        return {}
    core = getattr(api, 'owner', None)
    groups = getattr(core, 'source_groups', None)
    if not groups or not getattr(groups, 'copies', None):
        return {}
    pools = getattr(core, 'pools', None)
    physical = getattr(core, 'source_ids', None)
    layout = pools.layouts.get(pools.bank) if pools else None
    keys = {}
    for name, row in rows.items():
        if not isinstance(row, dict) or str(row.get('type', '')).lower() != 'wireguard':
            continue
        token = row.get(LOCAL_ID), row.get('rw-original')
        if type(token[0]) is not int or not isinstance(token[1], str):
            continue
        if physical is not None and physical.get(name) != token[0]:
            continue
        if pools and (row.get('rw-revision') != pools.revision or not layout
                      or layout_token(physical or {}, layout, name) != token):
            continue
        key = copy_key(groups, token)
        if key is not None:
            keys[name] = key
    return keys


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
