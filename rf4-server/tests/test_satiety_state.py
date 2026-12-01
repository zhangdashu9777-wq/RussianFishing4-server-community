"""Food satiety checks use isolated databases and never launch the client."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from rf4state import accounts, dbutil, inventory, vitals


class SatietyStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patches = ExitStack()
        path = os.path.join(self.temp.name, "accounts.db")
        for module in (accounts, inventory):
            self.patches.enter_context(patch.object(module, "DB", path))
        self.uid = accounts.create("satiety-player")

    def tearDown(self):
        dbutil.close_cached()
        self.patches.close()
        self.temp.cleanup()

    def initialize(self, *, hunger=1.0, energy=.1, at=100):
        vitals.update_activity(self.uid, {}, now=at)
        with vitals.conn() as c:
            c.execute("UPDATE player_vitals SET hunger=?,energy=? WHERE userid=?",
                      (hunger, energy, self.uid))

    def food(self, count=4, item_id="loaf"):
        return inventory.add_purchase(self.uid, item_id, 0, stackable=False, qty=count)[0]

    def condition_row(self):
        row = vitals.conn().execute("SELECT * FROM player_vitals WHERE userid=?",
                                    (self.uid,)).fetchone()
        return dict(row) if row is not None else None

    def assert_full(self, result, guid, count, *, template=False, item_id="loaf"):
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "player_full")
        self.assertFalse(result["removed"])
        self.assertEqual(result["item"], {"guid": guid, "item_id": item_id,
                                         "remaining": count, "template": template})

    def test_default_full_rejects_without_creating_condition_or_using_item(self):
        guid = self.food()
        with patch.object(vitals, "_save", side_effect=AssertionError("must not save")), \
                patch.object(vitals, "_advance", side_effect=AssertionError("must not advance")):
            result = vitals.consume(self.uid, guid, {"energy_delta": .5, "hunger_delta": .3},
                                    now=100, request_id="default-full")
        self.assert_full(result, guid, 4)
        self.assertFalse(result["replayed"])
        self.assertEqual(result["state"], vitals.DEFAULTS)
        self.assertIsNone(self.condition_row())
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 4)
        self.assertEqual(vitals.recall_consume(self.uid, "default-full"),
                         {**result, "replayed": True})

    def test_food_below_full_applies_once_and_caps_at_full(self):
        self.initialize(hunger=.85)
        guid = self.food()
        first = vitals.consume(self.uid, guid, {"energy_delta": .2, "hunger_delta": .3},
                               now=100, request_id="fill")
        self.assertTrue(first["ok"])
        self.assertEqual(first["state"]["hunger"], 1.0)
        self.assertAlmostEqual(first["state"]["energy"], .3)
        self.assertEqual(first["item"]["remaining"], 3)
        before = self.condition_row()
        # Advancing the food clock first would incorrectly allow every click.
        for number, now in enumerate((100.001, 100.002, 101, 130, 1e8)):
            result = vitals.consume(self.uid, guid, {"energy_delta": .2, "hunger_delta": .3},
                                    now=now, request_id=f"full-click-{number}")
            self.assert_full(result, guid, 3)
            self.assertEqual(result["state"], first["state"])
            self.assertEqual(self.condition_row(), before)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 3)

    def test_exactly_full_is_the_only_food_cutoff(self):
        self.initialize(hunger=.999999999)
        guid = self.food(1)
        result = vitals.consume(self.uid, guid, {"hunger_delta": .01}, now=100)
        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        self.assertEqual(result["state"]["hunger"], 1)

    def test_rejection_survives_reopen_and_activity_requires_a_new_request(self):
        self.initialize()
        guid = self.food()
        effect = {"energy_delta": .2, "hunger_delta": .3}
        refused = vitals.consume(self.uid, guid, effect, now=100, request_id="refused")
        self.assert_full(refused, guid, 4)
        dbutil.close_cached()
        self.assertEqual(vitals.recall_consume(self.uid, "refused"),
                         {**refused, "replayed": True})
        active = vitals.update_activity(self.uid, {}, now=101, request_id="activity:1")
        self.assertLess(active["state"]["hunger"], 1)
        before = self.condition_row()
        retry = vitals.consume(self.uid, guid, effect, now=101, request_id="refused")
        self.assertEqual(retry, {**refused, "replayed": True})
        self.assertEqual(self.condition_row(), before)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 4)
        fresh = vitals.consume(self.uid, guid, effect, now=101, request_id="fresh")
        self.assertTrue(fresh["ok"])
        self.assertEqual(fresh["item"]["remaining"], 3)
        self.assertEqual(fresh["state"]["hunger"], 1)

    def test_concurrent_distinct_requests_stop_when_food_fills_the_player(self):
        self.initialize(hunger=.6)
        guid = self.food(12)
        gate = threading.Barrier(8)

        def eat(number):
            try:
                gate.wait(timeout=10)
                return vitals.consume(self.uid, guid,
                                      {"hunger_delta": .2, "energy_delta": .1},
                                      now=100, request_id=f"concurrent-{number}")
            finally:
                dbutil.close_cached()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(eat, range(8)))
        self.assertEqual(sum(result["ok"] for result in results), 2)
        for result in results:
            self.assertFalse(result["replayed"])
            if not result["ok"]:
                self.assert_full(result, guid, 10)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 10)
        self.assertEqual(vitals.snapshot(self.uid)["hunger"], 1)
        self.assertAlmostEqual(vitals.snapshot(self.uid)["energy"], .3)
        receipts = vitals.conn().execute("SELECT COUNT(*) FROM vitals_requests "
                                        "WHERE operation='consume'").fetchone()[0]
        self.assertEqual(receipts, 8)

    def test_full_template_food_never_creates_count_or_discards_last_portion(self):
        self.initialize()
        before = self.condition_row()
        guid = uuid.uuid4().bytes
        template = {"item_id": "apples", "count": 1}
        result = vitals.consume(self.uid, guid, {"hunger_delta": .3}, template=template,
                                now=110, request_id="template-full")
        self.assert_full(result, guid, 1, template=True, item_id="apples")
        self.assertIsNone(inventory.template_count(self.uid, guid))
        self.assertNotIn(guid, inventory.discarded_guids(self.uid))
        self.assertEqual(self.condition_row(), before)
        dbutil.close_cached()
        retry = vitals.consume(self.uid, guid, {}, template=template,
                               now=10000, request_id="template-full")
        self.assertEqual(retry, {**result, "replayed": True})
        self.assertIsNone(inventory.template_count(self.uid, guid))
        self.assertNotIn(guid, inventory.discarded_guids(self.uid))

    def test_full_template_receipt_reports_saved_count_not_captured_default(self):
        guid = uuid.uuid4().bytes
        with vitals.conn() as c:
            c.execute("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?)",
                      (self.uid, guid, 2))
        result = vitals.consume(self.uid, guid, {}, now=100,
                                template={"item_id": "apples", "count": 99})
        self.assert_full(result, guid, 2, template=True, item_id="apples")
        self.assertEqual(inventory.template_count(self.uid, guid), 2)

    def test_drink_and_special_remain_usable_when_full(self):
        self.initialize()
        with vitals.conn() as c:
            c.execute("UPDATE player_vitals SET gcljiimpfdm=.5,cogbdbniaop=.2 "
                      "WHERE userid=?", (self.uid,))
        drink = self.food(1, "thermos_coffee")
        result = vitals.consume(self.uid, drink, {"energy_delta": .3},
                                food_kind=2, now=100, request_id="drink")
        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        self.assertAlmostEqual(result["state"]["energy"], .4)
        self.assertEqual(result["state"]["hunger"], 1)
        pill = self.food(1, "aspirin")
        result = vitals.consume(self.uid, pill, {"cure": True},
                                food_kind=3, now=100, request_id="pill")
        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        self.assertEqual(result["state"]["hunger"], 1)
        self.assertEqual(result["state"]["gcljiimpfdm"], 0)
        self.assertEqual(result["state"]["cogbdbniaop"], 0)
        self.assertAlmostEqual(result["state"]["energy"], .4)

    def test_legacy_success_receipt_replays_even_at_full_and_without_item(self):
        self.initialize()
        guid = uuid.uuid4().bytes
        old = {"ok": True, "replayed": False, "state": {**vitals.DEFAULTS, "energy": .7},
               "item": {"guid": guid.hex(), "item_id": "loaf", "remaining": 0,
                        "template": False}, "removed": True}
        with vitals.conn() as c:
            c.execute("INSERT INTO vitals_requests(userid,request_id,operation,signature,"
                      "result,created_at) VALUES(?,?,?,?,?,?)",
                      (self.uid, "legacy-success", "consume", guid.hex(), json.dumps(old), 90))
        before = self.condition_row()
        result = vitals.consume(self.uid, guid, {"hunger_delta": .3},
                                now=110, request_id="legacy-success")
        self.assertTrue(result["ok"])
        self.assertTrue(result["replayed"])
        self.assertEqual(result["item"]["guid"], guid)
        self.assertEqual(result["state"]["energy"], .7)
        self.assertEqual(self.condition_row(), before)

    def test_failed_receipt_cannot_be_reused_for_another_guid(self):
        first, second = self.food(), self.food()
        vitals.consume(self.uid, first, {}, now=100, request_id="bound-full")
        retry = vitals.consume(self.uid, second, {}, now=100, request_id="bound-full")
        self.assertEqual(retry["reason"], "request_mismatch")
        self.assertEqual(inventory.find_by_guid(self.uid, second)["count"], 4)
        self.assertIsNone(self.condition_row())

    def test_invalid_food_kind_has_no_side_effects(self):
        guid = self.food()
        for kind in (0, 4, -1, True, False, 1.0, "1", None):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                vitals.consume(self.uid, guid, {}, now=100, food_kind=kind)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 4)
        self.assertIsNone(self.condition_row())
        self.assertEqual(vitals.conn().execute("SELECT COUNT(*) FROM vitals_requests").fetchone()[0], 0)

    def test_receipt_write_failure_rolls_back_success_and_full_rejection(self):
        record = vitals._record

        def fail_after_record(*args):
            record(*args)
            raise RuntimeError("receipt commit failed")

        for hunger in (.5, 1.0):
            with self.subTest(hunger=hunger):
                self.initialize(hunger=hunger)
                guid = self.food(1)
                before = self.condition_row()
                request_id = f"failed-{hunger}"
                with patch.object(vitals, "_record", side_effect=fail_after_record):
                    with self.assertRaises(RuntimeError):
                        vitals.consume(self.uid, guid, {"energy_delta": .2, "hunger_delta": .5},
                                       now=100, request_id=request_id)
                self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 1)
                self.assertEqual(self.condition_row(), before)
                self.assertIsNone(vitals.recall_consume(self.uid, request_id))


if __name__ == "__main__":
    unittest.main()
