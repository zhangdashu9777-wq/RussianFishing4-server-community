"""子技能加点上限：四个钓鱼大类按描述封顶，其余大类服务端不限制。

用户 2026-11-11 口径：捕获鱼饵 / 技术技能 / 烹调术 / 配置诱饵 / 制作拟饵 /
制作辅助用品 / 大类 10 的子技能**服务端无上限**，只受闲余点数和账号预算
约束；浮子钓鱼 / 纺车钓法 / 水底钓鱼 / 海洋钓鱼仍按客户端描述的等级条数
（3/5/7 级，纯解锁项 0 级不可加点）。
"""

from __future__ import annotations

import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, dbutil, skillpoints, skills


class SkillLevelCapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-skill-cap-")
        self.patches = []
        database = str(Path(self.temp.name) / "accounts.db")
        root = Path(__file__).resolve().parents[1]
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", database)
                p.start()
                self.patches.append(p)
        extra = patch.object(skillpoints, "EXTRA_INITIAL_POINTS", 0)
        extra.start()
        self.patches.append(extra)
        self.uid = accounts.register("skill-cap", "a" * 40)
        accounts.set_level(self.uid, 60)          # 152 点
        skillpoints.conn()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def test_categories_outside_the_four_fishing_types_have_no_server_cap(self):
        for category, skill in ((4, 101), (6, 201), (7, 401), (8, 601),
                                (5, 801), (9, 2), (10, 901)):
            with self.subTest(category=category, skill=skill):
                self.assertIsNone(skills.max_level(category, skill))
                self.assertIsNone(skills.max_level(category))
                # 模板 cap 是 0/3/5/7，服务端允许继续加。
                for level in range(1, 9):
                    self.assertEqual(
                        skillpoints.spend(self.uid, category, skill), level)

    def test_unlimited_categories_keep_every_point_when_reading_back(self):
        for _ in range(6):
            self.assertEqual(skillpoints.spend(self.uid, 4, 101), _ + 1)
        self.assertEqual(skills.get_points(self.uid, 4), {101: 6})
        self.assertEqual(skills.capped_points(self.uid, 4), {101: 6})

    def test_four_fishing_categories_keep_their_described_caps(self):
        for _ in range(7):
            self.assertEqual(skillpoints.spend(self.uid, 1, 501), _ + 1)
        self.assertIsNone(skillpoints.spend(self.uid, 1, 501))
        self.assertEqual(skills.get_points(self.uid, 1), {501: 7})
        # 纯解锁项（cap=0）依旧不能加点。
        self.assertIsNone(skillpoints.spend(self.uid, 1, 509))

    def test_unlimited_categories_still_require_a_free_point(self):
        accounts.set_level(self.uid, 2)           # 1 点
        self.assertEqual(skillpoints.spend(self.uid, 6, 201), 1)
        self.assertEqual(skillpoints.available(self.uid), 0)
        self.assertIsNone(skillpoints.spend(self.uid, 6, 201))


if __name__ == "__main__":
    unittest.main()
