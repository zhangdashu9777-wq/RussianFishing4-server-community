"""琥珀湖四轮摩托车票（租赁点）上架回归。

用户口径（2026-11-08）：租赁点「琥珀湖管理」的四张四轮摩托车票
（租 1/2/3/5 天）全部显示「在库房没有」，要求**和船票一样**处理。

数据来源：
  * 客户端商店配置 `data/store_configs_all.json`：琥珀湖 = level_014_carp_lake，
    租赁点 store_id = `rentbike_14`，kind = 8，品牌（strings2）= admin_carp；
  * 客户端物品定义 `data/item_defs_full.json`：该品牌卖类别 39 的
    ticket_quad_carp_24/48/72/120（1/2/3/5 天），另有 1 分钟调试票
    ticket_quad_carp_2min（不上架）；
  * 官服 store_items.json 没有任何票，所以私服要按店铺动态补货架。

覆盖：
  1. ticket_rows('rentbike_14') 出 4 条 ticket_quad_carp_*，
     10 银币（1000 分）、满库存 999，且不含 1 分钟调试票；
  2. store_payload('rentbike_14') 只返回这 4 条（不能把租赁点复用的
     1.4 万条渔具货架发过去）；
  3. purchase_row 能按 22/1 的报价匹配到票（22/2 价格校验用）；
  4. consume 走无限库存（买完不会把库存扣到 0 再变「在库房没有」）；
  5. 码头售票处 boatstation_01 仍然只卖本族船票，不会被摩托车票污染。

只做静态数据校验，不连游戏、不碰账号库。

跑法：python tools/test_rentbike_ticket.py
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import stores

STORE = "rentbike_14"
EXPECTED = {
    "ticket_quad_carp_24",   # 1 天
    "ticket_quad_carp_48",   # 2 天
    "ticket_quad_carp_72",   # 3 天
    "ticket_quad_carp_120",  # 5 天
}


def decode_store(payload: bytes) -> list[tuple[str, int, int, int]]:
    """按客户端 bkcgemhagon 结构解 22/1 货架。"""
    assert payload[:5] == stores.STORE_ARRAY_HEAD, payload[:8].hex()
    count = struct.unpack_from("<H", payload, 5)[0]
    pos = 7
    rows = []
    for _ in range(count):
        assert payload[pos] == 0x01, payload[pos:pos + 8].hex()
        tid = struct.unpack_from("<I", payload, pos + 1)[0]
        assert tid == stores.STORE_ITEM_TYPE, tid
        pos += 5
        n = payload[pos]
        pos += 1
        name = payload[pos:pos + n].decode("utf-8")
        pos += n
        silver, gold, stock = struct.unpack_from("<qqi", payload, pos)
        pos += 20
        rows.append((name, silver, gold, stock))
    assert pos == len(payload), (pos, len(payload))
    return rows


def main() -> None:
    # 1) 租赁点上架的票
    rows = stores.ticket_rows(STORE)
    names = {row[0] for row in rows}
    print("租赁点 %s 上架 %d 条：%s" % (STORE, len(rows), sorted(names)))
    assert names == EXPECTED, names
    for name, silver, gold, stock in rows:
        assert silver == stores.TICKET_PRICE_CENTS, (name, silver)
        assert gold == 0, (name, gold)
        assert stock == stores.TICKET_STOCK, (name, stock)

    # 2) 22/1 只给票，不带租赁点复用的渔具货架
    payload = stores.store_payload(STORE)
    shelf = decode_store(payload)
    print("22/1 %s 返回 %d 条" % (STORE, len(shelf)))
    assert len(shelf) == len(EXPECTED), shelf
    assert {row[0] for row in shelf} == EXPECTED, shelf

    # 3) 22/2 价格校验：报价必须和货架一致
    quote = stores.purchase_row(STORE, "ticket_quad_carp_24")
    print("purchase_row:", quote)
    assert quote is not None, "22/2 找不到摩托车票报价"
    assert int(quote[1]) == stores.TICKET_PRICE_CENTS, quote

    # 4) 无限库存：连续买 3 张后库存仍是满值
    key = stores.resolve_key(STORE)
    for _ in range(3):
        left = stores.consume(key, "ticket_quad_carp_24")
    print("购买 3 张后库存:", left)
    assert left == stores.TICKET_STOCK, left

    # 5) 售票处不受影响：只有船票，没有摩托车票
    boat = stores.ticket_rows("boatstation_01")
    boat_names = {row[0] for row in boat}
    print("boatstation_01 上架 %d 条：%s" % (len(boat), sorted(boat_names)))
    assert boat_names and all(n.startswith("ticket_boat") for n in boat_names), boat_names
    assert not (boat_names & EXPECTED), boat_names & EXPECTED

    print("OK")


if __name__ == "__main__":
    main()
