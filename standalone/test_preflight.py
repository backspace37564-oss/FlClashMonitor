"""Opaque temporary files only. No Backend, DPAPI or system proxy."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from monitor import Settings
from . import preflight
from .policy_scope import GROUPS, STAMP, fingerprint
from .sources import Sources

G = GROUPS[0]
US, UK = 'US-private', 'UK-private'


class Preflight(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        s = self.s = Sources.__new__(Sources)
        s.folder = root
        s.index, s.backup = root/'index.bin', root/'index.recovery.bin'
        s.sync_marker = root/'index.unsynced'
        s.backup_warning = ''
        s.recovery_required = False
        for path in (s.index, s.backup):
            path.write_bytes(b'catalog')
        s._stamp = sha256(b'catalog').digest()
        rows = []
        for key in (1, 2):
            data = bytes([key]) * 32
            row = dict(id=key, number=key, blob=str(key)*32, names=[US, UK],
                       blob_sha256=sha256(data).hexdigest(), picks={})
            s.file(row).write_bytes(data)
            rows.append(row)
        s.data = dict(items=rows, active=1)
        self.b = SimpleNamespace(sources=s, core=None, _lease_tag=None,
                                 _connection_lock=Lock(), _selection_epoch=object())
        self.enterContext(patch('standalone.sources.seal', side_effect=AssertionError('decrypted')))
        self.enterContext(patch('standalone.sources.atomic', side_effect=AssertionError('wrote')))

    def scan(self, **policy):
        settings = replace(Settings(), group_policies={G: policy} if policy else {})
        issues = preflight.check(self.b, settings)
        self.assertNotIn('private', repr(issues))
        return [i.code for i in issues]

    def test_selected_files_only_and_no_repair(self):
        a, b = self.s.items
        self.s.file(b).unlink()
        self.assertEqual(self.scan(), [])
        self.s.backup.write_bytes(b'older')
        self.s.file(a).write_bytes(b'wrong')
        self.assertEqual(self.scan(), ['file.mismatch', 'catalog.mirror'])
        issue = preflight.check(self.b, Settings())[0]
        self.assertEqual((issue.source_id, issue.page), (1, 'sources'))
        self.assertEqual(self.s.backup.read_bytes(), b'older')
        self.s.file(a).unlink()
        self.assertIn('file.unreadable', self.scan())

    def test_recovery_and_legacy(self):
        self.s.sync_marker.touch()
        self.s.recovery_required = True
        self.assertEqual(self.scan(), ['catalog.recover'])
        self.s.recovery_required = False
        self.assertEqual(self.scan(), ['catalog.mirror'])
        self.s.sync_marker.unlink()
        self.s.active.pop('blob_sha256')
        self.assertEqual(self.scan(), ['file.legacy'])
        self.s.active.pop('names')
        self.assertEqual(self.scan(), ['file.names'])

    def test_same_name_pin_and_exclusions(self):
        self.s.data['mix'] = dict(ids=[1, 2], excluded={}, picks={})
        alias = US + ' 〔2〕'
        proof = fingerprint(alias, (2, US))
        pin = dict(pinned_node=alias, **{STAMP: proof})
        self.assertEqual(self.scan(**pin), [])
        self.assertEqual(self.scan(pinned_node=US), ['pin.legacy'])
        self.assertEqual(self.scan(pinned_node=US, pinned_origin=proof), ['pin.origin'])
        self.assertEqual(self.scan(**pin, regions=['英国']), ['pin.region'])
        self.s.mix['excluded'] = {'2': [US]}
        self.assertEqual(self.scan(**pin), ['pin.missing'])
        self.s.mix['excluded'] = {'2': [US, UK]}
        self.assertEqual(self.scan(**pin), ['pool.invalid'])

    def test_region_intent_and_stale_picks(self):
        self.assertEqual(self.scan(regions=[], awaiting_initial_regions=True), [])
        self.assertEqual(self.scan(regions=[]), ['regions.empty'])
        self.assertEqual(self.scan(regions=['日本']), ['regions.none'])
        self.assertEqual(self.scan(mode='稳住 IP', regions=['日本', '美国']), [])
        self.assertEqual(self.scan(mode='稳住 IP', regions=['日本', '德国']), ['regions.none'])
        self.s.active['picks'][G] = UK
        self.assertEqual(self.scan(mode='稳住 IP', regions=['美国', '英国']), [])
        self.assertEqual(self.scan(regions=['美国']), ['pick.outside'])
        self.s.active['picks'][G] = 'private-gone'
        self.assertEqual(self.scan(), ['pick.missing'])
        self.s.data['mix'] = dict(ids=[1, 2], excluded={}, picks={G: 'private-gone'})
        self.assertEqual(self.scan(), ['pick.missing'])

    def test_paused_and_ineligible_requires_an_explicit_choice(self):
        options = replace(Settings(), paused=True, group_policies={G:{'regions':['美国']}})
        for saved in (UK, 'private-gone'):
            self.s.active['picks'][G] = saved
            [issue] = preflight.check(self.b, options)
            self.assertEqual((issue.code,issue.level,issue.page), ('pick.paused','error','groups'))
            self.assertNotIn(saved, repr(issue))
        self.s.active['picks'][G] = US
        self.assertFalse(preflight.check(self.b, options))

    def test_resume_and_external_changes(self):
        self.b.core = object()
        self.assertEqual(self.scan(), ['session.busy'])
        self.b.core = None
        with self.b._connection_lock:
            self.assertEqual(self.scan(), ['session.busy'])
        digest = preflight._digest

        def resume(path, seen, **kwargs):
            value = digest(path, seen, **kwargs)
            if path == self.s.file(self.s.active):
                self.b._selection_epoch = object()
            return value

        with patch.object(preflight, '_digest', side_effect=resume):
            self.assertEqual(self.scan(), ['session.changed'])
        def swap(path, seen, **kwargs):
            value = digest(path, seen, **kwargs)
            if path == self.s.file(self.s.active):
                path.write_bytes(b'replaced')
            return value

        with patch.object(preflight, '_digest', side_effect=swap):
            self.assertEqual(self.scan(), ['session.changed'])
        self.s.index.write_bytes(b'another catalog')
        self.assertEqual(self.scan(), ['catalog.changed'])
