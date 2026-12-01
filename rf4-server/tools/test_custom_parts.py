"""自定义工作坊部件：离线回归（不需要游戏）。

覆盖：
* ``data/custom_parts.json`` 的定义下标、价格、金币、强度、电机额定；
* 数据块 1 的编码/解码往返（用假定义表复刻探针输出的值格式）；
* 自定义条目追加后的参数字段；
* 工作坊 21/2 候选里出现自定义件（block1.bin 就绪时）。

用法：
    python -X utf8 tools/test_custom_parts.py
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import customparts, items  # noqa: E402
from rf4server.dtomodel import Layouts, decode_body  # noqa: E402

DATA = os.path.join(ROOT, "data")
BASE_FIELDS = [
    "chfafilgifj", "iofbjlaadfg", "kmgbnidogek", "lleaklpfafc",
    "dlmaaeecbci", "hgaijieklek", "obifdihmcfn", "dmcgapifbdm",
    "icjbboidfga", "mgkfaekpnoj", "nhjofmmmngl", "hbeoppcmhgg",
]


def blank_fields(lay: Layouts, tid: int) -> dict:
    out = {}
    for f in lay.get(tid)["fields"]:
        kind = f["kind"]
        if kind == "val":
            out[f["name"]] = 0.0 if f.get("ctype") == "System.Single" else 0
        elif kind == "guidraw":
            out[f["name"]] = None
        else:
            out[f["name"]] = None
    return out


def make_rec(lay: Layouts, index: int, sid: str, part_class: int,
             tid: int, kind_id: int = 16896) -> dict:
    fields = blank_fields(lay, tid)
    fields["iofbjlaadfg"] = index
    fields["nhjofmmmngl"] = sid
    fields["kmgbnidogek"] = 0
    fields["lleaklpfafc"] = "test"
    fields["dlmaaeecbci"] = 1
    fields["hgaijieklek"] = kind_id
    fields["obifdihmcfn"] = 100
    fields["icjbboidfga"] = None
    fields["mgkfaekpnoj"] = part_class
    fields["hbeoppcmhgg"] = None
    fields["chfafilgifj"] = None
    return {"i": index, "sys": sid, "cls": "jjpjbijlcgl", "type": tid,
            "fields": fields}


class CustomPartsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lay = Layouts()

    def test_definition_indices(self) -> None:
        defs = customparts.defs()
        base = customparts.base_def_index()
        self.assertGreaterEqual(base, 16000)
        indices = sorted(row[0] for row in defs.values())
        self.assertEqual(indices, list(range(base, base + len(indices))))
        for part in customparts.parts():
            row = defs[part["system_id"]]
            self.assertEqual(row[1], part["class"])

    def test_prices(self) -> None:
        # 2026-11-18 旧件按新价目表重定价：线杯 1800m = 25,000 银
        self.assertEqual(customparts.price_cents("custom_spool_05_1800"),
                         25000 * 100)
        self.assertEqual(customparts.price_gold("custom_spool_05_1800"), 250)
        self.assertIsNone(customparts.price_gold("custom_drag_500"))
        # 507 材料价 = 整件价 - 工时；共计正好等于配置价
        self.assertEqual(items.part_price_cents("custom_drag_60", 9),
                         13200 * 100 - items.PART_WORK_CENTS)
        self.assertEqual(items.part_gold("custom_drag_60", 13200 * 100), 132)
        self.assertEqual(items.part_gold("custom_drag_500", 108300 * 100), 0)
        # 通用杆胚（2026-11-18）：按用户价目表定价
        self.assertEqual(items.part_price_cents("custom_blank_9500", 36),
                         440000 * 100 - items.PART_WORK_CENTS)
        self.assertEqual(items.part_price_cents("custom_drag_n025", 9),
                         300 * 100 - items.PART_WORK_CENTS)
        # 非自定义件仍按 100 银 = 1 金折算
        self.assertEqual(items.part_gold("drag_5687", 754 * 100), 8)

    def test_params(self) -> None:
        self.assertEqual(items.strength_of("custom_gear_830"), 830.0)
        self.assertEqual(items.strength_of("custom_engine_710"), 730.0)
        # 通用杆胚：定义里没有强度字段，承重只从配置 params.strength_kg 读，
        # 下发时由 apply_part_overrides 写进竿根元素 nlmnpekipjc。
        self.assertEqual(items.strength_of("custom_blank_030"), 3.0)
        self.assertEqual(items.strength_of("custom_blank_9500"), 950.0)
        spec = items.engine_spec("custom_engine_710")
        self.assertEqual(spec["speed"], 200.0)
        self.assertEqual(spec["power"], 730.0)
        # 自定义摩擦片的制动力写在合成 ext 的第 0 格
        self.assertAlmostEqual(
            items.def_float(customparts.def_index("custom_drag_200"), 0),
            200.0)
        # 齿轮齿比只写 +0x60（低 32 位）；+0x64 官方恒 0，保持模板值
        ext = customparts.ext_hex("custom_gear_180b")
        lo = struct.unpack("<f", int(ext[0], 16).to_bytes(8, "little")[:4])[0]
        hi = struct.unpack("<f", int(ext[0], 16).to_bytes(8, "little")[4:])[0]
        self.assertAlmostEqual(lo, 4.41, places=4)
        self.assertEqual(hi, 0.0)

    def test_alternatives_include_custom(self) -> None:
        original = customparts.block_ready
        customparts.block_ready = lambda: True
        try:
            for part_class, expect in ((8, "custom_spool_05_1800"),
                                       (9, "custom_drag_60"),
                                       (52, "custom_gear_830"),
                                       (81, "custom_engine_710"),
                                       (36, "custom_blank_9500")):
                alts = items.part_alternatives("spin_6008", part_class, None)
                self.assertIn(expect, alts)
        finally:
            customparts.block_ready = original

    def test_block_roundtrip(self) -> None:
        """假定义表：4 条官方 + 自定义件，验证块编码/自检通过。"""
        templates = {
            "spool_200058": (8, 12043),
            # 电轮专用线轴（线杯接口类型 gkfbafmbpam=18）的模板，
            # 缺了它该件会被构建器跳过
            "spool_200053": (8, 12043),
            "drag_5687": (9, 12033),
            "gear_5583": (52, 12037),
            "rengine_1": (81, 120330),
            # 商店装备：钓竿 / 编织线 / 转环辅料（2026-11-15 新增）
            "boatr_10222_80_100": (3, 12046),
            "carp_10140_13_4_50": (3, 12046),
            "spin_10158_M100HH": (3, 12046),
            "cast_10163_M100HH": (3, 12046),
            "braid_40907": (11, 12024),
            "mono_40874": (11, 12024),
            "fluoro_40320": (11, 12024),
            "snap_n_swivel_40057": (14, 12054),
            # 商店钩子：鲤鱼钩 / 三本钩（2026-11-16 新增）
            "clas_20550": (12, 12020),
            "triple_21070": (12, 12020),
            # 2026-11-16 追加的 6 根商店钓竿（只改强度，模型复用模板）
            "jerk_10165_F72HHH": (3, 12046),
            "match_10177_440": (3, 12046),
            "match_10078_450LC": (3, 12046),
            "tele_10167_800": (3, 12046),
            "feeder_10091_FM130XXH": (3, 12046),
            "pilkr_10212_90340": (3, 12046),
            # 2026-11-16 追加的 6 根商店铅芯线（只改强度，模型复用 80LB）
            "lc_40282": (57, 12022),
            # 2026-11-17 追加的 6 米抄网 / 6 米钩竿（类别 35，克隆 3 米 prefab）
            "ef_land_net_3m": (35, 12057),
            "sf_gaff": (35, 12057),
            # 2026-11-18 通用杆胚（类别 36，定义 DTO 12045 没有强度字段）
            "rodblank_ef_corona_s60L": (36, 12045),
        }
        recs = []
        for i in range(4):
            recs.append(make_rec(self.lay, i, "filler_%d" % i, 8,
                                 12021))
        for sid, (part_class, tid) in templates.items():
            recs.append(make_rec(self.lay, len(recs), sid, part_class, tid))
        dump = {"count": len(recs), "classes": {}, "items": recs}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "defs.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(dump, fh)
            cmd = [sys.executable, "-X", "utf8",
                   os.path.join(ROOT, "tools", "build_custom_parts_block.py"),
                   "--dry-run", "--min-items", "0", "--defs", path,
                   "--name", "999", "--no-variants"]
            res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("自检通过", res.stdout)
            plain = open(os.path.join(ROOT, "tmp", "block1_plain.bin"),
                         "rb").read()
        # 头：0x03 '999' + u16 条数
        self.assertEqual(plain[0], 0x03)
        nlen = plain[1]
        self.assertEqual(plain[2:2 + nlen].decode(), "999")
        count = struct.unpack_from("<H", plain, 2 + nlen)[0]
        self.assertEqual(count, len(recs) + len(customparts.parts()))
        # 解最后一条自定义：电机
        off = 2 + nlen + 2
        blobs = []
        for _ in range(count):
            tid = struct.unpack_from("<I", plain, off + 1)[0]
            fields, end = decode_body(self.lay, tid, plain, off + 5)
            blobs.append((tid, fields))
            off = end
        self.assertEqual(off, len(plain))
        by_sid = {f.get("nhjofmmmngl"): (t, f) for t, f in blobs}
        tid, fields = by_sid["custom_engine_710"]
        self.assertEqual(tid, 120330)
        self.assertAlmostEqual(fields["fgkfkgimfgo"], 200.0)
        self.assertAlmostEqual(fields["afmboidbbaj"], 730.0)
        self.assertEqual(fields["icjbboidfga"],
                         "Custom Engine 710kg 200m/min")
        # 摩擦片
        tid, fields = next((t, f) for t, f in blobs
                           if f.get("nhjofmmmngl") == "custom_drag_500")
        self.assertEqual(tid, 12033)
        self.assertAlmostEqual(fields["omghfmdfjpc"], 500.0)
        # 齿轮齿比
        tid, fields = next((t, f) for t, f in blobs
                           if f.get("nhjofmmmngl") == "custom_gear_430a")
        self.assertEqual(tid, 12037)
        self.assertAlmostEqual(fields["dpgbopbanal"], 5.8, places=4)
        self.assertEqual(fields["ihpehdcihnk"], 0.0)
        # 线杯储线量与线径代码：ciichedlnjh 是查表下标
        # （(线径mm−0.03)×100），官方上限 0.42mm=39，不能再写 50
        tid, fields = next((t, f) for t, f in blobs
                           if f.get("nhjofmmmngl") == "custom_spool_05_1800")
        self.assertEqual(tid, 12043)
        # 定义容量 2350：纺车轮显示时会乘 0.766（实测系数），
        # 2350 × 0.766 ≈ 1800，即玩家看到的储线量
        self.assertAlmostEqual(fields["djcepbpigpe"], 2350.0)
        self.assertEqual(fields["ciichedlnjh"], 39)
        # 电轮专用线轴的参数与纺车版一致（接口类型 gkfbafmbpam 继承模板，
        # 真实定义表里 spool_200053=18；假表用默认值，不在此断言）
        _tid, elf = next((t, f) for t, f in blobs
                         if f.get("nhjofmmmngl") == "custom_spool_05_1800_el")
        self.assertEqual(elf["ciichedlnjh"], 39)
        self.assertAlmostEqual(elf["djcepbpigpe"], 1800.0)
        # 钓竿：顶层强度（商店详情页「强度」）
        tid, fields = by_sid["boatr_10222_850"]
        self.assertEqual(tid, 12046)
        self.assertAlmostEqual(fields["kngaaefkpka"], 850.0)
        self.assertEqual(fields["nhjofmmmngl"], "boatr_10222_850")
        # +0x40 icjbboidfga 是客户端资源名：商店商品必须保持 null，
        # 客户端才会用 systemId 去找 prefab（写成显示名会导致模型/缩略图/
        # 手持全部空白，2026-11-15 实机）；系列标识保留模板值。
        self.assertIsNone(fields["icjbboidfga"])
        # 系列标识继承模板（假表模板的 hbeoppcmhgg 是 None）
        self.assertIsNone(fields["hbeoppcmhgg"])
        # 编织线：强度 / 长度（米）/ 显示直径 / 元素直径
        tid, fields = by_sid["braid_custom_832"]
        self.assertEqual(tid, 12024)
        self.assertAlmostEqual(fields["kngaaefkpka"], 832.0)
        self.assertEqual(fields["ljnnpokapig"], 5000)
        self.assertAlmostEqual(fields["ciichedlnjh"], 0.6, places=5)
        self.assertAlmostEqual(fields["lgjeahdobch"], 0.6, places=5)
        # 转环辅料：强度 + 每份 5 个
        tid, fields = by_sid["snap_n_swivel_custom_900"]
        self.assertEqual(tid, 12054)
        self.assertAlmostEqual(fields["kngaaefkpka"], 900.0)
        self.assertEqual(fields["ljnnpokapig"], 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
