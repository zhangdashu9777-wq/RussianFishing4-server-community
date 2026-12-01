"""自定义商店装备/线材：离线回归（不需要游戏）。

覆盖 2026-11-15 用户要求的 10 件商品：
* 4 根钓竿（Poseidon Ultra 850kg、Legacy Ti 300kg、Ultima S-M/CST-M 300kg）；
* 5 轴编织线（0.42mm ×4 + 0.6mm ×1，长度都是 5000 米，颜色沿用 MC 杂色）；
* 1 个 900kg 转环辅料（一份 5 个）。

断言链路：
* ``data/custom_parts.json`` 定义下标连续、类别与模板一致；
* 数据块 1（真实 ``data/datablocks/block1.bin``）里 10 条定义可解码，
  强度/长度/直径/颜色参数正确；
* 数据块 2 商品目录、数据块 3 价目表都带上这 10 条；
* 22/1 在普通渔具店下发行、价格 = 配置银币 × 100 分、库存 9999；
* 购买链路：``purchase_row`` 价格一致，线长度 5000 米，
  转环一份 5 个，元素强度写进 nlmnpekipjc。

用法：
    python -X utf8 tools/test_custom_shop_items.py
"""

from __future__ import annotations

import json
import os
import struct
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import build_price_block as bpb  # noqa: E402
from rf4server import customparts, items, stores  # noqa: E402
from rf4server.dtomodel import Layouts, decode_body  # noqa: E402

DATA = os.path.join(ROOT, "data")
DATA_DIR = os.path.join(DATA, "datablocks")
BLOCK1 = os.path.join(DATA_DIR, "block1.bin")
BLOCK2_PLAIN = os.path.join(DATA_DIR, "block2_plain.bin")

# 用户 2026-11-15 要求的商品（systemId, 银币, 类别）
EXPECT = [
    ("boatr_10222_850", 10_000_000, 3),
    ("carp_10140_300", 300_000, 3),
    ("spin_10158_300", 300_000, 3),
    ("cast_10163_300", 300_000, 3),
    ("braid_custom_260", 5_000, 11),
    ("braid_custom_500", 10_000, 11),
    ("braid_custom_730", 15_000, 11),
    ("braid_custom_800", 30_000, 11),
    ("braid_custom_832", 33_000, 11),
    ("snap_n_swivel_custom_900", 14.95, 14),
    # 2026-11-16 追加：3 个鲤鱼钩 + 1 个三本钩（模型/缩略图复用模板）
    ("clas_20550_120", 5_000, 12),
    ("clas_20550_200", 10_000, 12),
    ("clas_20550_320", 20_000, 12),
    ("triple_21070_900", 50_000, 12),
    # 2026-11-16 追加：6 根商店钓竿（抽停/赛杆×2/手竿/飞德/柳叶亮片）
    ("jerk_10165_300", 320_000, 3),
    ("match_10177_100", 120_000, 3),
    ("match_10078_45", 60_000, 3),
    ("tele_10167_35", 45_000, 3),
    ("feeder_10091_55", 70_000, 3),
    ("pilkr_10212_150", 900_000, 3),
    # 2026-11-16 追加：6 根铅芯线（模板 Carp Leadcore Brown Camo 80LB）
    ("lc_custom_50", 2_000, 57),
    ("lc_custom_80", 5_000, 57),
    ("lc_custom_120", 12_000, 57),
    ("lc_custom_180", 30_000, 57),
    ("lc_custom_260", 60_000, 57),
    ("lc_custom_300", 100_000, 57),
    # 2026-11-17 追加：6 米抄网 + 6/12 米钩竿（类别 35，克隆 3 米 prefab 拉长）
    ("ef_land_net_6m", 55, 35),
    ("sf_gaff_6m", 55, 35),
    ("sf_gaff_12m", 110, 35),
    # 2026-11-18 追加：2 条 1200m 编织线（模型复用 braid_40907 205kg/1200m）
    ("braid_custom_943", 12_000, 11),
    ("braid_custom_102", 1_500, 11),
    # 2026-11-18 追加：1 条 5000m / 1032kg 编织线
    ("braid_custom_1032", 41_000, 11),
    ("mono_custom_92", 923, 11),
    ("mono_custom_124", 1_100, 11),
    ("mono_custom_160", 1_436, 11),
    ("mono_custom_230", 1_900, 11),
    ("mono_custom_280", 2_400, 11),
    ("mono_custom_340", 3_200, 11),
    ("fluoro_custom_73", 320, 11),
    ("fluoro_custom_112", 410, 11),
    ("snap_n_swivel_custom_1000", 14.95, 14),
]

