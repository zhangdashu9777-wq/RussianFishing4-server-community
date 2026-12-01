"""New kit lines use factory metres; explicit one-metre remnants stay short."""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory


class KitLineLengthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-kit-line-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("kit-line", level=1)
        self.sess = PlayerSession("kit-line", self.uid, "kit-player", 1)
        self.h = Handlers(self.templates)
        self.h._conn = Mock()
        self.h._push_many = Mock()
        self.h._push_element_refresh = Mock()
        self.h._schedule_inventory_sync = Mock()
        self.h._schedule_rig_push = Mock()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def assert_metres(self, guid, expected):
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], expected)
        element = self.h._element_for_guid(self.sess, guid, touch=False)
        self.assertEqual(items.element_count(element), expected)

    def test_open_float_kit_grants_full_native_line_in_inventory_and_dto(self):
        kit, _ = inventory.add_purchase(self.uid, "box_float_start")
        args = [bytes((px.T_INT32,)) + px.i32(0), b"\x0c" + kit]
        reply = self.h.handle("4/8", px.REQUEST_PREFIX + px.encode_args(args, tail=0), self.sess)
        self.assertEqual(reply[:5], b"\x01\x20\x03\x00\x00")
        self.assertIsNone(inventory.find_by_guid(self.uid, kit))
        lines = [r for r in inventory.list_items(self.uid) if r["item_id"] == "mono_15067"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(items.line_spec("mono_15067")["m"], 120)
        self.assert_metres(bytes(lines[0]["guid"]), 120)
        deliveries = self.h._push_many.call_args.args[0]
        self.assertIn(("mono_15067", bytes(lines[0]["guid"]), 120), deliveries)

    def test_explicit_one_metre_grants_stay_one_metre_and_separate_from_new_rolls(self):
        for sid in ("mono_15067", "br_leader_40087"):
            with self.subTest(item=sid):
                full, total = self.h._grant_items(self.sess, sid, 1)
                self.assertEqual(total, items.line_spec(sid)["m"])
                self.assert_metres(full, total)
                short, left = self.h._grant_items(self.sess, sid, 1, amount=1)
                self.assertNotEqual(short, full)
                self.assertEqual(left, 1)
                self.assert_metres(short, 1)
                self.assert_metres(full, total)


if __name__ == "__main__":
    unittest.main()
