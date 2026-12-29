"""Windows TCP LISTEN ownership, read without opening client connections."""
import ctypes
import os
import socket
import struct


_V4 = struct.Struct("<I4sIIII")
_V6 = struct.Struct("<16sII16sIIII")
_LOCAL4 = socket.inet_aton("127.0.0.1")
_LOCAL6 = bytes(15) + b"\x01"


def _rows(buf, family, ports):
    layout = _V4 if family == socket.AF_INET else _V6
    if len(buf) < 4:
        return None
    count, = struct.unpack_from("<I", buf)
    if 4 + layout.size * count > len(buf):
        return None
    rows = []
    for index in range(count):
        row = layout.unpack_from(buf, 4 + index * layout.size)
        port = socket.ntohs(row[2] & 0xffff)
        if port in ports:
            rows.append((row[1] if layout is _V4 else row[0], port, row[-1]))
    return rows


def _table(family, ports):
    if os.name != "nt":
        return None
    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
                      ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    query.restype = ctypes.c_uint32
    size, buf = ctypes.c_uint32(0), None
    for _ in range(3):
        # TCP_TABLE_OWNER_PID_LISTENER = 3. ERROR_INSUFFICIENT_BUFFER = 122.
        rc = query(buf, ctypes.byref(size), False, family, 3, 0)
        if rc == 0 and buf is not None:
            return _rows(buf, family, ports)
        if rc == 50 and family == socket.AF_INET6:  # IPv6 not supported
            return []
        if rc != 122 or not 4 <= size.value <= 16 * 1024 * 1024:
            return None
        buf = ctypes.create_string_buffer(size.value)
    return None


def loopback_owners(ports, *, distinguish_failure=False):
    """For egress checks and proxy writes require exactly one explicit IPv4 loopback row."""
    rows = _table(socket.AF_INET, ports)
    if rows is None:
        return None if distinguish_failure else {}
    found = {}
    for addr, port, pid in rows:
        found[port] = pid if addr == _LOCAL4 and port not in found else None
    return found


def client_owners(ports, *, distinguish_failure=False):
    """For restart observation only. A LAN-enabled client can listen on wildcard addresses.

    Never accept two different owners or an address that cannot receive a
    loopback connection. Do not use this looser view to authorize proxy writes.
    """
    found = {}
    for family in (socket.AF_INET, socket.AF_INET6):
        rows = _table(family, ports)
        if rows is None:
            return None if distinguish_failure else {}
        for addr, port, pid in rows:
            if addr not in (_LOCAL4, _LOCAL6, bytes(4), bytes(16)) or found.get(port, pid) != pid:
                found[port] = None
            else:
                found[port] = pid
    return found


def route_owners(ports, *, ipv6_control=None):
    """One view of all dedicated listeners. None means the tables were unreadable.

    A dedicated IPv4 listener cannot be duplicated, wildcard-bound or shadowed
    by an IPv6 listener. An explicitly IPv6 controller uses ::1 exclusively.
    """
    try:
        found = loopback_owners(ports, distinguish_failure=True)
        rows = _table(socket.AF_INET6, ports)
    except OSError:
        return None
    if found is None or rows is None:
        return None
    if ipv6_control in found:
        found[ipv6_control] = None
    for addr, port, pid in rows:
        found[port] = (pid if port == ipv6_control and addr == _LOCAL6 and port not in found
                       else None)
    return found
