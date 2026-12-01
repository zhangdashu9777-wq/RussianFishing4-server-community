"""Atomic spare kits, persistent receipts and cooldowns on disposable accounts."""
import concurrent.futures
import importlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

from rf4server import dtomodel, items
from rf4state import accounts, dbutil, inventory, rigs, sparetackle


SPECS = [
    {"slot": "rod", "item_id": "surv_rod", "count": 1},
    {"slot": "line", "item_id": "surv_f_line", "count": 100},
    {"slot": "bob", "item_id": "surv_bob", "count": 1},
    {"slot": "hook", "item_id": "surv_hook", "count": 1},
    {"slot": "bait", "item_id": "bloodworm", "count": 1},
]
RIG = {"rod": "rod", "type": 1, "name": "rig_FloatSimple", "line": "line",
       "reel": None, "comps": [(28, "bob", 125), (12, "hook", 250), (27, "bait", 350)]}
SPIN_SPECS = [
    {"slot": "rod", "item_id": "old_spinrod", "count": 1},
    {"slot": "line", "item_id": "surv_f_line", "count": 100},
    {"slot": "reel", "item_id": "old_spinreel", "count": 1},
    {"slot": "lure", "item_id": "old_spinnerlure", "count": 1},
]
SPIN_RIG = {"rod": "rod", "type": 5, "name": "rig_Lure", "line": "line",
            "reel": "reel", "comps": [(17, "lure", 300)]}


class SpareTackleStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-spare-tackle-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("spare-kit")
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def claim(self, *, userid=None, kind="float", **kwargs):
        return sparetackle.claim(userid or self.uid, kind,
            SPECS if kind == "float" else SPIN_SPECS,
            RIG if kind == "float" else SPIN_RIG, **kwargs)

    def count(self, table):
        return sparetackle.conn().execute("SELECT count(*) FROM " + table).fetchone()[0]

    def test_complete_kit_uses_distinct_owned_guids_real_line_length_and_saved_rig(self):
        balance = accounts.get_money(self.uid)
        seen = []
        def prepare(c, result):
            self.assertTrue(c.in_transaction)
            self.assertEqual(c.execute("SELECT count(*) FROM inventory WHERE userid=?", (self.uid,)).fetchone()[0], 5)
            self.assertIsNotNone(c.execute("SELECT 1 FROM rod_rigs WHERE userid=? AND rod_guid=?",
                                          (self.uid, result["rod_guid"])).fetchone())
            seen.append(result["rod_guid"])
        result = self.claim(now=1000, prepare=prepare)
        self.assertTrue(result["awarded"])
        self.assertEqual(seen, [result["rod_guid"]])
        rows = inventory.list_items(self.uid)
        self.assertEqual(len(rows), 5)
        self.assertEqual(len({bytes(row["guid"]) for row in rows}), 5)
        self.assertEqual(next(row["count"] for row in rows if row["item_id"] == "surv_f_line"), 100)
        self.assertEqual({row["price"] for row in rows}, {0})
        self.assertEqual(accounts.get_money(self.uid), balance)
        self.assertEqual(rigs.load(self.uid, result["rod_guid"]), result["rig"])
        self.assertEqual(items.rig_guids(result["rig"]), {bytes(row["guid"]) for row in rows} - {result["rod_guid"]})

    def test_repeated_request_never_regrants_even_after_cooldown_or_item_removal(self):
        first = self.claim(now=1000, request_id="request-a")
        removed = first["entries"][0]
        inventory.consume(self.uid, removed["guid"], removed["count"])
        prepare = Mock(side_effect=AssertionError("replay should not prepare a new grant"))
        replay = self.claim(now=10000, request_id="request-a", prepare=prepare)
        self.assertTrue(replay["allowed"])
        self.assertFalse(replay["awarded"])
        self.assertEqual(replay["entries"], first["entries"])
        self.assertEqual(replay["rig"], first["rig"])
        self.assertEqual(len(inventory.list_items(self.uid)), 4)
        self.assertEqual(self.count("spare_tackle_claims"), 1)
        prepare.assert_not_called()

    def test_cooldown_boundary_clock_reversal_and_two_kinds_are_independent(self):
        first = self.claim(now=1000)
        prepare = Mock(side_effect=AssertionError("cooldown should not prepare"))
        blocked = self.claim(now=4599.25, prepare=prepare)
        self.assertEqual((blocked["allowed"], blocked["reason"], blocked["remaining"]), (False, "cooldown", 1))
        self.assertEqual(self.claim(now=999)["remaining"], 3601)
        self.assertTrue(self.claim(kind="spin", now=1000)["awarded"])
        again = self.claim(now=4600)
        self.assertTrue(again["awarded"])
        self.assertNotEqual(first["rod_guid"], again["rod_guid"])
        self.assertEqual(len(inventory.list_items(self.uid)), 14)
        prepare.assert_not_called()

    def test_receipts_and_cooldown_survive_connection_restart_and_isolate_accounts(self):
        first = self.claim(now=1000, request_id="same-request")
        dbutil.close_cached()
        self.assertEqual(self.claim(now=1100)["remaining"], 3500)
        self.assertEqual(self.claim(now=1100, request_id="same-request")["rod_guid"], first["rod_guid"])
        other = accounts.create("another-spare-kit")
        from tests.legacyfixture import legacy_start
        legacy_start(other)
        second = self.claim(userid=other, now=1100, request_id="same-request")
        self.assertTrue(second["awarded"])
        self.assertNotEqual(second["rod_guid"], first["rod_guid"])
        self.assertEqual(len(inventory.list_items(self.uid)), 5)
        self.assertEqual(len(inventory.list_items(other)), 5)

    def test_failed_native_encoding_rolls_back_inventory_rig_and_cooldown(self):
        def failed(c, result):
            self.assertTrue(c.in_transaction)
            self.assertEqual(len(result["entries"]), 5)
            raise ValueError("native response cannot be encoded")
        with self.assertRaisesRegex(ValueError, "cannot be encoded"):
            self.claim(now=1000, request_id="failed", prepare=failed)
        for table in ("inventory", "rod_rigs", "spare_tackle_claims"):
            self.assertEqual(self.count(table), 0, table)
        self.assertTrue(self.claim(now=1000, request_id="failed")["awarded"])

    def test_partial_rig_write_failure_cannot_leave_items_or_receipts(self):
        original = rigs.save
        def failed(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("after rig persistence")
        with patch.object(rigs, "save", side_effect=failed), self.assertRaisesRegex(RuntimeError, "rig persistence"):
            self.claim(now=1000)
        for table in ("inventory", "rod_rigs", "spare_tackle_claims"):
            self.assertEqual(self.count(table), 0, table)

    def test_two_connections_racing_create_only_one_kit(self):
        sparetackle.conn()
        barrier = threading.Barrier(2)
        def run(request):
            try:
                barrier.wait(timeout=10)
                return self.claim(now=1000, request_id=request)
            finally:
                dbutil.close_cached()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run, request) for request in ("first", "second")]
            results = [job.result(timeout=20) for job in jobs]
        self.assertEqual(sum(result["awarded"] for result in results), 1)
        self.assertEqual({result["reason"] for result in results}, {"granted", "cooldown"})
        self.assertEqual(self.count("inventory"), 5)
        self.assertEqual(self.count("rod_rigs"), 1)
        self.assertEqual(self.count("spare_tackle_claims"), 1)

    def test_unknown_account_bad_references_and_cross_kind_replay_do_not_grant(self):
        with self.assertRaises(LookupError):
            self.claim(userid=999999, now=1000)
        with self.assertRaises(ValueError):
            sparetackle.claim(self.uid, "float", SPECS, {**RIG, "line": "missing"}, now=1000)
        with self.assertRaises(ValueError):
            sparetackle.claim(self.uid, "float", SPECS, {**RIG, "line": "rod"}, now=1000)
        self.assertEqual(self.count("inventory"), 0)
        self.claim(now=1000, request_id="request")
        with self.assertRaisesRegex(ValueError, "different kind"):
            self.claim(kind="spin", now=1000, request_id="request")
        self.assertEqual(self.count("inventory"), 5)

    def test_bamboo_has_no_neighboring_feeder_ring_and_spin_keeps_its_real_ring(self):
        items.reload_tables()
        for sid, expected in (("surv_rod", None), ("old_spinrod", "sssr_rings_spin")):
            element = items.build_element(sid, uuid.uuid4().bytes, keep_nested=True)
            _, decoded, end = dtomodel.decode_value(items.layouts(), element)
            self.assertEqual(end, len(element))
            ring = decoded["fields"]["ddbadcmdkcl"]
            if expected is None:
                self.assertIsNone(ring)
            else:
                self.assertEqual(items.def_index_map()[ring["fields"][dtomodel.FIELD_DEF]], expected)


if __name__ == "__main__":
    unittest.main()
