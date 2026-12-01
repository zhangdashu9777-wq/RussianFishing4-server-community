"""食品店酒类经验加成：数值表、50 口封顶、混喝累计与结算面板加成行。"""

import copy
from fractions import Fraction
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4proto import phoenix as px
from rf4server import catchprogress, drinkxp, dtomodel, experience, vitals
from rf4server.templates import Templates, build_profile
from rf4state import accounts, dbutil, inventory, progression

ROOT = Path(__file__).resolve().parents[1]

# 用户 2026-11-11 给出的酒类加成表：systemId -> (每口百分点, 游戏小时, 含酒精)
# 用户原话的「单瓶加成」按每口/每份写入 percent_per_serving；整瓶 2 份喝完累计两倍。
CONFIRMED = {
    "rd_ice_vine": (30, 24, True),
    "rd_ice_vine25": (30, 24, True),
    "rd_ice_vine26": (30, 24, True),
    "AV_shamp_tsr": (25, 24, True),
    "rd_white_vine": (22, 24, True),
    "rd_red_vine": (22, 24, True),
    "XXIVA_bottle_vdka": (19, 24, True),
    "zdn_bottle_cogn5": (15, 12, True),
    "boyar_bottle_vdka": (15, 12, True),
    "zdn_bottle_cogn3": (11, 10, True),
    "AV_shamp_1l": (8, 24, True),
    "AV_shamp_1l_8": (6, 11, True),
    "zdn_bottle_vdka": (6, 10, True),
    "rot_bottle_porto": (5, 7, True),
    "wood_bottle_lager": (3.2, 6, True),
    "wood_bottle_dark": (3.5, 6, True),
    "wood_bottle_cask": (4, 6, True),
    "wood_can_lager": (3.2, 6, True),
    "wood_can_dark": (3.5, 6, True),
    "wood_can_cask": (4, 6, True),
    "lb_bottle_eks": (4, 6, True),
    "lb_bottle_krep": (4.5, 6, True),
    "lb_bottle_trad": (5, 6, True),
    "vine_bottle_em": (5, 6, True),
    "apple_sidr": (5, 6, True),
    "hooch_potato": (8, 9, True),
    "hooch_corn": (10, 9, True),
    "thermos_gwein": (7, 6, True),
    "kr_pennik": (6, 6, True),
    "pm_medovuha": (6, 8, True),
    "pm_medovuha_g": (6, 8, True),
    "pm_medovuha_g_8": (6, 8, True),
    "pervach": (7, 7, True),
    "gorilka": (9, 9, True),
    "tungus_vodka": (11, 9, True),
    "kala_vodka": (14, 10, True),
    "lb_bottle_eks_ny": (4, 6, True),
    "lb_bottle_krep_ny": (5, 6, True),
    "lb_bottle_trad_ny": (4.7, 6, True),
    "lb_bottle_ch_ale_ny": (6, 6, True),
    "vodka_glass": (6, 6, True),
    "g_vine_bottle": (7, 12, True),
}


class DrinkBonusTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="rf4-drink-")
        self.addCleanup(scratch.cleanup)
        database = str(Path(scratch.name) / "accounts.db")
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.enterContext(patch.object(module, "DB", database))
        self.addCleanup(dbutil.close_cached)
        self.uid = accounts.register("drinks", "c" * 40)
        self.conn = progression.conn()

    def test_every_store_drink_uses_the_confirmed_bonus(self):
        items = drinkxp.rules()["items"]
        for sid, (percent, hours, alcohol) in CONFIRMED.items():
            with self.subTest(drink=sid):
                self.assertIn(sid, items)
                self.assertAlmostEqual(items[sid]["percent_per_serving"], percent)
                self.assertAlmostEqual(items[sid]["game_hours"], hours)
                self.assertIs(items[sid]["alcohol"], alcohol)

    def test_single_drink_stops_at_50_portions(self):
        for _ in range(60):
            drinkxp.grant(self.conn, self.uid, "g_vine_bottle")
        row = self.conn.execute(
            "SELECT portions FROM player_drink_xp WHERE userid=? AND item_id=?",
            (self.uid, "g_vine_bottle")).fetchone()
        self.assertEqual(row[0], 50)
        status = drinkxp.status(self.conn, self.uid)
        self.assertEqual(status["portions"], 50)
        # 7%/口 × 50 口 = +350%。
        self.assertAlmostEqual(status["alcohol_percent"], 350.0)
        self.assertAlmostEqual(status["multiplier"], 4.5)

    def test_mixed_drinks_scale_to_the_50_portion_cap(self):
        for _ in range(40):
            drinkxp.grant(self.conn, self.uid, "g_vine_bottle")
        for _ in range(60):
            drinkxp.grant(self.conn, self.uid, "vodka_glass")
        status = drinkxp.status(self.conn, self.uid)
        # 总 90 口超出 50 口上限：各款按口数等比折算（40/90、50/90）。
        scale = 50 / 90
        self.assertEqual(status["portions"], 50)
        self.assertAlmostEqual(status["alcohol_percent"],
                               7.0 * 40 * scale + 6.0 * 50 * scale, places=4)

    def test_full_tungus_does_not_swallow_white_moonshine_portions(self):
        # 用户 2026-11-11 实测场景：TUNGUS 50 口 + 白干儿 24 口（共 74 口）。
        # 旧逻辑把白干儿整个丢弃；现在总口数封顶 50，两款按口数等比例折算后都计入。
        for _ in range(50):
            drinkxp.grant(self.conn, self.uid, "tungus_vodka")
        for _ in range(24):
            drinkxp.grant(self.conn, self.uid, "pervach")
        status = drinkxp.status(self.conn, self.uid)
        scale = 50 / 74
        self.assertEqual(status["portions"], 50)
        self.assertAlmostEqual(status["alcohol_percent"],
                               11.0 * 50 * scale + 7.0 * 24 * scale, places=4)
        self.assertAlmostEqual(status["multiplier"],
                               1 + (550 + 168) * scale / 100, places=5)

    def test_alcohol_and_nonalcohol_are_reported_separately(self):
        for _ in range(3):
            drinkxp.grant(self.conn, self.uid, "pervach")       # 7%/口，含酒精
        for _ in range(2):
            drinkxp.grant(self.conn, self.uid, "kala_bot")      # 9.3%/口，无酒精
        status = drinkxp.status(self.conn, self.uid)
        self.assertAlmostEqual(status["alcohol_percent"], 21.0)
        self.assertAlmostEqual(status["nonalcohol_percent"], 18.6)
        self.assertAlmostEqual(status["percent"], 39.6)
        self.assertAlmostEqual(status["multiplier"], 1.396)

    def test_each_drink_expires_on_its_own_game_hours(self):
        drinkxp.grant(self.conn, self.uid, "g_vine_bottle")     # 12 游戏小时
        drinkxp.grant(self.conn, self.uid, "vodka_glass")       # 6 游戏小时
        self.assertAlmostEqual(drinkxp.status(self.conn, self.uid)["percent"], 13.0)
        # 游戏小时 = 现实 150 秒；过 6 小时后伏特加失效，热红酒还在。
        drinkxp.elapse(self.conn, self.uid, 6 * 150)
        status = drinkxp.status(self.conn, self.uid)
        self.assertAlmostEqual(status["percent"], 7.0)
        self.assertEqual([item["item_id"] for item in status["items"]], ["g_vine_bottle"])

    def test_experience_accepts_the_50_portion_multiplier(self):
        base = experience.calculate("c.carp", 1000, place="level_001_lake")
        boosted = experience.calculate("c.carp", 1000, place="level_001_lake",
                                       drink_multiplier=7.0)
        self.assertEqual(boosted["xp"], base["xp"] * 7)

    def test_bonus_rows_encode_alcohol_and_nonalcohol(self):
        for _ in range(2):
            drinkxp.grant(self.conn, self.uid, "pervach")
        for _ in range(1):
            drinkxp.grant(self.conn, self.uid, "sbiten")
        status = drinkxp.status(self.conn, self.uid)
        status = dict(status, base_xp=1000)
        # 探测模式（probe_types）是排障用的临时配置，测试里显式关掉。
        config = copy.deepcopy(drinkxp.rules())
        bonus = config["result_bonus"]
        bonus.pop("probe_types", None)
        bonus["enabled"] = True
        bonus["bonus_rows"] = True
        with patch.object(drinkxp, "rules", return_value=config):
            rows = drinkxp.bonus_rows(status)
        # 类型号取自 data/drink_xp_rules.json 的 result_bonus：客户端只给部分枚举
        # 建结算条目（反汇编 cmeohkcpjge：4~7 有运行时条件、15~17 无条件，其余丢弃）。
        # 306 是纪录通道，用独立的 record_* 枚举（默认 6/7）；310 奖励卡的
        # kodcfpihaig 是 55/59，两套数值空间不能混用。
        self.assertEqual([row["type"] for row in rows],
                         [bonus.get("record_alcohol_type", 6),
                          bonus.get("record_nonalcohol_type", 7)])
        # 官服卡片显示「+N XP」+ 名称，percent 和文本都留空。
        self.assertEqual([row["percent"] for row in rows], [0.0, 0.0])
        self.assertEqual([row["int32"] for row in rows], [140, 30])
        self.assertNotIn("text", rows[0])

        encoded = catchprogress.encode_bonus_rows(rows)
        self.assertEqual(encoded[:5], b"\x03\x03" + b"115")
        self.assertEqual(struct.unpack_from("<H", encoded, 5)[0], 2)
        first = encoded[7:]
        self.assertEqual(first[:5], b"\x01" + struct.pack("<I", 306))
        kind, order, amount, percent = struct.unpack_from("<Biqf", first, 5)
        self.assertEqual(kind, bonus.get("record_alcohol_type", 6))
        self.assertEqual(order, 140)          # knhkjpdnldl = 这张卡的 XP
        self.assertEqual(percent, 0.0)
        # pafgjdfomlj 是 FILETIME：高位必须非零，否则客户端不建「奖励」卡。
        self.assertGreater(amount >> 32, 15)
        # hgefgofokjb（str32）留 null：官服样本是 0x7fffffff。
        self.assertEqual(struct.unpack_from("<I", first, 22)[0], 0x7FFFFFFF)

    def test_injected_bonus_rows_keep_the_801_decodable(self):
        templates = Templates()
        payload = templates.get_full("14/4")
        profile = build_profile(templates.get("3/1"), 123456, "bonus_test", 12,
                                balance=1000, gold=10)
        rows = [{"type": 1, "percent": 27.5}]
        updated = catchprogress.inject(
            payload, {"catch_xp": 100, "levels_gained": 0}, profile,
            bonus_rows=rows)
        # 结算包其余字段仍可定位：inject 后 _fields 必须能跳过新的 306 数组。
        spans = catchprogress._fields(updated, 801, 5)
        start, stop = spans["pgnhniiedkf"]
        self.assertEqual(updated[start:start + 5], b"\x03\x03" + b"115")
        count = struct.unpack_from("<H", updated, start + 5)[0]
        self.assertEqual(count, 1)
        body = updated[start + 7:]
        self.assertEqual(body[:5], b"\x01" + struct.pack("<I", 306))
        kind, order, amount, percent = struct.unpack_from("<Biqf", body, 5)
        self.assertEqual((kind, order, amount), (1, 0, 0))
        self.assertAlmostEqual(percent, 27.5)
        self.assertIsNotNone(spans["fmnfmoeopif"])
        self.assertIsNotNone(spans["iingicaldbk"])

    def test_without_bonus_rows_the_field_stays_null(self):
        templates = Templates()
        payload = templates.get_full("14/4")
        profile = build_profile(templates.get("3/1"), 123456, "plain", 12,
                                balance=1000, gold=10)
        updated = catchprogress.inject(
            payload, {"catch_xp": 100, "levels_gained": 0}, profile)
        start, stop = catchprogress._fields(updated, 801, 5)["pgnhniiedkf"]
        self.assertEqual(updated[start:stop], b"\x00")

    def test_reward_rows_encode_into_jofdadhnlgd(self):
        templates = Templates()
        payload = templates.get_full("14/4")
        profile = build_profile(templates.get("3/1"), 123456, "reward", 12,
                                balance=1000, gold=10)
        rows = [{"type": 1, "xp": 1000}, {"type": 6, "xp": 2000}]
        alias = b"173"
        updated = catchprogress.inject(
            payload, {"catch_xp": 3000, "levels_gained": 0}, profile,
            reward_rows=rows, reward_alias=alias)
        spans = catchprogress._fields(updated, 801, 5)
        start, stop = spans["jofdadhnlgd"]
        # 801 第 5 字段里必须能解析出 2 条 811（plhpmhpadcg），
        # 且数组头沿用配置的别名（客户端按别名查元素类型）。
        state = dtomodel.decode_value(catchprogress._layouts(), updated, start)[1]
        self.assertEqual(state["name"], alias.decode("ascii"))
        self.assertEqual([(item["fields"]["fjfejmomhed"],
                           item["fields"]["kbobbfmmibp"])
                          for item in state["items"]],
                         [(1, 1000), (6, 2000)])
        # 后续字段仍能对齐到 801 末尾附近。
        self.assertIsNotNone(spans["iingicaldbk"])
        self.assertEqual(catchprogress.REWARD_TYPE, 811)

    def test_reward_rows_cover_alcohol_and_nonalcohol(self):
        """酒精与无酒精各出一张卡，经验值 = 基础经验 × 各自百分比。"""
        config = copy.deepcopy(drinkxp.rules())
        bonus = config["result_bonus"]
        bonus.pop("probe_types", None)
        bonus.pop("reward_probe", None)
        bonus["enabled"] = True
        bonus["reward_cards"] = True
        bonus["alcohol_reward_type"] = 55
        bonus["nonalcohol_reward_type"] = 59
        with patch.object(drinkxp, "rules", return_value=config):
            rows = drinkxp.reward_rows({"base_xp": 1000,
                                        "alcohol_percent": 27.5,
                                        "nonalcohol_percent": 5.0})
        self.assertEqual(rows, [{"type": 55, "xp": 275},
                                {"type": 59, "xp": 50}])

    def test_default_kind_map_matches_client_enum(self):
        """默认配置必须落在客户端 4.0.25034 认识的 kodcfpihaig 值上。

        2026-11-10 IDA 反汇编 RUIPlayerProgressStackItemExpBonus.OnInvalidate
        （RVA 0x8c97b0）→ jblbpkhihgh.mjabjooddal/plihhdiikom（0x12a06b0 /
        0x12a0a80）：1/2/3=UL/L/ML 渔具、4=高级、55=酒兴、56=奖金体验（默认）、
        57=欢乐时光、58=双倍经验、59=经验加倍。旧配置的 6/7/9 不在任何分支里，
        客户端统一显示「奖金体验」，于是结算面板出现两张同文案的卡。
        """
        bonus = drinkxp.rules()["result_bonus"]
        self.assertEqual(drinkxp.KIND_ALCOHOL, 55)
        self.assertEqual(drinkxp.KIND_NONALCOHOL, 59)
        self.assertEqual(drinkxp.KIND_HAPPY_HOUR, 57)
        self.assertEqual(drinkxp.KIND_XP_BONUS, 56)
        self.assertEqual(bonus["alcohol_type"], 55)
        self.assertEqual(bonus["nonalcohol_type"], 59)
        self.assertEqual(bonus["exp_type"], 57)
        self.assertEqual(bonus["alcohol_reward_type"], 55)
        self.assertEqual(bonus["nonalcohol_reward_type"], 59)

    def test_result_bonus_items_use_client_kind_enum(self):
        """310 奖励卡按酒兴 55 / 渔具竿型 / 高级 4 / 欢乐时光 57 分摊。"""
        config = copy.deepcopy(drinkxp.rules())
        bonus = config["result_bonus"]
        bonus.pop("result_bonus_probe", None)
        bonus["enabled"] = True
        bonus["result_bonus_items"] = True
        detail = {"total_xp": 130, "base_xp": 82,
                  "breakdown": {"drink_multiplier": 1.055,
                                "equipment_multiplier": 1.5,
                                "premium_multiplier": 1.0,
                                "happy_hour_multiplier": 1.0},
                  "alcohol_percent": 5.5, "nonalcohol_percent": 0.0,
                  "rod_id": "spin_10001_S60ML"}
        with patch.object(drinkxp, "rules", return_value=config):
            rows = drinkxp.result_bonus_items(detail)
        self.assertEqual([row["kind"] for row in rows], [55, 3])
        self.assertEqual(sum(row["xp"] for row in rows), 48)
        self.assertEqual(rows[0]["xp"], 5)
        self.assertEqual(rows[1]["xp"], 43)

    def test_result_bonus_items_nonalcohol_and_happy_hour(self):
        """无酒精卡走 59，欢乐时光走 57，高级 4；合计等于总经验减核心经验。"""
        config = copy.deepcopy(drinkxp.rules())
        bonus = config["result_bonus"]
        bonus.pop("result_bonus_probe", None)
        bonus["enabled"] = True
        bonus["result_bonus_items"] = True
        detail = {"total_xp": 440, "base_xp": 100,
                  "breakdown": {"drink_multiplier": 1.1,
                                "equipment_multiplier": 1.0,
                                "premium_multiplier": 2.0,
                                "happy_hour_multiplier": 2.0},
                  "alcohol_percent": 0.0, "nonalcohol_percent": 10.0}
        with patch.object(drinkxp, "rules", return_value=config):
            rows = drinkxp.result_bonus_items(detail)
        self.assertEqual([row["kind"] for row in rows], [59, 4, 57])
        self.assertEqual(sum(row["xp"] for row in rows), 340)

    def test_other_rod_bonus_goes_to_xp_bonus_card(self):
        """判不出轻量档的竿（H/M 调）加成放进「奖金体验」卡（用户 2026-11-10 口径）。"""
        config = copy.deepcopy(drinkxp.rules())
        bonus = config["result_bonus"]
        bonus.pop("result_bonus_probe", None)
        bonus["enabled"] = True
        bonus["result_bonus_items"] = True
        detail = {"total_xp": 600, "base_xp": 100,
                  "breakdown": {"drink_multiplier": 1.0,
                                "equipment_multiplier": 1.5,
                                "premium_multiplier": 2.0,
                                "happy_hour_multiplier": 2.0},
                  "alcohol_percent": 0.0, "nonalcohol_percent": 0.0,
                  "rod_id": "picker_10093_PF88H"}
        with patch.object(drinkxp, "rules", return_value=config):
            rows = drinkxp.result_bonus_items(detail)
        self.assertEqual([row["kind"] for row in rows], [56, 4, 57])
        self.assertEqual(sum(row["xp"] for row in rows), 600 - 100)
        self.assertEqual(rows[0]["xp"], 100)

    def test_rod_grade_kind_covers_every_rod_type(self):
        """所有竿型统一兜底：型号调性 → 重型排除 → 倍率档位。"""
        self.assertEqual(drinkxp._rod_grade_kind("spin_10001_S60ML"), 3)
        self.assertEqual(drinkxp._rod_grade_kind("cast_10159_F66L_be"), 2)
        self.assertEqual(drinkxp._rod_grade_kind("spin_10071_UL"), 1)
        self.assertEqual(drinkxp._rod_grade_kind("bolo_10023_700ML"), 3)
        # 底杆/海杆不给渔具档位，经验加成走奖金体验
        self.assertIsNone(drinkxp._rod_grade_kind("picker_10053_240L", 1.25))
        self.assertIsNone(drinkxp._rod_grade_kind("pilkr_10208_f88", 1.5))
        # M68ULL 是 UL 竿，不能被 ULL 挡掉
        self.assertEqual(drinkxp._rod_grade_kind("cast_10161_M68ULL", 2.0), 1)
        # 重型/中型调性不借用渔具卡
        self.assertIsNone(drinkxp._rod_grade_kind("picker_10093_PF88H", 1.5))
        self.assertIsNone(drinkxp._rod_grade_kind("picker_10096_270M", 1.5))
        self.assertIsNone(drinkxp._rod_grade_kind("picker_10052_P300-MH", 1.25))
        self.assertIsNone(drinkxp._rod_grade_kind(None))
        # 手竿型号没有调性，按加成档位兜底
        self.assertEqual(drinkxp._rod_grade_kind("tele_10175_5", 2.0), 1)
        self.assertEqual(drinkxp._rod_grade_kind("tele_10038_t500", 1.25), 3)
        self.assertEqual(drinkxp._rod_grade_kind("spin_10172", 1.5), 2)
        self.assertIsNone(drinkxp._rod_grade_kind("picker_10057_PCK88", 1.25))

    def test_experience_rejects_multiplier_above_actual_rule_cap(self):
        with self.assertRaises(ValueError):
            experience.calculate("c.carp", 1000, drink_multiplier=1000)


    def test_result_bonus_experience_uses_nonnegative_int64(self):
        for xp in (2 ** 31, 2 ** 63 - 1):
            packet = catchprogress.encode_result_bonus_items([{"kind": 6, "xp": xp}])
            self.assertEqual(struct.unpack_from("<q", packet, 31)[0], xp)
        for xp in (-1, 2 ** 63):
            with self.assertRaises(ValueError):
                catchprogress.encode_result_bonus_items([{"kind": 6, "xp": xp}])


    def test_small_award_cards_cannot_overdraw_rounding_remainder(self):
        detail = {"total_xp": 3,
                  "breakdown": {"drink_multiplier": 3,
                                "equipment_multiplier": 2,
                                "premium_multiplier": 2,
                                "happy_hour_multiplier": 2},
                  "alcohol_percent": 100, "nonalcohol_percent": 100,
                  "rod_id": "tele_10175_5"}
        before = copy.deepcopy(detail)
        rows = drinkxp.result_bonus_items(detail)
        self.assertEqual(sum(row["xp"] for row in rows), 3)
        self.assertTrue(all(row["xp"] > 0 for row in rows))
        self.assertEqual(detail, before)


    def test_result_bonus_keeps_exact_int64_total(self):
        total = 2**63 - 1
        detail = {"total_xp": total,
                  "breakdown": {"equipment_multiplier": 1.25},
                  "rod_id": "picker_10057_PCK88"}
        rows = drinkxp.result_bonus_items(detail)
        expected = total - round(Fraction(total) / Fraction("1.25"))
        self.assertEqual(sum(row["xp"] for row in rows), expected)
        self.assertEqual(rows[0]["kind"], drinkxp.KIND_XP_BONUS)
        packet = catchprogress.encode_result_bonus_items(rows)
        self.assertEqual(struct.unpack_from("<q", packet, 31)[0], expected)


    def test_reward_cards_can_be_disabled(self):
        """关掉 reward_cards 时结算面板不出现「奖励」行（回滚开关）。"""
        config = copy.deepcopy(drinkxp.rules())
        bonus = config["result_bonus"]
        bonus["enabled"] = True
        bonus["reward_cards"] = False
        with patch.object(drinkxp, "rules", return_value=config):
            rows = drinkxp.reward_rows({"base_xp": 1000,
                                        "alcohol_percent": 27.5})
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
