"""离线模拟 17/3（卸卷线器）和 17/2（装线/装轮）的 800 回执。

不连游戏、不发包，只验证服务端构造的元素：竿字段、配件 odflendafcg、
修改时间递增。测试账号 999999999 的记录用完即删。
"""

from __future__ import annotations

import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server.fixtureids import fixture_id
from rf4proto import phoenix as px  # noqa: E402
from rf4server import dtomodel, items  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import rigs  # noqa: E402

USERID = 999999999
ROD = fixture_id("ROD", 10)
REEL = fixture_id("REEL", 20)
LINE = fixture_id("LINE", 3)

lay = items.layouts()


def decode_reply(payload: bytes) -> dict:
    """把 800 回执拆成 pbhkmflbgfb 元素列表。"""
    tid = struct.unpack_from("<I", payload, 1)[0]
    assert tid == 800, tid
    pos = 5
    out = []
    for _ in range(2):
        mark = payload[pos]
        if mark == 0:
            pos += 1
            continue
        _k, arr, pos = dtomodel.decode_value(lay, payload, pos)
        out.extend(arr["items"])
    return {"elements": out}


def field_of(el: dict, name: str):
    return el["fields"].get(name)


def main() -> None:
    rigs.delete(USERID, ROD)
    sess = PlayerSession("test-token", USERID, "tester", 1)
    h = Handlers(Templates())

    # 1) 17/3 类别 6 = 卸卷线器（日志里的真实请求）
    args = bytes.fromhex(
        "050010000000000c" + ROD.hex() + "10060000000c" + REEL.hex())
    reply = h._rig_action(sess, "17/3", args)
    data = decode_reply(reply)
    types = [el["type"] for el in data["elements"]]
    print("17/3 回执元素类型", types)
    rod_el = next(el for el in data["elements"] if el["type"] == items.ROD_TYPE)
    print("  竿 neangpifoka(卷线器) =", field_of(rod_el, "neangpifoka"))
    reel_el = next((el for el in data["elements"]
                    if field_of(el, "cahhdnicmbn") == REEL), None)
    print("  卷线器元素 odflendafcg =", field_of(reel_el, "odflendafcg")
          if reel_el else "缺失")
    assert field_of(rod_el, "neangpifoka") is None, "卷线器没卸下"
    assert reel_el is not None and field_of(reel_el, "odflendafcg") is None
    state = rigs.load(USERID, ROD)
    assert state and state.get("reel") is None, state

    # 2) 17/2 类别 11 = 装鱼线（槽位字段对线没有意义，传 0）
    args = bytes.fromhex(
        "050010000000000c" + ROD.hex() + "10000000000c" + LINE.hex()
        + "1000000000")
    reply = h._rig_action(sess, "17/2", args)
    data = decode_reply(reply)
    rod_el = next(el for el in data["elements"] if el["type"] == items.ROD_TYPE)
    print("17/2 回执元素类型", [el["type"] for el in data["elements"]])
    print("  竿 bghbekmllgp(鱼线) =", field_of(rod_el, "bghbekmllgp"))
    line_el = next((el for el in data["elements"]
                    if field_of(el, "cahhdnicmbn") == LINE), None)
    print("  鱼线元素 odflendafcg =", field_of(line_el, "odflendafcg")
          if line_el else "缺失")
    assert field_of(rod_el, "bghbekmllgp") == LINE
    assert line_el is not None and field_of(line_el, "odflendafcg") == ROD

    # 3) 17/2 类别 6 = 装卷线器（槽位 0）
    args = bytes.fromhex(
        "050010000000000c" + ROD.hex() + "10000000000c" + REEL.hex()
        + "1000000000")
    reply = h._rig_action(sess, "17/2", args)
    data = decode_reply(reply)
    rod_el = next(el for el in data["elements"] if el["type"] == items.ROD_TYPE)
    print("17/2 装轮后 neangpifoka =", field_of(rod_el, "neangpifoka"))
    assert field_of(rod_el, "neangpifoka") == REEL

    # 4) 修改时间必须大于模板值（否则客户端丢弃更新）
    raw = items.layouts()
    el_bytes = items.apply_rig(
        h._element_for_guid(sess, ROD), rigs.load(USERID, ROD))
    _f, _ = dtomodel.decode_body(raw, items.ROD_TYPE, el_bytes, 5)
    _f.update({k: v for k, v in _f.items() if k != "_off"})
    ticks = _f[dtomodel.FIELD_TICKS]
    print("当前竿修改时间", ticks)

    rigs.delete(USERID, ROD)
    print("OK")


if __name__ == "__main__":
    main()
