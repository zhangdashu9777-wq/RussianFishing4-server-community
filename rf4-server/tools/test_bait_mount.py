"""鱼饵安装方式（bait mount）离线回归。

背景（逆向结论，见 data/rig_mounts.json 的 _comment）：
* 鱼竿 157 的钓组对象 153 里，`fihgclhkkci`(+0x10) = 当前安装方式，
  `cfdddmphebg`(+0x40) = 可用安装方式位掩码；
* 客户端 `RUIBaitMountTypesExplorerPanel` 打开鱼饵详情页的「安装方式」
  列表时，按当前钓组 DTO 的掩码过滤，**掩码 0 → 列表为空**，表现成
  「无法选择安装方式、也无法安装鱼饵」；
* 服务端此前只改钓组类型名/枚举，掩码沿用骨架（手杆 rig_FloatSimple 的
  0），鲤鱼系列钓组全部命中该 bug。

覆盖：
1. 各钓组类型下发的 (mount, mask) 与 rig_mounts.json 一致；
2. 官服真值：rig 24 = 0x20/0x3E，rig 26 = 0x1000/0xFC00，rig 32 = 0x400/0xFC00；
3. 玩家选择的 mount 能写回并往返（read_rig → apply_rig）；
4. 非法 mount（不在掩码内）回落默认值；
5. 17/6 请求解析（Phoenix typed args：[容器, 竿 guid, mount]）；
6. rigs.save/load 持久化 mount（临时数据库，不动 accounts.db）。

用法：python tools/test_bait_mount.py
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import dtomodel, items  # noqa: E402
from rf4server.handlers import parse_typed_args  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  OK   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def rig_fields(element: bytes) -> dict:
    lay = items.layouts()
    fields, _end = dtomodel.decode_body(lay, items.ROD_TYPE, element, 5)
    for f in lay.get(items.ROD_TYPE)["fields"]:
        if f["ctype"] == items.RIG_OBJECT_CTYPE:
            return (fields.get(f["name"]) or {}).get("fields") or {}
    return {}


def build(sid: str, state: dict | None = None) -> dict:
    guid = bytes(range(16))
    el = items.build_element(sid, guid, keep_nested=True)
    if state is not None:
        el = items.apply_rig(el, state) or el
    return rig_fields(el)


def main() -> None:
    print("1) 骨架/默认钓组下发的安装方式")
    # carp_10131_360 的 def 没有官服样例，rig 骨架来自手杆（原本 mask=0）。
    hair = build("carp_10131_360")
    check("鲤鱼竿默认 rig_BottomHair", hair.get("nhjofmmmngl") == "rig_BottomHair",
          str(hair.get("nhjofmmmngl")))
    check("rig 24 当前安装方式 = 0x20（官服真值）", hair.get("fihgclhkkci") == 0x20,
          hex(hair.get("fihgclhkkci") or 0))
    check("rig 24 可用掩码 = 0x3E（官服真值）", hair.get("cfdddmphebg") == 0x3E,
          hex(hair.get("cfdddmphebg") or 0))

    feeder = build("feeder_10128_FD420")
    check("飞德竿默认 rig_BottomPopup", feeder.get("nhjofmmmngl") == "rig_BottomPopup",
          str(feeder.get("nhjofmmmngl")))
    check("rig 26 当前安装方式 = 0x1000（官服真值）",
          feeder.get("fihgclhkkci") == 0x1000, hex(feeder.get("fihgclhkkci") or 0))
    check("rig 26 可用掩码 = 0xFC00（官服真值）",
          feeder.get("cfdddmphebg") == 0xFC00, hex(feeder.get("cfdddmphebg") or 0))

    print("2) 用户在 UI 里切钓组类型（17/1）后的结果")
    cases = {
        25: ("rig_BottomSnowman", 0x40, 0x3C0),
        27: ("rig_BottomHingedStiff", 0x400, 0xFC00),
        28: ("rig_BottomChod", 0x400, 0xFC00),
        29: ("rig_BottomMaggot", 0x10000, 0x70000),
        32: ("rig_BottomMethodPopUp", 0x400, 0xFC00),
        16: ("rig_BottomMethod", 0x20, 0x3E),
        34: ("rig_BottomFixedZigRig", 0x80000, 0x380000),
    }
    for rid, (name, default, mask) in cases.items():
        rf = build("carp_10131_360", {"type": rid, "name": name, "comps": []})
        check(f"{rid} {name} 名称/当前值/掩码",
              rf.get("nhjofmmmngl") == name
              and rf.get("fihgclhkkci") == default
              and rf.get("cfdddmphebg") == mask,
              f"{rf.get('nhjofmmmngl')} {hex(rf.get('fihgclhkkci') or 0)} "
              f"{hex(rf.get('cfdddmphebg') or 0)}")

    print("3) 玩家选择安装方式（17/6）后写回")
    state = {"type": 24, "name": "rig_BottomHair", "comps": [], "mount": 0x10}
    rf = build("carp_10131_360", state)
    check("选了 0x10 就下发 0x10", rf.get("fihgclhkkci") == 0x10,
          hex(rf.get("fihgclhkkci") or 0))
    check("掩码保持不变", rf.get("cfdddmphebg") == 0x3E)

    state = {"type": 24, "name": "rig_BottomHair", "comps": [], "mount": 0x1000}
    rf = build("carp_10131_360", state)
    check("popup 的 0x1000 对发丝钓组非法 → 回落 0x20",
          rf.get("fihgclhkkci") == 0x20, hex(rf.get("fihgclhkkci") or 0))

    # read_rig 往返：apply 后能读回同一个 mount
    guid = bytes(range(16))
    el = items.build_element("carp_10131_360", guid, keep_nested=True)
    el = items.apply_rig(el, {"type": 24, "name": "rig_BottomHair",
                              "comps": [], "mount": 0x8}) or el
    back = items.read_rig(el)
    check("read_rig 读回 mount 0x8", (back or {}).get("mount") == 0x8,
          repr((back or {}).get("mount")))

    print("4) 掩码判断")
    check("24 接受 0x2/0x20", items.mount_allowed(24, 0x2) and items.mount_allowed(24, 0x20))
    check("24 拒绝 0x40/0x1000",
          not items.mount_allowed(24, 0x40) and not items.mount_allowed(24, 0x1000))
    check("34 接受 0x200000", items.mount_allowed(34, 0x200000))
    check("34 拒绝蛆的 0x10000", not items.mount_allowed(34, 0x10000))
    check("未配置的钓组拒绝任何值", not items.mount_allowed(1, 0x2))

    print("5) 17/6 请求解析（Phoenix typed args）")
    rod = bytes.fromhex("aabbccddeeff00112233445566778899")
    # 03 00 = 3 个参数；10 i32 容器；0c guid；10 i32 mount；00 = 尾
    args = (b"\x03\x00" + b"\x10" + struct.pack("<i", 0)
            + b"\x0c" + rod + b"\x10" + struct.pack("<i", 0x20) + b"\x00")
    params = parse_typed_args(args)
    check("解析出 3 个参数", len(params) == 3, str(params))
    check("容器/竿 guid/mount 位置正确",
          params[0] == 0 and params[1] == rod and params[2] == 0x20,
          str([params[0], getattr(params[1], "hex", lambda: params[1])(), params[2]]))

    print("6) 持久化（临时数据库）")
    from rf4state import rigs

    old_db = rigs.DB
    tmp = tempfile.mkdtemp(prefix="rf4rig")
    try:
        rigs.DB = os.path.join(tmp, "rigs.db")
        g = bytes.fromhex("00112233445566778899aabbccddeeff")
        rigs.save(7, g, {"type": 28, "name": "rig_BottomChod",
                         "comps": [], "mount": 0x800})
        got = rigs.load(7, g)
        check("mount 存进 extra 并能读回", (got or {}).get("mount") == 0x800,
              repr((got or {}).get("mount")))
        check("类型/名称不受影响",
              (got or {}).get("type") == 28 and (got or {}).get("name") == "rig_BottomChod")
        # 切换钓组类型时 handlers 会 pop mount；模拟同一根竿重存无 mount
        rigs.save(7, g, {"type": 24, "name": "rig_BottomHair", "comps": []})
        got = rigs.load(7, g)
        check("重存无 mount 时不会残留旧值", (got or {}).get("mount") is None,
              repr((got or {}).get("mount")))
        check("rig_guids 不会把 mount 当 guid",
              all(len(x) == 16 for x in items.rig_guids(got)))
    finally:
        rigs.DB = old_db

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        raise SystemExit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
