"""Read-only local route observations. No web requests, SSIDs or network names in the profile store."""
import ctypes
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
import re

from file_ops import atomic_write


@dataclass(frozen=True)
class Network:
    key: str
    gateway: bool
    route: str = ''  # Can detect a new subnet even before the ARP cache fills.


@lru_cache(maxsize=1)
def _tick_reader():
    if os.name == 'nt':
        try:
            ticks = ctypes.WinDLL('kernel32').GetTickCount64
            ticks.restype = ctypes.c_uint64
            return ticks
        except (OSError, AttributeError):
            pass
    return None


def _uptime():
    """Sleep-inclusive Windows elapsed time, independent of wall-clock adjustments."""
    ticks = _tick_reader()
    return ticks() / 1000 if ticks else None


def _table(api, width):
    size = ctypes.c_uint32()
    buf = None
    for _ in range(3):  # The table can grow between sizing and reading during a handover.
        rc = api(buf, ctypes.byref(size), False)
        if rc == 232:  # ERROR_NO_DATA: valid empty table.
            return []
        if rc == 0 and buf is not None:
            if 4 * (1 + width * buf[0]) > min(size.value, ctypes.sizeof(buf)):
                return None
            return [tuple(buf[i:i + width]) for i in range(1, 1 + width * buf[0], width)]
        if rc != 122 or not 4 <= size.value <= 4096 * 1024:
            return None
        buf = (ctypes.c_uint32 * ((size.value + 3) // 4))()
    return None


class _IfRow(ctypes.Structure):
    """MIB_IF_ROW2, fixed-width Windows fields. Never interpret alias or description."""
    _fields_ = [
        ('luid', ctypes.c_uint64), ('index', ctypes.c_uint32), ('guid', ctypes.c_byte * 16),
        ('names', ctypes.c_uint16 * (257 * 2)), ('length', ctypes.c_uint32),
        ('addresses', ctypes.c_byte * 64), ('mtu', ctypes.c_uint32),
        ('type', ctypes.c_uint32), ('tunnel', ctypes.c_uint32),
        ('media_and_direction', ctypes.c_uint32 * 4), ('flags', ctypes.c_ubyte),
        ('status', ctypes.c_uint32 * 3), ('network_guid', ctypes.c_byte * 16),
        ('connection_type', ctypes.c_uint32), ('speeds_and_counters', ctypes.c_uint64 * 20),
    ]


def _physical(api, index):
    row = _IfRow(index=index)
    if api.GetIfEntry2(ctypes.byref(row)):
        return None  # Adapter disappeared while sampling. Try a fresh snapshot.
    # HardwareInterface, not FilterInterface. A TUN can also advertise a next hop.
    return row.flags & 3 == 1 and not row.tunnel and row.type not in (24, 53, 131)


def _subnet(addresses, adapter, hop):
    # MIB_IPADDRROW starts with IPv4, interface index, mask (network byte order).
    # Never include DHCP host bits. Ignore transient/deleted/disconnected addresses.
    nets = {(ip & mask, mask) for ip, index, mask, _, _, flags in addresses
            if index == adapter and ip and mask and not (flags >> 16 & (0x08 | 0x40 | 0x80))}
    matching = {net for net in nets if hop & net[1] == net[0]}
    choices = matching or nets
    return next(iter(choices)) if len(choices) == 1 else None


def identify(routes, neighbors, addresses=None, *, physical=None):
    if routes is None:
        return None
    # MIB_IPFORWARDROW: indirect IPv4 defaults only. Ignore split and on-link VPN routes.
    candidates = sorted((r[9], r[4], r[3]) for r in routes
                        if r[0] == r[1] == 0 and r[3] and r[5] == 4)
    for _, adapter, hop in candidates:
        hardware = physical(adapter) if physical else True
        if hardware is None:
            return None
        if hardware:
            break
    else:
        return Network('', False)

    # Two-table callers can compare gateways. Windows always supplies an address
    # table and requires an unambiguous subnet before offering a quiet preference.
    route = ''
    if addresses is not None:
        subnet = _subnet(addresses, adapter, hop)
        if subnet is None:
            return Network('', True)
        route = hashlib.sha256(f'{adapter}:{hop}:{subnet}'.encode()).hexdigest()

    macs = {(a, b & 65535) for index, length, a, b, address, kind in neighbors or ()
            if index == adapter and hop == address and length == 6 and kind in (3, 4)}
    if len(macs) != 1 or (0, 0) in macs or (0xffffffff, 65535) in macs:
        return Network('', True, route)
    # Change the namespace: old gateway-only digests cannot safely be migrated.
    mac = next(iter(macs))
    key = hashlib.sha256(f'rw44-v2:{adapter}:{hop}:{route}:{mac}'.encode()).hexdigest()
    return Network(key, True, route)


def current_network():
    if os.name != 'nt':
        return None
    try:
        api = ctypes.WinDLL('iphlpapi')
        routes = _table(api.GetIpForwardTable, 14)
        addresses = _table(api.GetIpAddrTable, 6)
        if routes is None or addresses is None:
            return None
        return identify(routes, _table(api.GetIpNetTable, 6), addresses,
                        physical=lambda index: _physical(api, index))
    except (OSError, AttributeError, ValueError):
        return None


def _changed(old, new):
    return old is not None and bool(
        old.gateway != new.gateway
        or (old.route and new.route and old.route != new.route)
        or (old.key and new.key and old.key != new.key)
    )


_WAITING_FOR_WAKE = object()
_RETRY = 2
_ROUTE_GRACE = 12


class Watch:
    """Keep confirmed evidence for comparison, expose only current evidence for muting."""
    def __init__(self, path, *, uptime=_uptime):
        self.path = path
        self._uptime = uptime
        self._last_uptime = self._wake_at = None
        self.network = self._stable = self.last = self._candidate = None
        self._pending_since = self.due = 0.
        self.quiet = []
        try:
            values = json.loads(path.read_text('utf-8'))
            if isinstance(values, list):
                self.quiet = [k for k in values if isinstance(k, str) and re.fullmatch('[a-f0-9]{64}', k)][:32]
        except (OSError, ValueError):
            pass

    @property
    def pending(self):
        # RescuePanel cancels stale workers as soon as a pending state appears,
        # including wake-up before the first successful table read.
        return self._candidate or (_WAITING_FOR_WAKE if self._wake_at is not None else None)

    @property
    def muted(self):
        return bool(not self.pending and self.network and self.network.key and self.network.key in self.quiet)

    def toggle(self):
        if self.pending or not self.network or not self.network.key:
            return
        key = self.network.key
        new = ([k for k in self.quiet if k != key] if self.muted else [key, *self.quiet][:32])
        atomic_write(self.path, json.dumps(new).encode())
        self.quiet = new

    def poll(self, now, read=current_network):
        ticks = self._uptime()
        if ((self.last is not None and now - self.last >= 35)
                or (ticks is not None and self._last_uptime is not None and ticks - self._last_uptime >= 35)):
            self._wake_at = self.due = now
            self._candidate = None  # Never count a pre-sleep sample as confirmation.
        self.last, self._last_uptime = now, ticks
        if now < self.due:
            return ''

        observed = read()
        self.due = now + _RETRY
        self.network = None
        waking = self._wake_at is not None
        wake_age = now - self._wake_at if waking else 0
        # Give DHCP/route installation time to settle. Do not spend a wake event
        # on an empty table only to invalidate the new probe session seconds later.
        if observed is None:
            self._candidate = None
        elif _changed(self._stable, observed):
            if self._candidate is None or _changed(self._candidate, observed):
                self._candidate = observed
                self._pending_since = now
            grace = _RETRY if observed.gateway else _ROUTE_GRACE
            if now - self._pending_since >= grace:
                self._stable = self.network = observed
                self._candidate = self._wake_at = None
                self.due = now + 8
                return '网络连接发生变化'
            # Allow one last confirmation if a new gateway arrived at the deadline.
            if observed.gateway and wake_age < _ROUTE_GRACE + _RETRY:
                return ''
        else:
            self._candidate = None
            self.network = observed
            if self._stable is None or observed.key or (observed.route and not self._stable.route):
                self._stable = observed
            if not waking:
                self.due = now + 8
                return ''
            if observed.gateway and (observed.key or not self._stable.key):
                self.due = now + 8
                self._wake_at = None
                return '恢复运行'

        if waking and wake_age >= _ROUTE_GRACE:
            self._wake_at = None
            return '恢复运行'
        return ''
