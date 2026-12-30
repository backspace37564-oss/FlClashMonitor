"""Visual timing only. No Tk calls, worker threads or independent timers."""
import ctypes
from ctypes import wintypes
from math import ceil, cos, exp, isfinite, pi, sin, sqrt
import sys


class Spring:
    """Closed-form damped oscillator for a number or a tuple of pixel coordinates."""

    def __init__(self, start, goal, *, frequency=3.45, damping=.82, precision=.08, previous=None):
        if not all(isfinite(x) and x > 0 for x in (frequency, damping, precision)):
            raise ValueError("Spring frequency, damping and precision must be positive")
        self._scalar = not isinstance(goal, tuple)
        self._target = (goal,) if self._scalar else goal
        self._x = start if isinstance(start, tuple) else (start,)
        if (not self._target or len(self._x) != len(self._target)
                or isinstance(start, tuple) != isinstance(goal, tuple)
                or not all(isfinite(x) for x in (*self._target, *self._x))):
            raise ValueError("Spring endpoints need matching finite coordinates")
        self._v = (0.,) * len(self._x)
        if (previous is not None and previous._scalar == self._scalar
                and len(previous._x) == len(self._x)):
            # Redirect from the last delivered subpixel state, even if the
            # caller could only read back a rounded canvas coordinate.
            self._x, self._v = previous._x, previous._v
        self._w = 2*pi*frequency
        self._z = damping
        self._precision = precision
        self._first = True
        self.done = self._x == self._target and not any(self._v)

    @property
    def value(self):
        return self._x[0] if self._scalar else self._x

    @property
    def velocity(self):
        return self._v[0] if self._scalar else self._v

    def advance(self, elapsed, period):
        # A synchronous page layout can consume several refreshes before the
        # first paint. Discard that debt. Short stalls cost at most one 30 Hz
        # step and a long interruption of an already moving surface settles it.
        if elapsed > .8 or (not self._first and elapsed >= .16):
            self.done = True
        if not self.done and elapsed > 0:
            dt = min(elapsed, min(period, 1/60) if self._first else 1/30)
            self._first = False
            w, z = self._w, self._z
            d = z*w
            if abs(z-1) < .00001:
                c = exp(-d*dt)
                h = c*dt
            elif z < 1:
                a = w*sqrt(1-z*z)
                e = exp(-d*dt)
                c, h = e*cos(a*dt), e*sin(a*dt)/a
            else:
                a = w*sqrt(z*z-1)
                hi, lo = exp((-d+a)*dt), exp((-d-a)*dt)
                c, h = (hi+lo)/2, (hi-lo)/(2*a)
            positions, velocities = [], []
            self.done = True
            for x, v, target in zip(self._x, self._v, self._target, strict=True):
                y = x-target
                x = target + y*c + (v+d*y)*h
                v = v*c - (d*v+w*w*y)*h
                positions.append(x)
                velocities.append(v)
                if abs(x-target) >= self._precision or abs(v) >= self._precision*w:
                    self.done = False
            self._x, self._v = tuple(positions), tuple(velocities)
        if self.done:
            self._x, self._v = self._target, (0.,) * len(self._target)
        return self.value


class FramePacer:
    """Phase-locked millisecond deadlines with a whole-display-frame fallback."""

    def __init__(self):
        self.reset(60)

    def reset(self, hz):
        self.hz = hz if 24 <= hz <= 500 else 60
        self.stride = 1
        self._last = self.next_due = self._wait = None
        self._late = self._good = 0

    @property
    def period(self):
        return self.stride/self.hz

    def tick(self, now):
        period = self.period
        if self._last is not None:
            elapsed = now-self._last
            # Subtract the requested wait except for Tk's minimum 1 ms.
            # Only attempt a faster cadence when painting and dispatch leave
            # enough headroom for it, even under sustained load.
            cost = elapsed - (self._wait or period) + .001
            if elapsed > 1.35*period or cost > period+.0002:
                self._late += 1
                self._good = 0
                if self._late >= 3:
                    self.stride = min(max(1, int(self.hz/30)),
                                      max(self.stride+1, ceil((cost-.0002)*self.hz)))
                    self._late = 0
            else:
                self._late = max(0, self._late-1)
                self._good = self._good+1 if cost+.0003 < (self.stride-1)/self.hz else 0
                if self.stride > 1 and self._good*period >= .6:
                    self.stride -= 1
                    self._good = 0
        self._last = now
        self._wait = None
        if self.next_due is None or abs(now-self.next_due) > period*.5 or period != self.period:
            self.next_due = now
        self.next_due += self.period

    def delay_ms(self, now):
        # Account for rendering, retain fractional milliseconds across normal
        # frames, and never drain missed deadlines with a burst of after(0)s.
        if self.next_due is None:
            self.next_due = now + self.period
        elif self.next_due <= now:
            # Don't lose an entire period just because the previous timer
            # woke a fraction late and rendering used the remaining budget.
            self.next_due = self._last + self.period if self._last is not None else now
            if self.next_due <= now:
                self.next_due = now + self.period
        delay = max(1, round((self.next_due-now)*1000))
        self._wait = delay/1000
        return delay


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32)]


class _DisplayMode(ctypes.Structure):
    # DEVMODEW, using the display arm of the union in wingdi.h.
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD), ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD), ("dmPosition", wintypes.POINT),
        ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
        ("printerFields", ctypes.c_short * 5), ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD), ("dmDisplayFrequency", wintypes.DWORD),
        ("colorManagementAndPanning", wintypes.DWORD * 8),
    ]


class WindowsDisplay:
    """Read the current monitor mode only while a visible animation is running."""

    def __init__(self):
        user = ctypes.WinDLL("user32")
        user.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
        user.MonitorFromWindow.restype = wintypes.HANDLE
        user.GetMonitorInfoW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_MonitorInfo))
        user.GetMonitorInfoW.restype = wintypes.BOOL
        user.EnumDisplaySettingsW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD,
                                              ctypes.POINTER(_DisplayMode))
        user.EnumDisplaySettingsW.restype = wintypes.BOOL
        self._user = user
        self._monitor = None
        self._expires = 0.
        self._hz = 60
        self._winmm = None
        self._precise = False
        # Earlier Windows versions change the system-wide timer resolution.
        if sys.getwindowsversion().build >= 19041:
            try:
                timer = ctypes.WinDLL("winmm")
                for fn in (timer.timeBeginPeriod, timer.timeEndPeriod):
                    fn.argtypes = (wintypes.UINT,)
                    fn.restype = wintypes.UINT
                self._winmm = timer
            except (OSError, AttributeError):
                pass

    def refresh_rate(self, hwnd, now):
        monitor = self._user.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if monitor != self._monitor or now >= self._expires:
            self._monitor = monitor
            self._expires = now + 2.
            self._hz = 60
            info, mode = _MonitorInfo(), _DisplayMode()
            info.cbSize = ctypes.sizeof(info)
            mode.dmSize = ctypes.sizeof(mode)
            if (monitor and self._user.GetMonitorInfoW(monitor, ctypes.byref(info))
                    and self._user.EnumDisplaySettingsW(info.szDevice, -1, ctypes.byref(mode))
                    and 24 <= mode.dmDisplayFrequency <= 500):
                self._hz = mode.dmDisplayFrequency
        return self._hz

    def precision(self, enabled):
        if self._winmm is None or self._precise == enabled:
            return
        if enabled:
            self._precise = self._winmm.timeBeginPeriod(1) == 0
        else:
            self._winmm.timeEndPeriod(1)
            self._precise = False
