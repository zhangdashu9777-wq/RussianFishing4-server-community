"""把指定品牌的全部商品写进货架（用户点名的放行品牌）。

2026-11-11 晚用户要求：「新年博览会（ny_bazaar）的所有东西都显示在食品店，
波莫瑞（pomor）显示在钓鱼站」。官方货架里只有一部分（食品店 ny_bazaar 5 种、
渔具店 pomor 92 种），其余要靠补行进 22/1；价格按下面的顺序取：

1. 价目表（数据块 3）有记录 -> 用它的银币/金币价；
2. 商品目录（数据块 2）尾部的金币价 > 0 -> 用它；
3. 都没有 -> 金币价 10（0.10 金币），银币价 0（只开金币按钮）。

只补客户端商品目录里有的 systemId（没有目录元素客户端渲染不了）。
幂等：已有的行不动。

用法::

    python -X utf8 tools/add_brand_store_rows.py --dry-run
    python -X utf8 tools/add_brand_store_rows.py
"""

from __future__ import annotations

import argparse
import json
import lzma
import os
import re
import shutil
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import pricetable  # noqa: E402

STORE_PATH = os.path.join(ROOT, "data", "store_items.json")
DEFS_PATH = os.path.join(ROOT, "data", "item_defs_full.json")
CATALOG_PATH = os.path.join(ROOT, "data", "datablocks", "block2.bin")
DEFAULT_GOLD = 10      # 0.10 金币
STOCK = 9999
HEAD = bytes((1, 0xf4, 1, 0, 0))
# 品牌 -> 写进哪些货架（旧 store id 的货架要与抓包货架保持一致）
TARGETS = {
    "ny_bazaar": ("foodstore_volhov", "food_store_02"),
    "pomor": ("fishingstore_012", "fishing_store_01", "fishing_store_02"),
}


def load_catalog_gold() -> dict[str, int]:
    try:
        stream = open(CATALOG_PATH, "rb").read()
    except OSError:
        return {}
    props = stream[:5]
    lclppb = props[0]
    lc, rest = lclppb % 9, lclppb // 9
    lp, pb = rest % 5, rest // 5
    dict_size = int.from_bytes(props[1:5], "little")
    size = int.from_bytes(stream[5:13], "little")
    dec = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb,
                  "dict_size": max(dict_size, 4096)}])
    plain = dec.decompress(stream[13:], max_length=size)
    out = {}
    i = 0
    while True:
        j = plain.find(HEAD, i)
        if j < 0:
            break
        ln = plain[j + 5]
        sid = plain[j + 6:j + 6 + ln].decode("utf-8", "replace")
        tail = plain[j + 6 + ln:j + 6 + ln + 13]
        out[sid] = int(struct.unpack_from("<i", tail, 3)[0])
        i = j + 6 + ln
    return out


BOX_RE = re.compile(r"^box_(.+?)_(10|20|50)$")
RATE = {10: 0.99, 20: 0.98, 50: 0.95}


def compute_price(sid, tbl, cat_gold, rows_by_id, depth=0):
    """价目表 -> 目录金币价 -> 盒装按 base 单价 x 数量 x 折扣 -> 默认。"""
    if sid in tbl:
        silver, gold, _stock = tbl[sid]
        if int(silver) > 0 or int(gold) > 0:
            return int(silver), int(gold)
    if cat_gold.get(sid, 0) > 0:
        return 0, int(cat_gold[sid])
    m = BOX_RE.match(sid) if depth < 2 else None
    if m:
        base, qty = m.group(1), int(m.group(2))
        row = rows_by_id.get(base)
        if row is not None and (int(row[1]) > 0 or int(row[2]) > 0):
            bs, bg = int(row[1]), int(row[2])
        else:
            bs, bg = compute_price(base, tbl, cat_gold, rows_by_id, depth + 1)
        rate = RATE[qty]
        return int(round(bs * qty * rate)), int(round(bg * qty * rate))
    return 0, DEFAULT_GOLD


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    defs = json.load(open(DEFS_PATH, encoding="utf-8"))["items"]
    by_brand: dict[str, list[str]] = {}
    for x in defs:
        sid = x.get("s50")
        if sid and x.get("brand20") in TARGETS:
            by_brand.setdefault(x["brand20"], []).append(sid)
    cat_gold = load_catalog_gold()
    tbl = pricetable.rows()
    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data["stores"]

    for brand, shelves in TARGETS.items():
        for shelf in shelves:
            rows = stores.setdefault(shelf, [])
            rows_by_id = {r[0]: r for r in rows}
            added = 0
            repriced = 0
            for sid in sorted(by_brand.get(brand, [])):
                if sid not in cat_gold:
                    continue
                silver, gold = compute_price(sid, tbl, cat_gold, rows_by_id)
                row = rows_by_id.get(sid)
                if row is None:
                    row = [sid, int(silver), int(gold), STOCK]
                    rows.append(row)
                    rows_by_id[sid] = row
                    added += 1
                elif int(row[1]) == 0 and int(row[2]) == DEFAULT_GOLD:
                    # 之前用默认价补进来的行（盒装等），按 base 单价重算
                    row[1], row[2] = int(silver), int(gold)
                    repriced += 1
                    added += 1
            print("%-10s -> %-18s 商品 %d，新增/重定价 %d（重定价 %d），货架现有 %d"
                  % (brand, shelf, len(by_brand.get(brand, [])), added,
                     repriced, len(rows)))
    if a.dry_run:
        print("--dry-run，未写文件")
        return 0

    shutil.copy2(STORE_PATH, STORE_PATH + ".bak-brand-rows")
    with open(STORE_PATH, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        fh.write("\n")
    print("已写入 %s（备份 .bak-brand-rows）" % STORE_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
