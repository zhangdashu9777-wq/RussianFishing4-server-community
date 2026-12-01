"""物品构造器回归测试（不需要启动游戏）。

验证：
* 每个商品类别的元素类型 = item_class_types.json 的映射；
* 元素能被同一套布局完整解码，且 guid / 定义下标 / 类型都与输入一致；
* payload 结构 = `03 02 "61" u16(1) 元素 01`；
* 未映射类别返回 None（不发坏数据）。

    python tools/test_item_builder.py
"""

from __future__ import annotations

import os
import struct
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import dtomodel, items  # noqa: E402

CASES = [
    # systemId, 定义下标, 类别, 网络类型
    ("papermap_kirzah_01", 10077, 40, 143),
    ("bloodworm", 661, 27, 100),
    ("orig_20008_14", 10049, 12, 131),
    ("ff_saira_canned", 5705, 26, 128),
    ("spinnerbaits_1118", 14003, 17, 141),
    ("tele_10012_tl16", 15133, 3, 157),
    ("bob_25165", 859, 28, 101),
    ("ef_land_net_2m", 5279, 35, 164),
    # 装备部件（官服 4/22 里作为子对象出现，这里单独成件）
    ("rodblank_ef_premium_60h", 11856, 36, 155),
    ("spin_10005_handle", 13346, 4, 156),
    ("rcs_pro_spin", 11002, 5, 159),
    ("spin_5069", 13583, 6, 149),
    ("trd_spool_horizon4000", 15504, 8, 151),
    ("trd_fb_sp_18", 15445, 9, 147),
    ("trd_sp_b_ser", 15475, 7, 146),
    ("knobs_trd_sp_horizon", 8617, 34, 148),
    ("trd_reel_oil", 15468, 10, 150),
    ("rgm_trd_horizon4000s", 11433, 52, 610),
    ("mono_15065", 9201, 11, 140),
    ("fc_leader_40048", 5465, 13, 137),
    ("swlock_40053", 14989, 14, 139),
]


def main() -> int:
    items.reload_tables()
    lay = items.layouts()
    failed = 0
    for sid, def_index, item_class, type_id in CASES:
        info = items.item_definition(sid)
        problems = []
        if info is None or info[0] != def_index or info[1] != item_class:
            problems.append(f"定义表 {info} != ({def_index},{item_class})")
        guid = uuid.uuid4().bytes
        element = items.build_element(sid, guid)
        if element is None:
            problems.append("build_element 返回空")
        else:
            got_type = struct.unpack_from("<I", element, 1)[0]
            if got_type != type_id:
                problems.append(f"类型 {got_type} != {type_id}")
            try:
                fields, end = dtomodel.decode_body(lay, got_type, element, 5)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"解码失败 {exc}")
            else:
                if end != len(element):
                    problems.append(f"解码消费 {end} != 元素长度 {len(element)}")
                if fields.get(dtomodel.FIELD_GUID) != guid:
                    problems.append("guid 未写入")
                if fields.get(dtomodel.FIELD_DEF) != def_index:
                    problems.append("定义下标未写入")
                if fields.get(dtomodel.FIELD_LOCATION) is not None:
                    problems.append("位置对象应为空")
            payload = items.build_push_payload(sid, guid)
            # payload 里的嵌套子物品 guid 每次都会重新生成，这里只校验结构
            if (
                payload is None
                or payload[:4] != items.PUSH_HEAD
                or struct.unpack_from("<H", payload, 4)[0] != 1
                or payload[-1:] != b"\x01"
                or struct.unpack_from("<I", payload, 7)[0] != type_id
            ):
                problems.append("4/22 payload 结构不对")
        if items.build_element("__no_such_item__", guid) is not None:
            problems.append("未知 systemId 应返回 None")
        if problems:
            failed += 1
            print(f"FAIL {sid}: " + "; ".join(problems))
        else:
            print(f"PASS {sid}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
