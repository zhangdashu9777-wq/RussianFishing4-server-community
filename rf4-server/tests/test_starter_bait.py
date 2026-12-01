"""New-save bait choice, legacy migration and normal inventory/rig behavior."""
import importlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs


class StarterBaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-starter-bait-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        # Actual pre-change schema: migrating must not apply the new-save grant
        # to an existing player with template consumption already recorded.
        connection = sqlite3.connect(self.db)
        with connection:
            connection.execute("""CREATE TABLE accounts(
                id INTEGER PRIMARY KEY, userid INTEGER UNIQUE, name TEXT UNIQUE,
                level INTEGER DEFAULT 2, exp INTEGER DEFAULT 0,
                money INTEGER DEFAULT 5000, gold INTEGER DEFAULT 0,
                created_at INTEGER, last_login INTEGER, steam_id TEXT)""")
            connection.execute("INSERT INTO accounts(userid,name,created_at) VALUES(1000001,'Old',1)")
        connection.close()
        self.old_uid = 1000001
        self.new_uid = accounts.create("New")
        self.old = PlayerSession("old", self.old_uid, "Old", 2)
        self.new = PlayerSession("new", self.new_uid, "New", 2)
        self.handler = Handlers(Templates())
        self.worms = {g: self.fields(el)[dtomodel.FIELD_COUNT]
                      for g, el in self.handler._backpack_template_map().items()
                      if self.fields(el).get(dtomodel.FIELD_DEF) == 16041}
        self.assertEqual(sorted(self.worms.values()), [1, 118])

    def tearDown(self):
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def fields(self, element):
        tid = int.from_bytes(element[1:5], "little")
        fields, end = dtomodel.decode_body(items.layouts(), tid, element, 5)
        self.assertEqual(end, len(element))
        return fields

    def test_migration_and_repeated_registration_preserve_existing_choice(self):
        self.assertEqual(accounts.starter_bait(self.old_uid), "worm_01")
        self.assertEqual(accounts.create("Old"), self.old_uid)
        self.assertEqual(accounts.starter_bait(self.old_uid), "worm_01")
        self.assertEqual(accounts.starter_bait(self.new_uid), "bloodworm")
        self.assertEqual(accounts.starter_bait(999), "worm_01")
        dbutil.close_cached()
        self.assertEqual(accounts.starter_bait(self.new_uid), "bloodworm")

    def test_new_and_old_accounts_receive_consistent_details_for_same_template_guids(self):
        for session, definition in ((self.new, 661), (self.old, 16041), (self.new, 661)):
            with self.subTest(userid=session.userid):
                page = self.handler._backpack_page(session)
                guids = [page[p:p + 16] for p in range(3, len(page), 16)]
                payload = self.handler._backpack_details(session, b"")
                _, array, end = dtomodel.decode_value(items.layouts(), payload)
                self.assertEqual(end, len(payload))
                fields = [row["fields"] for row in array["items"]]
                self.assertEqual([row[dtomodel.FIELD_GUID] for row in fields], guids)
                rows = {row[dtomodel.FIELD_GUID]: row for row in fields}
                self.assertEqual(len(guids), len(set(guids)))
                blood = [row for row in fields if row.get(dtomodel.FIELD_DEF) == 661]
                worms = [row for row in fields if row.get(dtomodel.FIELD_DEF) == 16041]
                # Starter bait now joins the ordinary inventory. Same-kind
                # free stacks compact, while existing mounted identities stay.
                self.assertEqual(sum(row[dtomodel.FIELD_COUNT] for row in blood),
                                 149 if definition == 661 else 30)
                self.assertEqual(sum(row[dtomodel.FIELD_COUNT] for row in worms),
                                 0 if definition == 661 else 119)

    def test_split_mount_and_replenishment_use_bloodworm_and_keep_saved_counts(self):
        stock = max(self.worms, key=self.worms.get)
        single = self.handler._split_template_bait(self.new, stock)
        self.assertEqual(inventory.find_by_guid(self.new_uid, single)["item_id"], "bloodworm")
        self.assertEqual(inventory.template_count(self.new_uid, stock), 117)
        rod = b"R" * 16
        rigs.save(self.new_uid, rod, {"type": 1, "name": "test", "comps": [[27, single, 350]]})
        self.assertEqual(self.handler._rig_bait(self.new, rod), "bloodworm")
        # Leave this converted stack as the only spare: replenishment may
        # otherwise correctly consume an earlier bloodworm stack first.
        for guid in self.handler._backpack_template_map():
            if guid != stock and self.handler._system_id_of(self.new, guid) == "bloodworm":
                inventory.set_template_count(self.new_uid, guid, 0)
                inventory.discard_template(self.new_uid, guid)
        self.handler._consume_bait(self.new, rod=rod)
        self.assertEqual(inventory.template_count(self.new_uid, stock), 0)
        self.assertEqual(inventory.find_by_guid(self.new_uid, stock)["count"], 116)
        self.assertEqual(inventory.find_by_guid(self.new_uid, single)["count"], 1)
        dbutil.close_cached()
        reconnected = Handlers(Templates())
        self.assertEqual(reconnected._system_id_of(self.new, stock), "bloodworm")
        self.assertEqual(items.element_count(reconnected._element_for_guid(self.new, stock)), 116)
        self.assertEqual(reconnected._system_id_of(self.old, stock), "worm_01")
        self.assertEqual(items.element_count(reconnected._element_for_guid(self.old, stock)), 118)

    def test_discarded_template_is_not_restored_and_purchased_worm_stays_worm(self):
        guid = next(iter(self.worms))
        inventory.discard_template(self.new_uid, guid)
        page = self.handler._backpack_page(self.new)
        self.assertNotIn(guid, [page[p:p + 16] for p in range(3, len(page), 16)])
        purchased, _ = inventory.add_purchase(self.new_uid, "worm_01", qty=5)
        self.assertEqual(self.handler._system_id_of(self.new, purchased), "worm_01")
        self.assertEqual(items.element_count(self.handler._element_for_guid(self.new, purchased)), 5)


if __name__ == "__main__":
    unittest.main()
