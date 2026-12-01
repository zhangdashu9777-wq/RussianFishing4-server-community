"""杆架咬钩信号器（cfpajgilkng）回归测试。

真值来源：2026-11-02 官服抓包 call_id=55 的 22/2 购买 rod_pod_03al 响应，
服务端下发的元素是

    01 ec 2c 00 00 | 00 00 00 00              miecmmbpolk = 0
    03 03 "369" 03 00                          cfpajgilkng，3 个槽
      01 ee 2c 00 00 | 01 01 08 00 00 80 3f    启用 / 类型1(绿) / 型号8(声音9)
      01 ee 2c 00 00 | 01 00 09 00 00 80 3f    启用 / 类型0(蓝) / 型号9(声音10)
      01 ee 2c 00 00 | 01 02 0a 00 00 80 3f    启用 / 类型2(红) / 型号10(声音11)

覆盖：
  1. RDIII AL 元素带 "369" 数组、3 个槽、逐槽值正确、miecmmbpolk=0；
  2. SFR-123 保持 cfpajgilkng = null（它本来就没有信号器）；
  3. 4/8 对杆架回 800，`pbhkmflbgfb` 里是带数组的完整元素
     （不是空 800 —— 空回执会让详情页面板空白）。

不连游戏，测试账号用完即删。
"""

from __future__ import annotations

import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import dtomodel, items  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import inventory  # noqa: E402

USERID = 999999998
lay = items.layouts()


def alarm_slots(element: bytes) -> tuple[int, str | None, list[dict]]:
    """解出 (miecmmbpolk, 数组名, 槽位列表)，没有数组时返回空列表。"""
    fields, _ = dtomodel.decode_body(lay, items.ROD_POD_TYPE, element, 5)
    polk = fields.get("miecmmbpolk")
    arr = fields.get("cfpajgilkng")
    if not isinstance(arr, dict):
        return polk, None, []
    slots = []
    for it in arr.get("items") or []:
        f = it["fields"]
        slots.append({
            "type": it["type"],
            "enabled": f["oflchepcjak"],
            "kind": f["dnnmfodkgac"],
            "model": f["lfadcphlpdi"],
            "sens": f["knpbnppndcc"],
        })
    return polk, arr.get("name"), slots


def decode_800(payload: bytes) -> list[dict]:
    tid = struct.unpack_from("<I", payload, 1)[0]
    assert tid == 800, "回执网络类型 %d != 800" % tid
    pos = 5
    out = []
    for _ in range(2):
        if payload[pos] == 0:
            pos += 1
            continue
        _k, arr, pos = dtomodel.decode_value(lay, payload, pos)
        out.extend(arr["items"])
    return out


RDIII_SERIES = [
    "rod_pod_03al",  # RDIII AL
    "rod_pod_03b",   # RDIII BLK
    "rod_pod_03bm",  # RDIII BM
    "rod_pod_03c",   # RDIII CAM
    "rod_pod_03dg",  # RDIII DG
    "rod_pod_03g",   # RDIII GLD
    "rod_pod_03r",   # RDIII RED
]
WANT_SLOTS = [(1, 8), (0, 9), (2, 10)]


def check_element(element: bytes, tag: str) -> None:
    """逐项校验一个杆架元素（RDIII 系列共用）。"""
    polk, name, slots = alarm_slots(element)
    print("%s 元素 %d 字节：miecmmbpolk=%s 数组=%r 槽数=%d"
          % (tag, len(element), polk, name, len(slots)))
    assert polk == 0, "%s 的 miecmmbpolk 应为 0，实际 %r" % (tag, polk)
    assert name == "369", "%s 数组名应为 \"369\"，实际 %r" % (tag, name)
    assert len(slots) == 3, (tag, slots)
    for i, (s, w) in enumerate(zip(slots, WANT_SLOTS)):
        assert s["type"] == items.ROD_POD_ALARM_TYPE, (tag, i, s)
        assert s["enabled"] is True, (tag, i, s)
        assert (s["kind"], s["model"]) == w, (tag, i, s)
        assert abs(s["sens"] - 1.0) < 1e-6, (tag, i, s)


