"""物品署名 coaedglnojk：自制产物显示本人昵称，购买/模板物品不显示。

官服 4/5 样例里的食物/饮料/饵料带着原作者的署名，服务端以前直接
沿用，玩家买的每一份咖啡、蜂蜜都顶着别人的名字。制作时按 guid 记录昵称，
下发元素时写回；没有记录的（购买、奖励、模板背包）一律清成 null。
"""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, places, skills as skill_state


class ItemMakerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-item-maker-")
        self.patches = []
        db = str(Path(self.tmp.name) / "test.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                patched = patch.object(module, "DB", db)
                patched.start()
                self.patches.append(patched)
        self.uid = accounts.create("maker-owner", level=1)
        # 昵称就是客户端物品卡片上显示的那行作者名。
        self.sess = PlayerSession("maker-owner", self.uid, "本机玩家", 1)
        self.h = Handlers(self.templates)
        self.h._conn = Mock()
        for name in ("_push_element_refresh", "_schedule_inventory_sync",
                     "_schedule_rig_push", "_push_many", "_push_removed_guids",
                     "_schedule_item_push", "_push_wallet", "_maintain_tours"):
            if hasattr(self.h, name):
                setattr(self.h, name, Mock())
        places.save(self.uid, "level_001_lake")
        # 烹调子技能 202 的解锁阈值要跨过去，制作才不会被拒。
        skill_state.set_progress(self.uid, 200.0, 6)

    def tearDown(self):
        dbutil.close_cached()
        for patched in reversed(self.patches):
            patched.stop()
        self.tmp.cleanup()

    def maker(self, system_id, guid):
        element = items.build_element(system_id, guid)
        self.assertIsNotNone(element)
        _, value, end = dtomodel.decode_value(items.layouts(), element)
        self.assertEqual(end, len(element))
        return value["fields"].get("coaedglnojk")

    def test_purchased_food_never_inherits_the_captured_author(self):
        # thermos_coffee 的官服样例带原作者署名；购买没有制作记录。
        guid, _total = inventory.add_purchase(
            self.uid, "thermos_coffee", 0, stackable=True, qty=1)
        self.assertIsNone(self.maker("thermos_coffee", guid))

    def test_crafted_food_shows_the_crafting_player(self):
        potato, _total = inventory.add_purchase(
            self.uid, "potatoes", 0, stackable=True, qty=1)
        request = {
            "recipe": "craft_cook_baked_potato", "tools": [],
            "materials": [{"slot": "craft_material_potato",
                           "item": "potatoes", "guid": potato}],
            "custom_name": None, "count": 0, "flag": False,
        }
        with patch("rf4server.craft.parse_request", return_value=request):
            raw = self.h._cook(self.sess, b"")
        self.assertIsNotNone(raw)
        rows = [dict(row) for row in inventory.list_items(self.uid)
                if row["item_id"] == "baked_potato"]
        self.assertEqual(len(rows), 1)
        guid = bytes(rows[0]["guid"])
        self.assertEqual(inventory.maker_by_guid(guid), "本机玩家")
        self.assertEqual(self.maker("baked_potato", guid), "本机玩家")

    def test_template_backpack_food_stays_anonymous(self):
        """登录推送的模板背包物品没有制作记录，不能出现官服作者名。"""
        elements = self.h._backpack_template_map()
        checked = 0
        for guid, element in elements.items():
            fields = dtomodel.decode_value(items.layouts(), element)[1]["fields"]
            if "coaedglnojk" in fields:
                checked += 1
                self.assertIsNone(fields["coaedglnojk"], guid.hex())
        self.assertGreater(checked, 0, "模板背包里没有带署名物品，测试失去意义")


if __name__ == "__main__":
    unittest.main()
