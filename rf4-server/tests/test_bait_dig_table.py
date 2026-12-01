"""捕获鱼饵（大类 4）的铲子/长柄勺产出表必须与客户端技能定义一致。

对照来源：

* 5/1 模板（`data/templates/full.json` / `low.json`）里大类 4 的全部子技能
  与解锁阈值 `dlmaaeecbci`；
* 客户端 `resources.assets` 的 `ability_<id>` 本地化描述：写明“用铁锹挖土”
  的归铲子，写明“使用长柄勺”的归长柄勺。其余子技能是制备饵料/处理鱼获，
  不产出物品。

2026-11-10 修复：此前漏了 119「捕获蝼蛄」（阈值 95）→ `gryllotalpa`，
玩家把捕获鱼饵练到 95% 后解锁项永远挖不到。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4server import dtomodel
from rf4state import skills

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT / "data" / "templates"

# 客户端本地化描述明确的工具归属。
SHOVEL_IDS = {101, 114, 116, 118, 119, 122, 125}
SCOOP_IDS = {108, 109, 111, 115, 121, 127, 136}


def bait_subskills() -> dict[int, float]:
    """从 5/1 模板读大类 4 的 {子技能 id: 解锁阈值}（low 覆盖 full）。"""
    found: dict[int, float] = {}
    for name in ("full", "low"):
        path = TEMPLATE_DIR / f"{name}.json"
        if not path.exists():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        tpl = raw.get("templates", {}).get("5/1")
        if not tpl:
            continue
        payload = bytes.fromhex(tpl["payload"])
        tid = int.from_bytes(payload[1:5], "little")
        fields, _end = dtomodel.decode_body(
            dtomodel.Layouts(), tid, payload, 5)
        for category in fields["fmnfmoeopif"]["items"]:
            cf = category["fields"]
            if int(cf["ndnngghaelp"]) != skills.BAIT_CATEGORY:
                continue
            found = {
                int(sub["fields"]["iiijkdapekg"]):
                    float(sub["fields"].get("dlmaaeecbci") or 0.0)
                for sub in cf["hfahneklkcp"]["items"]
            }
    return found


class BaitDigTableTests(unittest.TestCase):
    def test_tables_cover_every_client_digging_skill_once(self):
        self.assertEqual(set(skills.SHOVEL_SKILLS), SHOVEL_IDS)
        self.assertEqual(set(skills.SCOOP_SKILLS), SCOOP_IDS)
        self.assertFalse(set(skills.SHOVEL_SKILLS) & set(skills.SCOOP_SKILLS))

    def test_thresholds_match_5_1_template(self):
        template = bait_subskills()
        self.assertTrue(template, "5/1 模板缺失，无法校验挖饵阈值")
        for table in (skills.SHOVEL_SKILLS, skills.SCOOP_SKILLS):
            for skill_id, (sys_id, threshold, _name) in table.items():
                self.assertIn(skill_id, template, f"子技能 {skill_id} 不在 5/1 模板")
                self.assertEqual(template[skill_id], threshold,
                                 f"子技能 {skill_id} 阈值与模板不一致")
                self.assertTrue(sys_id)

    def test_every_output_item_is_known_bait(self):
        defs = json.loads((ROOT / "data" / "item_defs.json")
                          .read_text(encoding="utf-8"))
        for table in (skills.SHOVEL_SKILLS, skills.SCOOP_SKILLS):
            for skill_id, (sys_id, _threshold, name) in table.items():
                info = defs.get(sys_id)
                self.assertIsNotNone(info, f"子技能 {skill_id} 的物品 {sys_id} 未定义")
                self.assertEqual(info[1], 27, f"{sys_id} 不是鱼饵（类别 27）")

    def test_full_progress_shovel_yields_mole_cricket(self):
        with patch.object(skills, "add_progress", return_value=100.0), \
                patch.object(skills, "get_points", return_value={}):
            drops = dict(skills.dig(7, "tool_shovel", rng=lambda: 0.0))
        self.assertEqual(set(drops), {row[0] for row in skills.SHOVEL_SKILLS.values()})
        self.assertEqual(drops["gryllotalpa"], 10)

    def test_full_progress_scoop_yields_all_scoop_baits(self):
        with patch.object(skills, "add_progress", return_value=100.0), \
                patch.object(skills, "get_points", return_value={}):
            drops = dict(skills.dig(7, "tool_scoop", rng=lambda: 0.0))
        self.assertEqual(set(drops), {row[0] for row in skills.SCOOP_SKILLS.values()})

    def test_mole_cricket_hidden_below_its_threshold(self):
        with patch.object(skills, "add_progress", return_value=94.0), \
                patch.object(skills, "get_points", return_value={}):
            drops = dict(skills.dig(7, "tool_shovel", rng=lambda: 0.0))
        self.assertNotIn("gryllotalpa", drops)
        self.assertIn("maybug_larva", drops)

    def test_new_year_shovel_shares_shovel_table(self):
        with patch.object(skills, "add_progress", return_value=100.0), \
                patch.object(skills, "get_points", return_value={}):
            drops = dict(skills.dig(7, "shovel_ny25", rng=lambda: 0.0))
        self.assertIn("gryllotalpa", drops)


if __name__ == "__main__":
    unittest.main()
