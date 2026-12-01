"""把用户提供的酒类价格写入食品店与各品牌店货架。

价格来源
--------
2026-11-09 用户贴的游戏内价目（银币 / 金币）。22/1 的两个价格字段单位都是
「分」：298.80 银币 -> 29880，0.39 金币 -> 39。

档位换算
--------
货架上的单件商品 + `box_10/20/50`（10/20/50 件装）。
批量档价 = 单件 × 数量 × 99% / 98% / 95%，四舍五入到分。
用户给的「20 份 / 40 份 / 100 份」就是这三档，因为一件装 2 份：
20 份 = box_10、40 份 = box_20、100 份 = box_50。

2026-11-10 补全
---------------
用户要求「所有酒都加回食品店」。在 11-09 的 31 条官方价基础上，补齐
`data/drink_xp_rules.json` 里带 `alcohol: true` 但当时没定价的变体
（年份酒、6 升香槟、私酿、热红酒、苹果酒），按同款/同系列定价；
`kvarta_bot` 属于 KVARTA 格瓦斯店，不在食品店。

商店归属
--------
- 食品店（food_store_02 / foodstore_volhov 两份同内容货架）：
  alatir_wines / alco_xxi / livoz_drujba / rotaru_vin / woodman /
  lapshin_brewery 品牌，以及无品牌的 gorilka / pervach。
- 品牌被食品店 strings1 黑名单排除的，写到各自的品牌店：
  ``kala_vodka`` -> kala_store_003（kala）、
  ``tungus_vodka`` -> tungus_015（brand_tunguska）、
  ``pm_medovuha`` 已在 paseka_sura（nepravilniy_med）；
  ``kr_pennik``（volhov_samogon）与 ``vodka_glass``（ny_bazaar）写进
  食品店货架，分别只在沃尔霍夫酒贩 `foodstore_garage` 与新年博览会
  `ny_bazaar*` 显示。

客户端价目表缓存里没有这些 systemId，光有 22/1 不会显示；配套用
`tools/inject_price_records.py` 在游戏运行时把记录追加进价目数组。

用法::

    python -X utf8 tools/fill_liquor_prices.py --dry-run
    python -X utf8 tools/fill_liquor_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from decimal import Decimal, ROUND_HALF_UP

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")
STOCK = 9999

# 2026-11-16 用户指定银币价；礼装香草蜜饮与 XXIVA 伏特加是不同商品。
# 12 瓶礼包拆出 12 份、每份 2 口。金币报价保持禁用，不从同品牌推算。
GOLD_EMPIRE_GIFT_ROWS = [
    ("goldimp_bot_g", 88800, 0, None),
    ("goldimp_12pack_g", 108400, 0, None),
]

# (systemId, 银币价[分], 金币价[分], box 前缀或 None)
# 单件价后面自动补 box_<前缀>_10/20/50 三档。
LIQUOR_ROWS = [
    # 冰酒 / 葡萄酒 / 香槟（alatir_wines）
    ("rd_ice_vine", 32400, 45, None),        # 库班冰酒（2 份，官服只收金币，补等价银币价）
    ("rd_ice_vine25", 32400, 45, None),      # 霞多丽冰酒（2 份）
    ("rd_ice_vine26", 32400, 45, None),      # 霞多丽冰酒 26 年份（同 25）
    ("AV_shamp_tsr", 28080, 39, None),       # Tsarskoe（2 份）
    ("rd_white_vine", 29880, 39, None),      # Kuban Blanche（2 份）
    ("rd_red_vine", 29880, 39, None),        # Ruby Diamond（2 份）
    ("rd_red_vine_2017", 29880, 39, None),   # Ruby Diamond 2017
    ("rd_red_vine_8", 29880, 39, None),      # Ruby Diamond 8 周年
    ("AV_shamp_1l", 50320, 69, "AV_shamp_1l"),          # NOVOPOKROVSKOE威望香槟
    ("AV_shamp_1lg", 50320, 69, None),                  # 同款礼盒装（无盒装定义）
    ("AV_shamp_p_6l", 301920, 414, "AV_shamp_p_6l"),    # 6 升装 = 单件 × 6
    ("AV_shamp_1l_8", 3960, 7, None),        # Novopokrovskoe 香槟（2 份）
    # 伏特加 / 白兰地（alco_xxi / livoz_drujba）
    ("XXIVA_bottle_vdka", 19920, 29, "XXIVA_bottle_vdka"),   # 金色帝国伏特加
    ("zdn_bottle_cogn5", 15560, 21, "zdn_bottle_cogn5"),     # 元帅白兰地
    ("boyar_bottle_vdka", 10360, 15, "boyar_bottle_vdka"),   # 冰镇博亚尔斯基伏特加
    ("zdn_bottle_cogn3", 6360, 10, "zdn_bottle_cogn3"),      # 将军白兰地
    ("zdn_bottle_vdka", 2380, 5, "zdn_bottle_vdka"),         # 无产阶级伏特加
    # 波特酒 / 家酿（rotaru_vin / volhov_samogon）
    ("rot_bottle_porto", 1490, 3, "rot_bottle_porto"),       # Chepraga 波特酒
    ("kr_pennik", 980, 2, "kr_pennik"),      # 农夫别尼克（沃尔霍夫酒贩）
    ("vodka_glass", 980, 2, "vodka_glass"),  # 一杯伏特加（新年博览会）
    ("gorilka", 11960, 16, None),            # 辣椒伏特加（2 份）
    ("pervach", 29960, 39, None),            # 白干儿（10 份装一件）
    ("hooch_corn", 980, 2, None),            # 玉米私酿（按农夫别尼克定价，无盒装定义）
    ("hooch_potato", 980, 2, None),          # 土豆私酿（同上，无盒装定义）
    # Woodman 啤酒（woodman）
    ("wood_bottle_lager", 1160, 3, "wood_bottle_lager"),
    ("wood_bottle_dark", 1160, 3, "wood_bottle_dark"),
    ("wood_bottle_cask", 1160, 3, "wood_bottle_cask"),
    ("wood_can_lager", 1080, 3, "wood_can_lager"),
    ("wood_can_dark", 1080, 3, "wood_can_dark"),
    ("wood_can_cask", 1080, 3, "wood_can_cask"),
    # 三个坦克手（lapshin_brewery）
    ("lb_bottle_eks", 880, 2, "lb_bottle_eks"),
    ("lb_bottle_krep", 860, 2, "lb_bottle_krep"),
    ("lb_bottle_trad", 760, 2, "lb_bottle_trad"),
    ("lb_bottle_eks_ny", 880, 2, "lb_bottle_eks_ny"),
    ("lb_bottle_krep_ny", 860, 2, "lb_bottle_krep_ny"),
    ("lb_bottle_trad_ny", 760, 2, "lb_bottle_trad_ny"),
    # 节日酒 / 其他（lapshin_brewery、无品牌）
    ("lb_bottle_ch_ale_ny", 5040, 7, None),  # 圣诞麦芽酒
    ("g_vine_bottle", 5040, 7, None),        # 加尔达里卡圣诞热红酒
    ("thermos_gwein", 5040, 7, None),        # 保温瓶热红酒（同圣诞热红酒）
    ("apple_sidr", 1080, 3, None),           # 苹果酒（按 Woodman 罐装定价，无盒装定义）
]


# ---------------------------------------------------------------------------
# 2026-11-11 第二轮补全：「所有酒都回到食品店」的剩余缺口
#
# 上一轮（11-10）只补了用户贴过官服价的 42 个 systemId，但客户端本地物品表里
# 带酒/格瓦斯/啤酒/蜂蜜酒语义的条目一共 72 个，其中 31 个在价目表（数据块 3）
# 里连记录都没有 —— 客户端拿不到这些 systemId 的价目记录，22/1 里就算发了
# 也只会显示「在库房没有」。这一组把它们补齐。
#
# 价格来源优先级：
#   1. 食品店 / 品牌店已有的真实抓包价（lr_dr_can 990、pl_class_bot 1050、
#      pl_dark_bot 1350、pm_medovuha_* 5480/8、var_hny26_can 2490/5）；
#   2. 同系列单品 × 6 × 98%（礼盒/整箱）；
#   3. 同厂同档单品价（格瓦斯统一 1050、热蜜水按一杯伏特加 980）。
# 这些是推算价，用户给出官服真价后改这里重跑即可（幂等）。
# box 一律 None：这批 systemId 客户端没有 box_* 定义，不生成盒装档。
EXTRA_ROWS = [
    # 香槟礼盒 / 整箱
    ("AV_shamp1_pack_6", 295882, 411, None),      # 6 × AV_shamp_1l × 98%
    ("box_tungus_vodka", 91022, 126, None),       # 6 × TUNGUS 伏特加
    ("kala_pack_vodka", 99784, 139, None),        # 6 × KALA 伏特加
    # 格瓦斯（kvarta / lesorub / 经典 / 黑麦 / 自制）
    ("barrel_kvas", 1050, 1, None),               # 自制格瓦斯
    ("kvarta_bot", 1050, 1, None),                # Kvarta 格瓦斯
    ("kvarta_bot_g", 1190, 2, None),              # Kvarta 九周年纪念
    ("kvarta_pack6", 6174, 9, None),              # 6 × kvarta_bot
    ("kvarta_pack6_g", 6997, 10, None),           # 6 × kvarta_bot_g
    ("kvas_bottle", 1050, 1, None),               # 瓶装格瓦斯
    ("kvas_glass", 260, 1, None),                 # 一杯格瓦斯
    ("lr_dr_can", 990, 2, None),                  # Lesorub 罐装（食品店真实价）
    ("lr_dr_g", 1120, 2, None),                   # Lesorub 九周年
    ("lr_dr_pack_6", 5821, 8, None),              # 6 × lr_dr_can
    ("lr_dr_pack_6g", 6586, 9, None),             # 6 × lr_dr_g
    ("pl_class_bot", 1050, 2, None),              # 经典格瓦斯（食品店真实价）
    ("pl_dark_bot", 1350, 3, None),               # 黑麦格瓦斯（食品店真实价）
    ("pl_dark_pack_6", 7938, 11, None),           # 6 × pl_dark_bot
    ("var_hny26_can", 2490, 5, None),             # 新年黑加仑格瓦斯（varyag_012）
    # 蜂蜜酒（paseka_sura 真实价 5480 / 8）
    ("pm_medovuha_g", 5480, 8, None),             # 7 周年纪念蜂蜜酒
    ("pm_medovuha_g_8", 5480, 8, None),           # 蜂蜜酒 周年纪念版
    ("pm_medovuha_alcfree_g", 5480, 8, None),     # 无酒精蜂蜜酒 九周年
    ("pm_medovuha_pack_6g", 32222, 45, None),     # 6 × 蜂蜜酒礼盒
    ("pm_medovuha_pack_6g_8", 32222, 45, None),   # 6 × 蜂蜜酒礼盒 周年
    ("pm_medovuha_alcfree_pack6g", 32222, 45, None),
    # 葡萄酒 / 波特酒礼盒
    ("rd_red_vine_box", 175695, 244, None),       # 6 × rd_red_vine
    ("rd_red_vine_box_8", 175695, 244, None),     # 6 × rd_red_vine_8
    ("rot_porto_pack_6", 8761, 12, None),         # 6 × rot_bottle_porto
    # 啤酒整箱 / 其他
    ("krep_ny_pack_6", 5057, 7, None),            # 6 × 三个坦克手烈性版
    ("wood_blager_pack_6", 6821, 9, None),        # 6 × Woodman
    ("sbiten", 980, 1, None),                     # 热蜜水（按一杯伏特加）
    ("vine_bottle_em", 1680, 2, None),            # 自酿西梅酒
    # 品牌店 / 养蜂场专供，一并放进食品店（过滤补丁已放行品牌黑名单）
    ("kala_vodka", 16970, 26, None),              # KALA 伏特加（kala_store_003 真实价）
    ("tungus_vodka", 15480, 22, None),            # TUNGUS 伏特加（tungus_015 真实价）
    ("pm_medovuha", 5480, 8, None),               # 蜂蜜酒（paseka_sura 真实价）
    ("pm_medovuha_alcfree", 5480, 8, None),       # 无酒精蜂蜜酒
    ("lb_bottle_ale_ny_a0", 5040, 7, None),       # 圣诞艾尔无酒精啤酒
] + GOLD_EMPIRE_GIFT_ROWS

# 品牌被食品店 strings1 黑名单排除，只能写在各自品牌店。
BRAND_ROWS = {
    "kala_store_003": [
        ("kala_vodka", 16970, 26, None),     # KALA 伏特加（2 份）
    ],
    "tungus_015": [
        ("tungus_vodka", 15480, 22, None),   # TUNGUS 伏特加（2 份）
    ],
}

FOOD_SHELVES = ("foodstore_volhov", "food_store_02")


def box_price(price: int, qty: int) -> int:
    """批量档价 = 单件 × 数量 × 99%/98%/95%，四舍五入到分。"""
    rate = {10: "0.99", 20: "0.98", 50: "0.95"}[qty]
    return int((Decimal(price) * Decimal(qty) * Decimal(rate)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP))


def rows_for(item_id: str, silver: int, gold: int, box: str | None) -> list:
    rows = [[item_id, silver, gold, STOCK]]
    if box:
        for qty in (10, 20, 50):
            rows.append([f"box_{box}_{qty}", box_price(silver, qty),
                         box_price(gold, qty), STOCK])
    return rows


def apply(store: list, rows: list) -> tuple[int, int]:
    have = {row[0]: row for row in store}
    added = updated = 0
    for row in rows:
        cur = have.get(row[0])
        if cur is None:
            store.append(row)
            added += 1
        elif cur[1] != row[1] or cur[2] != row[2] or cur[3] != row[3]:
            cur[1], cur[2], cur[3] = row[1], row[2], row[3]
            updated += 1
    return added, updated


def apply_gift_prices(stores: dict) -> int:
    """Replace only confirmed gift prices on existing shelves, retaining stock.

    Some old farm rows are generic placeholders. Keeping those prices would
    disagree with the newly advertised block even if brand rules hide them.
    """
    prices = {sid: [silver, gold] for sid, silver, gold, _ in GOLD_EMPIRE_GIFT_ROWS}
    changed = 0
    for rows in stores.values():
        for row in rows:
            price = prices.get(row[0])
            if price is not None and row[1:3] != price:
                row[1:3] = price
                changed += 1
    return changed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data["stores"]
    gift_updates = apply_gift_prices(stores)
    if gift_updates:
        print(f"礼装已确认报价：同步 {gift_updates} 条旧货架行（库存保留）")

    plan = {sid: [] for sid in FOOD_SHELVES}
    for item in LIQUOR_ROWS + EXTRA_ROWS:
        for sid in FOOD_SHELVES:
            plan[sid].extend(rows_for(*item))
    for sid, items in BRAND_ROWS.items():
        for item in items:
            plan.setdefault(sid, []).extend(rows_for(*item))

    for sid, rows in plan.items():
        if sid not in stores:
            print(f"{sid}: 货架不存在，跳过")
            continue
        added, updated = apply(stores[sid], rows)
        print(f"{sid}: 新增 {added}，改价 {updated}，当前 {len(stores[sid])} 条")

    if a.dry_run:
        return

    backup = STORE_PATH + f".bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(STORE_PATH, backup)
    json.dump(data, open(STORE_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, separators=(",", ":"))
    print(f"已写入 {STORE_PATH}（备份 {os.path.basename(backup)}）")


if __name__ == "__main__":
    main()
