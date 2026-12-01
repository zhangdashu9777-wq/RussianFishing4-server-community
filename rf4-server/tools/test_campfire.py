"""3/11 篝火点火的离线回归：扣 1 木柴 + 1 火柴、802 编码、重复请求不重复扣。"""
from __future__ import annotations

import struct
import sys
import time

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory

TEST_USER = 9999998


def count_of(userid: int, guid: bytes) -> int:
    row = inventory.find_by_guid(userid, guid)
    return int(row["count"]) if row is not None else 0


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-3-11", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)

    wood_guid, _ = inventory.add_purchase(
        TEST_USER, "woodstack", 0, stackable=True, qty=3)
    match_guid, _ = inventory.add_purchase(
        TEST_USER, "matches", 0, stackable=True, qty=5)
    assert count_of(TEST_USER, wood_guid) == 3
    assert count_of(TEST_USER, match_guid) == 5

    # 第一次点火：802 + 远期截止时间 + 两个扣减后的物品元素
    resp = h._ignite_campfire(sess)
    assert resp[:5] == b"\x01\x22\x03\x00\x00", resp[:8].hex()
    deadline = struct.unpack_from("<i", resp, 5)[0]
    now_minutes = int((time.time() + 62135596800) * 10_000_000
                      * 1.6666666666666667e-09)
    assert now_minutes < deadline <= now_minutes + 130, (now_minutes, deadline)
    assert count_of(TEST_USER, wood_guid) == 2
    assert count_of(TEST_USER, match_guid) == 4
    # iingicaldbk 数组：03 02 "61" u16 count + 元素
    assert b"\x03\x02\x36\x31\x02\x00" in resp, resp[9:20].hex()
    assert wood_guid in resp and match_guid in resp

    # 10 秒内的重复 3/11（RTCP 重传）：只回截止时间，不再扣
    resp2 = h._ignite_campfire(sess)
    assert resp2[:5] == b"\x01\x22\x03\x00\x00", resp2[:8].hex()
    assert count_of(TEST_USER, wood_guid) == 2
    assert count_of(TEST_USER, match_guid) == 4

    # 超过幂等窗口（重登后重新点火）：必须再扣 1 木柴 + 1 火柴
    ts, dl = h._campfire_lit[TEST_USER]
    h._campfire_lit[TEST_USER] = (ts - 11, dl)
    resp2b = h._ignite_campfire(sess)
    assert resp2b[:5] == b"\x01\x22\x03\x00\x00", resp2b[:8].hex()
    assert count_of(TEST_USER, wood_guid) == 1
    assert count_of(TEST_USER, match_guid) == 3

    # 材料不足（没有木柴）时 deadline=0，客户端不点火
    inventory.consume(TEST_USER, wood_guid, 1)
    h2 = Handlers(Templates())
    resp3 = h2._ignite_campfire(sess)
    assert resp3[:5] == b"\x01\x22\x03\x00\x00", resp3[:8].hex()
    assert struct.unpack_from("<i", resp3, 5)[0] == 0
    assert count_of(TEST_USER, match_guid) == 3

    inventory.clear(TEST_USER)
    print("3/11 篝火回归通过：扣减、802 编码、重传幂等、超窗重扣、材料不足均正确")


if __name__ == "__main__":
    main()
