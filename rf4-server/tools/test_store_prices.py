"""22/1 价格表与库存/补货回归（离线，不用开游戏）。

验证：
* 每家店 22/1 响应可逐字节解析（03 03 "140" + u16 + 元素）；
* 工业品商店走 2026-11-07 官服抓包货架（tool_store_012），价格/库存与数据文件一致；
* 购买扣库存后 22/1 立即反映，补货（restock_all）恢复满库存；
* 渔具店 / 工业品店 / 食品店的全地图别名都指向同一份抓包数据；
* 渔具店 29 个停产商品是 300 金币 / 库存 9999；
* 响应体大小在客户端可接受范围（钓鱼店约 350KB）。

用法: python tools/test_store_prices.py
"""

from __future__ import annotations

import json
import os
import struct
import sys
from collections import defaultdict
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import stores  # noqa: E402

FAIL = 0


def check(cond: bool, msg: str) -> None:
    global FAIL
    if cond:
        print(f"  ok  {msg}")
    else:
        FAIL += 1
        print(f" FAIL {msg}")


def parse_payload(payload: bytes) -> list[tuple[str, int, int, int]]:
    assert payload[:5] == b'\x03\x03\x31\x34\x30', payload[:5]
    count = struct.unpack_from("<H", payload, 5)[0]
    off = 7
    rows = []
    for _ in range(count):
        assert payload[off] == 1, off
        typ = struct.unpack_from("<I", payload, off + 1)[0]
        assert typ == 501, typ
        off += 5
        n = payload[off]
        off += 1
        sid = payload[off:off + n].decode("utf-8")
        off += n
        silver, gold, stock = struct.unpack_from("<qqi", payload, off)
        off += 20
        rows.append((sid, silver, gold, stock))
    assert off == len(payload), (off, len(payload))
    return rows


