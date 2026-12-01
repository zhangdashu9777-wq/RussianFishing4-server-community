"""离线模拟 17/5（更换竿梢）的完整链路。

协议依据（逆向 GameAssembly.dll，不靠猜）：

* `bbpmdcodcee.ligapekkdgg`（RVA 0x6027f0）发 main=17 sub=5，参数
  `[容器枚举(int), 竿 guid, 竿梢 systemId(string)]`；
* 调用方 `RUIDetailQuivertipsTableItemView.ajjkefoioko`（RVA 0x139e8e0）
  先比较列表项 systemId 与竿 DTO 的 `kjphlnnlflh`，不同才发请求；
* 成功回调 `fokpjamlppe.obikicfffbe`（RVA 0x139ee90）只弹提示，页面靠
  800 回执里的竿元素刷新。

所以服务端必须：记住每根竿的竿梢 systemId，800 回执带 touch 过的 157
元素，之后 4/5 详情 / 4/22 补推都写回 `kjphlnnlflh`。

不连游戏、不发包；测试账号 999999998 的记录用完即删。
"""

from __future__ import annotations

import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4proto import phoenix as px  # noqa: E402
from rf4server import dtomodel, items  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import inventory, rigs  # noqa: E402

USERID = 999999998
ROD_ID = "feeder_10048_FD390"      # syberia 飞德竿，出厂竿梢 syb_quiv_1.0
TIP_ID = "kam_quiv_0.5"            # 类别 56（def 8367）
BAD_TIP = "spin_5820"              # 类别 6，不是竿梢

lay = items.layouts()


def decode_reply(payload: bytes) -> list[dict]:
    """把 800 回执里的两个物品数组拆成元素列表。"""
    tid = struct.unpack_from("<I", payload, 1)[0]
    assert tid == 800, tid
    pos = 5
    out: list[dict] = []
    for _ in range(2):
        mark = payload[pos]
        if mark == 0:
            pos += 1
            continue
        _k, arr, pos = dtomodel.decode_value(lay, payload, pos)
        out.extend(arr["items"])
    return out


def request_175(rod: bytes, tip: str) -> bytes:
    """拼出客户端 17/5 的 payload（含固定请求前缀）。"""
    tip_raw = tip.encode()
    args = (bytes((3, 0))            # count=3, flag=0
            + b"\x10" + struct.pack("<I", 0)     # [0] 容器枚举
            + b"\x0c" + rod                       # [1] 竿 guid
            + b"\x14" + bytes((len(tip_raw),)) + tip_raw  # [2] 竿梢 systemId
            + b"\x00")
    return px.REQUEST_PREFIX + args


def rod_element(h: Handlers, sess: PlayerSession, guid: bytes) -> bytes:
    el = h._element_for_guid(sess, guid)
    assert el is not None and items.is_rod(el), "找不到鱼竿元素"
    return el


def tip_of(el: bytes) -> str | None:
    fields, _end = dtomodel.decode_body(lay, items.ROD_TYPE, el, 5)
    return fields.get("kjphlnnlflh")


def main() -> None:
    inventory.clear(USERID)
    sess = PlayerSession("test-tip", USERID, "tester", 1)
    guid, _count = inventory.add_purchase(USERID, ROD_ID)
    try:
        h = Handlers(Templates())

        # 0) 出厂竿梢来自 data/rod_tips.json
        before = tip_of(rod_element(h, sess, guid))
        print("出厂竿梢", before)
        assert before == items.rod_tip(ROD_ID), before

        # 1) 正常换竿梢：kam_quiv_0.5（与 packets.log 里真实请求一致）
        reply = h.handle("17/5", request_175(guid, TIP_ID), sess)
        elements = decode_reply(reply)
        rods = [el for el in elements if el["type"] == items.ROD_TYPE]
        print("17/5 回执元素类型", [el["type"] for el in elements])
        assert rods, "800 回执里没有竿元素"
        got = rods[0]["fields"].get("kjphlnnlflh")
        print("回执竿梢", got)
        assert got == TIP_ID, got

        state = rigs.load(USERID, guid)
        print("持久化状态", {k: v for k, v in state.items() if k != "comps"})
        assert state and state.get("tip") == TIP_ID, state

        # 2) 4/5 详情 / 4/22 补推走同一个 _element_for_guid，必须仍是新竿梢
        again = tip_of(rod_element(h, sess, guid))
        print("再次下发竿梢", again)
        assert again == TIP_ID, again

        # 3) 非竿梢物品（类别 6 卷线器）被拒绝，状态不变
        reply = h.handle("17/5", request_175(guid, BAD_TIP), sess)
        assert tip_of(rod_element(h, sess, guid)) == TIP_ID
        assert rigs.load(USERID, guid)["tip"] == TIP_ID
        assert decode_reply(reply) == [], "拒绝时不应带物品元素"

        # 4) 未知 systemId 被拒绝
        h.handle("17/5", request_175(guid, "no_such_tip"), sess)
        assert rigs.load(USERID, guid)["tip"] == TIP_ID

        # 5) 不是本账号的竿：不改任何状态、回空 800
        ghost = bytes.fromhex("00112233445566778899aabbccddeeff")
        reply = h.handle("17/5", request_175(ghost, TIP_ID), sess)
        assert reply == b"\x01\x20\x03\x00\x00\x00\x00\x00", reply.hex()

        # 6) 原生设置持久化，回空 800，避免触发在水中的钓组重建。
        for cmd, field, value in (("17/14", "cneblbfjidi", 29),
                                  ("17/15", "mbkplnbfajf", 49)):
            reply = h.handle(cmd, px.REQUEST_PREFIX + bytes.fromhex(
                "0200" + "0c" + guid.hex() + "10" + value.to_bytes(4, "little").hex() + "01"), sess)
            assert reply == b"\x01\x20\x03\x00\x00\x00\x00\x00", (cmd, reply.hex())
            assert rigs.load(USERID, guid)["settings"][field] == value

        print("OK")
    finally:
        rigs.delete(USERID, guid)
        inventory.clear(USERID)


if __name__ == "__main__":
    main()
