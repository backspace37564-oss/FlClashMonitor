"""Offline route snapshots and clock traces. No host IP helper calls, files or GUI."""
import ctypes
import hashlib
import json
from unittest import TestCase, mock

import network_watch as nw
from network_watch import Network, Watch, identify


def ip(text):
    return int.from_bytes(bytes(map(int, text.split('.'))), 'little')


HOP = ip('192.168.1.1')
LAN = (0, 0, 0, HOP, 7, 4, 3, 0, 0, 25, 0, 0, 0, 0)
ARP = (7, 6, 0x44332210, 0x6655, HOP, 3)
OFFLINE = Network('', False)
CHANGE = '网络连接发生变化'
WAKE = '恢复运行'


def address(host='192.168.1.45', mask='255.255.255.0', index=7, flags=0):
    return (ip(host), index, ip(mask), 0, 0, flags << 16)


def snapshot(host='192.168.1.45', mask='255.255.255.0', neighbors=(ARP,)):
    return identify([LAN], neighbors, [address(host, mask)])


def watcher(*ticks, saved=()):
    path = mock.Mock()
    path.read_text.return_value = json.dumps(list(saved))
    return Watch(path, uptime=iter(ticks).__next__ if ticks else lambda: None)


def poll(w, *samples):
    return [w.poll(t, lambda: sample) for t, sample in samples]