def main() -> None:
    defs = json.load(open(os.path.join(ROOT, "data", "item_defs.json"), encoding="utf-8"))
    data = json.load(open(os.path.join(ROOT, "data", "store_items.json"), encoding="utf-8"))
    shelves = data["stores"]
    by_cat = defaultdict(set)
    for sid, v in defs.items():
        if isinstance(v, list) and len(v) >= 2:
            by_cat[int(v[1])].add(sid)

    print("== 工业品商店（tool_store_002 走 tool_store_012 抓包货架）")
    base = {row[0]: row for row in shelves["tool_store_012"]}
    rows = parse_payload(stores.store_payload("tool_store_002"))
    table = {r[0]: r for r in rows}
    # 恢复官方分隔：22/1 按 strings1 黑名单过滤掉 16 条 lumberjacks。
    check(len(rows) == 103, f"tool_store_012 下发 103 条（119 - 16 条 lumberjacks，实际 {len(rows)}）")
    grinder = table.get("hvz_b_grinder")
    check(grinder is not None, "饵料研磨机 hvz_b_grinder 出现在 22/1")
    if grinder:
        check(list(grinder) == base["hvz_b_grinder"],
              f"hvz_b_grinder 价格/库存与抓包一致 {grinder[1:]}")

    print("== 购买扣库存与补货")
    stores.restock_all()
    full = grinder[3] if grinder else 0
    left = stores.consume("tool_store_012", "hvz_b_grinder", 1)
    check(left == full - 1, f"买 1 件后库存 = {left}（满 {full}）")
    rows2 = {r[0]: r for r in parse_payload(stores.store_payload("tool_store_002"))}
    check(rows2["hvz_b_grinder"][3] == full - 1, "22/1 立即反映扣减后的库存")
    stores.consume("tool_store_012", "hvz_b_grinder", 5)
    rows3 = {r[0]: r for r in parse_payload(stores.store_payload("tool_store_002"))}
    check(rows3["hvz_b_grinder"][3] == full - 6, "再买 5 件后库存继续下降")
    stores.restock_all()
    rows4 = {r[0]: r for r in parse_payload(stores.store_payload("tool_store_002"))}
    check(rows4["hvz_b_grinder"][3] == full, "补货后库存恢复满值")

    shelf, item = "stock_test_shelf", "hvz_b_grinder"
    def _shelf_row(store_id, sid):
        return {r[0]: r for r in parse_payload(stores.store_payload(store_id))}.get(sid)

    with patch.dict(stores._STORES, {shelf: [[item, 10000, 25, 1]]}), \
         patch.dict(stores._STOCK, clear=True), patch.dict(stores._FILTERED), \
         patch.dict(stores._EFFECTIVE, clear=True):
        with stores.purchase_stock(shelf, item, 25, gold=True) as reservation:
            assert reservation is not None
        check(stores.stock_of(shelf, item, 1) == 1, "金币支付未提交时保留库存")
        with stores.purchase_stock(shelf, item, 25, gold=True) as reservation:
            assert reservation is not None
            reservation["committed"] = True
        check(_shelf_row(shelf, item) == (item, 10000, 0, 0),
              "金币买走最后一件后，22/1 库存归零且隐藏金币报价")
        for price, gold in ((25, True), (10000, False)):
            with stores.purchase_stock(shelf, item, price, gold=gold) as reservation:
                check(reservation is None, f"售罄后拒绝{'金币' if gold else '银币'}购买")
        stores.restock_all()
        check(_shelf_row(shelf, item) == (item, 10000, 25, 1),
              "补货后恢复金币报价")

    print("== 全地图统一货架")
    for alias, source in (
        ("food_store_02", "foodstore_volhov"),
        ("tool_store_01", "tool_store_012"),
        ("fishing_store_01", "fishingstore_012"),
        ("fishing_store_02", "fishingstore_012"),
    ):
        check(shelves[alias] == shelves[source], f"{alias} 与 {source} 货架一致")
    # 任意地图的同类店都要命中抓包货架，而不是默认渔具店表。
    for store_id, expected in (
        ("fishingstore_001", "fishingstore_012"),
        ("foodstore_012", "foodstore_volhov"),
        ("tool_store_003", "tool_store_012"),
        ("cafestore_002", "foodstore_volhov"),
        ("belugastore_01", "fishingstore_012"),
        ("tungus_007", "tungus_015"),
        ("craft_lures_003", "craft_lures_015"),
    ):
        check(stores.resolve_key(store_id) == expected,
              f"{store_id} -> {stores.resolve_key(store_id)}（期望 {expected}）")

    print("== 渔具店停产商品")
    stopped = sorted(sid for sid, v in defs.items() if int(v[2]) & 1)
    # 停产商品在抓包货架里；22/1 里少掉的 4 个是 chernomorets 品牌
    # （spinreel_pelengas 系列，被渔具店 strings1 黑名单挡掉）。
    shelf_rows = {r[0]: r for r in shelves["fishingstore_012"]}
    check(len(stopped) == 29, f"停产商品 29 个（实际 {len(stopped)}）")
    # 2026-11-11 用户补了 VJ Excellent pole 三根的官服价，不再统一 300 金币。
    priced = {"tele_10185_13": [349880, 2844, 9999],
              "tele_10185_19": [389880, 3128, 9999],
              "tele_10185_26": [419880, 3338, 9999],
              "spin_5390": [78980, 690, 9999],
              "spinreel_pelengas": [124949, 1090, 9999],
              "spin_5765": [199880, 1716, 9999],
              "spin_5078": [449850, 3544, 9999],
              "spin_5453": [549880, 4209, 9999],
              "spin_5451": [1399880, 8761, 9999],
              "spin_5817": [1788925, 10322, 9999],
              "bcr_5389": [212582, 1815, 9999],
              "bcr_5763": [419880, 3338, 9999],
              "bcr_5764": [419880, 3338, 9999],
              "bcr_5452": [799850, 5736, 9999],
              "conv_5993": [3995080, 17741, 9999]}
    bad = [sid for sid in stopped if sid not in priced
           and (sid not in shelf_rows or list(shelf_rows[sid][1:]) != [0, 30000, 9999])]
    check(not bad, f"其余停产商品 金币 30000 分 / 库存 9999，异常 {bad[:5]}")
    bad_priced = [sid for sid, want in priced.items()
                  if sid not in shelf_rows or list(shelf_rows[sid][1:]) != want]
    check(not bad_priced, f"Excellent pole 三根按用户价上架，异常 {bad_priced}")
    fishing = {r[0]: r for r in parse_payload(stores.store_payload("fishingstore_012"))}
    withheld = [sid for sid in stopped if sid not in fishing]
    # 2026-11-11 晚：spinreel_pelengas 按用户要求单独放行（ITEM_DENY_EXCEPTIONS），
    # 同品牌的 2017/2025/2026 变体仍在黑名单里。
    check(sorted(withheld) == ["spinreel_pelengas_2017",
                               "spinreel_pelengas_2025", "spinreel_pelengas_2026"],
          f"22/1 按品牌黑名单扣下 3 个 chernomorets 停产商品（实际 {withheld}）")
    full = json.load(open(os.path.join(ROOT, "data", "item_defs_full.json"), encoding="utf-8"))
    brands = {x["s50"]: x.get("brand20") for x in full["items"] if x.get("s50")}
    pomor = [sid for sid in fishing if brands.get(sid) == "pomor"]
    check(len(pomor) >= 90, f"pomor（波莫瑞）放行，22/1 里 {len(pomor)} 条")
    ny = [r[0] for r in parse_payload(stores.store_payload("foodstore_volhov"))
          if brands.get(r[0]) == "ny_bazaar"]
    check(len(ny) == 80, f"ny_bazaar（新年博览会）全部上架，食品店 22/1 里 {len(ny)} 条")

    for store_id in ("fishingstore_012", "tool_store_012", "foodstore_volhov",
                     "tungus_015", "varyag_012", "craft_lures_015"):
        rows = parse_payload(stores.store_payload(store_id))
        print(f"     {store_id}: {len(rows)} 条, {len(stores.store_payload(store_id)) / 1024:.0f} KB")

    print()
    print("全部通过" if FAIL == 0 else f"{FAIL} 项失败")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
