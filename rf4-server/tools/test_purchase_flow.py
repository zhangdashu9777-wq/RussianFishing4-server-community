"""购买链路回归测试（不需要启动游戏）。

模拟客户端发 22/2，验证：余额扣减、inventory 入库、4/22 推送结构。

    python tools/test_purchase_flow.py
"""

from __future__ import annotations

import os
import struct
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4proto import phoenix as px  # noqa: E402
from rf4server import items, stores  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import accounts, inventory  # noqa: E402


class FakeConn:
    def __init__(self) -> None:
        self.pushes: list[tuple[int, int, bytes]] = []

    def push(self, main: int, sub: int, payload: bytes) -> None:
        self.pushes.append((main, sub, payload))


def purchase_args(store: str, item: str, total: int) -> bytes:
    out = bytearray(b"\x03\x00")
    for s in (store, item):
        raw = s.encode()
        out += bytes((0x14, len(raw))) + raw
    out += b"\x11" + struct.pack("<q", total)
    return bytes(out)


def main() -> int:
    name = "PurchaseTest" + uuid.uuid4().hex[:6]
    userid = accounts.create(name)
    accounts.set_money(userid, 100_000_000)
    sess = PlayerSession("test-token-" + uuid.uuid4().hex, userid, name, 2)
    inventory.clear(userid)  # Exercise purchases without starter maps.
    h = Handlers(Templates())
    conn = FakeConn()
    h.bind(conn)
    failed = 0

    # systemId, 旧测试参考价, 是否可交付, 期望元素数
    cases = [
        ("papermap_kirzah_01", 500, True, 1),
        ("bloodworm", 100, True, 1),
        ("tele_10112_4", 4080, True, 1),      # 鱼竿：单个 157 元素（内含部件）
        ("bcr_5362", 5000, True, 1),          # 卷线器：149
        ("trd_spool_horizon4000", 3000, True, 1),  # 线杯：151
        ("spin_10005_handle", 1200, True, 1),      # 手柄：156
        ("ny_mitts", 800, True, 1),           # 手套：132（基类 DTO 实测可显示）
        ("fish_board_m_03", 800, False, 0),   # 收藏品类别 71：推送会卡背包，必须跳过
        ("spinning_book", 800, False, 0),     # 书籍类别 80：同上
    ]
    for item, price, supported, expect in cases:
        ok = True
        # Use the same filtered/authoritative offer as 22/1 and 22/2.
        # A raw admin shelf can contain another map's forbidden brand.
        catalog = [(key, row) for key in stores._STORES
                   if (row := stores.purchase_row(key, item)) is not None
                   and int(row[1]) > 0]
        if not catalog and item in {
            "trd_spool_horizon4000", "spin_10005_handle", "ny_mitts", "fish_board_m_03",
        }:
            # These fixtures formerly relied on the 100-silver placeholders.
            # Exercise delivery with a test-only quote, independent of live prices.
            shelf = "purchase_flow_fixture"
            row = [item, price, 0, 1]
            stores._STORES[shelf] = [row]
            # 商品换了一件就要重算 22/1 行（含价目表补行）缓存
            stores._FILTERED.pop(shelf, None)
            stores._EFFECTIVE.pop(shelf, None)
            catalog = [(shelf, row)]
        if not catalog:
            print(f"FAIL {item}: 商品不在任何商店目录中")
            failed += 1
            continue
        store, row = catalog[0]
        price = int(row[1])
        before = accounts.get_money(userid)
        payload = px.REQUEST_PREFIX + purchase_args(store, item, price)
        resp = h.handle("22/2", payload, sess)
        after = accounts.get_money(userid)
        if resp is None or resp[:5] != b"\x01\x24\x03\x00\x00":
            print(f"FAIL {item}: 购买响应不是类型 804 -> {resp!r}")
            ok = False
        charged = price if supported else 0
        if after != before - charged:
            print(f"FAIL {item}: 余额 {before} -> {after}，应扣 {charged}")
            ok = False
        rows = [r for r in inventory.list_items(userid) if r["item_id"] == item]
        if len(rows) != (1 if supported else 0):
            print(f"FAIL {item}: inventory 记录数 {len(rows)}")
            ok = False
        time.sleep(3.5)  # 推送异步：1.0s 首推 + 2.0s 幂等兜底重推
        pushes = [p for p in conn.pushes if p[0] == 4 and p[1] == 22]
        if supported:
            if not pushes:
                print(f"FAIL {item}: 没有 4/22 推送")
                ok = False
            else:
                body = pushes[-1][2]
                count = struct.unpack_from("<H", body, 4)[0]
                if body[:4] != items.PUSH_HEAD or body[-1:] != b"\x01":
                    print(f"FAIL {item}: 4/22 头尾不对 {body[:6].hex()}…{body[-2:].hex()}")
                    ok = False
                if count != expect:
                    print(f"FAIL {item}: 4/22 元素数 {count} != {expect}")
                    ok = False
        elif pushes:
            print(f"FAIL {item}: 不支持类别不应推送")
            ok = False
        conn.pushes.clear()
        print(("PASS " if ok else "FAIL ") + item)
        failed += 0 if ok else 1

    inventory.clear(userid)
    print(f"{len(cases) - failed}/{len(cases)} 通过")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
