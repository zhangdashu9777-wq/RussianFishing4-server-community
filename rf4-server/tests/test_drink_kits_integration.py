"""Native herbal drink kits through the real use RPC and disposable saves."""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory


NATIVE_KITS = {
    "kala_12pack": [("kala_bot", 12)],
    "kala_pack_vodka": [("kala_vodka", 12)],
    "tungus_12pack": [("tungus_bot", 12), ("tungus_buben", 1)],
    # 用户 2026-11-11 指定：一箱TUNGUS伏特加 = 12 份 × 每份 2 瓶 + 1 个萨满手鼓
    "box_tungus_vodka": [("tungus_vodka", 12), ("tungus_buben", 1)],
    "goldimp_12pack": [("goldimp_bot", 12)],
    "goldimp_12pack_g": [("goldimp_bot_g", 12)],
}


class DrinkKitsIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-drink-kits-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("drink-kits", level=1)
        self.sess = PlayerSession("drink-kits", self.uid, "kit-player", 1)
        self.h = Handlers(self.templates)
        self.h._conn = Mock()
        # Disable asynchronous delivery only. The RPC and item construction
        # still run in production code; item details are checked below.
        self.h._push_many = Mock()
        self.h._push_element_refresh = Mock()
        self.h._schedule_item_push = Mock()
        self.h._schedule_inventory_sync = Mock()
        self.h._schedule_rig_push = Mock()
        # Establish the normal initialized backpack before taking rollback
        # snapshots; opening a drink kit must not include starter migration.
        self.h._prepare_baits(self.sess)
        self.h._conn.reset_mock()
        self.h._push_element_refresh.reset_mock()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def open(self, guid, native_enum=False):
        args = [bytes((0x0d if native_enum else px.T_INT32,)) + px.i32(0), b"\x0c" + guid]
        return self.h.handle("4/8", px.REQUEST_PREFIX + px.encode_args(args, tail=0), self.sess)

    def decode(self, raw):
        _, value, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        return value

    def rows(self):
        return [dict(row) for row in inventory.list_items(self.uid)]

    def test_native_kits_take_priority_over_old_self_referencing_box_rows(self):
        for sid, contents in NATIVE_KITS.items():
            with self.subTest(sid=sid):
                self.assertEqual([(p["sys"], p["count"]) for p in items.kit_contents(sid)], contents)
                self.assertEqual(items.delivery_for(sid), (sid, 1))
                self.assertTrue(items.is_kit_box(sid))
                self.assertIsNone(items.box_info(sid))
        # Ordinary bulk bait boxes retain their existing package multiplier.
        self.assertEqual(items.delivery_for("box_bloodworm_50"), ("bloodworm", 1500))

    def test_each_native_kit_opens_once_with_twelve_two_portion_items(self):
        for sid, contents in NATIVE_KITS.items():
            with self.subTest(sid=sid):
                drink = contents[0][0]
                existing, _ = inventory.add_purchase(self.uid, drink, amount=1)
                selected, _ = inventory.add_purchase(self.uid, sid)
                untouched, _ = inventory.add_purchase(self.uid, sid)
                reply = self.open(selected)
                self.assertEqual(reply[:5], b"\x01\x20\x03\x00\x00")
                _, added, pos = dtomodel.decode_value(items.layouts(), reply, 5)
                _, updated, pos = dtomodel.decode_value(items.layouts(), reply, pos)
                self.assertFalse(updated)
                self.assertEqual(reply[pos:], b"\x06\x01\x00" + selected)
                self.assertEqual(len(added["items"]), sum(n for _, n in contents))
                by_id = {}
                for element in added["items"]:
                    fields = element["fields"]
                    content = items.def_index_map()[fields[dtomodel.FIELD_DEF]]
                    guid = fields[dtomodel.FIELD_GUID]
                    row = inventory.find_by_guid(self.uid, guid)
                    self.assertIsNotNone(row)
                    self.assertEqual(row["item_id"], content)
                    by_id.setdefault(content, []).append(guid)
                    if content == drink:
                        self.assertEqual(fields[dtomodel.FIELD_COUNT], 2)
                        self.assertEqual(row["count"], 2)
                        # Detail/reconnect must retain each independent item.
                        self.assertEqual(items.element_count(self.h._element_for_guid(self.sess, guid)), 2)
                for content, count in contents:
                    self.assertEqual(len(set(by_id[content])), count)
                self.assertEqual(sum(inventory.find_by_guid(self.uid, g)["count"] for g in by_id[drink]), 24)
                self.assertEqual(inventory.find_by_guid(self.uid, existing)["count"], 1)
                self.assertIsNone(inventory.find_by_guid(self.uid, selected))
                self.assertEqual(inventory.find_by_guid(self.uid, untouched)["count"], 1)
                before = self.rows()
                self.h._push_many.reset_mock()
                self.open(selected)
                self.assertEqual(self.rows(), before)
                self.h._push_many.assert_not_called()

    def test_kala_twenty_four_portions_can_be_used_independently(self):
        kit, _ = inventory.add_purchase(self.uid, "kala_12pack")
        self.open(kit)
        drinks = [r for r in self.rows() if r["item_id"] == "kala_bot"]
        self.assertEqual(len(drinks), 12)
        consumed = 0
        for row in drinks:
            guid = row["guid"]
            self.open(guid, native_enum=True)
            consumed += 1
            self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 1)
            self.open(guid, native_enum=True)
            consumed += 1
            self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        self.assertEqual(consumed, 24)
        self.assertFalse([r for r in self.rows() if r["item_id"] == "kala_bot"])

    def test_missing_bonus_template_keeps_entire_kit(self):
        guid, _ = inventory.add_purchase(self.uid, "tungus_12pack")
        before = self.rows()
        supports = items.supports
        with patch.object(items, "supports", side_effect=lambda sid: sid != "tungus_buben" and supports(sid)):
            self.open(guid)
        self.assertEqual(self.rows(), before)
        self.h._push_many.assert_not_called()

    def test_failure_after_first_content_rolls_back_box_and_bottles(self):
        guid, _ = inventory.add_purchase(self.uid, "tungus_12pack")
        before = self.rows()
        grant = self.h._grant_items

        def fail_second(sess, sid, qty, **kwargs):
            if sid == "tungus_buben":
                raise RuntimeError("injected second item failure")
            return grant(sess, sid, qty, **kwargs)

        with patch.object(self.h, "_grant_items", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "second item failure"):
                self.open(guid)
        self.assertEqual(self.rows(), before)
        self.h._push_many.assert_not_called()

    def test_cannot_unpack_another_players_kit(self):
        other = accounts.create("other-drink-kits", level=1)
        guid, _ = inventory.add_purchase(other, "kala_12pack")
        before = self.rows()
        self.open(guid)
        self.assertEqual(self.rows(), before)
        self.assertEqual(inventory.find_by_guid(other, guid)["count"], 1)
        self.h._push_many.assert_not_called()

    def test_kala_reply_survives_push_failure_and_replay(self):
        guid, _ = inventory.add_purchase(self.uid, "kala_12pack")
        self.h._push_many.side_effect = RuntimeError("injected push failure")
        with self.assertLogs("realtime", level="ERROR"):
            reply = self.open(guid, native_enum=True)
        _, added, pos = dtomodel.decode_value(items.layouts(), reply, 5)
        self.assertEqual(len(added["items"]), 12)
        self.assertEqual(added["items"][0]["fields"][dtomodel.FIELD_COUNT], 2)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        before = self.rows()
        self.open(guid, native_enum=True)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.h._push_many.call_count, 1)

    def test_reply_encoding_failure_rolls_back_kit_and_contents(self):
        guid, _ = inventory.add_purchase(self.uid, "kala_12pack")
        before = self.rows()
        with patch("rf4server.handlers.use_item_ok", side_effect=ValueError("injected encoding failure")):
            with self.assertRaisesRegex(ValueError, "encoding failure"):
                self.open(guid)
        self.assertEqual(self.rows(), before)
        self.h._push_many.assert_not_called()

    def test_unknown_self_referencing_box_is_not_its_own_reward(self):
        with patch.object(items, "_boxes", return_value={"unknown_kit": {"content": "unknown_kit", "qty": 1}}):
            self.assertIsNone(items.box_info("unknown_kit"))


if __name__ == "__main__":
    unittest.main()
