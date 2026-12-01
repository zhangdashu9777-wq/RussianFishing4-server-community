"""把海钓能用的拟饵和鱼饵导出成 Excel 表格（海钓饵清单）。

数据来源（全部来自磁盘上的逆向/抓包产物，不启动客户端）：

* ``lures.csv`` / ``baits.csv`` —— ``tools/build_bait_lure_csv.py`` 从客户端物品
  定义表 ``jjpjbijlcgl`` 生成的拟饵全表（类别 17）/ 鱼饵全表（类别 27）。
* ``gj/loc/zh_CN.txt`` —— 客户端本地化表，给钩子的中文名。
* ``data/lure_hooks.json`` —— 拟饵出厂三本钩（定义 +0x88 默认组件数组）。
* ``data/datablocks/block2_plain.bin`` —— 客户端商品目录（在售核对）。

拟饵筛选口径（客户端商店「海具」页实际在售的拟饵）：
* 物品类别 17（拟饵）；
* 类型枚举（定义 +0x2c，``bapnijnooje`` 位标志）含 ``0x2000000`` 位。
  该位是客户端标记“海具/海钓专用拟饵”的标志：全表 3178 条拟饵只有 711 条带它，
  且系列描述含“海”的 522 条全部命中，无一条遗漏（见 ``--verify`` 的交叉校验）；
* **外加 ``softplastic`` 前缀里形式为「软饵」的系列**（30 个系列 255 条）。
  2026-11-13 用户实测商店「海具」页的「软饵」分组就是这个集合：按价格升序
  共 34 个系列（30 个 softplastic + 4 个 sf），与客户端商品目录
  （``data/datablocks/block2_plain.bin``）在售记录逐条吻合。
  同一个 softplastic 前缀下还有两种形式不在海具页，本表不收：
    - 家族 systemId 含 ``tube`` → 「管状软饵」（6 个系列 62 条）；
    - 家族 systemId 含 ``worm`` / ``stick`` → 「维基虫」
      （12 个系列 77 条；``syb_realworm`` Real Worm 是盘旋软饵，客户端标「软饵」）。

海钓拟饵补充（2026-11-13 用户点名）：
* Handmade 自制「泡沫橡胶鱼」系列（``hm`` 前缀、家族 ``por_lure``）共 15 条
  = 5 色 × hq/mq/lq 三档。它是经典汲钩钓饵，类型枚举 ``0x5240`` 不带
  ``0x2000000`` 位，所以不在上面的海具筛选里；形式取客户端背包分类
  ``kStorageSlotNameLuresPlug``（手工鱼形饵 / Wobblers）。
  客户端商品目录只上架 5 条 hq（目录金币价 5），mq/lq 没有条目。

海钓鱼饵筛选口径（2026-11-13 用户点名，共 36 条）：
* 物品类别 27（鱼饵）、systemId 前缀 ``fb``（fish bait）的海钓饵；
* 来源是 ``baits.csv``；这些饵在商店里没有有效报价（``price_kind=none``），
  通常是死鱼/鱼片由鱼获加工，或海沙蠋/贻贝/沙蚕等海饵；
* 「形式」按客户端背包鱼饵子分类（``kStorageSlotNameBaits*``）分三种：
  死鱼（``fb_d_*``）、鱼片（``fb_bf_/fb_gf_/fb_lf_/fb_sf_*``）、
  海饵（``fb_lugworm`` / ``fb_mussel`` / ``fb_nereis`` / ``fb_scallop`` /
  ``fb_shrimp`` / ``fb_squid``）。

“形式”一列取自客户端背包子分类（``kStorageSlotNameLures*`` /
``kStorageSlotNameBaits*``）的官方中文名。``sf`` 前缀
（Kraken Salty fish / Sorvik Fisk V1）在商店页显示的形式是「软饵」，
2026-11-13 用户截图核对，不再按前缀猜测为「巨大软饵」。

输出（写到 data/F_DATA/，和“商店数据.xlsx”同目录）：
    海钓饵.xlsx   说明 / 海钓饵总表 / 按形式汇总 / 按系列汇总
    海钓饵.csv    UTF-8 with BOM，Excel 可直接打开

用法：
    python tools/export_marine_lures_excel.py
    python tools/export_marine_lures_excel.py --verify
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
from collections import Counter, defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GAME_ROOT = os.path.dirname(ROOT)
DATA = os.path.join(ROOT, "data")
OUT_DIR = os.path.join(DATA, "F_DATA")
LURES_CSV = os.path.join(ROOT, "lures.csv")
BAITS_CSV = os.path.join(ROOT, "baits.csv")
LOC_ZH = os.path.join(GAME_ROOT, "gj", "loc", "zh_CN.txt")
HOOKS_JSON = os.path.join(DATA, "lure_hooks.json")
CATALOG_PLAIN = os.path.join(DATA, "datablocks", "block2_plain.bin")

XLSX_OUT = os.path.join(OUT_DIR, "海钓饵.xlsx")
CSV_OUT = os.path.join(OUT_DIR, "海钓饵.csv")

# “海具”标志位：定义 +0x2c 的 bapnijnooje 位标志里只有海钓专用拟饵带这一位
MARINE_FLAG = 0x2000000

# 海钓鱼饵（类别 27，前缀 fb）：2026-11-13 用户点名要加入清单的 36 条。
# 死鱼/鱼片由鱼获加工，海饵是海图特有饵料；商店没有报价（price_kind=none）。
MARINE_BAIT_IDS = (
    "fb_bf_makrel", "fb_bf_saida", "fb_bf_seld",
    "fb_d_makrel", "fb_d_makrel_2", "fb_d_makrel_3", "fb_d_makrel_4",
    "fb_d_makrel_5", "fb_d_makrel_6",
    "fb_d_saida", "fb_d_saida_2", "fb_d_saida_3", "fb_d_saida_4",
    "fb_d_saida_5", "fb_d_saida_6",
    "fb_d_seld", "fb_d_seld_2", "fb_d_seld_3", "fb_d_seld_4",
    "fb_d_seld_5", "fb_d_seld_6",
    "fb_gf_makrel", "fb_gf_saida", "fb_gf_seld",
    "fb_lf_makrel", "fb_lf_saida", "fb_lf_seld",
    "fb_lugworm", "fb_mussel", "fb_nereis", "fb_scallop",
    "fb_sf_makrel", "fb_sf_saida", "fb_sf_seld",
    "fb_shrimp", "fb_squid",
)

# 海钓拟饵补充（2026-11-13 用户点名）：Handmade 自制「泡沫橡胶鱼」系列
# （family por_lure，15 条 = 5 色 × hq/mq/lq 三档）。它是经典的汲钩钓饵，
# 类型枚举 0x5240 不带 0x2000000 海具位，所以不在上面的海具筛选里。
# 形式取客户端背包分类 kStorageSlotNameLuresPlug（手工鱼形饵 / Wobblers）。
MARINE_HM_FAMILIES = {"por_lure"}
HM_FORM = ("手工鱼形饵", "Wobblers")


def bait_form(system_id: str) -> tuple[str, str]:
    """鱼饵形式：客户端背包鱼饵子分类 kStorageSlotNameBaits* 的中文名。"""
    sid = (system_id or "").lower()
    if "_d_" in sid or sid.endswith("_d"):
        return "死鱼", "Dead fish"
    if any(tag in sid for tag in ("_bf_", "_gf_", "_lf_", "_sf_")):
        return "鱼片", "Fillet"
    return "海饵", "Marine bait"

# systemId 前缀 -> (形式中文名, 形式英文名)
# 形式名取自客户端背包分类 kStorageSlotNameLures* 的官方简体中文文本。
FORM_BY_PREFIX = {
    "pilkerlures": ("柳叶亮片", "Pilkers"),
    "monojig": ("巨大软饵", "Giant shads"),
    "sf": ("软饵", "Soft plastic lures"),
    "gmh": ("Gummi Makk", "Gummi Makk"),
    "okt": ("八爪鱼", "Octopus"),
    "shr": ("虾", "Shrimp"),
    "sw": ("硅胶海虫", "Silicon sea worms"),
    "jhead": ("死鱼铅头钩", "Jig heads for dead fish"),
    "fire": ("吸引成分", "Attraction elements"),
    "color": ("吸引成分", "Attraction elements"),
    "p": ("吸引成分", "Attraction elements"),
    "softplastic": ("软饵", "Soft plastic lures"),
}

# softplastic 前缀下的三种形式：软饵 / 管状软饵 / 维基虫。
# 判据取自家族 systemId（客户端商店页的分组与截图逐条核对过）：
#   * 含 tube  → 管状软饵；含 worm/stick → 维基虫；
#   * syb_realworm（Real Worm）是盘旋软饵，客户端显示「软饵」；
#   * 其余 → 软饵。
# 只有「软饵」这一种出现在商店「海具」页，另外两种在「拟饵」页。
SOFT_PLASTIC_FORM_TUBE = "管状软饵"
SOFT_PLASTIC_FORM_WORM = "维基虫"
SOFT_PLASTIC_FORM_SOFT = "软饵"
SOFT_PLASTIC_FORM_EXCEPTIONS = {"syb_realworm": SOFT_PLASTIC_FORM_SOFT}


def softplastic_form(family_id: str) -> str:
    fam = (family_id or "").lower()
    if fam in SOFT_PLASTIC_FORM_EXCEPTIONS:
        return SOFT_PLASTIC_FORM_EXCEPTIONS[fam]
    if "tube" in fam:
        return SOFT_PLASTIC_FORM_TUBE
    if "worm" in fam or "stick" in fam:
        return SOFT_PLASTIC_FORM_WORM
    return SOFT_PLASTIC_FORM_SOFT

# 系列缺失的定义（Ultra Fluo Octopus 12/18 两个规格）按名称前缀补系列名
FAMILY_FALLBACK = "Ultra Fluo Octopus"

PRICE_KIND_ZH = {"silver": "银币可买", "gold_only": "仅金币", "none": "无报价"}

COLUMNS = [
    ("序号", 6),
    ("类别", 8),
    ("形式", 16),
    ("形式（英文）", 24),
    ("系列名", 22),
    ("系列 ID", 24),
    ("品牌", 18),
    ("名称", 34),
    ("商品 ID", 26),
    ("重量 (g)", 10),
    ("长度 (mm)", 10),
    ("银币价", 10),
    ("金币价", 10),
    ("价格类型", 11),
    ("商店", 18),
    ("出厂钩", 36),
    ("变体序号", 9),
    ("类型枚举", 11),
    ("系列描述", 70),
]


def load_loc_names() -> dict[str, str]:
    raw = json.loads(open(LOC_ZH, encoding="utf-8-sig").read())
    return {sid: (val or {}).get("name") or "" for sid, val in (raw.get("items") or {}).items()}


def load_hook_names() -> dict[str, str]:
    """钩子 systemId -> 中文名（本地化 items 表里钩子本身是物品）。"""
    loc = load_loc_names()
    return {sid: name for sid, name in loc.items() if name}


def num(s: str) -> float | None:
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def money(fen: int) -> float | None:
    """服务端价格单位是分，表格按游戏显示的元输出。"""
    return round(fen / 100.0, 2) if fen else None


def series_of(row: dict) -> str:
    """系列名；海钓鱼饵定义里没有家族，用名称代替（死鱼 6 个规格仍归一族）。"""
    return row["系列名"] or row["名称"]


def load_catalog() -> dict[str, tuple[int, int, int]]:
    """客户端商品目录 block2_plain.bin：systemId -> (flag, 渠道位, 金币价)。

    flag=0 在售、1 已下架、2 特殊渠道；条目格式见 tools/build_catalog_block.py。
    """
    try:
        plain = open(CATALOG_PLAIN, "rb").read()
    except OSError:
        return {}
    head = b"\x01\xf4\x01\x00\x00"
    out: dict[str, tuple[int, int, int]] = {}
    i = 0
    while True:
        j = plain.find(head, i)
        if j < 0:
            break
        ln = plain[j + 5]
        try:
            sid = plain[j + 6:j + 6 + ln].decode("utf-8")
        except UnicodeDecodeError:
            i = j + 1
            continue
        toff = j + 6 + ln
        if toff + 13 > len(plain):
            break
        gold = int.from_bytes(plain[toff + 3:toff + 7], "little", signed=True)
        out[sid] = (plain[toff], plain[toff + 1], gold)
        i = toff
    return out


def load_lure_rows() -> list[dict]:
    hook_names = load_hook_names()
    catalog = load_catalog()
    # 形式的展示顺序（FORM_BY_PREFIX 的出现顺序）
    form_order = {k: i for i, k in enumerate(dict.fromkeys(v[0] for v in FORM_BY_PREFIX.values()))}
    form_order[HM_FORM[0]] = len(form_order)
    rows: list[dict] = []
    with open(LURES_CSV, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            flags = int(r["type_enum_0x2c"], 16)
            prefix = r["system_prefix"]
            marine_flag = bool(flags & MARINE_FLAG)
            # softplastic 只有「软饵」这一种形式在商店海具页；
            # 管状软饵 / 维基虫属于淡水拟饵页，不收。
            soft_form = softplastic_form(r["family_id"]) if prefix == "softplastic" else None
            hm_marine = prefix == "hm" and r["family_id"] in MARINE_HM_FAMILIES
            if marine_flag:
                form_zh, form_en = FORM_BY_PREFIX.get(prefix, ("未分类", prefix))
            elif soft_form == SOFT_PLASTIC_FORM_SOFT:
                form_zh, form_en = FORM_BY_PREFIX["softplastic"]
            elif hm_marine:
                form_zh, form_en = HM_FORM
            else:
                continue
            fam = r["family_zh"] or r["family_id"]
            fam_note = ""
            if not fam:
                fam, fam_note = FAMILY_FALLBACK, "定义缺家族，按名称推断"
            hook_sids = [h for h in (r["hooks"] or "").split("|") if h]
            hook_txt = " + ".join(hook_names.get(h) or h for h in hook_sids)
            kind = r["price_kind"]
            # 10000 分（=100 元）是「这家店不按银币卖」的占位值，不能当真实价格显示；
            # 只有 price_kind=silver 才写银币价，gold_only / none 的银币价留空。
            silver = num(r["store_price_silver"]) if kind == "silver" else None
            gold = num(r["store_price_gold"]) if kind in ("silver", "gold_only") else None
            note = fam_note
            if hm_marine:
                c = catalog.get(r["system_id"])
                if c and c[0] == 0:
                    note = f"Handmade 自制拟饵；客户端自制拟饵店在售（目录金币价 {c[2]}）"
                else:
                    note = "Handmade 自制拟饵；客户端目录无此档（仅 hq 上架）"
            rows.append({
                "类别": "拟饵",
                "形式": form_zh,
                "形式_en": form_en,
                "系列名": fam,
                "系列ID": r["family_id"],
                "品牌": r["brand_zh"] or r["brand_id"],
                "名称": r["name_zh"] or r["name_en"],
                "商品ID": r["system_id"],
                "重量": num(r["weight_g"]),
                "长度": num(r["length_mm"]),
                "银币价": money(int(silver)) if silver else None,
                "金币价": money(int(gold)) if gold else None,
                "价格类型": PRICE_KIND_ZH.get(kind, kind),
                "商店": r["store_id"],
                "出厂钩": hook_txt,
                "变体序号": int(r["def_i1c"] or 0),
                "类型枚举": r["type_enum_0x2c"],
                "系列描述": (r["family_desc_zh"] or "").replace("\n", " "),
                "_prefix": prefix,
                "_note": note,
                "_sort": (0, form_order.get(form_zh, 99), fam, r["system_id"]),
            })
    return rows


def load_bait_rows() -> list[dict]:
    """海钓鱼饵（类别 27，前缀 fb），来自 baits.csv。"""
    rows: list[dict] = []
    found: set[str] = set()
    with open(BAITS_CSV, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            sid = r["system_id"]
            if sid not in MARINE_BAIT_IDS:
                continue
            found.add(sid)
            form_zh, form_en = bait_form(sid)
            rows.append({
                "类别": "鱼饵",
                "形式": form_zh,
                "形式_en": form_en,
                "系列名": r["family_zh"] or "",
                "系列ID": r["family_id"],
                "品牌": r["brand_zh"] or r["brand_id"],
                "名称": r["name_zh"] or r["name_en"],
                "商品ID": sid,
                "重量": num(r["weight_g"]),
                "长度": num(r["length_mm"]),
                # 这些海钓鱼饵在商店没有有效报价（10000 分占位），价格列留空
                "银币价": None,
                "金币价": None,
                "价格类型": PRICE_KIND_ZH.get(r["price_kind"], r["price_kind"]),
                "商店": r["store_id"],
                "出厂钩": "",
                "变体序号": int(r["def_i1c"] or 0),
                "类型枚举": r["type_enum_0x2c"],
                "系列描述": "",
                "_prefix": r["system_prefix"],
                "_note": "",
                "_sort": (1, 0, form_zh, sid),
            })
    missing = [s for s in MARINE_BAIT_IDS if s not in found]
    if missing:
        raise SystemExit(f"baits.csv 缺少海钓鱼饵：{missing}")
    return rows


def load_rows() -> list[dict]:
    rows = load_lure_rows() + load_bait_rows()
    # 拟饵在前（按形式顺序、系列、ID），海钓鱼饵在后（死鱼/鱼片/海饵、ID）
    rows.sort(key=lambda x: x["_sort"])
    for i, r in enumerate(rows, 1):
        r["序号"] = i
    return rows


def verify(rows: list[dict]) -> None:
    """交叉校验：描述含“海”的拟饵必须全部被筛进来；软饵分组、海钓鱼饵必须与实测一致。"""
    lures = [r for r in rows if r["类别"] == "拟饵"]
    baits = [r for r in rows if r["类别"] == "鱼饵"]
    with open(LURES_CSV, encoding="utf-8-sig", newline="") as f:
        all_rows = list(csv.DictReader(f))
    sea = [r for r in all_rows if "海" in (r["family_desc_zh"] or "")]
    flagged = {r["商品ID"] for r in lures}
    missing = [r["system_id"] for r in sea if r["system_id"] not in flagged]
    print(f"拟饵全表 {len(all_rows)} 条，其中系列描述含“海”{len(sea)} 条")
    print(f"海具拟饵 {len(lures)} 条；描述含海但未被筛中 {len(missing)} 条")
    if missing:
        for sid in missing[:20]:
            print("  漏:", sid)
        raise SystemExit("交叉校验失败")
    print("交叉校验通过：描述含“海”的拟饵全部包含在海具清单中。")

    # 软饵：30 个 softplastic 系列 255 条 + 4 个 sf 系列 60 条 = 34 个系列 315 条
    soft = [r for r in lures if r["形式"] == "软饵"]
    soft_fams = {r["系列名"] for r in soft}
    sp_fams = {r["系列名"] for r in soft if r["_prefix"] == "softplastic"}
    sf_fams = {r["系列名"] for r in soft if r["_prefix"] == "sf"}
    print(f"软饵：{len(soft)} 条 / {len(soft_fams)} 个系列"
          f"（softplastic {len(sp_fams)} 系列，sf {len(sf_fams)} 系列）")
    if len(sp_fams) != 30 or len(sf_fams) != 4:
        raise SystemExit("软饵系列数不符：期望 softplastic 30 / sf 4")

    # 管状软饵 / 维基虫不能混进海具页
    mixed = [r["商品ID"] for r in soft
             if r["_prefix"] == "softplastic"
             and softplastic_form(r["系列ID"]) != SOFT_PLASTIC_FORM_SOFT]
    if mixed:
        raise SystemExit(f"管状软饵/维基虫混入海具清单：{mixed[:10]}")

    # 与客户端商品目录（block2_plain.bin，flag=0 在售）交叉核对软饵在内
    catalog = load_catalog()
    if not catalog:
        print("（跳过目录核对：找不到 data/datablocks/block2_plain.bin）")
    else:
        live = {sid for sid, (flag, _b, _g) in catalog.items() if flag == 0}
        not_live = [r["商品ID"] for r in soft if r["商品ID"] not in live]
        print(f"目录在售核对：软饵 {len(soft) - len(not_live)}/{len(soft)} 条在售")
        if not_live:
            raise SystemExit(f"软饵不在客户端目录：{not_live[:10]}")

    # Handmade 泡沫橡胶鱼（por_lure）：15 条 = 5 色 × hq/mq/lq，目录只上架 5 条 hq
    foam = [r for r in lures if r["系列ID"] == "por_lure"]
    foam_colors = {r["名称"] for r in foam}
    print(f"泡沫橡胶鱼：{len(foam)} 条 / {len(foam_colors)} 色")
    if len(foam) != 15 or len(foam_colors) != 5:
        raise SystemExit(f"泡沫橡胶鱼条数不符：{len(foam)} 条 / {len(foam_colors)} 色")
    if catalog:
        live_hq = [r for r in foam if catalog.get(r["商品ID"], (9,))[0] == 0]
        print(f"  目录在售 {len(live_hq)} 条（hq 档）")

    # 海钓鱼饵：36 条，必须全部来自 baits.csv 的类别 27、前缀 fb
    with open(BAITS_CSV, encoding="utf-8-sig", newline="") as f:
        bait_defs = {r["system_id"]: r for r in csv.DictReader(f)}
    bad_bait = []
    for r in baits:
        d = bait_defs.get(r["商品ID"])
        if not d or d["class_id"] != "27" or d["system_prefix"] != "fb":
            bad_bait.append(r["商品ID"])
    print(f"海钓鱼饵：{len(baits)} 条（死鱼 {sum(1 for r in baits if r['形式'] == '死鱼')}、"
          f"鱼片 {sum(1 for r in baits if r['形式'] == '鱼片')}、"
          f"海饵 {sum(1 for r in baits if r['形式'] == '海饵')}）")
    if len(baits) != len(MARINE_BAIT_IDS) or bad_bait:
        raise SystemExit(f"海钓鱼饵校验失败：{len(baits)} 条，异常 {bad_bait[:10]}")

    print("形式分布：", dict(Counter(r["形式"] for r in rows)))
    print("价格类型：", dict(Counter(r["价格类型"] for r in rows)))


def write_csv(rows: list[dict]) -> None:
    names = [c for c, _ in COLUMNS]
    with open(CSV_OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(names)
        for r in rows:
            out = []
            for n in names:
                key = {"形式（英文）": "形式_en", "系列 ID": "系列ID", "商品 ID": "商品ID",
                       "重量 (g)": "重量", "长度 (mm)": "长度"}.get(n, n)
                v = r.get(key)
                out.append("" if v is None else v)
            w.writerow(out)


def style_header(ws, widths: list[tuple[str, int]], row: int = 1) -> None:
    fill = PatternFill("solid", fgColor="305496")
    font = Font(bold=True, color="FFFFFF")
    for idx, (name, width) in enumerate(widths, 1):
        c = ws.cell(row=row, column=idx)
        c.fill = fill
        c.font = font
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(idx)].width = width


def write_xlsx(rows: list[dict]) -> None:
    wb = Workbook()

    # ---- 说明 ----
    ws = wb.active
    ws.title = "说明"
    ws["A1"] = "RF4 海钓饵清单（海具拟饵 + 海钓鱼饵）"
    ws["A1"].font = Font(bold=True, size=14)
    lure_rows = [x for x in rows if x["类别"] == "拟饵"]
    bait_rows = [x for x in rows if x["类别"] == "鱼饵"]
    soft_rows = [x for x in lure_rows if x["形式"] == "软饵"]
    soft_fams = {x["系列名"] for x in soft_rows}
    lines = [
        ("筛选范围", "拟饵：客户端物品类别 17（拟饵），类型枚举（定义 +0x2c 的 bapnijnooje 位标志）"
                     "含 0x2000000 位的条目（海钓专用拟饵），另加 softplastic 前缀里形式为「软饵」的"
                     "30 个系列（商店「海具」页的软饵分组），以及 Handmade 自制「泡沫橡胶鱼」"
                     "por_lure 系列 15 条（5 色 × hq/mq/lq）。"
                     "鱼饵：客户端物品类别 27（鱼饵）中 2026-11-13 用户点名的 36 条海钓用饵"
                     "（死鱼、鱼片、海沙蠋/贻贝/沙蚕/扇贝/虾米/鱿鱼）。"),
        ("条数", f"共 {len(rows)} 条 = 拟饵 {len(lure_rows)} 条 + 海钓鱼饵 {len(bait_rows)} 条；"
                 f"拟饵全表 3178 条、鱼饵全表 945 条。"
                 f"其中软饵 {len(soft_rows)} 条 / {len(soft_fams)} 个系列"
                 f"（softplastic 30 系列 + sf 4 系列），泡沫橡胶鱼 15 条。"),
        ("泡沫橡胶鱼", "Handmade 自制拟饵（家族 por_lure，名称 001~005 五色），"
                       "分 hq/mq/lq 三档品质共 15 条；客户端商品目录只上架 5 条 hq"
                       "（自制拟饵店，目录金币价 5），mq/lq 在目录里没有条目。"
                       "形式按客户端背包分类填「手工鱼形饵」。"),
        ("交叉校验", "拟饵：系列描述含“海”的 522 条全部在表内；软饵 34 个系列与 2026-11-13 用户提供的"
                     "商店「海具」页截图（价格升序）逐条一致，并全部命中客户端商品目录"
                     "（block2_plain.bin）的在售记录。"
                     "鱼饵：36 条全部在 baits.csv 里，类别 27、前缀 fb。"),
        ("形式", "拟饵取自客户端背包拟饵子分类（kStorageSlotNameLures*）官方中文名，"
                 "按商品 ID 前缀映射：pilkerlures=柳叶亮片、monojig=巨大软饵、"
                 "sf/softplastic=软饵、gmh=Gummi Makk、okt=八爪鱼、shr=虾、sw=硅胶海虫、"
                 "jhead=死鱼铅头钩、fire/color/p=吸引成分、hm_foamr_*=手工鱼形饵。"
                 "鱼饵取自背包鱼饵子分类（kStorageSlotNameBaits*）：fb_d_*=死鱼、"
                 "fb_bf_/fb_gf_/fb_lf_/fb_sf_*=鱼片、其余 fb 海饵=海饵。"),
        ("软饵分组", "同一个 softplastic 前缀下客户端分三种形式：家族 ID 含 tube 的是「管状软饵」、"
                     "含 worm/stick 的是「维基虫」（这两个在商店「拟饵」页，不在本表）；"
                     "其余是「软饵」，在「海具」页。Real Worm（syb_realworm）是盘旋软饵，"
                     "客户端显示为「软饵」，不在维基虫里。"),
        ("价格", "银币价/金币价按游戏显示单位（元）输出；服务端原始整数是分，显示时 ÷100。"
                 "海钓鱼饵在商店没有有效报价（10000 分占位），价格列留空，"
                 "通常由鱼获加工（死鱼/鱼片）或海图饵料包获得。"),
        ("价格类型", "银币可买 = 银币报价有效；仅金币 = 商店用 10000 银币占位、实际只能金币买；"
                     "无报价 = 官服抓包里该商品没有有效报价（仍会出现在商店目录）。"),
        ("重量/长度", "来自客户端物品定义：拟饵 +0x90 重量（克）、+0x94 长度（厘米，已换算毫米）；"
                      "鱼饵 +0x94 重量（克）、+0x74 长度（毫米）。"
                      f"其中 {sum(1 for r in rows if r['重量'] is None)} 条无重量（多为吸引成分/珠子）。"),
        ("出厂钩", "拟饵定义 +0x88 默认组件数组（lure_hooks.json），按钩子中文名列出；"
                   "空白表示出厂不装钩（鱼饵行恒为空）。"),
        ("数据来源", "lures.csv / baits.csv（客户端定义表 + 官方商店抓包 + 本地化）、"
                     "data/lure_hooks.json、data/datablocks/block2_plain.bin（客户端商品目录）、"
                     "gj/loc/zh_CN.txt。全部为磁盘静态分析产物，未启动游戏。"),
        ("待核对", "ultra Fluo Octopus 12/18 两个规格定义里缺家族字段，系列名按名称推断。"),
    ]
    r = 3
    for k, v in lines:
        ws.cell(row=r, column=1, value=k).font = Font(bold=True)
        c = ws.cell(row=r, column=2, value=v)
        c.alignment = Alignment(wrap_text=True, vertical="top")
        r += 1
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 110

    # ---- 总表 ----
    ws = wb.create_sheet("海钓饵总表")
    ws.append([c for c, _ in COLUMNS])
    style_header(ws, COLUMNS)
    for r in rows:
        ws.append([
            r["序号"], r["类别"], r["形式"], r["形式_en"], r["系列名"], r["系列ID"],
            r["品牌"], r["名称"], r["商品ID"], r["重量"], r["长度"], r["银币价"], r["金币价"],
            r["价格类型"], r["商店"], r["出厂钩"], r["变体序号"], r["类型枚举"], r["系列描述"],
        ])
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{ws.max_row}"
    notes = [r for r in rows if r["_note"]]
    if notes:
        # 备注放最后单独一列，避免打断主表列序
        col = len(COLUMNS) + 1
        head = ws.cell(row=1, column=col, value="备注")
        head.fill = PatternFill("solid", fgColor="305496")
        head.font = Font(bold=True, color="FFFFFF")
        head.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(col)].width = 46
        by_id = {r["商品ID"]: r["_note"] for r in notes}
        for i in range(2, ws.max_row + 1):
            sid = ws.cell(row=i, column=9).value
            if sid in by_id:
                ws.cell(row=i, column=col, value=by_id[sid])

    # ---- 按形式汇总 ----
    ws = wb.create_sheet("按形式汇总")
    widths = [("形式", 16), ("形式（英文）", 26), ("系列数", 9), ("条目数", 9),
              ("品牌数", 9), ("重量范围 (g)", 18), ("长度范围 (mm)", 18),
              ("银币价范围", 20), ("金币价范围", 20)]
    ws.append([c for c, _ in widths])
    style_header(ws, widths)
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["形式"]].append(r)
    for form, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        ws_v = [r["重量"] for r in rs if r["重量"]]
        ln = [r["长度"] for r in rs if r["长度"]]
        pr = [r["银币价"] for r in rs if r["价格类型"] == "银币可买" and r["银币价"]]
        gp = [r["金币价"] for r in rs if r["价格类型"] == "仅金币" and r["金币价"]]
        ws.append([
            form, rs[0]["形式_en"], len({series_of(r) for r in rs}), len(rs),
            len({r["品牌"] for r in rs if r["品牌"]}),
            f"{min(ws_v):g} ~ {max(ws_v):g}" if ws_v else "",
            f"{min(ln):g} ~ {max(ln):g}" if ln else "",
            f"{min(pr):g} ~ {max(pr):g} 银币" if pr else "",
            f"{min(gp):g} ~ {max(gp):g} 金币" if gp else "",
        ])
    ws.freeze_panes = "A2"

    # ---- 按系列汇总 ----
    ws = wb.create_sheet("按系列汇总")
    widths = [("形式", 16), ("系列名", 24), ("系列 ID", 24), ("品牌", 18), ("条目数", 9),
              ("重量范围 (g)", 18), ("长度范围 (mm)", 18), ("银币价范围", 20),
              ("金币价范围", 20), ("出厂钩", 36)]
    ws.append([c for c, _ in widths])
    style_header(ws, widths)
    fams: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        fams[(r["形式"], series_of(r))].append(r)
    for (form, fam), rs in sorted(fams.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        wv = [r["重量"] for r in rs if r["重量"]]
        ln = [r["长度"] for r in rs if r["长度"]]
        pr = [r["银币价"] for r in rs if r["价格类型"] == "银币可买" and r["银币价"]]
        gp = [r["金币价"] for r in rs if r["价格类型"] == "仅金币" and r["金币价"]]
        hooks = " / ".join(sorted({r["出厂钩"] for r in rs if r["出厂钩"]}))
        ws.append([
            form, fam, rs[0]["系列ID"], rs[0]["品牌"], len(rs),
            f"{min(wv):g} ~ {max(wv):g}" if wv else "",
            f"{min(ln):g} ~ {max(ln):g}" if ln else "",
            f"{min(pr):g} ~ {max(pr):g} 银币" if pr else "",
            f"{min(gp):g} ~ {max(gp):g} 金币" if gp else "",
            hooks,
        ])
    ws.freeze_panes = "A2"

    os.makedirs(OUT_DIR, exist_ok=True)
    wb.save(XLSX_OUT)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true", help="只做交叉校验，不写文件")
    a = ap.parse_args()
    rows = load_rows()
    verify(rows)
    if a.verify:
        return
    write_csv(rows)
    write_xlsx(rows)
    print(f"已写出 {XLSX_OUT}")
    print(f"已写出 {CSV_OUT}")


if __name__ == "__main__":
    main()