class WindowsTables(TestCase):
    def test_sleep_clock_keeps_64_bit_milliseconds(self):
        with mock.patch.object(nw, 'os') as system, mock.patch.object(nw.ctypes, 'WinDLL', create=True) as dll:
            system.name = 'nt'
            ticks = dll.return_value.GetTickCount64
            ticks.return_value = 2**32 + 250
            reader = nw._tick_reader.__wrapped__()  # Leave the process cache untouched.
            self.assertIs(reader, ticks)
            self.assertIs(reader.restype, ctypes.c_uint64)
            with mock.patch.object(nw, '_tick_reader', return_value=reader):
                self.assertEqual(nw._uptime(), (2**32 + 250) / 1000)

    def test_host_lease_and_arp_padding_are_not_network_identity(self):
        first = snapshot()
        self.assertTrue(first.key)
        other = (7, 6, ARP[2], 0xabcd6655, HOP, 4)
        self.assertEqual(first, snapshot('192.168.1.224', neighbors=[other]))
        self.assertNotEqual(first.key, snapshot(mask='255.255.0.0').key)
        self.assertNotEqual(first.key, snapshot(neighbors=[(7, 6, 42, 8, HOP, 3)]).key)

    def test_untrusted_or_incomplete_tables_never_enable_quiet(self):
        self.assertIsNone(identify(None, [ARP], [address()]))
        for rows in ([], [address(index=5)], [address(flags=8)], [address(flags=0x40)],
                     [address(), address(mask='255.255.0.0')]):
            self.assertEqual(identify([LAN], [ARP], rows), Network('', True))
        for neighbors in (None, [], [(4, *ARP[1:])], [(7, 6, 0, 0xabcd0000, HOP, 3)],
                          [ARP, (7, 6, 42, 8, HOP, 3)], [(*ARP[:-1], 2)]):
            self.assertFalse(snapshot(neighbors=neighbors).key)

    def test_tun_with_gateway_and_virtual_neighbors_cannot_win(self):
        vpn = (0, 0, 0, ip('198.18.0.2'), 12, 4, 3, 0, 0, 1)
        split = (0, 128, *vpn[2:])
        on_link = (0, 0, 0, 0, 7, 3, 0, 0, 0, 1)
        rows = [vpn, split, on_link]
        neighbors = [ARP, (12, 6, 44, 55, vpn[3], 3)]
        addresses = [address(), address('198.18.0.1', '255.255.255.252', index=12)]
        self.assertEqual(identify(rows + [LAN], neighbors, addresses, physical=lambda i: i == 7), snapshot())
        self.assertEqual(identify(rows, neighbors, addresses, physical=lambda i: i == 7), OFFLINE)
        self.assertIsNone(identify(rows + [LAN], neighbors, addresses, physical=lambda i: None))

    def test_interface_layout_and_flags(self):
        self.assertEqual((nw._IfRow.index.offset, nw._IfRow.flags.offset, ctypes.sizeof(nw._IfRow)),
                         (8, 1152, 1352))
        api = mock.Mock()
        for flags, kind, tunnel, expected in [(1, 71, 0, True), (5, 6, 0, True), (0, 6, 0, False),
                                              (3, 6, 0, False), (1, 53, 0, False), (1, 131, 1, False)]:
            def fill(pointer):
                row = pointer._obj
                self.assertEqual(row.index, 7)
                row.flags, row.type, row.tunnel = flags, kind, tunnel
                return 0
            api.GetIfEntry2.side_effect = fill
            self.assertIs(nw._physical(api, 7), expected)

    def test_read_path_ignores_proxy_environment_and_uses_physical_subnet(self):
        # Replace every OS entry point. Even a gateway-bearing tunnel with lower
        # metric must not affect the digest, with or without proxy settings.
        with mock.patch.object(nw, 'os', name='os') as system, \
                mock.patch.object(nw.ctypes, 'WinDLL', create=True) as dll, \
                mock.patch.object(nw, '_table') as table:
            system.name = 'nt'
            api = dll.return_value
            vpn = (0, 0, 0, ip('198.18.0.2'), 12, 4, 3, 0, 0, 1)
            def fill(pointer):
                row = pointer._obj
                row.flags = int(row.index == 7)
                return 0
            api.GetIfEntry2.side_effect = fill
            rows = {api.GetIpForwardTable: [LAN], api.GetIpAddrTable: [address()], api.GetIpNetTable: [ARP]}
            table.side_effect = lambda fn, width: rows[fn]
            self.assertEqual(nw.current_network(), snapshot())
            system.environ = {'HTTPS_PROXY': 'http://127.0.0.1:1234'}
            rows[api.GetIpForwardTable].append(vpn)
            self.assertEqual(nw.current_network(), snapshot())
            rows[api.GetIpAddrTable] = None
            self.assertIsNone(nw.current_network())
            self.assertEqual({call.args for call in dll.call_args_list}, {('iphlpapi',)})

    def test_table_size_race_and_invalid_count(self):
        def read(buf, size, ordered):
            if size._obj.value < 28:
                size._obj.value += 16
                return 122
            buf[0] = count
            buf[1:7] = ARP
            return 0
        self.assertEqual(nw._table(lambda *args: 232, 6), [])
        count = 1
        self.assertEqual(nw._table(read, 6), [ARP])
        count = 2
        self.assertIsNone(nw._table(read, 6))


