"""切鱼饵（鱼块/鱼片系列）的单件规格与按体重折算产量。"""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import craft, dtomodel, items
from rf4state import corf, dbutil, inventory


class FishPiecesWeightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-fish-pieces-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(
                    module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = 991001

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def decode(self, raw):
        self.assertIsNotNone(raw)
        _, value, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        return value

    def add_fish(self, guid: bytes, weight_g: int = 592) -> None:
        self.assertTrue(corf.add(self.uid, guid, "c.carp", weight_g, 0.35))

    def test_fish_pieces_keep_seven_gram_piece(self):
        """592 克的鱼切鱼块：每一块都是 7 克 / 40mm，不是整条鱼的尺寸。"""
        fish = b"F" * 16
        self.add_fish(fish)
        made = inventory.craft_from_keepnet(
            self.uid, fish, "c.carp", "fish_pieces", 84)
        self.assertIsNotNone(made)
        rows, parts = made
        self.assertEqual(len(rows), 1)
        _sid, guid, added, total = rows[0]
        self.assertEqual(added, 84)
        self.assertEqual(total, 84)
        self.assertEqual(parts["baitfish_weight_g"], 7.0)
        self.assertEqual(parts["baitfish_length_mm"], 40.0)
        stored = inventory.get_parts(self.uid, guid)
        self.assertEqual(stored["baitfish_weight_g"], 7.0)
        self.assertEqual(stored["baitfish_length_mm"], 40.0)
        fields = self.decode(
            items.build_element("fish_pieces", guid, feed=stored))["fields"]
        self.assertEqual(fields["ijbjficbhog"], 7.0)
        self.assertEqual(fields["hkgndoipdlc"], 40.0)

    def test_legacy_whole_fish_weight_is_overridden_on_delivery(self):
        """旧库存的 parts 存的是整鱼尺寸：下发元素时也纠正成标称值。"""
        raw = items.build_element(
            "fish_pieces", b"G" * 16,
            feed={"baitfish_length_mm": 350.0, "baitfish_weight_g": 592})
        fields = self.decode(raw)["fields"]
        self.assertEqual(fields["ijbjficbhog"], 7.0)
        self.assertEqual(fields["hkgndoipdlc"], 40.0)

    def test_baitfrog_keeps_fifty_gram_piece(self):
        """青蛙仍按 50 克 / 90mm，不受切鱼饵规则影响。"""
        fish = b"H" * 16
        self.add_fish(fish, weight_g=1200)
        made = inventory.craft_from_keepnet(
            self.uid, fish, "c.carp", "baitfrog", 1)
        self.assertIsNotNone(made)
        _rows, parts = made
        self.assertEqual(parts["baitfish_weight_g"], 50.0)
        self.assertEqual(parts["baitfish_length_mm"], 90.0)

    def test_cut_quantity_follows_fish_weight(self):
        """产量 = 鱼体重 ÷ 单件标称质量（至少 1 件）。"""
        cases = (
            ("fish_pieces", 500, 71),
            ("fish_pieces", 592, 84),
            ("fish_pieces", 3, 1),
            ("fb_lf_makrel", 1000, 66),
            ("fb_sf_makrel", 1000, 66),
            ("fb_bf_makrel", 1000, 20),
            ("fb_gf_makrel", 592, 1),
            ("fb_gf_makrel", 3500, 10),
        )
        for product, weight, expected in cases:
            with self.subTest(product=product, weight=weight):
                self.assertEqual(
                    craft.keepnet_cut_quantity(product, weight, 100.0, 4, 0),
                    expected)
        # 活饵/青蛙不是切鱼产物：返回 None，继续走技能产量。
        self.assertIsNone(
            craft.keepnet_cut_quantity("baitfrog", 1000, 100.0, 4, 0))
        self.assertIsNone(
            craft.keepnet_cut_quantity("bait_livefish_perch", 1000, 100.0, 4, 0))

    def test_fillet_series_specs_match_client_catalogue(self):
        """鱼片四种尺寸的质量/长度按客户端标称值下发。"""
        cases = (
            ("fb_lf_saida", 15.0, 70.0),
            ("fb_sf_saida", 15.0, 150.0),
            ("fb_bf_saida", 50.0, 200.0),
            ("fb_gf_saida", 350.0, 350.0),
        )
        for product, weight, length in cases:
            with self.subTest(product=product):
                fields = self.decode(
                    items.build_element(product, b"S" * 16,
                                        feed={"baitfish_length_mm": 350.0,
                                              "baitfish_weight_g": 592}))["fields"]
                self.assertEqual(fields["ijbjficbhog"], weight)
                self.assertEqual(fields["hkgndoipdlc"], length)

    def test_deadfish_keeps_catalogue_specs_without_weight_yield(self):
        """死鱼饵（固定 6 号型号）只按标称规格下发，数量不按体重折算。"""
        cases = (
            ("fb_d_makrel_6", 873.0, 420.0),
            ("fb_d_saida_6", 1500.0, 450.0),
            ("fb_d_seld_6", 500.0, 420.0),
        )
        for product, weight, length in cases:
            with self.subTest(product=product):
                fields = self.decode(
                    items.build_element(product, b"D" * 16,
                                        feed={"baitfish_length_mm": 350.0,
                                              "baitfish_weight_g": 592}))["fields"]
                self.assertEqual(fields["ijbjficbhog"], weight)
                self.assertEqual(fields["hkgndoipdlc"], length)
                self.assertIsNone(
                    craft.keepnet_cut_quantity(product, 1500, 100.0, 4, 0))


if __name__ == "__main__":
    unittest.main()
