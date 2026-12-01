"""轮油属性：耐久加成、抛投距离加成、价格表与安装识别。"""
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rf4server import handlers, items, reeloil, stores
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, rigs, wear

ROOT = Path(__file__).resolve().parents[1]


class ReelOilTableTests(unittest.TestCase):
    """属性表本身：21 种油、数值与用户给定的一致。"""

    def test_all_oils_present(self) -> None:
        oils = reeloil.oils()
        self.assertEqual(len(oils), 21)
        defs = json.load(open(ROOT / "data" / "item_defs.json", encoding="utf-8"))
        class10 = {sid for sid, row in defs.items()
                   if isinstance(row, list) and len(row) > 1 and row[1] == 10}
        self.assertEqual(set(oils), class10)

    def test_values(self) -> None:
        ef = reeloil.info("ef_reel_oil")
        self.assertEqual(ef["silver_cents"], 490)
        self.assertAlmostEqual(ef["durability_pct"], 100.0)
        self.assertAlmostEqual(reeloil.cast_factor("ef_reel_oil"), 1.0155)
        extra = reeloil.info("sb_e_reel_oil")
        self.assertEqual(extra["silver_cents"], 31880)
        self.assertAlmostEqual(extra["durability_pct"], 267.3)
        # 267.3% 耐久加成 = 磨损量除以 2.673。
        self.assertAlmostEqual(reeloil.durability_factor("sb_e_reel_oil"),
                               100.0 / 267.3)
        # 没有油 / 表外 id 都是中性值。
        self.assertEqual(reeloil.durability_factor(None), 1.0)
        self.assertEqual(reeloil.cast_factor(None), 1.0)
        self.assertEqual(reeloil.durability_factor("no_such_oil"), 1.0)

    def test_synthalb_dynamic_oil_value(self) -> None:
        # 用户表里写作 112,87%，含义是 112.87。
        row = reeloil.info("sl_d_reel_oil")
        self.assertAlmostEqual(row["durability_pct"], 112.87)


class ReelOilElementTests(unittest.TestCase):
    """从卷线器元素里识别油子件。"""

    def test_oil_read_from_nested_reel_element(self) -> None:
        el = items.build_element("bclp_5013", b"R" * 16, keep_nested=True)
        self.assertIsNotNone(el)
        self.assertEqual(reeloil.oil_id(el), "ef_reel_oil")
        # 元素内容缓存命中同一结果。
        self.assertEqual(reeloil.oil_id_cached(el), "ef_reel_oil")

    def test_plain_element_has_no_oil(self) -> None:
        # 默认 keep_nested=False 会清空子件，背包卡片元素不带油。
        el = items.build_element("bclp_5013", b"R" * 16)
        self.assertIsNone(reeloil.oil_id(el))
        self.assertIsNone(reeloil.oil_id(None))


class ReelOilHandlerTests(unittest.TestCase):
    """耐久加成作用到上鱼磨损，抛投加成作用到 14/1 距离。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-reeloil-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("Reel oil angler")
        self.sess = PlayerSession("reel-oil", self.uid, "Reel oil angler", 2)
        self.h = Handlers(Templates())
        self.h._maintain_tours = Mock()
        self.h._schedule_rig_push = Mock()
        by_class = {}
        for guid in self.h._backpack_template_map():
            definition = items.item_definition(
                self.h._system_id_of(self.sess, guid) or "")
            if definition:
                by_class.setdefault(definition[1], guid)
        self.rod = by_class[3]
        self.reel = by_class[6]
        rigs.save(self.uid, self.rod, {
            "type": 1, "name": "reel-oil-test", "line": None,
            "reel": self.reel, "comps": [], "tip": None,
        })

    def tearDown(self) -> None:
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def test_durability_bonus_scales_reel_wear(self) -> None:
        # 耐久加成 200%：齿轮每上鱼一次只磨 0.5 次。
        with patch.object(self.h, "_reel_oil_state",
                          return_value=("sb_e_reel_oil", 2.0)):
            self.h._wear_fish(self.sess, self.rod)
        self.assertAlmostEqual(
            wear.used(self.uid, self.reel, "reel.gear"), 0.5, places=6)
        # 竿件不受轮油影响，仍按 1 次记。
        self.assertAlmostEqual(
            wear.used(self.uid, self.rod, "rod.rings"), 1.0, places=6)

    def test_no_bonus_keeps_one_tick(self) -> None:
        with patch.object(self.h, "_reel_oil_state", return_value=(None, 1.0)):
            self.h._wear_fish(self.sess, self.rod)
        self.assertAlmostEqual(
            wear.used(self.uid, self.reel, "reel.gear"), 1.0, places=6)

    def test_cast_distance_multiplied_by_oil(self) -> None:
        with patch.object(self.h, "_skill_bonus", return_value=None), \
                patch.object(self.h, "_rig_oil_id", return_value=None):
            base = self.h._cast_target_m(self.sess, self.rod)
        with patch.object(self.h, "_skill_bonus", return_value=None), \
                patch.object(self.h, "_rig_oil_id",
                             return_value="sb_e_reel_oil"):
            boosted = self.h._cast_target_m(self.sess, self.rod)
        self.assertAlmostEqual(base, self.h.CAST_BASE_M)
        self.assertAlmostEqual(boosted, base * 1.0077)

    def test_oil_state_cached(self) -> None:
        with patch.object(self.h, "_element_for_guid",
                          wraps=self.h._element_for_guid) as build:
            self.h._reel_oil_state(self.sess, self.reel)
            first = build.call_count
            self.h._reel_oil_state(self.sess, self.reel)
            self.assertEqual(build.call_count, first)
        # 换一个 reel guid 会重新读。
        with patch.object(self.h, "_element_for_guid",
                          wraps=self.h._element_for_guid) as build:
            self.h._reel_oil_state(self.sess, b"X" * 16)
            self.assertEqual(build.call_count, 1)


class ReelOilStorePriceTests(unittest.TestCase):
    """商店货架上的油价格 = 属性表里的银币价（分）。"""

    def test_shelf_prices(self) -> None:
        rows = stores._effective_rows("fishingstore_012")
        by_id = {row[0]: row for row in rows}
        for sid, row in reeloil.oils().items():
            shelf = by_id.get(sid)
            self.assertIsNotNone(shelf, sid)
            self.assertEqual(shelf[1], row["silver_cents"], sid)
            self.assertEqual(shelf[2], 0, sid)
            self.assertGreaterEqual(shelf[3], 1, sid)


class ReelOilWorkshopPriceTests(unittest.TestCase):
    """工作坊换油的材料价按各油自己的银币价，而不是品类固定 50 银。"""

    def test_oil_part_price(self) -> None:
        self.assertEqual(items.part_price_cents("ef_reel_oil", 10), 490)
        self.assertEqual(items.part_price_cents("oil_aquatica", 10), 1380)
        self.assertEqual(items.part_price_cents("sb_e_reel_oil", 10), 31880)

    def test_other_part_classes_keep_base_price(self) -> None:
        defs = json.load(open(ROOT / "data" / "item_defs.json", encoding="utf-8"))
        bearing = next(sid for sid, row in defs.items()
                       if isinstance(row, list) and len(row) > 1 and row[1] == 7)
        self.assertEqual(items.part_price_cents(bearing, 7),
                         items.PART_BASE_PRICE_SILVER[7] * 100)


if __name__ == "__main__":
    unittest.main()
