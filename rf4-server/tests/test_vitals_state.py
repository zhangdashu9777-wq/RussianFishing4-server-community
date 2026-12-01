"""Offline condition/consumption tests; every test uses an isolated account DB."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import os
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4state import accounts, dbutil, inventory, vitals


class VitalsStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patches = ExitStack()
        self.path = os.path.join(self.temp.name, "accounts.db")
        for module in (accounts, inventory):
            self.patches.enter_context(patch.object(module, "DB", self.path))
        self.uid = accounts.create("vitals-player")
        self.other = accounts.create("vitals-other")

    def tearDown(self):
        dbutil.close_cached()
        self.patches.close()
        self.temp.cleanup()

    def initialize(self, *, energy=.2, hunger=.5, comfort=.4, at=100):
        vitals.update_activity(self.uid, {}, now=at)
        with vitals.conn() as c:
            c.execute("UPDATE player_vitals SET energy=?,hunger=?,comfort=? WHERE userid=?",
                      (energy, hunger, comfort, self.uid))

    def food(self, count=3, owner=None):
        return inventory.add_purchase(owner or self.uid, "thermos_coffee", 0,
                                      stackable=False, qty=count)[0]

    def test_default_snapshot_does_not_create_or_advance_condition(self):
        self.assertEqual(vitals.snapshot(self.uid, now=1), vitals.DEFAULTS)
        self.assertEqual(vitals.conn().execute("SELECT COUNT(*) FROM player_vitals").fetchone()[0], 0)
        self.initialize()
        before = vitals.snapshot(self.uid)
        self.assertEqual(vitals.snapshot(self.uid, now=1e10), before)
        self.assertEqual(vitals.snapshot(self.other), vitals.DEFAULTS)
        with self.assertRaises(LookupError):
            vitals.snapshot(9999999)
        self.assertEqual(vitals.update_activity(9999999, {}, now=100)["reason"], "account_missing")

    def test_online_idle_recovers_with_hunger_but_offline_gap_does_nothing(self):
        self.initialize()
        cfg = vitals.rules()
        state = vitals.update_activity(self.uid, {}, now=110)["state"]
        hunger = .5 - 10 * cfg["hunger_loss_per_second"]
        self.assertAlmostEqual(state["hunger"], hunger)
        self.assertAlmostEqual(
            state["energy"],
            .2 + cfg["energy_restore_per_second"] * max(
                cfg["energy_restore_hunger_floor"], hunger) * 10)
        offline = vitals.update_activity(self.uid, {}, now=100_000)["state"]
        self.assertEqual(offline, state)
        online = vitals.update_activity(self.uid, {}, now=100_010)["state"]
        self.assertGreater(online["energy"], offline["energy"])
        self.assertLess(online["hunger"], offline["hunger"])

    def test_activity_is_limited_by_server_time_and_nonnegative_condition(self):
        self.initialize(energy=.8, hunger=.5)
        cfg = vitals.rules()
        running = {"energy_cost": 640000 * 24 / 3600 * 10, "elapsed": 10}
        state = vitals.update_activity(self.uid, running, now=110)["state"]
        regen = (cfg["energy_restore_per_second"]
                 * max(cfg["energy_restore_hunger_floor"],
                       .5 - 10 * cfg["hunger_loss_per_second"]) * 10)
        self.assertAlmostEqual(
            state["energy"], .8 + regen
            - cfg["activity_cost_max_per_second"] * 10)
        huge = vitals.update_activity(self.uid, {"energy_cost": 1e200, "elapsed": .001},
                                     now=120)["state"]
        self.assertGreaterEqual(huge["energy"], state["energy"] - .2)
        self.assertGreaterEqual(huge["energy"], 0)
        future = vitals.update_activity(self.uid, running, now=1e8)
        self.assertEqual(future["elapsed"], 0)
        self.assertEqual(future["state"], huge)

    def test_idle_baseline_has_no_activity_charge_and_hunger_zero_still_recovers(self):
        self.initialize(hunger=0)
        state = vitals.update_activity(self.uid, {
            "energy_cost": vitals.IDLE_EFFORT_PER_SECOND * 10, "elapsed": 10}, now=110)["state"]
        cfg = vitals.rules()
        self.assertAlmostEqual(
            state["energy"],
            .2 + cfg["energy_restore_per_second"] * cfg["energy_restore_hunger_floor"] * 10)
        self.assertEqual(state["hunger"], 0)

    def test_backward_time_cannot_create_recovery_time(self):
        self.initialize()
        before = vitals.snapshot(self.uid)
        self.assertEqual(vitals.update_activity(self.uid, {}, now=90)["state"], before)
        with vitals.conn() as c:
            self.assertEqual(c.execute("SELECT last_activity_at FROM player_vitals WHERE userid=?",
                                       (self.uid,)).fetchone()[0], 100)
        self.assertEqual(vitals.update_activity(self.uid, {}, now=100)["state"], before)

    def test_activity_retries_do_not_advance_or_recharge(self):
        self.initialize()
        report = {"energy_cost": 42666, "elapsed": 10, "client_time": 123.5, "client_tick": 123}
        first = vitals.update_activity(self.uid, report, now=110, request_id="session:1")
        retry = vitals.update_activity(self.uid, report, now=120, request_id="session:1")
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["state"], first["state"])
        new_id = vitals.update_activity(self.uid, report, now=120, request_id="session:2")
        self.assertTrue(new_id["replayed"])
        self.assertEqual(new_id["state"], first["state"])
        changed = vitals.update_activity(self.uid, {**report, "energy_cost": 0},
                                        now=120, request_id="session:1")
        self.assertEqual(changed["reason"], "request_mismatch")

    def test_owned_consumption_and_receipt_survive_reopen(self):
        self.initialize()
        guid = self.food(2)
        effect = {"energy_delta": .4, "hunger_delta": .3, "comfort_delta": .5}
        first = vitals.consume(self.uid, guid, effect, now=100, request_id="eat:1")
        self.assertTrue(first["ok"])
        self.assertEqual(first["item"], {"guid": guid, "item_id": "thermos_coffee",
                                         "remaining": 1, "template": False})
        self.assertFalse(first["removed"])
        self.assertAlmostEqual(first["state"]["energy"], .6)
        self.assertAlmostEqual(first["state"]["hunger"], .8)
        self.assertAlmostEqual(first["state"]["comfort"], .9)
        last = vitals.consume(self.uid, guid, effect, now=100, request_id="eat:2")
        self.assertTrue(last["removed"])
        self.assertEqual(last["state"]["energy"], 1)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        dbutil.close_cached()
        retry = vitals.consume(self.uid, guid, {}, now=10000, request_id="eat:2")
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["state"], last["state"])
        self.assertEqual(vitals.recall_consume(self.uid, "eat:2"), retry)
        self.assertIsNone(vitals.recall_consume(self.other, "eat:2"))
        self.assertEqual(vitals.consume(self.uid, guid, effect, now=10000)["reason"], "not_owned")

    def test_template_quantity_and_discard_survive_queries_and_retries(self):
        self.initialize()
        vitals.update_activity(self.other, {}, now=100)
        with vitals.conn() as c:
            c.execute("UPDATE player_vitals SET hunger=.5 WHERE userid=?", (self.other,))
        guid = uuid.uuid4().bytes
        template = {"item_id": "apples", "count": 2}
        first = vitals.consume(self.uid, guid, {}, now=100, template=template, request_id="template:1")
        self.assertEqual(first["item"]["remaining"], 1)
        self.assertEqual(inventory.template_count(self.uid, guid), 1)
        second = vitals.consume(self.uid, guid, {}, now=100, template=template, request_id="template:2")
        self.assertTrue(second["removed"])
        self.assertEqual(inventory.template_count(self.uid, guid), 0)
        self.assertIn(guid, inventory.discarded_guids(self.uid))
        self.assertTrue(vitals.consume(self.uid, guid, {}, template=template,
                                      request_id="template:2", now=100)["replayed"])
        self.assertEqual(vitals.consume(self.uid, guid, {}, template=template, now=100)["reason"],
                         "discarded")
        # Captured template GUIDs may be shared, but each account has its own counts.
        other = vitals.consume(self.other, guid, {}, template=template, now=100)
        self.assertEqual(other["item"]["remaining"], 1)

    def test_invalid_ownership_empty_and_discarded_items_do_not_apply_effect(self):
        self.initialize()
        foreign = self.food(owner=self.other)
        before = vitals.snapshot(self.uid)
        effect = {"energy_delta": 1}
        for template in (None, {"item_id": "thermos_coffee", "count": 100}):
            self.assertEqual(vitals.consume(self.uid, foreign, effect, template=template,
                                           now=110)["reason"], "not_owned")
        missing = uuid.uuid4().bytes
        self.assertEqual(vitals.consume(self.uid, missing, effect, now=110)["reason"], "not_owned")
        self.assertEqual(vitals.consume(self.uid, missing, effect, now=110,
                                       template={"item_id": "apples", "count": 0})["reason"], "empty")
        guid = self.food()
        inventory.discard_template(self.uid, guid)
        self.assertEqual(vitals.consume(self.uid, guid, effect, now=110)["reason"], "discarded")
        self.assertEqual(vitals.snapshot(self.uid), before)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 3)

    def test_cure_only_clears_confirmed_neutral_condition_fields(self):
        self.initialize()
        with vitals.conn() as c:
            c.execute("UPDATE player_vitals SET gcljiimpfdm=.4,cogbdbniaop=.7,luck_penalty=.2 "
                      "WHERE userid=?", (self.uid,))
        result = vitals.consume(self.uid, self.food(1), {"cure": True}, now=100)
        self.assertEqual(result["state"]["gcljiimpfdm"], 0)
        self.assertEqual(result["state"]["cogbdbniaop"], 0)
        self.assertEqual(result["state"]["luck_penalty"], .2)
        self.assertEqual(result["state"]["hunger"], .5)

    def test_failure_after_inventory_change_rolls_back_everything(self):
        self.initialize()
        guid = self.food(1)
        before = vitals.snapshot(self.uid)
        with patch.object(vitals, "_save", side_effect=RuntimeError("simulated failed write")):
            with self.assertRaises(RuntimeError):
                vitals.consume(self.uid, guid, {"energy_delta": 1}, request_id="failed", now=110)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 1)
        self.assertEqual(vitals.snapshot(self.uid), before)
        self.assertIsNone(vitals.recall_consume(self.uid, "failed"))

    def test_concurrent_duplicate_consumption_only_uses_one_portion(self):
        self.initialize()
        guid = self.food(3)
        def eat(_):
            try:
                return vitals.consume(self.uid, guid, {"energy_delta": .1},
                                      now=100, request_id="same")
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(eat, range(4)))
        self.assertTrue(all(row["ok"] for row in results))
        self.assertEqual(sum(not row["replayed"] for row in results), 1)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 2)
        self.assertAlmostEqual(vitals.snapshot(self.uid)["energy"], .3)

    def test_request_ids_cannot_be_reused_for_another_guid_or_operation(self):
        self.initialize()
        first, other = self.food(), self.food()
        vitals.consume(self.uid, first, {}, now=100, request_id="unique")
        self.assertEqual(vitals.consume(self.uid, other, {}, now=100,
                                       request_id="unique")["reason"], "request_mismatch")
        self.assertEqual(vitals.update_activity(self.uid, {}, now=100,
                                               request_id="unique")["reason"], "request_mismatch")
        self.assertEqual(inventory.find_by_guid(self.uid, other)["count"], 3)

    def test_nonfinite_effects_and_activity_are_rejected_without_changes(self):
        self.initialize()
        guid = self.food()
        before = vitals.snapshot(self.uid)
        for bad in (float("nan"), float("inf"), True, "1"):
            with self.assertRaises(ValueError):
                vitals.consume(self.uid, guid, {"energy_delta": bad}, now=100)
            with self.assertRaises(ValueError):
                vitals.update_activity(self.uid, {"energy_cost": bad}, now=100)
        for bad in ({"cure": 1}, {"energy": 1}, {"arbitrary": 5}):
            with self.assertRaises(ValueError):
                vitals.consume(self.uid, guid, bad, now=100)
        self.assertEqual(vitals.snapshot(self.uid), before)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 3)

    def test_eating_does_not_erase_activity_since_previous_report(self):
        self.initialize(energy=.8)
        guid = self.food(1)
        vitals.consume(self.uid, guid, {}, now=110, request_id="eat-between-reports")
        result = vitals.update_activity(self.uid, {
            "energy_cost": 640000 * 24 / 3600 * 12.5, "elapsed": 12.5}, now=112.5)
        self.assertEqual(result["elapsed"], 12.5)
        cfg = vitals.rules()
        restore = cfg["energy_restore_per_second"]
        floor = cfg["energy_restore_hunger_floor"]
        expect = (.8 + restore * max(floor, .5 - 10 * cfg["hunger_loss_per_second"]) * 10
                  + restore * max(floor, .5 - 12.5 * cfg["hunger_loss_per_second"]) * 2.5
                  - cfg["activity_cost_max_per_second"] * 12.5)
        self.assertAlmostEqual(result["state"]["energy"], expect)
        self.assertAlmostEqual(result["state"]["hunger"],
                               .5 - 12.5 * cfg["hunger_loss_per_second"])

    def test_activity_receipt_cap_preserves_consumption_and_scope_replay_protection(self):
        self.initialize(energy=.8)
        vitals.consume(self.uid, self.food(1), {}, now=100, request_id="consume-forever")
        for sequence in range(1, 151):
            vitals.update_activity(self.uid, {"energy_cost": 0, "elapsed": 12.5,
                "client_time": sequence * 12.5, "client_tick": sequence * 12},
                now=100 + sequence * 12.5, request_id=f"scope-a:{sequence}")
        c = vitals.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM vitals_requests WHERE operation='activity'")
                         .fetchone()[0], 128)
        self.assertIsNotNone(vitals.recall_consume(self.uid, "consume-forever"))
        self.assertIsNone(c.execute("SELECT 1 FROM vitals_requests WHERE request_id='scope-a:1'")
                          .fetchone())
        before = vitals.snapshot(self.uid)
        replay = vitals.update_activity(self.uid, {"energy_cost": 1e9, "elapsed": 12.5,
            "client_time": 12.5, "client_tick": 12}, now=1987.5, request_id="scope-a:1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(vitals.snapshot(self.uid), before)
        # A client restart has a new scope and its sequence/time can restart.
        restarted = vitals.update_activity(self.uid, {"energy_cost": 0, "elapsed": 12.5,
            "client_time": 12.5, "client_tick": 12}, now=1987.5, request_id="scope-b:1")
        self.assertFalse(restarted["replayed"])
        before = vitals.snapshot(self.uid)
        old_scope = vitals.update_activity(self.uid, {"energy_cost": 1e9, "elapsed": 12.5},
                                          now=2000, request_id="scope-a:1")
        self.assertTrue(old_scope["replayed"])
        self.assertEqual(vitals.snapshot(self.uid), before)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM vitals_activity_scopes").fetchone()[0], 2)

    def test_unstructured_activity_ids_are_not_unsafely_pruned(self):
        for sequence in range(130):
            vitals.update_activity(self.uid, {}, now=100, request_id=f"plain-{sequence}")
        count = vitals.conn().execute("SELECT COUNT(*) FROM vitals_requests").fetchone()[0]
        self.assertEqual(count, 130)
        self.assertTrue(vitals.update_activity(self.uid, {}, now=1000,
                                               request_id="plain-0")["replayed"])

    def test_migration_of_initial_schema_keeps_condition_and_request_watermarks(self):
        # Re-create only this new feature's initial schema, before first conn().
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE player_vitals(userid INTEGER PRIMARY KEY,energy REAL,hunger REAL,"
                      "comfort REAL,luck_penalty REAL,gcljiimpfdm REAL,cogbdbniaop REAL,"
                      "temperature REAL,last_activity_at REAL,last_report TEXT)")
            c.execute("INSERT INTO player_vitals VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (self.uid, .4, .5, 1, 0, 0, 0, 15, 100, '[10.0, 10]'))
            c.execute("CREATE TABLE vitals_requests(userid INTEGER,request_id TEXT,operation TEXT,"
                      "signature TEXT,result TEXT,created_at REAL,PRIMARY KEY(userid,request_id))")
            for sequence in range(140):
                c.execute("INSERT INTO vitals_requests VALUES(?,?,?,?,?,?)",
                          (self.uid, f"old-scope:{sequence}", "activity", "{}",
                           json.dumps({"ok": True, "state": dict(vitals.DEFAULTS), "replayed": False}),
                           sequence))
        self.assertEqual(vitals.snapshot(self.uid)["energy"], .4)
        row = vitals.conn().execute("SELECT condition_at,last_report_at FROM player_vitals").fetchone()
        self.assertEqual(tuple(row), (100, 100))
        self.assertEqual(vitals.conn().execute("SELECT COUNT(*) FROM vitals_requests").fetchone()[0], 128)
        result = vitals.update_activity(self.uid, {}, now=110, request_id="old-scope:0")
        self.assertTrue(result["replayed"])
        self.assertEqual(result["state"]["energy"], .4)


if __name__ == "__main__":
    unittest.main()
