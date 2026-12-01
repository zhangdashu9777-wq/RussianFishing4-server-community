"""4/7 丢弃的离线回归：走模板背包 guid 与已购物品两条路径。"""
from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server.handlers import Handlers, PlayerSession, parse_guid_array
from rf4server.templates import Templates
from rf4state import inventory

TEST_USER = 9999999


def main() -> None:
    h = Handlers(Templates())
    tpl_map = h._backpack_template_map()
    assert tpl_map, "模板背包为空"
    tpl_guid = next(iter(tpl_map))

    sess = PlayerSession("test-token-4-7", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)

    # 1) 丢弃模板物品
    before_page = h._backpack_page(sess)
    before_used = struct.unpack_from("<I", h._backpack_info(sess), 5)[0]
    args = b"\x02\x00\x0d" + struct.pack("<i", 0) + b"\x06" + struct.pack("<H", 1) + tpl_guid
    assert parse_guid_array(args) == [tpl_guid], parse_guid_array(args)
    resp = h._drop_items(sess, args)
    assert resp[0] == 0x01 and struct.unpack_from("<I", resp, 1)[0] == 800, resp[:8].hex()
    assert tpl_guid in inventory.discarded_guids(TEST_USER)
    after_page = h._backpack_page(sess)
    after_used = struct.unpack_from("<I", h._backpack_info(sess), 5)[0]
    n_before = struct.unpack_from("<H", before_page, 1)[0]
    n_after = struct.unpack_from("<H", after_page, 1)[0]
    assert n_after == n_before - 1, (n_before, n_after)
    assert after_used == before_used - 1, (before_used, after_used)
    # 800 的 iaimladeglm 里应有该 guid
    assert resp.endswith(b"\x06" + struct.pack("<H", 1) + tpl_guid), resp[-20:].hex()

    # 2) 丢弃已购物品（地图，类别 40 有可用模板）
    guid, _ = inventory.add_purchase(TEST_USER, "papermap_kirzah_01", 0, stackable=False)
    args2 = b"\x02\x00\x0d" + struct.pack("<i", 0) + b"\x06" + struct.pack("<H", 1) + guid
    resp2 = h._drop_items(sess, args2)
    assert inventory.find_by_guid(TEST_USER, guid) is None, "已购物品未被删除"
    assert resp2[0] == 0x01 and struct.unpack_from("<I", resp2, 1)[0] == 800
    # 移除数组 pbhkmflbgfb 非空（01 20 03 00 00 之后第二个字段）
    assert resp2[5] == 0x00, "added 应为空"
    assert resp2[6] == 0x03, "removed 数组应存在"

    # 3) 一次丢多件（模板 + 已购）
    g2, _ = inventory.add_purchase(TEST_USER, "papermap_yama_01", 0, stackable=False)
    args3 = (b"\x02\x00\x0d" + struct.pack("<i", 0) + b"\x06" + struct.pack("<H", 2)
             + tpl_guid + g2)
    resp3 = h._drop_items(sess, args3)
    assert resp3.endswith(b"\x06" + struct.pack("<H", 2) + tpl_guid + g2)

    inventory.clear(TEST_USER)
    with inventory.conn() as c:
        c.execute("DELETE FROM discarded WHERE userid=?", (TEST_USER,))
    print("4/7 丢弃回归通过：模板递减、已购入库删除、多 guid 回执正确")


if __name__ == "__main__":
    main()