def main() -> None:
    for row in inventory.list_items(USERID):
        inventory.consume(USERID, bytes(row["guid"]), 999)
    sess = PlayerSession("pod-test", USERID, "podtester", 1)
    h = Handlers(Templates())

    # 1) RDIII 全系列（商店截图：7 个型号全部「3 个」信号器）
    guids = {}
    for sid in RDIII_SERIES:
        guid, _ = inventory.add_purchase(USERID, sid, 0)
        guids[sid] = bytes(guid)
        check_element(h._element_for_guid(sess, bytes(guid), touch=False), sid)
    guid = guids["rod_pod_03al"]

    # 2) SFR-123：没有信号器，数组必须是 null
    sfr_guid, _ = inventory.add_purchase(USERID, "rod_pod", 0)
    sfr_el = h._element_for_guid(sess, bytes(sfr_guid), touch=False)
    sfr_polk, sfr_name, sfr_slots = alarm_slots(sfr_el)
    print("SFR-123 元素 %d 字节：miecmmbpolk=%s 数组=%r 槽数=%d"
          % (len(sfr_el), sfr_polk, sfr_name, len(sfr_slots)))
    assert sfr_name is None and not sfr_slots, "SFR-123 不应下发信号器数组"
    assert sfr_polk == 23, "SFR-123 的 miecmmbpolk 应保持骨架值 23"

    # 3) 4/8 刷新：必须是 800 + 带数组的完整元素
    args = bytes.fromhex("02000d00000000" "0c" + bytes(guid).hex() + "00")
    reply = h._use_item(sess, args)
    elements = decode_800(reply)
    pods = [el for el in elements if el["type"] == items.ROD_POD_TYPE]
    print("4/8 回执：%d 字节，元素 %d 个（杆架 %d 个）"
          % (len(reply), len(elements), len(pods)))
    assert pods, "4/8 回执里没有杆架元素（客户端详情页会空白）"
    # decode_800 返回的已经是解开的元素（type/fields），直接读字段。
    f = pods[0]["fields"]
    arr = f.get("cfpajgilkng")
    slots2 = [it["fields"] for it in (arr.get("items") or [])] if arr else []
    print("  回执里的杆架：miecmmbpolk=%s 数组=%r 槽数=%d"
          % (f.get("miecmmbpolk"), arr.get("name") if arr else None, len(slots2)))
    assert arr is not None and arr.get("name") == "369", arr
    assert len(slots2) == 3, slots2
    assert [s["dnnmfodkgac"] for s in slots2] == [1, 0, 2], slots2
    assert [s["lfadcphlpdi"] for s in slots2] == [8, 9, 10], slots2

    # 4) 22/2 购买回执（804）里的元素也必须带数组（官服就是这样下发的）
    buy = h._purchase_response("rod_pod_03al", bytes(guid), 1, sess=sess, total=100)
    tid = struct.unpack_from("<I", buy, 1)[0]
    print("购买回执 %d 字节，网络类型 %d" % (len(buy), tid))
    assert tid == 804, tid
    bf, _e = dtomodel.decode_body(lay, 804, buy, 5)
    arrb = bf.get("iingicaldbk")
    pods_buy = [el for el in (arrb or {}).get("items") or []
                if el["type"] == items.ROD_POD_TYPE]
    assert pods_buy, "购买回执里没有杆架元素（iingicaldbk）"
    fb = pods_buy[0]["fields"]
    ab = fb.get("cfpajgilkng")
    print("  购买回执里的杆架：miecmmbpolk=%s 数组=%r 槽数=%d"
          % (fb.get("miecmmbpolk"), ab.get("name") if ab else None,
             len((ab or {}).get("items") or [])))
    assert ab is not None and ab.get("name") == "369", ab
    assert len(ab["items"]) == 3, ab

    # 5) 购买后 4/22 首推（build_push_payload）也必须带数组。
    # 这条路径直接用模板骨架，不经过 _finish_element；漏了的话客户端拿到
    # SFR-123 骨架（miecmmbpolk=23、cfpajgilkng=null），信号器面板空白。
    push = items.build_push_payload("rod_pod_03al", bytes(guid))
    assert push is not None, "杆架 4/22 推送 payload 为空"
    pos = len(items.PUSH_HEAD) + 2  # 数组头 + u16 数量
    pf, _pe = dtomodel.decode_body(lay, items.ROD_POD_TYPE, push[pos:], 5)
    ap = pf.get("cfpajgilkng")
    print("4/22 首推里的杆架：miecmmbpolk=%s 数组=%r 槽数=%d"
          % (pf.get("miecmmbpolk"), ap.get("name") if ap else None,
             len((ap or {}).get("items") or [])))
    assert ap is not None and ap.get("name") == "369", "4/22 首推丢失信号器数组"
    assert len(ap["items"]) == 3, ap
    assert pf.get("miecmmbpolk") == 0, pf.get("miecmmbpolk")

    for row in inventory.list_items(USERID):
        inventory.consume(USERID, bytes(row["guid"]), 999)
    print("OK")


if __name__ == "__main__":
    main()
