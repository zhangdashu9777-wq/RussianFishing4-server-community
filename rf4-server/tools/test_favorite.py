"""4/9 背包操作（“我的最爱”收藏切换）的离线回归。

客户端点右键菜单的“我的最爱”时发 4/9：
    (容器=0, 操作=1, 目标状态=0, guid[])
服务端以前只回空 800，所以星标永远不变。物品 DTO 的 `dbgaheblmei`
（+0x5c，枚举 pfapfdlnfbj）bit0 就是收藏位，样例里可能带着官服玩家的
收藏状态，必须按 guid 独立覆盖。

离线验证（不需要启动游戏）：
    python tools/test_favorite.py
"""

from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory

TEST_USER = 9999993
ITEM = "spin_5274"  # 官服样例里 dbgaheblmei = 1（收藏），正好用来验证清位


def pack_op(container: int, op: int, target: int, guids: list[bytes]) -> bytes:
    body = (b"\x04\x00"
            + b"\x0d" + struct.pack("<i", container)
            + b"\x0d" + struct.pack("<i", op)
            + b"\x0d" + struct.pack("<i", target)
            + b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
            + b"\xdf\x00")
    return body


def element_of(resp: bytes, tid: int, guid: bytes) -> dict | None:
    from rf4server import dtomodel

    marker = b"\x01" + struct.pack("<I", tid)
    pos = resp.find(marker)
    while pos >= 0:
        try:
            fields, _end = dtomodel.decode_body(items.layouts(), tid, resp,
                                                pos + 5)
        except Exception:  # noqa: BLE001
            pos = resp.find(marker, pos + 1)
            continue
        if bytes(fields.get(dtomodel.FIELD_GUID) or b"") == bytes(guid):
            return fields
        pos = resp.find(marker, pos + 1)
    return None


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-fav", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)

    guid, _n = inventory.add_purchase(TEST_USER, ITEM, 0)

    # 新物品默认不继承样例的收藏位（spin_5274 样例是 1）
    el = items.build_element(ITEM, guid)
    f, _e = __import__("rf4server.dtomodel", fromlist=["x"]).decode_body(
        items.layouts(), 149, el, 5)
    assert int(f.get(items.FIELD_FAVORITE) or 0) & 1 == 0, \
        f.get(items.FIELD_FAVORITE)

    # 第一次点“我的最爱”：收藏
    resp = h._pack_op(sess, pack_op(0, 1, 0, [guid]))
    assert resp[:5] == b"\x01\x20\x03\x00\x00", resp[:8].hex()
    assert inventory.favorite(TEST_USER, guid) is True
    fields = element_of(resp, 149, guid)
    assert fields is not None, "800 回执里应带更新后的物品元素"
    assert int(fields.get(items.FIELD_FAVORITE) or 0) & 1 == 1, \
        fields.get(items.FIELD_FAVORITE)

    # 再点一次：取消
    resp2 = h._pack_op(sess, pack_op(0, 1, 0, [guid]))
    assert inventory.favorite(TEST_USER, guid) is False
    fields2 = element_of(resp2, 149, guid)
    assert fields2 is not None
    assert int(fields2.get(items.FIELD_FAVORITE) or 0) & 1 == 0, \
        fields2.get(items.FIELD_FAVORITE)

    # 4/5 重建路径也按记录走
    inventory.set_favorite(TEST_USER, guid, True)
    el5 = h._element_for_guid(sess, guid)
    f5, _e5 = __import__("rf4server.dtomodel", fromlist=["x"]).decode_body(
        items.layouts(), 149, el5, 5)
    assert int(f5.get(items.FIELD_FAVORITE) or 0) & 1 == 1

    inventory.clear(TEST_USER)
    print("4/9 收藏回归通过：切换/持久化/800 元素/4-5 重建")


if __name__ == "__main__":
    main()