# 线材：(长度, 直径, 强度)
LINES = {
    "braid_custom_260": (5000, 0.42, 260.0),
    "braid_custom_500": (5000, 0.42, 500.0),
    "braid_custom_730": (5000, 0.42, 730.0),
    "braid_custom_800": (5000, 0.42, 800.0),
    "braid_custom_832": (5000, 0.6, 832.0),
    "braid_custom_943": (1200, 0.62, 943.0),
    "braid_custom_102": (1200, 0.67, 102.0),
    "braid_custom_1032": (5000, 0.8, 1032.0),
}


class CustomShopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lay = Layouts()
        stores._refresh()

    # ------------------------------------------------------------ 定义
    def test_definition_rows(self) -> None:
        defs = customparts.defs()
        indices = sorted(row[0] for row in defs.values())
        self.assertEqual(indices, list(range(indices[0], indices[0] + len(indices))))
        for sid, _silver, cls in EXPECT:
            row = defs[sid]
            self.assertEqual(row[1], cls, sid)
        # 定义下标从官方表末尾连续分配（16434 起）
        self.assertEqual(defs["boatr_10222_850"][0], 16448)
        self.assertEqual(defs["snap_n_swivel_custom_900"][0], 16457)

    def test_block1_has_items(self) -> None:
        """真实块 1：全部自定义定义都能解出来，参数与配置一致。"""
        plain = bpb.unpack_stream(open(BLOCK1, "rb").read())
        nlen = plain[1]
        count = struct.unpack_from("<H", plain, 2 + nlen)[0]
        # 官方 16434 + customparts.defs() 自定义件 + 竿×杆胚变体定义
        self.assertEqual(count, 16434 + len(customparts.defs())
                         + len(customparts.variant_defs()))
        off = 2 + nlen + 2
        found: dict[str, tuple[int, dict]] = {}
        for _ in range(count):
            tid = struct.unpack_from("<I", plain, off + 1)[0]
            fields, end = decode_body(self.lay, tid, plain, off + 5)
            sid = fields.get("nhjofmmmngl")
            if sid in dict((s, 1) for s, _v, _c in EXPECT):
                found[sid] = (tid, fields)
            off = end
        self.assertEqual(sorted(found), sorted(s for s, _v, _c in EXPECT))
        # 4 根钓竿：顶层强度 850/300（竿坯子对象 DTO 12045 没有强度字段）
        for sid, kg in (("boatr_10222_850", 850.0),
                        ("carp_10140_300", 300.0),
                        ("spin_10158_300", 300.0),
                        ("cast_10163_300", 300.0)):
            tid, fields = found[sid]
            self.assertEqual(tid, 12046)
            self.assertAlmostEqual(fields["kngaaefkpka"], kg)
            # 适配重/长度/质量沿用模板
            self.assertEqual(fields["fopbhlmkcpe"],
                             16 if sid.startswith("boatr") else
                             (11 if sid.startswith("carp") else
                              (1 if sid.startswith("spin") else 2)))
        # 5 轴编织线：强度/长度/直径；颜色参数继承 450LB MC（杂色）
        template = None
        for sid, (meters, diameter, kg) in LINES.items():
            tid, fields = found[sid]
            self.assertEqual(tid, 12024)
            self.assertAlmostEqual(fields["kngaaefkpka"], kg)
            self.assertEqual(fields["ljnnpokapig"], meters)
            self.assertAlmostEqual(fields["ciichedlnjh"], diameter, places=5)
            self.assertAlmostEqual(fields["lgjeahdobch"], diameter, places=5)
            if template is None:
                template = fields
            for name in ("dnnmfodkgac", "gnplnpfnkkj", "aomkdnjcgji"):
                self.assertEqual(fields[name], template[name], name)
        # 杂色：MC 型号 dnnmfodkgac=18、颜色值 0
        self.assertEqual(template["dnnmfodkgac"], 18)
        self.assertEqual(template["gnplnpfnkkj"], 0)
        # 转环：强度 900、每份 5 个
        tid, fields = found["snap_n_swivel_custom_900"]
        self.assertEqual(tid, 12054)
        self.assertAlmostEqual(fields["kngaaefkpka"], 900.0)
        self.assertEqual(fields["ljnnpokapig"], 5)
        # 铅芯线：DTO 12022，强度 50…300 kg，系列与其它字段继承 80LB 模板
        lc_tpl = None
        for sid, kg in (("lc_custom_50", 50.0), ("lc_custom_80", 80.0),
                        ("lc_custom_120", 120.0), ("lc_custom_180", 180.0),
                        ("lc_custom_260", 260.0), ("lc_custom_300", 300.0)):
            tid, fields = found[sid]
            self.assertEqual(tid, 12022, sid)
            self.assertAlmostEqual(fields["kngaaefkpka"], kg, places=3, msg=sid)
            self.assertEqual(fields["hbeoppcmhgg"], "sm_leadcore_browncamo", sid)
            if lc_tpl is None:
                lc_tpl = fields
            self.assertEqual(fields["dnnmfodkgac"], lc_tpl["dnnmfodkgac"], sid)
            self.assertEqual(fields["mgkfaekpnoj"], 57, sid)
        # 6 米抄网 / 6、12 米钩竿（类别 35）：DTO 12057；资源名/系列留空
        # （客户端回落 systemId，prefab 由 clone_land_net_6m.py 克隆拉长）
        for sid, brand in (("ef_land_net_6m", "express_fishing"),
                           ("sf_gaff_6m", None),
                           ("sf_gaff_12m", None)):
            tid, fields = found[sid]
            self.assertEqual(tid, 12057, sid)
            self.assertEqual(fields["mgkfaekpnoj"], 35, sid)
            self.assertEqual(fields["lleaklpfafc"], brand, sid)
            self.assertIsNone(fields.get("icjbboidfga"), sid)
            self.assertIsNone(fields.get("hbeoppcmhgg"), sid)

    # ------------------------------------------------------------ 数据块 2/3
    def test_catalog_block(self) -> None:
        # 读构建产物（block2_plain.bin 是官服基线，不含每次构建追加的条目）
        plain = bpb.unpack_stream(
            open(os.path.join(DATA_DIR, "block2.bin"), "rb").read())
        head = b"\x01\xf4\x01\x00\x00"
        scan: dict[str, bytes] = {}
        i = 0
        while True:
            j = plain.find(head, i)
            if j < 0:
                break
            ln = plain[j + 5]
            sid = plain[j + 6:j + 6 + ln].decode("utf-8", "replace")
            scan[sid] = plain[j + 6 + ln:j + 6 + ln + 13]
            i = j + 6 + ln
        for sid, _silver, _cls in EXPECT:
            self.assertIn(sid, scan)
            tail = scan[sid]
            self.assertEqual(tail[0], 0, "%s 应为在售" % sid)   # flag
            self.assertEqual(tail[1], 0, "%s 应为普通渠道" % sid)  # b
            # 金币价 0（用户只要求银币购买）
            self.assertEqual(struct.unpack("<i", tail[3:7])[0], 0)
        # 官服原有条目仍在（目录不能只剩自定义件）
        self.assertIn("braid_40907", scan)

    def test_price_block(self) -> None:
        name, rows = bpb.parse_table(
            bpb.unpack_stream(open(os.path.join(DATA_DIR, "block3.bin"), "rb").read()))
        self.assertEqual(name, "140")
        by = {r[0]: r for r in rows}
        # 5026 original rows and 142 distinct additional liquor/gift rows.
        self.assertEqual(len(rows), 5026 + 142 + len(EXPECT))
        self.assertEqual(len(by), len(rows))
        self.assertEqual(by["goldimp_bot_g"][1:3], [88800, 0])
        self.assertEqual(by["goldimp_12pack_g"][1:3], [108400, 0])
        for sid in [r[0] for r in EXPECT] + ["goldimp_bot_g", "goldimp_12pack_g"]:
            self.assertEqual(sum(row[0] == sid for row in rows), 1, sid)
        for sid, _silver, _cls in EXPECT:
            self.assertIn(sid, by)
            self.assertEqual(by[sid][1], 0)  # 银币价由 22/1 下发
            self.assertEqual(by[sid][2], 0)  # 金币价 0

    # ------------------------------------------------------------ 22/1
    def test_store_payload(self) -> None:
        payload = stores.store_payload("fishing_store_01")
        self.assertEqual(payload[:5], b"\x03\x03\x31\x34\x30")
        count = struct.unpack_from("<H", payload, 5)[0]
        off = 7
        rows = {}
        for _ in range(count):
            self.assertEqual(payload[off], 0x01)
            self.assertEqual(struct.unpack_from("<I", payload, off + 1)[0], 501)
            ln = payload[off + 5]
            sid = payload[off + 6:off + 6 + ln].decode()
            off += 6 + ln
            silver, gold, stock = struct.unpack_from("<qqi", payload, off)
            off += 20
            rows[sid] = (silver, gold, stock)
        for sid, silver, _cls in EXPECT:
            self.assertIn(sid, rows, sid)
            self.assertEqual(rows[sid][0], silver * 100, sid)
            self.assertEqual(rows[sid][1], 0, sid)
            self.assertEqual(rows[sid][2], 9999, sid)
        # 官方老商品仍在
        self.assertIn("boatr_10222_80_100", rows)

    def test_purchase_row_matches_payload(self) -> None:
        for sid, silver, _cls in EXPECT:
            row = stores.purchase_row("fishing_store_01", sid)
            self.assertIsNotNone(row, sid)
            self.assertEqual(int(row[1]), silver * 100, sid)
            self.assertEqual(int(row[2]), 0, sid)
        # 非渔具店（食品店）不卖自定义装备
        self.assertIsNone(stores.purchase_row("foodstore_volhov", EXPECT[0][0]))

    # ------------------------------------------------------------ 元素/购买语义
    def test_element_strength(self) -> None:
        guid = b"\x11" * 16
        for sid, kg, tid in (("boatr_10222_850", 850.0, 157),
                             ("carp_10140_300", 300.0, 157),
                             ("spin_10158_300", 300.0, 157),
                             ("cast_10163_300", 300.0, 157),
                             ("snap_n_swivel_custom_900", 900.0, 139),
                             # 钩子元素类型 131
                             ("clas_20550_120", 120.0, 131),
                             ("clas_20550_200", 200.0, 131),
                             ("clas_20550_320", 320.0, 131),
                             ("triple_21070_900", 900.0, 131),
                             # 铅芯线元素类型 167（类别 57）
                             ("lc_custom_50", 50.0, 167),
                             ("lc_custom_80", 80.0, 167),
                             ("lc_custom_120", 120.0, 167),
                             ("lc_custom_180", 180.0, 167),
                             ("lc_custom_260", 260.0, 167),
                             ("lc_custom_300", 300.0, 167)):
            element = items.build_element(sid, guid)
            self.assertIsNotNone(element, sid)
            element = items.apply_strength(element)
            self.assertEqual(struct.unpack_from("<I", element, 1)[0], tid, sid)
            fields, _end = decode_body(self.lay, tid, element, 5)
            self.assertAlmostEqual(fields["nlmnpekipjc"], kg, places=3, msg=sid)

    def test_net_element(self) -> None:
        """6 米抄网 / 6、12 米钩竿：元素 164（类别 35），不可堆叠、每件一个。"""
        from rf4server.handlers import purchase_semantics
        guid = b"\x33" * 16
        for sid in ("ef_land_net_6m", "sf_gaff_6m", "sf_gaff_12m"):
            element = items.build_element(sid, guid)
            self.assertIsNotNone(element, sid)
            tid = struct.unpack_from("<I", element, 1)[0]
            self.assertEqual(tid, 164, sid)
            self.assertEqual(items.element_system_id(element), sid)
            stackable, amount = purchase_semantics(sid)
            self.assertFalse(stackable, sid)
            self.assertIsNone(amount, sid)

    def test_line_element(self) -> None:
        guid = b"\x22" * 16
        for sid, (meters, diameter, kg) in LINES.items():
            element = items.build_element(sid, guid)
            self.assertIsNotNone(element, sid)
            element = items.apply_strength(element)
            tid = struct.unpack_from("<I", element, 1)[0]
            self.assertEqual(tid, 140, sid)
            fields, _end = decode_body(self.lay, tid, element, 5)
            self.assertEqual(fields["ljnnpokapig"], meters, sid)
            self.assertAlmostEqual(fields["lgjeahdobch"], diameter, places=5)
            self.assertAlmostEqual(fields["nlmnpekipjc"], kg, places=3)
            # 购买语义：线不可堆叠，初始长度 = 出厂 5000 米
            from rf4server.handlers import purchase_semantics
            stackable, amount = purchase_semantics(sid)
            self.assertFalse(stackable)
            self.assertEqual(amount, meters)

    def test_swivel_delivery(self) -> None:
        self.assertEqual(items.pack_qty("snap_n_swivel_custom_900"), 5)
        deliver_id, qty = items.delivery_for("snap_n_swivel_custom_900")
        self.assertEqual(deliver_id, "snap_n_swivel_custom_900")
        self.assertEqual(qty, 5)
        self.assertTrue(items.stackable("snap_n_swivel_custom_900"))

    def test_rod_rig_default(self) -> None:
        """自定义钓竿按 systemId 前缀拿到正确出厂钓组。"""
        from rf4server.handlers import purchase_semantics
        for sid, rig_id in (("boatr_10222_850", 55), ("carp_10140_300", 24),
                            ("spin_10158_300", 5), ("cast_10163_300", 6)):
            state = items.rig_default_for(sid, items.item_definition(sid)[0])
            self.assertIsNotNone(state, sid)
            self.assertEqual(state["type"], rig_id, sid)
            stackable, amount = purchase_semantics(sid)
            self.assertFalse(stackable, sid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
