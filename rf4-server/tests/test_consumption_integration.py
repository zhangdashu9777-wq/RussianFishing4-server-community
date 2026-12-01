"""Food RPC and condition persistence with isolated saves; never starts RF4."""

import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import CALL_ERROR, Envelope, RpcError, RpcOperationError
from rf4server import dtomodel, items, vitals
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, places, vitals as state


class ConsumptionIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-consumption-rpc-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                p.start()
                self.patches.append(p)
        self.clock = patch("time.time", return_value=1700000000.0)
        self.now = self.clock.start()
        self.uid = accounts.create("food-rpc", level=1)
        accounts.set_money(self.uid, 100000)
        self.sess = PlayerSession("food-rpc", self.uid, "hungry-player", 1)
        self.h = self.new_handler()
        places.save(self.uid, "level_001_lake")
        state.update_activity(self.uid, {"energy_cost": 0.0, "elapsed": 0.0})
        with state.conn() as c:
            c.execute("UPDATE player_vitals SET energy=.2,hunger=.2,comfort=.2 WHERE userid=?",
                      (self.uid,))

    def tearDown(self):
        self.clock.stop()
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def new_handler(self):
        h = Handlers(self.templates)
        h._conn = Mock()
        h._push_element_refresh = Mock()
        h._schedule_inventory_sync = Mock()
        h._schedule_rig_push = Mock()
        # Food assertions start after the normal backpack initialization. Do
        # this for fresh-account and reconnect handlers too, before a test can
        # restore the real delayed-refresh function and capture its threads.
        h._prepare_baits(self.sess)
        h._conn.reset_mock()
        h._push_element_refresh.reset_mock()
        return h

    def call(self, cmd, args, *, suffix=b""):
        raw = px.REQUEST_PREFIX + px.encode_args(args, tail=0) + suffix
        return self.h.handle(cmd, raw, self.sess)

    def eat(self, guid, container=0):
        return self.call("4/8", [bytes((px.T_INT32,)) + px.i32(container), b"\x0c" + guid])

    def item(self, system_id, servings):
        return inventory.add_purchase(self.uid, system_id, qty=servings, stackable=True)[0]

    def decode(self, raw):
        _, value, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        return value

    def condition(self):
        raw = self.call("3/1", [])
        start, end = vitals.profile_span(raw)
        self.assertEqual(raw[start:start + 5], px.enc_object(308, b""))
        self.assertEqual(end - start, 45)
        return struct.unpack_from("<7fqi", raw, start + 5)

    def template_item(self, system_id):
        for guid, raw in self.h._backpack_template_map().items():
            item = self.decode(raw)
            if item["type"] != 128:
                continue
            fields = item["fields"]
            if items.def_index_map().get(fields[dtomodel.FIELD_DEF]) == system_id:
                return guid, fields[dtomodel.FIELD_COUNT]
        self.fail("missing food fixture " + system_id)

    def set_hunger(self, value):
        with state.conn() as c:
            c.execute("UPDATE player_vitals SET hunger=? WHERE userid=?", (value, self.uid))

    def assert_full_error(self, guid):
        with self.assertRaises(RpcOperationError) as rejected:
            self.eat(guid)
        raw = rejected.exception.encode(55)
        envelope, pos = Envelope.decode(raw)
        self.assertEqual((pos, envelope.marker, envelope.call_id), (9, CALL_ERROR, 55))
        # Independently consume the native two-str32 error body to completion.
        fields, pos = [], 0
        for _ in range(2):
            length = struct.unpack_from("<I", envelope.payload, pos)[0]
            pos += 4
            fields.append(envelope.payload[pos:pos + length].decode("utf-8"))
            pos += length
        self.assertEqual(pos, len(envelope.payload))
        self.assertEqual(fields, ["RF4.API.APIError", "55"])

    def test_full_owned_and_template_food_are_rejected_without_portions_or_pushes(self):
        owned = self.item("loaf_01", 4)
        template, count = self.template_item("loaf_01")
        self.set_hunger(1.0)
        before = state.snapshot(self.uid)
        # A tiny elapsed interval must not let this use request create its own
        # hunger deficit before checking the full state shown by the HUD.
        self.now.return_value += 0.1
        for i, guid in enumerate((owned, template), 1):
            with self.subTest(source="owned" if guid == owned else "template"):
                self.sess.rpc_request_id = f"full-food:{i}"
                self.assert_full_error(guid)
                self.assertEqual(state.snapshot(self.uid), before)
                receipt = state.recall_consume(self.uid, self.sess.rpc_request_id)
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["reason"], "player_full")
                self.assertEqual(receipt["item"]["guid"], guid)
                self.h._conn.push.assert_not_called()
                # Periodic rental maintenance may ask to refresh an empty
                # list; it must not emit a changed food item on rejection.
                self.assertFalse(any(call.args[1] for call in
                                     self.h._push_element_refresh.call_args_list))
                self.h._schedule_inventory_sync.assert_not_called()
        self.assertEqual(inventory.find_by_guid(self.uid, owned)["count"], 4)
        self.assertIsNone(inventory.template_count(self.uid, template))
        self.assertNotIn(template, inventory.discarded_guids(self.uid))
        self.assertEqual(self.decode(self.h._element_for_guid(self.sess, template))["fields"]
                         [dtomodel.FIELD_COUNT], count)

    def test_new_player_without_a_saved_condition_is_full_and_cannot_eat(self):
        self.uid = accounts.create("fresh-full-player", level=1)
        self.sess = PlayerSession("fresh-full", self.uid, "fresh-full-player", 1)
        self.h = self.new_handler()
        guid = self.item("boiled_egg", 1)
        self.assertIsNone(state.conn().execute(
            "SELECT 1 FROM player_vitals WHERE userid=?", (self.uid,)).fetchone())
        self.assertEqual(state.snapshot(self.uid), state.DEFAULTS)
        self.sess.rpc_request_id = "fresh-full:1"
        self.assert_full_error(guid)
        self.assertEqual(state.snapshot(self.uid), state.DEFAULTS)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 1)
        self.h._conn.push.assert_not_called()

    def test_fast_distinct_requests_only_eat_once_when_the_first_use_fills_hunger(self):
        guid = self.item("loaf_01", 5)
        self.set_hunger(.9)
        self.sess.rpc_request_id = "fast-food:1"
        self.assertEqual(self.decode(self.eat(guid))["type"], 800)
        self.assertEqual(state.snapshot(self.uid)["hunger"], 1.0)
        first = state.snapshot(self.uid)
        for i in range(2, 7):
            self.now.return_value += .01
            self.sess.rpc_request_id = f"fast-food:{i}"
            self.assert_full_error(guid)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 4)
        self.assertEqual(state.snapshot(self.uid), first)
        self.assertEqual(len([call for call in self.h._conn.push.call_args_list
                              if call.args[:2] == (2, 2)]), 1)

    def test_full_player_can_still_use_drinks_and_special_pills(self):
        self.set_hunger(1.0)
        with state.conn() as c:
            c.execute("UPDATE player_vitals SET gcljiimpfdm=.5,cogbdbniaop=.7 WHERE userid=?",
                      (self.uid,))
        coffee, pill = self.item("thermos_coffee", 2), self.item("pill_pack", 2)
        before = state.snapshot(self.uid)
        for i, guid in enumerate((coffee, pill), 1):
            self.sess.rpc_request_id = f"full-drink-special:{i}"
            self.assertEqual(self.decode(self.eat(guid))["type"], 800)
            self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 1)
            self.assertEqual(state.snapshot(self.uid)["hunger"], 1.0)
        after = state.snapshot(self.uid)
        self.assertGreater(after["energy"], before["energy"])
        self.assertEqual((after["gcljiimpfdm"], after["cogbdbniaop"]), (0.0, 0.0))
        self.assertEqual(len([call for call in self.h._conn.push.call_args_list
                              if call.args[:2] == (2, 2)]), 2)

    def test_rejected_receipt_stays_rejected_after_hunger_changes_until_new_request(self):
        guid = self.item("loaf_01", 3)
        self.set_hunger(1.0)
        self.sess.rpc_request_id = "full-replay:1"
        self.assert_full_error(guid)
        self.set_hunger(.5)
        hungry = state.snapshot(self.uid)
        self.h = self.new_handler()
        self.assert_full_error(guid)
        self.assertEqual(state.snapshot(self.uid), hungry)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 3)
        self.h._conn.push.assert_not_called()
        self.sess.rpc_request_id = "full-replay:2"
        self.assertEqual(self.decode(self.eat(guid))["type"], 800)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 2)
        self.assertGreater(state.snapshot(self.uid)["hunger"], hungry["hunger"])

    def test_food_and_coffee_consume_one_serving_and_refresh_client_condition(self):
        for system_id, count in (("loaf_01", 4), ("thermos_coffee", 6)):
            with self.subTest(system_id=system_id):
                guid = self.item(system_id, count)
                before = state.snapshot(self.uid)
                self.h._conn.push.reset_mock()
                reply = self.decode(self.eat(guid))
                self.assertEqual(reply["type"], 800)
                updated = reply["fields"]["iingicaldbk"]["items"]
                food = next(x for x in updated if x["fields"][dtomodel.FIELD_GUID] == guid)
                self.assertEqual(food["fields"][dtomodel.FIELD_COUNT], count - 1)
                self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], count - 1)
                after = state.snapshot(self.uid)
                self.assertGreater(after["energy"], before["energy"])
                self.assertGreater(after["hunger"], before["hunger"])
                pushed = [c.args[2] for c in self.h._conn.push.call_args_list if c.args[:2] == (2, 2)]
                self.assertTrue(pushed)
                start = pushed[-1].find(px.enc_object(308, b""))
                self.assertGreaterEqual(start, 0)
                self.assertAlmostEqual(struct.unpack_from("<f", pushed[-1], start + 5)[0],
                                       after["energy"], places=6)
                condition = self.condition()
                self.assertAlmostEqual(condition[0], after["energy"], places=6)
                self.assertAlmostEqual(condition[1], after["hunger"], places=6)

    def test_last_owned_serving_is_removed_and_cannot_be_consumed_again(self):
        guid = self.item("boiled_egg", 1)
        reply = self.eat(guid)
        self.assertEqual(reply[:5], px.enc_object(800, b""))
        self.assertIn(guid, reply)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        after = state.snapshot(self.uid)
        self.eat(guid)
        self.assertEqual(state.snapshot(self.uid), after)

    def test_retransmitted_request_is_idempotent_even_after_item_deletion(self):
        guid = self.item("boiled_egg", 1)
        self.sess.rpc_request_id = "food-connection:17"
        first = self.eat(guid)
        after = state.snapshot(self.uid)
        second = self.eat(guid)
        self.assertEqual(first, second)
        self.assertEqual(state.snapshot(self.uid), after)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))

    def test_unowned_ingredient_non_backpack_and_malformed_requests_do_not_consume(self):
        foreign_uid = accounts.create("foreign-food")
        foreign, _ = inventory.add_purchase(foreign_uid, "boiled_egg", qty=1)
        ingredient = self.item("food_rice", 4)
        food = self.item("loaf_01", 4)
        before = state.snapshot(self.uid)
        self.eat(foreign)
        operations = (
            lambda: self.eat(ingredient),
            lambda: self.eat(food, container=1),
            lambda: self.call("4/8", [b"\x0c" + food]),
            lambda: self.call("4/8", [bytes((px.T_INT32,)) + px.i32(0), b"\x0c" + food], suffix=b"garbage"),
        )
        for operation in operations:
            with self.assertRaises(RpcError):
                operation()
        self.assertEqual(state.snapshot(self.uid), before)
        self.assertEqual(inventory.find_by_guid(self.uid, food)["count"], 4)
        self.assertEqual(inventory.find_by_guid(self.uid, ingredient)["count"], 4)
        self.assertEqual(inventory.find_by_guid(foreign_uid, foreign)["count"], 1)

    def test_template_partial_serving_and_exhaustion_survive_new_handler(self):
        bread, initial_count = self.template_item("loaf_01")
        self.eat(bread)
        self.assertEqual(inventory.template_count(self.uid, bread), initial_count - 1)
        self.h = self.new_handler()
        fields = self.decode(self.h._element_for_guid(self.sess, bread))["fields"]
        self.assertEqual(fields[dtomodel.FIELD_COUNT], initial_count - 1)
        canned, count = self.template_item("ff_pork_canned")
        self.assertEqual(count, 1)
        self.eat(canned)
        self.assertEqual(inventory.template_count(self.uid, canned), 0)
        self.assertIn(canned, inventory.discarded_guids(self.uid))
        self.h = self.new_handler()
        self.assertNotIn(canned, self.call("4/4", []))
        self.assertIsNone(self.h._element_for_guid(self.sess, canned))
        with self.assertRaises(RpcError):
            self.eat(canned)

    def test_saved_condition_is_used_in_login_map_entry_and_offline_reconnect(self):
        guid = self.item("thermos_coffee", 6)
        self.eat(guid)
        saved = state.snapshot(self.uid)
        self.assertAlmostEqual(self.condition()[0], saved["energy"], places=6)
        entered = self.call("1/14", [px.enc_string("level_001_lake"),
                                       bytes((px.T_UINT32,)) + px.u32(0)])
        pos = entered.find(px.enc_object(307, b""))
        self.assertGreaterEqual(pos, 0)
        begin, _ = vitals.profile_span(entered[pos:])
        self.assertAlmostEqual(struct.unpack_from("<f", entered, pos + begin + 5)[0],
                               saved["energy"], places=6)
        self.now.return_value += 86400
        dbutil.close_cached()
        self.h = self.new_handler()
        self.sess = PlayerSession("reconnect-food", self.uid, "hungry-player", 1)
        self.assertEqual(state.snapshot(self.uid), saved)
        self.assertAlmostEqual(self.condition()[0], saved["energy"], places=6)

    def test_activity_report_reduces_stamina_and_rest_recovers_without_replay_cost(self):
        def report(effort, tick):
            activity = px.enc_object(309, struct.pack("<7f2i", 0, 0, 0, 5, 5,
                                                     float(tick), effort, 0, 0))
            return self.call("3/9", [activity, bytes((px.T_INT32,)) + px.i32(tick)])

        before = state.snapshot(self.uid)
        self.now.return_value += 5
        self.assertIsNone(report(30000, 5))
        running = state.snapshot(self.uid)
        self.assertLess(running["energy"], before["energy"])
        self.assertGreaterEqual(running["energy"], 0)
        self.now.return_value += 1
        self.assertIsNone(report(30000, 5))
        self.assertEqual(state.snapshot(self.uid), running)
        self.now.return_value += 4
        self.assertIsNone(report(0, 10))
        rested = state.snapshot(self.uid)
        self.assertGreater(rested["energy"], running["energy"])
        self.assertLess(rested["hunger"], running["hunger"])
        self.assertAlmostEqual(self.condition()[0], rested["energy"], places=6)

    def test_detail_refresh_omits_exhausted_template_and_keeps_current_servings(self):
        canned, _ = self.template_item("ff_pork_canned")
        bread, count = self.template_item("loaf_01")
        self.eat(canned)
        self.eat(bread)
        all_items = self.decode(self.call("4/5", []))["items"]
        by_guid = {obj["fields"][dtomodel.FIELD_GUID]: obj["fields"] for obj in all_items}
        self.assertNotIn(canned, by_guid)
        self.assertEqual(by_guid[bread][dtomodel.FIELD_COUNT], count - 1)
        request = [bytes((px.T_INT32,)) + px.i32(0), b"\x06\x01\x00" + canned]
        exhausted_only = self.decode(self.call("4/5", request))
        self.assertEqual(exhausted_only["items"], [])

    def test_delayed_purchase_and_craft_refresh_uses_current_count_and_never_revives_food(self):
        self.h._conn.session = self.sess
        self.h._push_element_refresh = Handlers._push_element_refresh.__get__(self.h)
        for source in ("purchase", "craft"):
            with self.subTest(source=source):
                # These are independent delayed-delivery scenarios, each with
                # enough appetite to consume both portions under test.
                self.set_hunger(.2)
                pending = []

                def capture_thread(*, target, daemon):
                    self.assertTrue(daemon)
                    pending.append(target)
                    return Mock()

                with patch("rf4server.handlers.threading.Thread", side_effect=capture_thread), \
                        patch("rf4server.handlers.PUSH_PURCHASE_ITEMS", True):
                    if source == "purchase":
                        guid = self.item("loaf_01", 2)
                        self.h._schedule_item_push(guid, "loaf_01", count=2)
                    else:
                        guid, total = self.h._grant_items(self.sess, "loaf_01", qty=2)
                        self.assertEqual(total, 2)
                self.assertEqual(len(pending), 1)
                self.h._conn.push.reset_mock()

                def consume_between_pushes(_delay):
                    self.eat(guid)

                with patch("rf4server.handlers.time.sleep", side_effect=consume_between_pushes) as pause:
                    pending[0]()
                self.assertEqual(pause.call_count, 2)
                deliveries = [c.args[2] for c in self.h._conn.push.call_args_list
                              if c.args[:2] == (4, 22)]
                self.assertEqual(len(deliveries), 1)
                self.assertTrue(deliveries[0].endswith(items.PUSH_TAIL))
                current = self.decode(deliveries[0][:-len(items.PUSH_TAIL)])["items"]
                self.assertEqual(len(current), 1)
                self.assertEqual(current[0]["fields"][dtomodel.FIELD_GUID], guid)
                self.assertEqual(current[0]["fields"][dtomodel.FIELD_COUNT], 1)
                self.assertIsNone(inventory.find_by_guid(self.uid, guid))

    def test_request_identifier_cannot_be_reused_to_consume_another_food(self):
        first = self.item("boiled_egg", 1)
        second = self.item("loaf_01", 2)
        box = self.item("box_food_rice_50", 1)
        self.sess.rpc_request_id = "food-connection:collision"
        self.eat(first)
        saved = state.snapshot(self.uid)
        with self.assertRaises(RpcError):
            self.eat(second)
        with self.assertRaises(RpcError):
            self.eat(box)
        self.assertEqual(state.snapshot(self.uid), saved)
        self.assertEqual(inventory.find_by_guid(self.uid, second)["count"], 2)
        self.assertEqual(inventory.find_by_guid(self.uid, box)["count"], 1)

    def test_old_success_replayed_after_last_serving_reports_current_removal_and_hud(self):
        guid = self.item("loaf_01", 2)
        self.sess.rpc_request_id = "food-connection:old"
        first = self.decode(self.eat(guid))
        self.assertEqual(first["fields"]["iingicaldbk"]["items"][0]["fields"]
                         [dtomodel.FIELD_COUNT], 1)
        self.sess.rpc_request_id = "food-connection:last"
        self.eat(guid)
        current = state.snapshot(self.uid)
        self.h._conn.push.reset_mock()
        self.sess.rpc_request_id = "food-connection:old"
        reply = self.eat(guid)
        self.assertEqual(reply, px.enc_object(800, b"\x00\x00\x06\x01\x00" + guid))
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        self.assertEqual(state.snapshot(self.uid), current)
        pushes = [c.args[2] for c in self.h._conn.push.call_args_list if c.args[:2] == (2, 2)]
        self.assertEqual(len(pushes), 1)
        pos = pushes[0].find(px.enc_object(308, b""))
        self.assertGreaterEqual(pos, 0)
        energy, hunger = struct.unpack_from("<2f", pushes[0], pos + 5)
        self.assertAlmostEqual(energy, current["energy"], places=6)
        self.assertAlmostEqual(hunger, current["hunger"], places=6)

    def test_full_refusal_replay_ignores_changed_definitions_but_still_validates_request(self):
        food = self.item("loaf_01", 3)
        self.sess.rpc_request_id = "full-policy-change:1"
        with state.conn() as c:
            c.execute("UPDATE player_vitals SET hunger=1 WHERE userid=?", (self.uid,))
        before = state.snapshot(self.uid)
        with self.assertRaises(RpcOperationError) as first:
            self.eat(food)
        self.assertEqual(first.exception.operation_code, 55)
        changes = (
            patch.object(items, "item_definition", return_value=None),
            patch.object(vitals, "food_policy", return_value=None),
            patch.object(vitals, "food_policy", side_effect=ValueError("invalid edited rules")),
        )
        for change in changes:
            with change, self.assertRaises(RpcOperationError) as replay:
                self.eat(food)
            self.assertEqual(replay.exception.operation_code, 55)
        with self.assertRaises(RpcError) as invalid:
            self.eat(food, container=1)
        self.assertNotIsInstance(invalid.exception, RpcOperationError)
        with self.assertRaises(RpcError):
            self.call("4/8", [bytes((px.T_INT32,)) + px.i32(0), b"\x0c" + food], suffix=b"garbage")
        self.assertEqual(state.snapshot(self.uid), before)
        self.assertEqual(inventory.find_by_guid(self.uid, food)["count"], 3)
        self.h._conn.push.assert_not_called()

    def test_template_food_attached_to_a_rod_cannot_be_eaten_from_raw_template(self):
        guid, initial_count = self.template_item("loaf_01")
        original = self.h._backpack_template_map()[guid]
        self.assertIsNone(self.decode(original)["fields"]["odflendafcg"])
        attached = items.set_parent(original, b"\x73" * 16, touch=False)
        self.assertIsNotNone(attached)
        saved = state.snapshot(self.uid)
        with patch.object(self.h, "_element_for_guid", return_value=attached) as current_item:
            with self.assertRaises(RpcError):
                self.eat(guid)
        current_item.assert_called_once_with(self.sess, guid)
        self.assertEqual(state.snapshot(self.uid), saved)
        self.assertIsNone(inventory.template_count(self.uid, guid))
        self.assertEqual(self.decode(self.h._element_for_guid(self.sess, guid))["fields"]
                         [dtomodel.FIELD_COUNT], initial_count)


if __name__ == "__main__":
    unittest.main()
