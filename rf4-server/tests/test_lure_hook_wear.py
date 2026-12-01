"""Hook wear follows the actual hook through real 15/1 and 15/2 requests."""
import importlib
import json
import math
from pathlib import Path
import struct
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto.wire import RpcError
from rf4proto import phoenix as px
from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession, use_item_ok
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs, wear


def swap_args(lure, hook, slot=0):
    return (b"\x05\x00\x10" + struct.pack("<i", 0) + b"\x0c" + lure
            + b"\x10" + struct.pack("<i", slot) + b"\x0c" + hook + b"\x00\x00")


def native_args(lure, hook, slot=0, container=0):
    # Native bbpmdcodcee.hbckkobipmd: the third value is a container,
    # and the fifth is the slot selected by annldpcofdn.icokmpgcdca.
    return (px.REQUEST_PREFIX + b"\x05\x00\x10" + struct.pack("<i", 0)
            + b"\x0c" + lure + b"\x10" + struct.pack("<i", container)
            + b"\x0c" + hook + b"\x10" + struct.pack("<i", slot) + b"\x00")


class LureHookWearTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-hook-wear-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        real_connect = sqlite3.connect

        def isolated_connect(path, *args, **kwargs):
            self.assertEqual(Path(path).resolve(), Path(self.db).resolve(),
                             "test attempted to open a non-isolated database")
            return real_connect(path, *args, **kwargs)

        guard = patch("sqlite3.connect", side_effect=isolated_connect)
        guard.start()
        self.patches.append(guard)
        self.uid = accounts.create("hook-wear")
        self.other_uid = accounts.create("other-hooks")
        self.sess = PlayerSession("hooks", self.uid, "hook-wear", 2)
        self.other = PlayerSession("other", self.other_uid, "other-hooks", 2)
        self.h = Handlers(Templates())
        self.h._maintain_tours = Mock()
        self.h._push_element_refresh = Mock()
        self.h._schedule_item_push = Mock()
        self.lure = next(g for g in self.h._backpack_template_map()
                         if items.lure_hooks_in_element(self.h._element_for_guid(self.sess, g)))
        self.lure_item = self.h._system_id_of(self.sess, self.lure)
        self.factory = items._lure_hook_guid(self.lure, 0)
        self.hook_item = items.lure_default_hook_item(self.lure_item, 0)
        self.cap = wear.limit_for("hook") / wear.wear_factor("hook")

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

    def swap(self, command, hook):
        return self.h.handle(command, swap_args(self.lure, hook), self.sess)

    def buy_hook(self, count=1):
        return inventory.add_purchase(self.uid, self.hook_item, qty=count)[0]

    def native_swap(self, command, hook, slot=0, container=0):
        return self.h.handle(command, native_args(self.lure, hook, slot, container), self.sess)

    def reply_elements(self, reply):
        self.assertEqual(reply[:5], b"\x01\x20\x03\x00\x00")
        pos, out = 5, {}
        for _ in range(2):
            _kind, arr, pos = dtomodel.decode_value(items.layouts(), reply, pos)
            for value in (arr or {}).get("items", []):
                fields = value["fields"]
                out[fields[dtomodel.FIELD_GUID]] = fields
        return out

    def snapshot(self):
        # Include identity, stock, source-template suppression and all metadata.
        c = inventory.conn()
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
                 if r[0] != "sqlite_sequence"]
        return {name: [tuple(r) for r in c.execute('SELECT * FROM "' + name + '" ORDER BY rowid')]
                for name in names}

    def test_native_fifth_argument_replaces_exact_slot_and_reply_has_transferred_wear(self):
        self.lure, _ = inventory.add_purchase(self.uid, "plug_m_1630")
        old = items._lure_hook_guid(self.lure, 1)
        hook = self.buy_hook(count=2)
        wear.tick(self.uid, self.lure, "lure.hook.1", self.cap * .6)
        wear.tick(self.uid, hook, "hook", self.cap * .2)
        reply = self.native_swap("15/1", hook, slot=1, container=0)
        records = inventory.lure_hooks(self.uid, self.lure)
        self.assertEqual([r[0] for r in records], [1])
        mounted = records[0][1]
        self.assertNotEqual(mounted, hook)
        decoded = self.reply_elements(reply)
        slots = decoded[self.lure][wear.LURE_HOOKS_FIELD]["items"]
        self.assertEqual(slots[0]["fields"][wear.FIELD_GUID], items._lure_hook_guid(self.lure, 0))
        self.assertEqual(slots[1]["fields"][wear.FIELD_GUID], mounted)
        self.assertAlmostEqual(slots[1]["fields"][wear.FIELD_COND], .8, places=6)
        self.assertAlmostEqual(decoded[old][wear.FIELD_COND], .4, places=6)
        self.assertAlmostEqual(decoded[hook][wear.FIELD_COND], .8, places=6)
        self.assertEqual(inventory.find_by_guid(self.uid, hook)["count"], 1)
        self.assertIsNone(inventory.find_by_guid(self.other_uid, old))
        # Actual 15/2 has class 12 in the third argument, not slot 12.
        detached = self.reply_elements(self.native_swap("15/2", mounted, slot=1, container=12))
        self.assertIsNone(detached[self.lure][wear.LURE_HOOKS_FIELD]["items"][1])
        self.assertAlmostEqual(detached[mounted][wear.FIELD_COND], .8, places=6)
        self.assertIsNone(detached[mounted].get("odflendafcg"))

    def test_native_replacement_encode_failure_rolls_back_old_hook_and_new_stack(self):
        hook = self.buy_hook(count=3)
        wear.tick(self.uid, hook, "hook", self.cap * .2)
        wear.tick(self.uid, self.lure, "lure.hook.0", self.cap * .6)
        before = self.snapshot()
        with patch("rf4server.handlers._item_array", side_effect=ValueError("test encode failure")):
            with self.assertRaisesRegex(ValueError, "test encode failure"):
                self.native_swap("15/1", hook)
        self.assertEqual(self.snapshot(), before)
        self.h._push_element_refresh.assert_not_called()

    def test_native_template_materialization_encode_failure_rolls_back_every_table(self):
        hook = next(g for g in self.h._backpack_template_map()
                    if self.h._item_class_of(self.sess, g) == 12
                    and g not in self.h._rig_owners(self.sess))
        self.assertIsNone(inventory.find_by_guid(self.uid, hook))
        wear.tick(self.uid, hook, "hook", self.cap * .3)
        wear.tick(self.uid, self.lure, "lure.hook.0", self.cap * .5)
        before = self.snapshot()
        with patch("rf4server.handlers._item_array", side_effect=ValueError("test encode failure")):
            with self.assertRaisesRegex(ValueError, "test encode failure"):
                self.native_swap("15/1", hook)
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(inventory.template_count(self.uid, hook))
        self.assertNotIn(hook, inventory.discarded_guids(self.uid))
        self.h._push_element_refresh.assert_not_called()
        self.native_swap("15/1", hook)
        self.assertEqual(inventory.template_count(self.uid, hook), 0)
        self.assertIn(hook, inventory.discarded_guids(self.uid))

    def test_native_unmount_encode_failure_rolls_back_restored_hook(self):
        wear.tick(self.uid, self.lure, "lure.hook.0", self.cap * .4)
        before = self.snapshot()
        with patch("rf4server.handlers._item_array", side_effect=ValueError("test encode failure")):
            with self.assertRaisesRegex(ValueError, "test encode failure"):
                self.native_swap("15/2", self.factory, container=12)
        self.assertEqual(self.snapshot(), before)

    def test_native_invalid_slot_and_another_accounts_hook_cannot_change_inventory(self):
        hook = self.buy_hook()
        foreign, _ = inventory.add_purchase(self.other_uid, self.hook_item)
        before = self.snapshot()
        with self.assertRaises(RpcError):
            self.native_swap("15/1", hook, slot=99)
        self.native_swap("15/1", foreign)
        self.assertEqual(self.snapshot(), before)

    def test_native_no_hook_model_rejects_synthetic_slot(self):
        # Select an actual catalog entry rather than relying on a prefix rule.
        no_hooks = next(sid for sid in items._LURE_NO_HOOKS if sid.startswith("hm_crank"))
        self.lure, _ = inventory.add_purchase(self.uid, no_hooks)
        hook = self.buy_hook()
        before = self.snapshot()
        with self.assertRaises(RpcError):
            self.native_swap("15/1", hook)
        self.assertEqual(self.snapshot(), before)

    def test_native_hook_already_attached_to_rod_cannot_be_consumed(self):
        hook = self.buy_hook()
        rod, _ = inventory.add_purchase(self.uid, "feeder_10048_FD390")
        rigs.save(self.uid, rod, {"type": 13, "comps": [[12, hook, 250]]})
        before = self.snapshot()
        with self.assertRaises(RpcError):
            self.native_swap("15/1", hook)
        self.assertEqual(self.snapshot(), before)

    def legacy_no_hook_save(self):
        """Recreate persisted rows from the old prefix-based slot implementation."""
        sid = "hm_crank_130f_001_lq"
        self.assertEqual(items.default_lure_hooks(sid), [])
        self.lure, _ = inventory.add_purchase(self.uid, sid)
        hook = self.buy_hook()
        inventory.set_lure_hook(self.uid, self.lure, 0, hook, self.hook_item)
        inventory.consume(self.uid, hook)
        wear.tick(self.uid, self.lure, "lure.hook.0", self.cap * .4)
        # The same GUID may appear in another account's save; ownership and
        # wear must remain scoped to the requesting account.
        inventory.restore_item(self.other_uid, self.lure, sid)
        other_hook, _ = inventory.add_purchase(self.other_uid, self.hook_item)
        inventory.set_lure_hook(self.other_uid, self.lure, 0, other_hook, self.hook_item)
        inventory.consume(self.other_uid, other_hook)
        wear.tick(self.other_uid, self.lure, "lure.hook.0", self.cap * .7)
        dbutil.close_cached()
        return hook, other_hook

    def test_old_no_hook_model_keeps_owned_hook_visible_and_allows_only_removal(self):
        hook, other_hook = self.legacy_no_hook_save()
        self.assertEqual(items._lure_hook_count("hm_crank_130f_001_lq"), 0)
        visible = self.fields(self.h._element_for_guid(self.sess, self.lure))
        saved = visible[wear.LURE_HOOKS_FIELD]["items"][0]["fields"]
        self.assertEqual(saved[wear.FIELD_GUID], hook)
        self.assertEqual(saved.get("odflendafcg"), self.lure)
        self.assertAlmostEqual(saved[wear.FIELD_COND], .6, places=6)
        new_hook = self.buy_hook()
        before = self.snapshot()
        with self.assertRaises(RpcError):
            self.native_swap("15/1", new_hook)
        self.assertEqual(self.snapshot(), before)
        reply = self.reply_elements(self.native_swap("15/2", hook, container=12))
        self.assertEqual(reply[self.lure][wear.LURE_HOOKS_FIELD]["items"], [])
        self.assertAlmostEqual(reply[hook][wear.FIELD_COND], .6, places=6)
        self.assertEqual(inventory.find_by_guid(self.uid, hook)["count"], 1)
        self.assertIsNone(reply[hook].get("odflendafcg"))
        self.assertNotIn("lure.hook.0", wear.snapshot(self.uid, self.lure))
        before_retry = self.snapshot()
        self.native_swap("15/2", hook, container=12)
        self.assertEqual(self.snapshot(), before_retry)
        self.assertIsNone(inventory.find_by_guid(self.other_uid, other_hook))
        self.assertEqual(inventory.lure_hooks(self.other_uid, self.lure), [(0, other_hook, self.hook_item)])
        self.assertAlmostEqual(wear.cond(self.other_uid, self.lure, "lure.hook.0"), .3)
        with self.assertRaises(RpcError):
            self.native_swap("15/1", new_hook)
        dbutil.close_cached()
        after = self.fields(self.h._element_for_guid(self.sess, self.lure))
        self.assertEqual(after[wear.LURE_HOOKS_FIELD]["items"], [])

    def test_old_no_hook_model_removal_encode_failure_rolls_back_hook_and_wear(self):
        hook, _other_hook = self.legacy_no_hook_save()
        before = self.snapshot()
        with patch("rf4server.handlers._item_array", side_effect=ValueError("test encode failure")):
            with self.assertRaisesRegex(ValueError, "test encode failure"):
                self.native_swap("15/2", hook, container=12)
        self.assertEqual(self.snapshot(), before)
        self.h._push_element_refresh.assert_not_called()
        visible = self.fields(self.h._element_for_guid(self.sess, self.lure))
        self.assertEqual(visible[wear.LURE_HOOKS_FIELD]["items"][0]["fields"][wear.FIELD_GUID], hook)
        self.assertAlmostEqual(wear.cond(self.uid, self.lure, "lure.hook.0"), .6)

    def test_entire_hook_catalog_keeps_native_definition_strength_in_runtime_dto(self):
        data = Path(__file__).resolve().parents[1] / "data"
        raw = json.loads((data / "item_defs_full.json").read_text(encoding="utf-8"))
        hooks = [row for row in raw["items"] if row.get("iclass") == 12]
        self.assertEqual(len(hooks), 1141)
        cfg = json.loads((data / "bite_fish.json").read_text(encoding="utf-8"))
        self.assertFalse(cfg.get("enabled"))
        self.assertFalse(cfg.get("hook_strength_kg"))
        self.assertFalse((self.h._bite_cfg or {}).get("hook_strength_kg"))
        for row in hooks:
            sid = row["s50"]
            # Native hook definition +0x60 = low float in the first ext word.
            native = struct.unpack("<f", struct.pack("<I", int(row["ext"][0], 16) & 0xffffffff))[0]
            with self.subTest(hook=sid):
                self.assertTrue(math.isfinite(native) and native > 0)
                self.assertAlmostEqual(items.strength_of(sid), native, places=3)
                guid = int(row["i"]).to_bytes(16, "little")
                element = items.build_element(sid, guid, favorite=False)
                self.assertIsNotNone(element)
                sent = self.h._finish_element(self.sess, guid, element)
                fields = self.fields(sent)
                self.assertEqual(fields[dtomodel.FIELD_DEF], row["i"])
                self.assertAlmostEqual(fields[items.FIELD_STRENGTH], native, places=3)

    def test_entire_lure_catalog_has_exact_factory_slots_strength_and_parent(self):
        defaults = items._lure_hook_defaults()
        self.assertEqual(len(defaults), 2099)
        self.assertEqual(len(items._LURE_NO_HOOKS), 1079)
        for sid in sorted(set(defaults) | set(items._LURE_NO_HOOKS)):
            with self.subTest(lure=sid):
                expected = defaults.get(sid, [])
                element = items.build_element(sid, self.lure, favorite=False, keep_nested=True)
                self.assertIsNotNone(element)
                fields = self.fields(items.apply_strength(element))
                slots = (fields.get(wear.LURE_HOOKS_FIELD) or {}).get("items", [])
                self.assertEqual(len(slots), len(expected))
                self.assertEqual(items._lure_hook_count(sid), len(expected))
                for slot, (hook, expected_sid) in enumerate(zip(slots, expected)):
                    part = hook["fields"]
                    self.assertEqual(items.def_index_map()[part[dtomodel.FIELD_DEF]], expected_sid)
                    self.assertEqual(part[dtomodel.FIELD_GUID], items._lure_hook_guid(self.lure, slot))
                    self.assertEqual(part.get("odflendafcg"), self.lure)
                    self.assertAlmostEqual(part[items.FIELD_STRENGTH], items.strength_of(expected_sid), places=4)

    def remove_factory(self):
        self.swap("15/2", self.factory)

    def test_broken_template_hook_removal_and_new_hook_do_not_inherit_old_slot(self):
        self.assertIn("lure.hook.0", self.h._wear_parts(self.sess, self.lure))
        wear.break_gear(self.uid, self.lure, "lure.hook.0")
        with self.assertRaises(RpcError):
            self.h._assert_item_usable(self.sess, self.lure)
        original = self.fields(self.h._element_for_guid(self.sess, self.lure))
        self.assertEqual(original[wear.LURE_HOOKS_FIELD]["items"][0]["fields"][wear.FIELD_GUID], self.factory)
        self.remove_factory()
        self.assertTrue(wear.is_broken(self.uid, self.factory, "hook"))
        self.assertEqual(wear.cond(self.uid, self.factory, "hook"), 0.0)
        removed = self.fields(self.h._element_for_guid(self.sess, self.factory))
        self.assertEqual(removed[wear.FIELD_COND], 0.0)
        self.assertTrue(removed[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        self.assertNotIn("lure.hook.0", self.h._wear_parts(self.sess, self.lure))
        self.h._assert_item_usable(self.sess, self.lure)
        with self.assertRaises(RpcError):
            self.swap("15/1", self.factory)
        self.assertEqual(inventory.find_by_guid(self.uid, self.factory)["count"], 1)
        replacement = self.buy_hook()
        self.swap("15/1", replacement)
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure)[0], (0, replacement, self.hook_item))
        self.assertEqual(wear.cond(self.uid, self.lure, "lure.hook.0"), 1.0)
        self.h._assert_item_usable(self.sess, self.lure)
        self.assertTrue(wear.is_broken(self.uid, self.factory, "hook"))
        self.assertIsNone(inventory.find_by_guid(self.other_uid, self.factory))
        other = self.fields(self.h._element_for_guid(self.other, self.lure))
        self.assertEqual(other[wear.LURE_HOOKS_FIELD]["items"][0]["fields"][wear.FIELD_COND], 1.0)

    def test_partial_wear_survives_mount_more_use_unmount_and_reconnect(self):
        self.remove_factory()
        hook = self.buy_hook()
        wear.tick(self.uid, hook, "hook", self.cap * .25)
        self.swap("15/1", hook)
        self.assertAlmostEqual(wear.used(self.uid, self.lure, "lure.hook.0"), self.cap * .25)
        wear.tick(self.uid, self.lure, "lure.hook.0", self.cap * .10)
        self.swap("15/2", hook)
        self.assertAlmostEqual(wear.cond(self.uid, hook, "hook"), .65)
        self.assertNotIn("lure.hook.0", wear.snapshot(self.uid, self.lure))
        self.h._schedule_item_push.assert_not_called()
        dbutil.close_cached()
        reconnect = Handlers(Templates())
        restored = self.fields(reconnect._element_for_guid(self.sess, hook))
        self.assertAlmostEqual(restored[wear.FIELD_COND], .65, places=6)
        self.assertAlmostEqual(restored[wear.FIELD_WEAR], .65, places=6)

    def test_stack_hook_uses_own_guid_and_does_not_damage_remaining_stack(self):
        self.remove_factory()
        stock = self.buy_hook(count=3)
        wear.tick(self.uid, stock, "hook", self.cap * .2)
        with patch("rf4server.handlers.use_item_ok", wraps=use_item_ok) as response:
            self.swap("15/1", stock)
        mounted = inventory.lure_hooks(self.uid, self.lure)[0][1]
        self.assertNotEqual(mounted, stock)
        self.assertEqual(response.call_args.kwargs["remove_guids"], [mounted])
        self.assertTrue(response.call_args.kwargs["added"])
        self.assertEqual(inventory.find_by_guid(self.uid, stock)["count"], 2)
        self.assertIsNone(inventory.find_by_guid(self.uid, mounted))
        self.assertAlmostEqual(wear.cond(self.uid, stock, "hook"), .8)
        self.assertAlmostEqual(wear.cond(self.uid, self.lure, "lure.hook.0"), .8)
        wear.tick(self.uid, self.lure, "lure.hook.0", self.cap * .1)
        self.swap("15/2", mounted)
        self.assertEqual(inventory.find_by_guid(self.uid, stock)["count"], 2)
        self.assertEqual(inventory.find_by_guid(self.uid, mounted)["count"], 1)
        self.assertAlmostEqual(wear.cond(self.uid, stock, "hook"), .8)
        self.assertAlmostEqual(wear.cond(self.uid, mounted, "hook"), .7)

    def test_repeated_factory_unmount_does_not_duplicate_hook(self):
        self.remove_factory()
        self.remove_factory()
        self.assertEqual(inventory.find_by_guid(self.uid, self.factory)["count"], 1)
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure)[0], (0, b"", ""))

    def test_full_lure_refuses_install_without_consuming_or_overwriting_hook(self):
        hook = self.buy_hook(count=2)
        with self.assertRaises(RpcError):
            self.swap("15/1", hook)
        self.assertEqual(inventory.find_by_guid(self.uid, hook)["count"], 2)
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure), [])

    def test_wear_transfer_failure_rolls_back_split_slot_and_consumption(self):
        self.remove_factory()
        hook = self.buy_hook(count=3)
        wear.tick(self.uid, hook, "hook", self.cap * .2)
        with inventory.conn() as c:
            c.execute("""CREATE TRIGGER fail_hook_transfer BEFORE INSERT ON item_wear
                         WHEN NEW.part='lure.hook.0'
                         BEGIN SELECT RAISE(ABORT,'test wear failure'); END""")
        before = inventory.list_guids(self.uid)
        with self.assertRaisesRegex(Exception, "test wear failure"):
            self.swap("15/1", hook)
        self.assertEqual(inventory.list_guids(self.uid), before)
        self.assertEqual(inventory.find_by_guid(self.uid, hook)["count"], 3)
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure)[0], (0, b"", ""))
        self.assertAlmostEqual(wear.cond(self.uid, hook, "hook"), .8)

    def test_wear_transfer_replaces_old_slot_only_and_copies_raw_exhaustion(self):
        source = b"S" * 16
        wear.break_gear(self.uid, self.lure, "lure.hook.0")
        wear.tick(self.uid, self.lure, "lure.body", 50)
        wear.break_gear(self.other_uid, self.lure, "lure.hook.0")
        wear.transfer_hook(self.uid, source, "hook", self.lure, "lure.hook.0")
        self.assertEqual(wear.cond(self.uid, self.lure, "lure.hook.0"), 1.0)
        self.assertEqual(wear.used(self.uid, self.lure, "lure.body"), 50)
        self.assertTrue(wear.is_broken(self.other_uid, self.lure, "lure.hook.0"))
        wear.tick(self.uid, source, "hook", self.cap)
        wear.transfer_hook(self.uid, source, "hook", self.lure, "lure.hook.0", keep_source=True)
        self.assertEqual(wear.used(self.uid, self.lure, "lure.hook.0"), self.cap)
        self.assertFalse(wear.is_broken(self.uid, self.lure, "lure.hook.0"))
        self.assertEqual(wear.used(self.uid, source, "hook"), self.cap)

    def test_unmount_failure_rolls_back_restored_item_and_wear_transfer(self):
        wear.break_gear(self.uid, self.lure, "lure.hook.0")
        with inventory.conn() as c:
            c.execute("""CREATE TRIGGER fail_hook_clear BEFORE INSERT ON lure_hooks
                         WHEN NEW.hook_item=''
                         BEGIN SELECT RAISE(ABORT,'test hook clear failure'); END""")
        with self.assertRaisesRegex(Exception, "test hook clear failure"):
            self.remove_factory()
        self.assertIsNone(inventory.find_by_guid(self.uid, self.factory))
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure), [])
        self.assertTrue(wear.is_broken(self.uid, self.lure, "lure.hook.0"))
        self.assertNotIn("hook", wear.snapshot(self.uid, self.factory))


if __name__ == "__main__":
    unittest.main()
