"""Bounded rate history for one local dashboard. No sockets, timers or storage."""
from collections import deque
from math import isfinite


class TrafficSeries:
    """Store numeric rates only. An unobserved interval must not become a trend."""

    def __init__(self):
        # The existing sampler schedules its next read two seconds after completion.
        self.rows = deque(maxlen=2048)
        self.clear()

    def clear(self):
        self.rows.clear()
        self.scope = self.previous = self.last_totals = self.cached = None
        self.paused = False

    def pause(self):
        # Rapid navigation can interrupt sampling for less than the normal timeout.
        self.paused = True

    def _add(self, scope, reading):
        if scope != self.scope:
            self.clear()
            self.scope = scope
        if not reading.trail:
            self.pause()
        if reading.totals and all(type(n) is int for n in reading.totals[:2]):
            pair = reading.totals[:2]
            if self.last_totals and any(a < b for a, b in zip(pair, self.last_totals)):
                self.rows.clear()
                self.previous = self.cached = None
            self.last_totals = pair
        if reading.trail is self.previous:
            return
        self.previous = reading.trail
        for row in reading.trail[-32:]:
            if len(row) != 3 or not all(type(n) in (int, float) and 0 <= n < 2**53
                                        and isfinite(n) for n in row):
                continue
            at = row[0]
            if self.rows and at <= self.rows[-1][0]:
                continue
            while self.rows and at - self.rows[0][0] > 3600:
                self.rows.popleft()
            self.rows.append((*row, self.paused))
            self.paused = False
            self.cached = None

    def window(self, scope, reading, seconds):
        """Return bucket means, explicit breaks, and a cap of 181 emitted points."""
        self._add(scope, reading)
        if not self.rows or not reading.trail or seconds not in (300, 3600):
            return (), ()
        if self.cached and self.cached[0] == seconds:
            return self.cached[1:]
        end = self.rows[-1][0]
        # Change scale as samples accumulate. Even a new session has visible detail.
        span = min(seconds, end - self.rows[0][0])
        step = 1 if span <= 180 else 2 if span <= 360 else 10 if span <= 1800 else 20
        groups = []
        previous = None
        for at, down, up, interrupted in self.rows:
            if end-at > seconds:
                continue
            key = int(at//step)
            gap = previous is not None and (interrupted or at-previous > 6)
            if not groups or groups[-1][0] != key:
                groups.append([key, at, down, up, 1, gap])
            elif gap:
                # Never average across, or draw through, a gap in the same bucket.
                groups[-1] = [key, at, down, up, 1, True]
            else:
                group = groups[-1]
                group[1] = at
                group[2] += down
                group[3] += up
                group[4] += 1
            previous = at
        points = tuple((at, down/n, up/n) for _, at, down, up, n, _ in groups)
        breaks = tuple(i for i, group in enumerate(groups) if i and group[-1])
        self.cached = seconds, points, breaks
        return points, breaks
