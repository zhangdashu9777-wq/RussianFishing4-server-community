"""泄力/力度条同源模型：客户端公式的定点与元素读取。"""
import math
import unittest

from rf4server import items, reeldrag


class ReelDragFormulaTests(unittest.TestCase):
    def test_last_free_setting_equals_friction_plate(self):
        # 28 档（UI 29）= 摩擦片标称值；实测 29 档张力 311.5N / 顶部 349.85N
        # = 88.9%，正是 Venga 摩擦片 31.7kg 的 1/1.125。
        self.assertAlmostEqual(reeldrag.drag_kg(36.3, 28), 36.3, places=6)

    def test_locked_setting_never_slips(self):
        self.assertTrue(math.isinf(reeldrag.drag_newtons(36.3, 29)))
        self.assertTrue(math.isinf(reeldrag.drag_newtons(36.3, 30)))

    def test_default_setting_is_about_forty_one_percent(self):
        # 线上 15（UI 16）是缺省档：((16)/29)^1.5 = 0.4103
        expected = 1.0 + (36.3 * 9.81 - 1.0) * (16.0 / 29.0) ** 1.5
        self.assertAlmostEqual(reeldrag.drag_newtons(36.3, 15), expected, places=6)
        self.assertAlmostEqual(reeldrag.drag_kg(36.3, 15) / 36.3, 0.410, delta=0.002)

    def test_tip_is_friction_times_gravity_times_1_125(self):
        self.assertAlmostEqual(reeldrag.tip_newtons(36.3),
                               36.3 * 9.81 * 1.125, places=6)
        self.assertAlmostEqual(reeldrag.tip_newtons(36.3) / 9.81, 40.8375, places=4)

    def test_last_free_setting_is_eighty_nine_percent_of_tip(self):
        ratio = reeldrag.drag_newtons(31.7, 28) / reeldrag.tip_newtons(31.7)
        self.assertAlmostEqual(ratio, 1.0 / 1.125, places=6)
        self.assertAlmostEqual(ratio * 100.0, 88.89, places=2)

    def test_knob_only_trims_five_percent(self):
        full = reeldrag.drag_newtons(36.3, 20, knob=0.0)
        half = reeldrag.drag_newtons(36.3, 20, knob=1.0)
        self.assertAlmostEqual(half / full, 0.95, places=6)

    def test_missing_friction_plate_is_one_newton_not_zero(self):
        self.assertAlmostEqual(reeldrag.drag_newtons(None, 28), 1.0, places=6)
        self.assertAlmostEqual(reeldrag.drag_newtons(0.0, 28), 1.0, places=6)
        self.assertEqual(reeldrag.tip_newtons(0.0), 0.0)

    def test_curve_is_monotonic_and_resets_at_lock(self):
        values = [reeldrag.drag_newtons(36.3, setting) for setting in range(29)]
        self.assertEqual(values, sorted(values))
        self.assertLess(values[0], 5.0)
        self.assertTrue(math.isinf(reeldrag.drag_newtons(36.3, 29)))

    def test_table_covers_all_settings(self):
        rows = reeldrag.table(36.3)
        self.assertEqual([r['setting'] for r in rows], list(range(30)))
        self.assertEqual(rows[0]['ui'], 1)
        self.assertTrue(rows[29]['locked'])
        self.assertIsNone(rows[29]['drag_kg'])

    def test_describe_mentions_lock_and_ratio(self):
        self.assertIn('锁轮', reeldrag.describe(36.3, 29))
        self.assertIn('88.9%', reeldrag.describe(31.7, 28))
        self.assertIn('摩擦片缺失', reeldrag.describe(None, 15))


class ReelElementFrictionTests(unittest.TestCase):
    def test_reads_friction_force_from_built_reel_element(self):
        # Turion SW 30000 的摩擦片 36.3kg（reel_parameters.json）。
        raw = items.build_element('spin_5274', b'R' * 16,
                                  keep_nested=True, favorite=False)
        self.assertIsNotNone(raw)
        value = reeldrag.friction_kg_from_element(items.apply_strength(raw))
        self.assertAlmostEqual(value, 36.3, delta=0.01)

    def test_missing_nested_parts_returns_none(self):
        raw = items.build_element('spin_5274', b'R' * 16,
                                  keep_nested=False, favorite=False)
        self.assertIsNotNone(raw)
        self.assertIsNone(reeldrag.friction_kg_from_element(raw))

    def test_garbage_element_is_ignored(self):
        for raw in (None, b'', b'\x00' * 8, b'\x01' + b'\xff' * 4):
            with self.subTest(raw=raw):
                self.assertIsNone(reeldrag.friction_kg_from_element(raw))


if __name__ == '__main__':
    unittest.main()
