"""Short-lived evidence for routine automatic selection only.

Use one SwitchingState per connection. Begin one session per automatic tick,
pass it to check_groups, then commit only checked_group_results from a valid
snapshot. Dropping a session never changes the next tick's evidence.
"""
from dataclasses import dataclass
import threading
import time

from quality import STALE_AFTER, node_fingerprint, node_identity, quality_url_hash, subscription_signature
from source_priority import LOCAL_ID


FAILURE_WINDOW = 900


@dataclass(frozen=True)
class _Reading:
    failures: int
    measured: float
    wall_time: float
    recovered_from: int = 0

    def deferred(self, now):
        if self.failures < 2:
            return False
        delay = min(600, 120 * 2 ** min(self.failures - 2, 3))
        return now - self.measured < delay


class SwitchingState:
    def __init__(self, clock=time.monotonic, wall_clock=time.time):
        self.clock = clock
        self.wall_clock = wall_clock
        self._lock = threading.Lock()
        self._readings = {}
        self._serial = 0

    def begin(self, *, history=None, signature=""):
        """Optional history is the read-only QualityStore, never a source of bans."""
        with self._lock:
            self._serial += 1
            return _Session(self, self._serial, self._readings, history, signature)


class _Session:
    def __init__(self, state, serial, readings, history, signature):
        self.state = state
        self.serial = serial
        self.now = state.clock()
        self.wall_time = state.wall_clock()
        self.readings = readings
        self.history = history
        self.signature = signature
        self._lock = threading.Lock()
        self._groups = {}
        self._live_signature = None

    def group(self, settings, proxies, independent, valid):
        group = _Group(self, settings, proxies, independent, valid)
        with self._lock:
            self._groups[settings.group] = group
        return group

    def matches_subscription(self, proxies, bindings):
        # Compute at most once per tick and only when a potential winner has
        # recent matching failures. The earlier UI snapshot can already be old.
        with self._lock:
            if self._live_signature is None:
                self._live_signature = subscription_signature(proxies, bindings)
            return self._live_signature == self.signature

    def commit(self, results):
        """Call once after reconciliation, before display-only samples are merged."""
        state = self.state
        with state._lock:
            if self.serial != state._serial:
                return False
            state._serial += 1
            now = state.clock()
            readings = {key: row for key, row in self.readings.items()
                        if now - row.measured < (FAILURE_WINDOW if row.failures else STALE_AFTER)}
            for name, result in results.items():
                group = self._groups.get(name)
                if (not group or not group.valid() or result.error or result.pending
                        or (not result.switch and result.current != group.initial)):
                    continue
                for node, value in result.values.items():
                    key = group.key(node)
                    previous = readings.get(key)
                    recovered_from = 0
                    if value is None and node in group.negatives:
                        failures = (previous.failures if previous else 0) + 1
                        if previous and previous.recovered_from and now - previous.measured < 120:
                            failures = previous.recovered_from + 1
                    elif type(value) is int and value > 0:
                        failures = 0
                        # A rescued exit is immediately usable. Remember its
                        # prior streak only until the next successful tick.
                        if result.switch and result.switch.new == node and previous:
                            recovered_from = previous.failures
                    else:
                        continue
                    readings[key] = _Reading(failures, now, self.wall_time, recovered_from)
            state._readings = readings
            self._groups.clear()
            return True


class _Group:
    def __init__(self, session, settings, proxies, independent, valid):
        self.session = session
        self.settings = settings
        self.proxies = proxies
        self.initial = proxies[settings.group].get("now")
        self.valid = valid
        routes = tuple(slot for slot, name in settings.known_bindings.items() if name == settings.group)
        self.route = routes[0] if len(routes) == 1 else None
        origin = getattr(proxies, "origin", None)
        # Match the pre-GET classic profile, never its mutable selected_map.
        profile = hash(origin[:5]) if hasattr(origin, "selected") else None
        self.scope = (independent, settings.api, hash(settings.secret), profile, session.signature,
                      routes, settings.group, quality_url_hash(settings.url), settings.threshold)
        self._keys = {}
        self.negatives = set()

    def failed(self, nodes):
        # Only completed probes may add evidence. Missing readings, skipped
        # members and display-only None values cannot increment the streak.
        self.negatives.update(nodes)

    def key(self, node):
        if node not in self._keys:
            item = self.proxies[node]
            source = item.get(LOCAL_ID)
            self._keys[node] = (self.scope, node, node_identity(item), source if type(source) is int else None)
        return self._keys[node]

    def deferred(self, node):
        row = self.session.readings.get(self.key(node))
        return bool(row and row.deferred(self.session.now))

    def needs_confirmation(self, node):
        session = self.session
        row = session.readings.get(self.key(node))
        if row and row.failures and session.now - row.measured < FAILURE_WINDOW:
            return True
        if not self.route or session.history is None or not session.signature:
            return False
        item = self.proxies[node]
        samples = session.history.samples(
            self.route, item.get("provider-name", ""), node, self.settings.url,
            session.signature, node_fingerprint(item), source="full")
        # A fresh failure or the first success after one warrants a second
        # measurement. Do not keep reusing history after a live success.
        since = session.wall_time - STALE_AFTER
        if row and not row.failures:
            since = max(since, row.wall_time)
        recent = sorted((sample["time"], sample["status"]) for sample in samples
                        if since < sample["time"] <= session.wall_time)
        return (any(status in ("timeout", "failed") for _, status in recent[-2:])
                and session.matches_subscription(self.proxies, self.settings.route_bindings))
