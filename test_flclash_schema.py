"""Profiles migrated from FlClash schema 26 to 27, using disposable test data."""
from contextlib import closing
import sqlite3

import classic_multisub as multi
import flclash_setup as setup
from test_classic_resident import ResidentFixture, MAIN, AMAZON, EXTRA, TEMPLATE
from test_classic_multisub import ORIGINAL


class FlClashSchema(ResidentFixture):
    def migrate(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(f"""
                ALTER TABLE profiles ADD COLUMN trust_inbounds INTEGER NOT NULL DEFAULT 0;
                UPDATE profiles SET trust_inbounds=1 WHERE id={EXTRA};
                UPDATE profiles SET extend_type='standard' WHERE id={MAIN};
                PRAGMA user_version=27;
            """)

    def trust(self):
        with closing(sqlite3.connect(self.db)) as db:
            return dict(db.execute("SELECT id, trust_inbounds FROM profiles"))

    def test_migrated_selection_and_script_link_survive_unpin_and_restore(self):
        self.migrate()
        original = self.originals()
        before = self.trust()
        self.assertEqual(setup.check_current_profile(self.root), (MAIN, 'standard', ORIGINAL, 27))
        self.assertTrue(self.state().private_count)
        pinned = self.apply_pins(local=(EXTRA,))
        self.assertEqual(pinned.resident.pins, (AMAZON,))
        self.assertEqual(self.activate(EXTRA).resident.pins, (AMAZON,))
        self.assertTrue(self.scoped(MAIN).is_file())
        self.assertTrue(self.scoped(EXTRA).is_file())
        self.assertEqual(self.trust(), before)
        self.apply_pins(pins=())
        setup.change_override(self.root, TEMPLATE, restore=True)
        self.assertEqual(self.association(MAIN), ('standard', ORIGINAL))
        self.assertEqual(self.trust(), before)
        self.assertEqual(self.originals(), original)

    def test_already_linked_before_upgrade_remains_managed(self):
        self.apply_pins()
        self.migrate()
        setup.check_current_profile(self.root, managed_only=True)
        self.assertEqual(multi.inspect_classic_sources(self.root, MAIN).resident.pins, (AMAZON,))
        self.assertEqual(self.apply_pins(pins=()).resident.pins, ())

    def test_unknown_successor_not_implicitly_writable(self):
        self.migrate()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=28")
        before = self.snapshot()
        with self.assertRaisesRegex(setup.SetupError, "28"):
            setup.change_override(self.root, TEMPLATE)
        self.assertEqual(self.snapshot(), before)

    def test_v23_ignores_dormant_script_link(self):
        self.assertIsNone(setup.active_script_id('standard', ORIGINAL, 23))
        for version in (26, 27):
            self.assertEqual(setup.active_script_id('standard', ORIGINAL, version), ORIGINAL)
