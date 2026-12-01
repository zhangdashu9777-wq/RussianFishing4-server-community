"""Management-office spare gear through native RPCs and disposable saves."""
import importlib
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, handlers, items
from rf4server.templates import Templates
from rf4state import accounts, dbutil, equipment, inventory, places, rigs


REAL_THREAD = threading.Thread


def enc_int(value):
    return bytes((px.T_INT32,)) + px.i32(value)


class SpareTackleIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()
        cls.layouts = items.layouts()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-spare-tackle-")
        self.addCleanup(self.tmp.cleanup)
        self.patches = []
        root = Path(__file__).resolve().parents[1]
        environment = patch.dict(os.environ, {
            "RF4_LOG_DIR": str(Path(self.tmp.name) / "logs"),
            "RF4_STREAM_STATE_FILE": str(Path(self.tmp.name) / "streams.pkl"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        # Redirect every state module before constructing a handler or opening
        # a database; future receipt/state modules are isolated automatically.
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                change.start()
                self.addCleanup(change.stop)
        self.addCleanup(dbutil.close_cached)
        self.jobs, self.pushes = [], []
        self.now = 1793760000.0
        for change in (patch.object(handlers.threading, "Thread", side_effect=self.capture_thread),
                       patch.object(handlers.time, "sleep", return_value=None),
                       patch("time.time", side_effect=lambda: self.now)):
            change.start()
            self.addCleanup(change.stop)
        self.uid = accounts.create("spare-tackle", level=1)
        self.other_uid = accounts.create("spare-tackle-other", level=1)
        self.sess = handlers.PlayerSession("spare-tackle", self.uid, "spare-tackle", 1)
        places.save(self.uid, places.DEFAULT_PLACE)
        self.h = self.new_handler()
        # Starter-bait migration is unrelated to claiming management gear.
        self.page()
        self.jobs.clear()
        self.pushes.clear()

    def capture_thread(self, *, target, **kwargs):
        thread = Mock()
        thread.start.side_effect = lambda: self.jobs.append(target)
        return thread

    def new_handler(self, session=None):
        handler = handlers.Handlers(self.templates)
        handler._conn = Mock(session=session or self.sess)
        handler._conn.push.side_effect = lambda main, sub, body: self.pushes.append((main, sub, body))
        return handler

    def call(self, command, *args, handler=None, session=None):
        return (handler or self.h).handle(
            command, px.REQUEST_PREFIX + px.encode_args(list(args), tail=0), session or self.sess)

    def decode(self, payload):
        self.assertIsInstance(payload, bytes)
        _kind, obj, end = dtomodel.decode_value(self.layouts, payload)
        self.assertEqual(end, len(payload))
        return obj

    def page(self, *, handler=None, session=None):
        payload = self.call("4/4", enc_int(0), handler=handler, session=session)
        self.assertEqual(payload[0], 6)
        count = struct.unpack_from("<H", payload, 1)[0]
        self.assertEqual(len(payload), 3 + count * 16)
        return [payload[pos:pos + 16] for pos in range(3, len(payload), 16)]

    def details(self, guids, *, handler=None, session=None):
        array = b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
        result = self.decode(self.call("4/5", enc_int(0), array, handler=handler, session=session))
        return {obj["fields"][dtomodel.FIELD_GUID]: obj for obj in result["items"]}

    def rows(self, userid=None):
        return [dict(row) for row in inventory.list_items(self.uid if userid is None else userid)]

    def saved_state(self):
        """Compare logical account rows, allowing harmless empty-table creation."""
        c = inventory.conn()
        result = {}
        for record in c.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            name = record[0]
            quoted = '"' + name.replace('"', '""') + '"'
            columns = {row[1] for row in c.execute("PRAGMA table_info(" + quoted + ")")}
            if "userid" not in columns:
                continue
            rows = [tuple(row) for row in c.execute("SELECT * FROM " + quoted + " WHERE userid=?",
                                                    (self.uid,))]
            if rows:
                result[name] = sorted(rows, key=repr)
        return result

    def run_jobs(self):
        while self.jobs:
            self.jobs.pop(0)()

    def inventory_pushes(self):
        result = {}
        for main, sub, payload in self.pushes:
            if (main, sub) != (4, 22):
                continue
            kind, array, end = dtomodel.decode_value(self.layouts, payload)
            self.assertEqual(kind, "arr")
            self.assertEqual(payload[end:], b"\x01")
            result.update({obj["fields"][dtomodel.FIELD_GUID]: obj for obj in array["items"]})
        return result

    def assert_complete_cast(self, rod):
        rig = rigs.load(self.uid, rod)
        self.assertIsNotNone(rig)
        wanted = items.rig_guids(rig) | {rod}
        owned = {row["guid"] for row in self.rows()}
        self.assertTrue(wanted <= owned)
        self.assertIsNotNone(rig.get("line"))
        self.assertTrue(rig.get("comps"))
        details = self.details(sorted(wanted))
        self.assertEqual(set(details), wanted)
        for guid, obj in details.items():
            fields = obj["fields"]
            self.assertEqual(fields[dtomodel.FIELD_CONTAINER], 0)
            if guid != rod:
                self.assertEqual(fields["odflendafcg"], rod)
        body = dtomodel.encode_body(self.layouts, 19, {
            "fipljlpnfmc": 25.0, "cdhmoecfblh": 0.0,
            "bopigefkkom": 800.0, "ceicchfhpld": -500.0,
            "kjfbhckmolp": 123.0, "gedbgppklao": "test_water"})
        response = self.decode(self.call("14/2", b"\x0c" + rod,
                                        px.enc_object(19, body), b"\x0d" + px.i32(123)))
        self.assertEqual(response["type"], 800)
        cast_items = response["fields"]["pbhkmflbgfb"]["items"]
        self.assertEqual({obj["fields"][dtomodel.FIELD_GUID] for obj in cast_items}, wanted)
        # Background bite workers remain queued: this is an offline cast and
        # complete-rig check, not a game launch or a running fishing loop.
        return rig

    def check_claim_delivery(self, command):
        prior_rows = {row["guid"]: row for row in self.rows()}
        before = set(prior_rows)
        # Native no-argument callbacks accept System.Object and do not read an
        # inventory DTO from the result. Explicit item push is essential.
        response = self.call(command)
        self.assertEqual(response, b"\x00")
        added = {row["guid"] for row in self.rows()} - before
        self.assertTrue(added, "successful claim must persist account-owned items")
        self.assertTrue(added <= set(self.page()))
        self.assertEqual(set(self.details(sorted(added))), added)
        self.run_jobs()
        self.assertTrue(added <= set(self.inventory_pushes()),
                        "the native generic callback does not install returned items")
        current = {row["guid"]: row for row in self.rows()}
        changed = {guid for guid, row in current.items()
                   if guid not in prior_rows or row["count"] != prior_rows[guid]["count"]}
        self.assertTrue(changed <= set(self.inventory_pushes()),
                        "compacted spare bait must refresh its actual surviving stack")
        rods = [guid for guid in added if rigs.load(self.uid, guid) is not None]
        self.assertEqual(len(rods), 1)
        rig = self.assert_complete_cast(rods[0])
        self.assertEqual(current[rig["line"]]["count"], 100)
        self.assertEqual(items.element_count(self.h._element_for_guid(self.sess, rig["line"])), 100)
        if command == "3/14":
            bait = accounts.starter_bait(self.uid)
            old_quantity = sum(row["count"] for row in prior_rows.values() if row["item_id"] == bait)
            quantity = sum(row["count"] for row in current.values() if row["item_id"] == bait)
            self.assertEqual(quantity - old_quantity, 30)
            bait_guid = next(guid for category, guid, _slot in rig["comps"] if category == 27)
            self.assertEqual((current[bait_guid]["item_id"], current[bait_guid]["count"]), (bait, 1))
            self.assertIsNone(rig["reel"])
        else:
            self.assertIsNotNone(rig["reel"])
            lure = next(guid for category, guid, _slot in rig["comps"] if category == 17)
            self.assertTrue(items._lure_has_hook(self.h._element_for_guid(self.sess, lure), 1))

    def claim(self, command="3/14", *, request_id=None, handler=None, session=None):
        session = session or self.sess
        session.rpc_request_id = request_id
        before = {row["guid"] for row in self.rows(session.userid)}
        self.assertEqual(self.call(command, handler=handler, session=session), b"\x00")
        return {row["guid"] for row in self.rows(session.userid)} - before

    def test_native_spare_pole_call_grants_backpack_and_complete_castable_rig(self):
        self.check_claim_delivery("3/14")

    def test_native_spare_spinning_call_grants_backpack_and_complete_castable_rig(self):
        self.check_claim_delivery("3/15")

    def test_receipt_replay_is_success_without_duplicate_and_cooldown_is_per_kind(self):
        first = self.claim(request_id="claim-100")
        before = self.saved_state()
        self.pushes.clear()
        self.jobs.clear()
        self.assertEqual(self.claim(request_id="claim-100"), set())
        self.assertEqual(self.saved_state(), before)
        # A lost first delivery can be refreshed by the same request; only
        # current copies of existing identities may be delivered again.
        self.run_jobs()
        self.assertTrue(set(self.inventory_pushes()) <= {row["guid"] for row in self.rows()})
        self.assertEqual(self.saved_state(), before)
        self.sess.rpc_request_id = "claim-101"
        with self.assertRaises(RpcError):
            self.call("3/14")
        self.assertEqual(self.saved_state(), before)
        second = self.claim("3/15", request_id="claim-102")
        self.assertTrue(second)
        self.assertFalse(first.intersection(second))
        self.now += 3599
        self.sess.rpc_request_id = "claim-103"
        with self.assertRaises(RpcError):
            self.call("3/14")
        self.now += 1
        third = self.claim(request_id="claim-104")
        self.assertTrue(third)
        self.assertFalse(first.intersection(third))

    def test_claim_and_cooldown_survive_handler_recreation_and_database_reopen(self):
        awarded = self.claim("3/15", request_id="persistent-claim")
        rod = next(guid for guid in awarded if rigs.load(self.uid, guid) is not None)
        expected = rigs.load(self.uid, rod)
        dbutil.close_cached()
        self.h = self.new_handler()
        self.assertTrue(awarded <= set(self.page()))
        self.assertEqual(set(self.details(sorted(awarded))), awarded)
        self.assertEqual(rigs.load(self.uid, rod), expected)
        before = self.saved_state()
        self.sess.rpc_request_id = "new-session-claim"
        with self.assertRaises(RpcError):
            self.call("3/15")
        self.assertEqual(self.saved_state(), before)
        self.assert_complete_cast(rod)

    def test_other_account_has_independent_claim_and_cannot_read_reward_guids(self):
        awarded = self.claim(request_id="account-local-request")
        other = handlers.PlayerSession("spare-tackle-other", self.other_uid, "other", 1)
        other_handler = self.new_handler(other)
        self.page(handler=other_handler, session=other)
        self.assertFalse(awarded.intersection(self.page(handler=other_handler, session=other)))
        self.assertEqual(self.details(sorted(awarded), handler=other_handler, session=other), {})
        theirs = self.claim(request_id="account-local-request", handler=other_handler, session=other)
        self.assertTrue(theirs)
        self.assertFalse(theirs.intersection(awarded))
        self.assertTrue(theirs <= set(self.page(handler=other_handler, session=other)))
        self.assertFalse(theirs.intersection(self.page()))

    def test_claim_preserves_existing_items_custom_rigs_equipment_and_balance(self):
        rod, _ = inventory.add_purchase(self.uid, "spin_10001_S60L")
        line, _ = inventory.add_purchase(self.uid, "mono_15065", qty=17)
        custom = {"type": 5, "name": "player-custom-rig", "comps": [], "line": line}
        rigs.save(self.uid, rod, custom)
        equipment.set_slot(self.uid, 4, rod)
        old_items = self.rows()
        old_rig = rigs.load(self.uid, rod)
        old_slots = equipment.load_all(self.uid)
        wallet = (accounts.get_money(self.uid), accounts.get_gold(self.uid))
        self.claim()
        current = {row["guid"]: row for row in self.rows()}
        for row in old_items:
            if row["item_id"] != "bloodworm":
                self.assertEqual(current[row["guid"]], row)
        self.assertEqual(rigs.load(self.uid, rod), old_rig)
        self.assertEqual(equipment.load_all(self.uid), old_slots)
        self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), wallet)

    def test_response_preparation_failure_rolls_back_items_rig_receipt_and_cooldown(self):
        from rf4server import sparetackle
        before = self.saved_state()
        self.sess.rpc_request_id = "retry-after-encode-error"
        with patch.object(sparetackle, "prepare", side_effect=ValueError("injected claim encode failure")):
            with self.assertRaises((RpcError, ValueError)):
                self.call("3/14")
        self.assertEqual(self.saved_state(), before)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.jobs, [])
        self.assertTrue(self.claim(request_id="retry-after-encode-error"))

    def test_real_item_encoding_failure_after_rod_construction_rolls_back_every_row(self):
        original_encode, original_build = dtomodel.encode_body, items.build_element
        line_definition = items.item_definition("surv_f_line")[0]
        built = []

        def track_build(item_id, *args, **kwargs):
            value = original_build(item_id, *args, **kwargs)
            if value is not None:
                built.append(item_id)
            return value

        def fail_line_encoding(layouts, type_id, fields, *args, **kwargs):
            if fields.get(dtomodel.FIELD_DEF) == line_definition:
                self.assertIn("surv_rod", built)
                raise ValueError("injected line DTO encoding failure after rod")
            return original_encode(layouts, type_id, fields, *args, **kwargs)

        before = self.saved_state()
        self.sess.rpc_request_id = "deep-encoding-retry"
        with patch.object(items, "build_element", side_effect=track_build), \
                patch.object(dtomodel, "encode_body", side_effect=fail_line_encoding):
            with self.assertRaises(RpcError):
                self.call("3/14")
        self.assertIn("surv_rod", built)
        self.assertEqual(self.saved_state(), before)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.jobs, [])
        self.assertTrue(self.claim(request_id="deep-encoding-retry"))

    def test_replay_refresh_does_not_restore_consumed_piece_or_replace_changed_rig(self):
        awarded = self.claim("3/15", request_id="replay-after-change")
        rod = next(guid for guid in awarded if rigs.load(self.uid, guid) is not None)
        rig = rigs.load(self.uid, rod)
        lure = rig["comps"][0][1]
        rig["comps"] = []
        rig["name"] = "player-dismantled"
        rigs.save(self.uid, rod, rig)
        self.assertEqual(inventory.consume(self.uid, lure), 0)
        before = self.saved_state()
        self.assertEqual(self.claim("3/15", request_id="replay-after-change"), set())
        self.run_jobs()
        self.assertEqual(self.saved_state(), before)
        self.assertIsNone(inventory.find_by_guid(self.uid, lure))
        self.assertNotIn(lure, self.inventory_pushes())
        self.assertEqual(rigs.load(self.uid, rod), rig)
        refreshed = self.inventory_pushes()[rod]
        encoded = px.enc_object(refreshed["type"],
                                dtomodel.encode_body(self.layouts, refreshed["type"], refreshed["fields"]))
        self.assertNotIn(lure, items.rig_guids(items.read_rig(encoded)))

    def test_concurrent_sessions_grant_only_once_during_cooldown(self):
        barrier = threading.Barrier(2)
        results = []

        def worker(index):
            try:
                session = handlers.PlayerSession("spare-worker-" + str(index), self.uid, "worker", 1)
                session.rpc_request_id = "concurrent-" + str(index)
                handler = self.new_handler(session)
                barrier.wait(timeout=5)
                try:
                    result = self.call("3/15", handler=handler, session=session)
                    results.append(("ok", result))
                except RpcError as error:
                    results.append(("denied", error))
            except BaseException as error:
                results.append(("error", error))
            finally:
                dbutil.close_cached()

        before = {row["guid"] for row in self.rows()}
        workers = [REAL_THREAD(target=worker, args=(i,)) for i in range(2)]
        for worker_thread in workers:
            worker_thread.start()
        for worker_thread in workers:
            worker_thread.join(timeout=10)
            self.assertFalse(worker_thread.is_alive())
        self.assertEqual(sorted(result[0] for result in results), ["denied", "ok"], repr(results))
        added = {row["guid"] for row in self.rows()} - before
        self.assertEqual(sum(rigs.load(self.uid, guid) is not None for guid in added), 1)

    def test_no_argument_claim_rejects_forged_item_or_quantity_without_rewards(self):
        before = self.rows()
        for command in ("3/14", "3/15"):
            for argument in (px.enc_string("spin_10001_S60L"), enc_int(100),
                             b"\x0c" + b"X" * 16):
                with self.subTest(command=command, argument=argument):
                    with self.assertRaises(RpcError):
                        self.call(command, argument)
                    self.assertEqual(self.rows(), before)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.jobs, [])

    def test_claim_routes_do_not_restore_disabled_tutorial_equipment(self):
        before = self.rows()
        for command in ("3/30", "3/31"):
            response = self.decode(self.call(command))
            self.assertEqual(response["type"], 800)
            fields = response["fields"]
            self.assertTrue(all(fields[name] is None for name in
                                ("iingicaldbk", "pbhkmflbgfb", "iaimladeglm")))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.pushes, [])


if __name__ == "__main__":
    unittest.main()
