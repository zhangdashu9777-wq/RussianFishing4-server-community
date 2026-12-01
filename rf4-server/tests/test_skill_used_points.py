"""技能页「存入点」：客户端按 nlhmndaggei 组去重，服务端下发时清掉分组 id。

客户端 `gfaepcldomm.bkikbaekcgc`（RVA 0x9753f0）遍历子技能时用
`nlhmndaggei`（+0x24）做去重 key：同一组只累加**第一个成员**的点数。
501 手竿 / 503 博洛尼亚竿同属组 1，玩家给 503 加点时 501 仍是 0，
客户端的存入点因此恒为 0。这里锁定修复后的下发口径：

* 下发时把每个子技能的 `nlhmndaggei` 清 0，客户端逐项独立累计；
* 各卡片仍是自己的点数（不会出现「手竿自动跟着加」）；
* 按客户端算法重算的存入点等于玩家实际投入。
"""

from __future__ import annotations

import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, skills as protocol
from rf4server.templates import Templates
from rf4state import accounts, dbutil, skillpoints, skills

CATEGORY = 1
GROUP_LEADER = 501
GROUP_MEMBER = 503


def client_used_points(category_fields: dict) -> int:
    """复刻 `bkikbaekcgc`：按 nlhmndaggei 去重，只累加已解锁成员的点数。"""
    seen: set[int] = set()
    total = 0
    for sub in category_fields["hfahneklkcp"]["items"]:
        subf = sub["fields"]
        group = int(subf.get("nlhmndaggei") or 0)
        if group > 0:
            if group in seen:
                continue
            seen.add(group)
        if not subf.get("amfiahegdje"):
            continue
        total += int(subf.get("dfmeofjoiio") or 0)
    return total


class SkillUsedPointsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-skill-used-")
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
        self.uid = accounts.register("used-points", "a" * 40)
        accounts.set_level(self.uid, 60)
        skills.set_progress(self.uid, 100.0, CATEGORY)
        skillpoints.conn()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def category_fields(self) -> dict:
        source = Templates().get("5/1")
        raw = protocol.build_world_state(source, dtomodel.Layouts(), self.uid)
        fields, end = dtomodel.decode_body(dtomodel.Layouts(), 311, raw, 5)
        self.assertEqual(end, len(raw))
        for category in fields["fmnfmoeopif"]["items"]:
            if int(category["fields"].get("ndnngghaelp") or 0) == CATEGORY:
                return category["fields"]
        self.fail("大类 1 缺失")

    def sub(self, skill_id: int, category: dict | None = None) -> dict:
        fields = category if category is not None else self.category_fields()
        for sub in fields["hfahneklkcp"]["items"]:
            if int(sub["fields"].get("iiijkdapekg") or 0) == skill_id:
                return sub["fields"]
        self.fail("子技能 %s 缺失" % skill_id)

    def allocate(self, skill_id: int, points: int) -> None:
        with skills.conn() as c:
            c.execute("INSERT INTO skill_points VALUES(?,?,?,?)",
                      (self.uid, CATEGORY, skill_id, points))

    def test_group_member_points_count_as_used_points(self):
        # 用户截图场景：只给 503（博洛尼亚竿）加 1 点。
        self.allocate(GROUP_MEMBER, 1)
        fields = self.category_fields()
        self.assertEqual(self.sub(GROUP_LEADER, fields)["dfmeofjoiio"], 0)
        self.assertEqual(self.sub(GROUP_MEMBER, fields)["dfmeofjoiio"], 1)
        self.assertEqual(client_used_points(fields), 1)

    def test_every_group_id_is_cleared_before_sending(self):
        # 客户端靠 nlhmndaggei 去重，保留原值会让组内只剩第一个成员被统计。
        self.allocate(GROUP_MEMBER, 2)
        fields = self.category_fields()
        for sub in fields["hfahneklkcp"]["items"]:
            self.assertEqual(int(sub["fields"].get("nlhmndaggei") or 0), 0,
                             sub["fields"].get("iiijkdapekg"))

    def test_points_on_several_members_are_all_counted(self):
        self.allocate(GROUP_LEADER, 1)
        self.allocate(GROUP_MEMBER, 2)
        fields = self.category_fields()
        self.assertEqual(self.sub(GROUP_LEADER, fields)["dfmeofjoiio"], 1)
        self.assertEqual(self.sub(GROUP_MEMBER, fields)["dfmeofjoiio"], 2)
        self.assertEqual(client_used_points(fields), 3)

    def test_ungrouped_skill_keeps_its_own_points(self):
        self.allocate(504, 1)
        fields = self.category_fields()
        self.assertEqual(self.sub(504, fields)["dfmeofjoiio"], 1)
        self.assertEqual(self.sub(GROUP_LEADER, fields)["dfmeofjoiio"], 0)
        self.assertEqual(client_used_points(fields), 1)

    def test_points_of_a_locked_group_are_not_counted(self):
        # 515/516（sbirolino）阈值 100：进度 50% 时整组未解锁。
        skills.set_progress(self.uid, 50.0, CATEGORY)
        self.allocate(515, 2)
        fields = self.category_fields()
        self.assertFalse(self.sub(515, fields)["amfiahegdje"])
        self.assertEqual(client_used_points(fields), 0)


if __name__ == "__main__":
    unittest.main()
