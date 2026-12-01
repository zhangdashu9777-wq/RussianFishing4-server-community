"""海钓鱼饵套装 sb_box 通过真实 4/8 使用 RPC 拆包。

2026-11-13 修复：客户端背包里的「海钓鱼饵套装」4/8 解不开，原因是
``data/item_kits.json`` 没有 ``sb_box`` 配方（旧 ``item_boxes.json`` 里
``sb_box`` 的内容物指回自身）。补上 6 种海钓饵各 30 个后，验证：
* ``kit_contents('sb_box')`` 返回 6 项，``box_info`` 为 None（走 kit 分支）；
* 4/8 回执成功，6 种内容物各堆叠 30 个入库并出现在回执 added 数组；
* 被解开的套装消耗，未选中的同种套装保留。
"""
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

SEA_BAITS = [
    ("fb_shrimp", 30),
    ("fb_nereis", 30),
    ("fb_lugworm", 30),
    ("fb_squid", 30),
    ("fb_mussel", 30),
    ("fb_scallop", 30),
]


class SeaBaitKitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-sea-kit-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("sea-kit", level=1)
        self.sess = PlayerSession("sea-kit", self.uid, "kit-player", 1)
        self.h = Handlers(self.templates)
        self.h._conn = Mock()
        self.h._push_many = Mock()
        self.h._push_element_refresh = Mock()
        self.h._schedule_item_push = Mock()
        self.h._schedule_inventory_sync = Mock()
        self.h._schedule_rig_push = Mock()
        self.h._prepare_baits(self.sess)
        self.h._conn.reset_mock()
        self.h._push_element_refresh.reset_mock()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def open(self, guid):
        args = [bytes((0x0d,)) + px.i32(0), b"\x0c" + guid]
        return self.h.handle("4/8", px.REQUEST_PREFIX + px.encode_args(args, tail=0), self.sess)

    def test_kit_contents(self):
        self.assertEqual(
            [(part["sys"], part["count"]) for part in items.kit_contents("sb_box")],
            SEA_BAITS,
        )
        self.assertIsNone(items.box_info("sb_box"))
        self.assertTrue(items.is_kit_box("sb_box"))
        self.assertEqual(items.delivery_for("sb_box"), ("sb_box", 1))

    def test_open_sea_bait_kit(self):
        selected, _ = inventory.add_purchase(self.uid, "sb_box")
        untouched, _ = inventory.add_purchase(self.uid, "sb_box")
        reply = self.open(selected)
        self.assertEqual(reply[:5], b"\x01\x20\x03\x00\x00")
        _, added, pos = dtomodel.decode_value(items.layouts(), reply, 5)
        _, updated, pos = dtomodel.decode_value(items.layouts(), reply, pos)
        self.assertFalse(updated)
        self.assertEqual(reply[pos:], b"\x06\x01\x00" + selected)
        self.assertEqual(len(added["items"]), len(SEA_BAITS))

        by_id = {}
        for element in added["items"]:
            fields = element["fields"]
            content = items.def_index_map()[fields[dtomodel.FIELD_DEF]]
            guid = fields[dtomodel.FIELD_GUID]
            row = inventory.find_by_guid(self.uid, guid)
            self.assertIsNotNone(row)
            self.assertEqual(row["item_id"], content)
            self.assertEqual(row["count"], 30)
            self.assertEqual(fields[dtomodel.FIELD_COUNT], 30)
            by_id.setdefault(content, []).append(guid)

        for sid, count in SEA_BAITS:
            self.assertEqual(len(by_id[sid]), 1, sid)
            self.assertEqual(inventory.find_by_guid(self.uid, by_id[sid][0])["count"], count)

        self.assertIsNone(inventory.find_by_guid(self.uid, selected))
        self.assertEqual(inventory.find_by_guid(self.uid, untouched)["count"], 1)


if __name__ == "__main__":
    unittest.main()