class WakeAndHandover(TestCase):
    def setUp(self):
        self.a = snapshot()
        self.b = snapshot(mask='255.255.0.0')

    def test_sleep_inclusive_ticks_force_early_read_and_one_wake(self):
        w = watcher(10, 7210, 7210.1, 7219)
        self.assertEqual(poll(w, (0, self.a), (0.2, self.a), (0.3, self.a), (9, self.a)),
                         ['', WAKE, '', ''])
        self.assertEqual(poll(watcher(), (0, self.a), (35, self.a), (36, self.a)), ['', WAKE, ''])

    def test_wake_waits_for_route_and_coalesces_handover(self):
        for restored, expected in ((self.a, [WAKE, '']), (self.b, ['', CHANGE])):
            w = watcher(saved=[self.a.key])
            self.assertEqual(poll(w, (0, self.a), (60, OFFLINE), (62, None), (64, OFFLINE)), [''] * 4)
            self.assertFalse(w.muted)
            self.assertEqual(poll(w, (66, restored), (68, restored)), expected)
            self.assertEqual(w.muted, restored == self.a)

    def test_pending_blocks_delivery_until_wake_identity_is_resolved(self):
        w = watcher(saved=[self.a.key])
        self.assertEqual(poll(w, (0, self.a), (50, None)), ['', ''])
        self.assertTrue(w.pending)
        self.assertIsNone(w.network)
        self.assertEqual(poll(w, (52, snapshot(neighbors=[]))), [''])
        self.assertTrue(w.pending)
        self.assertFalse(w.muted)
        other = snapshot(neighbors=[(7, 6, 42, 8, HOP, 3)])
        self.assertEqual(poll(w, (54, other), (56, other)), ['', CHANGE])
        self.assertFalse(w.pending)
        self.assertFalse(w.muted)

    def test_new_gateway_at_wake_deadline_gets_one_confirmation(self):
        w = watcher()
        self.assertEqual(poll(w, (0, self.a), (50, OFFLINE), (60, OFFLINE),
                              (62, self.b), (64, self.b), (72, self.b)), ['', '', '', '', CHANGE, ''])

    def test_bounded_wake_during_read_failure_or_outage(self):
        for missing, reason in ((None, WAKE), (OFFLINE, CHANGE)):
            w = watcher(saved=[self.a.key])
            self.assertEqual(poll(w, (0, self.a), (50, missing), (60, missing), (62, missing), (72, missing)),
                             ['', '', '', reason, ''])
            self.assertFalse(w.muted)
            self.assertEqual(poll(w, (80, self.a), (82, self.a)), ['', CHANGE if missing else ''])

    def test_route_loss_is_debounced_and_drops_quiet_immediately(self):
        w = watcher(saved=[self.a.key])
        self.assertEqual(poll(w, (0, self.a), (8, OFFLINE), (10, OFFLINE), (16, OFFLINE)), [''] * 4)
        self.assertFalse(w.muted)
        self.assertEqual(poll(w, (18, self.a), (26, self.a)), ['', ''])
        self.assertTrue(w.muted)

    def test_pending_or_failed_read_cannot_apply_or_edit_previous_preference(self):
        w = watcher(saved=[self.a.key])
        self.assertFalse(w.poll(0, lambda: self.a))
        self.assertTrue(w.muted)
        with mock.patch.object(nw, 'atomic_write') as write:
            for t, sample in [(8, self.b), (10, None), (12, self.b)]:
                self.assertFalse(w.poll(t, lambda: sample))
                self.assertFalse(w.muted)
                w.toggle()
            write.assert_not_called()
        self.assertEqual(poll(w, (14, self.b), (22, self.b)), [CHANGE, ''])

    def test_arp_loss_preserves_comparison_but_never_mutes(self):
        w = watcher(saved=[self.a.key])
        other = snapshot(neighbors=[(7, 6, 42, 8, HOP, 3)])
        self.assertEqual(poll(w, (0, self.a), (8, snapshot(neighbors=[]))), ['', ''])
        self.assertFalse(w.muted)
        self.assertEqual(poll(w, (16, other), (18, other)), ['', CHANGE])
        self.assertEqual(poll(w, (26, snapshot(mask='255.255.0.0', neighbors=[])), (28, self.b)),
                         ['', CHANGE])

    def test_pre_sleep_pending_does_not_confirm_post_wake_change(self):
        w = watcher()
        self.assertEqual(poll(w, (0, self.a), (8, self.b), (60, self.b), (62, self.b), (70, self.b)),
                         ['', '', '', CHANGE, ''])

    def test_gateway_only_legacy_digest_does_not_match_and_new_key_round_trips(self):
        old = hashlib.sha256(f'rw44:7:{HOP}:{ARP[2]}:{ARP[3]}'.encode()).hexdigest()
        w = watcher(saved=[old])
        w.poll(0, lambda: self.a)
        self.assertFalse(w.muted)
        with mock.patch.object(nw, 'atomic_write') as write:
            w.toggle()
        saved = json.loads(write.call_args.args[1])
        self.assertEqual(saved, [self.a.key, old])
        for network, muted in [(self.a, True), (self.b, False)]:
            loaded = watcher(saved=saved)
            loaded.poll(0, lambda: network)
            self.assertEqual(loaded.muted, muted)
