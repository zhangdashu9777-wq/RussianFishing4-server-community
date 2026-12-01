"""最后地图记忆的离线回归（2026-10-28）。

客户端登录/退回主菜单再进入时发 `3/18`（进图初始化），随后自动发
`1/14 <默认图>`。服务端在每次 3/18 后标记“下一笔 1/14 是自动进图”：
只有这一笔默认图请求会被替换成账号记录的地图；同一次进图里玩家之后
主动选图（包括选回默认湖）不再干预。

用法：
    python tools/test_last_place.py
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
from rf4state import accounts, places  # noqa: E402

USERID = 9_999_993
LAY = items.layouts()
DEFAULT = "level_001_lake"


def place_args(name: str) -> bytes:
    raw = name.encode()
    out = bytearray((2, 0))
    out.append(0x14)
    out.append(len(raw))
    out += raw
    out.append(0x10)
    out += struct.pack("<i", 0)
    out.append(0)
    return bytes(out)


def map_args(name: str) -> bytes:
    """1/12 地图对象请求：01 00 14 <len> <name> 00。"""
    raw = name.encode()
    return bytes((1, 0, 0x14, len(raw))) + raw + b"\x00"


def map_name_of(payload: bytes) -> str | None:
    fields, _end = dtomodel.decode_body(LAY, 98765, payload, 5)
    obj = fields.get("bocobfhdpba") or {}
    inner = obj.get("fields") or {}
    name = inner.get("nhjofmmmngl")
    return str(name) if name else None


def cleanup() -> None:
    with places.conn() as c:
        c.execute("DELETE FROM last_place WHERE userid=?", (USERID,))


def main() -> None:
    global USERID
    USERID = accounts.create("last-place-regression", level=1)
    # This scenario checks repeated map selection/restoration. Fund its paid
    # trips explicitly; insufficient funds is covered by travel integration tests.
    accounts.set_money(USERID, 100000)
    cleanup()
    h = Handlers(Templates())
    sess = PlayerSession("place-token-1", USERID, "place", 1)

    # 1) 主动选图：按请求返回并记录
    resp = h._enter_place("1/14", place_args("level_019_american_pond"), sess)
    assert resp is not None and map_name_of(resp) == "level_019_american_pond"
    assert places.load(USERID) == "level_019_american_pond"
    print("[ok] 1/14 主动选图：返回请求图并记住")

    # 2) 退回主菜单再进入：3/18 后自动进默认图 → 替换成记录图
    h.handle("3/18", b"", sess)
    resp = h._enter_place("1/14", place_args(DEFAULT), sess)
    assert map_name_of(resp) == "level_019_american_pond", map_name_of(resp)
    assert places.load(USERID) == "level_019_american_pond"
    print("[ok] 3/18 后自动进默认图：替换为上次地图（同连接也生效）")

    # 3) 同一次进图里玩家主动选默认湖：尊重请求并更新记录
    resp = h._enter_place("1/14", place_args(DEFAULT), sess)
    assert map_name_of(resp) == DEFAULT, map_name_of(resp)
    assert places.load(USERID) == DEFAULT
    print("[ok] 同一次进图主动选默认湖：不再替换，记录更新")

    # 4) 再回主菜单进入：3/18 → 默认图 → 替换成记录
    h.handle("3/18", b"", sess)
    resp = h._enter_place("1/14", place_args(DEFAULT), sess)
    assert map_name_of(resp) == DEFAULT  # 记录本来就是默认湖
    h._enter_place("1/14", place_args("level_002_kirzah_river"), sess)
    h.handle("3/18", b"", sess)
    resp = h._enter_place("1/14", place_args(DEFAULT), sess)
    assert map_name_of(resp) == "level_002_kirzah_river", map_name_of(resp)
    print("[ok] 每次重新进入都按最新记录回到上次地图")

    # 5) 1/17 始终按记录（官方“继续”语义）
    resp = h._enter_place("1/17", place_args(DEFAULT), sess)
    assert map_name_of(resp) == "level_002_kirzah_river", map_name_of(resp)
    print("[ok] 1/17 继续：默认图替换为上次地图")

    # 6) 3/2 是个人鱼获统计，空账号没有任何样例鱼获或当前位置。
    raw = h._world_state(sess)
    assert raw is not None and struct.unpack_from("<I", raw, 1)[0] == 321
    f, end = dtomodel.decode_body(LAY, 321, raw, 5)
    assert end == len(raw), (end, len(raw))
    assert f["ipmijfogljh"] == 0
    assert f["aknbobdjjnk"]["items"] == []
    # 7) 无地图记录时，1/13 仍返回默认湖，个人统计保持不变。
    saved = places.load(USERID)
    cleanup()
    assert h._world_state(sess) == raw
    raw = h._level_info(sess)
    f3, end3 = dtomodel.decode_body(LAY, 206, raw, 5)
    assert end3 == len(raw)
    obj = f3.get("bocobfhdpba") or {}
    assert (obj.get("fields") or {}).get("nhjofmmmngl") == DEFAULT,         (obj.get("fields") or {}).get("nhjofmmmngl")
    places.save(USERID, saved)
    print("[ok] 空账号个人统计为空；1/13 无记录时返回默认湖")

    # 8) 1/13 当前地图信息：模板教学图改成账号记录
    raw = h._level_info(sess)
    assert raw is not None
    fields, end = dtomodel.decode_body(LAY, 206, raw, 5)
    assert end == len(raw), (end, len(raw))
    obj = fields.get("bocobfhdpba") or {}
    assert (obj.get("fields") or {}).get("nhjofmmmngl") == "level_002_kirzah_river",         (obj.get("fields") or {}).get("nhjofmmmngl")
    print("[ok] 1/13 当前地图初始化改为账号记录")

    # 9) 地图界面主动选默认湖：3/18 标记还在也不能替换
    #    客户端打开地图列表会把 15~18 张图各拉一次 1/12，这就是"玩家在
    #    选图"的信号。以前这里会把选一图替换成记录图（切图无效的 bug）。
    h._enter_place("1/14", place_args("level_016_yama"), sess)
    assert places.load(USERID) == "level_016_yama"
    h.handle("3/18", b"", sess)                 # 自动进图的标记
    for name in ("level_001_lake", "level_016_yama",
                 "level_002_kirzah_river", "level_003_viiveri_lake"):
        h.handle("1/12", map_args(name), sess)  # 打开地图列表
    resp = h._enter_place("1/14", place_args(DEFAULT), sess)
    assert map_name_of(resp) == DEFAULT, map_name_of(resp)
    assert places.load(USERID) == DEFAULT
    print("[ok] 地图界面选默认湖：按请求进入（不再被替换成记录图）")

    # 10) 只有零星 1/12（进图后加载地图对象）不算选图，自动进图仍替换
    h._enter_place("1/14", place_args("level_016_yama"), sess)
    h.handle("3/18", b"", sess)
    h.handle("1/12", map_args("level_016_yama"), sess)
    resp = h._enter_place("1/14", place_args(DEFAULT), sess)
    assert map_name_of(resp) == "level_016_yama", map_name_of(resp)
    print("[ok] 零星 1/12 不影响自动进图替换")

    cleanup()
    print("全部通过")


if __name__ == "__main__":
    main()
