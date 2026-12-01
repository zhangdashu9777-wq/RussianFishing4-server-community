"""命令处理：把客户端请求映射到响应字节。"""

from __future__ import annotations

import json
import functools
import logging
import math
import os
import random
import re
import struct
import threading
import time
import uuid

from rf4proto import phoenix as px
from rf4proto.wire import RpcError, RpcOperationError
from rf4server import cast_observation
from rf4state import admincontrol
from rf4server import (baitinventory, baitplan, biterandom, bitefish, cardcollection, carddrops, cardprotocol, catchidentity, catchprogress, chat, chatrooms, competitions, craft, datablocks, drinkxp, dtomodel, items,
                       fishing_tours, keepnet, market as fish_market, namedfish, playerrecords, profileawards as award_protocol, qualifications, rankings, reeldrag, reeloil, repair_protocol, skills, sparetackle, stores,
                       travel as map_travel, tension, trophytables, tutorial, vitals, vitals_protocol, weather)
from rf4server.templates import (
    TEMPLATE_TL16_GUID,
    TEMPLATE_TL16_HELD_GUID,
    Templates,
    build_profile,
    inject_happy_hour,
    replace_guid,
)
from rf4state import (
    baitkinds,
    accounts,
    cafe,
    carddrops as card_state,
    cardstorage,
    catchrecords,
    chatrooms as room_state,
    corf,
    dbutil,
    equipment,
    fishing_tours as tour_state,
    inventory,
    itemstats,
    linebreak,
    partoverride,
    places,
    playerrecords as record_state,
    playerstats,
    profileawards as award_state,
    progression,
    qualificationawards,
    rankings as ranking_state,
    recordnotifications,
    rigs,
    skillpoints,
    specimens,
    boattickets,
    skills as skill_state,
    travel as travel_state,
    wear,
    vitals as vital_state,
)

log = logging.getLogger("realtime")


def _serialize_bite(fn):
    @functools.wraps(fn)
    def call(self, *args, **kwargs):
        lock = self.__dict__.setdefault("_bait_schedule_lock", threading.RLock())
        with lock:
            return fn(self, *args, **kwargs)
    return call

# 4/8（使用/打开）、4/7（丢弃）、15/x（拟饵换钩）、17/x（装备/钓组）的
# 响应都是网络类型 800（pcnefbpgdhl）。反编译客户端处理函数
# `gliafjnnpmk.iiigeliolfd`（RVA 0x1146920）确认了三个字段的真实语义：
#   iingicaldbk  onobdmohahp[]  新增/更新物品（eegjkjenhoe.eiihgcpdpbb）
#   pbhkmflbgfb  onobdmohahp[]  也是新增/更新物品（同一个函数）
#   iaimladeglm  Guid[]         从所有容器移除这些 guid（ndebnoanonb）
# 也就是说**只有 iaimladeglm 会删东西**。往它里面写鱼竿 guid 会让鱼竿
# 从背包消失（重登后 4/4/4/5 又下发回来，表现为“鱼竿不见了，重登又有”）。
USE_ITEM_OK = b"\x01\x20\x03\x00\x00\x00\x00\x00"

# 工作坊原有规则：每个需修部件 100 银工时费 + 损耗比例 × 100 银。
REPAIR_WORK_CENTS = 10000
# 507 末尾的工时（分钟）。官服 21/2 抓包每条工单都是 2/24/36，写 0 会让
# 客户端把该条目当成「不生产 / 在库房没有」，选择替代品的原件卡片显示
# 缺货文案（2026-11-15 用户反馈）。统一给最小档 2 分钟。
REPAIR_PART_HOURS = 2

# 购买/制作首推 4/22 时必须与 4/5 同源的类别：这些物品会磨损（竿/轮/线/
# 钩/前导），`items.build_push_payload` 的样例骨架带着官服别人的旧耐久和
# 强度。首推用样例值会覆盖 804 回执里的正确元素（新买的轮子显示 0.1~0.6%
# 磨损，工作坊 21/2 又按服务端 1.0 报“零件没有磨损”，重登才一致）。
DURABLE_PUSH_CLASSES = frozenset({3, 6, 11, 12, 13, 15})


def repair_gold(silver_cents: int) -> int:
    """保留旧版金币整数换算；返回钱包/协议单位（百分之一金币）。"""
    if silver_cents <= 0:
        return 0
    return max(1, round(silver_cents / 10000))


def repair_price(cond: float, first: bool = False) -> int:
    """单个部件的维修价（分）。``first`` 表示把 100 银工时费算在这一件上。

    全新部件（损耗 <=0.05%）不收钱，客户端显示「无需更换」。
    """
    loss = max(0.0, 1.0 - float(cond))
    if loss <= 0.0005:
        return 0
    return (REPAIR_WORK_CENTS if first else 0) + int(loss * REPAIR_WORK_CENTS)


# 客户端 17/2 会带目标槽位（第 5 参），槽位不同就是不同的格子——官服
# Marine 钓组里钩 12 同时占 250/1001/1005/1009，拟饵 17 同时占
# 300/325/326/1002…1012，淡水浮漂钓组的鱼饵也有 350/351 两格。
# 因此装配时只清「同一槽位」，同类别的其它格子保留；只有请求里没有
# 槽位（兜底走 items.rig_slot）时才退回「同类别只留一个」。
# MULTI_SLOT_CLASS 保留给无槽位路径：鱼饵本身允许多格。
MULTI_SLOT_CLASS = 27
# 鱼线（类别 11）存在鱼竿 DTO 的 `bghbekmllgp` 字段里，不进钓组组件数组；
# 卷线器（类别 6，网络类型 149）存在 `neangpifoka` 字段里。
# 注意 52 是线轴（卷线器的部件），不是卷线器本身——客户端 17/3 卸轮时
# 传的类别是 6，早期把 52 当卷线器导致“渔轮卸不下来”。
LINK_CLASS_FIELDS = {11: "line"}
LINE_CLASS = 11
REEL_CLASS = 6
# Manual removal preserves the other selected components. Only removing an
# actual hook also releases its bait; line-break loss has a separate path.
HOOK_CLASS = 12
BAIT_CLASS = 27
# 竿梢（quiver tip，类别 56）。17/5 第三参是竿梢**定义**的 systemId
# （kam_quiv_0.5 / wh_quiv_bwood_1.25 …），不是背包物品实例 guid；
# 写入 157 的 `kjphlnnlflh`（str32）。
ROD_TIP_CLASS = 56


def rig_cascade(state: dict, dropped_class: int) -> list[bytes]:
    """Manual removal: detach the requested link; only hooks release bait."""
    removed: list[bytes] = []

    def drop_link(key: str) -> None:
        value = state.get(key)
        if isinstance(value, (bytes, bytearray)) and len(value) == 16:
            removed.append(bytes(value))
        state[key] = None

    def drop_comps(predicate) -> None:
        kept = []
        for comp in state.get("comps") or []:
            if predicate(int(comp[0])):
                removed.append(bytes(comp[1]))
            else:
                kept.append(comp)
        state["comps"] = kept

    if int(dropped_class) == REEL_CLASS:
        drop_link("reel")
    elif int(dropped_class) == LINE_CLASS:
        drop_link("line")
    elif int(dropped_class) == HOOK_CLASS:
        drop_comps(lambda cls: cls == BAIT_CLASS)
    return removed


# 技能页卡片右下角“返点”按钮的单次金币消耗（界面显示 5 金币）。
# accounts.gold 的单位是“金币的百分之一”（3/1 里 999971 显示为 9,999.71），
# 所以实际扣 5 × 100 = 500。
SKILL_RESET_GOLD = int(os.environ.get("RF4_SKILL_RESET_GOLD", "5"))
# 3/11 点火响应的截止时间。`CampFireWatchDog.fcejfcaafpe` 用
# `DateTime.UtcNow.Ticks * 1.6667e-9`（等于 .NET 分钟数）与它比较，
# 小于当前值就熄火；早先写 0x7FFFFFFF（≈4085 年）等于火永不灭，客户端
# 重登后仍认为火着着，不再发 3/11，表现为“点火不消耗材料”。
CAMPFIRE_BURN_MINUTES = int(os.environ.get("RF4_CAMPFIRE_BURN_MINUTES", "120"))
# 不可堆叠产物（拟饵）单次制作最多生成的独立实例数。每个都要一条 4/22，
# 太多会把客户端卡住；用户要求单次最多 15 个（进度再高也只发 15 件）。
CRAFT_MAX_BATCH = int(os.environ.get("RF4_CRAFT_MAX_BATCH", "15"))
# 制作饵鱼（craft_bait_livefish_*）单次最多 50 条（用户要求），其它制作不受影响。
BAIT_LIVE_MAX_BATCH = int(os.environ.get("RF4_BAIT_LIVE_MAX_BATCH", "50"))
# 同一次点火的重传幂等窗口（秒）。客户端只在未点火时发 3/11，重传时
# 要回同一个截止时间，否则倒计时会跳。
CAMPFIRE_DEDUP_SECONDS = 10.0
# .NET DateTime 的 Unix 纪元偏移（秒）与 tick 频率。
DOTNET_EPOCH_SECONDS = 62135596800
DOTNET_MINUTE_FACTOR = 1.6666666666666667e-09


def campfire_deadline(minutes: int | None = None) -> int:
    """当前时间 + 燃烧时长，单位是客户端比较用的 .NET 分钟数。"""
    mins = CAMPFIRE_BURN_MINUTES if minutes is None else minutes
    ticks = (time.time() + DOTNET_EPOCH_SECONDS) * 10_000_000
    return int(ticks * DOTNET_MINUTE_FACTOR + mins)


def _item_array(elements: list[bytes]) -> bytes:
    """800 里的 onobdmohahp[] 字段：03 02 "61" u16 count 元素…"""
    return b"\x03\x02\x36\x31" + struct.pack("<H", len(elements)) + b"".join(elements)


def use_item_ok(remove_guid: bytes | None = None,
                added: list[bytes] | None = None,
                removed: list[bytes] | None = None,
                remove_guids: list[bytes] | None = None) -> bytes:
    """构造 800 回执。

    ``added`` 进 ``iingicaldbk``（新增/更新物品），``removed`` 进
    ``pbhkmflbgfb``（同样是新增/更新，客户端对两个数组走同一个
    `eiihgcpdpbb`）。真正让卡片消失的是 ``iaimladeglm`` 里的 guid
    （客户端 `ndebnoanonb(guid[])` 会把它们从所有容器摘掉）。
    """
    body = b"\x01\x20\x03\x00\x00"
    body += _item_array(added) if added else b"\x00"
    body += _item_array(removed) if removed else b"\x00"
    guids = list(remove_guids or [])
    if remove_guid is not None:
        guids.insert(0, remove_guid)
    if guids:
        body += b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
    else:
        body += b"\x00"
    return body


def campfire_ok(deadline: int, *, added: list[bytes] | None = None,
                removed: list[bytes] | None = None,
                remove_guids: list[bytes] | None = None) -> bytes:
    """构造 3/11 篝火响应（网络类型 802，`gdalkjnfiep`）。

    反编译确认 `gdalkjnfiep` 继承 `pcnefbpgdhl`（=800），只多一个 int32
    字段（`CampFire.<>c__DisplayClass*.odokigbjmgj` 把它转成 float 传给
    `CampFireWatchDog.fcejfcaafpe(deadline, true)`，小于当前时间就不点火）。
    字段顺序由序列化器 `ihaaofcmopp.cmjcbaheigb` 决定：先 i32 截止时间，
    再 iingicaldbk / pbhkmflbgfb / iaimladeglm（与 800 完全一致）。
    """
    body = b"\x01\x22\x03\x00\x00" + struct.pack("<i", deadline)
    body += _item_array(added) if added else b"\x00"
    body += _item_array(removed) if removed else b"\x00"
    guids = list(remove_guids or [])
    if guids:
        body += b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
    else:
        body += b"\x00"
    return body


def parse_typed_args(args: bytes) -> list:
    """解析请求参数列表：u8 count, u8 flag, count×(u8 类型 + 值)。

    类型标记（与 rf4proto.phoenix 的编码一致）：
    0x00 null、0x0c guid16、0x0d/0x10/0x13 i32/u32、0x11 int64（固定 8
    字节小端；22/2 总价、22/6 时间戳实测如此，响应里的“u8 长度 + 变长
    整数”写法不适用于请求）、0x14 str8、0x0e/0x0f bool。
    """
    if not args:
        return []
    count = args[0]
    pos = 2
    out: list = []
    for _ in range(count):
        if pos >= len(args):
            break
        marker = args[pos]
        pos += 1
        if marker == 0x0C:
            if pos + 16 > len(args):
                break
            out.append(bytes(args[pos : pos + 16]))
            pos += 16
        elif marker in (0x0D, 0x10, 0x13):
            if pos + 4 > len(args):
                break
            out.append(struct.unpack_from("<i", args, pos)[0])
            pos += 4
        elif marker == 0x11:
            # 请求里的 0x11 是固定 8 字节小端 int64（见函数 docstring）。
            if pos + 8 > len(args):
                break
            out.append(struct.unpack_from("<q", args, pos)[0])
            pos += 8
        elif marker == 0x14:
            if pos >= len(args):
                break
            length = args[pos]
            pos += 1
            if pos + length > len(args):
                return []
            out.append(args[pos : pos + length].decode("utf-8", "replace"))
            pos += length
        elif marker == 0x0E:
            out.append(True)
        elif marker == 0x0F:
            out.append(False)
        elif marker == 0x00:
            out.append(None)
        else:
            break
    return out

def parse_pack_op(args: bytes) -> tuple[list[int], list[bytes]]:
    """解析 4/9 背包操作参数（i32 若干 + guid 数组）。

    实测点“我的最爱”时的 args（37 字节）::

        04 00                          count=4, flag=0
        0d 00000000                    i32 容器（0 = 背包）
        0d 00000001                    i32 操作（1 = 收藏切换）
        0d 00000000                    i32 目标状态（0 = 取消收藏）
        06 0100 <guid16> df00           guid 数组（u16 长度 + 裸 guid16）

    客户端方法 `bbpmdcodcee.amlaccoolch(Guid[], 容器, 枚举, 枚举, cb)`，
    网络顺序是 (容器, 枚举, 枚举, guid[])。
    """
    nums: list[int] = []
    guids: list[bytes] = []
    pos = 2
    while pos < len(args):
        marker = args[pos]
        pos += 1
        if marker in (0x0D, 0x10, 0x13):
            if pos + 4 > len(args):
                break
            nums.append(struct.unpack_from("<i", args, pos)[0])
            pos += 4
        elif marker == 0x06:
            if pos + 2 > len(args):
                break
            count = struct.unpack_from("<H", args, pos)[0]
            pos += 2
            for _ in range(count):
                if pos + 16 > len(args):
                    break
                guids.append(bytes(args[pos:pos + 16]))
                pos += 16
        elif marker == 0x00:
            continue
        else:
            break
    return nums, guids

# full = 地图对象与账号 profile 都替换；map = 只换地图对象；base = 原样模板
PLACE_MODE = os.environ.get("RF4_PLACE_MODE", "full")
# 客户端登录后自动进图时请求的默认地图名。账号有 last_place 记录时，
# 每个连接第一次遇到它就替换成记录图（见 _enter_place）。
DEFAULT_PLACE = places.DEFAULT_PLACE

# 客户端 RTCP 层会校验“响应 call_id 必须等于最早一个未响应的请求”。
# 进图完成时客户端按序发 3/10、1/15、11/2、24/1，前两个不回的话，
# 收到 11/2 的响应就会报 `Нарушение последовательности запросов: 25 => 27`
# 并断线重连（表现为无限“未连接到游戏服务器”）。所以这两个必须回执。
RESPOND_BOOL = {"3/8", "3/10", "1/15"}
NO_RESPONSE = {
    "1/7", "3/9",
    "14/3", "14/7", "14/8",
    "14/9", "14/10", "14/11", "14/12", "17/8", "17/14", "17/15",
}

MAIN_NAMES = {
    "1/1": "version",
    "1/2": "server_time",
    "1/5": "bootstrap_hashes",
    "3/1": "profile",
    "3/16": "rewards",
    "3/17": "trophy_tables",
    "4/1": "inventory_init",
    "4/4": "catalog_page",
    "4/5": "catalog_details",
    "1/13": "level_info",
    "5/1": "world_state",
    "28/1": "qualification_catalogue",
    "28/2": "qualification_progress",
    "1/12": "map_info",
    "1/14": "enter_place",
    "1/17": "enter_place_alt",
}

# 船票（类别 39，网络类型 162）按地图选定义。票的 brand20 与地图一一对应
# （data/item_defs_full.json + 商店 kind=3「码头售票处」的 strings2），
# 后缀 24/48/72/120 是小时数。地图没有对应票定义时用默认 B 类票：
# 客户端只按「票类型 + 地图」筛票，名称/图标差异不影响上船。
TICKET_BY_PLACE = {
    "level_001_lake": "ticket_boat_komar_72",
    "level_003_viiveri_lake": "ticket_boat_vii_72",
    "level_005_volhov": "ticket_boat_volh_72",
    "level_006_ladoga": "ticket_boat_ladoga_72",
    "level_008_sura_river": "ticket_boat_sura_72",
    "level_009_ahtuba": "ticket_boat_ahtuba_72",
    "level_011_ladoga_02": "ticket_boat_ladoga_2_72",
    "level_012_north_sea": "ticket_boat_norw_sea_b_72",
    "level_013_sev_don": "ticket_boat_donetc_72",
    "level_015_tunguska": "ticket_boat_tunguska_72",
    "level_019_american_pond": "ticket_boat_losinoe_72",
    # 琥珀湖只有四轮摩托车租赁点（rentbike_14），卖的是 ticket_quad_carp_*；
    # 船票在这里一律不认，避免拿别的湖的船票直接骑摩托。
    "level_014_carp_lake": "ticket_quad_carp_72",
}
DEFAULT_BOAT_TICKET = "ticket_boat_komar_72"
TICKET_PREFIX = "ticket_boat"
# 类别 39 里按租期计时的普通票：船票 + 琥珀湖四轮摩托车票（ticket_quad_*）。
# 两者都按票面时长折算现实在线时间（1 游戏天 = 1 现实小时），到期从背包
# 移除、要用新票重新激活；船票另加地图票族校验，摩托车票只在租赁点卖。
TICKET_ITEM_PREFIXES = ("ticket_boat", "ticket_quad")
# 3/7 参数里的票类型（= 票定义 ext[1] 的高 32 位，见 items.ticket_type）：
#   1 = B 类船、2 = A 类船/快艇、4 = 四轮摩托车（2026-11-12 实测）。
TICKET_VEHICLE_BOAT_B = 1
TICKET_VEHICLE_BOAT_A = 2
TICKET_VEHICLE_QUAD = 4
# 3/7 没有对应票时回的「占位票」：客户端按 guid 在物品表里查不到 → 弹
# 「在船码头的售票处买租B类船票」。guid 必须固定（同一张票，玩家每按一次
# E 不会在背包里多一张假票），容器写 -1（不在任何容器，不挂到背包）。
PLACEHOLDER_TICKET = "ticket_boat_komar_24"
PLACEHOLDER_TICKET_GUID = uuid.uuid5(
    uuid.NAMESPACE_OID, "rf4/boat-ticket-placeholder").bytes
# 是否在进图时自动给账号发一张船票。客户端打了
# tools/patch_boat_ticket.py 的免票补丁后可以关掉（RF4_AUTO_BOAT_TICKET=0），
# 背包里没有票时 HUD 不会显示「N 天后租船到期」。
AUTO_BOAT_TICKET = os.environ.get("RF4_AUTO_BOAT_TICKET", "1") != "0"


def bite_event_state(args: bytes) -> int | None:
    """14/12 第三个参数 `boekjmipdgb.badpjfpnfkp` 的枚举值。

    完整请求（packets.log 实测）::

        03 03 "524" | 03 00 | 0c <钓组 guid> | 0c <鱼 guid> |
        4d 01 18 00 00 00 <type 24 字段>

    `badpjfpnfkp` 在 DTO 里是**1 字节枚举**（`data/dto_layouts.json`
    type 24，size=1），紧跟其后是 4 个 float、1 个 bool、1 个 i32。
    旧实现按 `<i` 读 4 字节，因为后 3 字节恒为 0 而“碰巧”没出错，
    但状态值本身只用第一个字节。

    实测值（2026-10-30 抓包统计 153 条）：
      * 8 = 客户端成功创建了鱼实体（咬钩成立，杆梢下弯）；
      * 3 = 没能创建鱼（`FishingSet.opmmalbglpl` 不是 2 / 找不到钓组）；
      * 6 = 不是本账号的鱼（`ckpafnjfcbf` 查不到）；
      * 1 = 收线时钓组里没有有效的咬钩对象（空钩/鱼已脱钩），
            字段 1（`fejcgbcmobo`）是 0.0~0.67 的进度值；
      * 5 = 已抛竿但 +0x68 没有咬钩对象时的收线（空钩）。
    **这些状态都不代表“钓到鱼”**，上鱼只看 14/8 的鱼重量与靠岸距离。
    解析不出来时返回 None（按旧逻辑处理）。
    """
    i = args.find(b"\x01\x18\x00\x00\x00")
    if i < 0 or i + 6 > len(args):
        return None
    return args[i + 5]


def fight_snapshot(args: bytes) -> tuple[float, float, float] | None:
    """14/8 搏鱼状态的前三个 float：d0、d1、钩上那条鱼的重量（kg）。

    请求::

        03 03 "524" | 03 00 | 0c <钓组 guid> | 01 15 00 00 00 <type 21 字段>

    序列化器写函数 RVA 0x820ce0 的字段顺序前三个是 `ncppnggkdlj`(+0x38)、
    `jlfnnkjgjka`(+0x28)、+0x00（重量，单位 kg）。实测：

    * 有鱼搏鱼：d0/d1 ≈ 2.0，重量 = 14/14 下发的重量（50.0）；
    * 钩上没鱼：重量 = 0.0（客户端同样每 2 秒发）；
    * 鱼被拉到岸边：d0/d1 掉到 1.0~1.95（收杆前最后一条）。
    """
    i = args.find(b"\x01\x15\x00\x00\x00")
    if i < 0 or len(args) < i + 5 + 12:
        return None
    d0, d1, weight = struct.unpack_from("<3f", args, i + 5)
    return d0, d1, weight


def fight_landed(snap: tuple[float, float, float] | None) -> bool:
    """14/4 收线时判断这一杆是否算钓到鱼。

    **判据只看钩上有没有鱼**：14/8 上报的鱼重量 > `FIGHT_WEIGHT_MIN`。
    距离 d0/d1 不再作为硬条件——客户端把鱼的位置 clamp 在 2.0 附近，
    物理上拉不动的鱼会一直停在 2.0，按「< 1.99 才算到岸边」判定会把
    钩上的鱼判成没到岸（用户反馈「鱼未靠近岸边直接不给鱼」）。
    空钩/脱钩时客户端上报 w = 0（实测 19:36:47 脱钩后 w 变 0/-0.32），
    由重量条件排除。

    距离仍然记录在日志里，方便区分「拉到岸边收线」和「原地收线」。
    """
    if snap is None:
        return False
    _d0, _d1, weight = snap
    return weight >= FIGHT_WEIGHT_MIN


def cfg_physical_kg(cfg: dict | None) -> float | None:
    """14/14 下发给客户端的那条鱼的重量（kg）。

    `bitefish.rewrite_bite` 写进 `daknlhmlpbj` 的就是
    `physical_weight_g`（服务端可以把物理重量和显示重量分开），客户端
    随后在 14/8 里原样报回来——这是唯一能从客户端读到“钩上这条鱼是哪条”
    的字段。没有物理重量的配置（raw_sample 兜底）返回 None。
    """
    if not isinstance(cfg, dict):
        return None
    g = cfg.get("physical_weight_g")
    if g is None:
        g = cfg.get("weight_g")
    try:
        kg = float(g) / 1000.0
    except (TypeError, ValueError):
        return None
    return kg if kg > 0 else None


def same_fish_weight(cfg: dict | None, kg: float | None,
                     ratio: float = 0.1, floor: float = 0.02) -> bool:
    """`cfg` 是不是客户端 14/8 快照里的那条鱼（按下发重量比对）。

    14/8 每次上报的是钩上鱼的物理重量，客户端不做四舍五入之外的加工。
    默认给 10%/20g 的宽容差（老调用点兼容）；14/4 结算先用 0.2%/1g 的
    精确档，避免同一杆推过两条相近重量的鱼时匹配错。raw_sample / 无重量
    配置一律不算。
    """
    w = cfg_physical_kg(cfg)
    if w is None or kg is None or kg <= 0:
        return False
    return abs(w - kg) <= max(floor, ratio * w)


def match_landed_fish(acc: dict | None, _cur: dict | None,
                      pushed: list | tuple | None,
                      kg: float | None) -> dict | None:
    """按 14/8 快照重量认出客户端钩上那一条。

    14/8 的最后一条快照就是客户端此刻钩上那条鱼的物理重量，比服务端的
    `accepted_fish` 更直接。2026-11-17 实机：咬钩保持超时换过鱼后
    `accepted_fish` 是新鱼，玩家拉上来的却是旧鱼，旧口径“accepted 优先”
    会把 5.85kg 的欧鳊结算成 1.447kg 的拟鲤。

    因此**先按快照重量在推送历史（含 accepted）里唯一匹配**，完全匹配
    不到才回退 accepted。先用 0.2%/1g 精确档，避免同一杆推过两条相近
    重量的鱼时匹配错；精确档不唯一时再用 10%/20g 宽档。
    """
    pool = [cfg for cfg in (pushed or ()) if cfg]
    if acc is not None and all(cfg is not acc for cfg in pool):
        pool.insert(0, acc)
    for ratio, floor in ((0.002, 0.001), (0.1, 0.02)):
        candidates = {cfg.get("_bite_guid", id(cfg)): cfg
                      for cfg in pool
                      if same_fish_weight(cfg, kg, ratio, floor)}
        if len(candidates) == 1:
            return next(iter(candidates.values()))
        if len(candidates) > 1:
            break  # 宽档仍不唯一：无法确定，交给 accepted 兜底
    return acc


def cast_distance(args: bytes) -> float | None:
    """Read the already computed horizontal distance in a 14/2 request.

    The argument prefix is ``03 00 | 0c <rod Guid> | 01 <u32 19>``.
    Native FishingSet.bkklfhlhkao (0x5db9d6) stores sqrt(dx*dx+dz*dz)
    at DTO19+0x30; serializer 0xa05582 writes it as the first float.
    The second float is a separate rig value, not a coordinate component.

    Only this fixed prefix and its first two floats are needed here; the
    remaining DTO fields are not decoded. Requiring the second float preserves
    the existing minimum report length. Locate the DTO after the actual Guid,
    so an identical byte sequence inside a Guid cannot be treated as a DTO.
    The configurable 1..120 m acceptance bounds are retained.
    """
    if args.startswith(px.REQUEST_PREFIX):
        args = args[len(px.REQUEST_PREFIX):]
    if (len(args) < 32 or args[:3] != b"\x03\x00\x0c"
            or args[19:24] != b"\x01\x13\x00\x00\x00"):
        return None
    d = struct.unpack_from("<f", args, 24)[0]
    if not math.isfinite(d) or not CAST_DIST_MIN <= d <= CAST_DIST_MAX:
        return None
    return d


def lure_hook_args(args: bytes) -> tuple[int, bytes, int, bytes] | None:
    """Read native [container, lure, hook-container/category, hook, slot].

    annldpcofdn.icokmpgcdca (0xffd930) passes the hook's container as the
    THIRD argument and its selected slot as the FIFTH to 15/1 (0x608f60).
    15/2 (0x60a7a0) also serializes five arguments. Old null-slot fixtures
    retain their legacy free-slot selection, but cannot override native slots.
    """
    params = parse_typed_args(args)
    if (len(params) == 5 and type(params[0]) is int and type(params[2]) is int
            and isinstance(params[1], bytes) and len(params[1]) == 16
            and isinstance(params[3], bytes) and len(params[3]) == 16
            and (params[4] is None or type(params[4]) is int)):
        slot = params[2] if params[4] is None else params[4]
        return params[0], params[1], slot, params[3]
    return None


def lure_hook_target_slot(item_id: str | None, want: int,
                          records: dict[int, str]) -> int:
    """旧版末参为 null 的 15/1 请求兼容：优先选空槽。

    原实现误把第 3 参的容器/类别当成槽位。原生第 5 参给出目标槽位，
    直接由 _swap_lure_hook 使用，不经过这里；本函数只兼容旧测试包。

    ``records`` 是 lure_hooks 表里该拟饵的记录（槽位 -> 钩子 systemId）：
    **没有记录 = 出厂钩还在**（占用），记录存在但值为空 = 玩家卸空。

    规则：
    1. 客户端给的槽位空着就照用；
    2. 该槽已被占（玩家钩或出厂钩）就找第一个空槽；
    3. 所有槽都满才替换客户端给的那个。
    旧包无法可靠指定满槽，因此调用方仍要求先卸下旧钩。
    """
    count = items._lure_hook_count(item_id) if item_id else max(1, want + 1)
    if count <= 0:
        count = 1

    def taken(slot: int) -> bool:
        return bool(records.get(slot, "factory"))

    if 0 <= want < count and not taken(want):
        return want
    for slot in range(count):
        if not taken(slot):
            return slot
    return want if 0 <= want < count else 0


def typed_state(args: bytes, type_id: int) -> dict | None:
    """解析 `[Guid 钓组] [01 <type N>] <状态对象>` 里的全部字段。

    14/2（type 19）与 14/7（type 20）都是这个形态；返回按
    ``data/dto_layouts.json`` 解码的字段字典，失败返回 None。
    """
    if not isinstance(args, (bytes, bytearray)) or len(args) < 3:
        return None
    args = bytes(args)
    pos = 2
    if args[0] < 2 or args[pos] != 0x0C or len(args) < pos + 17:
        return None
    pos += 17
    if pos >= len(args) or args[pos] != 0x01 or len(args) < pos + 5:
        return None
    tid = struct.unpack_from("<I", args, pos + 1)[0]
    if tid != type_id:
        return None
    try:
        fields, _end = dtomodel.decode_body(items.layouts(), tid, args, pos + 5)
    except Exception:  # noqa: BLE001 - 状态对象损坏不能打断钓鱼
        return None
    return fields


def reel_state(args: bytes) -> dict | None:
    """14/7 状态对象（type 20）。

    资格任务用到的字段（客户端 ``dgnkpacijno``）：

    - ``lanebkckgpi``（``fhiclnhgoge``）：当前钓组动画类型位掩码，
      64 = ``kRigAnimationType_StreamMoving``（顺水漂流），
      2048 = 底层/饵到底；
    - ``halihhfpmih``：**钓点水深（米）**。客户端
      ``FishingSet.igicenpgjam``（RVA 0x5e0cd0）调
      ``deghjmihlcf_ppmieijkcaa`` + ``fckhfjfpool`` 算出
      ``max(0, 水面Y − 钓组下方地形/碰撞面Y)``，再写到 DTO20+0x30；
      约每秒一包。深水点它比真实水底少 1.2~1.4m（2026-11-13 实测），
      4m 级浅水任务影响不大，120m 海图任务不受影响。
    - ``bjgjacahgkn``（+0x5c）：钓组/饵世界 y；饵深 = 水面Y − 它
      （水面通常为 0）。
    - ``cdhmoecfblh``：玩家↔钓组三维距离（米），不是饵深，只作诊断。
    """
    return typed_state(args, 20)


def cast_state(args: bytes) -> dict | None:
    """14/2 状态对象（type 19）里的资格判定字段。

    - ``kojjcjhpejj``：从 FishingSet+0x50 读出（抛竿方法的 bool 参数）。
      用户口径“岸边 = 没在船上”，该值为真表示在船上，岸边条件不计入。
      抓包里为真的样本都在 20~81 米深水/海图，与船钓一致。
    - ``hkgndoipdlc``：**不是水深**。它是 ``RigConnector+0x80`` 的
      连接器目标长度（卷线器线长 + 端部长度，经上下界夹紧），只比
      ``cdhmoecfblh`` 大 0.3~1.0m；历史 7.79/0.63 只是放线量/浮漂
      设置变化。水深判定改读 14/7 的 ``halihhfpmih``（见 reel_state）。
    """
    return typed_state(args, 19)


def reel_speed(args: bytes) -> float | None:
    """解析 14/7 收线状态里的收线速度（type 20 的 `halihhfpmih`）。

    请求参数（逆向 `bbpmdcodcee.jdmpkfnaaeo`，RVA 0x5f0a00）：
    `[Guid 钓组, type 20 状态对象, object?]`。第一个 guid 是客户端进图时
    随机生成的钓组实例 guid（不在背包里），只能用来对应“本次钓鱼会话”，
    不能绑定装备；这里只取速度字段。

    实测该字段空闲为 0.01、收线时为 1.1~1.2（m/s），所以低于
    `wear.REEL_SPEED_MIN` 的包按空闲处理。
    """
    fields = reel_state(args)
    if not fields:
        return None
    value = fields.get(wear.REEL_SPEED_FIELD)
    return float(value) if isinstance(value, (int, float)) else None


_TICKET_DURATION_RE = re.compile(r"_(?:\d+(?:min)?)$")
_TICKET_KIND_RE = re.compile(r"_(?:a|b|fast)$")


def _ticket_family(item_id: str) -> str:
    """票族 = 地图品牌：`ticket_boat_norw_sea_a_120` -> `ticket_boat_norw_sea`。

    票 id 的后缀有两层：类型（`_a` / `_b` / `_fast`）和时长（`_24` / `_48` /
    `_72` / `_120` / `_2min`）。官服抓包（2026-11-01 21:14，level_012_north_sea）
    里玩家在 `boatstation_012` 买的就是 `ticket_boat_norw_sea_a_120`，3/7
    选票后正常上船——A/B/fast 只是同一地图的票种，不能当成不同地图拒绝。
    """
    if not item_id:
        return ""
    family = _TICKET_DURATION_RE.sub("", item_id)
    return _TICKET_KIND_RE.sub("", family)


def ticket_arg_kind(args: bytes) -> int | None:
    """3/7 参数里的票类型（`02 00 0d <i32>` 的 i32）；解析失败返回 None。

    与票定义 `ext[1]` 的高 32 位同值（`items.ticket_type`）：
    1 = B 类船（普通船）、2 = A 类船/快艇（`*_fast`、`norw_sea_a`）、
    4 = 四轮摩托车。实测挪威海 A 类船 = 2、琥珀湖摩托 = 4、拉多加普通
    船 = 1（2026-11-12 日志）。客户端上船/骑摩托都发同一个 3/7，
    服务端必须按它区分，否则同一地图的 A/B 两种船会共用一张票。
    """
    if len(args) >= 7 and args[0] == 0x02 and args[2] == 0x0D:
        return struct.unpack_from("<i", args, 3)[0]
    return None


def ticket_arg_guid(args: bytes) -> bytes | None:
    """3/7 参数里的票 guid：`02 00 0d <i32 类型> 0c <16 字节> 00`。

    玩家在选择票界面选中某张票时客户端会带上它；仅查询时那个位置是
    `0x17`（Guid.Empty 的压缩写法）。
    """
    if len(args) >= 24 and args[0] == 0x02 and args[2] == 0x0D and args[7] == 0x0C:
        guid = args[8:24]
        if any(guid):
            return bytes(guid)
    return None


def first_arg_string(args: bytes) -> str | None:
    """取请求参数里的第一个 string（args 从 payload[5:] 开始）。

    布局: count, flag, type=0x14, len, bytes...
    """
    if len(args) >= 4 and args[2] == 0x14:
        n = args[3]
        if len(args) >= 4 + n:
            return args[4 : 4 + n].decode("utf-8", "replace")
    return None


# 4/x 是"存储容器"协议：请求参数第一项是 int32 容器 id。
# live 抓包确认：0=背包/装备（33 件），5=鱼护（Corf），18=其他存储（空）。
BACKPACK_CONTAINER = 0
CORF_CONTAINER = 5
# 容器 5 的容量/已用由 rf4server/keepnet.py 的 keepnet.capacity() 计算
# （官服 0/100/150，按用户要求用 RF4_CORF_CAPACITY 放宽到 1000）。
# 物品类别 -> 网络 DTO 必须匹配（见 rf4server/items.py）：
# 类别 55（饵料包/盒子）必须用 type 3100，用 100 会让背包卡在 loading；
# 类别 40（地图）用 143、类别 27（鱼饵）用 100 均已实测正常。
# 4/22 推送新物品默认开启；设 RF4_PUSH_ITEMS=0 可关闭（用于对照实验）。
PUSH_PURCHASE_ITEMS = os.environ.get("RF4_PUSH_ITEMS", "1") != "0"
# 14/14 咬钩推送的时机与重试。
#
# 客户端 `deghjmihlcf.bjkkdngcmfm`（RVA 0x797400）只有在
# `Fisher.setBite(guid)` 从 `Fisher.ncjnbngjkmg` 里找到 guid 匹配的钓具、
# 且该钓具的 `njdejdnkbee.achhgcjhifk()`（kieibhlheed 状态，实测就是
# `FishingSet.opmmalbglpl`）等于 2（已抛竿/等待咬钩）时才创建鱼实体
# （杆梢下弯、鱼游向饵、开始搏鱼）。否则只回一条 14/12（状态 3）并把
# 这条鱼丢掉。所以：
#   * 抛竿后要尽早推（官服样本里玩家几秒内就会收竿/换饵）；
#   * 推送后观察客户端有没有立刻回 14/12：回了就是没进咬钩，隔一秒重推；
#   * 超过 BITE_ATTEMPTS 次后放弃，本轮 14/4 不给鱼获。
BITE_FIRST_DELAY = float(os.environ.get("RF4_BITE_DELAY", "0.9"))
# 14/11（客户端报抛竿距离）之后等多久推第一次 14/14。14/11 只是一次
# 抛投记录，真正“竿入水/等咬钩”是 14/3 之后，所以这个值只作为 14/11
# 单独出现时的兜底。
BITE_THROW_DELAY = float(os.environ.get("RF4_BITE_THROW_DELAY", "2.0"))
# 14/3（抛竿动作完成）之后等多久推第一次 14/14。日志实测 14/3 之后
# 0.5 秒左右客户端就已进入等待咬钩，留给它一帧动画时间即可。
BITE_CAST_DELAY = float(os.environ.get("RF4_BITE_CAST_DELAY", "0.25"))
# 手杆/浮漂/路亚抛竿后不发 14/3（只有底杆发），所以在 14/2 之后按这个
# 延迟兜底推一次 14/14；14/3 到达时会让 gen+1 作废这一次。
# 实测底杆的 14/3 通常在 14/2 之后约 6 秒到达，默认再留 1 秒余量。
BITE_POLE_DELAY = float(os.environ.get("RF4_BITE_POLE_DELAY", "7.0"))
BITE_ACK_WINDOW = float(os.environ.get("RF4_BITE_ACK_WINDOW", "0.8"))
BITE_RETRY_GAP = float(os.environ.get("RF4_BITE_RETRY_GAP", "1.0"))
BITE_ATTEMPTS = int(os.environ.get("RF4_BITE_ATTEMPTS", "6"))
# 浮钓/底钓落水保护：抛竿（14/2）后 6 秒内不判鱼，对齐官服
# 「浮标立稳/钓组落底」之前的窗口。路亚/海图按各自的动作延迟走，不受影响。
BITE_FALL_PROTECT_S = float(os.environ.get("RF4_BITE_FALL_PROTECT", "6.0"))
# 底钓抽鱼时机（2026-11-17 用户口径）：**抛竿后不抽鱼**，必须等 14/7
# 报「底部静止」（0x800，饵已落到水底）之后才抽鱼、推 14/14。
#   * 0x800 = 底部静止（沉底/Feeder）；0x200 是水层静止、0x1000 是水面
#     静止，都不能代表「饵到底」，底钓不使用；
#   * 就位判定按**当前帧**（14/7 每秒一包），不能沿用「抛竿后曾经出现过」；
#   * 最多等 BITE_SETTLE_TIMEOUT_S 秒兜底，避免客户端不发 14/7 时整杆
#     永远不出鱼。
BITE_SETTLE_TIMEOUT_S = float(os.environ.get("RF4_BITE_SETTLE_TIMEOUT", "12.0"))
BITE_SETTLE_MASK = 0x800
# 静默续口：14/14 推出去后客户端既没建鱼也没回执时，不再第一次就认定成功，
# 而是交给 14/7 每秒包驱动的续口（复用同一条鱼再推）。连续
# BITE_RESUME_SILENT_ACCEPT 次静默才按「已建立」保留鱼身份。
BITE_RESUME_ROUNDS = int(os.environ.get("RF4_BITE_RESUME_ROUNDS", "6"))
BITE_RESUME_SILENT_ACCEPT = int(os.environ.get("RF4_BITE_SILENT_ACCEPT", "2"))
# 静默（无回执）后的续口间隔：短间隔只为兼容不回执的客户端，1.5~3 秒。
BITE_SILENT_RETRY_MIN_S = float(os.environ.get("RF4_BITE_SILENT_MIN", "1.5"))
BITE_SILENT_RETRY_MAX_S = float(os.environ.get("RF4_BITE_SILENT_MAX", "3.0"))
# 状态 3（客户端还没接收鱼实体）的续口间隔，对齐开源的 6 秒重推 / 最多 2 次。
BITE_REJECT3_GAP_MIN_S = float(os.environ.get("RF4_BITE_REJECT3_MIN", "6.0"))
BITE_REJECT3_GAP_MAX_S = float(os.environ.get("RF4_BITE_REJECT3_MAX", "6.0"))
# 切竿重绑（2026-11-16）：玩家重新拿起某根竿时，客户端可能已经把之前
# 建好的鱼实体丢掉了（日志：状态 8 已回、拿起竿却没鱼、该竿从此不再出鱼）。
# 没有搏鱼证据时等 0.6~1.2 秒再重推同一条：给客户端一帧重建钓具的时间，
# 又不至于让玩家拿着空竿等好几秒；期间 14/8 出现正重量就取消。
BITE_REBIND_MIN_S = float(os.environ.get("RF4_BITE_REBIND_MIN", "0.6"))
BITE_REBIND_MAX_S = float(os.environ.get("RF4_BITE_REBIND_MAX", "1.2"))
# 14/12 报「这一尾鱼离场」后的下一口重排间隔。没提竿时鱼只是试探后自己
# 游走（原版官方静默），不立刻补一条新鱼，否则客户端刚放走一条又马上
# 创建下一条，玩家看到的就是「鱼跑了反而弹咬钩确认」。
BITE_REARM_MIN_S = float(os.environ.get("RF4_BITE_REARM_MIN", "1.0"))
BITE_REARM_MAX_S = float(os.environ.get("RF4_BITE_REARM_MAX", "3.0"))
# 同一条鱼第二次及以后的状态 8 与首次 8 至少间隔这么多秒，才按「鱼离场」
# 处理。客户端短时间内重复回 8 属于幂等重建（例如切竿/重建钓具），
# 不能把刚建好的鱼清掉。
BITE_LEFT_REPEAT_S = float(os.environ.get("RF4_BITE_LEFT_REPEAT", "3.0"))
# 咬钩保持超时：客户端回过状态 8 / 6（或静默接受）后，玩家一直不提竿、
# 也没搏鱼时，客户端可能在本地把鱼放走（甚至不发包）。超过这个秒数仍
# 没有任何提竿/搏鱼证据，就判定这尾鱼没真正在钩上：清掉并重排下一口，
# 避免「HUD 弹了咬钩确认，但拿竿没鱼、服务端还认为有鱼不再发鱼」。
# 用户口径（2026-11-17）：12 秒；0 = 关闭。
BITE_HOLD_TIMEOUT = float(os.environ.get("RF4_BITE_HOLD_TIMEOUT", "12"))
# 切竿重绑每杆本轮最多重推几次（客户端回过 8 的鱼可能被它切竿丢掉）。
BITE_REBIND_MAX_REPUSH = int(os.environ.get("RF4_BITE_REBIND_MAX_REPUSH", "2"))
# 搏鱼判定：14/8（客户端约 2 秒一条的搏鱼状态上报）累计到这个条数，
# 就认为玩家真的把鱼拉过一轮。客户端有时把鱼拉到岸边却不自动发
# 14/12（鱼差一点没进网），玩家收杆后 14/4 拿不到鱼获；用它兜底。
BITE_FIGHT_MIN = int(os.environ.get("RF4_FIGHT_MIN", "5"))
# 14/8 是**唯一能证明“鱼真的被拉到岸边”的信号**（2026-10-30 实测）：
# body 前三个 float 依次是 d0、d1、钩上那条鱼的重量 kg（序列化器顺序，
# 重量与 14/14 下发的 daknlhmlpbj 相同）。
#   * 正常搏鱼：d0/d1 ≈ 2.0，w = 50.0（等于 14/14 下发的 daknlhmlpbj）；
#   * 钩上没有鱼：w = 0（客户端照样每 2 秒发，d0/d1 ≈ 2.0）；
#   * 玩家把鱼拉到岸边收杆：最后一条 14/8 的 d0/d1 会掉到 1.0~1.95
#     （实测 1.048 / 1.21 / 1.417 / 1.9345），但客户端不发 14/12。
# 14/4 收线时按最后一条 14/8 判定：w>0 就算钓到鱼（用户要求：钩上有鱼、
# 收线就给，不要卡“必须自己拉到岸边”）。距离只打日志，不再参与判定。
FIGHT_LAND_DIST = float(os.environ.get("RF4_LAND_DIST", "1.99"))
# 14/8 的 w 小于这个值就当“钩上没有鱼”（浮点抖动）。以前是 0.1kg，
# 结果 40~90g 的小鱼钓上来会被判成空钩（日志 19:48:15 w=0.06 d=0.84）。
FIGHT_WEIGHT_MIN = float(os.environ.get("RF4_LAND_MIN_KG", "0.001"))
# 14/2 客户端上报水平抛距的接收范围；超出范围时保留原有逻辑，
# 退回 bite_fish.json 的固定值。诊断日志仍记录上报的原始抛距。
CAST_DIST_MIN = float(os.environ.get("RF4_CAST_DIST_MIN", "1.0"))
CAST_DIST_MAX = float(os.environ.get("RF4_CAST_DIST_MAX", "120.0"))
# 提竿后多久之内都算“正在搏鱼”：这段时间里的 17/9 连续上报是鱼在拉线，
# 不是挂底，不能建立挂底状态（否则 14/9 提竿会被当成挂底提竿、甚至
# 累计 3~6 次把拟饵卸掉）。
BITE_FIGHT_WINDOW = float(os.environ.get("RF4_FIGHT_WINDOW", "300"))

# 脱钩后自动补鱼（2026-10-31 用户要求）。
#
# **脱钩的唯一可靠信号是 14/12 状态 1/5**（“收线时没有有效咬钩对象”）。
# 实测（2026-10-31 02:06~02:12 五轮日志）：
#   * 这台客户端**从不发 w=0 的 14/8**——98 条 14/8 的重量恒为物理重量
#     1.0，鱼从钩上消失后它干脆不再发 14/8，所以不能靠 w 归零判断脱钩；
#   * 脱钩那一轮（02:06:58 推 14/14 → 02:07:25）玩家全程没有 14/11
#     提竿、没有 14/9 抬杆、也没有 14/8，客户端自己回了一条 14/12 状态 1。
# 所以判定改成：收到 14/12 状态 1/5（钩上没鱼）+ **饵还在水里** ->
# 补推一条 14/14，让鱼重新游过来吃饵。提竿/搏鱼与否不影响（用户要求：
# 玩家把鱼拉跑了、提竿太早也一样补）。
#
# “饵还在水里”由 `_in_water` 维护：14/2/14/3（抛竿）置 True，14/4
# （收线回岸）置 False。补推线程每次尝试前也会再查一次，收杆后自动放弃。
#
# 冷却 2~5 秒随机：状态 1/5 在玩家收线过程中可能连发，冷却期内不重复补。
REHOOK_ENABLED = os.environ.get("RF4_REHOOK", "1") != "0"
REHOOK_DELAY = float(os.environ.get("RF4_REHOOK_DELAY", "1.5"))
REHOOK_COOLDOWN_MIN = float(os.environ.get("RF4_REHOOK_COOLDOWN_MIN", "2"))
REHOOK_COOLDOWN_MAX = float(os.environ.get("RF4_REHOOK_COOLDOWN_MAX", "5"))
# 同一杆最多自动补几次鱼（防止客户端一直脱钩时无限刷）。
REHOOK_MAX_PER_CAST = int(os.environ.get("RF4_REHOOK_MAX", "20"))

# 力度条满红 -> 断裂（服务端近似）：客户端把张力只放在本地物理里，
# 14/7 不带张力、断线也不发包（逆向见 rf4state/wear.py）。服务端改用
# “本轮收线累计时长”近似满红时长：
#   pull >= RF4_PULL_BREAK_SECONDS（默认 3 秒）
#   且 pull × RF4_PULL_KG_PER_SEC（默认 1 kg/s）>= 最弱件强度
# 就炸掉钓组里强度最小的那件（钩/引线/主线/轮/竿）。
PULL_BREAK_ENABLED = os.environ.get("RF4_PULL_BREAK", "1") != "0"
PULL_BREAK_SECONDS = float(os.environ.get("RF4_PULL_BREAK_SECONDS", "3"))
PULL_KG_PER_SEC = float(os.environ.get("RF4_PULL_KG_PER_SEC", "1.0"))
# 17/9 配件受力上报的间隔阈值：两条之间超过这个秒数视为“松手/换一轮”。
# 实测底杆挂底每 0.1~0.6 秒一条；**路亚挂底是“成对上报”**（组内隔
# 0.03~0.07 秒，组间隔 1.5~1.6 秒），阈值取 1.5 会把每组都当成断开，
# 挂底状态永远建立不起来（2026-10-31 路亚挂底抬杆 6 次解不开）。
TENSION_GAP_SECONDS = float(os.environ.get("RF4_TENSION_GAP", "3.0"))
# “正在搏鱼”的判定窗口：最近这么多秒内收到过 14/8 才算鱼还在钩上。
# 14/8 是客户端每 2 秒一条的搏鱼状态，挂底时不会有。
FIGHT_ACTIVE_SECONDS = float(os.environ.get("RF4_FIGHT_ACTIVE", "6.0"))
# 断裂后冷却，避免同一次挂底反复炸装备。
TENSION_COOLDOWN = float(os.environ.get("RF4_TENSION_COOLDOWN", "5.0"))
# 17/9 连续满红是否直接炸装备。
# **2026-10-31 用户要求恢复开启**：之前因为「拖曳 29 档 = 摩擦片拉力，线 74 /
# 竿 80 时拉鱼力度条本来就会满」而默认关闭，那次的真正原因是竿强度太低
# （力度条基准 = 竿强度 × 2.21）和拟饵重量，不是过载判定错。现在按
# 「连续满红 3 秒就炸最弱一件」，用 TENSION_BREAK_SECONDS 控制时长。
TENSION_BREAK_ENABLED = os.environ.get("RF4_TENSION_BREAK", "1") != "0"
# 连续满红多少秒后炸装备（17/9 高频上报的累计时长）。
# 2026-10-31 用户口径：5 秒太肉，改 3 秒。
TENSION_BREAK_SECONDS = float(os.environ.get("RF4_TENSION_BREAK_SECONDS", "3"))
# 挂底脱困：右键抬杆（14/9）达到 2~4 次（每个挂底回合随机取阈值）就把
# 拟饵从钓组摇下来，客户端重建钓组后物理不再卡住。
# 2026-10-31 用户口径：3~6 次太多，改 2~4 次。
SNAG_RELEASE_MIN = int(os.environ.get("RF4_SNAG_CLICKS_MIN", "2"))
SNAG_RELEASE_MAX = int(os.environ.get("RF4_SNAG_CLICKS_MAX", "4"))
# 收到 17/9 后把“挂底中”状态保持这么久（秒）。17/9 只在力度条满红/线
# 绷紧时连续上报，玩家松手准备提竿时它就停了；窗口太短会让 14/9 提竿
# 落到“拉鱼”分支，脱困计数永远不涨。
SNAG_HOLD_SECONDS = float(os.environ.get("RF4_SNAG_HOLD", "90"))


def container_id(args: bytes) -> int | None:
    """取 4/x 请求里的容器 id：count, flag, type=0x0d, i32。"""
    if len(args) >= 7 and args[0] >= 1 and args[2] == 0x0D:
        return struct.unpack_from("<i", args, 3)[0]
    return None


def parse_container_page(args: bytes) -> tuple[int, int] | None:
    """取 4/4 的分页参数 (offset, count)，解析不出时返回 None。

    客户端布局（packets.log 实测）::

        03 00 0d <i32 容器> 10 <i32 offset> 10 <i32 count> 00

    背包按每页 500 条翻页。背包超过 500 件时客户端会一直按 offset 请求
    下一页；服务端若每页都回全量，客户端永远判断“还有下一页”（2026-11-07
    账号 Amao 背包 815 件，客户端翻到 offset 998 万条，卡在载入个人资料）。
    """
    if (len(args) >= 18 and args[0] == 0x03 and args[2] == 0x0D
            and args[7] == 0x10 and args[12] == 0x10):
        offset = struct.unpack_from("<i", args, 8)[0]
        count = struct.unpack_from("<i", args, 13)[0]
        if offset >= 0 and 0 < count <= 500:
            return offset, count
    return None


def parse_guid_array(args: bytes) -> list[bytes]:
    """解析 4/5 请求参数：count=2, 0x0d 容器, 0x06 guid[]。

    客户端布局: count, flag, 0x0d, i32 container, 0x06, u16 count, guid16 × count
    也兼容不带类型标记的写法（tools/sim_client.py 的 i32 是裸 4 字节）。
    """
    if len(args) >= 10 and args[2] == 0x0D and args[7] == 0x06:
        n = struct.unpack_from("<H", args, 8)[0]
        pos = 10
    elif len(args) >= 9 and args[6] == 0x06:
        n = struct.unpack_from("<H", args, 7)[0]
        pos = 9
    else:
        return []
    guids: list[bytes] = []
    for _ in range(n):
        if pos + 16 > len(args):
            break
        guids.append(args[pos : pos + 16])
        pos += 16
    return guids


def typed_guids(args: bytes) -> list[bytes]:
    """按 typed args 取值序列里的裸 guid（marker 0x0c + 16 字节）。

    14/5（入护）与 14/6 的参数都是「钓组 guid + 鱼 guid [ + null ]」，
    packets.log 与官服抓包实测布局::

        02 00 0c <16B 钓组> 0c <16B 鱼> 00

    首个字节是参数个数、第二个是 flag；按标记逐个消费，避免把 guid
    内部的 0x0c 字节误当成下一个参数。
    """
    if len(args) < 2:
        return []
    n = args[0]
    pos = 2
    out: list[bytes] = []
    for _ in range(n):
        if pos >= len(args):
            break
        m = args[pos]
        pos += 1
        if m == 0x0C and pos + 16 <= len(args):
            out.append(bytes(args[pos:pos + 16]))
            pos += 16
        elif m in (0x0D, 0x10) and pos + 4 <= len(args):
            pos += 4
        elif m == 0x00:
            continue
        else:
            break
    return out


def parse_purchase(args: bytes) -> tuple[str, str, int] | None:
    """22/2、22/3 购买参数：count=3, store(str8), item(str8), total(int64)。

    第三个参数是**总价（分）**：官服抓包买 5 银币地图时值为 500。

    请求和响应里的 0x11 都是固定 8 字节小端 int64，没有长度字节。
    实测 `braid_15794` 的原始参数是
    `…14 0b "braid_15794" 11 07 ea 01 00 00 00 00 00 00`
    = 125447 分（与 data/store_items.json 里的价格一致）；早期按 u16 读
    成 59911，凡是超过 655.35 银币的商品都会被少扣钱。
    """
    if len(args) < 4 or args[0] < 3:
        return None
    pos = 2
    out: list[str] = []
    for _ in range(2):
        if pos + 1 >= len(args) or args[pos] != 0x14:
            return None
        n = args[pos + 1]
        if pos + 2 + n > len(args):
            return None
        out.append(args[pos + 2 : pos + 2 + n].decode("utf-8", "replace"))
        pos += 2 + n
    if pos >= len(args) or args[pos] != 0x11:
        return None
    pos += 1
    if pos + 8 > len(args):
        return None
    total = struct.unpack_from("<q", args, pos)[0]
    if total < 0:
        return None
    return out[0], out[1], total


def purchase_semantics(item_id: str) -> tuple[bool, int | None]:
    """购买入库语义：(是否堆叠, 初始数量/长度)。

    鱼线（类别 11）和编织前导线（类别 15）的 DTO 数量字段是长度（米），
    每条都是独立实例，初始值取该商品的出厂长度——即客户端商店目录里的
    标称值（`items.line_spec`，来源 `data/line_defs.json`）。其它物品维持
    原语义：可堆叠的按份数累加，装备每件一个 guid。
    """
    if items.length_based(item_id):
        spec = items.line_spec(item_id) or {}
        return False, int(spec.get("m") or 0) or None
    return items.stackable(item_id), None


def first_arg_guid(args: bytes) -> bytes | None:
    """取请求参数里的第一个 Guid：支持 0x0c 单值和 0x06 guid[]。"""
    if not args or args[0] == 0:
        return None
    pos = 2
    for _ in range(args[0]):
        if pos >= len(args):
            return None
        t = args[pos]
        pos += 1
        if t == 0x14:
            if pos >= len(args):
                return None
            n = args[pos]
            pos += 1 + n
        elif t in (0x0D, 0x10, 0x13):
            pos += 4
        elif t == 0x11:
            if pos + 8 > len(args):
                return None
            pos += 8
        elif t == 0x0C:
            return args[pos : pos + 16] if pos + 16 <= len(args) else None
        elif t == 0x06:
            if pos + 2 > len(args):
                return None
            n = struct.unpack_from("<H", args, pos)[0]
            pos += 2
            if n and pos + 16 <= len(args):
                return args[pos : pos + 16]
            pos += n * 16
        elif t in (0x00, 0x0E, 0x0F):
            pass
        else:
            return None
    return None


def patch_guid(payload: bytes, guid: bytes | None, offset: int) -> bytes:
    if guid is None or len(guid) != 16 or len(payload) < offset + 16:
        return payload
    return payload[:offset] + guid + payload[offset + 16 :]


def storage_info(used: int, capacity: int, premium: int) -> bytes:
    """4/1 响应：01 <u32 type=133> <u32 used> <u32 capacity> <u32 premium>。"""
    return b"\x01\x85\x00\x00\x00" + struct.pack("<III", used, capacity, premium)


def nav_object(name: str, index: int = 0, region: str = "CN") -> bytes:
    """24/1 导航点响应（type 402）。

    三个 str8 是频道 ID、定位点本地化键、区域。历史参数 index 实为
    在线人数，后接类型/标记/用户数组等 8 字节。客户端按定位点名匹配，
    回错名字会无限重试；频道 ID 使用“定位点名[区域]”。
    """
    display = f"{name}[{region}]".encode("utf-8")
    inner = name.encode("utf-8")
    region = region.encode("utf-8")
    return (
        b"\x01\x92\x01\x00\x00"
        + bytes((len(display),)) + display
        + bytes((len(inner),)) + inner
        + bytes((len(region),)) + region
        + struct.pack("<I", index)
        + b"\x00" * 8
    )


def template_map_name(payload: bytes) -> str | None:
    """1/14、1/17 响应 = 01 <u32 type=98765> + 地图对象（类型 205）。

    地图对象布局: 01 <u32 205> <u8 len> <name>...
    """
    if len(payload) < 11 or payload[0] != 0x01 or payload[5] != 0x01:
        return None
    n = payload[10]
    if len(payload) < 11 + n:
        return None
    return payload[11 : 11 + n].decode("utf-8", "replace")


class PlayerSession:
    def __init__(self, token: str, userid: int, nickname: str, level: int,
                 started_at: float | None = None):
        self.token = token
        self.userid = userid
        self.nickname = nickname
        self.level = level
        self.place: str | None = None
        # 建立这条连接的时刻。客户端 745 倒计时用的是**它自己进程启动以来**
        # 的游戏时钟（现实秒 ×24），服务端无法直接读到，只能按登录时刻近似
        # 补偿，见 _inject_entitlements。
        self.started_at = time.time() if started_at is None else float(started_at)


class Handlers:
    # 每根竿一份的钓鱼状态默认值（`self._rig_states` 的值模板）。
    # 全部是「替换式」字段（直接赋新值，不原地改），所以浅拷贝一份即可。
    _RIG_STATE_DEFAULTS = {
        # 饵是否还在水里：14/2/14/3 置 True，14/4 收线置 False。
        # 脱钩补鱼只对「饵还在水里」的竿生效。
        "in_water": False,
        "bait_reservation": None,
        # 本竿最近一次客户端上报水平抛距；14/3/14/14 沿用它。
        "cast_dist": None,
        "qualification_rig_type": None,
        # 14/14 推送批次：该竿每次（重）抛/切图 +1，旧的推送线程自动退出。
        # 必须按竿计——按账号计会让后抛的竿作废前一根竿的推送线程。
        "gen": 0,
        # 客户端回的 14/12 状态 3/6 条数（没建鱼），推送循环据此重推。
        "acks": 0,
        # 状态 3（钓具不在待咬钩）与状态 6（不是本账号/非当前手持竿）分开
        # 计数：状态 6 重推没有任何意义（客户端根本不认这条鱼），推送线程
        # 收到一条就停，等玩家切到该竿时再补推。
        "ack3": 0,
        "ack6": 0,
        # 最近一次被客户端以状态 3/6 拒绝的时间。客户端 `SetBite` 只接受
        # **当前手持竿**的 14/14（arg0 与 Fisher 当前竿 guid 不一致直接回
        # 状态 6），所以非手持竿咬钩时鱼不会被创建。玩家切到该竿后要用
        # 这个标记判断“确实还没建鱼”，再复用同一条鱼补推。
        "rejected_at": 0.0,
        # 最近一次「切竿补推」的时间（防抖：玩家连续切竿时别狂推 14/14）。
        "repush_at": 0.0,
        # 任何 14/12 的条数（日志用）。
        "seen": 0,
        # 本轮咬钩抽到的鱼 cfg（14/14 与 14/4 必须是同一条）。
        "fish": None,
        # 本竿当前这条咬钩鱼在 14/14 里的 guid（`cahhdnicmbn`）。
        # 补推/重推**必须复用**它：以前每次调度都 `uuid4()`，客户端会把
        # 补推的鱼当成另一条，原来那条被覆盖（鱼模型“不动”的一大来源）。
        "fish_guid": None,
        # **客户端已经接受**的那条鱼：14/14 推送后窗口内没有回状态 3/6，
        # 或收到了 14/12 状态 8，才写这里。14/4 结算优先用它——同一根竿
        # 可能因为 14/2 兜底/14/3/补鱼/切竿补推被调度多次，`fish` 会被
        # 后面的调度覆盖，但客户端钩上仍是先被接受的那条。
        "accepted_fish": None,
        # 最近一次真正推出去的 14/14 用的是哪条鱼。回执（14/12）只能对应
        # “这一次推送”，不能拿它去判断/清除更早被客户端接受的那条鱼——
        # 否则同一根竿被调度两次时，后一次被拒会把先建好的鱼一道清掉，
        # 14/4 结算就变成“模型是丁鱥、收回来的却是梅花鲈”。
        "push_cfg": None,
        # 回执必须同时匹配竿和实际已推送的鱼，不能仅凭同一根竿认领。
        "push_fish_guid": None,
        # 本竿本轮**真正推送出去**的每一条 14/14 的鱼 cfg（按推送顺序）。
        # 14/4 结算时拿 14/8 快照里的重量在这张表里反查客户端拉着的那条：
        # `accepted_fish` 被 14/3 重置或迟到的状态 8 记错时，这是唯一能
        # 把「收鱼界面鱼种」纠正成「拉鱼模型鱼种」的依据。
        # 用 None 而不是 []：`dict(_RIG_STATE_DEFAULTS)` 是浅拷贝，共享
        # 同一个 list 会让所有竿的推送历史串在一起。
        "pushed_fish": None,
        # 脱钩补鱼：冷却到期时间与本竿累计次数。
        "rehook_until": 0.0,
        "rehook_count": 0,
        "rehook_pending": False,
        "bite_lost": False,
        # Failed settlement can retry this fish; ignore late fishing events.
        "landing_pending": False,
        # 14/8 搏鱼上报：条数（日志）、最后时间、最后快照 (d0, d1, kg)、
        # 是否见过钩上有鱼。
        "fight_count": 0,
        "fight_last": 0.0,
        "fight_state": None,
        "fight_had_fish": False,
        # 收到 14/12 状态 8（咬钩成立）与最近一次推送 14/14 的时间（诊断）。
        "ack8_at": None,
        "push_at": None,
        # 14/9 提竿次数、咬钩时间、本轮累计收线秒数（断裂判定）。
        "clicks": 0,
        "bite_at": 0.0,
        "pull_seconds": 0.0,
        # 14/7 最近一帧的作动位与「底部静止」（0x800）到达时刻。
        # 底钓就位守门用：上一杆的 0x800 不能当成这一杆的就位信号，
        # 因此比较 settled_at >= cast_at。
        "anim_mask": 0,
        "settled_at": 0.0,
        # 14/7 当前帧是否「底部静止」（0x800）：底钓抽鱼守门按当帧判定，
        # 不能沿用「抛竿后曾经出现过」的旧位。
        "settled_now": False,
        # 底钓等待线程的归属标记：同一次抛竿（cast_at）只允许一个线程在
        # 等饵到底，14/2 兜底与 14/3 归位重复调度不会各抽一次鱼。
        "bottom_wait_cast": None,
        "bottom_wait_token": None,
        # 本竿是否有 14/14 推送线程在跑（含续口间隔）。切竿补推据此避免
        # 与推送线程并发推同一条鱼（客户端会把鱼实体重置）。
        "push_thread": False,
        # 静默续口已经进行到第几轮（日志/诊断）。
        "resume_rounds": 0,
        # 静默续口：14/7 驱动的续口：到期时刻、原因（silent/status3/rebind）、
        # 连续静默次数。由 `_maybe_resume_bite` 消费。
        "resume_at": 0.0,
        "resume_reason": "",
        "resume_silent": 0,
        # 静默接受：14/14 窗口内没有回执时先把鱼身份写进 accepted_fish
        # （14/4 结算/重连要用），但这不是客户端确认过的鱼；续口时会清掉
        # 它并复用同一条鱼重推。
        "accepted_silent": False,
        # 状态 3（客户端尚未接收鱼实体）的连续重推次数，开源口径最多 2 次。
        "ack3_retries": 0,
        # 咬钩保持超时：客户端确认/静默接受后，玩家一直不提竿时由 14/7
        # 心跳检查，到期判定这尾鱼没在钩上并重排下一口（0 = 未登记）。
        "hold_deadline": 0.0,
        # 切竿重绑（客户端回过状态 8 但切竿可能丢鱼）本杆本轮已重推次数。
        "rebind_count": 0,
        # 服务端因超时/离场清掉过一尾鱼、但客户端可能还咬着它：14/4
        # 结算时优先按 14/8 快照重量在推送历史里反查旧鱼。
        "landed_prev_pending": False,
        # 本轮被超时/离场清掉、但客户端可能仍咬着的鱼（独立于
        # pushed_fish，防止推送线程的列表重建把它覆盖掉）。
        "lost_fish_history": None,
        # 17/9 连续受力：起点/上一条时间/本轮是否已炸/条数。
        "tension_since": 0.0,
        "tension_last": 0.0,
        "tension_fired": False,
        "tension_count": 0,
        # 挂底脱困：本轮提竿次数、随机阈值（3~6）、保持到期时间。
        "snag_clicks": 0,
        "snag_threshold": None,
        "snag_until": 0.0,
        # 14/7 上一条收线包的时间（收线体力按时间差累计；不再用于摩擦片）。
        "reel_at": 0.0,
        # 摩擦片打滑账：上一条算出线的 17/9 时间、诊断日志节流时间。
        # 口径见 `_wear_brake_slip`：只有搏鱼中且线载超过泄力才累计。
        "brake_slip_at": 0.0,
        "brake_log_at": 0.0,
        # 资格任务运行时字段（14/2 type19 + 14/7 type20）：
        #   qualification_depth_m      钓点水深（米），14/7 的 halihhfpmih
        #                              （水面−下方地形/碰撞面）。**新一杆不再
        #                              清空**：14/2 后 0.25 秒就推 14/14，
        #                              14/7 往往还没到；沿用上一杆的水深，
        #                              14/7 每秒覆盖。切图/换竿/断竿才清；
        #                              14/2 的 hkgndoipdlc 是连接器长度，不用；
        #   qualification_animation    14/7 的 lanebkckgpi（fhiclnhgoge），
        #                              64 = 顺水漂流；同 depth 一样跨杆保留；
        #   qualification_from_shore   14/2 的 kojjcjhpejj 取反：True=在岸边。
        #                              用户口径：岸边 = 没在船上；该 bool 为真
        #                              表示在船上（true 样本都在深水/海图）。
        "qualification_depth_m": None,
        "qualification_animation": None,
        "qualification_from_shore": None,
        # 路亚状态（用户 2026-11-16 口径）：
        #   lure_recent_mask  最近 memory_s 秒内出现过的 14/7 作动位 OR。
        #                     14/7 每秒一包，抽竿动作（激溅/犬步）可能只
        #                     出现在一包里，判定与补发必须按这段时间记忆；
        #   lure_mask_at      最近一次状态上报的时间（过期后清空记忆）；
        #   lure_min_bite_at  本杆最短咬钩时刻（抛竿后 1~3 秒内不出鱼）。
        "lure_recent_mask": 0,
        "lure_mask_at": 0.0,
        "lure_min_bite_at": 0.0,
        # 路亚动作满足后的随机咬钩时刻（诊断用）：14/14 真正推送前会
        # 等 5~15 秒（拖钓 10~25 秒），见 _schedule_bite。
        "lure_bite_at": 0.0,
        # 本杆的咬钩判定（biterandom.pick 结果）。
        # 同一 gen 内复用：14/2/14/3/14/11 多次调度不能重复抽。
        "bite_pick": None,
        "bite_pick_gen": None,
        # 海图抛竿时还没有 14/7 水深 / 还没做出抽停动作 → 挂起这一杆，
        # 等 14/7 到达或动作出现后自动补判。
        "wait_bite": None,
        # 本杆抛竿时间（14/2），海图等动作/等水深时算已等多久。
        "cast_at": 0.0,
        # 同一杆无作动时，海图和淡水路亚按各自的概率放行。
        "sea_interface_ok": False,
        "no_action_ok": False,
        # 饵所在深度（米）= 水面Y − 14/7 的 bjgjacahgkn。海图水层按它判定，
        # 不用 halihhfpmih（那是水域总深度，86 米水域里饵停 15 米时会把
        # 30~200 米的鱼也放出来）。
        "bait_depth_m": None,
        # 本杆是否已经收到过 14/7：抛竿时置 False，防止拿上一杆的水深/
        # 作动位判定新一杆（换点到浅水仍按旧深水出鱼）。
        "env_fresh": False,
    }

    def __init__(self, templates: Templates):
        self.tpl = templates
        self.stats: dict[str, int] = {}
        self._conn = None
        self._chat_requests: dict[str, None] = {}
        self._chat_nav: str | None = None
        self._chat_place: str | None = None
        self._chat_region = "CN"
        self._chat_channel: str | None = None
        self._last_rig: bytes | None = None
        # 咖啡厅：刚交付掉的订单 guid → 交付时间。客户端交付成功后本地
        # 列表不会自己刷新，玩家再点同一个订单会带着旧 guid 重发 20/4；
        # 命中这个表就回「成功 + 0 金额」而不是「订单不存在」，
        # 免得客户端弹「发生内部错误」。
        self._cafe_sold: dict[bytes, float] = {}
        # 最近一次 17/7 指定的手持竿；11/3（卸下装备槽）没有 guid，
        # 只能按“当前手持竿”处理。
        self._held_rod: bytes | None = None
        self._push_tpl = self._load_push()
        # 14/4 的「收线完成」响应（不含鱼获）。本轮是否已经收到 14/12
        # （上鱼处理）决定 14/4 回哪份响应：没上鱼回它，避免客户端把
        # 14/4 响应里的鱼获物品当成上鱼结果直接弹结算界面。
        self._reel_state = self._load_reel_state()
        # **每根竿独立**的咬钩/搏鱼/补鱼/受力状态：key = (userid, 竿 guid)。
        # 多杆钓鱼时每根竿各走自己的 14/2 -> 14/3 -> 14/14 -> 14/8 -> 14/4
        # 生命周期。以前按 userid 只存一份时，第二根竿抛竿会把第一根竿的
        # 14/14 推送线程作废（「一根上钩、另一根死活不咬钩」），抽到的鱼
        # 和搏鱼快照也会互相覆盖（鱼模型与结算界面不是同一条鱼）。
        # 所有 14/x 请求都带竿 guid（14/2/14/3/14/4/14/7/14/8/14/9/
        # 14/11/14/12），17/9 的第一个参数也是竿 guid，所以每根竿都能
        # 准确落到自己的状态上。字段含义见 `_RIG_STATE_DEFAULTS`。
        self._rig_states: dict[tuple[int, bytes], dict] = {}
        # 调试开关：咬钩鱼固定为指定鱼（data/bite_fish.json，默认 50kg 绿鲤）。
        self._bite_cfg = bitefish.load_config()
        if self._bite_cfg:
            log.info(
                "咬钩固定为 %s %.3fkg（14/14 + 14/4），体型档=%d",
                self._bite_cfg["species"], self._bite_cfg["weight_g"] / 1000.0,
                self._bite_cfg["fish_size"],
            )
        # 随机发鱼（data/bite_random.json）：每次咬钩抽一条，14/14 推送时
        # 存进该竿的状态（`_rig_states[key]["fish"]`），14/4 结算时原样
        # 取出——否则两次各自 load_config 会抽到不同的鱼（咬钩是一条、
        # 上鱼界面是另一条）。多杆各自存自己那条，互不覆盖。
        # 随机发鱼或固定鱼任一启用时，14/4 都要走“服务端发鱼”的分支
        # （未上鱼返回收线状态响应、上鱼改写鱼获），不能回放官服模板。
        self._fish_enabled = (self._bite_cfg is not None
                              or biterandom.enabled())
        if biterandom.enabled():
            log.info("随机发鱼已启用：%s", ", ".join(biterandom.config_places()))
        self.extra = self._load_extra()
        # 重连时也要能识别比赛与个人频道的动态命令。handle() 生成实际业务应答。
        self.extra.update({cmd: b"\x00" for cmd in competitions.COMMANDS | chatrooms.COMMANDS})
        # 已补推过已购物品的连接 token，避免 3/18 重发时重复推送。
        self._synced_tokens: set[str] = set()
        # 模板背包：4/4 的 guid -> 4/5 里对应元素（懒加载）。
        self._bp_map: dict[bytes, bytes] | None = None
        self._starter_bait_map: dict[bytes, bytes] = {}
        # 配件归属缓存：key = (账号, rigs.version()) -> {配件 guid: 竿 guid}。
        # 一次上鱼结算会为几十个配件构造元素，避免每次都重读全部钓组。
        self._rig_owner_cache: dict[tuple[int, int], dict[bytes, bytes]] = {}
        # 同一件可堆叠物品的延迟推送合并：客户端买 N 个时会连发 N 次 22/2，
        # 以前每次购买都起一个推送线程、各自带着“调度时”的数量；线程同时
        # 醒来后客户端可能先收到旧数量再收到新数量，卡片数字乱跳，甚至被
        # 当成多件物品。这里按 guid 只保留最新任务，真正发送时用最新数量。
        self._push_jobs: dict[bytes, dict] = {}
        self._push_gen = 0
        # 已经点着篝火的账号 -> 上次点火时间。客户端只在“未点火”时才发
        # 3/11，所以每次点火都该扣一份火柴/木柴；这里只留一个很短的幂等
        # 窗口，防止 RTCP 重传把材料扣两次。之前用永久 set，导致重登后再
        # 点火也永远不扣（用户反馈的“火柴木柴不消耗”）。
        self._campfire_lit: dict[int, float] = {}
        # 换手持竿后的 rig 重推去重：进图时 17/7 可能连发多次，每次都推
        # 竿+配件会让背包界面反复重建（客户端重建期间会丢弃 4/22）。
        self._rig_push_guards: dict[bytes, float] = {}
        # 21/3 维修后 4/22 推送的去重：玩家会连点维修按钮（每次回执都
        # 触发双推），同一件物品 2 秒内只推一次，避免推送风暴让背包界面
        # 反复重建（重建期间客户端会丢弃 4/22）。
        self._repair_push_at: dict[tuple[int, bytes], float] = {}
        # 14/7 收线包时间、累计收线秒数、咬钩时间/提竿次数、17/9 受力、
        # 挂底状态都存在 `_rig_states` 里（每根竿一份）。多杆同时收线时
        # 按 puck 的竿 guid 各记各的，不会把 A 竿的提竿次数算到 B 竿头上。
        # 物品 guid -> 可磨损部件集合。14/7 每秒一包，不能每次都重建
        # 已购竿/轮的元素（BOM 构造 + 编解码）来判断部件；同一 guid 的
        # 部件集合不会变，缓存起来。
        self._wear_part_cache: dict[tuple[int, bytes], tuple[str, ...]] = {}
        # (userid, 卷线器 guid) -> (轮油 systemId, 耐久加成系数, 读取时刻)。
        # 17/9 打滑是一条一包，不能每次都重建卷线器元素去读油子件；
        # 换轮/换油后最多用到 30 秒的旧值，下一次读取自然刷新。
        self._reel_oil_cache: dict[tuple[int, bytes], tuple[str | None, float, float]] = {}
        # 最近一次断裂判定结果（调试接口 ?break=1 查看）。
        self._last_break: dict[int, dict] = {}
        # 3/18（进图初始化）后标记“下一笔 1/14 是登录自动进图”。
        # 用它只替换自动进图的那一次默认地图；同一次进图里玩家之后
        # 主动选图（包括选默认湖）不再干预。退回主菜单再进入会重发
        # 3/18，所以每次重新进游戏都能回到上次地图。
        self._place_ready: set[str] = set()
        # 地图选择界面信号：token -> (最近一次 1/12 的时间, 这一批的条数)。
        # 客户端打开地图列表会把 15~18 张图全部拉一遍；进图后不再发。
        # `_enter_place` 用「最近 120 秒内有过批量 1/12」判定玩家是
        # 主动选图——避免把“选了一图”当成自动进图替换成上次地图
        # （用户反馈：切到别的图后还在旧图，钓上来的全是旧图的鱼）。
        self._map_list: dict[str, tuple[float, int]] = {}

    def _load_extra(self) -> dict[str, bytes]:
        """其它商店类命令（20/1、20/3、21/1、21/2、21/5、3/13）的官服响应。"""
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "templates",
            "extra.json",
        )
        if not os.path.exists(path):
            return {}
        raw = json.load(open(path, encoding="utf-8"))
        return {k: bytes.fromhex(v["payload"]) for k, v in raw.get("templates", {}).items()}

    def _push_wallet(self, sess: "PlayerSession") -> None:
        """2/3（网络类型 324 = ljmjfhcebbe）：把银币/金币余额推给客户端。

        官服在购买回执（22/2 → 804）**之前**先发这一条，客户端
        `RF4.Client.UI.HUD.RHUDPlayerCoinsWidget.ekpoeaelhio(Int64 hljfpolpjeg,
        Int64 pkdlooielib)` 直接把两个值写进 HUD 的 `silverCoinsLabel`(+0x90)
        与 `goldCoinsLabel`(+0x98)，所以这是「余额实时刷新」的唯一通道。

        字节布局由序列化器 `baihcbaddbd`（0x1063f80）的写出顺序决定：
        +0x18 `pkdlooielib`（银币，单位分）在前，+0x10 `hljfpolpjeg`
        （金币，单位个）在后。这两个字段与 307 档案（`pjhgpkgpjih`）里的
        同名同义字段一致（档案里分别是 +0xb8 与 +0x58），
        官服抓包样例（realtime_s2c.bin）：

            03 03 35 32 34        Phoenix 参数签名
            01 00                 count=1, flag=0
            01 44 01 00 00        typed 对象，网络类型 324
            <i64 银币分><i64 金币>
            01                    收尾标记

        官服两次购买后分别推 5,420,587/125 与 5,419,987/125，
        差值正好 600 分 = mono_15061 的售价，可确认为扣款后的余额。
        """
        if self._conn is None:
            return
        silver = accounts.get_money(sess.userid)
        gold = accounts.get_gold(sess.userid)
        body = struct.pack("<qq", int(silver), int(gold))
        payload = px.REQUEST_PREFIX + px.encode_args(
            [px.enc_object(324, body)], tail=1)
        try:
            self._conn.push(2, 3, payload)
            log.info("2/3 余额推送 银币=%.2f 金币=%d", silver / 100, gold)
        except Exception:  # noqa: BLE001
            log.exception("2/3 余额推送失败 userid=%s", sess.userid)

    def _push_removed_guids(self, guids: list[bytes]) -> None:
        """推 4/21：把一批 guid 从客户端**所有容器**摘掉（卖出/消耗）。

        官服抓包（`live_s2c_20261025_184307`，call=180）里，卖掉两条鱼
        之后紧跟一条 `4/21` 推送，args 恰好是那两个鱼 guid：
        `[{"type":"guid16[]", "value":["8e17…","dd59…"]}]`。

        客户端 `aedpdgpbcho.pagenilfpij`（RVA 0x51ed50）的 `param_3 == 0x15`
        分支把数组交给 `eegjkjenhoe.ndebnoanonb(guids)`（RVA 0x1142d50），
        从容器字典里移除这些 guid —— 这就是「卖掉的鱼立刻从鱼护/鱼市
        列表消失」的唯一通道。**不推的话客户端只更新钱包，列表不动**
        （20/2 的 303 只有 guid/金额/结果码，没有删除语义）。
        """
        if not guids or self._conn is None:
            return
        payload = px.REQUEST_PREFIX + px.encode_args(
            [px.enc_guid_array([bytes(g) for g in guids])], tail=1)
        try:
            self._conn.push(4, 21, payload)
            log.info("4/21 推送移除 guid %d 条", len(guids))
        except Exception:  # noqa: BLE001
            log.exception("4/21 推送移除失败")

    def _push_vitals(self, sess: PlayerSession) -> None:
        """2/2 updates HUD player condition; profile307 carries the same state."""
        if self._conn is None:
            return
        try:
            self._conn.push(2, 2, vitals.push_payload(
                vital_state.snapshot(sess.userid),
                game_clock_offset=vitals.WORLD_CLOCK_OFFSET))
        except Exception:
            log.exception("2/2 玩家体力同步失败 userid=%s", sess.userid)

    def _air_temperature(self, sess: PlayerSession) -> float | None:
        """当前地图此刻的气温（℃）；失败时返回 None，不影响状态推进。"""
        try:
            place = sess.place or places.load(sess.userid) or DEFAULT_PLACE
            return weather.air_temperature(place)
        except Exception:  # noqa: BLE001 - 天气异常不能阻断体力/饥饿
            log.exception("读取当前地图气温失败 userid=%s", sess.userid)
            return None

    def _refresh_vitals_environment(self, sess: PlayerSession) -> None:
        """登录/进图后立刻采用目标地图气温，并顺带推进在线时间。"""
        air = self._air_temperature(sess)
        if air is None:
            return
        try:
            vital_state.refresh_environment(sess.userid, air)
        except LookupError:
            return
        except Exception:  # noqa: BLE001
            log.exception("刷新玩家温度失败 userid=%s", sess.userid)

    def _eat_hot_meal(self, args: bytes, sess: PlayerSession) -> bytes:
        """3/13 野外厨房热饭：每个游戏日一次，体力/饱食/温度条回满。

        客户端请求 `[str8 kitchen_XX]`，成功响应为 void（模板 payload 00）。
        冷却是正常业务拒绝，不能断连接；也不回错误码——客户端
        `dchjlkidjdc.lapcaibjebj` 的文案表里没有
        `kOperationResult_FoodAidAvailableOnceADay`（该字面量在整个
        GameAssembly.dll 里没有任何引用），回任何码都只会弹「发生内部错误
        （错误代码：ORE…）」。按用户要求冷却期静默成功：回 null、不改状态、
        不推 2/2，客户端不会弹任何提示。
        """
        try:
            values, _tail = px.decode_args(args)
        except ValueError:
            raise RpcError("热饭请求参数无效。") from None
        if (len(values) != 1 or values[0][0] != px.T_STRING
                or not isinstance(values[0][1], str)):
            raise RpcError("热饭请求参数无效。")
        kitchen = values[0][1]
        if kitchen not in vital_state.HOT_MEAL_KITCHENS:
            raise RpcError("这里没有可以使用的野外厨房。")
        place = sess.place or places.load(sess.userid) or DEFAULT_PLACE
        if place not in vital_state.HOT_MEAL_PLACES:
            raise RpcError("只有克马羚诺也湖、埃尔克湖和惟有诺克河有野外厨房。")
        result = vital_state.hot_meal(
            sess.userid, kitchen, weather.day_number(),
            air_temperature=self._air_temperature(sess))
        if not result["ok"]:
            if result["reason"] == "cooldown":
                log.info("野外厨房热饭冷却，静默处理 userid=%s kitchen=%s",
                         sess.userid, kitchen)
                return b"\x00"
            raise RpcError("热饭暂时不可用，请稍后再试。")
        self._push_vitals(sess)
        log.info("野外厨房热饭 userid=%s kitchen=%s 游戏日=%s",
                 sess.userid, kitchen, result["game_day"])
        return b"\x00"

    @staticmethod
    def _validate_food_request(args: bytes) -> None:
        # Exactly (container:Int32, item:Guid), restricted to the backpack.
        if (len(args) != 25 or args[:3] != b"\x02\x00\x0d"
                or args[7] != 0x0c or args[24] not in (0, 1)
                or struct.unpack_from("<i", args, 3)[0] != BACKPACK_CONTAINER):
            raise RpcError("请从背包中使用食物或饮料。")

    def _consume_food(self, sess: PlayerSession, args: bytes) -> bytes | None:
        """Use one serving and update inventory and HUD from a single commit."""
        guid = first_arg_guid(args)
        if guid is None:
            return None
        request_id = getattr(sess, "rpc_request_id", None)
        prior = vital_state.recall_consume(sess.userid, request_id) if request_id else None
        if prior is not None and prior["item"]["guid"] != guid:
            raise RpcError("重复请求的物品不一致，请重新操作。")
        if prior is not None and prior.get("reason") == "player_full":
            # The recorded refusal is authoritative even if definitions or
            # food rules were changed after the original request.
            self._validate_food_request(args)
            raise RpcOperationError(55)
        row = inventory.find_by_guid(sess.userid, guid)
        template = None
        element = None
        if row is not None:
            system_id = str(row["item_id"])
        else:
            element = self._backpack_template_map().get(guid)
            if element is None and prior is None:
                return None
            if element is not None:
                tid = int.from_bytes(element[1:5], "little")
                fields, _ = dtomodel.decode_body(items.layouts(), tid, element, 5)
                system_id = items.def_index_map().get(int(fields[dtomodel.FIELD_DEF]), "")
                template = {"item_id": system_id, "count": int(fields.get(dtomodel.FIELD_COUNT) or 0)}
            else:
                system_id = prior["item"]["item_id"]
        info = items.item_definition(system_id)
        if info is None or int(info[1]) != 26:
            return None
        self._validate_food_request(args)
        policy = vitals.food_policy(system_id)
        if policy is None:
            raise RpcError("此物品是烹调原料，不能直接食用。")
        # A request replay is checked by the state ledger, including exhausted
        # items. An ordinary request must still identify an owned top-level item.
        if prior is None:
            element = self._element_for_guid(sess, guid)
            if element is None:
                raise RpcError("食物已用完或不在背包中。")
            fields, _ = dtomodel.decode_body(items.layouts(), 128, element, 5)
            if fields.get(dtomodel.FIELD_CONTAINER, 0) != BACKPACK_CONTAINER or fields.get("odflendafcg"):
                raise RpcError("请先将物品放回背包再使用。")
        progression.session_touch(sess.userid)  # Settle old timers before granting a new drink.
        result = vital_state.consume(sess.userid, guid, policy["effect"], request_id=request_id,
                                     template=template, food_kind=policy["kind"])
        if not result["ok"]:
            if result["reason"] == "player_full":
                # Invoke the native localized "Fisherman is full" callback.
                raise RpcOperationError(55)
            raise RpcError("食物已用完或此次使用请求无效。")
        # 统计页「食物」页的「吃完」列：每成功吃下一份 +1。按请求 id 去重，
        # 客户端重发同一条 4/8 不会重复计数。
        try:
            itemstats.bump(sess.userid, "eat", system_id, request_id)
        except Exception:  # noqa: BLE001
            log.exception("记录食用统计失败 item=%s", system_id)
        self._push_vitals(sess)
        # A replay can be older than later successful uses: send current
        # inventory rather than restoring the historical receipt count.
        element = self._element_for_guid(sess, guid, touch=True)
        if element is None:
            return use_item_ok(remove_guids=[guid])
        return use_item_ok(added=[element])

    def _schedule_profile_push(self, sess: PlayerSession, delay: float = 0.5) -> None:
        """补推 2/1 profile（含 1506 旅行权益）。

        客户端在地图选择界面初始化时会缓存当前水体的访问状态；重登直接
        进旅行图时，1/14 响应里的 profile 可能晚于该缓存，表现为「旅途
        时间还在但提示旅结束、不能抛竿」，切到别的图再回来才恢复。登录
        后和进图后各补推一次，让权益列表在场景初始化前后都刷新。

        使用同步 push（不再起后台线程）：线程会在连接结束/测试拆除后
        仍持有数据库连接，Windows 下会让临时库无法删除。
        """
        del delay  # 保留调用方签名；同步 push 不需要延时。
        self._push_profile(sess)

    def _push_profile(self, sess: PlayerSession) -> None:
        """2/1 refreshes the player's whole profile, including rights and activity.

        Client dispatcher 0xb2f6c0 case 1 calls 0xb30650 -> 0x68e1a0;
        case 3 is the captured 2/3 wallet update in the same dispatcher.
        """
        if self._conn is None:
            return
        try:
            payload = px.REQUEST_PREFIX + px.encode_args([self._profile(sess)], tail=1)
            self._conn.push(2, 1, payload)
        except Exception:
            log.exception("2/1 玩家资料推送失败 userid=%s", sess.userid)

    # ---------------------------------------------------------------- 鱼市

    def _market(self, sess: "PlayerSession", cmd: str, args: bytes) -> bytes:
        """鱼市（fmarket）与咖啡厅订单：20/1 询价、20/2 卖出、20/3 订单、20/4 交付。

        协议真值与价格算法见 `rf4server/market.py` 顶部说明。客户端在鱼市
        界面里对**鱼护里的鱼**发 20/1 拿每条鱼的价格（`RUIMarketTrayWidget`
        把 302 的 int64 求和显示「总价」），点「卖出」时发 20/2；20/2 才真
        正扣鱼、加钱。

        20/3/20/4 是**咖啡厅订单**（不是玩家挂单）：
        `RUICafeOffersExplorerPanel` 发 20/3 拿 301[]（每图 10 条），
        选好鱼后发 20/4 = `[marketId, 订单guid, 鱼guid[]]` 交付，
        回 300 = `(金额分, 结果码)`。订单生成/刷新规则见 `rf4state/cafe.py`。
        """
        market_id, guids = fish_market.parse_request(args)
        current = places.load(sess.userid)
        if cmd in ("20/3", "20/4"):
            return self._cafe(sess, cmd, market_id, guids, current)
        log.info("%s 鱼市 market=%s 鱼=%d 条", cmd, market_id or "?", len(guids))
        if cmd == "20/1":
            rows = [self._market_fish(sess, guid, current) for guid in guids]
            return fish_market.price_reply(
                [(guid, cents, fish_market.is_spoiled(row.get("caught_at")) if row else False)
                 for guid, cents, row, _code in rows], cents=True)

        def price_for(row):
            place = (current or row.get("place") or "").strip() or None
            cents, price_row = fish_market.price_cents(
                place, row.get("system_id"), int(row.get("weight_g") or 0),
                caught_at=row.get("caught_at"))
            return cents if price_row is not None else None

        def prepare_sale(results):
            codes = {"ok": fish_market.SELL_OK, "no_price": fish_market.SELL_NO_PRICE}
            out = [(guid, silver, codes.get(status, fish_market.SELL_NOT_FOUND))
                   for guid, silver, status in results]
            return results, fish_market.sold_reply(out, cents=True)

        # Pending residents contend with 14/5 in the same transaction. Include
        # reply encoding so a failed response cannot commit a partial sale.
        try:
            results, reply = corf.sell(
                sess.userid, guids, price_for, cents=True,
                on_pending_sell=namedfish.on_kept, prepare=prepare_sale)
        except Exception as exc:
            log.exception("20/2 卖鱼失败，鱼获、居民与钱包已回滚")
            raise RpcError("卖鱼失败，本次鱼获已保留，请重试。") from exc
        sold = [guid for guid, _silver, status in results if status == "ok"]
        total = sum(silver for _guid, silver, status in results if status == "ok")
        if total:
            self._push_wallet(sess)
            log.info("20/2 结算 %.2f 银币，余额 %.2f 银币", total / 100,
                     accounts.get_money(sess.userid) / 100)
        if sold:
            # 官服卖鱼后推 4/21（guid 数组），客户端 `aedpdgpbcho` 的 0x15
            # 分支调 `eegjkjenhoe.ndebnoanonb` 把这些 guid 从**所有容器**
            # 摘掉。不推的话客户端只更新钱包，鱼护/鱼市列表里卖掉的鱼会
            # 一直留着（客户端自己不会删）。
            self._push_removed_guids(sold)
        return reply

    # ------------------------------------------------------------ 咖啡厅订单

    def _cafe_listings(self, place: str, offers: list[dict]) -> bytes:
        """把订单列表编码成 20/3 的响应体（容器 "110" + 301[]）。"""
        entries = [
            fish_market.listing_element(
                o["guid"], place, o["expires_at"], o["species"],
                o["grade"], int(o["weight_g"]) / 1000.0, int(o["count"]),
                (0 if o["grade"] == cafe.GRADE_SUPER else int(o["reward_cents"])))
            for o in offers
        ]
        return fish_market.listings_reply(entries)

    def _cafe(self, sess: "PlayerSession", cmd: str, market_id: str,
              guids: list[bytes], current: str | None) -> bytes:
        """咖啡厅订单：20/3 拉列表（301[]）、20/4 交付（300）。

        * ``market_id`` 是场景里的 ``Cafe.marketID``（与同图鱼市同值），
          按 ``data/cafe_markets.json`` 映射到地图；不认识时退回玩家当前
          所在地图，避免地图列表里的旧市场 id 直接失败。
        * 20/3 每次先 ``cafe.ensure_offers``：补满 10 条（蓝 1 / 星 2 /
          达标 7）、把过期订单按原档位重生成，所以客户端重拉列表就能看到
          「提交后刷新的那条」。
        * 20/4 的 guids：**第一个是订单 guid，其余是要交的鱼**（见
          ``bbpmdcodcee.ggopjkgknin`` 反汇编的写入顺序）。鱼必须来自鱼护
          （`RUICafeOffer*` 只列鱼护里的鱼），且每条都满足
          「同地图 + 同鱼种 + 重量 ≥ 标注重量」；条数 1~订单数量。
        """
        place = cafe.place_for(market_id, current)
        if not place:
            log.info("%s 咖啡厅 market=%s 无地图映射，返回空", cmd, market_id)
            if cmd == "20/3":
                return fish_market.listings_reply([])
            return fish_market.buy_reply(0, fish_market.CAFE_NO_OFFER)
        if cmd == "20/3":
            offers = cafe.ensure_offers(sess.userid, place)
            payload = self._cafe_listings(place, offers)
            log.info("20/3 咖啡厅 market=%s place=%s 订单 %d 条",
                     market_id or "?", place, len(offers))
            return payload

        # 20/4 = 交付
        if not guids:
            return fish_market.buy_reply(0, fish_market.CAFE_NO_OFFER)
        order_guid, fish_guids = bytes(guids[0]), [bytes(g) for g in guids[1:]]
        result = cafe.deliver(sess.userid, place, order_guid, fish_guids)
        status = result["status"]
        if status != "ok":
            if status == "no_offer" and self._cafe_recently_sold(order_guid):
                return fish_market.buy_reply(0, fish_market.CAFE_OK)
            codes = {"no_offer": fish_market.CAFE_NO_OFFER,
                     "expired": fish_market.CAFE_EXPIRED,
                     "bad_fish": fish_market.CAFE_BAD_FISH}
            return fish_market.buy_reply(
                0, codes.get(status, fish_market.CAFE_BAD_FISH))
        cents = int(result["cents"])
        self._push_wallet(sess)
        self._push_profile(sess)
        self._push_removed_guids(fish_guids)
        self._cafe_sold[order_guid] = time.time()
        log.info("20/4 咖啡厅交付 order=%s 鱼=%d 奖励=%d 分",
                 order_guid.hex(), len(fish_guids), cents)
        # **不要**用 20/3 推送刷列表：实测客户端收到 S->C 的 20/3 后 12ms
        # 直接断开连接（2026-11-01 三次复现）。客户端交付成功后只把本地
        # 301 打 flag=1，不会重拉列表；玩家关掉咖啡厅界面再打开时才会重新
        # 发 20/3。这里只做「重复提交静默成功」，避免内部错误弹窗。
        return fish_market.buy_reply(0 if result["currency"] == "gold" else cents, fish_market.CAFE_OK)

    def _cafe_recently_sold(self, guid: bytes) -> bool:
        """该订单是否刚刚被交付过（2 分钟内），用于吞掉重复提交。"""
        now = time.time()
        self._cafe_sold = {g: t for g, t in self._cafe_sold.items()
                           if now - t < 120}
        return bytes(guid) in self._cafe_sold

    def _market_fish(self, sess: "PlayerSession", guid: bytes,
                     current_place: str | None):
        """查一条鱼（鱼护/待入护）的元数据并算价。

        返回 ``(guid, 金额分, 记录, 结果码)``；结果码见
        ``market.SELL_*``。按玩家当前出售水域计价；旧存档缺少当前地图时
        才退回捕获地点。捕获时间用于真实时间超过 24 小时的变质折价。
        """
        row = corf.find(sess.userid, guid)
        if row is None:
            pend = corf.pending(sess.userid, guid)
            if pend is not None:
                row = dict(pend)
        if row is None:
            return guid, 0, None, fish_market.SELL_NOT_FOUND
        place = (current_place or row.get("place") or "").strip() or None
        silver, price_row = fish_market.price_cents(
            place, row.get("system_id"), int(row.get("weight_g") or 0),
            caught_at=row.get("caught_at"))
        if price_row is None:
            return guid, 0, row, fish_market.SELL_NO_PRICE
        return guid, silver, row, fish_market.SELL_OK

    def _purchase_response(self, item_id: str | None = None,
                           guid: bytes | None = None,
                           count: int = 1,
                           sess: "PlayerSession | None" = None,
                           total: int = 0) -> bytes:
        """22/2、22/3 的响应体（类型 804 = mihapfolljh）。

        804 的实际布局有 4 个字段（dto_layouts：
        `lpkikacogfe` string + `iingicaldbk` 物品数组 + `pbhkmflbgfb` 物品数组
        + `iaimladeglm` guid 数组）。

        **2026-10-31 官服抓包（realtime_s2c.bin）确认：官服的 22/2 响应里
        直接带购买到的物品元素**，而且元素里的 `effnpjlfjai` 嵌着一个
        type 166（phcgdkodlka）的「购买上下文」：

            pgdemfofgdm  商店 systemId（如 fishingstore_volhov）
            jfflfjglkhc  int32（官服样例 0x51a3bb）
            oegjbfmmeoe  int32（官服样例 0x0fb0ff）
            phdhnkpngpc  int64 价格（分）
            gbnihpkgjnk  bool
            dhaenhabecc  解锁等级（如 level_005_volhov）

        客户端靠它把物品挂进背包并刷新 UI（官服购买后背包立即出现、银币
        立即扣除）。商店/等级字段私服暂留空（用户确认可以空），价格照填。

        响应结尾只有 **两个 null**（`pbhkmflbgfb`、`iaimladeglm`）——写 3 个
        会让客户端多读一字节、解析错位后断线重连（2026-10-31 实测）。
        """
        default = b"\x01\x24\x03\x00\x00\xff\x00\x00\x00"
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "purchase_response.hex",
        )
        raw = None
        # 有 item_id 时优先按物品 id 构造提示消息；purchase_response.hex
        # 只在没有 item_id 时作为调试覆盖。
        if not item_id:
            try:
                raw = open(path, encoding="utf-8").read()
            except OSError:
                pass
        if raw is not None:
            lines = [ln.split("#", 1)[0].strip() for ln in raw.splitlines()]
            text = "".join(lines).replace(" ", "")
            try:
                return bytes.fromhex(text)
            except ValueError:
                log.warning("purchase_response.hex 解析失败，回退默认响应")
        if item_id:
            try:
                head = b"\x01\x24\x03\x00\x00" + px.enc_str8(item_id)
                element = None
                if sess is not None and isinstance(guid, (bytes, bytearray)) \
                        and len(guid) == 16:
                    try:
                        element = self._element_for_guid(sess, bytes(guid))
                    except Exception:  # noqa: BLE001
                        log.exception("购买回执构造物品元素失败 guid=%s",
                                      bytes(guid).hex())
                if element:
                    element = self._attach_purchase_ctx(element, int(total))
                if element:
                    return head + _item_array([element]) + b"\x00\x00"
                return head + b"\x00\x00\x00"
            except ValueError:
                pass
        return default

    def _attach_purchase_ctx(self, element: bytes, total: int) -> bytes | None:
        """给购买元素挂上 type 166 的购买上下文（官服 22/2 响应同款）。

        商店/等级字段留空字符串（用户确认可以空），价格照填 int64 分。
        解析/重编码失败时返回 None（调用方退回不带元素的旧响应）。
        """
        try:
            lay = items.layouts()
            tid = int.from_bytes(element[1:5], "little")
            if lay.get(tid) is None:
                return None
            fields, _end = dtomodel.decode_body(lay, tid, element, 5)
            fields.pop("_off", None)
            fields["effnpjlfjai"] = {
                "type": 166,
                "fields": {
                    "pgdemfofgdm": "",
                    "jfflfjglkhc": 0,
                    "oegjbfmmeoe": 0,
                    "phdhnkpngpc": int(total),
                    "gbnihpkgjnk": False,
                    "dhaenhabecc": "",
                },
            }
            body = dtomodel.encode_body(lay, tid, fields)
            return b"\x01" + tid.to_bytes(4, "little") + body
        except Exception:  # noqa: BLE001
            log.exception("购买上下文(166)注入失败")
            return None

    def _load_push(self) -> bytes | None:
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "templates",
            "push.json",
        )
        if not os.path.exists(path):
            return None
        raw = json.load(open(path, encoding="utf-8"))
        item = raw.get("14/14")
        return bytes.fromhex(item["payload"]) if item else None

    def _load_reel_state(self) -> bytes | None:
        """官服 14/4「收线完成」响应（471 字节，801 + 钓组状态）。

        与 14/4 模板（772 字节，带 813 上鱼标尺和一条 type 25 鱼获）
        不同：这份响应里没有鱼获物品。客户端收到带鱼获的响应会直接
        打开上鱼结算界面，这就是「14/14 后 7ms 就上鱼」的来源。
        """
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "templates",
            "reel_state.hex",
        )
        try:
            text = "".join(open(path, encoding="utf-8").read().split())
        except OSError:
            return None
        try:
            return bytes.fromhex(text)
        except ValueError:
            log.warning("reel_state.hex 解析失败")
            return None

    def bind(self, conn) -> None:
        self._conn = conn

    @staticmethod
    def _release_bait_quota(st):
        """旧「泡沫拟饵每小时限额」的占位释放。

        2026-11-14 起发鱼改按饵盘批次（``baitplan``），没有泡沫配额；
        保留空实现是为了不改动大量调用点，同时清掉旧状态字段。
        """
        if st is not None:
            st.pop("bait_reservation", None)

    @staticmethod
    def _bite_state_key(context) -> tuple:
        """海图「随时判断」的重判键：饵深(米) + 作动位 + 钓组指纹。

        用户口径（2026-11-14）：海图不是抛竿时判一次空就整杆作废——
        玩家收线换到另一个水层、或者换作动方式继续打状态，仍然要能出鱼。
        只有这三样变了才重判，避免同一状态每秒重复抽签（海图「接口」签
        每杆只抽一次，存在 st["sea_interface_ok"]，重判不会重掷）。

        海图单纯进出拖钓状态沿用本杆判定。
        """
        depth = context.get("bait_depth_m")
        if isinstance(depth, (int, float)) and math.isfinite(float(depth)):
            depth_key = round(float(depth))
        else:
            depth_key = None
        mask = int(context.get("animation") or 0) & baitplan.ANIM_SEA_ACTION
        return (depth_key, mask, baitplan.fingerprint(context))

    def discard_bait_reservations(self):
        """Only call when this session and its accepted fish are discarded."""
        for st in self._rig_states.values():
            st["gen"] += 1
            st.pop("bait_reservation", None)

    def _bait_context(self, userid, rod):
        sess = PlayerSession("", userid, "", 1)
        state = rigs.load(userid, rod)
        if state is None:
            state = self._load_rig(sess, rod)
        state = state or {}
        rig_type = int(state.get("type") or 0)
        comps = state.get("comps") or []
        hooks = {int(c[2]): bytes(c[1]) for c in comps
                 if len(c) >= 3 and int(c[0]) == 12 and isinstance(c[1], (bytes, bytearray))
                 and len(c[1]) == 16 and any(c[1])}
        # 主轴钩 = 槽位 250。海钓钓组的 comps 顺序是辅助钩 1001/1005/1009
        # 排在主钩 250 前面，`_rig_hook` 的兜底才会取第一个类别 12；
        # 这里显式优先 250，保证主轴饵都挂在自己那根钩上。
        # 不能把 `_rig_hook` 的整组兜底结果当成所有主轴饵的钩：57 链斗的
        # 三个钩位是 250/251/252，兜底会取到第一个拟饵的自带钩，导致
        # 250/252 的 GummiMakk 全被指到 251 的钩上（2026-11-18 实测）。
        default_hook = hooks.get(250)
        # 整组兜底只在某个饵自己找不到钩时用（主轴鱼饵 350/351 本来
        # 就靠 250 独立钩；合成钓组里钩只放在 1001 时仍按旧行为取它）。
        # 懒计算：57 链斗的 GummiMakk 都有自己的自带钩，不必每包白跑一次。
        fallback_hook = default_hook
        fallback_ready = default_hook is not None
        foods = []
        for comp in comps:
            if len(comp) < 3 or int(comp[0]) not in (17, 27):
                continue
            guid = comp[1]
            if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16 or not any(guid):
                continue
            sid = self._system_id_of(sess, bytes(guid))
            if sid and sid.startswith("jhead_"):
                # 铅头钩（jig head）自带钩，是「钩」不是「饵」：它挂在主轴
                # 上时由 `_rig_hook` 的自带钩路径取 guid，不能当成一个吃口
                # 的拟饵算进鱼种池（否则会多出一个整串都不吃口的咬钩点）。
                continue
            count = self._item_count_of(sess, bytes(guid)) if int(comp[0]) == 27 else None
            if not sid or count is not None and count <= 0:
                continue
            slot = int(comp[2])
            # 切换钓组类型后，旧类型专属槽位在客户端钓组面板上不显示；
            # 服务端不能再用它参与发鱼（否则会按“看不见的旧饵”抽鱼种）。
            if not items.bait_slot_visible(rig_type, slot):
                continue
            # 辅助钩组 = 1001..1012，共 3 串，每串 1 个钩 + 3 个饵槽：
            #   1001 钩 + 1002/1003/1004 饵、1005 钩 + 1006/1007/1008 饵、
            #   1009 钩 + 1010/1011/1012 饵。
            # 必须以 1001 为基准：旧公式 (slot-1000)//4+1 会把每串的第 3 个
            # 饵（1004/1008）挤到下一串，1012 更会被算成不存在的第 4 串
            # （hooks[1013] 为空 → 整个饵被丢弃）。
            arm = (slot - 1001) // 4 + 1 if 1001 <= slot <= 1012 else 0
            if arm:
                hook_slot = 1001 + (arm - 1) * 4
            elif slot in (250, 251, 252):
                # 海洋链斗（57）的三个钩位是 250/251/252，每个都是独立的
                # 「海钩或Gummi Makk」槽：钩取本槽位，不能共用 250。
                hook_slot = slot
            else:
                hook_slot = 250
            hook = hooks.get(hook_slot)
            # 拟饵自带钩（gpoaffnjbdo）：主轴/串钩位没有独立钩时用拟饵的钩
            # （海钓 GummiMakk 这类软饵，2026-11-18）。
            if int(comp[0]) == 17 and not hook:
                native = items.lure_hooks_in_element(self._element_for_guid(sess, bytes(guid)))
                if native:
                    hook = native[0]["guid"]
            if hook is None:
                if not fallback_ready:
                    fallback_hook, _kg = self._rig_hook(sess, rod)
                    fallback_ready = True
                hook = fallback_hook
            if hook:
                foods.append({"id": sid, "guid": bytes(guid), "slot": slot,
                              "cls": int(comp[0]), "arm": arm,
                              "hook_slot": hook_slot, "hook_guid": hook})
        main = next((f for f in foods if f["slot"] == 300), None)
        if main is None:
            main = next((f for f in foods if not f["arm"]), None)
        st = self._rig_state(userid, rod) or {}
        mount_def = items.rig_mount_def(rig_type) or {}
        mount = int(state.get("mount") or mount_def.get("default") or 0)
        # 浮漂深度设置（17/12，厘米）→ 米；手竿发鱼要求「浮钓深度 ≥ 饵盘值」。
        bobber_cm = (state.get("settings") or {}).get("cjdcmkigbce")
        bobber_depth_m = (float(bobber_cm) / 100.0
                          if isinstance(bobber_cm, (int, float)) else None)
        cast_at = st.get("cast_at")
        fresh = bool(st.get("env_fresh"))
        lure_mask = st.get("lure_recent_mask") if fresh else None
        if lure_mask:
            # 路亚状态记忆也要按时间戳过期：空闲时 14/7 可能十几秒一包，
            # 不能因为「没有新包来」就把上一杆/上一次动作一直当有效。
            memory = float(baitplan.lure_config().get("memory_s") or 0.0)
            shown_at = float(st.get("lure_mask_at") or 0.0)
            if not shown_at or time.time() - shown_at > memory:
                lure_mask = 0
        return {"rig_type": rig_type, "mount": mount, "foods": foods, "main": main,
                "arms": [f for f in foods if f["arm"]],
                # 水深：14/7 的 halihhfpmih（水面−下方地形/碰撞面），淡水
                # 底钓的「底深」用它；海图水层改用 bait_depth_m（饵深）。
                # 作动位：14/7 的 lanebkckgpi（海图底层运动/抽停；淡水路亚
                # 的收线/拖钓/抽竿也都在这一个字段里）。
                # 只有本杆已经收到过 14/7（fresh）才提供，避免用上一杆
                # 的水深/动作判定新一杆（换点到浅水仍按旧深水出鱼）。
                "depth_m": st.get("qualification_depth_m") if fresh else None,
                "bait_depth_m": st.get("bait_depth_m") if fresh else None,
                "animation": st.get("qualification_animation") if fresh else None,
                # 淡水路亚：最近 memory_s 秒内出现过的作动位（抽竿动作是
                # 瞬时的，14/7 每秒一包，按单帧判定会漏掉）。空闲时客户端
                # 可能十几秒才发一条 14/7，所以这里按时间戳再兜一次过期。
                "lure_animation": lure_mask,
                "cast_age_s": (time.time() - float(cast_at)) if cast_at else None,
                "sea_interface_ok": bool(st.get("sea_interface_ok")),
                "no_action_ok": bool(st.get("no_action_ok")),
                "bobber_depth_m": bobber_depth_m}

    def _broadcast_chat(self, payload: bytes, *, userid: int | None = None,
                        place: str | None = None, public_chat: bool = False) -> int:
        conn = self._conn
        if conn is None or not conn.active:
            return 0
        hub = getattr(conn, "_sessions", None)
        if hub is not None:
            return hub.broadcast(24, 27, payload, userid=userid, place=place, public_chat=public_chat)
        # Offline tools can bind a single connection without a session hub.
        session = getattr(conn, "session", None)
        if userid is not None and (session is None or session.userid != userid):
            return 0
        if place is not None and (session is None or session.place != place):
            return 0
        conn.push(24, 27, payload)
        return 1

    def _publish_record_notices(self, sess: PlayerSession, fish_guid: bytes, *,
                                notify: bool = True) -> None:
        # claim is deliberately after COMMIT; a disconnected listener or a
        # failed optional message must never undo a landed fish or award XP twice.
        # notify=False 只吞掉公屏播报，事件仍然 claim 掉（不重播），鱼获、
        # 经验、鱼护和纪录表都不受影响：用于「已判离场/咬钩超时的旧鱼被
        # 14/4 兜底反查结算」的场景，玩家并没有看到这条鱼的上鱼界面。
        events = recordnotifications.claim(sess.userid, fish_guid)
        if not notify:
            if events:
                log.info("鱼获纪录播报跳过（已离场旧鱼被兜底结算）userid=%s fish_guid=%s kinds=%s",
                         sess.userid, bytes(fish_guid).hex(),
                         ",".join(event["kind"] for event in events))
            return
        for event in events:
            if event["kind"] == "personal":
                continue
            try:
                if event["kind"] in ("pond", "trophy", "super") and not event["place"]:
                    continue
                self._broadcast_chat(chat.record_notice(event),
                    place=event["place"] if event["kind"] in ("pond", "trophy", "super") else None)
            except Exception:  # noqa: BLE001
                log.exception("鱼获纪录通知失败 kind=%s userid=%s", event["kind"], sess.userid)

    def _nav_room(self, sess, name, region="CN"):
        hub = getattr(self._conn, "_sessions", None)
        users = hub.online_count(sess.place, public_chat=True) if hub is not None else 1
        source = self.tpl.navs.get(name) if region == "CN" else None
        return chat.room_with_count(source or nav_object(name, region=region), users)

    def _chat_room(self, sess: PlayerSession, name: str | None = None, *,
                   region="CN") -> bytes:
        place = sess.place or places.load(sess.userid) or DEFAULT_PLACE
        self._set_session_place(sess, place)
        if name:
            self._chat_nav, self._chat_place, self._chat_region = name, place, region
        row = room_state.current(sess.userid)
        self._chat_channel = row["id"] if row else None
        if row is not None:
            hub = getattr(self._conn, "_sessions", None)
            online = {s["userid"] for s in hub.admin_online()} if hub else {sess.userid}
            return chatrooms.room(row, online)
        if not self._chat_nav or self._chat_place != place:
            # Official 24/3 is null until the first location-based 24/1 join.
            # A map ID is not a nav localization key and would show an internal ID.
            return b"\x00"
        return self._nav_room(sess, self._chat_nav, self._chat_region)

    def _set_session_place(self, sess: PlayerSession, place: str) -> None:
        if self._chat_place != place:
            self._chat_nav, self._chat_place = None, None
        sess.place = place

    def _send_chat(self, sess: PlayerSession, args: bytes) -> None:
        try:
            text = chat.parse_text(args)
        except (ValueError, UnicodeError):
            log.warning("拒绝无效聊天消息 userid=%s", sess.userid)
            return None
        request_id = getattr(sess, "rpc_request_id", None)
        if request_id is not None and request_id in self._chat_requests:
            return None
        place = sess.place or places.load(sess.userid) or DEFAULT_PLACE
        self._set_session_place(sess, place)
        row = room_state.current(sess.userid)
        channel_id = row["id"] if row else None
        if self._chat_channel != channel_id:
            # Another session switched rooms, or the owner deleted this one.
            # Wait for the client's room refresh before routing its next text.
            return None
        payload = chat.push(chat.message(0, sess.userid, text=text), channel=channel_id or "")
        if request_id is not None:
            self._chat_requests[request_id] = None
            if len(self._chat_requests) > 512:
                self._chat_requests.pop(next(iter(self._chat_requests)))
        # Empty channel matches the native public model even when recipients
        # are at different nav points. The server scopes public chat by water.
        if row is not None:
            for userid in room_state.members(channel_id):
                self._broadcast_chat(payload, userid=userid)
        else:
            self._broadcast_chat(payload, place=place, public_chat=True)
        return None  # Native 24/10 is one-way; the transport still sends ACK.

    def _card_action(self, cmd: str, args: bytes, sess: PlayerSession) -> bytes:
        """Native card actions encode their DTO800 before committing ownership."""
        prepared = {}
        def response(connection, result):
            if cmd == "27/1":
                prepared["guids"] = [row["guid"] for row in result["sales"]]
                prepared["payload"] = cardcollection.update(
                    sess.userid, removed=prepared["guids"], connection=connection)
            elif cmd == "27/4":
                prepared["guids"] = [result["deck"]["guid"]]
                prepared["payload"] = cardcollection.update(
                    sess.userid, prepared["guids"], connection=connection, sealed=True,
                    rewarded=result["awarded"])
            else:
                deck = result.get("deck")
                changed = ([deck["guid"]] if deck else []) + [result["card"]["guid"]]
                removed = [result["legacy_alias"]] if result.get("legacy_alias") else []
                removed += result.get("retired", [])
                prepared["guids"] = changed + removed
                prepared["payload"] = cardcollection.update(sess.userid, changed, removed, connection=connection)
        def perform(connection):
            if cmd == "27/1":
                guids, quote = cardprotocol.parse_sell(args)
                cardstorage.sell_cards(sess.userid, guids,
                    lambda row: cardprotocol.sale_price(row["item_id"]),
                    quoted_cents=quote, prepare=response)
            elif cmd == "27/4":
                cardstorage.seal(sess.userid, cardprotocol.parse_seal(args), prepare=response)
            elif cmd == "27/2":
                cardstorage.collect(sess.userid, *cardprotocol.parse_collect(args), prepare=response)
            else:
                cardstorage.remove(sess.userid, cardprotocol.parse_remove(args), prepare=response)
            return prepared
        def refresh(connection, guids):
            present = {obj["fields"][dtomodel.FIELD_GUID]
                       for obj in cardcollection.objects(sess.userid, guids, connection=connection)}
            return cardcollection.update(sess.userid, [g for g in guids if g in present],
                [g for g in guids if g not in present], connection=connection, sealed=cmd == "27/4")
        try:
            payload = cardstorage.execute_request(sess.userid, getattr(sess, "rpc_request_id", None),
                                                  cmd, args, perform, refresh)
        except (ValueError, LookupError, OverflowError) as exc:
            log.warning("卡牌操作被拒绝 command=%s userid=%s reason=%s", cmd, sess.userid, exc)
            raise RpcError("卡牌状态或报价已变化，请刷新后重试；已入册的卡须先移出，才能出售。") from exc
        except Exception as exc:
            log.exception("卡牌操作失败，事务已回滚 command=%s userid=%s", cmd, sess.userid)
            raise RpcError("卡牌操作暂时失败，请稍后重试。") from exc
        if cmd in ("27/1", "27/4"):
            self._push_wallet(sess)
        return payload

    def _skill_bonus(self, userid: int | None,
                     rig: bytes | None) -> dict | None:
        """按某根竿的竿型/钓组类型/卷线器算钓鱼大类加成。

        **大类归属看竿型**（用户口径）：手杆/博洛尼亚/赛杆吃浮子钓鱼技能，
        纺车/枪柄/抽停竿吃纺车钓法技能，飞德/派克/鲤鱼（及打窝/测深）竿吃
        水底钓鱼技能，柳叶亮片/船竿吃海洋钓鱼技能；竿型判不出时退回按
        钓组类型判断。四类都不沾返回 None，发鱼逻辑保持原样；命中时返回
        :func:`rf4state.skills.fishing_skill_bonus` 的字典：大类进度
        100%~120% 的体型、120%~200% 的稀有概率，以及按描述落地的子技能
        加成（抛投/可控性/技术/渔获量）。读取失败按“无加成”处理，
        绝不能让钓鱼链路断掉。
        """
        if userid is None or not isinstance(rig, (bytes, bytearray)) \
                or len(rig) != 16:
            return None
        try:
            sess = PlayerSession("", int(userid), "", 1)
            state = rigs.load(sess.userid, bytes(rig))
            if state is None:
                # 还没动过钓组的竿：按物品定义/当前元素推导默认 rig_type，
                # 否则 14/14 抽鱼时会把浮钓当成“未知钓组”而漏掉加成。
                state = self._load_rig(sess, bytes(rig))
            state = state or {}
        except Exception:  # noqa: BLE001
            log.exception("读取钓组失败，钓具技能加成按无处理")
            return None
        try:
            rig_type = int(state.get("type") or 0)
        except (TypeError, ValueError):
            return None
        # 竿型技能（702/708/715 与 501/503/507）看竿的物品 id；卷线器技能
        # （514 的纺车轮、701/709/717/718/721）看卷线器物品 id。
        rod_id = reel_id = None
        for key, guid in (("rod", bytes(rig)), ("reel", state.get("reel"))):
            if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16 \
                    or not any(guid):
                continue
            try:
                # Captured backpack equipment has no purchase row. Resolve its
                # definition through the same account/template path as rig parts.
                item_id = self._system_id_of(sess, bytes(guid))
            except Exception:  # noqa: BLE001
                log.exception("读取 %s 物品失败，忽略该部件加成", key)
                continue
            if key == "rod":
                rod_id = item_id
            else:
                reel_id = item_id
        style = skill_state.rod_fishing_style(rod_id)
        if style not in ("float", "spin", "bottom", "sea") and not (
                skill_state.is_fishing_rig(rig_type)):
            return None
        try:
            return skill_state.fishing_skill_bonus(int(userid), rig_type,
                                                   rod_id, reel_id)
        except Exception:  # noqa: BLE001
            log.exception("计算钓具技能加成失败，按无加成处理")
            return None

    def _rig_state(self, uid: int | None, rig: bytes | None) -> dict | None:
        """取（或新建）某根竿的钓鱼状态。

        key = (userid, 竿 guid)。竿 guid 无效或没有账号时返回 None
        （调试/直推 14/14 的场景没有竿，不需要记录状态）。
        """
        if uid is None or not isinstance(rig, (bytes, bytearray)) \
                or len(rig) != 16:
            return None
        key = (int(uid), bytes(rig))
        st = self._rig_states.get(key)
        if st is None:
            st = self._rig_states[key] = dict(self._RIG_STATE_DEFAULTS)
        return st

    def _rig_of(self, args: bytes | None,
                fallback: bytes | None = None) -> bytes | None:
        """取请求里的竿 guid；解析不出时回退 fallback / `_last_rig`。

        14/2/14/3/14/4/14/7/14/8/14/9/14/11/14/12 和 17/9 的第一个
        guid 都是竿 guid（`rod_rigs.rod_guid`，也就是 14/14 推给
        `Fisher.setBite` 的那个 guid），多杆时可以据此区分是哪根竿。
        """
        rig = first_arg_guid(args) if args else None
        if isinstance(rig, (bytes, bytearray)) and len(rig) == 16:
            return bytes(rig)
        if isinstance(fallback, (bytes, bytearray)) and len(fallback) == 16:
            return bytes(fallback)
        return self._last_rig

    def _reset_bite_state(self, sess: PlayerSession, reason: str) -> None:
        """清空某个账号所有竿的咬钩/搏鱼/补鱼状态（切图、重进场景时调用）。

        换图后旧地图的 14/14 推送线程必须作废（每根竿的 `gen` +1），否则
        它会按旧地图抽到的鱼继续推送、`_maybe_rehook` 也会拿旧地图的
        鱼补钩——玩家就会在新地图里钓到不属于这张图的鱼（用户反馈）。
        已经在鱼护里的鱼、钓组配置、`_last_rig` 都不受影响。
        """
        uid = sess.userid
        dropped = None
        cleared = 0
        for key in list(self._rig_states):
            if key[0] != uid:
                continue
            st = self._rig_states.pop(key)
            self._release_bait_quota(st)
            # 推送线程持有同一个 dict，改 gen 才能让它 `alive()` 返回
            # False 退出；只删字典项是作废不了线程的。
            st["gen"] += 1
            st["in_water"] = False
            dropped = dropped or st.get("fish")
            cleared += 1
        detail = ""
        if dropped:
            detail = "（丢弃未上鱼的 %s%s）" % (
                dropped.get("name_cn") or "", dropped.get("species") or "?")
        log.info("%s：已清空 %d 根竿的咬钩/补鱼状态%s", reason, cleared, detail)

    def _await_bottom_before_bite(self, rig: bytes, userid: int | None,
                                  cast_at: float, token: object,
                                  hook_guid: bytes | None,
                                  hook_strength: float | None,
                                  distance: float | None,
                                  in_water: bool,
                                  validate_gear: bool,
                                  retry_changed_gear: bool) -> None:
        """底钓抛竿后先等 14/7 的底部静止位（0x800），到底后才抽鱼。

        用户口径（2026-11-17）：钓组抛下去时**不能立刻抽鱼**，必须等饵
        落到水底。14/2 兜底与 14/3 归位会各调度一次同一杆，用
        `bottom_wait_token` 保证同一次抛竿只有一个等待线程，不会抽两次。
        超时（默认 12 秒）兜底放行，避免客户端不发 14/7 时整杆不出鱼。
        """
        key = (int(userid), bytes(rig)) if userid is not None else None
        conn = self._conn
        deadline = (cast_at or time.time()) + BITE_SETTLE_TIMEOUT_S
        while True:
            if self._conn is not conn:
                return
            st = self._rig_states.get(key) if key else None
            if st is None or st.get("bottom_wait_token") is not token:
                return
            if not st.get("in_water") or st.get("landing_pending"):
                st["bottom_wait_token"] = None
                return
            if st.get("settled_now"):
                break
            if time.time() >= deadline:
                log.info("底钓抽鱼守门超时 %.0f 秒：14/7 未报底部静止，"
                         "按当前状态抽鱼（竿 %s）",
                         BITE_SETTLE_TIMEOUT_S, bytes(rig).hex()[:8])
                break
            time.sleep(0.2)
        st = self._rig_states.get(key) if key else None
        if st is None or st.get("bottom_wait_token") is not token:
            return
        st["bottom_wait_token"] = None
        log.info("底钓饵已到底（14/7 0x800）：开始抽鱼并推 14/14（竿 %s）",
                 bytes(rig).hex()[:8])
        # 到底之后才走正常抽鱼/推送流程；不再重复等待。
        self._schedule_bite(rig, userid, delay=BITE_CAST_DELAY,
                            hook_guid=hook_guid, hook_strength=hook_strength,
                            distance=distance, in_water=in_water,
                            validate_gear=validate_gear,
                            retry_changed_gear=retry_changed_gear,
                            wait_bottom=False)

    @_serialize_bite
    def _schedule_bite(self, rig: bytes, userid: int | None = None,
                       delay: float | None = None,
                       hook_guid: bytes | None = None,
                       hook_strength: float | None = None,
                       distance: float | None = None,
                       in_water: bool = False,
                       cfg: dict | None = None,
                       validate_gear: bool = False,
                       retry_changed_gear: bool = False,
                       apply_lure_delay: bool = True,
                       wait_bottom: bool = False) -> None:
        """14/2 抛竿后推送 14/14 咬钩（带“客户端没建鱼就重推”的循环）。

        客户端 `deghjmihlcf.bjkkdngcmfm` 的判定（RVA 0x797400）：
        14/14 的 arg0 必须等于 `Fisher` **当前手持竿**的 guid，不一致时
        直接回 14/12 状态 6（“不是本账号的鱼”），根本不建鱼；一致才
        `Fisher.setBite(guid)` 找钓具、`kieibhlheed == 2`（已抛竿待咬钩）
        时创建鱼实体，否则回状态 3。

        `cfg` 用于**切竿补推**：把该竿之前咬钩抽到的那条鱼原样再推一次，
        不能重新抽（否则模型和结算会变成两条不同的鱼）。

        `wait_bottom` 只给底钓的抛竿路径（14/2、14/3）用：先把整次调度
        挂到后台线程，等 14/7 报底部静止（0x800、饵已到底）之后才回来
        抽鱼并推送。脱钩补鱼/续口/切竿补推不传，保持立即抽鱼。
        """
        tpl = self._push_tpl
        conn = self._conn
        if tpl is None or conn is None:
            return
        if not isinstance(rig, (bytes, bytearray)) or len(rig) != 16:
            # 没有竿 guid 就没法让客户端 `Fisher.setBite` 找到钓具；
            # 也说明这次调用不带竿上下文（多杆状态无法归属），直接放弃。
            log.warning("14/14 调度缺少有效竿 guid，跳过")
            return
        rig = bytes(rig)
        # 每条咬钩的鱼从两条路取：
        #  1) 随机发鱼（`data/bite_random.json` 配了当前地图就优先）——
        #     每次咬钩按权重抽鱼种、按概率带抽稀有度、按体重表四条线抽重量；
        #  2) 否则回退 `data/bite_fish.json` 的固定鱼（`places.<地图>` 覆盖
        #     全局那条）。
        # `self._bite_cfg` 只代表“固定鱼功能是否启用”，随机发鱼独立开关。
        # 本竿的状态：多杆同时在水里时，鱼 cfg / 推送批次 / 回执计数
        # 都必须各存各的。
        st = self._rig_state(userid, rig)
        reuse = cfg is not None
        if st is not None and (st.get("landing_pending")
                               or (in_water and not st["in_water"])):
            return
        # 本竿钓法：落水保护只给浮钓（手竿）与底钓（水底），底钓还要等
        # 14/7 的「底部静止」位。读不到钓组就按不保护处理，不能因为一次
        # 读库失败把整杆的咬钩卡死。
        rig_style = None
        if userid is not None:
            try:
                rig_style = baitplan.style(
                    int((rigs.load(userid, rig) or {}).get("type") or 0))
            except Exception:  # noqa: BLE001
                rig_style = None
        need_settle = rig_style == "水底"
        # 同一根竿同一轮咬钩只允许一个“活跃”的 14/14（官服抓包 21 次抛竿
        # 对应 21 条 14/14，1:1；私服以前是 1:5）。
        #   * 新鱼调度（14/2 兜底 / 14/3 / 脱钩补鱼）：本竿已经有一条被
        #     客户端接受的鱼时直接跳过。14/2 的 8 秒兜底和 14/3 的 0.35 秒
        #     调度都走这里，先到的占位，后到的自动让位。
        #   * 复用调度（切竿补推)：客户端已经建过鱼就不再推，否则它回
        #     状态 6，还会把已经建好的鱼实体重置（鱼看起来不动）。
        if st is not None:
            if reuse:
                if cfg.get("_bite_guid", st["fish_guid"]) != st["fish_guid"]:
                    return
                if st["ack8_at"] is not None or st["accepted_fish"] is not None:
                    log.info("14/14 复用调度跳过：本竿客户端已有鱼（竿 %s，"
                             "ack8=%s，accepted=%s）", rig.hex()[:8],
                             "1" if st["ack8_at"] else "0",
                             "1" if st["accepted_fish"] is not None else "0")
                    return
            elif st["accepted_fish"] is not None or st["push_cfg"] is not None:
                log.info("14/14 新鱼调度跳过：本竿已有客户端接受的鱼（竿 %s）",
                         rig.hex()[:8])
                return
        # 底钓抽鱼时机（用户 2026-11-17 口径）：抛竿后**先不抽鱼**，等
        # 14/7 报「底部静止」（0x800，饵已落到水底）之后再由后台线程回来
        # 抽鱼并推送。同一次抛竿（cast_at）只允许一个等待线程：14/2 兜底
        # 与 14/3 归位重复调度时，后到的直接让位，不会各抽一次。
        if wait_bottom and st is not None and not reuse and need_settle:
            cast_at = float(st.get("cast_at") or 0.0)
            if (st.get("bottom_wait_token") is not None
                    and st.get("bottom_wait_cast") == cast_at):
                log.info("底钓等待饵到底：已有等待线程，跳过重复调度（竿 %s）",
                         rig.hex()[:8])
                return
            token = object()
            st["bottom_wait_cast"] = cast_at
            st["bottom_wait_token"] = token
            log.info("底钓抛竿：等 14/7 报底部静止后再抽鱼（竿 %s）",
                     rig.hex()[:8])
            threading.Thread(
                target=self._await_bottom_before_bite,
                args=(rig, userid, cast_at, token, hook_guid, hook_strength,
                      distance, in_water, validate_gear, retry_changed_gear),
                daemon=True).start()
            return
        if reuse:
            # 切竿补推：原样复用这根竿之前咬钩抽到的那条鱼，绝不能重新
            # 抽（否则 14/14 的鱼和 14/4 结算会变成两条不同的鱼）。
            if st is not None and not cfg.get("raw_sample"):
                st["fish"] = cfg
            log.info("14/14 切竿补推复用本竿的鱼（竿 %s）：%s",
                     rig.hex()[:8],
                     biterandom.describe(cfg) if cfg.get("randomized")
                     else bitefish.describe(cfg, distance))
        else:
            cfg = self._bite_cfg
        if not reuse and userid is not None:
            try:
                place_now = places.load(userid)
                if place_now is None:
                    place_now = DEFAULT_PLACE
                    places.save(userid, place_now)
            except Exception:  # noqa: BLE001
                log.exception("读取当前地图失败")
                place_now = None
            try:
                # userid 用于发鱼保底：命中 200/600/700/800 节点时强制
                # 星鱼/蓝冠/稀有星/稀有蓝（计数在 14/4 上鱼时推进）。
                # bonus = 浮钓/纺车钓法加成（其它钓组为 None）：星鱼率、
                # 稀有鱼种权重、体型/渔获量、鱼力量、抛投距离都按它缩放。
                # 同一杆（同 gen）只抽一次：海图没有抽停动作时每次抽签
                # 只有部分杆次会给「接口」，14/2/14/3/14/11 多次调度重复抽
                # 会把接口率抬高。
                # 但**空池不缓存**：海图是随时判断的，玩家收线换水层或
                # 换作动后必须能重新判定出鱼（见下面的 observe 分支）。
                skill_bonus = self._skill_bonus(userid, rig)
                bite_ctx = None
                if (st is not None and st.get("bite_pick_gen") == st["gen"]
                        and st.get("bite_pick")):
                    cfg = st.get("bite_pick")
                else:
                    bite_ctx = self._bait_context(userid, rig)
                    cfg = biterandom.pick(
                        place_now, userid=userid, bonus=skill_bonus,
                        context=bite_ctx) or cfg
                    # 明星居民：蓝冠档位按配置比例替换成该水域已有的一条
                    # 命名鱼（用户口径：概率与蓝冠相同，只是能区分）。
                    # 放在 handler 而不是 biterandom：发鱼抽签要保持纯计算，
                    # 战斗/离线模拟用例不允许访问数据库。
                    if cfg and not cfg.get("bait_blocked"):
                        cfg = namedfish.apply_to_bite(
                            cfg, place_now, random, connection=None) or cfg
                    if st is not None:
                        blocked = bool(cfg and cfg.get("bait_blocked"))
                        st["bite_pick"] = None if blocked else cfg
                        st["bite_pick_gen"] = None if blocked else st["gen"]
                if cfg and cfg.get("bait_blocked"):
                    self._release_bait_quota(st)
                    if st is not None:
                        st["fish"] = None
                    if (cfg.get("wait_depth") or cfg.get("wait_action")) \
                            and st is not None:
                        # 海图重启/进图第一杆：14/7 比 14/2 晚约 1 秒。
                        # 淡水路亚：抛竿后 1~3 秒内 / 还没做出对应动作时也
                        # 挂起，等 14/7 的作动位到达后由 _wear_reel 补发。
                        # 记住这一杆的参数，等水深/动作到达自动重试。
                        st["wait_bite"] = {
                            "kind": ("depth" if cfg.get("wait_depth")
                                     else "action"),
                            "need": cfg.get("lure_need"),
                            "hook_guid": hook_guid,
                            "hook_strength": hook_strength,
                            "distance": distance,
                            "in_water": in_water,
                            "at": time.time(),
                        }
                        st["bite_pick"] = None
                        st["bite_pick_gen"] = None
                        if cfg.get("lure_need"):
                            log.info("路亚等待%s：本竿暂缓（竿 %s）",
                                     {"moving": "饵移动", "action": "打状态",
                                      "active": "饵移动或打状态",
                                      "any": "任何状态"}.get(
                                          cfg.get("lure_need"), "状态"),
                                     rig.hex()[:8])
                        else:
                            log.info("海图等待%s：本竿暂缓（竿 %s）",
                                     "14/7 水深" if cfg.get("wait_depth")
                                     else "抽停/底层运动", rig.hex()[:8])
                        return
                    if cfg.get("observe") and st is not None:
                        # 海图随时判断：当前饵深/作动/钓组下没有可咬钩的
                        # 鱼，但这一杆不能判死——玩家收线到别的水层、或
                        # 换作动方式继续打状态时，14/7 会带着新的状态来，
                        # 这里记下重判键，变了就重新判定（baitplan.pick）。
                        st["wait_bite"] = {
                            "kind": "observe",
                            "hook_guid": hook_guid,
                            "hook_strength": hook_strength,
                            "distance": distance,
                            "in_water": in_water,
                            "at": time.time(),
                            "last": (self._bite_state_key(bite_ctx)
                                     if bite_ctx is not None else None),
                        }
                        log.info("海图继续观察：当前水层/作动没有可咬钩的鱼，"
                                 "等玩家换水层或作动后重判（竿 %s，%s）",
                                 rig.hex()[:8], cfg.get("reason"))
                        return
                    log.info("鱼口限制：%s", cfg.get("reason"))
                    return
                if skill_bonus is not None and cfg and cfg.get("randomized"):
                    log.info("钓具技能加成（竿 %s 类型 %s）：%s",
                             rig.hex()[:8], skill_bonus["rig_type"],
                             skill_state.describe_fishing_bonus(skill_bonus))
            except Exception:  # noqa: BLE001
                log.exception("随机发鱼抽取失败")
                if biterandom.enabled():
                    self._release_bait_quota(st)
                    return
            if cfg is None or not cfg.get("randomized"):
                try:
                    cfg = bitefish.load_config(place_now) or cfg
                except Exception:  # noqa: BLE001
                    log.exception("按地图读取测试鱼配置失败，沿用全局配置")
            # 完全没有任何鱼配置（别的地图、或两个开关都关）时也要改写
            # 14/14：`cakmkehfkfk` 必须换成**玩家自己的钩 guid**，否则
            # 客户端在钓组里找不到“鱼咬住的钩”，收到 14/14 后立刻回
            # 14/12 状态 5（空钩、没有鱼模型）。raw_sample 模式只换 guid、
            # 其余字段原样回放官服模板，是最安全的兜底。
            if cfg is None:
                cfg = {"raw_sample": True, "sync_progress": False,
                       "replace_species": "c.carp"}
            # 14/4 结算必须换同一条鱼：先记下本次抽到的 cfg，上鱼时再取。
            # raw_sample 兜底没有 weight_g/length_m，不能进这张表。
            if st is not None and not cfg.get("raw_sample"):
                st["fish"] = cfg
            if cfg.get("randomized"):
                log.info("随机发鱼（竿 %s）：%s", rig.hex()[:8],
                         biterandom.describe(cfg))
        # Select the hook-success probability input for the current rig.
        # Native phase and force checks still run on the client.
        rig_factor = None
        # 本竿是不是淡水路亚 / 海钓：下面的「动作后延迟」只对这两类生效。
        # rig_type 取不到（0）时都不当作，避免直推 14/14 的测试/调试场景
        # 被延迟。
        lure_rig = False
        sea_rig = False
        if cfg is not None and userid is not None:
            try:
                rig_type = int((rigs.load(userid, rig) or {}).get("type") or 0)
                rig_factor = bitefish.rig_factor_for(rig_type)
                rig_style = baitplan.style(rig_type) if rig_type > 0 else ""
                lure_rig = rig_style == "路亚"
                sea_rig = rig_style == "海图"
            except Exception:  # noqa: BLE001
                rig_factor = None
        # 每条新咬钩鱼用新 guid：官服模板里是别人的固定 guid（cahhdnicmbn），
        # 一直重用会让客户端把后续的鱼当成“已处理过”。
        # 但**同一条鱼的补推/重推必须复用原来的 guid**——换个 guid 客户端
        # 会当成另一条鱼，原来那条被覆盖（鱼模型不动的直接来源之一）。
        if reuse and st is not None and st.get("fish_guid"):
            fish_guid = bytes(st["fish_guid"])
        else:
            fish_guid = uuid.uuid4().bytes
        if not reuse:
            self._release_bait_quota(st)
        policy = (cfg or {}).get("bait_policy") or {}
        if st is not None:
            st["fish_guid"] = fish_guid
        # 14/14 里的 `cakmkehfkfk` 是**钩的 guid**（官服样本这个值和同一次
        # 抓包 14/2 响应里钩元素 guid 相同）。换成玩家自己钓组里的钩，
        # 客户端才找得到“鱼咬住的钩”。
        if hook_guid is None and userid is not None:
            # 调用方没显式给钩时统一走 `_rig_hook`（含路亚拟饵自带的三本钩）。
            try:
                hook_guid, _kg = self._rig_hook(
                    PlayerSession("", userid, "", 1), bytes(rig))
            except Exception:  # noqa: BLE001
                log.exception("读取钓组钩 guid 失败")
        if ((cfg or {}).get("bait_policy") or {}).get("hook_guid"):
            hook_guid = cfg["bait_policy"]["hook_guid"]
        # 鱼的力量（克）默认按重量缩放（和官服样本同比例）。之前试过压到
        # 钩强度以内防滑口，结果 62 kg 力量的 50 kg 鱼完全不动（客户端
        # 靠力量驱动挣扎）。正确做法是保持鱼的力量真实、把钩强度拔高
        # （`hook_strength_kg`，见 `_element_for_guid`）。
        fish_strength = None
        if cfg is not None:
            try:
                if not reuse and not cfg.get("raw_sample"):
                    grade = cfg.get("catch_fish_size") or cfg["fish_size"]
                    if userid is not None:
                        grade = fish_market.grade_code(place_now, cfg["species"], cfg["weight_g"]) or grade
                    cfg = dict(cfg, fish_size=grade, catch_fish_size=grade)
                tpl = bitefish.rewrite_bite(
                    tpl, rig, cfg, fish_guid, hook_guid,
                    fish_strength, distance=distance,
                    rig_factor=rig_factor)
                cfg = catchidentity.checked_bite(tpl, cfg, rig, fish_guid, hook_guid)
                if cfg.get("_bite_guid") != fish_guid:
                    cfg = dict(cfg, _bite_guid=fish_guid)
                if st is not None:
                    st["fish"] = cfg
            except Exception:  # noqa: BLE001
                self._release_bait_quota(st)
                if st is not None:
                    st["gen"] += 1
                    st["fish"] = None
                    st["fish_guid"] = None
                    st["push_cfg"] = None
                    st["push_fish_guid"] = None
                    st["push_at"] = None
                log.exception("14/14 身份或编码验证失败，取消本次发鱼，不回放旧鱼")
                return
        log.info("14/14 鱼 guid=%s 钩 guid=%s 钩强度=%s 鱼力量=%s 距离=%s",
                 fish_guid.hex(),
                 hook_guid.hex() if hook_guid else "（沿用模板）",
                 "%.2fkg" % hook_strength if hook_strength else "?",
                 "%.0fg" % fish_strength if fish_strength else "（按重量缩放）",
                 "%.2fm（饵边）" % distance if distance is not None
                 else "（配置值）")
        if cfg is not None and rig_factor is not None:
            log.info("14/14 钓组类型系数 lmjpapepndf=%.4f（按 rig_type 覆盖）",
                     rig_factor)

        # 海钓快发鱼种（用户 2026-11-17 口径）：大西洋鲱 / 大西洋鲭 /
        # 沙丁鱼 / 竹刀鱼有状态就直接推 14/14，不吃海钓 5~15 秒延迟，
        # 蹲星饵的 30~90 秒延迟也一并跳过。
        sea_fast = bool(sea_rig and cfg
                        and baitplan.sea_fast_species(cfg.get("species")))
        if delay is None:
            delay = BITE_FIRST_DELAY
        # Half bite speed is a real doubled scheduling delay, not a 50%
        # chance to silently discard an otherwise eligible ordinary fish.
        delay *= float(policy.get("bite_delay_multiplier", 1.0))
        # 蹲星饵：把 14/14 的推送压到约 90 秒后（含客户端 6~32 秒的咬钩
        # 计时，折合现实约 30 口/小时）。所有调度路径都要抬到同一个下限，
        # 否则 14/3 的 0.25 秒会把这条规则冲掉。
        star_delay = float(policy.get("bite_delay_s") or 0.0)
        if sea_fast:
            star_delay = 0.0
        if star_delay > delay:
            delay = star_delay
        # 淡水路亚最短等待（抛竿后 1~3 秒）：14/3/14/11/脱钩补鱼等其它
        # 调度路径也不能早于 lure_min_bite_at 推 14/14。海图/手竿该值为 0。
        if st is not None and not reuse:
            earliest = float(st.get("lure_min_bite_at") or 0.0)
            if earliest > 0.0:
                delay = max(delay, earliest - time.time())
        # 浮钓/底钓落水保护（2026-11-16 用户口径）：抛竿后 6 秒内不判鱼。
        # 底钓的 14/3 通常在 14/2 之后约 5.5 秒到达，加 0.25 秒调度后刚
        # 好落在 6 秒边界上，这里统一抬到 cast_at + 6 秒（放在所有倍率
        # 之后，作为最终下限，避免倍率把保护窗口又缩回去）。
        if st is not None and not reuse and rig_style in ("手竿", "水底"):
            protect_until = float(st.get("cast_at") or 0.0) + BITE_FALL_PROTECT_S
            if protect_until > time.time():
                delay = max(delay, protect_until - time.time())
        # 路亚/海钓：鱼不是「玩家一做动作就咬钩」（用户 2026-11-16 口径）。
        #   路亚普通：按抛竿距离换算，扔得越远等得越久（10 米内 3 秒、
        #             100 米及以上 15 秒，中间线性）；
        #   路亚拖钓（船钓）：数据不变，固定 10~25 秒；
        #   海钓：固定随机 5~15 秒。
        # 14/2 首推与 `_wear_reel` 的挂起补发都走这里，两条路径统一延迟；
        # 切竿补推（reuse）复用已经咬钩的那条鱼，不再延迟。
        # 拖钓按最近 14/7 状态里的 0x4000 判定（0x4400 = 收线 + 拖钓）。
        if (apply_lure_delay and st is not None and not reuse
                and (lure_rig or sea_rig)):
            lure_conf = baitplan.lure_config()
            recent = (int(st.get("lure_recent_mask") or 0)
                      | int(st.get("qualification_animation") or 0))
            trolling = lure_rig and bool(recent & baitplan.ANIM_TROLLING)
            if trolling:
                lo, hi = lure_conf["trolling_delay_s"]
                wait_s = random.uniform(lo, hi)
                label = "路亚拖钓"
            elif lure_rig:
                wait_s = baitplan.distance_delay(distance, lure_conf)
                label = "路亚动作"
            elif sea_fast:
                # 快发鱼种：有状态就直接发，不设 lure_bite_at。
                wait_s = 0.0
                label = "海钓快发鱼种"
            else:
                lo, hi = lure_conf["sea_bite_delay_s"]
                wait_s = random.uniform(lo, hi)
                label = "海钓动作"
            if wait_s > 0.0:
                delay = max(delay, wait_s)
                st["lure_bite_at"] = time.time() + wait_s
                log.info("%s延迟：%.1f 秒后推 14/14（竿 %s，抛距 %s）",
                         label, wait_s, rig.hex()[:8],
                         "%.1fm" % distance if distance is not None
                         else "未知")

        # args: 03 03 "524" | count,flag | 0x0c <rig guid> | ...
        payload = tpl
        head = bytes((0x02, 0x00, 0x0C))
        idx = payload.find(head)
        if idx >= 0 and len(payload) >= idx + 3 + 16:
            payload = payload[: idx + 3] + rig + payload[idx + 3 + 16 :]

        # 14/14 的 arg0 是客户端拿去 `Fisher.setBite` 里找钓具的 guid。
        # 官服抓包这份 guid 从别处来，我们不知道到底是钓组、鱼还是 payload
        # 里那个 `cakmkehfkfk`，所以 guid_probe 模式下一轮内挨个试：
        # 客户端只要回了 14/12，就说明这条 14/14 没被当成有效咬钩。
        probes: list[tuple[str, bytes]] = [("钓组 guid", rig)]
        if cfg is not None and cfg.get("guid_probe"):
            probes = [("钓组 guid", rig), ("鱼 guid", fish_guid)]
            try:
                body, _e = dtomodel.decode_body(items.layouts(), 27, tpl, 29)
                aux = body.get("cakmkehfkfk")
                if isinstance(aux, (bytes, bytearray)) and len(aux) == 16:
                    probes.append(("payload.cakmkehfkfk", bytes(aux)))
            except Exception:  # noqa: BLE001
                log.exception("提取 cakmkehfkfk 失败")
            probes.append(("Guid.Empty", b"\x00" * 16))

        # 推送批次按竿计：只有**这根竿**重新抛竿/切图才作废旧线程，
        # 同账号其它竿的推送完全不受影响（多杆同时等咬钩的关键）。
        if st is not None:
            st["gen"] += 1
            gen = st["gen"]
            if validate_gear:
                st["rehook_pending"] = True
        else:
            gen = 0

        def alive() -> bool:
            return self._conn is conn and (st is None or st["gen"] == gen)

        def with_arg0(base: bytes, guid: bytes) -> bytes:
            head = bytes((0x02, 0x00, 0x0C))
            i = base.find(head)
            if i < 0 or len(base) < i + 19:
                return base
            return base[: i + 3] + guid + base[i + 3 + 16 :]

        def fire():
            time.sleep(delay)
            if st is not None:
                st["push_thread"] = True
            try:
                for attempt in range(1, BITE_ATTEMPTS + 1):
                    if not alive():
                        return
                    if policy.get("equipment") is not None:
                        current = self._bait_context(userid, rig)
                        if baitplan.fingerprint(current) != policy["equipment"]:
                            with self._bait_schedule_lock:
                                if (not alive() or st is None or st["accepted_fish"] is not None
                                        or st["push_cfg"] is not None):
                                    return
                                self._release_bait_quota(st)
                                st["gen"] += 1
                                st["fish"] = None
                                st["fish_guid"] = None
                                st["rehook_pending"] = False
                                if retry_changed_gear and st["in_water"]:
                                    log.info("14/14 补鱼等待期间饵/钓组已变，按当前配置重新抽鱼")
                                    self._schedule_bite(
                                        rig, userid, delay=2.0, distance=st["cast_dist"],
                                        in_water=True, validate_gear=True,
                                    )
                            return
                    # 同一根竿已经有一条被客户端接受的鱼（14/3 的线程先成功、
                    # 14/2 的 8 秒兜底才醒过来）：这次调度整条放弃，否则客户端
                    # 会收到第二条不同的鱼，鱼实体被反复重建。
                    if st is not None and st["accepted_fish"] is not None:
                        log.info("14/14 推送放弃：本竿已有客户端接受的鱼"
                                 "（第 %d 次前）", attempt)
                        return
                    # 脱钩补鱼：每次尝试前确认**这根竿**的饵还在水里
                    # （14/4 收杆会把本竿 in_water 置 False），否则推过去
                    # 客户端也不会建鱼。其它竿收线不影响这里。
                    if in_water and st is not None and not st["in_water"]:
                        log.info("14/14 补鱼放弃：饵已经收回（第 %d 次前）", attempt)
                        return
                    if validate_gear and userid is not None:
                        session = PlayerSession("", userid, "", 1)
                        try:
                            self._assert_rig_usable(session, rig)
                            current_hook, _ = self._rig_hook(session, rig)
                            if policy:
                                current_hook = next((f["hook_guid"] for f in self._bait_context(userid, rig)["foods"]
                                                     if f["hook_guid"] == hook_guid), None)
                            if current_hook is None or current_hook != hook_guid:
                                raise RpcError("补鱼前钩组已改变")
                        except RpcError:
                            if not alive():
                                return
                            self._end_broken_cast(session, rig)
                            log.info("14/14 补鱼取消：钓组已损坏，竿=%s", rig.hex()[:8])
                            return
                    if not alive():
                        return
                    if validate_gear and st is not None:
                        st["rehook_pending"] = False
                    # 只统计“状态 3/6”（客户端没建鱼）的回执；状态 8 表示鱼实体
                    # 已创建，是成功，绝不能再重推（否则客户端会连续建鱼、
                    # 连发多条 14/12，也会让鱼的位置/状态错乱）。
                    seen = st["acks"] if st is not None else 0
                    seen6 = st["ack6"] if st is not None else 0
                    seen3 = st["ack3"] if st is not None else 0
                    label, guid = probes[(attempt - 1) % len(probes)]
                    data = with_arg0(payload, guid)
                    try:
                        # 先登记上下文，再发包：客户端回执可能在 push 返回前
                        # 到达。发送后再登记也会把并发收杆已清除的状态写回来。
                        with self._bait_schedule_lock:
                            if not alive():
                                return
                            if st is not None:
                                st["push_at"] = time.time()
                                st["push_cfg"] = cfg
                                st["push_fish_guid"] = fish_guid
                                # A late fight snapshot can only recover a sent fish.
                                if cfg is not None:
                                    pushed_all = st["pushed_fish"]
                                    if pushed_all is None:
                                        pushed_all = st["pushed_fish"] = []
                                    if not pushed_all or pushed_all[-1].get("_bite_guid") != fish_guid:
                                        pushed_all.append(cfg)
                        conn.push(14, 14, data)
                        log.info("14/14 推送第 %d/%d 次 竿=%s arg0=%s（%s）",
                                 attempt, BITE_ATTEMPTS, rig.hex()[:8], label,
                                 biterandom.describe(cfg) if cfg
                                 and cfg.get("randomized")
                                 else bitefish.describe(cfg, distance))
                    except Exception:  # noqa: BLE001
                        if alive() and st is not None and st.get("push_fish_guid") == fish_guid:
                            # 发送失败不能永久占用归位消息的咬钩窗口；不要清除
                            # 已被其它批次接管的上下文。
                            st["push_at"] = None
                            st["push_cfg"] = None
                            st["push_fish_guid"] = None
                            st["pushed_fish"] = [f for f in st["pushed_fish"] or ()
                                                 if f.get("_bite_guid") != fish_guid]
                        log.exception("14/14 推送失败")
                        return
                    deadline = time.time() + BITE_ACK_WINDOW
                    got = False
                    while time.time() < deadline:
                        if not alive():
                            return
                        if st is not None and (st["accepted_fish"] is not None
                                               or st.get("fight_count")):
                            return
                        if st is not None and st["acks"] != seen:
                            got = True
                            break
                        time.sleep(0.05)
                    if not alive():
                        return
                    if st is not None and (st["accepted_fish"] is not None
                                           or st.get("fight_count")):
                        return
                    if not got:
                        # 静默：客户端没回 14/12。两种情况必须区分：
                        #   * 底钓且钓组**没有就位**（14/7 没有 0x800，就位
                        #     守门超时才推的这一杆）：客户端多半没建鱼，
                        #     交给 14/7 驱动的续口重推同一条鱼；
                        #   * 钓组已就位 / 非底钓：客户端可能已经建好鱼、
                        #     只是回执丢了，也可能根本没建鱼（多杆时非
                        #     手持竿的 14/14 会被客户端直接忽略）。
                        # 2026-11-17 实机：按“已建立”直接写非静默 accepted
                        # 会让该竿挡住补推，玩家切到它后拿竿发现钩上没鱼。
                        # 因此统一按“静默接受”保留鱼身份（14/4 结算仍能用），
                        # 玩家切到本竿时由 `_maybe_repush_rod_bite` 补推。
                        settled = 0.0
                        if st is not None:
                            settled = float(st.get("settled_at") or 0.0)
                        settled = settled >= float(
                            (st or {}).get("cast_at") or 0.0) - 0.5
                        if not st or not need_settle or settled:
                            if st is not None and cfg is not None:
                                st["accepted_fish"] = cfg
                                st["accepted_silent"] = True
                                st["resume_at"] = 0.0
                                # 客户端没确认建鱼；玩家一直不提竿时由 14/7
                                # 心跳到期重排下一口，避免静默卡死。
                                self._arm_hold_timeout(st)
                            log.info("14/14 无回执：按静默接受保留鱼身份"
                                     "（客户端未确认建鱼，切竿时补推，竿 %s）",
                                     rig.hex()[:8])
                            return
                        silent = 0
                        if st is not None:
                            silent = int(st.get("resume_silent") or 0) + 1
                            st["resume_silent"] = silent
                            # 先保留鱼身份（14/4 结算 / 重连要用），但标记
                            # 成"静默接受"：14/7 驱动的续口会清掉它再重推，
                            # 玩家不需要收杆重抛。
                            if cfg is not None:
                                st["accepted_fish"] = cfg
                            st["accepted_silent"] = True
                        if silent >= BITE_RESUME_SILENT_ACCEPT:
                            if st is not None:
                                st["resume_at"] = 0.0
                            log.info("14/14 连续 %d 次无回执，按已建立保留鱼身份"
                                     "（竿 %s）", silent, rig.hex()[:8])
                            return
                        self._arm_bite_resume(st, "silent",
                                              BITE_SILENT_RETRY_MIN_S,
                                              BITE_SILENT_RETRY_MAX_S)
                        log.info("14/14 无回执且底钓钓组未就位：等 14/7 "
                                 "驱动续口，用同一条鱼再推（竿 %s）",
                                 rig.hex()[:8])
                        return
                    # 有回执：状态 8 已在窗口里写 accepted_fish（上面的检查
                    # 会 return）；状态 3/6 表示客户端没建鱼，交给 14/7
                    # 驱动的续口；状态 1/5 是空钩，由 _maybe_rehook 接管。
                    if st is not None and st["ack6"] != seen6:
                        # 6 = 鱼实体已经进入当前钓组（开源口径，本机日志
                        # 6 次状态 6 之后 100% 搏到正重量）。按成功保留，
                        # 不重推——重推会把钩上那条换掉。
                        if st.get("push_cfg") is not None:
                            st["accepted_fish"] = st["push_cfg"]
                            st["accepted_silent"] = False
                        st["resume_at"] = 0.0
                        log.info("14/14 状态 6：鱼已在钓组里，按成功保留"
                                 "（竿 %s）", rig.hex()[:8])
                        return
                    if st is not None and st["ack3"] != seen3:
                        log.warning("14/14 第 %d 次被状态 3 拒绝：客户端还没"
                                    "进入待咬钩（竿 %s）", attempt,
                                    rig.hex()[:8])
                        if attempt < BITE_ATTEMPTS:
                            # 状态 3 在客户端几秒内就会消失（竿归位、动画
                            # 就位），仍在本次推送线程里快速重试；用尽后
                            # 再交给 14/7 驱动的续口。
                            time.sleep(BITE_RETRY_GAP)
                            continue
                        self._arm_bite_resume(st, "status3",
                                              BITE_REJECT3_GAP_MIN_S,
                                              BITE_REJECT3_GAP_MAX_S)
                        log.warning("14/14 状态 3 重试用尽，等 14/7 驱动续口"
                                    "（竿 %s）", rig.hex()[:8])
                        return
                    return
                log.warning("14/14 推送 %d 次都没让客户端进入咬钩；等 14/7 "
                            "驱动续口", BITE_ATTEMPTS)
            finally:
                if st is not None:
                    st["push_thread"] = False

        try:
            threading.Thread(target=fire, daemon=True).start()
        except Exception:
            self._release_bait_quota(st)
            if validate_gear and st is not None:
                st["rehook_pending"] = False
            raise

    @staticmethod
    def _forget_lost_fish(st: dict) -> None:
        """Cancel this lost fish while retaining the cast, distance and cooldown."""
        Handlers._release_bait_quota(st)
        st["gen"] += 1
        st["bite_lost"] = True
        for key in ("accepted_fish", "ack8_at", "fish", "fish_guid", "push_cfg",
                    "push_fish_guid", "push_at", "pushed_fish", "fight_state",
                    "fight_had_fish", "fight_count", "fight_last", "clicks",
                    "bite_at", "pull_seconds", "reel_at", "tension_since",
                    "tension_last", "tension_count", "tension_fired",
                    "snag_clicks", "snag_threshold", "snag_until",
                    "rejected_at", "repush_at", "rehook_pending",
                    "anim_mask", "settled_at", "resume_rounds",
                    "resume_at", "resume_reason", "resume_silent",
                    "accepted_silent", "ack3_retries",
                    "hold_deadline", "rebind_count",
                    "landed_prev_pending"):
            st[key] = Handlers._RIG_STATE_DEFAULTS[key]

    @staticmethod
    def _arm_bite_resume(st: dict | None, reason: str,
                         lo: float, hi: float) -> None:
        """登记一次由 14/7 驱动的续口（静默 / 状态 3 / 切竿重绑）。

        不让推送线程 sleep 十几秒：底钓架杆不动时客户端仍然每秒发 14/7，
        续口由它触发（见 :meth:`_maybe_resume_bite`）——既不占线程，也不会
        把离线测试拖慢（测试客户端不一定发 14/7）。
        """
        if st is None:
            return
        rounds = int(st.get("resume_rounds") or 0)
        if rounds >= BITE_RESUME_ROUNDS:
            log.warning("14/14 续口已达 %d 轮，本杆停止自动补鱼", rounds)
            return
        st["resume_rounds"] = rounds + 1
        st["resume_at"] = time.time() + random.uniform(lo, hi)
        st["resume_reason"] = reason

    def _maybe_resume_bite(self, sess: PlayerSession, st: dict | None,
                           rig: bytes | None) -> bool:
        """14/7 每秒调用：续口到期时复用同一条鱼重推 14/14。

        这是「底钓架着杆不重抛也会有下一口」的关键：以前 14/14 被静默或
        被状态 3/6 拒绝后本杆就判死，玩家只能收杆重抛。
        """
        if st is None or not isinstance(rig, (bytes, bytearray)):
            return False
        at = float(st.get("resume_at") or 0.0)
        if not at:
            return False
        if not st.get("in_water") or st.get("landing_pending"):
            st["resume_at"] = 0.0
            return False
        # 玩家已经开始提竿/搏鱼：鱼在钩上，取消任何重推（包括切竿重绑）。
        if st.get("clicks") or st.get("fight_count"):
            st["resume_at"] = 0.0
            return False
        accepted = st.get("accepted_fish")
        # 静默接受（没有 14/12 回执）不算真的建立，续口要重推；只有
        # 状态 8 确认过的鱼才不再动。切竿重绑（rebind）是例外——那种
        # 鱼正是"确认过但客户端可能已经丢了"，要清掉重推。
        rebind = st.get("resume_reason") == "rebind"
        if (accepted is not None and not st.get("accepted_silent")
                and not rebind):
            st["resume_at"] = 0.0
            return False
        if st.get("push_thread"):
            return False
        if time.time() < at:
            return False
        cfg = st.get("fish") or st.get("push_cfg") or accepted
        if cfg is None:
            st["resume_at"] = 0.0
            return False
        st["resume_at"] = 0.0
        # 清掉"假定已接受"，否则 _schedule_bite 的 reuse 守卫会直接跳过。
        st["accepted_fish"] = None
        st["accepted_silent"] = False
        if rebind:
            # 切竿重绑的鱼虽然回过状态 8，但客户端可能已经把实体丢了；
            # ack8_at 不清的话 reuse 调度仍会被"客户端已建过鱼"拦住。
            st["ack8_at"] = None
        log.info("14/14 续口：%s 到期，复用同一条鱼重推（竿 %s，第 %d 轮）",
                 st.get("resume_reason") or "?",
                 bytes(rig).hex()[:8], int(st.get("resume_rounds") or 0))
        self._schedule_bite(bytes(rig), sess.userid, delay=BITE_CAST_DELAY,
                            cfg=cfg, in_water=True)
        return True

    @staticmethod
    def _arm_hold_timeout(st: dict | None) -> None:
        """登记咬钩保持超时（14/7 心跳消费）。"""
        if st is not None and BITE_HOLD_TIMEOUT > 0:
            st["hold_deadline"] = time.time() + BITE_HOLD_TIMEOUT

    def _maybe_hold_timeout(self, sess: PlayerSession, st: dict | None,
                            rig: bytes | None) -> bool:
        """14/7 每秒调用：咬钩确认后迟迟没有提竿/搏鱼证据时重排下一口。

        2026-11-17 实机：客户端回了 14/12 状态 8（HUD 弹「咬钩确认」），
        但玩家拿起竿发现钩上没鱼；旧逻辑把状态 8 当成「客户端已建鱼」一直
        保留 accepted_fish，这根竿不会再出鱼。客户端放鱼是本地行为，
        除非玩家提竿/收线否则不发包，所以只能靠 14/7 心跳兜底：
        超过 `BITE_HOLD_TIMEOUT` 仍没有 clicks/14⁄8/14⁄11 证据，就判定
        这尾鱼没真正在钩上，清掉并重排下一口。
        """
        if st is None or not isinstance(rig, (bytes, bytearray)):
            return False
        if not st.get("in_water") or st.get("landing_pending"):
            return False
        deadline = float(st.get("hold_deadline") or 0.0)
        if not deadline:
            return False
        if BITE_HOLD_TIMEOUT <= 0 or st.get("accepted_fish") is None:
            st["hold_deadline"] = 0.0
            return False
        if st.get("clicks") or st.get("fight_count") or st.get("fight_had_fish"):
            # 玩家已经提竿/搏鱼：这尾鱼确实在钩上，不再按超时换鱼。
            st["hold_deadline"] = 0.0
            return False
        if time.time() < deadline:
            return False
        st["hold_deadline"] = 0.0
        log.info("咬钩保持 %.0f 秒没有提竿/搏鱼：判定这尾鱼没在钩上，"
                 "静默重排下一口（竿=%s）", BITE_HOLD_TIMEOUT,
                 bytes(rig).hex()[:8])
        self._fish_left_rearm(sess, st, bytes(rig), 0)
        return True

    def _fish_left_rearm(self, sess: PlayerSession, st: dict | None,
                         rig: bytes, state: int) -> None:
        """14/12 报「这一尾鱼离开钓组」后的收尾（对齐开源版官服口径）。

        `f0=1/2/5/7/8` 只是客户端鱼 AI 的不同计时器/状态机路径（咬钩窗口、
        试探窗口、钩概率骰），**不区分鱼是否上过钩**；是否算脱钩要以本
        服务端记录的提竿/搏鱼证据为准：

        * 提过竿（14/11 / 14/9 让 `clicks > 0`）或见过 14/8 的正重量：
          算真脱钩，记一次逃鱼并按脱钩补鱼（保留冷却与每杆上限）；
        * 没提竿：鱼只是试探后自己游走，原版官方静默——作废这一尾后
          在仍在水中时重新排下一口，不记损失、不补同一尾。

        2026-11-17 实机日志：鱼游走后客户端回状态 1，旧逻辑立刻补推一条
        新鱼，客户端随即创建鱼实体并回状态 8，表现为「鱼跑了反而弹咬钩
        确认」；开源版这一路径是静默重排。
        """
        if st is None or not st["in_water"] or st.get("landing_pending"):
            return
        had_fight = bool(int(st.get("clicks") or 0) > 0
                         or int(st.get("fight_count") or 0) > 0
                         or st.get("fight_had_fish"))
        if had_fight:
            self._maybe_rehook(sess, None, rig=rig, confirmed_loss=True)
            return
        # 客户端“放鱼”是本地行为（吐饵计时约 300 秒），收到离场/超时时它
        # 很可能仍咬着这一尾。清状态前把这一尾留在推送历史里：14/4 结算
        # 按 14/8 快照重量反查，才能认出玩家真正拉上来的鱼，避免
        # 「上鱼不进收鱼界面」或「模型与收鱼界面不是同一条」。
        kept = [cfg for cfg in (st.get("pushed_fish") or ()) if cfg]
        lost_cfg = st.get("push_cfg") or st.get("accepted_fish") or st.get("fish")
        if lost_cfg is not None and all(cfg is not lost_cfg for cfg in kept):
            kept.append(lost_cfg)
        # 独立历史：14/4 反查时和 pushed_fish 一起用。推送线程重建
        # pushed_fish 的列表时不会影响这里，保证被清的鱼一定能查到。
        lost_hist = [cfg for cfg in (st.get("lost_fish_history") or ()) if cfg]
        if lost_cfg is not None and all(cfg is not lost_cfg for cfg in lost_hist):
            lost_hist.append(lost_cfg)
        lost_hist = lost_hist[-8:]
        self._forget_lost_fish(st)
        if kept:
            st["pushed_fish"] = kept
        if lost_hist:
            st["lost_fish_history"] = lost_hist
            # 客户端可能还咬着被清掉的这一尾：14/4 结算时先按快照重量
            # 在推送历史里反查，避免把玩家拉上来的旧鱼丢掉/认成新鱼。
            st["landed_prev_pending"] = True
        # 这不是"脱钩"：14/3 的归位判定把 bite_lost 当补鱼等待期，
        # 清掉它，避免下一杆的归位消息被误判。
        st["bite_lost"] = False
        if (not st["in_water"] or st.get("landing_pending")
                or st["rehook_pending"]):
            return
        try:
            hook, hook_strength = self._rig_hook(sess, rig)
        except RpcError:
            self._end_broken_cast(sess, rig)
            log.info("鱼离场重排取消：钓组损坏或缺钩，竿=%s",
                     bytes(rig).hex()[:8])
            return
        delay = random.uniform(BITE_REARM_MIN_S, BITE_REARM_MAX_S)
        log.info("14/12 状态 %d：鱼未中钩离场，静默重排下一口"
                 "（%.1fs 后，竿=%s）", state, delay, bytes(rig).hex()[:8])
        self._schedule_bite(rig, sess.userid, delay=delay,
                            hook_guid=hook, hook_strength=hook_strength,
                            distance=st["cast_dist"], in_water=True)

    def _maybe_rehook(self, sess: PlayerSession, args: bytes | None = None,
                      snap: tuple[float, float, float] | None = None,
                      rig: bytes | None = None,
                      confirmed_loss: bool = False) -> bool:
        """确认当前鱼脱钩、饵仍在水中时，安排一条新鱼。

        触发点：
        * **已提竿/搏过鱼后的 14/12 状态 1/2/5/7**（经
          `_fish_left_rearm` 分流）：客户端鱼 AI 结束这一尾、服务端有
          提竿或 14/8 正重量证据，才算真脱钩；
        * 14/8 的重量从 >0 变成 0（部分客户端才有，见 `fight_had_fish`）。

        未提竿时的 14/12 离场不进来：那只是鱼试探后自己游走（原版官方
        静默），由 `_fish_left_rearm` 清鱼并重排下一口，不记逃鱼、不走
        本函数的冷却/每杆上限。

        不补的情况：
        * 饵已经收回（14/4 把该竿的 `in_water` 置 False）；
        * 未确认脱钩、仍有鱼或提竿状态时，不替换钩上的鱼；
        * 装备损坏、鱼钩缺失，或已经排了一次补鱼；
        * 本杆累计补鱼超过 `REHOOK_MAX_PER_CAST`。

        匹配当前鱼 GUID 的 14/12 离场状态才传 confirmed_loss；提过竿
        不能否定这条脱钩证据。冷却未结束时推迟发送，不丢弃这次补鱼。

        多杆时补鱼必须落到**发来这条 14/12/14/8 的竿**上：rig 优先用
        调用方显式传入的值（从请求第一个 guid 解析），不再优先
        `_last_rig`——否则 A 竿脱钩会把鱼补到刚抛竿的 B 竿上。

        返回是否补推。
        """
        uid = sess.userid
        if not (isinstance(rig, (bytes, bytearray)) and len(rig) == 16):
            rig = self._rig_of(args)
        if not isinstance(rig, (bytes, bytearray)) or len(rig) != 16:
            rig = self._held_rod_guid(sess) or self._inventory_rod(sess)
        if not isinstance(rig, (bytes, bytearray)) or len(rig) != 16:
            return False
        rig = bytes(rig)
        st = self._rig_state(uid, rig)
        if st is None or st["rehook_pending"] or st.get("landing_pending") or not st["in_water"]:
            return False
        if snap is not None:
            if snap[2] >= FIGHT_WEIGHT_MIN:
                if (not st["fight_had_fish"] and st.get("fish_guid")
                        and baitplan.style(st.get("qualification_rig_type") or 0) == "水底"):
                    log.info("14/8 底杆搏鱼已确认 竿=%s 鱼=%s 重量=%.3f",
                             rig.hex()[:8], st["fish_guid"].hex()[:8], snap[2])
                st["fight_had_fish"] = True
                return False
            if not st["fight_had_fish"]:
                return False
            confirmed_loss = True
        if confirmed_loss:
            self._record_fish_loss(sess, st)
            self._forget_lost_fish(st)
        elif st["clicks"] > 0 or st["accepted_fish"] is not None:
            return False
        if not REHOOK_ENABLED:
            return False
        now = time.time()
        if st["rehook_until"] > now and not confirmed_loss:
            return False
        if st["rehook_count"] >= REHOOK_MAX_PER_CAST:
            log.warning("竿 %s 脱钩补鱼已达本杆上限 %d 次，停止补鱼",
                        rig.hex()[:8], REHOOK_MAX_PER_CAST)
            return False
        hook, hook_strength = self._rig_hook(sess, rig)
        if confirmed_loss:
            try:
                self._assert_rig_usable(sess, rig)
                if hook is None:
                    raise RpcError("钓组缺少鱼钩")
            except RpcError:
                self._end_broken_cast(sess, rig)
                log.info("脱钩补鱼取消：钓组损坏或缺钩，竿=%s", rig.hex()[:8])
                return False
        delay = max(REHOOK_DELAY, st["rehook_until"] - now)
        cooldown = random.uniform(REHOOK_COOLDOWN_MIN, REHOOK_COOLDOWN_MAX)
        st["rehook_until"] = now + cooldown + (delay if confirmed_loss else 0.0)
        st["rehook_count"] += 1
        if not confirmed_loss:
            self._forget_lost_fish(st)
        log.info("脱钩（钩上没鱼、饵还在水中）-> 补推 14/14 "
                 "第 %d 次（等待 %.1fs）竿=%s 钩=%s",
                 st["rehook_count"], delay, rig.hex()[:8],
                 hook.hex() if hook else "（无）")
        self._schedule_bite(rig, uid, delay=delay, hook_guid=hook,
                            hook_strength=hook_strength,
                            distance=st["cast_dist"],
                            in_water=True, validate_gear=confirmed_loss,
                            retry_changed_gear=confirmed_loss)
        return True

    def _maybe_repush_rod_bite(self, sess: PlayerSession, rod: bytes | None,
                               delay: float = 0.8,
                               allow_rebind: bool = False) -> bool:
        """玩家切到某根竿时，把它钩上已经咬住的鱼补推一次 14/14。

        客户端 `SetBite`（RVA 0x797400）只接受**当前手持竿**的 14/14：
        arg0 与当前 Fisher 的竿 guid 不一致时直接回 14/12 状态 6，鱼不会
        创建。多杆时非手持竿咬钩必然被拒（日志里成片的状态 6），而玩家
        切到那根竿后客户端不会自己重试，所以服务端在这一刻补推。

        补推复用该竿 `fish` 里那条鱼，**不重新抽**（同一 `fish_guid`）——
        否则 14/14 的模型和 14/4 的结算会变成两条不同的鱼。

        只在客户端**确实没建过鱼 / 可能丢了鱼**时补推（否则重复 14/14
        会让它回状态 6 并重置鱼实体，表现就是鱼不动）：

        * 饵还在水里（`in_water`）；
        * 这根竿还挂着一条没上鱼的鱼（`fish` 非空）；
        * 玩家还没提竿（`clicks == 0`）；
        * 本杆本轮重推次数未达 `BITE_REBIND_MAX_REPUSH`。

        2026-11-17：客户端回过状态 8 的鱼也允许在切竿时重推（每轮最多
        2 次）。实机日志里玩家切到该竿后拿竿没鱼，不重推则这根竿不会再
        出鱼；重推后仍无鱼时由咬钩保持超时（`BITE_HOLD_TIMEOUT`）清掉
        并重排下一口。

        2026-11-01 的日志证明「只要饵在水里就补推」代价很大：玩家卸下再
        装回同一根竿（`11/3` → `11/2`）也会补推，客户端回 5 条状态 6，
        随后该竿的 14/8 位置向量全是 0。被状态 3/6 拒绝过的竿在
        `14/12` 分支里会清掉 `accepted_fish`，所以下次切竿仍能补。
        """
        st = self._rig_state(sess.userid, rod)
        if (st is None or not st["in_water"] or st["fish"] is None
                or st["rehook_pending"] or st.get("landing_pending")):
            return False
        if st["ack8_at"] is not None or st["accepted_fish"] is not None:
            # 这根竿已经有一条"客户端处理过/静默接受"的鱼。玩家重新拿起
            # 它（11/2 装到手持槽）时，客户端可能已经把这尾鱼的实体丢了：
            # 2026-11-17 日志里客户端回了状态 8、HUD 弹「咬钩确认」，玩家
            # 拿竿却没有鱼，ack8/accepted 又挡住后续调度，这根竿从此不出鱼。
            # 所以在切竿时重推同一尾，让客户端重建；但每杆本轮最多重推
            # `BITE_REBIND_MAX_REPUSH` 次，避免同一条鱼被反复重建、HUD 连续
            # 弹确认。重推后仍无鱼时，咬钩保持超时会清掉并重排下一口。
            count = int(st.get("rebind_count") or 0)
            if (allow_rebind and st["clicks"] <= 0
                    and not st.get("fight_count")
                    and count < BITE_REBIND_MAX_REPUSH):
                st["rebind_count"] = count + 1
                self._arm_bite_resume(st, "rebind",
                                      BITE_REBIND_MIN_S, BITE_REBIND_MAX_S)
                log.info("切竿重绑：竿 %s 的鱼%s，%.1f~%.1f 秒后重推同一尾"
                         "（第 %d/%d 次）",
                         bytes(rod).hex()[:8] if rod else "?",
                         "回过状态 8" if st["ack8_at"] else "是静默接受",
                         BITE_REBIND_MIN_S, BITE_REBIND_MAX_S,
                         st["rebind_count"], BITE_REBIND_MAX_REPUSH)
            return False
        if st["clicks"] > 0:
            return False  # 玩家已经在提竿/搏鱼，不要再往钩上塞鱼
        now = time.time()
        if now - float(st.get("repush_at") or 0.0) < 1.5:
            return False  # 防抖：连续切竿不狂推
        st["repush_at"] = now
        rod = bytes(rod)
        cfg = st["fish"]
        st["rejected_at"] = 0.0
        hook, hook_strength = self._rig_hook(sess, rod)
        log.info("切竿补推 14/14：竿 %s 钩上已有 %s，复用同一条鱼",
                 rod.hex()[:8],
                 biterandom.describe(cfg) if cfg.get("randomized")
                 else bitefish.describe(cfg, st["cast_dist"]))
        self._schedule_bite(rod, sess.userid, delay=delay,
                            hook_guid=hook, hook_strength=hook_strength,
                            distance=st["cast_dist"], in_water=True, cfg=cfg)
        return True

    def _tpl(self, cmd: str) -> bytes:
        data = self.tpl.get(cmd)
        return data if data is not None else b"\x00"

    def _profile(self, sess: PlayerSession) -> bytes:
        tpl = self.tpl.get("3/1")
        if tpl is None:
            return b"\x00"
        # 银币余额字段（序列化器 ghfbofgdflm 第 9 个字段）单位是分。
        # 之前误以为偏移 54 不是余额，实测 UI 的 m_silver 正是读这个字段。
        xp = progression.snapshot(sess.userid)
        sess.level = xp["level"]
        premium_until = progression.premium_until(sess.userid)
        profile = build_profile(
            tpl, sess.userid, sess.nickname, sess.level,
            balance=accounts.get_money(sess.userid),
            gold=accounts.get_gold(sess.userid),
            trophies=record_state.trophy_count(sess.userid),
            spare_points=skillpoints.available(sess.userid),
            premium_until=premium_until,
            **self._profile_xp_fields(xp),
        )
        profile = self._inject_entitlements(profile, sess, premium_until=premium_until)
        profile = map_travel.inject_profile_ownership(profile, sess.userid)
        self._refresh_vitals_environment(sess)
        sess.vitals_clock_offset = vitals.WORLD_CLOCK_OFFSET
        profile = vitals.inject_profile(profile, vital_state.snapshot(sess.userid),
                                        game_clock_offset=vitals.WORLD_CLOCK_OFFSET)
        return self._tour_profile(profile, sess)

    def _skill_multiplier(self, sess: PlayerSession) -> float:
        """会员 ×2 与欢乐时光 ×2 对所有技能进度的倍率（都生效时 ×4）。"""
        now = int(time.time())
        multiplier = 2.0 if progression.premium_until(sess.userid) > now else 1.0
        if progression.happy_hour_status(sess.userid, now=now)["active"]:
            multiplier *= 2.0
        return multiplier

    def _inject_entitlements(self, profile: bytes, sess: PlayerSession,
                             *, premium_until: int | None = None) -> bytes:
        """把会员与欢乐时光状态写进 307，供客户端资料页显示。

        客户端显示「剩余 X 分钟」= 745 游戏内分钟/24 − 客户端游戏时钟。
        客户端游戏时钟从**游戏进程启动**开始按 24 倍速累计（无法直接读取），
        这里用本条连接的登录时刻近似：把登录后已经过去的秒数加进剩余里，
        客户端再自己扣掉，显示就还是真实剩余。前提是玩家重启游戏客户端后
        才连服务器；客户端长期不重启时会有同样的偏差。
        """
        if premium_until is None:
            premium_until = progression.premium_until(sess.userid)
        now = int(time.time())
        hh = progression.happy_hour_status(sess.userid, now=now)
        # 客户端 745 倒计时的「现在」= 322.dijnfpacgko（在线秒 ×24/60 的游戏分钟，
        # 见 playerrecords.activity_object），所以 745 的分钟要写成
        # 「在线游戏分钟 + 现实剩余分钟×24」。online_seconds 存库、跨重启累计，
        # 正好解释客户端重启游戏后倒计时不会归零。
        online = max(0, int(playerstats.snapshot(sess.userid).get("online_seconds") or 0))
        return inject_happy_hour(
            profile, premium=premium_until > now,
            activated=hh["activated"],
            remaining_seconds=hh["remaining_seconds"],
            elapsed_seconds=online, now=now)

    @staticmethod
    def _profile_xp_fields(xp: dict) -> dict:
        next_level = xp.get("next_level_xp")
        start = xp.get("level_start")
        return {"exp_total": xp["total"],
                "exp_in_level": max(0, xp["total"] - start) if start is not None else 0,
                "exp_to_next": max(0, next_level - start)
                if next_level is not None and start is not None else 0}

    def _inject_catch_profile(self, payload: bytes | None, sess: PlayerSession) -> bytes | None:
        """Fill 801.bjipldipkph with the persisted profile after landing.

        Use the same verified trailing item-array boundary as skill sync. Do
        this after skill sync so its null-field guard is unaffected. Never
        replace an unknown/non-null field or send an unsolicited 3/1 request.
        """
        if not payload or payload[:5] != b"\x01\x21\x03\x00\x00":
            return payload
        if b"\x01\x33\x01\x00\x00" in payload:
            return payload  # already carries a profile; never inject twice
        marker = b"\x03\x02" + b"61"
        positions = [m.start() for m in re.finditer(re.escape(marker), payload)]
        if not positions:
            return payload
        at = positions[0] - (1 if len(positions) >= 2 else 2)
        if at < 5 or payload[at] != 0:
            log.warning("14/4 玩家经验资料边界不匹配，等待下一次资料请求同步")
            return payload
        profile = self._profile(sess)
        if profile[:5] != b"\x01\x33\x01\x00\x00":
            return payload
        return payload[:at] + profile + payload[at + 1:]

    def _world_state(self, sess: PlayerSession) -> bytes:
        """3/2 is account statistics (type 321), shared with the profile page.

        Fish locations are historical catch locations. Current location belongs
        to 1/13 and last_place and must never overwrite these records.
        """
        return playerrecords.statistics_reply(sess.userid)

    def _level_info(self, sess: PlayerSession) -> bytes | None:
        """1/13（类型 206）：返回账号最后所在地图，而不是模板教学图。

        响应结构固定为 `01 <u32 206> + <205 地图对象> + <str8 结尾 00>`。
        客户端启动/大退重进时先拉 1/13 初始化“当前地图”，随后 1/15
        请求就带这个名字；只改 1/14 只在当次进图有效，进程重启后
        客户端又回模板值（实测回惟有诺克河）。没有记录的新账号按
        默认图 `level_001_lake`（1 图克马羚诺也湖）下发。
        """
        place = admincontrol.destination(sess.userid, places.load(sess.userid) or DEFAULT_PLACE)
        obj = self.tpl.map_object(place)
        if obj is None:
            place = DEFAULT_PLACE
            obj = self.tpl.map_object(place)
        if obj is None:
            raise RpcError("默认地图配置缺失，无法进入游戏。")
        # Fresh clients can initialize through 1/13 -> 1/15 without 1/14.
        # Persist that actual location before fishing looks up its species pool.
        if places.load(sess.userid) != place:
            places.save(sess.userid, place)
        self._set_session_place(sess, place)
        log.info("1/13 当前地图 -> %s", place)
        return b"\x01" + struct.pack("<I", 206) + obj + b"\x00"

    def _backpack_template_map(self) -> dict[bytes, bytes]:
        """模板背包的 guid -> 4/5 元素字节。

        4/5 的元素顺序与 4/4 的 guid 顺序严格一一对应（官服如此）。
        客户端在 4/8 解开盒子之后会立刻重新拉 4/1、4/4、4/5 刷新背包，
        所以这两个响应必须把**服务端已知的已购物品**也带上，否则刚拆出
        的内容物会被模板列表“盖掉”，表现为要重新登录才看得到。
        """
        if self._bp_map is not None:
            return self._bp_map
        self._bp_map = {}
        page = self.tpl.get("4/4")
        details = self.tpl.get("4/5")
        if not page or not details or page[0] != 0x06:
            return self._bp_map
        n = struct.unpack_from("<H", page, 1)[0]
        if len(page) < 3 + n * 16 or details[:4] != b"\x03\x02\x36\x31":
            return self._bp_map
        cnt = struct.unpack_from("<H", details, 4)[0]
        lay = items.layouts()
        worm = items.item_definition("worm_01")
        bloodworm = items.item_definition("bloodworm")
        pos = 6
        for i in range(min(n, cnt)):
            start = pos
            try:
                _kind, _val, pos = dtomodel.decode_value(lay, details, pos)
            except Exception:  # noqa: BLE001
                break
            guid = page[3 + i * 16 : 3 + (i + 1) * 16]
            self._bp_map[guid] = details[start:pos]
            fields = (_val or {}).get("fields", {}) if _kind == "obj" else {}
            if worm and bloodworm and fields.get(dtomodel.FIELD_DEF) == worm[0]:
                # Preserve the GUID, stack size and source/parent links. Only
                # the starter bait definition changes for newly created saves.
                replacement = bytearray(details[start:pos])
                for name, value in ((dtomodel.FIELD_DEF, bloodworm[0]),
                                    (dtomodel.FIELD_KIND, bloodworm[2])):
                    lo, hi = fields["_off"][name]
                    if hi - lo != 4:
                        raise ValueError("invalid starter bait field width")
                    struct.pack_into("<i", replacement, lo - start, value)
                self._starter_bait_map[guid] = bytes(replacement)
        return self._bp_map

    def _owned_guids(self, sess: PlayerSession) -> list[tuple[bytes, str, int]]:
        out: list[tuple[bytes, str, int]] = []
        for row in inventory.list_items(sess.userid):
            out.append((bytes(row["guid"]), row["item_id"], int(row["count"] or 1)))
        return out

    def _prepare_baits(self, sess: PlayerSession, notify: bool = True) -> dict:
        changes = baitinventory.prepare(self, sess)
        if notify:
            self._push_removed_guids(changes["removed"])
            self._push_element_refresh(sess, changes["updated"])
        return changes

    def _backpack_info(self, sess: PlayerSession) -> bytes | None:
        """4/1 背包容量：已用格数 = 模板格数 - 已丢弃模板件 + 已购物品数。"""
        tpl = self.tpl.get("4/1")
        if not tpl or len(tpl) < 5:
            return tpl
        used = len(self._backpack_guids(sess))
        return tpl[:5] + struct.pack("<I", used) + tpl[9:]

    def _backpack_guids(self, sess: PlayerSession) -> list[bytes]:
        """背包全部 guid：模板 guid（未丢弃）+ 服务端已知的已购物品 guid。

        被玩家扔掉（4/7）的模板物品不再下发，否则重登会复活。
        """
        self._prepare_baits(sess)
        page = self.tpl.get("4/4")
        if not page or page[0] != 0x06:
            return []
        # Move proven legacy rewards to personal-card storage before listing.
        card_state.conn()
        n = struct.unpack_from("<H", page, 1)[0]
        dropped = inventory.discarded_guids(sess.userid)
        guids = [
            page[3 + i * 16 : 3 + (i + 1) * 16]
            for i in range(n)
            if page[3 + i * 16 : 3 + (i + 1) * 16] not in dropped
        ]
        seen = set(guids)
        for guid, _sid, _cnt in self._owned_guids(sess):
            if guid not in seen:
                guids.append(guid)
                seen.add(guid)
        return guids

    def _backpack_page(self, sess: PlayerSession, args: bytes = b"") -> bytes | None:
        """4/4 背包页：模板 guid 列表 + 服务端已知的已购物品 guid。

        带客户端分页参数时只回请求的那一页，否则回全量（内部调用需要全量
        列表，见 `_repair_guids`）。
        """
        page = self.tpl.get("4/4")
        if not page or page[0] != 0x06:
            return page
        guids = self._backpack_guids(sess)
        bounds = parse_container_page(args)
        if bounds is not None:
            offset, count = bounds
            guids = guids[offset:offset + count]
        return b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)

    def _item_class_of(self, sess: PlayerSession, guid: bytes) -> int | None:
        """物品 guid -> 物品定义的类别（def +0x48）。

        客户端 17/2 只带槽位不带类别，类别要从物品自身反查：
        已购物品走 inventory 的 item_id；模板物品用 4/5 元素里的定义下标
        反查 systemId。类别决定钓组组件数组里的 `fopbhlmkcpe`。
        """
        row = inventory.find_by_guid(sess.userid, guid)
        if row is not None:
            info = items.item_definition(row["item_id"])
            if info is not None:
                return int(info[1])
        el = self._backpack_template_map().get(guid)
        if el is None or len(el) < 5 or el[0] != 0x01:
            return None
        tid = struct.unpack_from("<I", el, 1)[0]
        try:
            fields, _end = dtomodel.decode_body(items.layouts(), tid, el, 5)
        except Exception:  # noqa: BLE001
            return None
        sid = items.def_index_map().get(int(fields.get(dtomodel.FIELD_DEF) or 0))
        if not sid:
            return None
        info = items.item_definition(sid)
        return int(info[1]) if info is not None else None

    def _rig_owners(self, sess: PlayerSession) -> dict[bytes, bytes]:
        """配件 guid -> 所属竿 guid（该账号所有钓组）。

        按（账号, 钓组写入版本）缓存：一次 14/4 上鱼要给海杆 17 个配件
        构造元素，每个配件都重读全部钓组的话是几百次查询（客户端收鱼
        界面转圈）。任何 17/x 装配都会让 `rigs.version()` 变化，缓存
        自然失效。
        """
        key = (int(sess.userid), rigs.version())
        cached = self._rig_owner_cache.get(key)
        if cached is not None:
            return cached
        out: dict[bytes, bytes] = {}
        for rod, state in rigs.list_all(sess.userid):
            for guid in items.rig_guids(state):
                out[guid] = rod
        # 同一账号只保留最新版本，避免版本切换时无限增长。
        for old in [k for k in self._rig_owner_cache if k[0] == key[0]]:
            self._rig_owner_cache.pop(old, None)
        self._rig_owner_cache[key] = out
        return out

    def _element_for_guid(self, sess: PlayerSession, guid: bytes,
                          touch: bool = False,
                          owners: dict[bytes, bytes] | None = None,
                          wear_connection=None) -> bytes | None:
        """取某件物品当前应下发的元素（模板原样 / 已购物品动态构造）。

        鱼竿会带上服务端记录的钓组（rig）状态；装在竿上的配件会把
        `odflendafcg`（父物品）写成竿 guid。``touch`` 用于在线刷新路径：
        把元素的修改时间 `adhajflcpcd` 刷新为当前值，客户端
        `ppcleebjjpk` 才会用新元素覆盖内存里的旧对象。
        """
        tpl_map = self._backpack_template_map()
        row = inventory.find_by_guid(sess.userid, guid)
        if row is None and inventory.template_bait_materialized(sess.userid, guid):
            return None
        el = tpl_map.get(guid) if row is None else None
        if el is not None:
            replacement = self._starter_bait_map.get(guid)
            if replacement is not None and accounts.starter_bait(sess.userid) == "bloodworm":
                el = replacement
            # 模板鱼饵被吃掉以后，下发的副本要按记录的剩余数量改写：
            # 模板元素本身是官服抓包字节（红虫 30 / 蚯蚓 1），不能改源数据。
            # 没有消耗记录的模板物品（装备/线/钩）没有数量字段，原样返回。
            left = inventory.template_count(sess.userid, guid)
            # Food is removed entirely at zero; bait keeps its existing
            # count-zero delivery contract for detaching it from fishing rigs.
            if (el[:5] == px.enc_object(128, b"")) and (
                    (left is not None and left <= 0)
                    or guid in inventory.discarded_guids(sess.userid)):
                return None
            if left is not None:
                fixed = items.set_element_count(el, left)
                if fixed is not None:
                    el = fixed
            el = items.apply_saved_lure_hooks(
                el, inventory.lure_hooks(sess.userid, guid))
        if el is None:
            row = inventory.find_by_guid(sess.userid, guid)
            if row is not None:
                if int(row["count"] or 0) <= 0:
                    return None
                info = items.item_definition(row["item_id"])
                saved_card = (card_state.get_card(sess.userid, guid, connection=card_state.conn())
                              if info and info[1] == items.CARD_CLASS else None)
                if saved_card and saved_card["item_id"] == row["item_id"]:
                    el = dtomodel.encode_value(items.layouts(), cardcollection.card_object(saved_card, saved_card["deck_guid"]))
                else:
                    el = items.build_element(
                        row["item_id"], guid, count=int(row["count"]),
                        keep_nested=True,
                        hooks=inventory.lure_hooks(sess.userid, guid),
                        feed=inventory.get_parts(sess.userid, guid),
                    )
        if el is None:
            return None
        category = self._item_class_of(sess, guid)
        if category in items.CLOTHING_CLASSES:
            if row is None and guid in inventory.discarded_guids(sess.userid):
                return None
            slots = self._equipment_slot_map(sess)
            equipped = any(slots.get(slot) == guid for slot, cls in items.CLOTHING_SLOT_CLASSES.items()
                           if cls == category)
            el = items.set_clothing_equipped(el, equipped, touch=touch) or el
            el = self._finish_element(sess, guid, el, wear_connection=wear_connection)
            return (items.touch_element_deep(el) or el) if touch else el
        if items.is_rod(el):
            state = rigs.load(sess.userid, guid)
            if state:
                fixed = items.apply_rig(el, state)
                if fixed is not None:
                    el = fixed
            el = self._finish_element(sess, guid, el, wear_connection=wear_connection)
            # 耐久注入之后再刷时间戳：只刷顶层的话嵌套子件的损耗
            # 不会更新（客户端按 adhajflcpcd 是否变新决定覆盖）。
            return (items.touch_element_deep(el) or el) if touch else el
        if owners is None:
            owners = self._rig_owners(sess)
        # 船票：按库存记录决定下发「未使用」还是「使用中（带开始时刻）」。
        # 未使用 = 客户端按 E 会弹选择票界面；使用中 = 显示剩余租期。
        info = items.item_definition(str(row["item_id"])) if row is not None else None
        if info is not None and int(info[1]) == items.TICKET_CLASS:
            used = int(row["used_at"] or 0) if row is not None else 0
            ticket = boattickets.state(sess.userid, guid)
            expire = 0
            if ticket is not None:
                used = ticket["active"]
                if used:
                    expire = self._ticket_anchor(sess, ticket)
            if tour_state.is_rental(sess.userid, bytes(guid)):
                # 租赁船票在背包/详情里固定显示「未使用」，不给倒计时：
                # 客户端船票公式用进程游戏时钟，和旅行权益的剩余时间轴
                # 可能不同步，曾出现「船票剩 1 天 10 小时、飞机票剩 3 天
                # 10 小时」的矛盾显示。可用性由 3/7 校验按旅行权益给出。
                used, expire = False, 0
            state_el = items.set_ticket_state(el, bool(used), expire)
            if state_el is not None:
                el = state_el
        owner = owners.get(bytes(guid))
        fixed = items.set_parent(el, owner, touch=touch)
        el = self._finish_element(sess, guid, fixed if fixed is not None else el,
                                  wear_connection=wear_connection)
        return (items.touch_element_deep(el) or el) if touch else el

    def _finish_element(self, sess: PlayerSession, guid: bytes,
                        element: bytes | None, *, wear_connection=None) -> bytes | None:
        """下发前的最后处理：标称强度（断裂阈值）-> 收藏位 -> 部件耐久。"""
        if element is None:
            return None
        try:
            element = items.apply_strength(element)
        except Exception:  # noqa: BLE001
            log.exception("标称强度注入失败 guid=%s", bytes(guid).hex())
        try:
            # 工作坊换件：物品元素按 BOM 动态构造，玩家换上的型号要在下发前
            # 覆盖对应子件（4/5、4/22、800、21/2 全部走这里，保持同源）。
            # 必须放在 apply_strength 之后：卷线器的 _apply_reel_parameters
            # 会把摩擦片 ppibbfgiffa 写回该轮出厂值，先覆盖会被它抹掉。
            # 只有鱼竿/卷线器有可换部件，其它物品不查覆盖表。
            tid = (struct.unpack_from("<I", element, 1)[0]
                   if len(element) >= 5 and element[0] == 1 else 0)
            if tid in (items.ROD_TYPE, items.REEL_TYPE):
                overrides = partoverride.load_cached(sess.userid, guid)
                if overrides:
                    element = items.apply_part_overrides(element, overrides) or element
        except Exception:  # noqa: BLE001
            log.exception("换件覆盖注入失败 guid=%s", bytes(guid).hex())
        # 咬钩测试：把钩的强度拔高，避免 50 kg 的鱼按真实力量（~100 kg）
        # 一挣扎就把普通钩拉滑口（脱钩）。只影响下发给客户端的元素。
        try:
            # 装备强度保持客户端/数据库的真实值（用户实测：拔高整套强度
            # 对“鱼到岸边不结算”没有影响，问题不在拉力上限）。
            # `hook_strength_kg` 只在需要做对照实验时手动打开。
            kg = (self._bite_cfg or {}).get("hook_strength_kg")
            if kg:
                element = items.force_strength(element, float(kg))
        except Exception:  # noqa: BLE001
            log.exception("调试钩强度注入失败 guid=%s", bytes(guid).hex())
        try:
            # 模板物品不经过 build_element，收藏位要在这里补（4/5、4/22、
            # 800 三条路径都会经过这里）。
            element = items.apply_favorite(element, guid)
        except Exception:  # noqa: BLE001
            log.exception("收藏位注入失败 guid=%s", bytes(guid).hex())
        element = (self._wear_inject(sess, guid, element) if wear_connection is None
                   else self._wear_inject(sess, guid, element, connection=wear_connection))
        # Native bit 0x10 bypasses level/skill requirements for an entire rod.
        # Recompute from current account-scoped rental ownership on every send;
        # never copy the bit from samples or retain it after expiry. A mixed
        # rig must keep ordinary checks so owned accessories gain no exemption.
        element = items.set_usage_exempt(element, False)
        try:
            exempt_guids = tour_state.usage_exempt_guids(sess.userid)
            exempt = bytes(guid) in exempt_guids
            if exempt and items.is_rod(element):
                current_rig = rigs.load(sess.userid, guid)
                sent_rig = items.read_rig(element)
                parts = items.rig_guids(current_rig)
                exempt = (bool(current_rig and sent_rig)
                          and parts == items.rig_guids(sent_rig)
                          and parts.issubset(exempt_guids))
            if exempt:
                element = items.set_usage_exempt(element, True)
        except Exception:  # noqa: BLE001
            log.exception("旅行装备使用资格读取失败，保留正常门槛 guid=%s", bytes(guid).hex())
        try:
            # 杆架（类别 79）：补上自带信号器的配置数组 cfpajgilkng。
            # 必须放在 apply_strength / wear.inject 之后——那两个函数会
            # 按 dto_layouts 重编码整个元素，而 11502（cmdhipmffij）的
            # 布局是空的，会把信号器数组丢成空 body。
            element = items.apply_rod_pod_alarms(element)
        except Exception:  # noqa: BLE001
            log.exception("杆架信号器配置注入失败 guid=%s", bytes(guid).hex())
        return element

    def _pack_op(self, sess: PlayerSession, args: bytes) -> bytes:
        """4/9 背包物品操作：目前实测只有“我的最爱”收藏切换。

        客户端发 (容器, 操作=1, 目标状态, guid[])。服务端以前没实现、
        客户端本地也不存状态，目标值可能和当前状态不同步，所以按服务端
        记录的当前状态取反（点一次切一次）。回执带更新后的物品元素，
        客户端据此刷新卡片星标；模板物品（4/4/4/5 模板背包里的装备）
        没有已购记录，但收藏表照样能存 guid。
        """
        nums, guids = parse_pack_op(args)
        if not guids:
            log.info("4/9 没解析出物品 args=%s", args[:48].hex())
            return use_item_ok()
        updated: list[bytes] = []
        for guid in guids:
            row = inventory.find_by_guid(sess.userid, guid)
            current = inventory.favorite(sess.userid, guid)
            new = not bool(current)
            inventory.set_favorite(sess.userid, guid, new)
            log.info("4/9 收藏切换 guid=%s item=%r -> %s（参数 %s）",
                     guid.hex(), row["item_id"] if row is not None else None,
                     new, nums)
            el = self._element_for_guid(sess, guid, touch=True)
            if el is not None:
                updated.append(el)
        # 800 回执里的元素不会替换客户端已存在的物品对象（实测），星标
        # 要靠 4/22 重推刷新；背包界面重建期会丢包，所以延迟双推。
        self._push_element_refresh(sess, guids)
        return use_item_ok(added=updated or None)

    def _push_element_refresh(self, sess: PlayerSession,
                              guids: list[bytes]) -> None:
        """用 4/22 重推一批物品（模板物品也推），延迟双推跨过 UI 重建。"""
        if self._conn is None or not guids:
            return

        def fire() -> None:
            try:
                for delay in (0.5, 1.5):
                    time.sleep(delay)
                    # Rebuild each retry from current inventory. A tour may
                    # expire between pushes; replaying old bytes revives its UI.
                    for guid in guids:
                        with baitinventory.operation(sess.userid):
                            el = self._element_for_guid(sess, guid, touch=True)
                            if el is not None:
                                self._conn.push(4, 22, items.PUSH_HEAD + struct.pack("<H", 1)
                                                + el + items.PUSH_TAIL)
            except Exception:  # noqa: BLE001
                log.exception("物品 4/22 刷新推送失败")

        try:
            threading.Thread(target=fire, daemon=True).start()
        except RuntimeError:
            # Refresh delivery must not undo the response to a committed purchase.
            log.exception("物品 4/22 刷新线程启动失败")

    def _wear_inject(self, sess: PlayerSession, guid: bytes,
                     element: bytes | None, *, connection=None) -> bytes | None:
        """把该账号保存的部件耐久写进下发的物品元素。

        所有对客户端的物品下发（4/5、4/22、800、3/30、17/x）最终都经过
        `_element_for_guid`，所以在这里统一注入就够了；购买首推的元素
        永远是全新物品，不需要单独处理。
        """
        if element is None:
            return None
        try:
            return (wear.inject(sess.userid, guid, element) if connection is None
                    else wear.inject(sess.userid, guid, element, connection=connection))
        except Exception:  # noqa: BLE001
            log.exception("耐久注入失败 guid=%s", bytes(guid).hex())
            return element

    def _wear_current_rod(self, sess: PlayerSession) -> bytes | None:
        """当前手持竿（14/3、14/7、14/12 只带客户端随机的钓组实例 guid，
        不能用来绑定装备，只能落到账号当前手持的竿）。"""
        rod = self._held_rod_guid(sess)
        if rod is None:
            rod = self._inventory_rod(sess)
        return rod

    def _wear_parts(self, sess: PlayerSession, guid: bytes) -> list[str]:
        key = (int(sess.userid), bytes(guid))
        cached = self._wear_part_cache.get(key)
        if cached is not None:
            return list(cached)
        try:
            element = self._element_for_guid(sess, guid)
        except Exception:  # noqa: BLE001
            return []
        parts = tuple(wear.parts_in_element(element))
        self._wear_part_cache[key] = parts
        return list(parts)

    def _assert_item_usable(self, sess: PlayerSession, guid: bytes) -> None:
        """Reject exhausted real parts, including wear without an explicit break."""
        damaged = set(wear.unusable_parts(sess.userid, guid))
        if not damaged:
            return
        # Hook slots can be removed/replaced during this session. A cached
        # list of former parts must not make an empty slot block the lure.
        actual = wear.parts_in_element(self._element_for_guid(sess, guid))
        if damaged.intersection(actual):
            raise RpcError("装备已损坏，请维修或更换后再使用")

    def _assert_rig_usable(self, sess: PlayerSession, rod: bytes) -> None:
        state = self._load_rig(sess, rod)
        for guid in {bytes(rod)} | items.rig_guids(state):
            self._assert_item_usable(sess, guid)

    def _record_fish_loss(self, sess: PlayerSession, st: dict) -> bool:
        """Count one accepted, unsettled fish; empty casts and releases are not losses."""
        guid = st.get("fish_guid")
        if (not st.get("in_water") or st.get("landing_pending")
                or not (st.get("accepted_fish") is not None or st.get("fight_had_fish"))
                or not isinstance(guid, bytes) or len(guid) != 16 or not any(guid)):
            return False
        if not progression.catch_awarded(sess.userid, guid):
            if playerstats.record_escape(sess.userid, guid):
                self._push_profile(sess)
                return True
        return False

    def _record_cast(self, sess: PlayerSession, rod: bytes, distance: float | None) -> None:
        rod_id = self._system_id_of(sess, rod)
        state = self._load_rig(sess, rod)
        runtime = self._rig_state(sess.userid, rod)
        if runtime is not None:
            runtime["qualification_rig_type"] = state.get("type")
        reel = state.get("reel")
        reel_id = self._system_id_of(sess, reel) if reel else None
        rod_type, reel_type = playerrecords.casting_equipment_types(rod_id, reel_id)
        # Retransmits retain the server request identity. Rod-ready 14/3 is not
        # another cast; float/spinning casts may never send that notification.
        request = getattr(sess, "rpc_request_id", None) or uuid.uuid4().hex
        if playerstats.record_cast(sess.userid, "14/2:" + str(request),
                                   distance_m=distance, rod_id=rod_id, reel_id=reel_id,
                                   rod_type=rod_type, reel_type=reel_type):
            self._push_profile(sess)

    def _end_broken_cast(self, sess: PlayerSession, rod: bytes) -> None:
        """Invalidate only this rod's active fish and any delayed bite workers."""
        st = self._rig_state(sess.userid, rod)
        if st is not None and st["in_water"]:
            self._release_bait_quota(st)
            if not self._record_fish_loss(sess, st):
                self._push_profile(sess)
            generation = st["gen"] + 1
            st.update(self._RIG_STATE_DEFAULTS)
            st["gen"] = generation
            st["tension_fired"] = True

    def _wear_reel(self, sess: PlayerSession, args: bytes) -> None:
        """14/7 收线状态：更新资格水深、累计拉锯时长与收线体力。

        客户端每秒上报一次状态对象（type 20）。**2026-11-13 更正**：
        `halihhfpmih` 是客户端本地测深（水面到钓组下方地形/碰撞面的
        米数），不是收线速度。摩擦片自 2026-11-15 起改由 17/9 的出线
        打滑遥测结算（见 `_wear_brake_slip`），这里不再扣耐久；
        `halihhfpmih` 只用于资格任务水深。

        请求第一个 guid 是竿 guid：多杆同时收线时按竿分别计时/累计
        `pull_seconds`。
        """
        rig = self._rig_of(args)
        st = self._rig_state(sess.userid, rig)
        fields = reel_state(args) or {}
        speed = fields.get(wear.REEL_SPEED_FIELD)
        speed = float(speed) if isinstance(speed, (int, float)) else None
        if st is not None:
            # 顺水漂流只看 lanebkckgpi&64；2048 是底层/到底，不参与。
            animation = fields.get("lanebkckgpi")
            if isinstance(animation, (int, float)):
                mask = int(animation)
                st["qualification_animation"] = mask
                st["anim_mask"] = mask
                # 底部静止（0x800）：底钓的饵已经落到水底。抽鱼守门按
                # **当前帧**判定，每次 14/7 覆盖，不能沿用「抛竿后曾经
                # 出现过一次」的旧位。settled_at 只留作诊断。
                settled = bool(mask & BITE_SETTLE_MASK)
                st["settled_now"] = settled
                if settled and st.get("in_water"):
                    st["settled_at"] = time.time()
                # 淡水路亚状态记忆：14/7 每秒一包，玩家收线/抽竿动作可能
                # 只出现在一包里（0x20 激溅、0x100 犬步都是一闪而过），
                # 按单帧判定会漏掉。把最近 memory_s 秒内的位 OR 起来，
                # baitplan 用它判断「有没有移动/打状态」。
                stamp = time.time()
                memory = float(baitplan.lure_config().get("memory_s") or 0.0)
                last_mask = float(st.get("lure_mask_at") or 0.0)
                recent = int(st.get("lure_recent_mask") or 0)
                if last_mask and stamp - last_mask > memory:
                    recent = 0
                if mask:
                    # 只有真正出现状态时才刷新记忆时间；14/7 每秒一包 0 不能
                    # 把「已经过去的状态」一直续命。
                    recent |= mask
                    st["lure_mask_at"] = stamp
                st["lure_recent_mask"] = recent
            # 资格任务水深：14/2 的 hkgndoipdlc 是连接器长度，不能用；
            # 14/7 的 halihhfpmih 才是钓点水深（水面−下方地形/碰撞面）。
            depth = fields.get("halihhfpmih")
            if isinstance(depth, (int, float)) and math.isfinite(depth) and depth > 0:
                st["qualification_depth_m"] = float(depth)
            # 饵所在深度：水面 Y 通常为 0，饵深 = -钓组世界 y。
            bait_y = fields.get("bjgjacahgkn")
            if isinstance(bait_y, (int, float)) and math.isfinite(bait_y):
                st["bait_depth_m"] = max(0.0, -float(bait_y))
            st["env_fresh"] = True
            # 静默 / 状态 3/6 之后的续口：到期时复用同一条鱼重推。底钓
            # 架杆不动时客户端每秒都发 14/7，续口就由这里驱动，不需要
            # 玩家收杆重抛才有下一口。
            self._maybe_resume_bite(sess, st, rig)
            # 咬钩确认（8/6）或静默接受后一直没人提竿：客户端可能在本地
            # 把鱼放走了。超时后清掉这一尾并重排下一口。
            self._maybe_hold_timeout(sess, st, rig)
            # 海图咬钩判定被挂起（等 14/7 水深 / 等抽停或底层运动）：
            # 条件满足或超时后按同一杆的参数自动补一次。
            wait = st.get("wait_bite")
            if (isinstance(wait, dict) and st.get("in_water")
                    and st.get("push_cfg") is None
                    and not st.get("landing_pending")):
                kind = wait.get("kind")
                age = time.time() - float(wait.get("at") or 0)
                ready = False
                if kind == "depth":
                    # 饵还在 0~5 米下沉时不判（海图最浅鱼层 5 米），等到
                    # 下沉过 5 米再按当前饵深补判。
                    ready = (isinstance(st.get("bait_depth_m"), (int, float))
                             and st["bait_depth_m"] >= baitplan.SEA_MIN_FISH_DEPTH)
                elif kind == "observe":
                    # 海图随时判断：判定挂起后，只要饵深（按米）、作动位或
                    # 钓组本身发生变化，就用当前状态重新判定一次。玩家收线
                    # 到另一个水层继续打状态时，这里会把新的水层/作动送进
                    # _schedule_bite；仍然没鱼就继续挂起观察，不会判死整杆。
                    depth = st.get("bait_depth_m")
                    if (isinstance(depth, (int, float))
                            and depth >= baitplan.SEA_MIN_FISH_DEPTH):
                        ctx = self._bait_context(sess.userid, rig)
                        key = self._bite_state_key(ctx)
                        if key != wait.get("last"):
                            wait["last"] = key
                            ready = True
                else:
                    need = wait.get("need")
                    if need:
                        # 淡水路亚：按最近 memory_s 秒的状态补判。旋转/复合
                        # 亮片只要饵移动，维基虫任何状态，其余要打状态。
                        # 状态记忆按时间戳过期（空闲时 14/7 十几秒一包）。
                        mask = st.get("lure_recent_mask")
                        shown_at = float(st.get("lure_mask_at") or 0.0)
                        memory = float(baitplan.lure_config().get("memory_s")
                                       or 0.0)
                        if (not shown_at
                                or time.time() - shown_at > memory):
                            mask = 0
                        ready = baitplan.lure_state_ok(need, mask)
                    else:
                        # 等动作：海图玩家会来回切换手法，只要出现抽停/
                        # Jig梯阶/底层运动就补发；不设超时，不会把
                        # 还在钓鱼的杆次判死。
                        mask = int(st.get("qualification_animation") or 0)
                        ready = bool(mask & baitplan.ANIM_SEA_ACTION)
                if ready:
                    st["wait_bite"] = None
                    # 路亚最短等待（抛竿后 1~3 秒）：状态在首推之前就到了
                    # 也不能提前出鱼。海图 lure_min_bite_at 为 0，保持 0.3 秒。
                    delay = max(
                        0.3, float(st.get("lure_min_bite_at") or 0.0)
                        - time.time())
                    log.info("补发咬钩（%s，竿 %s，已等 %.1fs，水深 %.2fm，动作 0x%x）",
                             {"depth": "水深到达", "observe": "水层/作动变化"}
                             .get(kind, "路亚状态满足" if wait.get("need")
                                  else "动作/超时"),
                             rig.hex()[:8], age,
                             st.get("qualification_depth_m") or 0.0,
                             int(st.get("qualification_animation") or 0))
                    self._schedule_bite(
                        rig, sess.userid, delay=delay,
                        hook_guid=wait.get("hook_guid"),
                        hook_strength=wait.get("hook_strength"),
                        distance=wait.get("distance"),
                        in_water=bool(wait.get("in_water")))
        if speed is None or speed < wear.REEL_SPEED_MIN:
            if st is not None:
                st["reel_at"] = 0.0
            return
        now = time.time()
        last = st["reel_at"] if st is not None else 0.0
        if st is not None:
            st["reel_at"] = now
        dt = 1.0 if not last else max(0.2, min(5.0, now - last))
        # 收线中：累计本竿本轮拉锯时长（断裂判定用）。
        if st is not None:
            st["pull_seconds"] += dt
        # 摇轮收线额外消耗体力：常规收线约 1.2 m/s 记为 1 倍，快摇最多 2 倍。
        try:
            vital_state.spend_reeling(sess.userid, dt, min(speed / 1.2, 2.0), now=now)
        except Exception:  # noqa: BLE001 - 状态异常不能打断收线/磨损
            log.exception("收线体力消耗失败 userid=%s", sess.userid)

    def _wear_brake_slip(self, sess: PlayerSession, rod: bytes | None,
                         st: dict | None, report: dict | None,
                         now: float) -> None:
        """17/9 实测出线打滑 -> 摩擦片磨损（线杯转动才减耐久）。

        口径与开源 rf4server 的 `reel_fight_wear.go` 一致（2026-11-15
        对齐），只认客户端本地物理算出来的两个量：

          * `epfoccjnimj` 当前线载（kg）；
          * `cdjnfjinpom` 当前泄力（kg）；
          * `gilhgpedkhc` 是否在搏鱼。

        只有搏鱼中、且线载 > 泄力 × `BRAKE_SLIP_DEADBAND`（1.05）时，
        线杯才会被鱼拉得出线，才算打滑。打滑时长取相邻两条 17/9 的
        真实间隔（客户端约 0.1~0.6 秒一条），单条最多折算
        `BRAKE_SLIP_MAX_TICK` 秒，避免迟到上报一次记满整段。

        收线时线杯不相对转动、挂底时线卡在障碍物上、空竿时没有连续的
        17/9，这三种情况都不磨。锁轮档客户端上报的泄力是 +∞，比较自然
        不成立（不出线），同样不磨。
        """
        if st is None or not report:
            return
        # 不是搏鱼（挂底/空钩/待机）：线杯不转，清零计时。
        if not report.get("gilhgpedkhc"):
            st["brake_slip_at"] = 0.0
            return
        load = report.get("epfoccjnimj")
        drag = report.get("cdjnfjinpom")
        if not isinstance(load, (int, float)) or not isinstance(drag, (int, float)):
            st["brake_slip_at"] = 0.0
            return
        load, drag = float(load), float(drag)
        if not math.isfinite(load) or not math.isfinite(drag) or drag <= 0:
            st["brake_slip_at"] = 0.0
            return
        if load <= drag * wear.BRAKE_SLIP_DEADBAND:
            # 没超泄力：线杯被泄力器锁住，不出线，也不磨。
            st["brake_slip_at"] = now
            return
        last = float(st.get("brake_slip_at") or 0.0)
        st["brake_slip_at"] = now
        dt = (wear.BRAKE_SLIP_FIRST_TICK if not last else
              max(0.0, min(wear.BRAKE_SLIP_MAX_TICK, now - last)))
        if dt <= 0 or not isinstance(rod, (bytes, bytearray)) or len(rod) != 16:
            return
        rod = bytes(rod)
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            log.exception("打滑磨损：读取竿 %s 钓组失败", rod.hex())
            return
        zero = b"\x00" * 16
        reel = state.get("reel")
        if (not isinstance(reel, (bytes, bytearray)) or len(reel) != 16
                or bytes(reel) == zero):
            return
        reel = bytes(reel)
        if "reel.brake" not in self._wear_parts(sess, reel):
            return
        setting = int((state.get("settings") or {}).get("cneblbfjidi") or 0)
        # 轮油的「轮子所有部件耐久加成」同样作用于摩擦片：打滑秒数 ÷ 加成。
        factor = self._reel_oil_state(sess, reel)[1]
        # 耐久读取只为诊断日志（5 秒一条），别每条 17/9 都多查一次库。
        log_due = now - float(st.get("brake_log_at") or 0.0) >= 5.0
        before = wear.cond(sess.userid, reel, "reel.brake") if log_due else None
        condition = wear.add_brake_slip(sess.userid, reel, dt / factor, setting)
        if log_due:
            st["brake_log_at"] = now
            log.info("摩擦片打滑（竿 %s，档位 %d）：本段 %.2fs，线载 %.2fkg > "
                     "泄力 %.2fkg，耐久 %.2f%% -> %.2f%%",
                     rod.hex()[:8], setting, dt, load, drag,
                     before * 100.0, condition * 100.0)
        if condition <= 0:
            # 摩擦片磨穿：泄力失效，结束本杆让客户端重建钓组。
            self._end_broken_cast(sess, rod)
            self._schedule_rig_push(sess, rod, {reel}, delay=0.2,
                                    allow_in_water=True)

    def _break_weakest_piece(self, sess: PlayerSession, rod: bytes,
                             state: dict, pull: float,
                             force: bool = False,
                             reported: bytes | None = None) -> dict | None:
        """处理 17/9 断件。

        官服口径（2026-11-14 对齐开源 `breakLineOrRod`）：

        * 17/9 参数是 `[竿 guid, 配件 guid, type23]`，**第二个 guid 是客户端
          本地物理判定的断件**。上报件属于本钓组时按它断（`reported_hit`），
          不再自己挑最弱件；
        * 上报件为空/zero/不在装配里时才回退最弱件，且**竿排在最后**：
          压杆（竿标称最弱但没受力）时客户端不报竿，不能因为"满红持续"
          就炸竿——这是官服不会炸竿的关键；
        * `force=True`（连续 17/9）但没有明确断件时，还要看 type23 上报的
          线载 `epfoccjnimj` 是否到达最弱件阈值 `kflopmfokna`，没到就只保留
          满红/挂底语义。

        ``force=False`` 是收线拉锯路径，保持原有时长 × 公斤的近似。
        """
        zero = b"\x00" * 16
        entries: list[tuple[str, bytes, float | None]] = []

        def add(kind: str, guid: bytes) -> None:
            part = wear.GEAR_PARTS.get(kind)
            if part is None:
                return
            # 已经断掉的不再参与（否则会反复炸同一件）。
            try:
                if wear.is_broken(sess.userid, guid, part):
                    return
            except Exception:  # noqa: BLE001
                pass
            try:
                entries.append(
                    (kind, guid,
                     wear.element_strength(self._element_for_guid(sess, guid))))
            except Exception:  # noqa: BLE001
                log.exception("断裂判定：读取 %s %s 失败", kind, guid.hex())

        add("rod", bytes(rod))
        for kind, key in (("reel", "reel"), ("line", "line")):
            guid = state.get(key)
            if isinstance(guid, (bytes, bytearray)) and len(guid) == 16 \
                    and bytes(guid) != zero:
                add(kind, bytes(guid))
        for cls, guid, _pos in state.get("comps") or []:
            guid = bytes(guid)
            if guid == zero:
                continue
            cls = int(cls)
            if cls in (13, 15):
                add("leader", guid)
            elif cls == 12:
                add("hook", guid)
        # 拟饵自带/换上去的三本钩：嵌套在拟饵元素 gpoaffnjbdo 里，不在
        # comps 的独立组件中，只能从元素内部读。断钩只摘该槽，拟饵保留。
        lure_hooks: dict[bytes, tuple[bytes, int]] = {}
        for cls, guid, _pos in state.get("comps") or []:
            if int(cls) != items.LURE_CLASS:
                continue
            lure_guid = bytes(guid)
            if lure_guid == zero:
                continue
            try:
                el = self._element_for_guid(sess, lure_guid)
            except Exception:  # noqa: BLE001
                log.exception("断裂判定：读取拟饵 %s 失败", lure_guid.hex())
                continue
            for hook in items.lure_hooks_in_element(el):
                hook_guid = hook["guid"]
                if hook_guid in lure_hooks:
                    continue
                lure_hooks[hook_guid] = (lure_guid, int(hook["slot"]))
                entries.append(("lure_hook", hook_guid, float(hook["kg"])))
        weakest = wear.pick_reported(entries, reported)
        reported_hit = weakest is not None
        if weakest is None:
            weakest = wear.pick_weakest(entries)
            if weakest is not None and weakest[3] == "rod":
                # 压杆：竿标称最弱，但客户端没有上报竿断。回退路径里只要
                # 还有别的承力件就先断别的；一个非竿候选都没有时不炸，
                # 与官服「17/9 上报件优先、不凭空炸竿」一致。
                others = wear.pick_weakest(
                    [entry for entry in entries if entry[0] != "rod"])
                weakest = others
        if weakest is None:
            if force and not reported_hit:
                log.info("17/9 满红但客户端没有上报竿断，且没有非竿承力件：不炸竿")
            return None
        strength, guid, part, kind = weakest
        load = pull * PULL_KG_PER_SEC
        result = {
            "at": int(time.time()),
            "pull": round(pull, 2),
            "load": round(load, 2),
            "kind": kind,
            "part": part,
            "guid": guid.hex(),
            "strength": round(strength, 3),
            "broken": False,
            "reported": reported.hex() if isinstance(reported, (bytes, bytearray))
            and len(reported) == 16 else None,
            "reported_hit": reported_hit,
        }
        if force and not reported_hit:
            # 没有明确断件：用客户端自己算的线载/最弱件阈值兜底。压杆时
            # 力度条满红但线载离阈值还很远，不能断任何件。
            rig_st = self._rig_state(sess.userid, rod) or {}
            report = rig_st.get("tension_report") or {}
            client_load = report.get("epfoccjnimj")
            client_threshold = report.get("kflopmfokna")
            if isinstance(client_load, (int, float)) \
                    and isinstance(client_threshold, (int, float)) \
                    and client_threshold > 0:
                limit = min(float(client_threshold), float(strength))
                if float(client_load) + 1e-9 < limit:
                    result["skipped"] = "underload"
                    log.info("17/9 满红但线载 %.2fkg < 阈值 %.2fkg"
                             "（客户端最弱件 %.2fkg），不炸件",
                             float(client_load), limit, float(client_threshold))
                    return result
        if not force and (pull < PULL_BREAK_SECONDS or load < strength):
            return result
        if kind == "lure_hook":
            target = lure_hooks.get(guid)
            if target is None:
                log.warning("断裂：拟饵钩 %s 找不到所属拟饵，忽略", guid.hex())
                return result
            lure_guid, slot = target
            # 15/1 换上去的玩家钩子只存在于拟饵槽位表里：钩断就是没了，
            # 不能还原成背包物品。出厂钩的 guid 是派生的，本来就不在背包；
            # 玩家钩正常也已从背包扣掉，这里只是把旧数据里的残留一并清掉。
            mounted = [g for s, g, item in inventory.lure_hooks(sess.userid, lure_guid)
                       if s == slot and g == guid and item]
            inventory.clear_lure_hook(sess.userid, lure_guid, slot)
            removed_hooks, _refreshed = self._remove_backpack_items(sess, mounted)
            self._wear_part_cache.pop((int(sess.userid), lure_guid), None)
            if tour_state.is_rental(sess.userid, lure_guid):
                # The supplied lure is kept as one rental assembly. A broken
                # factory hook therefore requests a replacement of that assembly.
                wear.break_gear(sess.userid, lure_guid, "tour.lure_hook")
            self._push_element_refresh(sess, [lure_guid])
            # 钩断 = 鱼跑了，拟饵不能继续卡在钓组里：客户端物理还是“挂底”
            # 状态（用户实测断钩后仍挂在地上、提竿也脱不了困）。这里直接
            # 摘拟饵并重推钓组，和挂底脱困走同一条路径。
            dropped = self._detach_lure(sess, rod, "钩断脱困")
            if dropped:
                self._reset_snag_state(sess, rod)
            result["broken"] = True
            result["dropped"] = [g.hex() for g in dropped]
            result["lost"] = removed_hooks
            self._end_broken_cast(sess, rod)
            log.info("断裂：%s 拟饵钩 %s 槽 %d 断（%.2f kg），钩子已丢失 %d 件，"
                     "拟饵 %s 已摘回背包", "满红" if force else "拉锯",
                     guid.hex(), slot, strength, len(removed_hooks),
                     lure_guid.hex())
            return result
        if kind == "line":
            current = self._item_count_of(sess, guid)
            if self._item_class_of(sess, guid) != 11 or not current or current <= 0:
                return result
            runtime = self._rig_state(sess.userid, rod)
            result.update(linebreak.apply(
                sess.userid, guid, current,
                runtime.get("cast_dist") if runtime else None))
        else:
            wear.break_gear(sess.userid, guid, part)
        result["broken"] = True
        # 按钓组链条级联：线类断了，下游的前导/钩/拟饵跟着丢。
        result["dropped"] = self._cascade_after_break(
            sess, rod, state, kind, guid)
        self._end_broken_cast(sess, rod)
        log.info(
            "断裂：%s 最弱件 %s %s（%.2f kg），受力 %.1f 秒 -> 已处理；"
            "下游丢失 %d 件", "满红" if force else "拉锯",
            kind, guid.hex(), strength, pull, len(result["dropped"]))
        return result

    # 钓组链条：竿 -> 轮 -> 主线 -> 前导 -> 拟饵/钩。
    # 断在哪一环，只丢掉下游（轮/竿损坏不影响线组）。
    # 引线断 = 引线本体也没了（用户口径：炸了就是直接没了，不留耐久 0 的残件）。
    CASCADE_DROP = {
        "rod": (),
        "reel": (),
        "line": (13, 15, 12, 17, 27),
        "leader": (13, 15, 12, 17, 27),
        "hook": (12, 27),
    }

    def _remove_backpack_items(self, sess: PlayerSession, guids,
                               bait_guids: set[bytes] | None = None
                               ) -> tuple[list[str], list[bytes]]:
        """从背包删除一批物品，返回（已删除的 guid hex，仍有剩余的 guid）。

        已购物品按整件/整堆删除；模板物品按剩余数量扣除，扣到 0 时
        记入 discarded；鱼饵这类可堆叠挂饵只掉钩上那一件（``bait_guids``）。
        不在背包里的 guid（例如已装在拟饵上的钩子）直接跳过。
        """
        zero = b"\x00" * 16
        bait_guids = set(bait_guids or ())
        dropped: list[str] = []
        refreshed: list[bytes] = []
        for guid in dict.fromkeys(bytes(g) for g in guids):
            if len(guid) != 16 or guid == zero:
                continue
            try:
                row = inventory.find_by_guid(sess.userid, guid)
                if row is not None:
                    left = inventory.consume(
                        sess.userid, guid,
                        1 if guid in bait_guids else max(1, int(row["count"] or 0)))
                elif (guid in self._backpack_template_map()
                      or inventory.template_count(sess.userid, guid) is not None):
                    count = self._item_count_of(sess, guid) or 0
                    left = max(0, count - 1) if guid in bait_guids else 0
                    inventory.set_template_count(sess.userid, guid, left)
                    if left <= 0:
                        inventory.discard_template(sess.userid, guid)
                else:
                    continue
                if left:
                    refreshed.append(guid)
                else:
                    dropped.append(guid.hex())
            except Exception:  # noqa: BLE001
                log.exception("断裂后移除物品失败 guid=%s", guid.hex())
        if dropped:
            self._push_removed_guids([bytes.fromhex(g) for g in dropped])
        if refreshed:
            self._push_element_refresh(sess, refreshed)
        return dropped, refreshed

    def _cascade_after_break(self, sess: PlayerSession, rod: bytes,
                             state: dict, kind: str,
                             broken_guid: bytes) -> list[str]:
        """断线后按链条清理钓组与背包，返回被丢掉的 guid（hex）。

        * 主线断：保留剩余线，长度耗尽才移除；前导/钩/拟饵/挂饵丢失；
        * 前导断：前导本体、钩、拟饵、挂饵一起丢失；
        * 钩断：钩本体、挂饵丢失，拟饵保留；
        * 轮/竿损坏：不牵连任何线组配件。

        拟饵上的钩（15/1 换上去的独立钩）不在 comps 里，但拟饵被丢时
        必须跟着一起丢，否则会出现「拟饵没了、钩子还在背包」。
        """
        zero = b"\x00" * 16
        drop_classes = self.CASCADE_DROP.get(kind, ())
        doomed: list[bytes] = []
        bait_guids: set[bytes] = set()
        lures: list[bytes] = []
        if kind == "line":
            line = state.get("line")
            if isinstance(line, (bytes, bytearray)) and len(line) == 16 \
                    and bytes(line) != zero and not self._item_count_of(sess, bytes(line)):
                doomed.append(bytes(line))
                state["line"] = None
        if drop_classes:
            keep = []
            for cls, guid, pos in state.get("comps") or []:
                byte_guid = bytes(guid)
                if int(cls) in drop_classes and byte_guid != zero:
                    doomed.append(byte_guid)
                    if int(cls) == BAIT_CLASS:
                        bait_guids.add(byte_guid)
                    elif int(cls) == items.LURE_CLASS:
                        lures.append(byte_guid)
                else:
                    keep.append([cls, guid, pos])
            state["comps"] = keep
        for lure_guid in dict.fromkeys(lures):
            try:
                for _slot, hook_guid, hook_item in inventory.lure_hooks(
                        sess.userid, lure_guid):
                    if hook_item and len(hook_guid) == 16 and hook_guid != zero:
                        doomed.append(hook_guid)
            except Exception:  # noqa: BLE001
                log.exception("断裂后读取拟饵钩失败 lure=%s", lure_guid.hex())
        if kind in ("line", "leader", "hook"):
            try:
                rigs.save(sess.userid, rod, state)
            except Exception:  # noqa: BLE001
                log.exception("断裂后保存钓组失败 rod=%s", rod.hex())
        dropped, _refreshed = self._remove_backpack_items(
            sess, doomed, bait_guids)
        return dropped

    def _on_tension(self, sess: PlayerSession, args: bytes) -> None:
        """17/9 配件受力上报：挂底/满红时客户端每 0.1~0.6 秒发一条。

        正常待机或刚咬钩时 17/9 只发一条；**只有鱼线持续绷紧（挂底、
        大鱼对抗、力度条满红）才会连续高频上报**。服务端用它作为
        “满红持续”的判定信号：连续上报超过 PULL_BREAK_SECONDS 秒就
        炸掉钓组里最弱的一件（钩/引线/主线/轮/竿）。

        实测（2026-10-29，埃尔克湖挂底）：17/9 每 0.1~0.6 秒一条，
        参数 [容器, 竿 guid, 配件 guid, type 23 对象]，对象里
        `kflopmfokna` 是该配件的强度（kg）。
        """
        rod, reported = self._tension_guids(args)
        if rod is None:
            rod = self._rig_of(args) or self._wear_current_rod(sess)
        # 受力状态按竿记：多杆时 A 竿挂底满红不能把 B 竿的计时/“已炸一件”
        # 标记一起带走，也不能用 B 竿的 14/8 判断“是否在搏鱼”。
        st = self._rig_state(sess.userid, rod)
        if st is None:
            return
        now = time.time()
        report = self._decode_tension_report(args)
        # 摩擦片磨损独立于断裂开关：出线打滑是正常物理，按 17/9 实测的
        # 线载/泄力结算（口径见 _wear_brake_slip），关掉断裂也要磨。
        try:
            self._wear_brake_slip(sess, rod, st, report, now)
        except Exception:  # noqa: BLE001 - 磨损异常不能打断受力处理
            log.exception("摩擦片打滑磨损失败（竿 %s）",
                          rod.hex()[:8] if isinstance(rod, (bytes, bytearray)) else "?")
        if not PULL_BREAK_ENABLED:
            return
        duration = tension.observe(
            st, now, gap_seconds=TENSION_GAP_SECONDS,
            fight_active_seconds=FIGHT_ACTIVE_SECONDS,
            snag_hold_seconds=SNAG_HOLD_SECONDS)
        # 17/9 的对象里带客户端实测的泄力/线载/断裂力（type 23）。这些数
        # 以前直接丢掉，排查「多少钱的轮子拉多大的鱼不出线」只能靠猜；
        # 现在每竿每 2 秒打一条，并附服务端按同一公式算的对照值。
        self._log_tension_report(sess, rod, st, args, now, report=report)
        if not TENSION_BREAK_ENABLED:
            # 满红只当挂底/打滑信号，不炸装备（见 TENSION_BREAK_ENABLED 注释）。
            return
        if not tension.ready(st, duration, TENSION_BREAK_SECONDS):
            return
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            return
        try:
            result = self._break_weakest_piece(sess, rod, state, duration,
                                               force=True, reported=reported)
        except Exception:  # noqa: BLE001
            log.exception("17/9 挂底断裂判定失败")
            return
        if result is None:
            return
        self._last_break[sess.userid] = result
        log.info("17/9 满红 %.1f 秒（竿 %s，连续 %d 条上报）", duration,
                 rod.hex()[:8], int(st["tension_count"]))
        st["tension_count"] = 0
        if tension.mark_broken(st, result):
            affected = {bytes.fromhex(result["guid"])}
            self._schedule_rig_push(sess, rod, affected, delay=0.2,
                                    allow_in_water=True)

    def _tension_guids(self, args: bytes) -> tuple[bytes | None, bytes | None]:
        """17/9 的两个 guid：`[竿 guid, 配件 guid, type23]`（容器参数可选）。

        第二个 guid 是**客户端判定的断件**：客户端 `FishingSet.hmbjimllpme`
        取阈值最小且掷中断裂的件，经 `bbpmdcodcee.hikfdalijmn(竿, 件, msg)`
        发出来。空/zero 表示"这一条没有具体断件"（只是超载/满红遥测）。
        `parse_typed_args` 遇到内嵌对象 marker 0x01 就停，正好只拿到 guid。
        """
        try:
            params = parse_typed_args(args)
        except Exception:  # noqa: BLE001
            return None, None
        guids = [bytes(param) for param in params
                 if isinstance(param, (bytes, bytearray)) and len(param) == 16]
        rod = guids[0] if guids else None
        reported = guids[1] if len(guids) > 1 else None
        return rod, reported

    def _decode_tension_report(self, args: bytes) -> dict | None:
        """解 17/9 参数里的 type 23 对象（`dboabijkbif`）。

        客户端在这里上报它本地物理算出来的量（字段见 data/dto_layouts
        type 23）：
          kflopmfokna  最弱件断裂力 kg
          epfoccjnimj  当前线载 kg
          cdjnfjinpom  当前泄力 kg（= ((1−旋钮)×0.05+0.95) × bmpepnpmjho / 9.81）
          eiaffflnfjc  线长 m
          gilhgpedkhc  搏鱼中标志

        `parse_typed_args` 不认识内嵌对象（marker 0x01），所以直接按
        `01 <u32 23>` 定位。解不出来只影响诊断日志，不影响断件判定。
        """
        needle = b"\x01" + (23).to_bytes(4, "little")
        pos = args.find(needle)
        if pos < 0:
            return None
        try:
            body, _end = dtomodel.decode_body(
                items.layouts(), 23, args, pos + 5)
        except Exception:  # noqa: BLE001
            return None
        return body if isinstance(body, dict) else None

    def _log_tension_report(self, sess: PlayerSession, rod: bytes, st: dict,
                            args: bytes, now: float,
                            report: dict | None = None) -> None:
        """把 17/9 的客户端测量值与服务端同源模型写进日志（每竿 2 秒一次）。

        `report` 可由调用方预先解码（`_wear_brake_slip` 同一条上报复用），
        不传时按 `args` 自行解码。
        """
        if report is None:
            report = self._decode_tension_report(args)
        if not report:
            return
        st["tension_report"] = report
        if now - float(st.get("tension_report_at") or 0.0) < 2.0:
            return
        st["tension_report_at"] = now

        def kg(name: str) -> str:
            value = report.get(name)
            return ("%.2f" % value) if isinstance(value, (int, float)) else "?"

        log.info("17/9 客户端测量（竿 %s）：泄力 %s kg、线载 %s kg、"
                 "最弱件 %s kg、搏鱼=%s", rod.hex()[:8], kg("cdjnfjinpom"),
                 kg("epfoccjnimj"), kg("kflopmfokna"),
                 "1" if report.get("gilhgpedkhc") else "0")
        hint = self._tension_drag_hint(sess, rod, st)
        if hint:
            log.info("17/9 服务端泄力模型：%s", hint)

    def _tension_drag_hint(self, sess: PlayerSession, rod: bytes,
                           st: dict) -> str | None:
        """按客户端公式算本竿当前的泄力/顶部（每竿缓存一次）。

        读的是当前装配的卷线器元素里的摩擦片 `ppibbfgiffa` 与 17/14 保存的
        档位 `cneblbfjidi`。换轮/改档位后由 `_save_rig_setting` 清缓存。
        """
        if st.get("drag_hint") is not None:
            return st["drag_hint"]
        try:
            friction = None
            element = self._element_for_guid(sess, rod)
            parsed = items.read_rig(element) if element else None
            reel_guid = (parsed or {}).get("reel")
            if reel_guid:
                reel_element = self._element_for_guid(sess, reel_guid)
                friction = reeldrag.friction_kg_from_element(reel_element)
            state = self._load_rig(sess, rod) or {}
            setting = int((state.get("settings") or {}).get("cneblbfjidi") or 0)
            text = reeldrag.describe(friction, setting)
        except Exception:  # noqa: BLE001
            log.exception("17/9 泄力诊断失败")
            text = None
        st["drag_hint"] = text
        return text

    def _is_snagged(self, sess: PlayerSession,
                    rig: bytes | None = None) -> bool:
        """是否处于挂底状态（连续 17/9 后保持 ``SNAG_HOLD_SECONDS``）。

        不能再用“最近 3 秒有 17/9”：咬钩瞬间也会发一条 17/9，玩家几秒内
        提竿就会被误判成挂底，`clicks` 不涨，上鱼时的受力时长直接
        变 0。只有连续受力（挂底/满红）建立的保持窗口才算。

        “正在搏鱼”用**本竿**最近的 14/8 判断（`fight_last`），**不用
        `bite_at`**：后者从 14/9 第一条起 300 秒内都为真，会把整场挂底
        都盖掉。多杆时也不能看别根竿的 14/8。
        """
        st = self._rig_state(sess.userid, rig)
        if st is None:
            return False
        last_fight = st["fight_last"]
        if last_fight > 0 and (time.time() - last_fight) <= FIGHT_ACTIVE_SECONDS:
            # 鱼还在钩上拉线（14/8 在持续上报）：17/9 是搏鱼不是挂底。
            return False
        return st["snag_until"] > time.time()

    def _reset_snag_state(self, sess: PlayerSession,
                          rig: bytes | None = None) -> None:
        st = self._rig_state(sess.userid, rig)
        if st is None:
            return
        st["tension_since"] = 0.0
        st["tension_last"] = 0.0
        st["tension_fired"] = False
        st["tension_count"] = 0
        st["snag_clicks"] = 0
        st["snag_threshold"] = None
        st["snag_until"] = 0.0

    def _detach_lure(self, sess: PlayerSession, rod: bytes,
                     reason: str) -> list[bytes]:
        """把拟饵从钓组摘掉并重推 4/22（物品保留在背包）。

        挂底是客户端本地物理（拟饵卡在地形），服务端改不了物理状态；
        只有把拟饵从 rigs 里摘掉再重推竿+拟饵，客户端才会重建钓组，卡住
        的对象随之消失。钩断（鱼跑了）和挂底脱困都走这里。
        """
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            log.exception("%s：读取竿 %s 钓组失败", reason, rod.hex())
            return []
        zero = b"\x00" * 16
        keep: list[list] = []
        dropped: list[bytes] = []
        for cls, guid, pos in state.get("comps") or []:
            byte_guid = bytes(guid)
            if int(cls) == 17 and byte_guid != zero:
                dropped.append(byte_guid)
            else:
                keep.append([cls, guid, pos])
        if not dropped:
            log.info("%s：钓组里没有拟饵可摘", reason)
            return []
        state["comps"] = keep
        try:
            rigs.save(sess.userid, rod, state)
        except Exception:  # noqa: BLE001
            log.exception("%s：保存钓组失败 rod=%s", reason, rod.hex())
            return []
        log.info("%s：摘掉拟饵 %s（物品保留在背包）", reason,
                 ",".join(g.hex()[:8] for g in dropped))
        # 拟饵从钓组摘掉后必须重推：客户端对象仍带“装在竿上”的父引用/
        # 容器标记，不推的话看上去像从背包消失了。
        affected = {bytes(rod)} | set(dropped)
        self._schedule_rig_push(sess, rod, affected, delay=0.2,
                                allow_in_water=True)
        return dropped

    def _release_snag(self, sess: PlayerSession, clicks: int,
                      rod: bytes | None = None) -> None:
        """挂底脱困：3~6 次右键抬杆后把拟饵从钓组摇下来。"""
        if not (isinstance(rod, (bytes, bytearray)) and len(rod) == 16):
            rod = self._wear_current_rod(sess)
        if rod is None:
            return
        rod = bytes(rod)
        self._reset_snag_state(sess, rod)
        dropped = self._detach_lure(sess, rod, f"挂底脱困（{clicks} 次提竿）")
        if not dropped:
            log.info("挂底脱困：%d 次提竿，钓组里没有拟饵，仅重置状态", clicks)
            return
        log.info("挂底脱困：%d 次提竿后摇掉拟饵，钓组重建（竿 %s）",
                 clicks, rod.hex()[:8])

    def _keep_fish(self, sess: PlayerSession, args: bytes) -> bytes:
        """14/5 入护：把玩家刚钓到的鱼放进鱼护（容器 5）。

        请求参数是 (钓组 guid, 鱼 guid)。鱼 guid 是 14/4 上鱼响应里下发的
        那一个，属性（鱼种/重量/长度/体型档）在 `catch_pending` 里。

        响应 = `01 <u32 800>` + `03 02 "61" 01 00` + 一条裸 type 25 鱼，
        其中 `mfllbndghhe` 写成 5（鱼护）。官服 14/5 响应里同一条鱼的该
        字段正是从 14/4 的 4 变成 5——这就是“鱼进鱼护”的证据。
        """
        guids = typed_guids(args)
        fish = guids[1] if len(guids) >= 2 else None
        if fish is None:
            log.warning("14/5 没解析出鱼 guid args=%s", args[:48].hex())
            return USE_ITEM_OK
        place_now = places.load(sess.userid)

        def normalize(pend):
            place = pend.get("place") or place_now
            if pend.get("rarity") is None:
                pend["rarity"] = fish_market.rarity_code(place, pend["system_id"])
            if not pend.get("fish_size"):
                pend["fish_size"] = fish_market.grade_code(
                    place, pend["system_id"], int(pend["weight_g"])) or 0
            return pend

        # Moving a pending catch and selling it must contend on the same
        # SQLite transaction, otherwise a concurrent sale can be resurrected.
        # Resident history/deactivation uses the very same transaction as the
        # keepnet move and response encoding. Never publish half of the move.
        try:
            reply = corf.keep_pending(
                sess.userid, fish, normalize, prepare=keepnet.keep_reply,
                on_keep=namedfish.on_kept)
        except ValueError as exc:
            raise RpcError(str(exc)) from exc
        except Exception as exc:
            log.exception("14/5 入护失败，鱼获与居民状态已回滚")
            raise RpcError("入护失败，本次鱼获已保留，请重试。") from exc
        if reply is not None:
            log.info("14/5 入护 guid=%s", fish.hex())
            return reply
        # 既不在待入护、也不在鱼护里：不能凭空造鱼，也不能回官服模板里
        # 别人的鱼（客户端会把它加进鱼护，刷新就消失）。
        log.warning("14/5 鱼不在任何记录里 guid=%s（钓组=%s）",
                    fish.hex(), guids[0].hex() if guids else "?")
        return USE_ITEM_OK

    def _release_fish(self, sess: PlayerSession, args: bytes) -> bytes:
        """14/6 命名 + 放生。

        请求参数 = ``[Guid 钓组, Guid 鱼, string 名字]``（客户端
        ``bbpmdcodcee_jlihkmpekoo`` → 网络 14/6）。名字可以缺省，那就是
        普通放生；蓝冠鱼带名字放生时这条鱼变成该水域的「明星居民」。

        响应必须是 type 807 ``bnininmemgm``（客户端拿它同步背包），
        不能回 800，否则 ``Unable to cast`` 报错。
        """
        try:
            parsed = namedfish.parse_args(args)
            text = (parsed["name"] or "").strip()
            ok, reason = namedfish.validate_name(text)
            if not ok:
                raise ValueError(reason)
        except ValueError as exc:
            raise RpcError("放生请求无效：" + str(exc)) from exc
        fish = parsed["fish"]
        owner_name = getattr(sess, "nickname", "") or None

        def process(row, connection):
            if row.get("namedfish_id"):
                namedfish.on_released(row, owner_name, stamp=row.get("caught_at"),
                                      name=text, connection=connection)
            elif text:
                namedfish.name_fish(row, text, owner_name, connection=connection)

        try:
            reply = corf.release_pending(sess.userid, fish, process=process,
                                         prepare=namedfish.release_reply)
        except ValueError as exc:
            raise RpcError(str(exc)) from exc
        except Exception as exc:
            log.exception("14/6 放生失败，鱼获与居民状态已回滚")
            raise RpcError("放生失败，本次鱼获已保留，请重试。") from exc
        return reply if reply is not None else namedfish.release_reply()

    def _wear_fish(self, sess: PlayerSession,
                   rod: bytes | None = None,
                   cfg: dict | None = None) -> None:
        """14/4 确认鱼被拉到岸边 = 一次“上鱼”，整套可磨损部件各 +1。

        用户口径：所有频次型部件都以“上鱼”为一频次。鱼竿（导环）、
        卷线器（发动机/齿轮/轴承/线轴/润滑油）、拟饵身体、引线材料、
        鱼钩各记一次；竿坯/手柄/轮握把不消耗；摩擦片不在上鱼时扣，
        由 17/9 的出线打滑遥测单独累计（见 `_wear_brake_slip`）。

        轮子部件的磨损量再按轮油的「轮子所有部件耐久加成」缩放
        （`data/reel_oils.json` 的 `durability_pct`）：100% 原样，
        267.3% 就是磨损量除以 2.673。没装油时系数 1。

        鱼钩有两种来源：钓组组件里独立的钩（类别 12），以及拟饵自带的
        三本钩（141 的 `gpoaffnjbdo` 数组）。两者都按“钩子实例 + 槽位”
        分开记，避免一个拟饵上的三个钩共享同一份耐久。

        海钓多饵钓组（柳叶亮片/深海底钓挂多个软饵、珠子、钩串）：
        `cfg` 里带咬钩点信息（`bait_policy.food_arm` / `food_slot`），
        只有鱼真正咬中的那一组（辅助钩串 1001-1004/1005-1008/1009-1012
        或主轴组）里的拟饵与配件掉耐久，其它挂饵位置保持完好。
        竿/轮/主线/前导是整竿共用的，仍然整套各扣一次。

        `rod` 传 14/4 请求里的竿 guid：多杆时磨损要记在**真正上鱼的那
        根竿**上（按 `_wear_current_rod` 会记到手持竿）。
        """
        if not (isinstance(rod, (bytes, bytearray)) and len(rod) == 16):
            rod = self._last_rig or self._wear_current_rod(sess)
        if rod is None:
            return
        rod = bytes(rod)
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            log.exception("上鱼磨损读取竿 %s 钓组失败", rod.hex())
            return
        zero = b"\x00" * 16
        affected: set[bytes] = {bytes(rod)}
        touched: list[str] = []

        # 咬钩点（2026-11-18 用户口径）：海钓多饵钓组里鱼咬哪个挂饵位置，
        # 就只有那个位置里的软饵、珠子与钩掉耐久。没有咬钩点信息时
        # （固定鱼/旧数据/测试）保持原来的整套扣减。
        policy = ((cfg or {}).get("bait_policy") or {}) if isinstance(cfg, dict) else {}
        bite_arm = policy.get("food_arm")
        try:
            bite_arm = int(bite_arm) if bite_arm is not None else None
        except (TypeError, ValueError):
            bite_arm = None
        bite_slot = policy.get("food_slot")
        try:
            bite_slot = int(bite_slot) if bite_slot is not None else None
        except (TypeError, ValueError):
            bite_slot = None

        def in_bite_group(slot) -> bool:
            """槽位是否属于鱼咬中的那一组挂饵位置。"""
            if bite_arm is None:
                return True
            try:
                slot = int(slot)
            except (TypeError, ValueError):
                return True
            if 1001 <= slot <= 1012:
                # 辅助钩串：1001/1005/1009 各自带 3 个饵槽，共 4 个槽一组。
                return (slot - 1001) // 4 + 1 == bite_arm
            if bite_arm > 0:
                # 鱼咬在辅助钩串上：主轴上的饵/钩不磨损。
                return False
            # 主轴组：只磨咬中的那个饵槽与主钩（250）；主轴其它挂饵位置
            # （300/325/326/350/351…）保持完好。
            return slot == bite_slot or slot == 250

        def tick_parts(owner: bytes, factor: float = 1.0) -> None:
            # 轮油耐久加成：factor>1 表示磨损更慢（磨损量 ÷ factor）。
            amount = 1.0 / factor if factor > 0 else 1.0
            for part in self._wear_parts(sess, owner):
                # 摩擦片只在 17/9 出线打滑时磨；不消耗部件（竿坯/手柄/
                # 握把）不建记录，也不写日志。
                if part == "reel.brake" or wear.limit_for(part) is None:
                    continue
                wear.tick(sess.userid, owner, part, amount)
                touched.append(f"{owner.hex()[:8]}:{part}")

        tick_parts(bytes(rod))
        reel = state.get("reel")
        if isinstance(reel, (bytes, bytearray)) and len(reel) == 16                 and bytes(reel) != zero:
            affected.add(bytes(reel))
            factor = self._reel_oil_state(sess, bytes(reel))[1]
            tick_parts(bytes(reel), factor)
        for cls, guid, slot in state.get("comps") or []:
            guid = bytes(guid)
            if guid == zero:
                continue
            cls = int(cls)
            # 拟饵/软饵/珠子（17）与独立钩（12）只磨损咬钩的那一组；
            # 主线（15）/前导（13）整竿共用，照旧每个都扣。
            if cls in (12, 17) and not in_bite_group(slot):
                continue
            if cls in (12, 17, 13, 15):
                affected.add(guid)
                tick_parts(guid)
        log.info("上鱼磨损 %d 项（竿 %s，咬钩点 arm=%s）：%s", len(touched),
                 rod.hex()[:8], "-" if bite_arm is None else bite_arm,
                 ",".join(touched))

        # 力度条满红（服务端近似）：本轮“咬钩 -> 上鱼”期间的**提竿次数**
        # 折算受力时长（每次 1 秒），再与最弱件强度比较。
        # 不用咬钩到上鱼的总时长：实测有 190 秒才上鱼的记录，和满红无关，
        # 会把好装备误炸；提竿（14/9）才是玩家真正在拉线的动作。
        st = self._rig_state(sess.userid, rod)
        clicks = 0
        if st is not None:
            clicks = st["clicks"]
            st["bite_at"] = 0.0
            st["clicks"] = 0
            st["pull_seconds"] = 0.0
            st["reel_at"] = 0.0
            st["brake_slip_at"] = 0.0
            st["tension_since"] = 0.0
            st["tension_last"] = 0.0
            st["tension_fired"] = False
            st["tension_count"] = 0
            st["snag_clicks"] = 0
            st["snag_threshold"] = None
            st["snag_until"] = 0.0
        # 第一次 14/9 是“咬钩”本身，之后每次才是提竿。
        pull = float(max(0, clicks - 1))
        broke = False
        if PULL_BREAK_ENABLED and pull > 0:
            try:
                result = self._break_weakest_piece(sess, bytes(rod), state, pull)
            except Exception:  # noqa: BLE001
                log.exception("14/12 断裂判定失败")
                result = None
            if result is not None:
                self._last_break[sess.userid] = result
                if result["broken"]:
                    broke = True
                    affected.add(bytes.fromhex(result["guid"]))
        if touched or broke:
            # 鱼获界面关闭后刷新竿/轮/配件，玩家再打开详情就能看到新耐久。
            self._schedule_rig_push(sess, rod, affected, delay=2.0)

    def _backpack_details(self, sess: PlayerSession, args: bytes) -> bytes | None:
        """4/5 物品详情：按请求的 guid 顺序返回对应元素。

        模板 guid 直接用官服元素；已购物品按商品类别 + 部件 BOM 动态构造。
        响应不带尾字节（客户端会校验“解析长度 == payload 长度”）。
        """
        card_state.conn()  # details can arrive before the first 4/4 page
        tpl_map = self._backpack_template_map()
        requested = parse_guid_array(args)
        if not requested:
            page = self._backpack_page(sess) or b""
            requested = [page[p:p + 16] for p in range(3, len(page), 16)]
        owners = self._rig_owners(sess)
        elements: list[bytes] = []
        for guid in requested:
            el = self._element_for_guid(sess, guid, owners=owners)
            if el is not None:
                elements.append(el)
        return (
            b"\x03\x02\x36\x31"
            + struct.pack("<H", len(elements))
            + b"".join(elements)
        )

    def _durable_push_payload(self, session: "PlayerSession | None", guid: bytes,
                              item_id: str | None,
                              payload: bytes | None) -> bytes | None:
        """装备类首推 4/22 改用 `_element_for_guid` 重建，与 4/5 同源。

        `items.build_push_payload` 直接用官服样例骨架，样例带着别人装备的
        耐久（+0x4c/+0x60）与标称强度。804 购买回执已经带正确元素，延迟
        1 秒的 4/22 若把样例值推回去，客户端就显示“新买的轮子 0.1~0.6%
        磨损”；而工作坊 21/2 读服务端状态（无记录 = 1.0），界面又提示
        “零件没有磨损”，只有重登走 4/5 才一致。这里只对会磨损/有强度的
        类别重建，其余（鱼饵、混合饵料、盒子内容物）保持原 payload，避免
        丢掉 parts/hooks 等显式参数。
        """
        if payload is None or not item_id or not isinstance(session, PlayerSession):
            return payload
        info = items.item_definition(item_id)
        if info is None or int(info[1]) not in DURABLE_PUSH_CLASSES:
            return payload
        fresh = self._element_for_guid(session, guid, touch=True)
        if fresh is None:
            return payload
        return items.PUSH_HEAD + struct.pack("<H", 1) + fresh + items.PUSH_TAIL

    def _schedule_item_push(self, guid: bytes, item_id: str | None = None,
                            delay: float = 1.0, count: int = 1,
                            container: int | None = None,
                            hooks: list[tuple[int, bytes, str]] | None = None,
                            parts: dict | None = None) -> None:
        """购买后推送 4/22（物品添加），客户端会把它加入背包。

        payload = ``03 02 "61" u16 count`` + 元素 + 1 个尾字节。元素按商品的
        真实类别（定义 +0x48）选网络类型，用官服同样的样例骨架生成，
        见 items.py / dtomodel.py。``count`` 是可堆叠物品的当前数量，
        同一 guid 重推时客户端只刷新卡片上的数字。``parts`` 是混合饵料的
        真实成分（基础料/添加剂/增香剂）。
        """
        if self._conn is None:
            return
        if not PUSH_PURCHASE_ITEMS:
            log.info("购买成功但跳过 4/22 推送（RF4_PUSH_ITEMS=0）item=%r", item_id)
            return
        # A just-bought food can be consumed before a delayed delivery fires.
        # Both retries must read its current servings, including disappearance.
        info = items.item_definition(item_id or "")
        current_session = getattr(self._conn, "session", None)
        if (info is not None and int(info[1]) in ({26, BAIT_CLASS} | items.CLOTHING_CLASSES)
                and isinstance(current_session, PlayerSession)):
            self._push_element_refresh(current_session, [guid])
            return
        # 同一 guid 的旧任务作废：买 N 份时只有最后一次的累计数量会发出。
        self._push_gen += 1
        gen = self._push_gen
        self._push_jobs[guid] = {
            "gen": gen,
            "item_id": item_id,
            "count": count,
            "container": container,
            "hooks": hooks,
            "parts": parts,
        }

        def fire():
            time.sleep(delay)
            job = self._push_jobs.get(guid)
            if not job or job["gen"] != gen:
                return
            payload = None
            if job["item_id"]:
                try:
                    payload = items.build_push_payload(
                        job["item_id"], guid, count=job["count"],
                        container=job["container"], hooks=job["hooks"],
                        feed=job["parts"])
                except Exception:
                    log.exception("构建 4/22 物品推送失败 item=%r", job["item_id"])
                    cur = self._push_jobs.get(guid)
                    if cur and cur["gen"] == gen:
                        self._push_jobs.pop(guid, None)
                    return
            if payload is None:
                # 类别没有映射、布局缺失或属于不推送类别时不发：发错结构会让
                # 客户端抛「count 不等于序列化数据大小」/InvalidCastException，
                # 或者让背包永久卡在「正在下载」。
                info = items.item_definition(job["item_id"] or "")
                if info is not None and info[1] in items.UNSAFE_CLASSES:
                    log.warning(
                        "购买成功但 item=%r（class=%s）属于收藏品/书籍类，"
                        "推送会让客户端背包卡死，跳过 4/22",
                        job["item_id"], info[1],
                    )
                else:
                    log.warning(
                        "购买成功但 item=%r（class=%s）没有可用的网络模板，"
                        "跳过 4/22 推送；该类别在 item_class_types.json 里缺失"
                        "或样例未覆盖",
                        job["item_id"], info[1] if info else "?",
                    )
                self._push_jobs.pop(guid, None)
                return
            # 装备类首推与 4/5 同源（见 `_durable_push_payload`）。
            payload = self._durable_push_payload(
                getattr(self._conn, "session", None), guid, job["item_id"], payload)
            if payload is None:
                self._push_jobs.pop(guid, None)
                return
            try:
                self._conn.push(4, 22, payload)
                info = items.item_definition(job["item_id"] or "")
                log.info(
                    "已推送 4/22 item=%r class=%s type=%s guid=%s 数量=%d 长度=%d",
                    job["item_id"], info[1] if info else "?",
                    items.class_type(info[1]) if info else "?",
                    guid.hex(), job["count"], len(payload),
                )
                # 背包界面重建期间收到 4/22 时客户端会整条丢弃（对象都不会创建，
                # 实测同一 guid 重推是幂等的：已有对象只刷新，不会重复入包）。
                # 因此隔 2 秒再补一次，跨过 UI 重建窗口。
                time.sleep(2.0)
                self._conn.push(4, 22, payload)
                log.info("已重推 4/22 兜底 item=%r guid=%s", job["item_id"], guid.hex())
            except Exception:
                log.exception("推送 4/22 失败")
            finally:
                cur = self._push_jobs.get(guid)
                if cur and cur["gen"] == gen:
                    self._push_jobs.pop(guid, None)

        try:
            threading.Thread(target=fire, daemon=True).start()
        except Exception:
            cur = self._push_jobs.get(guid)
            if cur and cur["gen"] == gen:
                self._push_jobs.pop(guid, None)
            raise

    @baitinventory.serialized()
    def _grant_items(self, sess: PlayerSession, item_id: str, qty: int,
                     price: int = 0, amount: int | None = None,
                     stackable: bool | None = None,
                     deferred_pushes: list[tuple[str, bytes, int]] | None = None
                     ) -> tuple[bytes, int]:
        """把 qty 件物品入库并推送，返回 (首个 guid, 数量)。

        可堆叠物品合并成一条记录（同 guid 刷新数量）；拟饵、饵鱼（`*_lf`）、
        鱼线这类独立实例每个 guid 一件——合成 count=N 客户端只显示 1 个。
        """
        info = items.item_definition(item_id)
        if info is not None and int(info[1]) == BAIT_CLASS:
            self._prepare_baits(sess, notify=deferred_pushes is None)
        if stackable is None:
            stackable = items.stackable(item_id)
        # 鱼线/前导线的数量字段是长度，一次只能入一条，条数永远是 1。
        if items.length_based(item_id):
            qty = 1
            stackable = False
            # 套装发放不经过商店 purchase_semantics，必须在入库时写入
            # 真实出厂长度。显式 amount=1 则表示剩余 1 米，不能补满。
            if amount is None:
                _, amount = purchase_semantics(item_id)
        qty = max(1, int(qty))
        if stackable:
            guid, total = inventory.add_purchase(
                sess.userid, item_id, price, stackable=True, qty=qty,
                amount=amount)
            if deferred_pushes is not None:
                deferred_pushes.append((item_id, guid, total))
            else:
                self._schedule_item_push(guid, item_id, count=total)
            return guid, total
        made: list[tuple[str, bytes, int]] = []
        for _ in range(qty):
            g, n = inventory.add_purchase(
                sess.userid, item_id, price, stackable=False, amount=amount)
            made.append((item_id, g, n))
        if deferred_pushes is not None:
            deferred_pushes.extend(made)
        else:
            self._push_many(made)
        return made[0][1], sum(n for _sid, _g, n in made)

    def _push_many(self, entries: list[tuple[str, bytes, int]],
                   delay: float = 1.0,
                   parts: dict | None = None) -> None:
        """一次推多件不同 guid 的 4/22（制作拟饵这类不可堆叠产物）。

        拟饵/PVA 水溶网在客户端是独立实例（DTO 没有数量字段），一次做 N 个
        必须给 N 个不同 guid；合成一条 count=N 的记录客户端只当 1 个。
        逐个 push 与商店购买 N 件的行为一致；最后隔 2 秒整体兜底重推一次，
        跨过背包界面重建窗口。``parts`` 是混合饵料/网袋的真实成分。
        """
        if self._conn is None or not entries:
            return
        if not PUSH_PURCHASE_ITEMS:
            log.info("跳过 4/22 批量推送（RF4_PUSH_ITEMS=0）共 %d 件", len(entries))
            return
        current_session = getattr(self._conn, "session", None)
        if isinstance(current_session, PlayerSession):
            bait_guids = [guid for sid, guid, _count in entries
                          if (items.item_definition(sid) or (0, 0))[1]
                          in ({BAIT_CLASS} | items.CLOTHING_CLASSES)]
            if bait_guids:
                self._push_element_refresh(current_session, bait_guids)
                entries = [row for row in entries if row[1] not in bait_guids]
                if not entries:
                    return

        def fire():
            time.sleep(delay)
            payloads: list[bytes] = []
            for sid, guid, count in entries:
                payload = items.build_push_payload(sid, guid, count=count,
                                                   feed=parts)
                if payload is None:
                    log.warning("4/22 批量推送缺少模板 item=%r guid=%s", sid, guid.hex())
                    continue
                # 装备/线/钩/前导的首推与 4/5 同源（见 `_durable_push_payload`）。
                payload = self._durable_push_payload(current_session, guid, sid,
                                                     payload)
                if payload is None:
                    continue
                payloads.append(payload)
                try:
                    self._conn.push(4, 22, payload)
                except Exception:
                    log.exception("批量推送 4/22 失败 item=%r", sid)
            if not payloads:
                return
            log.info("已批量推送 4/22 共 %d 件（item=%r）", len(payloads),
                     entries[0][0])
            time.sleep(2.0)
            for payload in payloads:
                try:
                    self._conn.push(4, 22, payload)
                except Exception:
                    log.exception("批量重推 4/22 失败")

        threading.Thread(target=fire, daemon=True).start()

    @baitinventory.serialized()
    def _use_item(self, sess: PlayerSession, args: bytes) -> bytes:
        """4/8 使用/打开物品（参数：容器 id + 物品 guid）。

        食品先走原子消耗与体力同步；其它物品返回 800 更新回执：
        盒子的内容物写在客户端物品定义 +0x10（内容物 systemId），数量是
        盒子 systemId 的后缀（`box_food_rice_50` -> food_rice × 50），
        见 data/item_boxes.json。这里把内容物入库并按 4/22 推送，再把盒子
        数量减一（同 guid 重推只刷新卡片数量）。数量归零时推一条 count=0。
        """
        food_reply = self._consume_food(sess, args)
        if food_reply is not None:
            return food_reply
        guid = first_arg_guid(args)
        if guid is None:
            return USE_ITEM_OK
        row = inventory.find_by_guid(sess.userid, guid)
        if row is None:
            log.info("4/8 物品不在服务端记录里 guid=%s（无效果）", guid.hex())
            return USE_ITEM_OK
        item_id = row["item_id"]
        if item_id.startswith(TICKET_ITEM_PREFIXES) and not tour_state.is_rental(sess.userid, guid):
            # 船票和摩托车票都必须属于当前地图的票族：不同地图、不同载具
            # 不能串用（挪威海船票不能拿去琥珀湖骑摩托）。
            if guid not in {bytes(r["guid"]) for r in self._boat_ticket_rows(sess)}:
                raise RpcError("这张票不适用于当前地图或已经到期。")
            ticket = boattickets.state(sess.userid, guid, activate=True)
            if ticket is None or ticket["expired"]:
                raise RpcError("这张票的租期已经结束，请购买新票。")
            element = self._element_for_guid(sess, guid, touch=True)
            # 背包物品对象只能靠 4/22 刷新（800 回执里的元素不会替换已有
            # 对象），不重推的话玩家使用后仍看到「未使用的票」。
            self._push_element_refresh(sess, [guid])
            return use_item_ok(removed=[element] if element else None)
        tour = fishing_tours.ticket_offer(item_id) if item_id.startswith("tour_") else None
        if tour is not None:
            place, rec = tour
            result = tour_state.redeem(sess.userid, guid, place, rec["duration_game_minutes"],
                                       rec["ticket_id"], asset_specs=rec.get("rental_items", []))
            if not result["allowed"]:
                raise RpcError("钓鱼之旅兑换券无效或已经使用。")
            self._push_profile(sess)
            return use_item_ok(remove_guids=[guid] if result.get("ticket_consumed") else None)
        # 杆架（类别 79）：客户端的 4/8 是「刷新物品属性」，不是开盒子。
        # 官服 2026-11-02 抓包实测：点开杆架详情页/改信号器配置时客户端发
        # `03 03 "525" 02 00 0d 00000000 0c <guid> 00`，服务端回网络类型
        # 800，`pbhkmflbgfb` 数组里是**完整杆架元素**（带 cfpajgilkng 的
        # 3 个信号器）。只回空 800 的话客户端拿不到槽位数据，详情页的
        # 「鱼咬钩信号器」面板整片空白。
        info = items.item_definition(item_id)
        if info is not None and int(info[1]) == items.ROD_POD_CLASS:
            element = self._element_for_guid(sess, bytes(guid), touch=False)
            log.info("4/8 杆架属性刷新 %r guid=%s（回 %s 字节元素）",
                     item_id, guid.hex()[:8], len(element) if element else 0)
            if element:
                return use_item_ok(removed=[element])
            return USE_ITEM_OK
        box = items.box_info(item_id)
        if box is None:
            kit = items.kit_contents(item_id)
            if not kit:
                log.info("4/8 使用物品 %r（没有拆包内容物，忽略）", item_id)
                return USE_ITEM_OK
            # 套装（杆子/浮子/飞德/拟饵/鱼饵套装）：内容物清单来自客户端
            # 商店详情页导出的 data/item_kits.json，逐件入库并推送。
            contents = []
            for part in kit:
                sid = str(part.get("sys") or "")
                if not sid or not items.supports(sid):
                    log.warning("套装 %r 的内容物 %r 没有可用模板，保留套装", item_id, sid)
                    return USE_ITEM_OK
                cnt = max(1, int(part.get("count") or 1))
                contents.append((sid, cnt, part.get("amount")))
            deliveries: list[tuple[str, bytes, int]] = []
            with dbutil.write_transaction(inventory.conn()):
                left = inventory.try_consume(sess.userid, guid, 1)
                if left is None:
                    return USE_ITEM_OK
                for sid, cnt, amount in contents:
                    # Native kit count is independent items, each with its own
                    # serving capacity; merging 12 bottles loses their capacity.
                    options = {} if amount is None else {"stackable": False, "amount": max(1, int(amount))}
                    self._grant_items(sess, sid, cnt, deferred_pushes=deliveries, **options)
                # The native 4/8 callback must receive the contents itself.
                # Encode before commit so an invalid element cannot eat the kit.
                added = []
                for sid, content_guid, total in deliveries:
                    element = items.build_element(sid, content_guid, count=total, keep_nested=True)
                    element = items.apply_strength(element)
                    if element is None:
                        raise ValueError("cannot encode kit content: " + sid)
                    added.append(element)
                box_el = items.build_element(item_id, guid, count=left, keep_nested=True) if left else None
                reply = use_item_ok(added=added, removed=[box_el] if box_el else [],
                                    remove_guid=guid if not left else None)
            try:
                self._push_many(deliveries)
            except Exception:
                # Supplementary notification cannot invalidate a committed reply.
                log.exception("Kit delivery committed; supplementary push failed item=%s", item_id)
            log.info("4/8 kit %r opened: %d elements, remaining %s", item_id, len(added), left)
            return reply
        content, boxes_n = box
        # 盒装商品的 qty 是**盒数**，每盒还有一包的数量（红虫 30 只/包）：
        # box_bloodworm_50 = 50 盒 × 30 只 = 1500 只，与商店标签一致。
        # 套装分组（Nature 蚯蚓盒等）的 qty 本身就是总数量，不再乘包数。
        qty = max(1, int(boxes_n))
        if not items.is_kit_box(item_id) and not items.length_based(content):
            qty *= items.pack_qty(content)
        stackable, amount = purchase_semantics(content)
        if not items.supports(content):
            log.warning("4/8 盒子内容物没有可用模板 %r -> %r", item_id, content)
            return USE_ITEM_OK
        deliveries: list[tuple[str, bytes, int]] = []
        with dbutil.write_transaction(inventory.conn()):
            left = inventory.try_consume(sess.userid, guid, 1)
            if left is None:
                return USE_ITEM_OK
            cguid, total = self._grant_items(
                sess, content, qty, amount=amount, stackable=stackable,
                deferred_pushes=deliveries)
        self._push_many(deliveries)
        log.info(
            "4/8 打开 %r -> %r x%d（内容物 guid=%s 现有 %d；盒子剩余 %s）",
            item_id, content, qty, cguid.hex(), total, left,
        )
        # 盒子用完时把容器枚举写成 0xFF（“不在任何容器”）再推一次：
        # 类别 55 的 DTO 没有数量字段，推 count=0 不会让卡片消失，
        # 容器无效时客户端会把它从背包容器里摘掉。
        self._schedule_item_push(guid, item_id, count=left or 0,
                                 container=-1 if not left else None)
        # 盒子用完（left=0）：把盒子对象放进 800 的“移除物品”数组，客户端
        # 会立刻从背包里去掉它；只靠 4/22 推 count=0 不够——类别 55 的 DTO
        # 没有数量字段，卡片不会自己消失，要等重新登录重建容器。
        box_el = items.build_element(item_id, guid, count=left or 0, keep_nested=True)
        return use_item_ok(
            removed=[box_el] if box_el else [],
            remove_guid=guid if not left else None,
        )

    # 篝火点火要消耗的材料，与客户端 CampFire.FIREWOOD_SYSTEMID /
    # MATCHES_SYSTEMID 一致。
    CAMPFIRE_FIREWOOD = "woodstack"
    CAMPFIRE_MATCHES = "matches"

    def _ignite_campfire(self, sess: PlayerSession) -> bytes:
        """3/11 篝火点火：消耗 1 根木柴 + 1 个火柴，回网络类型 802。

        客户端 `CampFire.bkmolilhaop` 在点火前只检查背包里“有没有”
        木柴/火柴（`FUN_18186de80` 返回空就弹缺少提示），**本地不扣减**；
        扣减和背包刷新都靠服务端。802 里的 `iingicaldbk` 客户端并不用于
        重建背包（它只在 `CampFire.dmfoccefibi` 里读截止时间），所以扣完
        要额外用 4/22 推剩余数量，否则玩家看到的是“点了火材料没少”。

        同一账号 10 秒内的重复 3/11（RTCP 重传）回同一个截止时间、不再扣；
        超过窗口（重登后重新点火）照常扣。
        """
        now = time.time()
        last = self._campfire_lit.get(sess.userid)
        if last is not None and now - last[0] < CAMPFIRE_DEDUP_SECONDS:
            return campfire_ok(last[1])
        rows: dict[str, bytes] = {}
        for row in inventory.list_items(sess.userid):
            sid = row["item_id"]
            if sid in (self.CAMPFIRE_FIREWOOD, self.CAMPFIRE_MATCHES):
                rows.setdefault(sid, bytes(row["guid"]))
        if len(rows) < 2:
            log.info("3/11 篝火材料不足：木柴=%s 火柴=%s",
                     rows.get(self.CAMPFIRE_FIREWOOD, b"").hex() or "无",
                     rows.get(self.CAMPFIRE_MATCHES, b"").hex() or "无")
            return campfire_ok(0)
        added: list[bytes] = []
        removed: list[bytes] = []
        for sid in (self.CAMPFIRE_FIREWOOD, self.CAMPFIRE_MATCHES):
            guid = rows[sid]
            left = inventory.consume(sess.userid, guid, 1)
            if left is None:
                continue
            if left <= 0:
                removed.append(guid)
            else:
                element = items.build_element(sid, guid, count=left)
                if element is not None:
                    added.append(element)
            # 802 的数组客户端不刷新背包，再用 4/22 推一次剩余数量。
            self._schedule_item_push(guid, sid, count=max(0, left))
            log.info("3/11 篝火消耗 %r x1 guid=%s 剩余=%s", sid, guid.hex(),
                     "0（删除）" if not left else left)
        deadline = campfire_deadline()
        self._campfire_lit[sess.userid] = (now, deadline)
        log.info("3/11 点火 deadline=%d（约 %d 分钟）", deadline,
                 CAMPFIRE_BURN_MINUTES)
        return campfire_ok(deadline, added=added, remove_guids=removed)

    def _learn_skill(self, sess: PlayerSession, args: bytes) -> bytes:
        """5/2 技能加点（参数：大类 id、子技能 id）。

        客户端 `bbpmdcodcee.gdbbicnhbop(category, skill, callback, error)`
        发这条，回调类型是整棵技能树（311）。服务器只记点数；解锁判定和
        数值显示都在 5/1/5/2 的响应里完成。不回包会让客户端一直等
        RTCP 序列，约 35 秒后报“未连接到游戏服务器”。
        """
        params = parse_typed_args(args)
        numbers = [p for p in params if isinstance(p, int)]
        if len(numbers) >= 2:
            self._add_skill_point(sess, numbers[0], numbers[1])
        else:
            log.info("5/2 无法解析 args=%s，只回技能树", args[:32].hex())
        src = self.tpl.get("5/1")
        out = (skills.build_world_state(src, items.layouts(), sess.userid,
                                        reset_cost=SKILL_RESET_GOLD * 100)
               if src else None)
        return out or b"\x00"

    def _add_skill_point(self, sess: PlayerSession,
                         category: int, skill: int) -> None:
        """给某个子技能加一点，前置条件与客户端 UI 一致。

        * 子技能必须存在于该大类的 5/1 模板里；
        * 大类进度必须达到该子技能的解锁阈值（`dlmaaeecbci` 原始值）；
        * 闲余点数（`ifieemgdomp`）必须 > 0，客户端不会自己扣减；
        * 浮子钓鱼的子技能按本地化描述的等级条数封顶（501/503/507 七级、
          514 五级、其余三级；纯解锁项 0 级不能加点）。
        """
        table = skills.thresholds(self.tpl.get("5/1"), items.layouts(),
                                  category)
        need = table.get(skill)
        if need is None:
            log.info("5/2 未知子技能 大类=%s 技能=%s（忽略加点）",
                     category, skill)
            return
        progress = skill_state.get_progress(sess.userid, category)
        if progress < need:
            log.info("5/2 未解锁 大类=%s 技能=%s 需要进度 %.0f%%（当前 %.0f%%）",
                     category, skill, need, progress)
            return
        cap = skill_state.max_level(category, skill)
        if cap is not None and cap <= 0:
            log.info("5/2 子技能 %s 是纯解锁项（描述里没有等级条），忽略加点",
                     skill)
            return
        current = skill_state.get_points(sess.userid, category).get(skill, 0)
        if cap is not None and current >= cap:
            log.info("5/2 子技能 %s 已满级（%d/%d 级），忽略加点",
                     skill, current, cap)
            return
        points = skillpoints.spend(sess.userid, category, skill)
        if points is None:
            log.info("5/2 闲余点数不足或技能已满，忽略大类=%s 技能=%s", category, skill)
            return
        log.info("5/2 加点 大类=%s 技能=%s -> %d 点（上限 %s，进度 %.0f%%，闲余 %d）",
                 category, skill, points,
                 "无限制" if cap is None else str(cap), progress,
                 skillpoints.available(sess.userid))

    def _reset_skill(self, sess: PlayerSession, cmd: str, args: bytes) -> bytes:
        """5/3 / 5/4 返还技能点，返回新的技能树（311）。

        5/3（大类 id）返还该大类，客户端卡片右下角“返点”按钮，**扣金币**
        （界面显示 5 金币/次）；5/4 无参数，是顶部“返还”按钮，免费返还
        所有大类的加点。金币不足时 5/3 直接回当前树、不返还。
        """
        numbers = [p for p in parse_typed_args(args) if isinstance(p, int)]
        category = numbers[0] if numbers and cmd == "5/3" else None
        if cmd == "5/3":
            cost = SKILL_RESET_GOLD * 100
            if category is None or not accounts.try_debit(sess.userid, cost, "gold"):
                log.info("5/3 参数无效或金币不足，拒绝返点（大类 %s）", category)
                src = self.tpl.get("5/1")
                out = (skills.build_world_state(src, items.layouts(), sess.userid,
                                                reset_cost=SKILL_RESET_GOLD * 100)
                       if src else None)
                return out or b"\x00"
            log.info("5/3 返点扣 %d 金币（%d 单位），余额 %d",
                     SKILL_RESET_GOLD, cost, accounts.get_gold(sess.userid))
            # HUD 的金币数字只认 2/3 推送，不推的话返点后钱包不动。
            self._push_wallet(sess)
        returned = skill_state.reset_points(sess.userid, category)
        log.info("%s 返还技能点 大类=%s -> %d 点", cmd, category, returned)
        src = self.tpl.get("5/1")
        out = (skills.build_world_state(src, items.layouts(), sess.userid,
                                        reset_cost=SKILL_RESET_GOLD * 100)
               if src else None)
        return out or b"\x00"

    def _skill_sync_mode(self) -> str:
        """14/4 技能数组注入模式（热读 `data/skill_sync_mode.txt`）。

        取值：
          ``empty``  注入空技能数组 `03 03 "121" 00 00`（只验证位置/名字）
          ``full``   注入完整的 11 个大类（真实进度）
          其它/缺失  不注入（默认，最安全）

        用文件而不是环境变量，是为了切换时不用重启服务端（上鱼会卡住，
        只能靠一次一条鱼来试）。
        """
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data", "skill_sync_mode.txt")
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().strip().lower()
        except OSError:
            return ""

    def _inject_skill_sync(self, payload: bytes | None,
                           sess: PlayerSession) -> bytes | None:
        """把技能大类数组填进 14/4（801）响应，让技能页上鱼后即时刷新。

        官方 14/4 的 DTO 是 801（`deocnichdpi`），字段顺序（客户端写序列化器
        `caagocpofin` 反编译 + `reverse/schema.json` 确认）：

            podhopicbnc(813[]), fipljlpnfmc, nomhkpfieej, gjadbgfnnef,
            jofdadhnlgd, pgnhniiedkf, fmnfmoeopif(312[]), bjipldipkph,
            iingicaldbk, pbhkmflbgfb, iaimladeglm

        第 7 个 `fmnfmoeopif` 就是和 5/1 同名的技能大类数组，官服小号抓包
        里是 null——客户端结算时拿不到新技能，所以技能页只在重登/进图
        后才有新进度（挖饵能实时看到是因为 803 下发了 `pihmbmniond`）。

        **注意**：`data/skill_sync_mode.txt` 控制是否真的注入（每次请求热读，
        不用重启）。2026-11-02 01:34 的 full 注入把技能数组放早了一格，
        客户端读成 bjipldipkph 并抛 InvalidCastException 断线（证据见下方
        注释）；现已把注入口左移到紧邻 "61" 的那个 null（= fmnfmoeopif）。
        """
        if not payload or len(payload) < 16:
            return payload
        try:
            if int.from_bytes(payload[1:5], "little") != 801:
                return payload
            # 注入点靠 iingicaldbk（物品数组 `03 02 "61"`）反推：它前面的
            # 字段会被 _sanitize_rig_arrays 改写、偏移会变，不能用固定偏移。
            marker = b"" + b"61"
            pos = payload.find(marker)
            if pos < 3:
                return payload
            # 调试：把注入前的 801 payload 落盘，便于离线核对字段边界
            # （data/logs/801_in.bin，每次上鱼覆盖）。
            try:
                _dbg = os.environ.get("RF4_LOG_DIR") or os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data", "logs")
                os.makedirs(_dbg, exist_ok=True)
                with open(os.path.join(_dbg, "801_in.bin"), "wb") as _fh:
                    _fh.write(payload)
            except OSError:
                log.exception("dump 801 payload 失败")
            mode = self._skill_sync_mode()
            if mode not in ("empty", "full"):
                return payload
            # 801 里有两个物品数组（iingicaldbk / pbhkmflbgfb），数组头都是
            # `03 02 "61"`，它们前面依次是 fmnfmoeopif(技能大类)、
            # bjipldipkph、iingicaldbk：
            #   找到两个 "61" → iingicaldbk 非空，fmnfmoeopif 在第一个前 2 字节
            #   只找到一个 "61" → iingicaldbk 为 null，那个是 pbhkmflbgfb，
            #                     要再往前推一格（共 3 字节）
            # 2026-11-02 02:12 客户端实证（Player.log）：按 "61"-2 注入后
            # 客户端在 bjipldipkph 位置读到技能数组，报
            #   Unable to cast object of type 'ficpllhkhbp' to type
            #   'pjhgpkgpjih' at caagocpofin.plphdfehkjl
            # 随后 14/4 超时（HermesError code:110）→「未连接到游戏服务器」。
            # 说明那条 payload 里只有一个 "61"（pbhkmflbgfb），
            # 之前 hook 记录的 fmnfmoeopif=310/bjipldipkph=311/iingicaldbk=312
            # 是 iingicaldbk 非空的那种 payload，不能无条件套用。
            positions: list[int] = []
            _i = 0
            while True:
                _j = payload.find(marker, _i)
                if _j < 0:
                    break
                positions.append(_j)
                _i = _j + 1
            if not positions:
                return payload
            pos = positions[0]
            at = pos - 2 if len(positions) >= 2 else pos - 3
            need = 2 if len(positions) >= 2 else 3
            if at < 5 or at + need > len(payload):
                return payload
            if any(b != 0x00 for b in payload[at:at + need]):
                log.warning("14/4 技能数组定位异常（61 共 %d 个，at=%d 前缀 %s），"
                            "跳过注入", len(positions), at,
                            payload[max(0, at - 2):at + need + 2].hex())
                return payload
            if mode == "empty":
                array = b"\x03\x03" + b"121" + b"\x00\x00"
            else:
                array = skills.build_categories_array(
                    self.tpl.get("5/1"), items.layouts(), sess.userid)
            if not array:
                return payload
            out = payload[:at] + array + payload[at + 1:]
            log.info("14/4 技能数组注入 mode=%s（%d 字节，替换偏移 %d 的 null）",
                     mode, len(array), at)
            return out
        except Exception:  # noqa: BLE001
            log.exception("14/4 填技能大类失败，保持原响应")
            return payload

    def _push_skill_tree(self, sess: PlayerSession,
                         delay: float = 0.6) -> None:
        """把整棵技能树（5/1 → 311）主动推给客户端（**仅调试用**）。

        背景：客户端打开技能页时**不会**重新请求 5/1（日志实证：5/1 只在
        进图/重登那一揽子请求里出现），所以上鱼加了 0.1% 之后要看到新值
        得重新进图。挖饵能实时看到进度，是因为 9/3 的 803 响应里带
        `pihmbmniond`（技能大类对象）；14/4 的 DTO（800 `pcnefbgdhl`）
        只有物品数组、没有技能字段，塞不进去。

        **2026-11-02 实测：不能这么做。** 主动 push 5/1 后客户端 11ms 内
        就断开并重连（日志：“新连接接管 token / 连接结束”）——客户端没有
        5/1 这个服务端请求的处理器，收到未知 CALL_REQUEST 会直接断线。
        所以上鱼流程里**不要**调用这个方法；只保留给 `?push_skills=`
        排查用（会断线，慎用）。

        延迟一点发出，便于从日志分辨是哪条推送触发的断线。
        """
        src = self.tpl.get("5/1")
        if src is None:
            return
        try:
            out = skills.build_world_state(
                src, items.layouts(), sess.userid,
                reset_cost=SKILL_RESET_GOLD * 100)
        except Exception:  # noqa: BLE001
            log.exception("构造 5/1 技能树失败，跳过推送")
            return
        if not out:
            return

        def fire() -> None:
            if delay > 0:
                time.sleep(delay)
            conn = self._conn
            if conn is None:
                return
            try:
                log.warning("推送 5/1 技能树（客户端可能因此断线重连）")
                conn.push(5, 1, out)
                log.info("已推送 5/1 技能树 %dB（账号 %s）", len(out), sess.userid)
            except Exception:  # noqa: BLE001
                log.exception("推送 5/1 技能树失败")

        threading.Thread(target=fire, daemon=True).start()

    def _dig_tool(self, sess: PlayerSession, tool_id: str) -> list[tuple[str, bytes, int, int]]:
        """按工具挖一次饵：入库并返回 (systemId, guid, 本次数量, 累计数量)。"""
        drops = skill_state.dig(sess.userid, tool_id,
                                multiplier=self._skill_multiplier(sess))
        out: list[tuple[str, bytes, int, int]] = []
        for sys_id, qty in drops:
            cguid, total = inventory.add_purchase(
                sess.userid, sys_id, 0, stackable=True, qty=qty)
            self._schedule_item_push(cguid, sys_id, count=total)
            out.append((sys_id, cguid, qty, total))
            log.info("挖饵 %s -> %r x%d guid=%s 现有 %d",
                     tool_id, sys_id, qty, cguid.hex(), total)
        log.info("挖饵 %s 完成：进度 %.0f%%，产出 %d 种",
                 tool_id, skill_state.get_progress(sess.userid), len(drops))
        return out

    def _result_response(self, sess: PlayerSession,
                         drops: list[tuple[str, bytes, int, int]],
                         category: bytes | None, success: bool = True,
                         feed: dict | None = None, *,
                         materials: list[bytes] | None = None,
                         spent_guids: list[bytes] | None = None) -> bytes:
        """构造 803（`emifcdomieb`）回执：9/3 挖饵与 9/1 制作共用。

        字段（dto_layouts 顺序）：
            bekkhgffmke bool            成功标记（false 时客户端弹失败提示）
            nbkhfhenbag onobdmohahp[]   结算面板列表：数量用**本次获得**
            fjjpipgimlc pblgcopjhff
            pihmbmniond ficpllhkhbp     对应技能大类的最新进度/点数
            dpccpdkjhjm pmdcpeegbbd
            ngmddbomkfc ljmjfhcebbe
            iingicaldbk onobdmohahp[]   同一批物品：数量用累计值（客户端入库）
            pbhkmflbgfb onobdmohahp[]
            iaimladeglm Guid[]

        ``feed`` 是配置诱饵产物的真实成分（基础料/添加剂/增香剂），
        元素里的三个成分数组按它填写。
        """
        panel: list[bytes] = []
        update: list[bytes] = []
        for sys_id, cguid, qty, total in drops:
            if qty > 0:
                el = items.build_element(sys_id, cguid, count=qty,
                                         keep_nested=False, container=0,
                                         feed=feed)
                if el:
                    panel.append(el)
            el2 = items.build_element(sys_id, cguid, count=total,
                                      keep_nested=False, container=0,
                                      feed=feed)
            if el2:
                update.append(el2)
        body = bytearray(b"\x01" if success else b"\x00")
        body += _item_array(panel) if panel else b"\x00"  # nbkhfhenbag
        body += b"\x00"                                 # fjjpipgimlc
        body += category or b"\x00"                     # pihmbmniond
        body += b"\x00"                                 # dpccpdkjhjm
        body += b"\x00"                                 # ngmddbomkfc
        body += _item_array(update) if update else b"\x00"  # iingicaldbk
        body += _item_array(materials) if materials else b"\x00"  # pbhkmflbgfb
        body += px.enc_guid_array(spent_guids) if spent_guids else b"\x00"  # iaimladeglm
        return b"\x01" + struct.pack("<I", 803) + bytes(body)

    def _bait_response(self, sess: PlayerSession,
                       drops: list[tuple[str, bytes, int, int]]) -> bytes:
        """9/3 的响应（网络类型 803 `emifcdomieb`，带捕鱼饵大类进度）。"""
        category = skills.build_bait_category(
            self.tpl.get("5/1"), items.layouts(), sess.userid)
        return self._result_response(sess, drops, category)

    def _craft_fail(self, sess: PlayerSession) -> bytes:
        """制作失败回执：仍带烹调大类，成功标记为 false。"""
        category = skills.build_cook_category(
            self.tpl.get("5/1"), items.layouts(), sess.userid)
        return self._result_response(sess, [], category, success=False)

    def _material_strength(self, sess: PlayerSession, guid: bytes) -> float | None:
        """一件材料物品当前下发出去的强度（nlmnpekipjc，kg）。

        线（类别 11/15）用 line_defs.json 的出厂强度，转环/别针（类别 14）
        用 item_strength.json 的标称值——两者都正是客户端详情页显示的值。
        """
        row = inventory.find_by_guid(sess.userid, guid)
        if row is None:
            return None
        try:
            el = items.build_element(row["item_id"], bytes(guid),
                                     count=int(row["count"] or 1))
            if el is not None:
                el = items.apply_strength(el)
            return wear.element_strength(el)
        except Exception:  # noqa: BLE001
            log.exception("读取材料强度失败 item=%r guid=%s",
                          row["item_id"], bytes(guid).hex())
            return None

    def _leader_strength(self, sess: PlayerSession,
                         materials: list[dict]) -> float | None:
        """手工前导线（类别 13）的成品强度：材料里最弱的一件。

        普通引线的配方是「线 + 转环/别针辅料」，强度取两者的较小值；
        减震引线（craft_leader_shock_*）只有线，自然等于线的强度。
        取不到强度的材料跳过；全部取不到返回 None（沿用标称/样例值）。
        """
        values: list[float] = []
        for mat in materials or []:
            if not mat.get("guid"):
                continue
            kg = self._material_strength(sess, mat["guid"])
            if kg is not None and kg > 0:
                values.append(float(kg))
        return min(values) if values else None

    def _leader_materials(self, sess: PlayerSession,
                          materials: list[dict]) -> list[dict]:
        """记录引线实际用到的材料（systemId + 剩余长度/数量）。

        客户端详情页的内嵌线/转环子对象要按这些型号重建，否则显示的是
        官服样例里别人那根 121LB 氟碳线（强度 55kg）。
        """
        out: list[dict] = []
        seen: set[str] = set()
        for mat in materials or []:
            if not mat.get("guid"):
                continue
            row = inventory.find_by_guid(sess.userid, mat["guid"])
            if row is None or row["item_id"] in seen:
                continue
            seen.add(row["item_id"])
            out.append({"item": row["item_id"],
                        "count": int(row["count"] or 1)})
        return out

    def _craft_quote(self, sess: PlayerSession, args: bytes) -> bytes:
        # Native 9/4 sends the same DTO8 as 9/1 and expects price DTO501.
        # Callback 0x6104e0 reads gold at +0x20, silver at +0x28, count +0x18.
        req = craft.parse_request(args)
        rec = craft.recipe(req["recipe"]) if req else None
        if rec is None or rec.get("s58") not in specimens.PRICES:
            raise RpcError("此制作配方没有可用报价。")
        fish, coupon = self._specimen_inputs(req)
        if fish is None:
            raise RpcError("请选择有效的鱼护材料。")
        quote = specimens.quote(sess.userid, rec, fish["guid"], fish["item"], coupon)
        if quote is None:
            raise RpcError("标本材料或优惠券无效，请重新选择。")
        currency, price = quote
        fields = {"nhjofmmmngl": req["recipe"], "aihahcigili": 1,
                  "hklkfdfoloi": price if currency == "gold" else 0,
                  "obcephkkfhi": price if currency == "money" else 0}
        return b"\x01" + struct.pack("<I", 501) + dtomodel.encode_body(items.layouts(), 501, fields)

    @staticmethod
    def _specimen_inputs(req):
        fish = [m for m in req["materials"] if m["slot"] == "bait_fishForCut"]
        coupons = [m for m in req["materials"] if m["slot"] == "mat_coupon_chuchelo"]
        if (req["tools"] or len(fish) != 1 or len(coupons) > 1
                or len(req["materials"]) != len(fish) + len(coupons)
                or (coupons and coupons[0]["item"] != "coupon_chuchelo")):
            return None, None
        return fish[0], coupons[0]["guid"] if coupons else None

    def _craft_specimen(self, sess: PlayerSession, req: dict, rec: dict) -> bytes:
        # Fish comes from container 5, never from an arbitrary inventory item.
        fish = [m for m in req["materials"] if m["slot"] == "bait_fishForCut"]
        coupons = [m for m in req["materials"] if m["slot"] == "mat_coupon_chuchelo"]
        if (req["tools"] or len(fish) != 1 or len(coupons) > 1
                or len(req["materials"]) != len(fish) + len(coupons)
                or (coupons and coupons[0]["item"] != "coupon_chuchelo")):
            return self._craft_fail(sess)
        coupon = coupons[0]["guid"] if coupons else None

        def encode(guid, parts, remaining):
            # A missing source DTO must fail before any debit or fish removal.
            if items.build_element(rec["product"], guid, feed=parts) is None:
                raise ValueError("cannot build specimen")
            # The verified coupon is not equipment. Avoid initializing another
            # SQLite writer via rig/wear lookups while the craft owns the lock.
            materials = []
            for g, left in remaining.items():
                if left <= 0:
                    continue
                element = items.build_element("coupon_chuchelo", g, count=left)
                if element is None:
                    raise ValueError("cannot build remaining taxidermy coupon")
                materials.append(items.touch_element_deep(element) or element)
            return self._result_response(
                sess, [(rec["product"], guid, 1, 1)], None, feed=parts,
                materials=materials,
                spent_guids=[fish[0]["guid"]] + [g for g, left in remaining.items() if left <= 0])

        made = specimens.craft(sess.userid, rec, fish[0]["guid"], fish[0]["item"],
                               coupon, req.get("custom_name"), encode)
        if made is None:
            return self._craft_fail(sess)
        self._push_removed_guids([fish[0]["guid"]])
        self._push_wallet(sess)
        return made[3]

    def _cook(self, sess: PlayerSession, args: bytes) -> bytes:
        """9/1 制作（篝火/炉子/锅/蒸馏器 + 工作台做拟饵都走这条）。

        客户端 `ojdbfepnbea.faadmcgjcagl` 把配方槽填好后发这条，成功/失败
        回调类型都是 803。服务端负责：扣材料、按配方所属技能大类的进度算
        产出、再给该大类 +5% 进度。配方表来自客户端内存导出
        （data/craft_defs.json）：
        * skill 6 = 烹调术，基础 10 份、溢出每 1% +10；
        * skill 8 = 制作拟饵，基础 1 个、溢出每 1% +1（上限 10000%）。
        """
        req = craft.parse_request(args)
        if req is None:
            log.warning("9/1 参数无法解析 args=%s", args[:64].hex())
            return self._craft_fail(sess)
        if any(mat.get("guid") and tour_state.is_rental(sess.userid, mat["guid"])
               for mat in req["materials"] + req["tools"]):
            raise RpcError("旅行租借装备不能用作制作材料或工具。")
        recipe_id = req["recipe"]
        rec = craft.recipe(recipe_id)
        if rec is None:
            log.warning("9/1 未知配方 %r（craft_defs.json 未导出？）", recipe_id)
            return self._craft_fail(sess)
        product = rec.get("product")
        if not product:
            log.warning("9/1 配方 %r 没有产出物品定义", recipe_id)
            return self._craft_fail(sess)
        if rec.get("s58") in specimens.PRICES:
            return self._craft_specimen(sess, req, rec)
        if rec.get("materials") and not req["materials"]:
            return self._craft_fail(sess)
        if rec.get("tools") and not req["tools"]:
            return self._craft_fail(sess)

        # 材料校验：槽位 id 必须对得上、物品在允许列表里、数量足够。
        checked: list[tuple[dict, bytes, int]] = []
        keepnet_source = None
        # 从鱼护取鱼的配方：活饵（livefish）、青蛙，以及单材料、槽位是鱼类的
        # 切鱼饵配方（craft_bait_cut_fish 的 bait_fishForCut、各 fillet 系列的
        # craftmat_fish_for_fillet*）。这些材料在鱼护里而不是背包 inventory，
        # 旧条件只看 livefish/baitfrog，导致切鱼肉块、鱼片类一律「材料不匹配」。
        _KNETHET_SLOT_HINTS = ("fish", "squid")
        fish_recipe = (
            recipe_id.startswith("craft_bait_livefish")
            or product == "baitfrog"
            or (len(rec.get("materials") or []) == 1
                and any(any(h in str(s.get("slot") or "").lower()
                            for h in _KNETHET_SLOT_HINTS)
                        for s in (rec.get("materials") or [])))
        )
        for mat in req["materials"]:
            slot_def = next((s for s in rec.get("materials", [])
                             if s.get("slot") == mat["slot"]), None)
            row = (inventory.find_by_guid(sess.userid, mat["guid"])
                   if mat.get("guid") else None)
            if (fish_recipe and len(req["materials"]) == 1 and row is None
                    and mat.get("guid") and slot_def is not None
                    and craft.required_quantity(slot_def) == 1
                    and craft.slot_accepts(slot_def, mat.get("item"))):
                keepnet_source = (mat["guid"], mat["item"])
                continue
            if (slot_def is None or row is None
                    or row["item_id"] != mat.get("item")
                    or not craft.slot_accepts(slot_def, mat.get("item"))):
                log.info("9/1 %r 材料不匹配 slot=%r item=%r guid=%s",
                         recipe_id, mat.get("slot"), mat.get("item"),
                         mat["guid"].hex() if mat.get("guid") else "-")
                return self._craft_fail(sess)
            need = craft.required_quantity(slot_def)
            if int(row["count"]) < need:
                log.info("9/1 %r 材料不足 %r 需要 %d 现有 %d",
                         recipe_id, mat.get("item"), need, int(row["count"]))
                return self._craft_fail(sess)
            checked.append((slot_def, mat["guid"], need))
        # 工具只校验存在，不消耗（壶/锅/土耳其壶都是耐用品）。
        for tool in req["tools"]:
            slot_def = next((s for s in rec.get("tools", [])
                             if s.get("slot") == tool["slot"]), None)
            row = (inventory.find_by_guid(sess.userid, tool["guid"])
                   if tool.get("guid") else None)
            if (slot_def is None or row is None
                    or row["item_id"] != tool.get("item")
                    or not craft.slot_accepts(slot_def, tool.get("item"))):
                log.info("9/1 %r 缺少工具 slot=%r item=%r",
                         recipe_id, tool.get("slot"), tool.get("item"))
                return self._craft_fail(sess)

        # 配方所属技能大类决定进度与产出：4=捕获鱼饵、6=烹调、
        # 7=配置诱饵、8=制作拟饵。
        skill_id = int(rec.get("skill") or 0)
        if skill_id in skill_state.MANAGED_CATEGORIES:
            category_id = skill_id
        else:
            category_id = None
        progress = (skill_state.get_progress(sess.userid, category_id)
                    if category_id is not None else 100.0)
        # 鱼饵产出还跟“该配方对应子技能”的加点数有关（0 点 10 份、1 点 20 份）；
        # 配置诱饵的 401/403 等子技能必须先达到解锁阈值才能制作（客户端会
        # 按 5/1 下发的 amfiahegdje 隐藏未解锁配方，这里做服务端兜底）。
        points = 0
        sub = int(rec.get("subskill") or 0)
        if category_id is not None:
            points = skill_state.get_points(sess.userid, category_id).get(sub, 0)
            if sub:
                table = skills.thresholds(self.tpl.get("5/1"),
                                          items.layouts(), category_id)
                need = table.get(sub)
                if need is not None and progress < need:
                    log.info("9/1 %r 子技能 %s 未解锁（进度 %.0f%% < %.0f%%）",
                             recipe_id, sub, progress, need)
                    return self._craft_fail(sess)
        qty = craft.output_quantity(progress, skill_id, points)
        # 配置诱饵：成品混合饵料（类别 46）一次正好一组 60 份，PVA 棒一次
        # 1 根；产物 DTO 的成分数组按这次实际放的材料填写。
        product_info = items.item_definition(product)
        product_class = int(product_info[1]) if product_info is not None else None
        # 手工前导线（类别 13）：成品强度 = 材料里最弱的一件。必须在扣材料
        # 之前算（扣完 guid 就查不到物品了）。制作者名用本次自定义名或
        # 当前账号昵称——官服样例里的名字是原作者的，不能沿用。
        leader_kg = leader_maker = leader_mats = None
        if product_class == items.LEADER_CLASS:
            leader_kg = self._leader_strength(sess, req["materials"])
            leader_maker = req.get("custom_name") or sess.nickname
            leader_mats = self._leader_materials(sess, req["materials"])
        # 制作产物的制作者名：所有产物都按 guid 记下当前账号昵称，下发物品
        # DTO 时写进 coaedglnojk；商店购买/奖励不写记录，客户端就不显示
        # 作者（否则会沿用官服样例里的原作者署名）。手工前导线仍允许玩家
        # 自定义署名（custom_name）。
        craft_maker = sess.nickname or None
        def remember_maker(g, name=None):
            if name or craft_maker:
                inventory.set_maker(sess.userid, g, name or craft_maker)
        feed = None
        if skill_id == skill_state.FEED_CATEGORY:
            feed = craft.feed_parts(req["materials"], rec)
            if product_class == items.PVA_NET_CLASS:
                # PVA 水溶网：一次仍是 60 个，但每组堆叠上限按官服很短
                # （先用 10 试，可退回 5）。
                qty = craft.PVA_NET_OUTPUT
            elif product_class in items.GROUPED_CLASSES:
                # 配好的饵料 / PVA 棒：一次一组 60 个。
                qty = craft.FEED_OUTPUT
            else:
                qty = 1
            if product_class == items.PVA_STICK_CLASS:
                # PVA 棒里的饵料继承那袋干混合的真实成分（不是把
                # feed_dry 本身当成基础料）。
                for mat in req["materials"]:
                    if (mat.get("slot") == "craft_mat_feed_dry"
                            and mat.get("guid")):
                        inherited = inventory.get_parts(
                            sess.userid, mat["guid"])
                        if inherited:
                            for key in ("base", "adds", "aroma"):
                                feed[key] = inherited.get(key) or []
                        break
        elif recipe_id == "craft_crushed_boils":
            # 打碎香煮饵：一换一（配方消耗 25 个 boilies → 产出 25 份碎饵）。
            qty = sum(craft.required_quantity(m)
                      for m in rec.get("materials") or [])
        # 扣材料：同一 guid 只扣一次，累加该物品在本配方里的总需求。
        spent: dict[bytes, int] = {}
        for _slot, guid, need in checked:
            spent[guid] = spent.get(guid, 0) + need
        made_from_keepnet = None
        if keepnet_source is not None:
            # 切鱼饵（鱼块 fish_pieces、fb_lf_/fb_sf_/fb_bf_/fb_gf_ 鱼片
            # 系列）的数量按鱼体重折算：体重 ÷ 单件标称质量，例如 500 克
            # 鱼切鱼块出 71 块、1 千克鱼切小块鱼片出 66 片。不再用技能
            # 产量，也不受活饵 50 条上限约束（大鱼能切出更多块）。
            # 活饵/青蛙等其它产物仍按技能产量与 BAIT_LIVE_MAX_BATCH。
            cut_qty = None
            try:
                fish_row = corf.find(sess.userid, keepnet_source[0])
            except Exception:  # noqa: BLE001
                fish_row = None
            if fish_row is not None:
                cut_qty = craft.keepnet_cut_quantity(
                    product, fish_row["weight_g"], progress, skill_id, points)
            if cut_qty is not None:
                qty = cut_qty
            else:
                qty = max(1, min(qty, BAIT_LIVE_MAX_BATCH if product != "baitfrog" else CRAFT_MAX_BATCH))
            crafted = inventory.craft_from_keepnet(sess.userid, *keepnet_source, product, qty)
            if crafted is None:
                return self._craft_fail(sess)
            made_from_keepnet, feed = crafted
            remaining = {keepnet_source[0]: 0}
        else:
            remaining = inventory.try_consume_many(sess.userid, spent)
        if remaining is None:
            log.info("9/1 %r 材料已不足，取消制作", recipe_id)
            return self._craft_fail(sess)
        progression.activate_happy_hour(sess.userid)
        # 产物入库：可堆叠物品（食物/鱼饵）合并成一条记录；拟饵这类
        # 独立实例每个 guid 一件，否则客户端只显示 1 个。
        if made_from_keepnet is not None:
            for _sid, g, _added, _total in made_from_keepnet:
                remember_maker(g)
            self._push_removed_guids([keepnet_source[0]])
            self._push_many([(sid, g, added) for sid, g, added, _total
                             in made_from_keepnet], parts=feed)
            drops = list(made_from_keepnet)
            detail = "%d 件（鱼护材料已消耗）" % sum(
                added for _sid, _g, added, _total in made_from_keepnet)
        elif items.stackable(product):
            if (product_info is not None
                    and int(product_info[1]) in items.GROUPED_CLASSES):
                # 饵料 / PVA 棒按组分堆（60 个一组）。
                stacks = inventory.add_stacked(
                    sess.userid, product, qty, items.FEED_STACK, parts=feed)
                drops = [(product, g, added, total) for g, total, added in stacks]
                for g, total, _added in stacks:
                    remember_maker(g)
                    self._schedule_item_push(g, product, count=total,
                                             parts=feed)
                detail = f"{len(stacks)} 组（每组 {items.FEED_STACK} 个）"
            else:
                guid, total = inventory.add_purchase(
                    sess.userid, product, 0, stackable=True, qty=qty,
                    parts=feed)
                if leader_kg is not None:
                    inventory.set_strength(sess.userid, guid, leader_kg)
                remember_maker(guid, leader_maker)
                if leader_mats:
                    inventory.set_leader_mats(sess.userid, guid, leader_mats)
                self._schedule_item_push(guid, product, count=total,
                                         parts=feed)
                drops = [(product, guid, qty, total)]
                detail = f"累计 {total}"
        else:
            # 拟饵/饵鱼/PVA 水溶网在客户端是独立实例，必须 N 个 guid；单次
            # 上限：饵鱼 50 条、PVA 水溶网按 craft.PVA_NET_OUTPUT、拟饵 15 件。
            if recipe_id.startswith("craft_bait_livefish"):
                max_batch = BAIT_LIVE_MAX_BATCH
            elif product_class == items.PVA_NET_CLASS:
                max_batch = craft.PVA_NET_OUTPUT
            else:
                max_batch = CRAFT_MAX_BATCH
            qty = min(qty, max_batch)
            made: list[tuple[str, bytes, int]] = []
            for _ in range(qty):
                g, _n = inventory.add_purchase(sess.userid, product, 0,
                                               parts=feed)
                if leader_kg is not None:
                    inventory.set_strength(sess.userid, g, leader_kg)
                remember_maker(g, leader_maker)
                if leader_mats:
                    inventory.set_leader_mats(sess.userid, g, leader_mats)
                made.append((product, g, 1))
            self._push_many(made, parts=feed)
            drops = [(product, g, 1, 1) for _sid, g, _c in made]
            detail = f"{len(made)} 个独立实例"
            if leader_kg is not None:
                detail += f" 强度 {leader_kg:.2f}kg"
        skill_multiplier = self._skill_multiplier(sess)
        if category_id == skill_state.COOK_CATEGORY:
            new_progress = skill_state.cook_progress(
                sess.userid, multiplier=skill_multiplier)
        elif category_id == skill_state.LURE_CATEGORY:
            new_progress = skill_state.lure_progress(
                sess.userid, multiplier=skill_multiplier)
        elif category_id == skill_state.FEED_CATEGORY:
            # 配置混合诱饵 / PVA 棒同样涨“配置诱饵”进度，与烹调 +5% 一致。
            new_progress = skill_state.feed_progress(
                sess.userid, multiplier=skill_multiplier)
        elif category_id == skill_state.BAIT_CATEGORY:
            # 制作鱼饵也涨“捕获鱼饵”进度，与挖饵同为 +5%。
            new_progress = skill_state.add_progress(
                sess.userid, skill_state.GAIN_PER_DIG,
                skill_state.BAIT_CATEGORY, multiplier=skill_multiplier)
        else:
            new_progress = progress
        log.info("9/1 制作 %r -> %r x%d（%s）大类 %s 进度 %.0f%% -> %.0f%%",
                 recipe_id, product, qty, detail, category_id or "-",
                 progress, new_progress)
        # 统计页「制作」页的「做完（获取）」列：每完成一次制作 +1（按请求
        # id 去重）。产物名称用 systemId，与拟饵/食物页同一套标识。
        try:
            itemstats.bump(sess.userid, "craft", product,
                           getattr(sess, "rpc_request_id", None))
        except Exception:  # noqa: BLE001
            log.exception("记录制作统计失败 item=%s", product)
        category = (skills.build_category(self.tpl.get("5/1"), items.layouts(),
                                          sess.userid, category_id)
                    if category_id is not None else None)
        # Refresh recipe slots in the same reply, before the next craft can
        # reuse a stale count or an exhausted GUID.
        product_guids = {guid for _, guid, _, _ in drops}
        materials = []
        spent_guids = []
        for guid, left in remaining.items():
            if guid in product_guids:
                continue
            self._push_jobs.pop(guid, None)
            if left <= 0:
                spent_guids.append(guid)
            else:
                element = self._element_for_guid(sess, guid, touch=True)
                if element is not None:
                    materials.append(element)
        return self._result_response(sess, drops, category, feed=feed,
                                     materials=materials, spent_guids=spent_guids)

    def _dig_bait(self, sess: PlayerSession, args: bytes) -> bytes:
        """9/3 使用铲子/长柄勺挖饵。

        客户端 `bbpmdcodcee.mmidijdldeg(guid, callback)` 发这条，回调类型
        是 `emifcdomieb`（803）。响应里 `pihmbmniond` 带大类进度（每挖一次
        +5%），`iingicaldbk` 带本次挖到的鱼饵。未解锁的鱼饵不会出现。
        """
        guid = first_arg_guid(args)
        row = inventory.find_by_guid(sess.userid, guid) if guid else None
        item_id = row["item_id"] if row is not None else None
        if item_id not in skill_state.TOOL_SKILLS:
            log.info("9/3 不是挖饵工具 guid=%s item=%r",
                     guid.hex() if guid else "-", item_id)
            return self._bait_response(sess, [])
        progression.activate_happy_hour(sess.userid)
        return self._bait_response(sess, self._dig_tool(sess, item_id))

    def _dig_bait_800(self, sess: PlayerSession, args: bytes) -> bytes:
        """22/4（使用物品）里的工具分支：同一套挖饵逻辑，回 800。"""
        parsed = parse_typed_args(args)
        item_id = parsed[0] if parsed and isinstance(parsed[0], str) else None
        if item_id not in skill_state.TOOL_SKILLS:
            log.info("22/4 不是挖饵工具 item=%r args=%s", item_id, args[:48].hex())
            return use_item_ok()
        progression.activate_happy_hour(sess.userid)
        elements: list[bytes] = []
        for sys_id, cguid, _qty, total in self._dig_tool(sess, item_id):
            el = items.build_element(sys_id, cguid, count=total,
                                     keep_nested=False, container=0)
            if el:
                elements.append(el)
        return use_item_ok(added=elements or None)

    def _drop_items(self, sess: PlayerSession, args: bytes) -> bytes:
        """4/7 丢弃物品（参数：容器 id + Guid[]）。

        客户端 `fbankbpbdbf.lojiombbomd(Guid[], 容器, 回调)` 确认后发这条；
        服务端不回会弹“发生内部错误”，回 Boolean 会被 cast 成 800 失败。
        响应与 4/8 同为网络类型 800（pcnefbpgdhl）：`pbhkmflbgfb` 放物品对象、
        `iaimladeglm` 放 guid，客户端据此把卡片从背包移除。

        服务端状态：已购物品从 inventory 表删除；模板物品记入 discarded 表，
        4/1 的 used 减一、4/4 不再下发，重登也不会复活。
        """
        cid = container_id(args)
        guids = parse_guid_array(args)
        if not guids:
            log.info("4/7 没解析出 guid args=%s", args[:48].hex())
            return use_item_ok()
        tpl_map = self._backpack_template_map()
        removed: list[bytes] = []
        for guid in guids:
            row = inventory.find_by_guid(sess.userid, guid)
            if row is not None:
                # 已购物品：整栈丢弃。生成物品对象放进 800 的移除数组。
                item_id = row["item_id"]
                cnt = int(row["count"] or 1)
                try:
                    el = items.build_element(item_id, guid, count=cnt, keep_nested=True)
                except Exception:  # noqa: BLE001
                    # 构包失败只影响“客户端立刻移除卡片”，回执仍要发出去，
                    # 否则客户端会等超时断线。
                    log.exception("4/7 构造移除物品失败 item=%r guid=%s", item_id, guid.hex())
                    el = None
                if el:
                    removed.append(el)
                inventory.consume(sess.userid, guid, cnt)
                log.info("4/7 丢弃已购物品 %r guid=%s x%d", item_id, guid.hex(), cnt)
            elif guid in tpl_map:
                inventory.discard_template(sess.userid, guid)
                log.info("4/7 丢弃模板物品 guid=%s", guid.hex())
            elif cid == CORF_CONTAINER and corf.release(sess.userid, guid):
                # 鱼护界面里的“丢弃/放生”：鱼从 corf 表删掉，重登不会复活。
                # 客户端自己已经把它从鱼护移除，回执里不用再带移除数组。
                log.info("4/7 从鱼护里移除 guid=%s（剩 %d 条）",
                         guid.hex(), corf.count(sess.userid))
            else:
                # 其它容器里的未知 guid：不需要服务端账目，回执即可。
                log.info("4/7 丢弃未记录物品 容器=%s guid=%s", cid, guid.hex())
        # 被丢掉的物品可能正挂在钓组上（配件）或本身就是手持竿。不清掉
        # rod_rigs 里的引用，重登/3/30/4/5 还会把它当“已装配”下发，
        # 客户端会为不存在的 guid 重建一张空卡片或把配件状态画错。
        touched_rods: list[bytes] = []
        for guid in guids:
            for rod in rigs.release(sess.userid, guid):
                if rod not in touched_rods:
                    touched_rods.append(rod)
            rigs.delete(sess.userid, guid)
            for slot, equipped in self._equipment_slot_map(sess).items():
                if equipped == guid:
                    equipment.set_slot(sess.userid, slot, None)
            # Removed clothing is already filtered from the effective map.
            for slot, equipped in equipment.load_all(sess.userid).items():
                if equipped == guid:
                    equipment.set_slot(sess.userid, slot, None)
            equipment.forget_rod(sess.userid, guid)
            if isinstance(self._held_rod, bytes) and self._held_rod == bytes(guid):
                self._held_rod = None
        for rod in touched_rods:
            el = self._element_for_guid(sess, rod, touch=True)
            if el is not None:
                removed.append(el)
        return use_item_ok(removed=removed, remove_guids=guids)

    def _push_lure(self, sess: PlayerSession, lure_guid: bytes) -> None:
        """换钩后重推拟饵对象（同 guid 幂等），让客户端的组件数组与服务端一致。"""
        self._wear_part_cache.pop((int(sess.userid), bytes(lure_guid)), None)
        self._push_element_refresh(sess, [bytes(lure_guid)])

    def _lure_free_hook_slot(self, sess: PlayerSession, lure_guid: bytes,
                             want: int) -> int:
        """15/1 装钩时决定真实槽位（见 `lure_hook_target_slot`）。"""
        item_id = self._system_id_of(sess, lure_guid)
        # 没有记录的槽 = 出厂钩（占用）；记录存在但 hook_item 为空 = 玩家卸空。
        records = {s: it for s, _g, it in inventory.lure_hooks(sess.userid, lure_guid)}
        return lure_hook_target_slot(item_id, want, records)

    @baitinventory.serialized()
    def _swap_lure_hook(self, sess: PlayerSession, cmd: str, args: bytes) -> bytes:
        """15/1 装钩、15/2 卸钩（拟饵组件）。

        服务端账目：钩子装上去就从背包移除，卸下来按原 guid 放回背包；
        每件拟饵的槽位覆盖表写在 inventory.lure_hooks，重登时按它重建，
        否则会回到出厂钩。响应统一 800（pcnefbpgdhl）。
        """
        parsed = lure_hook_args(args)
        if parsed is None:
            log.info("%s 拟饵换钩参数无法解析 args=%s", cmd, args[:64].hex())
            return use_item_ok()
        _container, lure_guid, slot, hook_guid = parsed
        params = parse_typed_args(args)
        native_slot = len(params) == 5 and type(params[4]) is int
        # Native hooks nested in a rental lure have no independent rental GUID.
        # Keep these supplied assemblies intact instead of minting owned hooks.
        if tour_state.is_rental(sess.userid, lure_guid) or tour_state.is_rental(sess.userid, hook_guid):
            raise RpcError("旅行租借拟饵的钩组由服务端维护，不能拆出为自有配件。")
        lure_item = self._system_id_of(sess, lure_guid)
        lure_info = items.item_definition(lure_item or "")
        if (lure_info is None or int(lure_info[1]) != 17
                or (inventory.find_by_guid(sess.userid, lure_guid) is None
                    and lure_guid in inventory.discarded_guids(sess.userid))
                or self._element_for_guid(sess, lure_guid) is None):
            raise RpcError("找不到要更换鱼钩的拟饵")
        count = items._lure_hook_count(lure_item)
        if native_slot and not 0 <= slot < count:
            # Previous versions guessed slots on native no-hook models and
            # consumed real owned hooks into them. Expose those saved hooks
            # for removal only; a cleared record also accepts harmless retries.
            legacy_removal = (cmd == "15/2" and slot >= 0 and count == 0
                              and items.default_lure_hooks(lure_item) == []
                              and any(saved_slot == slot for saved_slot, _guid, _sid
                                      in inventory.lure_hooks(sess.userid, lure_guid)))
            if not legacy_removal:
                raise RpcError("拟饵没有这个鱼钩槽")
        connection = inventory.conn()
        if cmd == "15/1":
            self._assert_item_usable(sess, hook_guid)
            if count <= 0:
                raise RpcError("该拟饵没有可更换的鱼钩槽")
            if hook_guid in self._rig_owners(sess):
                raise RpcError("请先从钓组卸下这枚鱼钩")
            refresh_guids = [lure_guid]
            with dbutil.write_transaction(connection) as c:
                wear._init_conn(c)
                row = c.execute("SELECT item_id,count FROM inventory WHERE userid=? AND guid=?",
                                (int(sess.userid), hook_guid)).fetchone()
                if (row is None and hook_guid in self._backpack_template_map()
                        and hook_guid not in inventory.discarded_guids(sess.userid)):
                    # Starter hooks are template inventory until first use.
                    # Materialize their real remaining count in this transaction
                    # and suppress the template so consumption cannot resurrect it.
                    sid = self._system_id_of(sess, hook_guid)
                    info = items.item_definition(sid or "")
                    left = self._item_count_of(sess, hook_guid)
                    # Native DTO131 has no quantity field for single hooks.
                    # A present, undiscarded template therefore represents one.
                    if left is None:
                        left = 1
                    if info and int(info[1]) == HOOK_CLASS and left > 0:
                        inventory.restore_item(sess.userid, hook_guid, sid)
                        inventory.set_count(sess.userid, hook_guid, left)
                        inventory.set_template_count(sess.userid, hook_guid, 0)
                        inventory.discard_template(sess.userid, hook_guid)
                        row = c.execute("SELECT item_id,count FROM inventory WHERE userid=? AND guid=?",
                                        (int(sess.userid), hook_guid)).fetchone()
                if row is None or int(row["count"]) <= 0:
                    return use_item_ok()
                info = items.item_definition(row["item_id"])
                if info is None or int(info[1]) != 12:
                    raise RpcError("只能把鱼钩装到拟饵上")
                current_wear = c.execute(
                    "SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part='hook'",
                    (int(sess.userid), hook_guid)).fetchone()
                if current_wear is not None and (current_wear["broken"] or
                        float(current_wear["used"]) * wear.wear_factor("hook") >= wear.limit_for("hook")):
                    raise RpcError("鱼钩已损坏，请更换后再使用")
                records = {int(r["slot"]): r["hook_item"] for r in c.execute(
                    "SELECT slot,hook_item FROM lure_hooks WHERE userid=? AND lure_guid=?",
                    (int(sess.userid), lure_guid)).fetchall()}
                hook_slot = slot if native_slot else lure_hook_target_slot(lure_item, slot, records)
                if records.get(hook_slot, "factory"):
                    if not native_slot:
                        raise RpcError("拟饵的鱼钩槽已满，请先卸下要更换的鱼钩")
                    # Native requests identify the chosen slot, so a direct
                    # replacement can return that exact old hook without loss.
                    old = c.execute("SELECT hook_guid,hook_item FROM lure_hooks "
                                    "WHERE userid=? AND lure_guid=? AND slot=?",
                                    (int(sess.userid), lure_guid, hook_slot)).fetchone()
                    old_guid = bytes(old["hook_guid"]) if old else items._lure_hook_guid(lure_guid, hook_slot)
                    old_sid = old["hook_item"] if old else items.lure_default_hook_item(lure_item, hook_slot)
                    if not old_sid:
                        raise RpcError("无法确认原鱼钩型号，请重新打开拟饵详情")
                    inventory.restore_item(sess.userid, old_guid, old_sid)
                    wear.transfer_hook(sess.userid, lure_guid, f"lure.hook.{hook_slot}",
                                       old_guid, "hook", connection=c)
                    refresh_guids.append(old_guid)
                mounted_guid = inventory.split_one(sess.userid, hook_guid) or hook_guid
                wear.transfer_hook(sess.userid, hook_guid, "hook", lure_guid,
                                   f"lure.hook.{hook_slot}",
                                   keep_source=mounted_guid != hook_guid, connection=c)
                c.execute("INSERT OR REPLACE INTO lure_hooks"
                          "(userid,lure_guid,slot,hook_guid,hook_item,at) VALUES(?,?,?,?,?,?)",
                          (int(sess.userid), lure_guid, hook_slot, mounted_guid,
                           row["item_id"], int(time.time())))
                inventory.consume(sess.userid, mounted_guid, 1)
                left = int(row["count"]) - 1
                if left:
                    refresh_guids.append(hook_guid)
                self._wear_part_cache.pop((int(sess.userid), lure_guid), None)
                updated = [self._element_for_guid(sess, guid, touch=True, wear_connection=c)
                           for guid in refresh_guids]
                if any(element is None for element in updated):
                    raise RpcError("鱼钩更换结果无法编码，请重试")
                reply = use_item_ok(added=updated, remove_guids=[mounted_guid])
            self._push_element_refresh(sess, refresh_guids)
            return reply
        # 15/2 卸钩：先按记录匹配玩家装的钩子，否则按确定性出厂钩 guid 反查槽位。
        restored_item = ""
        with dbutil.write_transaction(connection) as c:
            records = {int(r["slot"]): (bytes(r["hook_guid"] or b""), r["hook_item"] or "")
                       for r in c.execute("SELECT slot,hook_guid,hook_item FROM lure_hooks "
                                          "WHERE userid=? AND lure_guid=?",
                                          (int(sess.userid), lure_guid)).fetchall()}
            target_slot = next((s for s, (g, it) in records.items() if g == hook_guid and it), None)
            if native_slot and target_slot is not None and target_slot != slot:
                raise RpcError("鱼钩与请求槽位不一致")
            if target_slot is not None:
                restored_item = records[target_slot][1]
            else:
                # A saved empty slot is already detached; replaying its factory
                # GUID must not mint another hook.
                for i in range(items._lure_hook_count(lure_item)):
                    if i not in records and items._lure_hook_guid(lure_guid, i) == hook_guid:
                        if native_slot and i != slot:
                            raise RpcError("鱼钩与请求槽位不一致")
                        target_slot = i
                        restored_item = items.lure_default_hook_item(lure_item, i) or ""
                        break
            if target_slot is not None and restored_item:
                inventory.restore_item(sess.userid, hook_guid, restored_item)
                wear.transfer_hook(sess.userid, lure_guid, f"lure.hook.{target_slot}",
                                   hook_guid, "hook", connection=c)
                c.execute("INSERT OR REPLACE INTO lure_hooks"
                          "(userid,lure_guid,slot,hook_guid,hook_item,at) VALUES(?,?,?,?,?,?)",
                          (int(sess.userid), lure_guid, target_slot, b"", "", int(time.time())))
            self._wear_part_cache.pop((int(sess.userid), lure_guid), None)
            refresh_guids = [lure_guid] + ([hook_guid] if restored_item else [])
            added = [self._element_for_guid(sess, guid, touch=True, wear_connection=c)
                     for guid in refresh_guids]
            if any(element is None for element in added):
                raise RpcError("鱼钩卸下结果无法编码，请重试")
            reply = use_item_ok(added=added)
        # Include the changed lure in the synchronous 800 response. A later
        # 4/22 push alone can be dropped while the detail panel is rebuilding.
        self._push_element_refresh(sess, refresh_guids)
        return reply

    def _player_state_response(self, args: bytes, sess: PlayerSession) -> bytes:
        """24/22「上次游玩记录」响应（网络类型 12802 = hhfaoacdccj）。

        客户端每 2 分钟发一次，参数是 (地图名, 4, "DEF")：反编译
        `bbpmdcodcee.hpfcdbidace`（RVA 0x5f1ae0）确认 main=0x18 sub=0x16、
        回调 `Action<hhfaoacdccj>`。**不回包客户端 2 分钟后主动 close**。

        编码来自序列化器 `kijhfkcpngc`（RVA 0x1191f80）逐字段反编译。
        `data/dto_layouts.json` 把 DateTime（+0x50）和 dojionhocjg（+0x28）
        标成了对象，实际分别是 **i64 ticks** 和 **str16**，按布局表拼会让
        body 错位 8 字节（客户端 OpenTypeResolver.GetType not found → 断线）。
        """
        place = first_arg_string(args) or places.load(sess.userid) or DEFAULT_PLACE
        tid = 12802
        NULL8 = bytes([0xFF])          # str8 null
        NULL16 = bytes([0xFF, 0xFF])   # str16 null
        ZERO1 = bytes([0])
        out = bytearray()
        out += bytes([0x01]) + struct.pack("<I", tid)
        out += NULL8                              # jnephpgoeba str8
        out += struct.pack("<i", 0)               # ihalaagimip i32
        out += struct.pack("<f", 0.0)             # oadbmpdaaba f32
        out += ZERO1                              # jbocnnongik byte
        out += struct.pack("<i", 0)               # chcoimbpmbc i32
        out += struct.pack("<q", 0)               # ikeikjmmjgd DateTime ticks
        out += struct.pack("<i", 0)               # jdkmkhobpap i32
        out += NULL8                              # bfgognhplgk str8
        out += NULL16                             # dojionhocjg str16
        raw = place.encode("utf-8")[:0xFE]
        out += bytes((len(raw),)) + raw           # dlfglmffeah 地图名
        out += ZERO1                              # cabpjckcahc 数组 null
        out += NULL8                              # oajeeklppia str8
        return bytes(out)

    def _boat_ticket_row(self, sess: PlayerSession,
                         kind: int | None = None) -> "sqlite3.Row | None":
        """账号背包里当前地图/载具对应的票（船票或摩托车票）。

        票按地图票族区分（`ticket_boat_<地图>_<小时数>`、
        `ticket_quad_<地图>_<小时数>`），切图或换载具后要换票；
        没有自己票定义的地图只接受通用 B 类船票 `ticket_boat_komar`。
        """
        rows = self._boat_ticket_rows(sess, kind)
        if not rows:
            return None
        # 旅行配发的租赁票最优先：它的剩余时间跟随飞机票（3/7 的
        # `_tour_boat_state`），而普通票有自己的票面倒计时。旅行期间
        # 混用会让 HUD 同时出现两套剩余时间（用户 2026-11-15：船票剩
        # 1 天 5 小时、飞机票剩 3 天 8 小时）。
        for row in reversed(rows):
            if tour_state.is_rental(sess.userid, bytes(row["guid"])):
                return row
        # 正在租用中的票优先：租期没结束之前继续用同一张，不能因为后来
        # 又买了一张就把船票状态换成“未使用”的那张（客户端的起租时间
        # 也绑在票上，换票会让 HUD 显示的剩余租期跳变）。
        for row in reversed(rows):
            if int(row["used_at"] or 0):
                return row
        # 都没用过：取最新买的一张。
        return rows[-1]

    def _boat_ticket_rows(self, sess: PlayerSession, kind: int | None = None) -> list:
        """当前地图、当前载具对应的票记录（船票/摩托车票都按票族匹配）。

        地图 → 票族：`ticket_boat_losinoe_72` 的族是 `ticket_boat_losinoe`，
        玩家买 24/48/72/120 任何一档都算，不能按完整 systemId 精确比。

        **票据不跨地图、不跨载具**（2026-11-12 用户口径）：
        * `kind`（3/7 的票类型：1=B 类船、2=A 类船/快艇、4=四轮摩托车）
          存在时必须与**票定义里的票类型**一致——同一地图的 A/B 两种船
          也不能共用一张票；
        * 有明确票种的地图只认自己那一族——挪威海船票不能拿到琥珀湖用；
        * 琥珀湖（`level_014_carp_lake`）只有四轮摩托车票
          `ticket_quad_carp`，船票一律不认；
        * 客户端目录里没有票定义的地图（惟有诺克河/白河/亚马河/铜湖/
          梅德韦杰湖/旧奥斯特罗格湖）只接受通用 B 类船票
          `ticket_boat_komar`——这些地图的售票处（`stores.ticket_rows`）
          上架的也正是这族票；摩托车票在任何船地图都不认。
        """
        if kind == TICKET_VEHICLE_QUAD:
            prefixes: tuple[str, ...] = ("ticket_quad",)
        elif kind in (TICKET_VEHICLE_BOAT_A, TICKET_VEHICLE_BOAT_B):
            prefixes = ("ticket_boat",)
        else:
            prefixes = TICKET_ITEM_PREFIXES
        place = places.load(sess.userid) or ""
        mapped = TICKET_BY_PLACE.get(place)
        wanted = _ticket_family(mapped or DEFAULT_BOAT_TICKET)
        out: list = []
        for row in inventory.list_items(sess.userid):
            item_id = str(row["item_id"])
            if not item_id.startswith(prefixes):
                continue
            if _ticket_family(item_id) != wanted:
                continue
            # 同地图不同船型：A 类票不能上 B 类船，反之亦然。
            ticket_kind = items.ticket_type(item_id)
            if kind is not None and ticket_kind is not None and ticket_kind != kind:
                continue
            ticket = boattickets.state(sess.userid, bytes(row["guid"]))
            if ticket is not None and ticket["expired"]:
                continue
            out.append(row)
        return out

    def _ensure_boat_ticket(self, sess: PlayerSession) -> "sqlite3.Row | None":
        """保证账号手上有当前地图的船票（两张），返回背包记录。

        客户端按 E 上船时 `BoatWatchDog.ckedklkjebi` 会走票据校验：
        本地船对象没有租船记录就发 3/7，服务端不回时客户端要等 **120 秒**
        超时才走失败分支（整个过程画面黑屏，实测 17:13:41 → 17:15:41）。
        船票是普通背包物品（类别 39，网络类型 162），进图后先发并推 4/22。

        只发一张：`tools/patch_boat_ticket.py` 已停用客户端整套票看门狗，
        票只负责让上船流程（相机/座位）有合法的票对象可引用，
        不会再弹「N 天后租船到期」。
        """
        rows = self._boat_ticket_rows(sess)
        if not AUTO_BOAT_TICKET:
            return rows[0] if rows else None
        place = places.load(sess.userid) or DEFAULT_PLACE
        ticket_id = TICKET_BY_PLACE.get(place, DEFAULT_BOAT_TICKET)
        need = max(0, 1 - len(rows))
        for _ in range(need):
            try:
                guid, _n = inventory.add_purchase(sess.userid, ticket_id, 0,
                                                  stackable=False)
            except Exception:  # noqa: BLE001
                log.exception("自动发放船票失败 place=%s item=%r", place, ticket_id)
                break
            log.info("自动发放船票 %r guid=%s（地图 %s）", ticket_id, guid.hex(), place)
            # 立推一次：登录后补推要等 8 秒，玩家可能已经在船边按 E。
            self._schedule_item_push(guid, ticket_id, count=1, delay=2.0)
            rows.append(inventory.find_by_guid(sess.userid, guid))
        return rows[0] if rows else None

    def _boat_ticket_response(self, sess: PlayerSession,
                              args: bytes = b"") -> bytes | None:
        """3/7（船票校验）的响应。

        逆向链路：`BoatWatchDog.bmhjgikafko` → `hncnmlgnhjm.oahfgalcepa`
        → `bbpmdcodcee.oahfgalcepa`（main=3 sub=7），回调
        `Action<ckdficiaaji>`；客户端在 `nejfcpfieno` 里拿响应对象的
        guid（+0x18）去玩家实体表找到票，再按 +0x78/+0x7c 判断剩余时长。
        所以回包里必须是玩家背包中那张票自己（guid 一致），
        见 items.build_element 对类别 39 的字段注入。

        本地服务端的"免票上船"靠客户端补丁
        `tools/patch_boat_ticket.py`（BoatWatchDog.hedklhjehmj 恒返回 false），
        不再自动发票——票会带租期提示。这里只在玩家真买了票时回包，
        没有票就不回（客户端不查票时根本走不到这里）。
        """
        # 玩家在选择票界面选了具体一张时，请求里带的是那张票的 guid。
        row = None
        kind = ticket_arg_kind(args)
        wanted_guid = ticket_arg_guid(args)
        if wanted_guid is not None:
            row = inventory.find_by_guid(sess.userid, wanted_guid)
            if row is not None and not str(row["item_id"]).startswith(TICKET_ITEM_PREFIXES):
                row = None
            if row is not None:
                # 只接受当前地图/载具票族里的票：别的湖买的票不能拿来这里
                # 用，船票也不能当摩托车票用（客户端选择界面已过滤，这里
                # 再兜一层，防止旧版客户端或手工包把不匹配的票激活）。
                allowed = {bytes(r["guid"]) for r in self._boat_ticket_rows(sess, kind)}
                if wanted_guid not in allowed:
                    log.warning("3/7 指定的票 %r 不属于当前地图/载具（%s，载具=%s），忽略",
                                row["item_id"], places.load(sess.userid), kind)
                    row = None
                else:
                    log.info("3/7 使用指定票 item=%r guid=%s 载具=%s",
                             row["item_id"], wanted_guid.hex(), kind)
        if row is None and wanted_guid is None:
            row = self._boat_ticket_row(sess, kind)
        if row is None:
            # 没有票：回一张 guid 不在玩家实体表里的票占位。客户端
            # `nejfcpfieno` 按 guid 查不到 → 走失败分支弹「在船码头的售票处
            # 买租B类船票」，1 秒内出结果；不回的话要卡 120 秒黑屏。
            # guid 必须固定、容器写 -1（不在任何容器里）：客户端收到 3/7
            # 响应会把票对象登记进物品表，随机 guid 每按一次 E 就多一张
            # 假票（实测按 4 次背包里冒出 4 张 komar 票），固定 guid 幂等，
            # 容器 -1 让它不挂到背包容器上。
            log.info("3/7 船票校验：账号没有对应船票，回占位票（提示买票）")
            return items.build_element(PLACEHOLDER_TICKET,
                                       PLACEHOLDER_TICKET_GUID, container=-1)
        guid = bytes(row["guid"])
        element = self._element_for_guid(sess, guid)
        if element is None:
            element = items.build_element(str(row["item_id"]), guid,
                                          count=int(row["count"] or 1))
        if element is None:
            log.warning("船票元素构造失败 item=%r guid=%s",
                        row["item_id"], guid.hex())
            return None
        rental_state = self._tour_boat_state(sess, guid)
        if rental_state is not None:
            # Boat rental ends with the tour, even when the boat is first used late.
            return items.set_ticket_state(element, *rental_state) or element
        if wanted_guid is None:
            # 查询（Guid.Empty）：客户端用它做「进图时开始监视」和「按 E
            # 前的探测」。**有生效中的票就回激活版本**：租期内重新登船
            # 直接上船，不再弹选择票界面（用户 2026-11-12 口径）。
            # 没有生效票时回未使用版本，客户端这时才走「弹选择票界面」
            # 的分支让玩家挑一张。票的“使用中”显示由 4/22 下发，
            # 3/7 本身只按 guid 找客户端背包里的票。
            ticket = boattickets.state(sess.userid, guid)
            if ticket is not None and ticket["active"] and not ticket["expired"]:
                activated = items.set_ticket_state(
                    element, True, self._ticket_anchor(sess, ticket))
                if activated is not None:
                    element = activated
                log.info("3/7 票查询 -> 生效中 item=%r guid=%s 剩余=%d 秒",
                         row["item_id"], guid.hex(), ticket["remaining_seconds"])
                return element
            plain = items.set_ticket_state(element, False, 0)
            if plain is not None:
                element = plain
            log.info("3/7 票查询 -> item=%r guid=%s", row["item_id"], guid.hex())
            return element
        # 玩家在选择票界面选中了这张票：开始计时并回激活版本，客户端
        # `nejfcpfieno` 要求 +0x7c 非 0 才回调船对象上船。
        ticket = boattickets.state(sess.userid, guid, activate=True)
        if ticket is None or ticket["expired"]:
            raise RpcError("船票已到期或不属于当前账号。")
        expire = self._ticket_anchor(sess, ticket)
        activated = items.set_ticket_state(element, True, expire)
        if activated is not None:
            element = activated
        # 3/7 响应只按 guid 找客户端背包里的票，不改写物品对象；不重推
        # 4/22 的话背包一直显示「未使用的票」（实测）。
        self._push_element_refresh(sess, [guid])
        log.info("3/7 船票校验 -> item=%r guid=%s 剩余=%d 秒",
                 row["item_id"], guid.hex(), ticket["remaining_seconds"])
        return element

    def _pushable_items(self, userid: int) -> list[tuple[bytes, str, int]]:
        """已购物品里可以补推的部分（有本地定义且有可靠模板）。"""
        out: list[tuple[bytes, str, int]] = []
        for row in inventory.list_items(userid):
            item_id = row["item_id"]
            if not items.supports(item_id, feed=inventory.get_parts(userid, bytes(row["guid"]))):
                log.warning("已购物品 %r 暂无可推送模板，跳过补推", item_id)
                continue
            out.append((bytes(row["guid"]), item_id, int(row["count"] or 1)))
        # 鱼竿先推：配件的 odflendafcg 指向竿，客户端先拿到竿才能把配件
        # 正确挂到钓组上（否则要等下一次 4/5 重建）。
        def order(entry: tuple[bytes, str, int]) -> int:
            info = items.item_definition(entry[1])
            return 0 if info is not None and int(info[1]) == 3 else 1
        out.sort(key=order)
        return out

    def _schedule_inventory_sync(self, sess: PlayerSession,
                                 delay: float = 8.0) -> None:
        """进图后把已购物品用 4/22 逐条补推给客户端。

        4/4/4/5 已经不再携带这些 guid（登录阶段追加会让背包卡 loading），
        所以每次登录进图后都要补推一遍，客户端本地状态才会带上它们。

        时机很重要：3/18 之后客户端还在加载场景，物品管理器此时收不到
        容器（实测太早推送会只进 guid 字典、不进背包，容量不变、卡片消失）。
        场景加载约 5–10 秒，这里等 8 秒再推，每条间隔 0.3 秒。
        """
        if self._conn is None:
            return
        if not PUSH_PURCHASE_ITEMS:
            return
        items_list = self._pushable_items(sess.userid)
        if not items_list:
            return

        def fire():
            time.sleep(delay)
            sent = 0
            for guid, item_id, count in items_list:
                # 不能用 build_push_payload 直接构造：它只会生成“新物品”的
                # 默认 DTO。鱼竿的默认钓组组件为空、线/轮字段为 null；
                # 配件也不会带 odflendafcg（父物品）。登录后用它补推会把
                # 客户端里已经装好的钓组覆盖成空（时间戳是新的），表现为
                # “进图后配件突然全没了，切换钓组又回来”。
                # 统一走 _element_for_guid：鱼竿按 rod_rigs 写回类型/组件/
                # 线/轮，配件按 rig owner 写回父物品，并刷新修改时间。
                with baitinventory.operation(sess.userid):
                    try:
                        payload = None
                        element = self._element_for_guid(sess, guid, touch=True)
                        if element is not None:
                            payload = (items.PUSH_HEAD + struct.pack("<H", 1)
                                       + element + items.PUSH_TAIL)
                    except Exception:  # noqa: BLE001
                        log.exception("补推构造失败 guid=%s item=%r", guid.hex(), item_id)
                        payload = None
                    if payload is None:
                        continue
                    try:
                        self._conn.push(4, 22, payload)
                        sent += 1
                    except Exception:
                        log.exception("补推 4/22 失败 guid=%s", guid.hex())
                        break
                time.sleep(0.3)
            log.info("登录后补推 %d 件已购物品（共 %d 件）", sent, len(items_list))

        threading.Thread(target=fire, daemon=True).start()

    def _schedule_ticket_sync(self, sess: PlayerSession,
                              delay: float = 2.5) -> None:
        """进图/切图后把船票的租用状态补推给客户端。

        客户端切图时会重建背包容器，把船票的 `knpoijanngk`（使用中标志）
        清成 false——刷新这个标志只能靠 4/22（3/7 响应只用 guid 去客户端
        背包里查票，不会改写物品对象）。所以每次 3/18 都重推一遍账号名下
        的票：已使用的带起租基准（显示剩余租期、按 E 续租），未使用的
        保持可选。2.5 秒 + 2 秒双推，避开背包界面重建时整条丢弃 4/22 的窗口。
        """
        if self._conn is None:
            return
        guids = [bytes(row["guid"]) for row in inventory.list_items(sess.userid)
                 if str(row["item_id"]).startswith(TICKET_ITEM_PREFIXES)]
        if not guids:
            return
        conn = self._conn

        def fire() -> None:
            for attempt in (1, 2):
                time.sleep(delay if attempt == 1 else 2.0)
                for guid in guids:
                    try:
                        element = self._element_for_guid(sess, guid, touch=True)
                        if element is None:
                            continue
                        conn.push(4, 22, items.PUSH_HEAD + struct.pack("<H", 1)
                                  + element + items.PUSH_TAIL)
                        log.info("船票状态 4/22 推送 guid=%s（第 %d 次）",
                                 guid.hex(), attempt)
                    except Exception:  # noqa: BLE001
                        log.exception("船票状态 4/22 推送失败 guid=%s",
                                      guid.hex())
                        return
                    time.sleep(0.3)

        threading.Thread(target=fire, daemon=True).start()

    def _expire_boat_tickets(self, sess: PlayerSession) -> None:
        """租期归零的船票/摩托车票出包，并推 4/21 让客户端摘掉卡片。

        保活线程每 5 秒调用一次（在线计时也按同一心跳落库）。余额是离线
        暂停的，所以只会在玩家在线时归零；删除与 4/21 推送在同一轮完成，
        客户端背包里立刻消失。玩家继续租船必须回售票处买新票重新激活。
        """
        if self._conn is None:
            return
        try:
            expired = boattickets.expire(sess.userid)
        except Exception:  # noqa: BLE001
            log.exception("船票到期清理失败 user=%s", sess.userid)
            return
        if not expired:
            return
        for rec in expired:
            log.info("船票到期移除 item=%r guid=%s", rec["item_id"], rec["guid"].hex())
        self._push_removed_guids([rec["guid"] for rec in expired])

    def _ticket_anchor(self, sess: PlayerSession, ticket: dict) -> int:
        """票的开始时刻（客户端游戏时钟分钟），见 items.ticket_online_anchor。

        客户端显示剩余用的是 profile 322 的 `dijnfpacgko`（账号累计在线秒
        × 24/60），所以锚点必须落在同一条时间轴上。这里用已落库的
        online_seconds 近似「现在」：最多落后一个心跳（5 秒 = 2 游戏分钟）。
        """
        try:
            online = max(0, int(playerstats.snapshot(sess.userid).get("online_seconds") or 0))
        except Exception:  # noqa: BLE001 - 活动表还没建的临时库按新号处理
            online = 0
        return items.ticket_online_anchor(ticket["item_id"], ticket["remaining_seconds"],
                                          online * 24 // 60)

    def _echo_guid(self, cmd: str, args: bytes) -> bytes | None:
        tpl = self.tpl.get(cmd)
        # 请求 args: count,flag,type=0x0c,guid16,tail
        if tpl and len(args) >= 20 and args[0] == 0x01 and args[2] == 0x0C:
            return replace_guid(tpl, args[3:19])
        return tpl

    def _map_info(self, args: bytes, sess: PlayerSession | None = None) -> bytes | None:
        """1/12：按请求的地图名返回对应地图对象（类型 205）。

        客户端打开**地图选择界面**时会一口气把 15~18 张图全部 1/12 拉
        一遍；进图之后不会再发。这个批量请求就是「玩家正在选图」的信号，
        `_enter_place` 用它区分「主动选图」和「登录自动进图」。
        """
        if sess is not None:
            now = time.time()
            last, count = self._map_list.get(sess.token, (0.0, 0))
            # 同一批请求间隔只有几毫秒；超过 10 秒算新的一批。
            count = count + 1 if now - last < 10.0 else 1
            self._map_list[sess.token] = (now, count)
        name = first_arg_string(args)
        obj = self.tpl.map_object(name)
        if obj is None:
            log.warning("1/12 未知地图 %r，回退到模板", name)
            return self.tpl.get("1/12")
        return obj

    def _enter_place(self, cmd: str, args: bytes, sess: PlayerSession) -> bytes | None:
        """1/14 / 1/17：返回地图实例。

        响应 = 98765 对象头(5B) + 地图对象(205) + 后缀（钓组空位 + 玩家 profile）。
        模板里的地图对象整体替换成请求的地图，profile 替换成当前本地账号。
        """
        base = self.tpl.get(cmd)
        if base is None:
            return None
        name = places.normal_place(first_arg_string(args))
        # 客户端进图只发 1/14（历史日志里从未发过 1/17）：登录后自动
        # 请求的是默认图 level_001_lake，不是玩家上次所在的水域。
        # 每个连接第一次进图时，如果请求的是默认图而账号有记录，就
        # 替换成记录图；之后同一次会话里的 1/14 是玩家主动选图，按
        # 请求值走（这样想回默认图时再选一次即可）。1/17 是官方的
        # “继续”语义，永远优先记录。
        #
        # **主动选图不能替换**：客户端打开地图列表会把 15~18 张图的
        # 1/12 全部拉一遍（进图后不再发），所以最近 120 秒内有过批量
        # 1/12 就说明玩家是点图进来的。以前这种情况会把「选一图」也
        # 当成自动进图替换成记录图——表现就是切到别的图后还在旧图，
        # 钓上来的全是旧图的鱼（用户反馈，日志 18:36:06 / 18:58:41）。
        picked_at, picked_n = self._map_list.get(sess.token, (0.0, 0))
        picked = picked_n >= 3 and time.time() - picked_at < 120.0
        remembered = places.load(sess.userid)
        if remembered and remembered != name:
            first_enter = sess.token in self._place_ready
            if cmd == "1/17":
                log.info("%s 请求 %r，按账号记录进入 %r", cmd, name, remembered)
                name = remembered
            elif cmd == "1/14" and name == DEFAULT_PLACE and first_enter \
                    and not picked:
                log.info("%s 请求 %r，按账号记录进入 %r", cmd, name, remembered)
                name = remembered
            elif cmd == "1/14" and picked:
                log.info("%s 地图界面选图 %r（账号记录 %r），按请求进入",
                         cmd, name, remembered)
        name = admincontrol.destination(sess.userid, name)
        obj = self.tpl.map_object(name)
        tpl_name = template_map_name(base)
        # 后缀偏移按模板里原始地图对象的长度算；obj 已刷新天气计划、
        # 多了一天条目，不能用它的长度。
        tpl_obj = self.tpl.map_object_raw(tpl_name)
        fee = 0 if name == "level_ban" and admincontrol.forced_place(sess.userid) else map_travel.entry_fee(name)
        if obj is None or tpl_obj is None or fee is None:
            raise RpcError("此地图尚无有效的进入配置。")
        entered = travel_state.enter(sess.userid, name, fee)
        if not entered["allowed"]:
            raise RpcError("银币余额不足，无法进入此地图。" if entered["reason"] == "insufficient_funds"
                           else "无法保存此次地图切换，请重试。")
        self._set_session_place(sess, name)
        if entered.get("tour"):
            fishing_tours.equip_rentals(sess.userid, name)
            self._sync_tour_delta(sess, entered["tour"])
            # 回图时 added 可能只有原 GUID 恢复的实例；再推一遍全部租赁
            # 元素，确保客户端有竿的钓组、线的长度等对象。
            self._push_element_refresh(sess, [row["asset_guid"] for row in
                                              tour_state.asset_rows(sess.userid, name)])
            # 进场景后再刷新一次 1506，覆盖地图选择界面缓存的水域访问状态。
            self._schedule_profile_push(sess, 1.0)
        if entered.get("tour_reclaim"):
            # 离图收回：背包里的租赁卡片必须移除，否则还能在别的地图看到。
            self._sync_tour_delta(sess, entered["tour_reclaim"])
        self._place_ready.discard(sess.token)
        self._map_list.pop(sess.token, None)
        if entered["charged"]:
            self._push_wallet(sess)
        # 切图（1/14 选图 / 1/17 继续）：旧地图的咬钩、补鱼、搏鱼状态
        # 必须清空并作废旧 14/14 推送线程，否则会把旧地图的鱼带进新图。
        self._reset_bite_state(sess, "切图 %s" % name)
        # Each entry has its own profile length and trailing scene arrays.
        # Parse that field structurally instead of borrowing the 3/1 size.
        suffix = base[5 + len(tpl_obj):]
        result = base if PLACE_MODE == "base" else base[:5] + obj + suffix
        start, end = tutorial.entry_profile_span(result)
        profile = result[start:end]
        if PLACE_MODE not in ("base", "map"):
            xp = progression.snapshot(sess.userid)
            sess.level = xp["level"]
            premium_until = progression.premium_until(sess.userid)
            profile = build_profile(
                result[start:end], sess.userid, sess.nickname, sess.level,
                balance=accounts.get_money(sess.userid),
                gold=accounts.get_gold(sess.userid),
                trophies=record_state.trophy_count(sess.userid),
                spare_points=skillpoints.available(sess.userid),
                premium_until=premium_until,
                **self._profile_xp_fields(xp),
            )
            profile = self._inject_entitlements(profile, sess, premium_until=premium_until)
            profile = map_travel.inject_profile_ownership(profile, sess.userid)
        self._refresh_vitals_environment(sess)
        sess.vitals_clock_offset = vitals.WORLD_CLOCK_OFFSET
        profile = vitals.inject_profile(profile, vital_state.snapshot(sess.userid),
                                        game_clock_offset=vitals.WORLD_CLOCK_OFFSET)
        # 进图响应会重锚客户端游戏时钟，1506 起点按新的 322 基准写。
        profile = self._tour_profile(profile, sess, reanchor=True)
        result = result[:start] + profile + result[end:]
        return self._fix_place_slots(tutorial.skip_entry_profile(result), sess)

    def _fix_place_slots(self, payload: bytes | None,
                         sess: PlayerSession) -> bytes | None:
        """Restore all saved equipment slots in map entry, including clothes."""
        if not payload:
            return payload
        slots = self._equipment_slot_map(sess)
        overrides = equipment.load_all(sess.userid)
        if 4 not in overrides:
            rod = self._held_rod_guid(sess) or self._inventory_rod(sess)
            if rod is not None:
                slots[4] = rod
            else:
                slots.pop(4, None)
        # 2026-11-15：飞机票装备离图收回、每次进图重新配发新实例，
        # 但进图响应里的槽位仍要剔除租赁 GUID。客户端在场景初始化时按
        # 槽位 guid 找物品对象；4/4 分页/4/5 详情还没下发新实例时，
        # 槽位指向它会让地图加载卡黑屏。
        for slot, guid in list(slots.items()):
            if guid and tour_state.is_rental(sess.userid, bytes(guid)):
                slots.pop(slot, None)
        replacement = self._encode_equipment_slots(slots)
        if payload[:5] != px.enc_object(98765, b""):
            return payload
        lay, pos = items.layouts(), 5
        for field in lay.get(98765)["fields"]:
            end = map_travel._skip_field(lay, 98765, field, payload, pos)
            if field["name"] == "mffkgngcfgb":
                # Fresh login captures use null here; searching for an existing
                # array would leave those clients without their saved clothes.
                return payload[:pos] + replacement + payload[end:]
            pos = end
        raise ValueError("map entry equipment slots are missing")

    def _rig_template(self, guid: bytes | None) -> bytes | None:
        """旧的 800 模板回放（已弃用，仅调试端点保留）。

        官方 17/2 模板来自另一名玩家的会话，里面的组件 guid 和
        ``iaimladeglm``（“从容器移除”数组）都属于那个账号。以前把模板里
        4 个旧 guid 统统替换成请求的竿 guid，等于让客户端把鱼竿从背包删掉，
        鱼竿因此“消失、重登又回来”。装备操作现在走 _rig_action 动态构造。
        """
        tpl = self.tpl.get("17/2")
        if tpl is None or guid is None or len(guid) != 16:
            return tpl
        old_guids = (
            bytes.fromhex("02f00000000000000000000000000000"),
            bytes.fromhex("01f00000000000000000000000000000"),
            bytes.fromhex("03f00000000000000000000000000000"),
            bytes.fromhex("04f00000000000000000000000000000"),
        )
        out = tpl
        for old in old_guids:
            out = out.replace(old, guid)
        return out

    def _save_rig_setting(self, sess: PlayerSession, cmd: str, args: bytes) -> bytes:
        params = parse_typed_args(args)
        if (len(params) != 2 or not isinstance(params[0], bytes) or len(params[0]) != 16
                or type(params[1]) is not int):
            raise RpcError("钓组设置参数无效。")
        rod, value = params
        # The native sender uses the rod's inventory GUID, never a guessed held rod.
        if not self._is_rod_guid(sess, rod) or self._element_for_guid(sess, rod) is None:
            raise RpcError("鱼竿不属于当前账号。")
        field, maximum = {
            "17/12": ("cjdcmkigbce", 2147483647),
            "17/13": ("emcfgollbac", 2147483647),
            "17/14": ("cneblbfjidi", 29),
            "17/15": ("mbkplnbfajf", 49),
        }[cmd]
        if not 0 <= value <= maximum:
            raise RpcError("钓组设置超出允许范围。")
        state = self._load_rig(sess, rod)
        state.setdefault("settings", {})[field] = value
        rigs.save(sess.userid, rod, state)
        if cmd == "17/14":
            # 档位变了：17/9 诊断里的「服务端泄力」必须按新档位重算，
            # 打滑计时也要断段（新档位从下一条上报开始算）。
            rig_st = self._rig_state(sess.userid, rod)
            if isinstance(rig_st, dict):
                rig_st["drag_hint"] = None
                rig_st["brake_slip_at"] = 0.0
        # Client already applied the change. Rebuilding an in-water rig here
        # would interrupt fishing; login/details serialize the saved state.
        return USE_ITEM_OK

    def _load_rig(self, sess: PlayerSession, rod_guid: bytes) -> dict:
        """取竿的钓组状态；第一次操作时按当前下发的元素初始化。

        初始化值直接来自该竿元素（模板原样或已购物品构造结果），这样
        玩家还没动过的部件保持与服务端原本下发的一致。
        """
        state = rigs.load(sess.userid, rod_guid)
        if state is not None:
            state["comps"] = [
                c for c in state.get("comps") or []
                if 0 <= int(c[0]) <= 0xFF and 0 < int(c[2]) < 100000
                and isinstance(c[1], (bytes, bytearray)) and len(c[1]) == 16
            ]
            # 老记录（只有 comps、没有 line/reel）从当前元素补齐，
            # 否则 17/3 卸线/轮时反查不到，会误走“按类别删组件”。
            if not any(k in state for k in ("line", "reel")):
                el = self._element_for_guid(sess, rod_guid)
                parsed = items.read_rig(el) if el else None
                if parsed:
                    for key in ("line", "reel"):
                        state.setdefault(key, parsed.get(key))
                    rigs.save(sess.userid, rod_guid, state)
            return state
        el = self._element_for_guid(sess, rod_guid)
        parsed = items.read_rig(el) if el else None
        if parsed is not None:
            state = parsed
        else:
            def_index = None
            if el is not None:
                try:
                    fields, _end = dtomodel.decode_body(
                        items.layouts(), items.ROD_TYPE, el, 5)
                    def_index = int(fields.get(dtomodel.FIELD_DEF) or 0)
                except Exception:  # noqa: BLE001
                    def_index = None
            default = None
            sid = None
            try:
                row = inventory.find_by_guid(sess.userid, rod_guid)
                sid = row["item_id"] if row is not None else None
            except Exception:  # noqa: BLE001
                sid = None
            if sid:
                default = items.rig_default_for(sid, def_index)
            elif def_index:
                default = items.rig_default(def_index)
            state = {
                "type": (default or {}).get("type") or 0,
                "name": (default or {}).get("name"),
                "comps": [
                    [cls, b"\x00" * 16, pos]
                    for cls, pos in ((default or {}).get("comps") or [])
                ],
            }
        rigs.save(sess.userid, rod_guid, state)
        return state
    def _rod_element(self, sess: PlayerSession, rod_guid: bytes,
                     state: dict | None = None, touch: bool = False) -> bytes | None:
        """竿的当前元素（带钓组状态），用于 800 回执与 4/22 推送。"""
        return self._element_for_guid(sess, rod_guid, touch=touch)

    def _push_held_rod_rig(self, sess: PlayerSession, rod_guid: bytes,
                           delay: float = 0.5) -> None:
        """换手持竿后把该竿的完整钓组推一遍。

        客户端 17/7 只拿到一个 type 158 的“当前钓组”引用，竿的 157
        详情（钓组类型/组件/线/轮）来自背包里的旧对象。如果玩家切到
        另一根竿，客户端会先按旧对象/默认值画钓组面板——那根竿的配件
        看起来就是空的。这里按 rod_rigs 把竿+配件重推（同 guid 幂等，
        时间戳更新后客户端才覆盖）。
        延迟发送时若该竿已入水，_schedule_rig_push 会跳过刷新，避免拿起
        已咬钩的底钓竿或立即抛竿时重建客户端现有钓组。
        """
        if self._conn is None:
            return
        now = time.time()
        last = self._rig_push_guards.get(bytes(rod_guid))
        if last is not None and now - last < 3.0:
            return
        self._rig_push_guards[bytes(rod_guid)] = now
        try:
            state = self._load_rig(sess, rod_guid)
        except Exception:  # noqa: BLE001
            log.exception("换竿后读取钓组失败 guid=%s", rod_guid.hex())
            return
        self._schedule_rig_push(sess, rod_guid, items.rig_guids(state),
                                delay=delay)

    # 工作坊维修（21/x）：21/1 = 每件装备的维修状态，21/2 = 单件部件明细。
    # 客户端的「工作坊」界面**自己列出仓库（背包）里的所有装备**（按类别
    # 分成鱼竿/卷线器），21/1 返回的 505 数组只是按 guid 匹配的状态字典
    # （`ajpanpekmcf.dfjnbgmjpfn`）。所以 21/1 必须覆盖整个背包：早期实现
    # 只列装备槽里的竿/轮，客户端列表里其余装备点进去取不到 505 数据，
    # `RUIWorkshopRepairItemExplorerPanel.ifgjmdchckd` / `RUIRepairFooter.
    # OnInvalidate` 抛 NullReferenceException（只有少数几件能打开、其余
    # 无限转圈）。绝对不能再回放官服抓包里的固定 guid：那些物品被丢弃后
    # 客户端没有对象，同样 NRE。
    REPAIR_CLASSES = {3, 6}  # 3 = 鱼竿，6 = 卷线器

    def _repair_guids(self, sess: PlayerSession) -> list[bytes]:
        """可维修装备候选：**背包里的全部物品**（4/4 下发的 guid 列表）。"""
        page = self._backpack_page(sess)
        out: list[bytes] = []
        if not page or page[0] != 0x06:
            return out
        count = struct.unpack_from("<H", page, 1)[0]
        seen: set[bytes] = set()
        for i in range(count):
            guid = bytes(page[3 + i * 16:3 + (i + 1) * 16])
            if len(guid) == 16 and guid not in seen:
                out.append(guid)
                seen.add(guid)
        return out

    def _repair_list(self, sess: PlayerSession) -> bytes:
        """21/1：`03 03 "144"` + u16 数量 + 505 元素（guid/状况/等级）。"""
        body = []
        for guid in self._repair_guids(sess):
            if self._item_class_of(sess, guid) not in self.REPAIR_CLASSES:
                continue
            cond = wear.owner_condition(sess.userid, guid)
            body.append(items.repair_item_element(
                guid, cond, wear.repair_level(cond)))
        log.info("21/1 返回 %d 件可维修装备", len(body))
        return (b"\x03\x03" + b"144" + struct.pack("<H", len(body))
                + b"".join(body))

    def _repair_parts(self, sess: PlayerSession, args: bytes) -> bytes:
        """21/2：`01 <503>` + 物品 guid + `03 03 "143"` + 504 部件数组。

        504 的部件 guid 必须是客户端当前物品对象里的嵌套子件 guid
        （`items.build_element` 现在按物品 guid 确定性派生），否则客户端
        按 guid 查不到部件对象，维修明细面板直接 NRE。
        """
        params = parse_typed_args(args)
        guid = None
        for value in params:
            if isinstance(value, bytes) and len(value) == 16:
                guid = bytes(value)
        element = self._element_for_guid(sess, guid) if guid else None
        parts = wear.repair_parts(element)
        host_sid = items.element_system_id(element)
        # 断杆报废（用户口径 2026-11-18）：竿坯折断后整根竿不再接受任何
        # 维修或换件——21/2 全部行 restriction=1 且不列替代品，21/4 在
        # `_repair_selection` 里再拒一次。竿没断时竿坯只换不修：杆坯没有
        # 耐久（LIMITS 里是 None），blocked 只影响「维修」按钮。
        retired = (any(p["part"] == "rod.blank" for p in parts)
                   and wear.is_broken(sess.userid, guid, "rod.blank"))
        # 自定义商店鱼竿没有 BOM/变体定义，杆坯行锁死（2026-11-18 用户口径：
        # 只有竿坯显示「无法修理的零件」，导环和手柄照常可修）。
        custom_rod = items.is_custom_shop_rod(host_sid)
        chunks = []
        for p in parts:
            row_locked = retired or (custom_rod and p["part"] == "rod.blank")
            blocked = p["part"] in wear.NON_REPAIRABLE_PARTS or row_locked
            swappable = not row_locked
            silver = 0 if blocked else repair_price(p["cond"], first=True)
            installed = p.get("system_id")
            choices: list[dict] = []
            if installed and not row_locked:
                if not blocked:
                    # 第一项永远是已安装件（维修价），客户端默认选中它。
                    # 满耐久时维修价是 0，但客户端把「两个价格都 <=0」的条目
                    # 显示成「在库房没有」（kDlg_Shop_OutOfStock，反编译
                    # RUIRepairItemPartCell.OnInvalidate 确认）。给 1 分象征价
                    # 让界面正常；实收仍按 0（_repair_submit 的 display/charge 分离）。
                    shown = silver if silver else 1
                    choices.append({"system_id": installed,
                                    "work_silver": REPAIR_WORK_CENTS if silver else 0,
                                    "part_silver": shown,
                                    "part_gold": repair_gold(shown),
                                    "hours": REPAIR_PART_HOURS})
                info = items.item_definition(installed)
                part_class = int(info[1]) if info is not None else None
                if part_class is not None and swappable:
                    # 其余条目是工作坊换件的替代型号：客户端
                    # 「选择替代品（有 N 种可选的变体）」的 N 就是条数。
                    # `part_candidates` 同时补上 BOM 原厂件（客户端会把它
                    # 渲染成「原件」卡片；507 里没有就显示「在库房没有」）。
                    # 竿坯（类别 36）也走这里：只列自定义通用杆胚 + 原厂件。
                    for alt in items.part_candidates(host_sid or "", part_class,
                                                     installed):
                        total = REPAIR_WORK_CENTS + items.part_price_cents(
                            alt, part_class)
                        choices.append({"system_id": alt,
                                        "work_silver": REPAIR_WORK_CENTS,
                                        "part_silver": total,
                                        "part_gold": items.part_gold(alt, total),
                                        "hours": REPAIR_PART_HOURS})
            chunks.append(items.repair_part_element(
                p["guid"], p["cond"], p["level"],
                silver_cents=0, gold=0,
                # poolccanfhd.fopghcfbnnb 是「整行锁死」开关（2026-11-18 实机
                # 确认）：1 = 客户端显示「无法修理的零件」，连「更改」按钮都
                # 不出现。断杆报废锁整根竿；自定义商店鱼竿只锁竿坯行
                # （导环/手柄照常可修）；竿完好时杆坯行必须是 0 才能换杆胚，
                # 靠 silver=0 + 不列已安装件保证它只能换不能修。
                restriction=1 if row_locked else 0,
                system_id=None if row_locked else installed,
                part_silver=silver, part_gold=repair_gold(silver),
                work_cents=REPAIR_WORK_CENTS if silver else 0,
                replacements=choices))
        body = b"".join(chunks)
        log.info("21/2 %s 返回 %d 个部件",
                 guid.hex() if guid else "-", len(parts))
        return (b"\x01" + struct.pack("<I", items.REPAIR_ORDER_TYPE)
                + (guid if guid else b"\x00" * 16)
                + b"\x03\x03" + b"143" + struct.pack("<H", len(parts)) + body)

    def _repair_selection(self, sess: PlayerSession, args: bytes):
        """Read native part-class/name rows and split repairs from replacements.

        同型号（或空 systemId）= 维修；不同型号 = 工作坊更换配件，必须是
        当前装备该品类 21/2 列表里给出的替代件（服务端再校验一次，客户端
        不能凭订单行装上任意型号）。返回 ``(order, element, repairs, swaps)``，
        ``swaps`` 是 ``[(部件 dict, 新 systemId)]``。
        """
        try:
            order = repair_protocol.parse_order(args)
        except ValueError:
            raise RpcError("维修订单格式无效，请重新打开维修站。") from None
        item = order.item_guid
        if (item not in self._repair_guids(sess)
                or self._item_class_of(sess, item) not in self.REPAIR_CLASSES):
            raise RpcError("该装备不存在或不属于当前账号。")
        element = self._element_for_guid(sess, item)
        parts = wear.repair_parts(element)
        host_sid = items.element_system_id(element)
        # 断杆报废（用户口径 2026-11-18）：竿坯折断后整根竿不接受任何维修
        # 或换件，只能丢弃换新竿。21/2 已把全部行锁成 restriction=1，这里
        # 是服务端最终校验（客户端可以伪造订单行）。
        if (any(p["part"] == "rod.blank" for p in parts)
                and wear.is_broken(sess.userid, item, "rod.blank")):
            raise RpcError("鱼竿已折断，无法维修或更换零件。")
        # 自定义商店鱼竿没有 BOM/变体定义：只禁竿坯，导环/手柄照常可修
        # （2026-11-18 用户口径）。
        custom_rod = items.is_custom_shop_rod(host_sid)
        # 订单行只带品类，同一品类在 DTO 里只有一个槽位（竿 3 件/轮 6 件）。
        by_class: dict[int, dict] = {}
        for part in parts:
            info = items.item_definition(part["system_id"]) if part["system_id"] else None
            if info is not None:
                by_class.setdefault(int(info[1]), part)
        repairs: list[dict] = []
        swaps: list[tuple[dict, str]] = []
        seen_repairs: set[str] = set()
        seen_swaps: set[str] = set()
        for row in order.rows:
            part = by_class.get(int(row.part_class))
            if part is None:
                raise RpcError("维修零件与当前装备不匹配，请重新选择。")
            if custom_rod and part["part"] == "rod.blank":
                raise RpcError("该钓竿的竿坯不支持维修或更换。")
            installed = part.get("system_id") or ""
            wanted = row.system_id or ""
            if not wanted or wanted.lower() == installed.lower():
                # 同型号/空 systemId = 维修。杆坯只换不修（NON_REPAIRABLE）。
                if part["part"] in wear.NON_REPAIRABLE_PARTS:
                    raise RpcError("杆胚不允许维修，只能更换。")
                if part["part"] in seen_swaps:
                    raise RpcError("同一零件不能同时维修和更换。")
                if part["part"] not in seen_repairs:
                    repairs.append(part)
                    seen_repairs.add(part["part"])
                continue
            info = items.item_definition(wanted)
            if info is None or int(info[1]) != int(row.part_class):
                raise RpcError("该零件没有可用的替代型号，请重新选择。")
            # 必须与 21/2 用同一份候选（含 BOM 原厂件），否则客户端点
            # 「原件」换回原厂件时会被这里判成不匹配并弹内部错误。
            allowed = items.part_candidates(host_sid or "", int(row.part_class),
                                            installed)
            if wanted not in allowed:
                raise RpcError("该替代零件与当前装备不匹配，请重新选择。")
            if part["part"] in seen_repairs:
                raise RpcError("同一零件不能同时维修和更换。")
            if part["part"] not in seen_swaps:
                swaps.append((part, wanted))
                seen_swaps.add(part["part"])
        return order, element, repairs, swaps

    @baitinventory.serialized()
    def _repair_preview(self, sess: PlayerSession, args: bytes) -> bytes:
        """21/3 returns the selected repairs/replacements without payment."""
        _order, element, repairs, swaps = self._repair_selection(sess, args)
        try:
            preview = wear.preview_repair(element, [p["part"] for p in repairs])
            if swaps:
                preview = items.apply_part_overrides(
                    preview, {p["part"]: sid for p, sid in swaps}) or preview
            return preview
        except (TypeError, ValueError):
            raise RpcError("维修预览生成失败，请重新打开维修站。") from None

    @baitinventory.serialized()
    def _repair_submit(self, sess: PlayerSession, args: bytes) -> bytes:
        """21/4 pays in silver (flag=false) or gold (flag=true).

        The native footer sends both buttons through the same RPC. The Int64
        is its displayed total, not stock/quantity; actual fees are calculated
        from current server-side wear. Both replies are bare item objects.
        订单行同时支持「维修」与「更换配件」；换件会写入 item_part_override，
        之后所有元素下发都由 `items.apply_part_overrides` 换成新型号。
        """
        order, _element, repairs, swaps = self._repair_selection(sess, args)
        if not repairs and not swaps:
            raise RpcError("请先选择需要维修或更换的零件。")
        if order.amount < 0:
            raise RpcError("维修报价无效，请重新选择零件后再支付。")
        # 满耐久维修行不收费（与旧行为一致）；但 21/2 里它带 1 分象征价
        # （避免客户端显示「在库房没有」），所以校验用显示价、扣款用实价。
        picked = [p for p in repairs if repair_price(p["cond"], first=True)]
        shown_lines = [(repair_price(p["cond"], first=True) or 1) for p in repairs]
        charge_lines = [repair_price(p["cond"], first=True) for p in picked]
        swap_lines: list[int] = []
        swap_golds: list[int] = []
        for part, sid in swaps:
            if order.use_gold and not items.part_accepts_gold(sid):
                raise RpcError("所选零件仅支持银币购买，请改用银币支付。")
            info = items.item_definition(part["system_id"]) if part["system_id"] else None
            part_class = int(info[1]) if info is not None else 0
            total = REPAIR_WORK_CENTS + items.part_price_cents(sid, part_class)
            swap_lines.append(total)
            # 逐行金币价：自定义件按件定价，其余按 100 银 = 1 金折算。
            swap_golds.append(items.part_gold(sid, total))
        shown_total = sum(shown_lines) + sum(swap_lines)
        charge_total = sum(charge_lines) + sum(swap_lines)
        shown_gold = (sum(repair_gold(cents) for cents in shown_lines)
                      + sum(swap_golds))
        charge_gold = (sum(repair_gold(cents) for cents in charge_lines)
                       + sum(swap_golds))
        # A stale quote must never silently charge more than the button showed.
        # A completed request may be replayed with its old total: no work or
        # money remains in that case, so return the current repaired object.
        # 用 charge_total 判断「是否还有要收费的行」：重复提交已修好的旧订单
        # 时实收为 0，不能拿旧金额去和 1 分象征价比较。
        if charge_total:
            quoted = shown_gold if order.use_gold else shown_total
            # 金币按钮的「共计」是各行折算后累加；个别版本按整单折算，两种都收。
            if order.amount != quoted and not (
                    order.use_gold and order.amount == repair_gold(shown_total)):
                raise RpcError("维修报价已变化，请重新选择零件后再支付。")
        if not charge_total:
            fixed = self._element_for_guid(sess, order.item_guid, touch=True)
            if not fixed:
                raise RpcError("维修后的装备刷新失败，请重新打开背包。")
            return fixed
        repair_parts = [p["part"] for p in picked]
        swap_map = {p["part"]: sid for p, sid in swaps}
        if swap_map:
            paid = wear.repair_and_swap_paid(
                sess.userid, order.item_guid, repair_parts, swap_map,
                silver_cents=charge_total, gold=charge_gold,
                use_gold=order.use_gold)
        else:
            paid = wear.repair_paid(
                sess.userid, order.item_guid, repair_parts,
                silver_cents=charge_total, gold=charge_gold,
                use_gold=order.use_gold)
        if not paid:
            raise RpcError("金币不足，无法维修。" if order.use_gold else "银币不足，无法维修。")
        self._push_wallet(sess)
        fixed = self._element_for_guid(sess, order.item_guid, touch=True)
        if not fixed:
            raise RpcError("维修后的装备刷新失败，请重新打开背包。")
        log.info("21/4 维修 %s 部件 %d 个 换件 %d 个 费用 %d 分 / %d 金 币种 %s",
                 order.item_guid.hex(), len(repair_parts), len(swap_map),
                 charge_total, charge_gold,
                 "gold" if order.use_gold else "money")
        # Rebuild delayed refreshes from current state rather than replaying a
        # repaired snapshot after later wear or a subsequent inventory change.
        key = (sess.userid, order.item_guid)
        now = time.time()
        if self._conn is not None and now - self._repair_push_at.get(key, 0.0) > 2.0:
            self._repair_push_at[key] = now
            self._push_element_refresh(sess, [order.item_guid])
        return fixed

    def _equipment_slot_map(self, sess: PlayerSession) -> dict[int, bytes]:
        """Saved native slots with valid starter clothing as defaults.

        Slots 5..10 are apparel, not backpack containers. Avoid looking up
        complete elements here: their clothing parent uses this same map.
        """
        tpl = self.tpl.get("11/1") or b""
        slots = {}
        if tpl[:4] == b"\x03\x02\x36\x35" and len(tpl) >= 6:
            pos = 6
            for _ in range(struct.unpack_from("<H", tpl, 4)[0]):
                if tpl[pos:pos + 5] != b"\x01\x88\x00\x00\x00" or pos + 23 > len(tpl):
                    break
                slots[struct.unpack_from("<H", tpl, pos + 5)[0]] = tpl[pos + 7:pos + 23]
                pos += 23
        for slot, guid in equipment.load_all(sess.userid).items():
            if guid is None:
                slots.pop(slot, None)
            else:
                slots[slot] = bytes(guid)
        dropped = inventory.discarded_guids(sess.userid)
        for slot, category in items.CLOTHING_SLOT_CLASSES.items():
            guid = slots.get(slot)
            if guid is None:
                continue
            row = inventory.find_by_guid(sess.userid, guid)
            exists = (int(row["count"] or 0) > 0 if row is not None
                      else guid not in dropped and guid in self._backpack_template_map())
            if not exists or self._item_class_of(sess, guid) != category:
                slots.pop(slot, None)
        return slots

    @staticmethod
    def _encode_equipment_slots(slots: dict[int, bytes]) -> bytes:
        body = b"".join(b"\x01" + struct.pack("<IH", 136, slot) + guid
                        for slot, guid in sorted(slots.items()))
        return b"\x03\x02\x36\x35" + struct.pack("<H", len(slots)) + body

    def _equipment_slots(self, sess: PlayerSession) -> bytes:
        """11/1 uses the clothing choices also used by item queries and entry."""
        return self._encode_equipment_slots(self._equipment_slot_map(sess))

    def _refresh_clothing(self, sess: PlayerSession, guids) -> None:
        """Refresh both sides of a swap without deleting either garment."""
        guids = sorted({bytes(guid) for guid in guids if guid is not None})
        if not guids or self._conn is None:
            return
        elements = [el for guid in guids
                    if (el := self._element_for_guid(sess, guid, touch=True)) is not None]
        if elements:
            try:
                self._conn.push(4, 22, items.PUSH_HEAD + struct.pack("<H", len(elements))
                                + b"".join(elements) + items.PUSH_TAIL)
            except Exception:
                log.exception("服装状态即时同步失败 userid=%s", sess.userid)
        self._push_element_refresh(sess, guids)

    @baitinventory.serialized()
    def _equip_slot(self, sess: PlayerSession, cmd: str, args: bytes) -> bytes | None:
        """11/2 装入装备槽、11/3 卸下装备槽。

        请求/响应都是网络类型 136（bhcpmfooikh）：
        `01 <u32 136> <u16 槽位> <16 字节 guid>`；11/1 是这种元素的数组。
        官服抓包实测槽位 4 装的是**鱼竿**（11/2 五次都是竿 guid，11/3 只有
        槽位号）。卷线器在竿上的装卸走 17/2 / 17/3（类别 6），和这里无关。
        """
        params = parse_typed_args(args)
        slot = params[0] if params and isinstance(params[0], int) else 0
        item_guid = (params[1] if len(params) >= 2 and isinstance(params[1], bytes)
                     else None)

        def response(guid: bytes | None) -> bytes:
            # 官服回执是裸对象（23 字节）：01 + u32 136 + u16 槽位 + guid。
            # 漏掉开头的 01，客户端会把 0x88 当 typed value 类型标签，抛
            # `NotImplementedException: Not implemented 136` 并断开重连。
            return (b"\x01" + struct.pack("<I", 136) + struct.pack("<H", slot)
                    + (guid if guid is not None else b"\x00" * 16))

        if type(slot) is not int or not 0 <= slot <= 65535:
            raise RpcError("装备槽位无效。")
        clothing_class = items.CLOTHING_SLOT_CLASSES.get(slot)
        previous = self._equipment_slot_map(sess).get(slot) if clothing_class is not None else None
        if cmd == "11/3":
            equipment.set_slot(sess.userid, slot, None)
            if clothing_class is not None:
                self._refresh_clothing(sess, [previous])
            log.info("11/3 卸下装备槽 slot=%s", slot)
            return response(None)
        if item_guid is None:
            log.info("11/2 装备槽 slot=%s 没有 guid，忽略", slot)
            return response(None)
        category = self._item_class_of(sess, item_guid)
        if clothing_class is not None or category in items.CLOTHING_CLASSES:
            element = self._element_for_guid(sess, item_guid)
            if element is None or category != clothing_class:
                raise RpcError("此服装不属于当前账号或不能装备到这个位置。")
            equipment.set_slot(sess.userid, slot, item_guid)
            if previous != item_guid:
                self._refresh_clothing(sess, [previous, item_guid])
            return response(item_guid)
        if slot == 4 and self._element_for_guid(sess, item_guid) is None:
            # 槽 4 是鱼竿。客户端内存里可能还留着 3/30 旧模板创建的幽灵竿
            # （tele_10012_tl16，guid 不在 4/4/库存里），把它装到手上会让
            # 原来那根竿的配件全部“消失”。这里不记录幽灵竿，回真实手持竿。
            real = self._held_rod_guid(sess) or self._inventory_rod(sess)
            log.warning("11/2 槽 4 的竿 %s 不在账号物品里，改用 %s",
                        item_guid.hex(), real.hex() if real else "空")
            return response(real)
        # 换手持竿前先记住槽 4 原来装的是哪根：卸下再装回同一根竿
        # （11/3 -> 11/2）时鱼还在钩上，补推 14/14 会被客户端回状态 6，
        # 并把已经建好的鱼实体重置（鱼不动）。只有真的换了竿才补推。
        prev_slot4 = equipment.load_all(sess.userid).get(4)
        equipment.set_slot(sess.userid, slot, item_guid)
        # 竿可能被拖到任意快捷栏槽位（实测 1/2/3/4 都出现过），只要
        # 装的是鱼竿就记为“最近选择”；11/3 卸槽不会清掉它。
        if self._is_rod_guid(sess, item_guid):
            equipment.remember_rod(sess.userid, item_guid)
            if slot == 4:
                # 换手持竿：客户端需要这根竿的完整 rig（类型+组件+线/轮），
                # 否则它沿用背包里的旧对象，面板上的配件看起来是空的。
                self._push_held_rod_rig(sess, item_guid)
                # 这根竿钩上可能已经有鱼在等（非手持竿咬钩时客户端回了
                # 状态 6、没建鱼）。切到它时补推同一条鱼，多杆才能都上鱼。
                # 装回**同一根**竿不算换竿：鱼已经建好，补推只会被拒。
                if prev_slot4 is None or bytes(prev_slot4) != bytes(item_guid):
                    self._maybe_repush_rod_bite(sess, item_guid,
                                                allow_rebind=True)
        log.info("11/2 装备槽 slot=%s guid=%s", slot, item_guid.hex())
        return response(item_guid)

    def _resolve_rod(self, sess: PlayerSession, guid: bytes | None) -> bytes | None:
        """把请求里的 guid 解析成竿 guid。

        17/2/17/3/17/1 的第一个 guid 都是竿；17/4（卸卷线器）官服实际传的
        可能是卷线器本身，这时按“配件归属”反查它装在哪根竿上。
        """
        if guid is None:
            return None
        if (bytes(guid) in inventory.discarded_guids(sess.userid)
                and inventory.find_by_guid(sess.userid, guid) is None):
            return None
        el = self._element_for_guid(sess, guid)
        if el is not None and items.is_rod(el):
            return bytes(guid)
        owner = self._rig_owners(sess).get(bytes(guid))
        if owner is not None:
            return owner
        return None

    def _rig_elements(self, sess: PlayerSession, rod_guid: bytes,
                      affected=None, extra_rods=None) -> list[bytes]:
        """构造钓组回执/推送的元素列表：先配件，后竿（官服同序）。

        官服 17/2 回执的 pbhkmflbgfb = [配件物品, 竿]，配件元素的
        `odflendafcg` 指向竿。客户端 eegjkjenhoe.eiihgcpdpbb 收到后
        更新这两类对象，钓组面板才会在线重建。

        ``extra_rods`` 是本次操作里被连带改动（摘掉了同一件配件）的其它
        竿。它们必须一起下发，否则客户端内存里那些竿的组件数组还留着
        旧配件，界面上会出现同一件配件挂在两根竿上的假象。
        """
        owners = self._rig_owners(sess)
        out: list[bytes] = []
        zero = b"\x00" * 16
        for guid in affected or ():
            if guid == rod_guid or guid == zero:
                continue
            el = self._element_for_guid(sess, guid, touch=True, owners=owners)
            if el is not None:
                out.append(el)
        rod_el = self._element_for_guid(sess, rod_guid, touch=True, owners=owners)
        if rod_el is not None:
            out.append(rod_el)
        for extra in extra_rods or ():
            extra = bytes(extra)
            if extra == rod_guid or extra == zero:
                continue
            el = self._element_for_guid(sess, extra, touch=True, owners=owners)
            if el is not None and el not in out:
                out.append(el)
        return out

    def _rig_hook(self, sess: PlayerSession,
                  rod_guid: bytes) -> tuple[bytes | None, float | None]:
        """钓组里钩的 guid 和它元素上的强度 `nlmnpekipjc`(kg)。

        强度用来把 14/14 的 `odbiihjlfop`（鱼的力量，单位克）压在钩的承受
        范围以内：按重量直算 50 kg 绿鲤会得到 ~100000，远超普通钩的
        几公斤强度，客户端物理每帧判定超限 → 鱼一挣扎就滑口（脱钩）。

        **两种钩都要认**（2026-10-31）：
        * 钓组组件里的独立钩（类别 12）；
        * **路亚/手杆拟饵自带的三本钩**（类别 17 拟饵元素里的
          `gpoaffnjbdo` 数组，不在 comps 里）。

        只认类别 12 时，路亚钓组的钩 guid 是 None，14/14 的
        `cakmkehfkfk` 会沿用官服模板里别人的钩 → 客户端找不到“鱼咬住的
        钩”，每推一次就立刻回 14/12 状态 5（空钩），表现为路亚永远不上鱼。
        """
        hook = None
        strength = None
        try:
            state = self._load_rig(sess, rod_guid)
            comps = state.get("comps") or []
            rig_type = int(state.get("type") or 0)

            def _usable(comp) -> bool:
                return (int(comp[0]) == 12
                        and isinstance(comp[1], (bytes, bytearray))
                        and len(comp[1]) == 16 and any(comp[1]))

            def _arm_slot(comp) -> bool:
                return len(comp) > 2 and 1001 <= int(comp[2]) <= 1012

            def _visible(comp) -> bool:
                return (len(comp) < 3
                        or items.bait_slot_visible(rig_type, comp[2]))

            # 主钩优先级：250 主钩 → 主轴（非辅助钩槽位）拟饵自带钩 →
            # 第一个类别 12（旧兜底）。
            # * 海钓钓组的 comps 里辅助钩 1001/1005/1009 排在主钩 250 之前，
            #   直接取「第一个类别 12」会把 14/14 的 `cakmkehfkfk` 指到某个
            #   串钩上。250 是客户端钓组图上的主钩位（淡水浮漂/底钓同样）。
            # * Jig 钓组（rig 51/52）没有 250：主轴上是 jhead（自带钩）+
            #   软饵/鱼片，1001/1005/1009 只是串钩，不能当主钩。
            # 切换钓组类型后旧类型槽位在客户端隐藏，它们上面的钩也不能
            # 再作为 14/14 的咬钩钩（否则客户端找不到鱼咬住的钩）。
            for comp in comps:
                if _usable(comp) and int(comp[2]) == 250:
                    hook = bytes(comp[1])
                    break
            if hook is None:
                # 主轴拟饵优先，再辅助钩串上的拟饵：海钓的 GummiMakk 这类
                # **自带钩软饵**可以直接挂在 1002-1004/1006-1008/1010-1012
                # 饵槽上，1001/1005/1009 串钩位不放独立钩（2026-11-18 用户
                # 口径）。以前这里排除 `_arm_slot`，这种钓组的 `_rig_hook`
                # 返回 None，14/14 的 `cakmkehfkfk` 是别人的钩，客户端立刻
                # 回 14/12 状态 5（空钩）→ GummiMakk 永远不上鱼。
                for arm_pass in (False, True):
                    for comp in comps:
                        if (int(comp[0]) != items.LURE_CLASS
                                or not isinstance(comp[1], (bytes, bytearray))
                                or len(comp[1]) != 16 or not any(comp[1])):
                            continue
                        if bool(_arm_slot(comp)) != arm_pass or not _visible(comp):
                            continue
                        native = items.lure_hooks_in_element(
                            self._element_for_guid(sess, bytes(comp[1])))
                        if native:
                            hook = native[0]["guid"]
                            strength = float(native[0]["kg"])
                            break
                    if hook is not None:
                        break
            if hook is None:
                for comp in comps:
                    if _usable(comp) and _visible(comp):
                        hook = bytes(comp[1])
                        break
            if hook is not None and strength is None:
                el = self._element_for_guid(sess, hook)
                if el:
                    tid = struct.unpack_from("<I", el, 1)[0]
                    fields, _e = dtomodel.decode_body(
                        items.layouts(), tid, el, 5)
                    value = fields.get("nlmnpekipjc")
                    if isinstance(value, (int, float)) and value > 0:
                        strength = float(value)
        except Exception:  # noqa: BLE001
            log.exception("读取钓组钩强度失败")
        return hook, strength

    def _system_id_of(self, sess: PlayerSession, guid: bytes) -> str | None:
        """物品 guid -> 定义 systemId（已购物品查表，模板物品解元素）。"""
        row = inventory.find_by_guid(sess.userid, guid)
        if row is not None:
            return row["item_id"]
        el = self._element_for_guid(sess, guid)
        if el is None or len(el) < 5 or el[0] != 0x01:
            return None
        tid = struct.unpack_from("<I", el, 1)[0]
        try:
            fields, _end = dtomodel.decode_body(items.layouts(), tid, el, 5)
        except Exception:  # noqa: BLE001
            return None
        return items.def_index_map().get(int(fields.get(dtomodel.FIELD_DEF) or 0))

    def _rig_bait(self, sess: PlayerSession, rod_guid: bytes) -> str | None:
        """钓组里真正挂的饵（拟饵优先，其次鱼饵）的 systemId。

        鱼护详情里的「鱼饵」一栏来自鱼对象自己的 `jnbeeajgopa`。官服模板
        那条鱼是官服玩家用蚯蚓（worm_01）钓的，服务端必须换成玩家实际
        用的那只饵——否则拿 Blast Funky 深潜米诺钓上来的鱼，鱼护详情里
        也写着“蚯蚓”。
        """
        try:
            state = self._load_rig(sess, rod_guid)
        except Exception:  # noqa: BLE001
            log.exception("读取钓组饵失败")
            return None
        comps = state.get("comps") or []
        rig_type = int(state.get("type") or 0)
        # 路亚钓组的“饵”就是拟饵（类别 17）；手杆/浮漂是鱼饵（类别 27）。
        # 切类型后旧类型槽位在客户端不显示，鱼护详情也不能再写那只饵。
        for want in (items.LURE_CLASS, BAIT_CLASS):
            for comp in comps:
                if len(comp) < 3 or int(comp[0]) != want:
                    continue
                if not items.bait_slot_visible(rig_type, comp[2]):
                    continue
                guid = comp[1]
                if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
                    continue
                sid = self._system_id_of(sess, bytes(guid))
                if sid:
                    return sid
        return None

    def _item_count_of(self, sess: PlayerSession, guid: bytes) -> int | None:
        """物品当前数量（鱼饵/食品这类可堆叠物品）。

        来源优先级：已购物品的 `inventory.count` → 模板物品被吃过后
        记在 `template_count` 的剩余数量 → 模板元素自带的数量。
        没有数量字段的物品（装备/鱼竿）返回 None。
        """
        row = inventory.find_by_guid(sess.userid, guid)
        if row is not None:
            return int(row["count"] or 0)
        left = inventory.template_count(sess.userid, guid)
        if left is not None:
            return int(left)
        el = self._backpack_template_map().get(bytes(guid))
        if el is None:
            return None
        return items.element_count(el)

    @baitinventory.serialized()
    def _consume_bait(self, sess: PlayerSession,
                      rod: bytes | None = None) -> None:
        """上鱼后扣 1 个鱼饵（类别 27；路亚拟饵 17 不消耗）。

        浮漂/飞德钓组有两个鱼饵槽（350/351），**钩上挂着几个饵就每个
        都扣 1 个**（用户要求）；同一个 guid 被多个槽引用时只扣一次。

        饵的数量就是物品 DTO 的 `ljnnpokapig`：

        * 已购鱼饵在 `inventory.count` 里扣，扣到 0 由 consume 删除；
        * 模板背包鱼饵（官服初始套装的红虫/蚯蚓/面包）记在
          `template_count`，扣到 0 时记入 discarded，4/4 不再下发。

        扣完推 4/22 刷新卡片数字；用完则从钓组摘掉、推 4/21 移除物品，
        再重推鱼竿让客户端重建钓组（避免钩上挂着 0 个的饵）。

        `rod` 传 14/4 请求里的竿 guid：多杆时只能扣**上鱼那根竿**的饵，
        不能总扣最近抛竿/手持的那根。
        """
        if not (isinstance(rod, (bytes, bytearray)) and len(rod) == 16):
            rod = self._last_rig or self._held_rod_guid(sess)
        if not isinstance(rod, (bytes, bytearray)) or len(rod) != 16:
            return
        rod = bytes(rod)
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            log.exception("上鱼扣饵：读取钓组失败")
            return
        baits: list[tuple[bytes, str]] = []
        rig_type = int(state.get("type") or 0)
        for comp in state.get("comps") or []:
            if len(comp) < 3 or int(comp[0]) != BAIT_CLASS:
                continue
            # 切钓组类型后旧类型槽位在客户端被隐藏，不能再扣那只饵。
            if not items.bait_slot_visible(rig_type, comp[2]):
                continue
            guid = comp[1]
            if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
                continue
            guid = bytes(guid)
            if any(guid == seen for seen, _sid in baits):
                continue
            left = self._item_count_of(sess, guid)
            if left is not None and left <= 0:
                continue
            sid = self._system_id_of(sess, guid)
            if not sid:
                continue
            baits.append((guid, sid))
        if not baits:
            log.info("上鱼扣饵：钓组上没有可用的鱼饵（拟饵不消耗）")
            return
        refresh: list[bytes] = []
        removed: list[bytes] = []
        for bait_guid, bait_sid in baits:
            cur = self._item_count_of(sess, bait_guid)
            if cur is None:
                log.info("上鱼扣饵：%s 查不到数量，跳过", bait_sid)
                continue
            row = inventory.find_by_guid(sess.userid, bait_guid)
            if row is not None and int(row["count"] or 0) > 1:
                # 旧数据：钓组上直接挂着整堆（拆分改造前的记录），
                # 直接扣它，扣到 0 就摘饵。
                left = int(inventory.consume(sess.userid, bait_guid, 1) or 0)
            elif row is not None:
                # 官服是**自动上饵**：钓组上挂着的那颗只是“当前这颗”，
                # 每上一条鱼从背包的备货里扣 1 颗补上，所以钩上永远有饵，
                # 直到备货也用完。旧实现直接扣钓组上这颗（拆分后 count=1），
                # 一上鱼就变 0 → 摘饵 → 客户端显示空钩，用户看到“不会自动上饵”。
                spare = self._spare_bait_stack(sess, bait_sid, bait_guid)
                if spare is not None:
                    kind, spare_guid = spare
                    if kind == "inv":
                        left = int(inventory.consume(sess.userid, spare_guid, 1) or 0)
                    else:
                        # 模板备货：扣 template_count，扣到 0 记 discarded
                        left = max(0, int(self._item_count_of(sess, spare_guid) or 0) - 1)
                        inventory.set_template_count(sess.userid, spare_guid, left)
                        if left <= 0:
                            inventory.discard_template(sess.userid, spare_guid)
                    log.info("上鱼扣饵：%s 从备货 %s 扣 1（剩 %d），钓组上的那颗保留",
                             bait_sid, spare_guid.hex(), left)
                    if left > 0:
                        refresh.append(spare_guid)
                    else:
                        removed.append(spare_guid)
                    continue
                # 没有备货了：吃掉钓组上这颗，钩上从此空着。
                left = int(inventory.consume(sess.userid, bait_guid, 1) or 0)
            else:
                left = max(0, int(cur) - 1)
                inventory.set_template_count(sess.userid, bait_guid, left)
                if left <= 0:
                    # 模板饵用完：4/1 少一格、4/4 不再下发（重登不复活）。
                    inventory.discard_template(sess.userid, bait_guid)
            log.info("上鱼扣饵：%s ×%d（%s）", bait_sid, left,
                     "已购" if row is not None else "模板")
            if left > 0:
                refresh.append(bait_guid)
                continue
            # 用完：摘饵 + 让背包卡片消失
            try:
                rigs.release(sess.userid, bait_guid)
            except Exception:  # noqa: BLE001
                log.exception("上鱼扣饵：从钓组摘掉空饵失败")
            removed.append(bait_guid)
        if refresh:
            self._push_element_refresh(sess, refresh)
        if removed:
            self._push_removed_guids(removed)
            # 重推鱼竿（客户端重建钓组，钩上不留空饵）。
            self._push_element_refresh(sess, [rod])

    def push_rod_pod_alarms(self, sess: PlayerSession,
                            override: dict | None = None) -> int:
        """调试：把账号所有杆架物品的元素（带信号器数组）推 4/22。

        走的是 4/22 而不是 4/5，所以数组名/元素编码写错时只影响这一次
        推送（客户端断线重连即可恢复），不会把登录卡死。返回推送件数。
        """
        if self._conn is None:
            return 0
        pushed = 0
        for row in inventory.list_items(sess.userid):
            sid = str(row["item_id"])
            info = items.item_definition(sid)
            if info is None or int(info[1]) != items.ROD_POD_CLASS:
                continue
            guid = bytes(row["guid"])
            el = self._element_for_guid(sess, guid, touch=True)
            fixed = items.apply_rod_pod_alarms(el, override)
            if not fixed:
                continue
            payload = (items.PUSH_HEAD + struct.pack("<H", 1)
                       + fixed + items.PUSH_TAIL)
            try:
                self._conn.push(4, 22, payload)
                pushed += 1
                log.info("杆架信号器调试推送 %s guid=%s（%d 字节，%s）",
                         sid, guid.hex()[:8], len(payload),
                         (override or {}).get("array_name") or "auto")
            except Exception:  # noqa: BLE001
                log.exception("杆架信号器调试推送失败 guid=%s", guid.hex())
        return pushed

    def _consume_pva(self, sess: PlayerSession,
                     rod: bytes | None = None) -> None:
        """收杆消耗 1 个 PVA 棒（类别 30，底杆打窝用的水溶棒）。

        用户口径：PVA 棒挂上后**收杆就减 1**，与这一杆有没有上鱼无关。
        以前只有 `_consume_bait` 扣类别 27 的鱼饵，PVA 棒永远不消耗。

        扣法与鱼饵一致：钓组上那颗是“当前这颗”，优先从背包备货扣
        （钓组上保留，下次还能抛）；没有备货才吃钓组上那颗。扣到 0
        从钓组摘掉并推 4/21（卡片消失），再重推鱼竿让客户端重建钓组。
        """
        if not (isinstance(rod, (bytes, bytearray)) and len(rod) == 16):
            rod = self._last_rig or self._held_rod_guid(sess)
        if not isinstance(rod, (bytes, bytearray)) or len(rod) != 16:
            return
        rod = bytes(rod)
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            log.exception("收杆扣 PVA 棒：读取钓组失败")
            return
        sticks: list[tuple[bytes, str]] = []
        for comp in state.get("comps") or []:
            if len(comp) < 2 or int(comp[0]) != items.PVA_STICK_CLASS:
                continue
            guid = comp[1]
            if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
                continue
            guid = bytes(guid)
            if any(guid == seen for seen, _sid in sticks):
                continue
            sid = self._system_id_of(sess, guid)
            if not sid:
                continue
            sticks.append((guid, sid))
        if not sticks:
            return
        refresh: list[bytes] = []
        removed: list[bytes] = []
        for stick_guid, stick_sid in sticks:
            cur = self._item_count_of(sess, stick_guid)
            row = inventory.find_by_guid(sess.userid, stick_guid)
            spare = self._spare_bait_stack(sess, stick_sid, stick_guid)
            if spare is not None:
                kind, spare_guid = spare
                if kind == "inv":
                    left = int(inventory.consume(sess.userid, spare_guid, 1) or 0)
                else:
                    left = max(0, int(self._item_count_of(sess, spare_guid) or 0) - 1)
                    inventory.set_template_count(sess.userid, spare_guid, left)
                    if left <= 0:
                        inventory.discard_template(sess.userid, spare_guid)
                log.info("收杆扣 PVA 棒：%s 从备货 %s 扣 1（剩 %d），钓组上的那颗保留",
                         stick_sid, spare_guid.hex(), left)
                if left > 0:
                    refresh.append(spare_guid)
                else:
                    removed.append(spare_guid)
                continue
            if cur is None:
                log.info("收杆扣 PVA 棒：%s 查不到数量，跳过", stick_sid)
                continue
            if row is not None:
                left = int(inventory.consume(sess.userid, stick_guid, 1) or 0)
            else:
                left = max(0, int(cur) - 1)
                inventory.set_template_count(sess.userid, stick_guid, left)
                if left <= 0:
                    inventory.discard_template(sess.userid, stick_guid)
            log.info("收杆扣 PVA 棒：%s ×%d（%s）", stick_sid, left,
                     "已购" if row is not None else "模板")
            if left > 0:
                refresh.append(stick_guid)
                continue
            try:
                rigs.release(sess.userid, stick_guid)
            except Exception:  # noqa: BLE001
                log.exception("收杆扣 PVA 棒：从钓组摘掉空棒失败")
            removed.append(stick_guid)
        if refresh:
            self._push_element_refresh(sess, refresh)
        if removed:
            self._push_removed_guids(removed)
            self._push_element_refresh(sess, [rod])

    def _split_template_bait(self, sess: PlayerSession, guid: bytes) -> bytes | None:
        """把模板背包里的鱼饵拆出 1 件成独立实例（装配用）。

        模板饵（红虫/蚯蚓/面包这类初始套装）的 guid 是官服抓包固定字节，
        同一个 guid 不能既留在背包又挂在竿上——客户端只认一个物品对象。
        所以按官服口径：模板那件剩余数量减 1（记 `template_count`，扣到 0
        记 `discarded`），另建一个新 guid、count=1 的已购实例装到竿上。
        """
        if (inventory.find_by_guid(sess.userid, guid) is not None
                or inventory.template_bait_materialized(sess.userid, guid)):
            return inventory.split_one(sess.userid, guid)
        el = self._backpack_template_map().get(bytes(guid))
        if el is None:
            return None
        sid = self._system_id_of(sess, guid)
        if not sid:
            return None
        info = items.item_definition(sid)
        if info is None or int(info[1]) != BAIT_CLASS:
            return None
        left = self._item_count_of(sess, guid)
        if left is None or int(left) <= 0:
            return None
        left = int(left) - 1
        inventory.set_template_count(sess.userid, guid, left)
        if left <= 0:
            inventory.discard_template(sess.userid, guid)
        new_guid = uuid.uuid4().bytes
        with inventory.conn() as c:
            c.execute(
                "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)"
                " VALUES(?,?,?,?,?,?)",
                (int(sess.userid), new_guid, sid, 0, 1, int(time.time())),
            )
        log.info("模板饵 %s(%s) 拆出 1 件 -> %s（模板剩 %d）",
                 guid.hex(), sid, new_guid.hex(), left)
        return new_guid

    def _spare_bait_stack(self, sess: PlayerSession, bait_sid: str,
                          bait_guid: bytes) -> tuple[str, bytes] | None:
        """找同一款鱼饵的背包备货（排除钓组上那颗），返回 (来源, guid)。

        自动上饵的扣法：钓组上那颗是“当前这颗”，消耗从备货里扣。备货
        既可能是已购堆叠（inventory），也可能是模板背包那件（红虫/蚯蚓，
        数量记在 template_count）。优先取数量最多的一组，避免把刚拆出来
        的散件反复拆来拆去。
        """
        self._prepare_baits(sess)
        attached = rigs.attached_guids(sess.userid)
        best: tuple[int, bytes] | None = None
        for row in inventory.list_items(sess.userid):
            if str(row["item_id"]) != str(bait_sid):
                continue
            g = bytes(row["guid"])
            if g == bytes(bait_guid) or g in attached:
                continue
            n = int(row["count"] or 0)
            if n <= 0:
                continue
            if best is None or n > best[0]:
                best = (n, g)
        if best is not None:
            return ("inv", best[1])
        # 模板备货：4/4 里同一款、还有剩余的模板饵
        for g in self._backpack_template_map():
            if (bytes(g) == bytes(bait_guid) or bytes(g) in attached
                    or inventory.template_bait_materialized(sess.userid, g)
                    or bytes(g) in inventory.discarded_guids(sess.userid)):
                continue
            if self._system_id_of(sess, g) != str(bait_sid):
                continue
            left = self._item_count_of(sess, g)
            if left and int(left) > 0:
                return ("tpl", bytes(g))
        return None

    def _is_rod_guid(self, sess: PlayerSession, guid: bytes) -> bool:
        """guid 是否对应一根鱼竿（模板背包或已购物品都算）。"""
        el = self._element_for_guid(sess, guid)
        return el is not None and items.is_rod(el)

    def _held_rod_guid(self, sess: PlayerSession) -> bytes | None:
        """账号当前应下发的鱼竿 guid。

        优先级：快捷栏槽 4（明确装在手上）→ held_rod 表（最近一次 11/2
        装竿或 17/7 手持的竿，跨会话）→ 本次连接 17/7 → 其它快捷栏里
        最近装的鱼竿（实测玩家会把竿放在 1/2/3 槽）→ None。

        不能只看槽 4：玩家 11/3 卸下槽 4 后记录变成 None，但槽 3 里
        仍是同一根竿；也不能按“槽位修改时间”硬挑，玩家拖动快捷栏的
        顺序和真正手持的顺序不一致。held_rod 表由每次装竿动作更新，
        是唯一可靠的“最后选择”。选错竿等于整套钓组配置被换掉。
        """
        slots = equipment.slots_ordered(sess.userid)
        for slot, guid, _at in slots:
            if slot == 4 and isinstance(guid, (bytes, bytearray)) and len(guid) == 16:
                return bytes(guid)
        remembered = equipment.last_rod(sess.userid)
        if remembered is not None:
            return remembered
        if isinstance(self._held_rod, (bytes, bytearray)) and len(self._held_rod) == 16:
            return bytes(self._held_rod)
        for _slot, guid, _at in slots:
            if isinstance(guid, (bytes, bytearray)) and len(guid) == 16:
                if self._is_rod_guid(sess, bytes(guid)):
                    return bytes(guid)
        return None

    def _template_330(self) -> bytes | None:
        """3/30 的兜底：官服模板，但剔除模板里那根 TeleStick TL16 及其配件。

        3/30 模板来自官服抓包（示例玩家 的整套钓组），其中直接
        带着他手里的 ``tele_10012_tl16``（guid 示例 ID），线上/线、浮漂、
        钩、红虫四个配件的 `odflendafcg` 都指向它。原样回放会让客户端
        每次进图都把这根竿重新创建出来——丢弃过的 TL16 会「突然多出来」，
        而且它会按模板重新挂一遍配件。没有账号手持竿时至少把这一整组
        （竿 + 指向它的配件）剔掉再下发，避免父引用悬空。
        """
        tpl = self.tpl.get("3/30")
        if tpl is None or len(tpl) < 5:
            return tpl
        lay = items.layouts()
        tl16_def = 15133  # tele_10012_tl16

        def is_template_tl16(obj) -> bool:
            if not isinstance(obj, dict) or obj.get("type") != items.ROD_TYPE:
                return False
            f = obj.get("fields") or {}
            return int(f.get(dtomodel.FIELD_DEF) or 0) == tl16_def

        try:
            fields, end = dtomodel.decode_body(lay, 800, tpl, 5)
            if end != len(tpl):
                return tpl
            fields.pop("_off", None)
            drop_guids: set[bytes] = set()
            for name in ("iingicaldbk", "pbhkmflbgfb"):
                arr = fields.get(name)
                if not isinstance(arr, dict):
                    continue
                for it in arr.get("items") or []:
                    if is_template_tl16(it):
                        guid = (it.get("fields") or {}).get(dtomodel.FIELD_GUID)
                        if isinstance(guid, (bytes, bytearray)) and len(guid) == 16:
                            drop_guids.add(bytes(guid))
            for name in ("iingicaldbk", "pbhkmflbgfb"):
                arr = fields.get(name)
                if not isinstance(arr, dict):
                    continue
                arr.pop("_off", None)
                kept = []
                for it in arr.get("items") or []:
                    if is_template_tl16(it):
                        continue
                    f = (it or {}).get("fields") or {}
                    parent = f.get("odflendafcg")
                    if isinstance(parent, (bytes, bytearray)) and bytes(parent) in drop_guids:
                        continue
                    kept.append(it)
                arr["items"] = kept
            return b"\x01" + struct.pack("<I", 800) + dtomodel.encode_body(lay, 800, fields)
        except Exception:  # noqa: BLE001
            log.exception("3/30 模板过滤失败，原样下发")
            return tpl

    def _inventory_rod(self, sess: PlayerSession) -> bytes | None:
        """账号库存里最新的一根鱼竿（装备槽为空时的兜底）。

        玩家卸下手上竿后重新进图，3/30 仍需要初始化一个钓组；用他自己
        买过的竿，而不是官服模板里别人那根。
        """
        best: tuple[int, bytes] | None = None
        for row in inventory.list_items(sess.userid):
            info = items.item_definition(row["item_id"])
            if info is None or int(info[1]) != 3:
                continue
            at = int(row["bought_at"] or 0)
            if best is None or at >= best[0]:
                best = (at, bytes(row["guid"]))
        return best[1] if best else None

    def _sanitize_rig_arrays(self, payload: bytes | None,
                             sess: PlayerSession) -> bytes | None:
        """把模板响应里的「别人的钓组」换成本账号手持竿。

        `14/2`（抛竿）和 `14/4`（收线）的官服模板里都带着 TL16 及其
        浮漂/钩/线（父物品指向 TL16）。原样回放等于每抛一次竿就把 TL16
        和它的配件重新推一遍——这是「TL16 突然多出来」的高频路径。
        这里按数组头 `03 02 "61"` 定位物品数组：TL16 元素替换成真实
        手持竿，删掉指向 TL16 的配件和抓包模板里的鱼饵库存。
        结算时玩家自己的鱼饵由库存更新下发。
        """
        if not payload:
            return payload
        lay = items.layouts()
        marker = b"\x03\x02\x36\x31"
        rod_type = items.ROD_TYPE
        tl16_def = 15133  # tele_10012_tl16
        definitions = items.def_index_map()
        real = self._held_rod_guid(sess) or self._inventory_rod(sess)
        real_el = self._element_for_guid(sess, real, touch=True) if real else None
        out = payload
        search = 0
        while True:
            start = out.find(marker, search)
            if start < 0:
                break
            count = struct.unpack_from("<H", out, start + 4)[0]
            pos = start + 6
            elems: list[bytes] = []
            ok = True
            for _ in range(count):
                s = pos
                try:
                    _k, _v, pos = dtomodel.decode_value(lay, out, pos)
                except Exception:  # noqa: BLE001
                    ok = False
                    break
                elems.append(out[s:pos])
            if not ok:
                search = start + 6
                continue
            tl16_guids: set[bytes] = {TEMPLATE_TL16_HELD_GUID}
            for el in elems:
                if len(el) < 5 or el[0] != 0x01:
                    continue
                tid = struct.unpack_from("<I", el, 1)[0]
                if tid != rod_type:
                    continue
                try:
                    f, _e = dtomodel.decode_body(lay, tid, el, 5)
                except Exception:  # noqa: BLE001
                    continue
                if int(f.get(dtomodel.FIELD_DEF) or 0) != tl16_def:
                    continue
                guid = f.get(dtomodel.FIELD_GUID)
                if isinstance(guid, (bytes, bytearray)) and len(guid) == 16:
                    tl16_guids.add(bytes(guid))
            if not tl16_guids:
                search = pos
                continue
            kept: list[bytes] = []
            changed = False
            for el in elems:
                tid = (struct.unpack_from("<I", el, 1)[0]
                       if len(el) >= 5 and el[0] == 0x01 else 0)
                if tid == rod_type:
                    try:
                        f, _e = dtomodel.decode_body(lay, tid, el, 5)
                    except Exception:  # noqa: BLE001
                        f = {}
                    guid = f.get(dtomodel.FIELD_GUID)
                    if isinstance(guid, (bytes, bytearray)) and bytes(guid) in tl16_guids:
                        changed = True
                        if real_el is not None:
                            kept.append(real_el)
                        continue
                if tid:
                    try:
                        f, _e = dtomodel.decode_body(lay, tid, el, 5)
                        parent = f.get("odflendafcg")
                        if (isinstance(parent, (bytes, bytearray))
                                and bytes(parent) in tl16_guids):
                            changed = True
                            continue
                        system_id = definitions.get(f.get(dtomodel.FIELD_DEF))
                        definition = items.item_definition(system_id) if system_id else None
                        if definition is not None and definition[1] == 27:
                            changed = True
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                kept.append(el)
            if not changed:
                search = pos
                continue
            new = marker + struct.pack("<H", len(kept)) + b"".join(kept)
            out = out[:start] + new + out[pos:]
            search = start + len(new)
            log.info("已过滤模板里的渔具和鱼饵（%d 件 -> %d 件）", count, len(kept))
        return out

    # DTO158.gaaciajpnjg 是客户端使用的米尺度基数；pemikkekblo 是
    # 方向散布参数，不能用它反向“校准”距离。静态证据见
    # docs/spin-cast-distance-2026-11-02.md。
    # 本服基础值：不点技能 50m，再按技能加成。最终落点另受力度、
    # 竿长和抛投模式影响，因此该值不是固定的最终距离或硬上限。
    CAST_BASE_M = 50.0
    def _reel_oil_state(self, sess: PlayerSession, reel_guid: bytes,
                        *, ttl: float = 30.0) -> tuple[str | None, float]:
        """卷线器里装的轮油 (systemId, 耐久加成系数)，按轮缓存 ttl 秒。

        17/9 打滑每条都要算磨损，不能每次都重建卷线器元素去解析油子件。
        换轮/换油后最多沿用 30 秒旧值；上鱼磨损量误差可以忽略。
        """
        key = (int(sess.userid), bytes(reel_guid))
        now = time.time()
        hit = self._reel_oil_cache.get(key)
        if hit is not None and now - hit[2] < ttl:
            return hit[0], hit[1]
        oil: str | None = None
        factor = 1.0
        try:
            element = self._element_for_guid(sess, bytes(reel_guid))
            oil = reeloil.oil_id_cached(element)
            factor = reeloil.durability_factor(oil)
        except Exception:  # noqa: BLE001 - 读不到油按不加成
            log.exception("读取轮油失败 reel=%s", bytes(reel_guid).hex())
        self._reel_oil_cache[key] = (oil, factor, now)
        if len(self._reel_oil_cache) > 512:
            self._reel_oil_cache.clear()
        return oil, factor

    def _rig_oil_id(self, sess: PlayerSession | None,
                    rod_guid: bytes | None) -> str | None:
        """取这根竿当前卷线器里装的轮油 systemId（没有/解析失败返回 None）。"""
        if sess is None or not isinstance(rod_guid, (bytes, bytearray)) \
                or len(rod_guid) != 16:
            return None
        try:
            state = self._load_rig(sess, bytes(rod_guid))
            reel = state.get("reel")
            if (not isinstance(reel, (bytes, bytearray)) or len(reel) != 16
                    or not any(reel)):
                return None
            return self._reel_oil_state(sess, bytes(reel))[0]
        except Exception:  # noqa: BLE001 - 读不到油按“没装油”处理
            log.exception("读取轮油失败（竿 %s）", bytes(rod_guid).hex())
            return None

    def _cast_target_m(self, sess: PlayerSession | None,
                       rod_guid: bytes | None = None) -> float:
        """抛投距离基数（米）：基础 50m × 抛投类子技能加成 × 轮油加成。

        加成按**请求竿的竿型**取（`_skill_bonus` 的 `cast_mult`）：
        浮钓竿用手杆 501 / 博洛尼亚 503 / 赛杆 507（+514 纺车轮），路亚竿
        用纺车的 702/708/715 与 701/709/717/718/721（描述都是 +5%/级）。
        未指定竿时才查询手持/库存竿；无法识别钓具时使用基础值，
        不把其它竿型的技能混入当前钓组。

        轮油的 `cast_pct`（`data/reel_oils.json`）按百分比乘在这里；
        没装油或油不在表里时系数 1.0，行为与原来一致。
        """
        target = float(self.CAST_BASE_M)
        if sess is None:
            return target
        rod = rod_guid
        try:
            if rod is None:
                rod = self._held_rod_guid(sess) or self._inventory_rod(sess)
            bonus = (self._skill_bonus(sess.userid, rod)
                     if rod is not None else None)
            if bonus:
                target *= float(bonus.get("cast_mult") or 1.0)
        except Exception:  # noqa: BLE001
            log.exception("读取抛投技能加成失败，按基础距离")
        try:
            target *= reeloil.cast_factor(self._rig_oil_id(sess, rod))
        except Exception:  # noqa: BLE001
            log.exception("读取轮油抛投加成失败，按不加成")
        return target

    def _rig_float_response(self, tpl: bytes, sess: PlayerSession,
                            rod_guid: bytes | None) -> bytes:
        """14/1（当前钓组，type 158）的抛投参数。

        gaaciajpnjg 直接使用基础 50 米 × 对应竿轮的技能倍率。
        客户端会应用力度、竿长和抛投模式；pemikkekblo 保留模板的
        独立散布值。旧版 15.809 / 29 的换算把米数错误压低约 45.5%。
        """
        hook = self._rig_hook(sess, rod_guid)[0] if rod_guid else None
        lay = items.layouts()
        fields, _end = dtomodel.decode_body(lay, 158, tpl, 5)
        fields.pop("_off", None)
        fields[dtomodel.FIELD_GUID] = rod_guid or bytes(16)
        # 官服模板的第二个 GUID 是该样本竿装在 250 槽的钩。
        fields["hhfadijinob"] = hook or bytes(16)
        fields["gaaciajpnjg"] = (self._cast_target_m(sess, rod_guid)
                                 if rod_guid else self.CAST_BASE_M)
        body = dtomodel.encode_body(lay, 158, fields)
        return b"\x01" + struct.pack("<I", 158) + body

    def _throw_response(self, sess: PlayerSession,
                        rod_guid: bytes | None = None) -> bytes | None:
        """14/2 抛竿响应：用玩家自己钓组的完整元素替换模板数组。

        官服 14/2 响应（type 800 `pcnefbgdhl`）里的 `pbhkmflbgfb` 数组就是
        「这一次抛出去的钓组」：模板抓包里是 TL16 + 钩 + 饵 + 竿 4 件。
        客户端靠它知道水里的钩/饵/线是哪些物品。

        以前只把竿换成本账号的、指向 TL16 的配件全部删掉，客户端就认为
        钓组是空的（用户实测「空钩拉上来」「没有鱼模型」「杆子不动」）：
        `FishingSet.opmmalbglpl`（`kieibhlheed`）不会变成 2（已抛竿待咬钩），
        `deghjmihlcf.bjkkdngcmfm` 于是跳过 14/14 的鱼，收线时走
        `FishingSet` 的「没有咬钩对象 → 直接出鱼获」分支（14/12 状态 5）。
        """
        tpl = self.tpl.get("14/2")
        if not tpl or len(tpl) < 9:
            return None
        rod = rod_guid or self._held_rod_guid(sess) or self._inventory_rod(sess)
        if rod is None:
            return None
        rod = bytes(rod)
        state = self._load_rig(sess, rod)
        comps: list[bytes] = []
        for comp in state.get("comps") or []:
            guid = comp[1] if len(comp) > 1 else None
            if (isinstance(guid, (bytes, bytearray)) and len(guid) == 16
                    and any(guid)):
                comps.append(bytes(guid))
        # 线和卷线器不在 comps 里，存在 rigs 的 line/reel 字段。官服 14/2
        # 模板的 4 件里就有一根线（def 9201、类别 11）；少了它客户端抛不出
        # 饵、也检测不到饵已入水：`deghjmihlcf.ejmefkcbijj`（hfkdhnphnka
        # 水深检测器）为 null，`bilinejdeaa` 里水深按 0 算，鱼被摆到水面
        # 以上、一出现就“上岸”，客户端随后报 14/12 状态 5。
        for key in ("line", "reel"):
            guid = state.get(key)
            if (isinstance(guid, (bytes, bytearray)) and len(guid) == 16
                    and any(guid) and bytes(guid) not in comps):
                comps.append(bytes(guid))
        elements = self._rig_elements(sess, rod, comps)
        if not elements:
            return None
        lay = items.layouts()
        try:
            fields, end = dtomodel.decode_body(lay, 800, tpl, 5)
        except Exception:  # noqa: BLE001
            log.exception("14/2 模板解析失败")
            return None
        if end != len(tpl):
            return None
        arr = fields.get("pbhkmflbgfb")
        if not isinstance(arr, dict):
            return None
        fields.pop("_off", None)
        arr.pop("_off", None)
        # 800.pbhkmflbgfb 是通用库存物品数组 onobdmohahp[]，不是手竿
        # 样本的四种类型白名单。底钓竿还需要卷线器、前导、铅坠/饵笼等；
        # 过滤掉它们却保留竿上的引用，会让这次抛投的组件更新不完整。
        # 只接纳本竿及其实际装配物品，并保留“先配件、后竿”的顺序。
        wanted = set(comps) | {rod}
        seen: set[bytes] = set()
        entries = []
        for el in elements:
            if len(el) < 5 or el[0] != 0x01:
                continue
            tid = struct.unpack_from("<I", el, 1)[0]
            try:
                body, end_el = dtomodel.decode_body(lay, tid, el, 5)
            except Exception:  # noqa: BLE001
                continue
            guid = body.get(dtomodel.FIELD_GUID)
            if (end_el != len(el) or not isinstance(guid, (bytes, bytearray))
                    or bytes(guid) not in wanted or bytes(guid) in seen
                    or not isinstance(body.get(dtomodel.FIELD_DEF), int)
                    or body[dtomodel.FIELD_DEF] <= 0):
                continue
            seen.add(bytes(guid))
            body.pop("_off", None)
            entries.append({"type": tid, "fields": body})
        if not entries:
            return None
        arr["items"] = entries
        try:
            return (b"\x01" + struct.pack("<I", 800)
                    + dtomodel.encode_body(lay, 800, fields))
        except Exception:  # noqa: BLE001
            log.exception("14/2 抛竿响应编码失败")
            return None

    def _rig_collection(self, sess: PlayerSession) -> bytes | None:
        """Legacy equipment builder retained for offline rig compatibility tests.

        Native 3/30 is tutorial start, not general equipment initialization.
        The live handler now acknowledges it with an empty DTO800. This helper
        still exercises account-owned rod/part serialization without replaying
        the captured player's tutorial gear.
        """
        rod = self._held_rod_guid(sess)
        if rod is None:
            rod = self._inventory_rod(sess)
        if rod is None:
            return self._template_330()
        try:
            state = self._load_rig(sess, rod)
        except Exception:  # noqa: BLE001
            log.exception("3/30 读取竿 %s 的钓组失败", rod.hex())
            return self._template_330()
        dropped = inventory.discarded_guids(sess.userid)
        guids = [rod] + sorted(items.rig_guids(state) - {rod})
        elements: list[bytes] = []
        for guid in guids:
            if guid in dropped and inventory.find_by_guid(sess.userid, guid) is None:
                continue
            el = self._element_for_guid(sess, guid, touch=True)
            if el is not None and el not in elements:
                elements.append(el)
        rod_el = next((el for el in elements if items.is_rod(el)), None)
        if rod_el is None:
            return self._template_330()
        parts = [el for el in elements if not items.is_rod(el)]
        try:
            body = (
                b"\x01" + struct.pack("<I", 800)
                + items.encode_object_array(parts + [rod_el])
                + items.encode_object_array([rod_el])
                + b"\x00"
            )
        except Exception:  # noqa: BLE001
            log.exception("3/30 动态构造失败，回退过滤后的模板")
            return self._template_330()
        log.info("3/30 按账号钓组重建：竿 %s 配件 %d 件", rod.hex(), len(parts))
        return body

    @baitinventory.serialized()
    def _rig_action(self, sess: PlayerSession, cmd: str, args: bytes) -> bytes | None:
        """17/1~17/6：鱼竿钓组的装/卸与鱼饵安装方式。

        参数（逆向 `bbpmdcodcee` / `cnefjpnennb` 发送函数 + 官服抓包确认）：
        * 17/2 `ebbolfflfpa(容器A, 竿guid, 容器B, 物品guid, 槽位)`
        * 17/3 `nieneobeobo(容器, 竿guid, 类别, 组件guid, 槽位)`
        * 17/1 `mdgbnmjlnih(容器, 竿guid, jppmjnahbpo 钓组类型)`
        * 17/4 `(容器, guid)`：卸下卷线器
        * 17/6 `fonpklinjbl(容器, 竿guid, cacifnemgdl 安装方式)`：
          鱼饵详情页「安装方式」列表点选（RVA 0x609de0），写钓组对象的
          `fihgclhkkci`(+0x10)；可用集合 `cfdddmphebg`(+0x40) 见
          data/rig_mounts.json。

        线（类别 11）和卷线器（类别 6）是 157 自己的 guid 字段
        （`bghbekmllgp` / `neangpifoka`），其它配件在 153 的组件数组里。
        回执与 4/22 推送必须同时带**竿和受影响的配件**，并把配件的
        `odflendafcg` 写成竿 guid、刷新两者的修改时间（`adhajflcpcd`）；
        客户端 `eegjkjenhoe.ppcleebjjpk` 只在“新元素时间戳更大”时覆盖
        内存里的旧对象，缺任一条都会表现成“换完配件要重登才看得到”。
        """
        prepared = self._prepare_baits(sess)
        removed_guids = set(prepared["removed"])
        params = parse_typed_args(args)
        rod_guid = item_guid = None
        category = slot = mount = None
        if cmd == "17/2" and len(params) >= 5:
            # [竿容器, 竿 guid, 物品容器, 物品 guid, 槽位]
            # 第 5 项是 `alchkgjhbml`（钓组槽位，实测拟饵=300），不是类别；
            # 类别要从物品自己的定义反查。
            rod_guid = params[1] if isinstance(params[1], bytes) else None
            item_guid = params[3] if isinstance(params[3], bytes) else None
            slot = params[4] if isinstance(params[4], int) else None
        elif cmd == "17/6" and len(params) >= 3:
            # 鱼饵安装方式：`bbpmdcodcee.fonpklinjbl`（RVA 0x609de0）发
            # main=17 sub=6，Phoenix 参数 [容器枚举, 竿 guid, cacifnemgdl]。
            # 入口是鱼饵详情页的「安装方式」列表（RUIBaitMountTypesExplorerPanel
            # → RUIDetailRigMountTypeTableItemView 点击），客户端期望 800。
            rod_guid = params[1] if isinstance(params[1], bytes) else None
            mount = params[2] if isinstance(params[2], int) else None
        elif cmd == "17/3" and len(params) >= 4:
            # [容器, 竿 guid, 类别, 组件 guid, 槽位]
            rod_guid = params[1] if isinstance(params[1], bytes) else None
            category = params[2] if isinstance(params[2], int) else None
            item_guid = params[3] if isinstance(params[3], bytes) else None
            if len(params) >= 5 and isinstance(params[4], int):
                slot = params[4]
        elif cmd == "17/1" and len(params) >= 3:
            rod_guid = params[1] if isinstance(params[1], bytes) else None
            category = params[2] if isinstance(params[2], int) else None
        elif cmd == "17/4" and len(params) >= 2:
            rod_guid = params[1] if isinstance(params[1], bytes) else None
        original_item_guid = item_guid
        if item_guid is not None:
            item_guid = inventory.resolve_merged_guid(sess.userid, item_guid)
        if cmd == "17/3" and original_item_guid is not None and item_guid != original_item_guid:
            # A late unmount targets a former instance, not the free stock it
            # merged into. The slot may already contain another bait; never
            # apply the legacy category fallback to a known merged identity.
            return USE_ITEM_OK
        raw_guid = rod_guid
        rod_guid = self._resolve_rod(sess, rod_guid)
        if rod_guid is None and cmd == "17/6":
            # 17/6 的 guid 由客户端从「当前钓组状态」里取（cnefjpnennb 的
            # 内部字段 → 物品对象 +0x14 容器 / +0x18 guid）。逆向链路没有
            # 100% 锁死它是竿还是鱼饵（两者都可能是当前 rig 的宿主），
            # 而语义一定是「当前手持钓组的安装方式」，解析不出竿时退到
            # 手持竿；日志保留原始 guid 供实机核对。
            rod_guid = self._held_rod_guid(sess) or self._inventory_rod(sess)
            log.info("17/6 原始 guid %s 不是竿，改用手持竿 %s",
                     raw_guid.hex() if raw_guid else None,
                     rod_guid.hex() if rod_guid else None)
        if rod_guid is None:
            log.info("%s 钓组操作参数里没有竿 guid args=%s", cmd, args[:64].hex())
            return USE_ITEM_OK

        if cmd == "17/2":
            owned = inventory.find_by_guid(sess.userid, item_guid) if item_guid else None
            template_owned = (item_guid in self._backpack_template_map()
                              and item_guid not in inventory.discarded_guids(sess.userid))
            if not template_owned and (owned is None or int(owned["count"]) <= 0):
                log.info("17/2 配件不属于当前账号或已耗尽，忽略装配")
                return USE_ITEM_OK
            self._assert_item_usable(sess, item_guid)

        state = self._load_rig(sess, rod_guid)
        before_comps = [
            [int(c), bytes(g), int(p)] for c, g, p in state.get("comps") or []
            if 0 <= int(c) <= 0xFF and 0 < int(p) < 100000
            and isinstance(g, (bytes, bytearray)) and len(g) == 16
        ]
        before_guids = items.rig_guids(state)
        # 拆分/合并堆叠后数量有变化的 guid：它们不在钓组里，但 4/22 必须
        # 一起推（背包里的堆叠数量变了），否则客户端还显示旧数量。
        stack_guids: set[bytes] = set(prepared["updated"])

        if cmd == "17/2" and item_guid is not None:
            category = self._item_class_of(sess, item_guid)
            if category is None and slot is not None:
                category = items.rig_class_for_slot(slot)
            if category is None:
                log.info("17/2 无法确定物品类别，忽略：物品=%s 槽位=%s",
                         item_guid.hex(), slot)
                return USE_ITEM_OK

        changed = False
        # 被连带摘掉同一配件的其它竿：17/2 把配件装到新竿后，旧竿上的
        # 引用必须清掉并推一遍，否则客户端会同时把配件挂在两根竿上。
        released: list[bytes] = []
        if cmd == "17/4":
            cascade = rig_cascade(state, REEL_CLASS)
            changed = True
            log.info("17/4 竿 %s 卸下卷线器（连带 %d 件配件回仓库）",
                     rod_guid.hex(), len(cascade))
        elif cmd == "17/2" and item_guid is not None:
            if int(category) == REEL_CLASS:
                state["reel"] = item_guid
                changed = True
                released = rigs.release(sess.userid, item_guid, except_rod=rod_guid)
                log.info("17/2 竿 %s 装上卷线器 guid=%s",
                         rod_guid.hex(), item_guid.hex())
            elif int(category) in LINK_CLASS_FIELDS:
                key = LINK_CLASS_FIELDS[int(category)]
                state[key] = item_guid
                changed = True
                released = rigs.release(sess.userid, item_guid, except_rod=rod_guid)
                log.info("17/2 竿 %s 装上 %s guid=%s",
                         rod_guid.hex(), key, item_guid.hex())
            else:
                pos = int(slot) if slot is not None else items.rig_slot(category)
                if pos <= 0:
                    # 槽位 0 是鱼竿自身的部件槽（竿坯/手柄），不是钓组组件；
                    # 写进 rig 组件数组会让客户端画出一个不存在的配件。
                    log.info("17/2 竿 %s 物品 %s 类别 %s 槽位 0（竿身部件，不改钓组）",
                             rod_guid.hex(), item_guid.hex(), category)
                else:
                    # 可堆叠配件（鱼饵/钩…）装到竿上的是**1 件**：官服 17/2
                    # 实测（2026-11-01 抓包 call 65/66）返回新 guid、count=1、
                    # 父级=竿，原堆叠留在背包里减 1。不拆的话客户端按
                    # `ljnnpokapig` 渲染钓组——749 颗人造玉米会串成一条
                    # 749 米长的“线”绕在竿上（用户实拍）。
                    split_guid = inventory.split_one(sess.userid, item_guid)
                    if (split_guid is None
                            and inventory.find_by_guid(sess.userid, item_guid) is None):
                        # 模板背包的饵（红虫/蚯蚓/面包）：同一 guid 不能既在
                        # 背包又挂竿上，按官服口径拆出一个新实例。
                        split_guid = self._split_template_bait(sess, item_guid)
                    if split_guid is not None:
                        stack_guids.add(bytes(item_guid))
                        log.info("17/2 竿 %s 从堆叠 %s 拆出 1 件 -> %s",
                                 rod_guid.hex(), item_guid.hex(),
                                 split_guid.hex())
                        item_guid = split_guid
                    # 按槽位替换：17/2 第 5 参就是客户端钓组图上的目标格子，
                    # 同一类别可以合法地占多个格子——官服 4/5 的
                    # rig_MarinePilker 样例里钩（12）同时占 250/1001/1005/1009，
                    # 拟饵（17）同时占 300/325/326/1002…1012。以前对除鱼饵
                    # 以外的类别按「同类别只留一个」清理，海竿装第 2 个辅助钩
                    # 时会把第 1 个删掉（用户实测：装一个丢一个，永远挂不满 4 个）。
                    # 客户端没给槽位（老路径/兜底 rig_slot）时才按类别清理。
                    if slot is not None or int(category) == MULTI_SLOT_CLASS:
                        comps = [c for c in before_comps if c[2] != pos]
                    else:
                        comps = [c for c in before_comps
                                 if c[2] != pos and c[0] != int(category)]
                    comps.append([int(category), item_guid, pos])
                    state["comps"] = comps
                    changed = True
                    released = rigs.release(sess.userid, item_guid, except_rod=rod_guid)
                    log.info("17/2 竿 %s 装上 类别=%s 物品=%s 槽位=%s（共 %d 件）",
                             rod_guid.hex(), category, item_guid.hex(), pos, len(comps))
        elif cmd == "17/3":
            # 客户端点钓组面板里的 ×。类别由请求第 3 参给出（6=轮、11=线、
            # 12=钩、27=饵…），第 5 参是槽位。只卸实际匹配的物品，
            # 不把迟到/错误guid的请求退化成清空整个类别。
            target_class = int(category) if category is not None else None
            if item_guid is not None:
                if state.get("reel") == bytes(item_guid):
                    target_class = REEL_CLASS
                elif state.get("line") == bytes(item_guid):
                    target_class = LINE_CLASS
                else:
                    actual = next((c for c in before_comps if c[1] == item_guid
                                   and (slot is None or slot <= 0 or c[2] == slot)), None)
                    if actual is None:
                        return USE_ITEM_OK
                    target_class = int(actual[0])
            if target_class == REEL_CLASS:
                cascade = rig_cascade(state, REEL_CLASS)
                changed = True
                log.info("17/3 竿 %s 卸下卷线器 guid=%s（连带 %d 件配件回仓库）",
                         rod_guid.hex(), item_guid.hex() if item_guid else None,
                         len(cascade))
            elif target_class == LINE_CLASS:
                cascade = rig_cascade(state, LINE_CLASS)
                changed = True
                log.info("17/3 竿 %s 卸下线 guid=%s（连带 %d 件配件回仓库）",
                         rod_guid.hex(), item_guid.hex() if item_guid else None,
                         len(cascade))
            else:
                comps = list(before_comps)
                if item_guid is not None:
                    comps = [c for c in comps if c[1] != item_guid]
                elif target_class is not None:
                    comps = [c for c in comps if c[0] != target_class
                             or (slot is not None and slot > 0 and c[2] != slot)]
                removed_hook = any(c[0] == HOOK_CLASS and c[2] == 250 and c not in comps
                                   for c in before_comps)
                if removed_hook:
                    # Captured float/bottom rigs pair main hook 250 with bait
                    # 350/351. Marine auxiliary hooks 1001/1005/1009 coexist
                    # with that main hook; their removal must not strip its bait.
                    # No other hook-to-bait relationship is established here.
                    comps = [c for c in comps if not (c[0] == BAIT_CLASS and c[2] in (350, 351))]
                cascade = [bytes(c[1]) for c in before_comps
                           if not any(k[1] == c[1] for k in comps)]
                state["comps"] = comps
                changed = True
                log.info("17/3 竿 %s 卸下 类别=%s 组件=%s（剩余 %d 件）",
                         rod_guid.hex(), category, item_guid.hex() if item_guid else None,
                         len(comps))
        elif cmd == "17/1" and category is not None:
            # 切换钓组类型（jppmjnahbpo）。rig_mounts.json 的 types 段是
            # 客户端 effjdeblglh.mpifcejjbmc 的全量 43 个类型名（rod_rigs.json
            # 的 rig_names 只有官服抓包里出现过的 13 个）。类型枚举必须
            # 原样写回：客户端本地状态已经是新类型，服务端继续下发旧 enum
            # 会让 UI 弹回去（表现成“换不了钓组类型”）。
            name = items.rig_name(category)
            if name:
                state["type"] = int(category)
                state["name"] = name
                # 每种钓组支持的安装方式集合不同（rig_mounts.json 的 rigs
                # 段），旧类型选中的位在新类型里可能非法，必须重置为新类型
                # 的默认值，否则列表里没有选中项、也装不上饵。
                state.pop("mount", None)
                changed = True
                log.info("17/1 竿 %s 钓组类型 -> %s(%s)", rod_guid.hex(), name, category)
            elif 0 < int(category) < 256:
                state["type"] = int(category)
                state.pop("mount", None)
                changed = True
                log.info("17/1 竿 %s 钓组类型 -> %s（名称表缺省，保留旧名 %s）",
                         rod_guid.hex(), category, state.get("name"))
            else:
                log.info("17/1 竿 %s 未知钓组类型 %s，保持原类型",
                         rod_guid.hex(), category)
        elif cmd == "17/6" and mount is not None:
            # 选鱼饵安装方式：只改钓组对象的 fihgclhkkci(+0x10)，可用集合
            # cfdddmphebg(+0x40) 由 rig_mounts.json 按钓组类型下发。
            # 客户端列表里的每项就是一个独立的位值，选中后立刻乐观更新 UI
            # 并关闭面板，服务端回 800 + 4/22 重推竿即可落库。
            rig_type = int(state.get("type") or 0)
            if items.mount_allowed(rig_type, int(mount)):
                state["mount"] = int(mount)
                changed = True
                info = items.rig_mount_def(rig_type) or {}
                log.info("17/6 竿 %s 钓组 %s 安装方式 -> %#x（掩码 %#x，%s）",
                         rod_guid.hex(), rig_type, int(mount),
                         int(info.get("mask") or 0), info.get("source"))
            else:
                info = items.rig_mount_def(rig_type) or {}
                log.info("17/6 竿 %s 钓组 %s 不接受安装方式 %#x（掩码 %#x）",
                         rod_guid.hex(), rig_type, int(mount),
                         int(info.get("mask") or 0))
        else:
            log.info("%s 钓组操作未改状态 args=%s", cmd, args[:64].hex())

        if changed:
            rigs.save(sess.userid, rod_guid, state)
            # Save detachment first. Both replacing bait (17/2) and cascading
            # unmounts must return detached pieces to a free compatible stack.
            for guid in before_guids - items.rig_guids(state):
                sid = self._system_id_of(sess, guid)
                if not sid or not items.stackable(sid):
                    continue
                merged = inventory.merge_one(sess.userid, guid)
                if merged is not None:
                    removed_guids.add(bytes(guid))
                    stack_guids.add(merged)
            prepared_after = self._prepare_baits(sess, notify=False)
            removed_guids.update(prepared_after["removed"])
            stack_guids.update(prepared_after["updated"])
        self._push_removed_guids(sorted(removed_guids))
        affected = before_guids | items.rig_guids(state) | stack_guids
        elements = self._rig_elements(sess, rod_guid, affected, extra_rods=released)
        if not elements:
            log.info("%s 找不到竿元素 guid=%s，回空 800", cmd, rod_guid.hex())
            return USE_ITEM_OK
        # 官服 17/2 回执把配件和竿都放在 pbhkmflbgfb（第二个物品数组），
        # iaimladeglm 留空——那里才是“从容器删除”，写竿 guid 会让竿消失。
        self._schedule_rig_push(sess, rod_guid, affected, extra_rods=released)
        return use_item_ok(removed=elements, remove_guids=sorted(removed_guids))

    def _schedule_rig_push(self, sess: PlayerSession, rod_guid: bytes,
                           affected=None, extra_rods=None,
                           delay: float = 0.0,
                           allow_in_water: bool = False) -> None:
        """钓组变更后重推竿+配件（4/22 同 guid 幂等刷新）。

        模板竿也要推：客户端详情页只认 4/5 / 4/22 下发的物品对象，
        800 回执里的元素只有在修改时间（adhajflcpcd）变大时才会覆盖
        内存里的旧对象，所以这里推的元素统一 touch 过。背包界面重建
        期间收到的 4/22 会被整条丢弃（Player.log 无异常），推两次覆盖
        这个窗口。``delay`` 是首帧之前的额外等待（上鱼后等鱼获界面
        关掉再刷新耐久）。

        入水后客户端已有钓组/咬钩对象，更新同 guid 的竿仍可能重建它。
        每次延迟结束和真正发包前都重新检查本账号的相关竿；已入水则
        跳过本次同步，不改动咬钩状态。主动断件/挂底脱困必须重建钓组，
        由调用方显式设置 ``allow_in_water``。
        """
        if self._conn is None:
            return
        wanted = set(affected or ()) | {bytes(rod_guid)}
        wanted |= {bytes(g) for g in (extra_rods or ())}
        refresh_rods = {bytes(rod_guid)} | {
            bytes(g) for g in (extra_rods or ())}

        def blocked_by_cast() -> bool:
            if allow_in_water:
                return False
            for rod in refresh_rods:
                st = self._rig_state(sess.userid, rod)
                if st is not None and st["in_water"]:
                    log.info("跳过钓组延迟同步：竿 %s 仍在水中，保留现有钓组和咬钩对象",
                             rod.hex()[:8])
                    return True
            return False

        def fire() -> None:
            if delay > 0:
                time.sleep(delay)
            for pause in (0.4, 1.8):
                time.sleep(pause)
                try:
                    # A discarded/unmounted item must not be sent from a
                    # snapshot captured before that edit. Serialize the full
                    # read/timestamp/send interval with this account's RPCs;
                    # sleeps remain outside so later retries read new state.
                    with baitinventory.operation(sess.userid):
                        if blocked_by_cast():
                            continue
                        elements = self._rig_elements(sess, rod_guid, wanted,
                                                      extra_rods=extra_rods)
                        if not elements:
                            continue
                        payload = (items.PUSH_HEAD + struct.pack("<H", len(elements))
                                   + b"".join(elements) + items.PUSH_TAIL)
                        if blocked_by_cast():
                            continue
                        self._conn.push(4, 22, payload)
                        log.info("钓组变更后重推竿 %s + 配件 %d 件（%d 字节）",
                                 rod_guid.hex(), max(0, len(elements) - 1), len(payload))
                except Exception:  # noqa: BLE001
                    log.exception("钓组变更后重推失败 guid=%s", rod_guid.hex())

        try:
            threading.Thread(target=fire, daemon=True).start()
        except RuntimeError:
            # Ownership has already committed. Inventory queries/reconnect
            # can recover delivery; do not turn a granted kit into an error.
            log.exception("钓组刷新线程启动失败，已保存物品等待后续背包查询 guid=%s",
                          rod_guid.hex())

    def _set_rod_tip(self, sess: PlayerSession, args: bytes) -> bytes:
        """17/5：更换鱼竿竿梢（Quiver Tip）。

        逆向确认（GameAssembly.dll，RVA 0x6027f0）：
        `bbpmdcodcee.ligapekkdgg` 发 main=17 sub=5，Phoenix 参数
        [容器枚举(int), 竿 guid, 竿梢 systemId(string)]；调用方是
        `RUIDetailQuivertipsTableItemView.ajjkefoioko`，它先比较列表项
        的 systemId 与竿 DTO 的 `kjphlnnlflh`，不同才发请求。成功回调
        `fokpjamlppe.obikicfffbe` 只弹提示，页面靠 800 回执里的竿元素
        刷新，因此这里必须回带 tip 的 157 元素并补一次 4/22 推送。

        竿梢是竿的可选部件而不是背包物品：请求里只有定义名，没有 tip
        的物品实例 guid。服务端按竿 guid 记住 systemId，4/5/4/22/800
        下发时写回 `kjphlnnlflh`；没有玩家记录时仍用出厂竿梢
        （data/rod_tips.json）。
        """
        params = parse_typed_args(args)
        rod_guid = (params[1] if len(params) > 1
                    and isinstance(params[1], (bytes, bytearray)) else None)
        tip_id = (params[2] if len(params) > 2
                  and isinstance(params[2], str) else None)
        if rod_guid is None or not tip_id:
            log.info("17/5 参数不完整 args=%s", args[:64].hex())
            return USE_ITEM_OK
        rod_guid = bytes(rod_guid)
        el = self._element_for_guid(sess, rod_guid)
        if el is None or not items.is_rod(el):
            log.info("17/5 竿 %s 不在账号物品里，忽略", rod_guid.hex())
            return USE_ITEM_OK
        info = items.item_definition(tip_id)
        if info is None or int(info[1]) != ROD_TIP_CLASS:
            log.info("17/5 竿梢 %r 不是类别 %d 的已知物品，忽略",
                     tip_id, ROD_TIP_CLASS)
            return USE_ITEM_OK
        state = self._load_rig(sess, rod_guid)
        old = state.get("tip")
        state["tip"] = tip_id
        rigs.save(sess.userid, rod_guid, state)
        log.info("17/5 竿 %s 竿梢 %s -> %s（def %s）", rod_guid.hex(), old, tip_id,
                 info[0])
        # 800 回执里带更新后的竿元素（时间戳 touch 过），客户端
        # eegjkjenhoe.ppcleebjjpk 才会覆盖内存里的旧竿对象。
        elements = self._rig_elements(sess, rod_guid, affected=set())
        self._schedule_rig_push(sess, rod_guid, set())
        return use_item_ok(removed=elements) if elements else USE_ITEM_OK

    def _tour_profile(self, profile: bytes, sess: PlayerSession, *,
                      reanchor: bool = False) -> bytes:
        """把 1506 写进 profile，起点贴着客户端“现在”的游戏时钟。

        进图（1/14/1/17）的完整 profile setter 会把客户端时钟重置成 322 的
        基准，所以起点写 base+3；其它刷新（3/1、14/4 内嵌、购买）不保证
        倒回基准，起点必须用客户端当前时钟（按进图锚点 + 24 倍速推算），
        否则客户端会把本次在线时间再扣一遍，剩余变负、判定「旅途结束」，
        但界面仍显示下发的总时长（用户 2026-11-15 截图：剩 3 天 19 小时
        却提示旅结束）。
        """
        now = time.time()
        # DTO322 is cumulative playtime, separate from DTO308's world clock.
        profile = playerrecords.inject_profile(profile, sess.userid)
        if reanchor:
            clock = fishing_tours.clock_base(profile)
        else:
            anchor = getattr(sess, "tour_clock_anchor", None)
            clock = (anchor[0] + (now - anchor[1]) * 24 / 60 if anchor else
                     fishing_tours.clock_base(profile))
        result = fishing_tours.inject_profile(profile, sess.userid, now=now,
                                              clock_minutes=int(clock))
        result = fishing_tours.inject_tour_access(result, sess.userid, now=now)
        if reanchor:
            sess.tour_clock_anchor = (fishing_tours.clock_base(result), now)
        elif getattr(sess, "tour_clock_anchor", None) is None:
            # 登录/重连后的第一份 3/1 没有进图锚点。客户端把游戏时钟初始化
            # 成本次 profile 的 322 累计时间，所以这里必须记下同一基准；
            # 否则 3/7 船票会回落到模板 3/1 的官服数值（229 分钟），
            # start 算成负数，船票显示的剩余远小于飞机票（用户 2026-11-15
            # 实测：船票剩 1 天 5 小时、飞机票剩 3 天 8 小时）。
            sess.tour_clock_anchor = (fishing_tours.clock_base(result), now)
        # Receiving profile 307 re-anchors the client game clock. Refresh the
        # supplied boat ticket against that same anchor after the profile lands.
        boats = [row["asset_guid"] for row in tour_state.asset_rows(
            sess.userid, "level_012_north_sea") if row["item_id"].startswith(TICKET_PREFIX)]
        self._push_element_refresh(sess, boats)
        return result

    def _tour_boat_state(self, sess: PlayerSession, guid: bytes) -> tuple[bool, int] | None:
        if not tour_state.is_rental(sess.userid, guid):
            return None
        rec = tour_state.active(sess.userid, "level_012_north_sea")
        if not rec or not rec["active"]:
            return (False, 0)
        now = time.time()
        anchor = getattr(sess, "tour_clock_anchor", None)
        if anchor is None:
            # 没有进图锚点（登录后还没进图、或旧会话）时用账号累计在线
            # 时间，它和下一份 3/1 下发的 322 基准同源。绝不能回落模板
            # 3/1 的官服数值（229 分钟）：那会让 start 变成负数，船票
            # 显示的剩余时间远小于飞机票的剩余时间。
            online = max(0, int(playerstats.snapshot(sess.userid).get("online_seconds") or 0))
            clock = online * 24 / 60
        else:
            clock = anchor[0] + (now - anchor[1]) * 24 / 60
        # 705e30: D + min(start, C - 1) - (C - 1). This supplied
        # 120-hour boat ticket shows at most one 7200-minute segment;
        # each subsequent validation refreshes it within the tour's deadline.
        remaining = min(7200, rec["remaining_game_minutes"])
        start = math.ceil(clock - 1 - (7200 - remaining))
        log.info("3/7 租赁船票同步 guid=%s 旅行剩余=%d 分钟 客户端时钟=%.0f start=%d",
                 bytes(guid).hex(), remaining, clock, start)
        return (True, start)

    def _sync_tour_delta(self, sess: PlayerSession, result: dict) -> None:
        removed = result.get("removed_guids", [])
        if removed:
            self._push_removed_guids(removed)
            affected = set(removed) | set(result.get("changed_rods", []))
            for guid in affected:
                st = self._rig_states.pop((sess.userid, bytes(guid)), None)
                if st is not None:
                    self._release_bait_quota(st)
                    st["gen"] += 1
                self._push_jobs.pop(bytes(guid), None)
            if self._last_rig in affected:
                self._last_rig = None
        self._push_element_refresh(sess, [row["guid"] for row in result.get("added", [])])
        if result.get("changed_rods"):
            self._push_element_refresh(sess, result["changed_rods"])

    def _maintain_tours(self, sess: PlayerSession, *, force=False) -> None:
        now = time.time()
        if not hasattr(self, "_tour_check_at"):
            self._tour_check_at = {}
        # 每个会话第一次请求先把计时锚点推到当前时刻：下线/重连期间不计时。
        if not getattr(sess, "tour_online_started", False):
            tour_state.begin_session(sess.userid, now)
            sess.tour_online_started = True
            self._tour_check_at[sess.userid] = 0
            if tour_state.list_entitlements(sess.userid, now):
                # 客户端在地图选择界面初始化时会缓存水域访问状态；登录后
                # 尽早推一次含 1506 的 profile，避免重登直接进旅行图被拒。
                self._schedule_profile_push(sess, 0.5)
        next_check = self._tour_check_at.get(sess.userid, 0)
        if not force and now < next_check:
            return
        self._tour_check_at[sess.userid] = now + 5
        # 累加本会话在线时间（约 5 秒一次）。离线时没有会话，不累加。
        tour_state.tick(sess.userid, now)
        live = tour_state.list_entitlements(sess.userid, now)
        expired = tour_state.expire(sess.userid, now)
        self._sync_tour_delta(sess, expired)
        # 到期后必须重推 profile：307 的永久访问数组里还留着旅行图，
        # 不刷新的话客户端会一直显示「已拥有无限访问」并挡住正常购买。
        # 玩家离图后装备已被收回时 removed_guids 为空，所以按权益集合的
        # 变化判断，而不是只看被删除的物品。
        if not hasattr(self, "_tour_live_places"):
            self._tour_live_places = {}
        before = self._tour_live_places.get(sess.userid, set())
        current_places = {rec["place"] for rec in live}
        self._tour_live_places[sess.userid] = current_places
        if expired.get("removed_guids") or (before and not current_places):
            self._push_profile(sess)
        place = places.load(sess.userid)
        if place and any(r["place"] == place and r["active"] for r in live):
            result = tour_state.replace_missing(sess.userid, place, now)
            if result.get("added"):
                fishing_tours.equip_rentals(sess.userid, place)
            self._sync_tour_delta(sess, result)
            if place == "level_012_north_sea" and now >= getattr(self, "_tour_boat_refresh_at", 0):
                self._tour_boat_refresh_at = now + 60
                boats = [r["asset_guid"] for r in tour_state.asset_rows(sess.userid, place)
                         if r["item_id"].startswith(TICKET_PREFIX)]
                self._push_element_refresh(sess, boats)

    def _purchase_fishing_tour(self, args: bytes, sess: PlayerSession) -> bytes:
        try:
            decoded, _ = px.decode_args(args)
            params = [value for _, value in decoded]
        except (ValueError, UnicodeError, IndexError, struct.error):
            raise RpcError("钓鱼之旅购买参数无效。") from None
        result = fishing_tours.process_purchase(
            sess.userid, params, request_id=getattr(sess, "rpc_request_id", None))
        if not result["allowed"]:
            messages = {"insufficient_funds": "余额不足，无法购买钓鱼之旅。",
                        "price_mismatch": "价格已变化，请重新打开购买窗口。",
                        "purchase_limit": "此水域的钓鱼之旅最多购买三次。",
                        "limit_exceeded": "此水域的钓鱼之旅最多购买三次。"}
            raise RpcError(messages.get(result["reason"], "钓鱼之旅购买参数无效。"))
        self._tour_check_at = {}
        self._sync_tour_delta(sess, result)
        if result["charged"]:
            self._push_wallet(sess)
        return self._profile(sess)

    def _claim_spare_tackle(self, cmd: str, args: bytes, sess: PlayerSession) -> bytes:
        from rf4state import sparetackle as spare_state

        sparetackle.validate_request(args)
        kind = sparetackle.COMMANDS[cmd]
        specs, rig = sparetackle.preset(kind, accounts.starter_bait(sess.userid))
        try:
            result = spare_state.claim(
                sess.userid, kind, specs, rig,
                request_id=getattr(sess, "rpc_request_id", None), prepare=sparetackle.prepare)
        except Exception as exc:
            log.exception("%s 备用渔具发放失败，事务回滚", cmd)
            raise RpcError("备用渔具领取失败，本次未消耗领取机会，请稍后重试。") from exc
        if not result["allowed"]:
            if result["reason"] == "cooldown":
                minutes = max(1, (result["remaining"] + 59) // 60)
                raise RpcError(f"这类备用渔具已经领取，请约 {minutes} 分钟后再领取。")
            raise RpcError("备用渔具领取请求无效。")
        guids = [entry["guid"] for entry in result["entries"]]
        if result["awarded"] and kind == "float":
            try:
                self._prepare_baits(sess)
            except Exception:
                # Delivery has committed. A later normal inventory fetch can
                # finish compaction; do not report a rolled-back claim here.
                log.exception("备用渔具已发放，鱼饵归堆将在下次背包刷新重试")
        # The native Action ignores the response object. Push the assembled
        # inventory after commit, rebuilding current state on both retries.
        # This also avoids changing a rod that the player has already cast.
        self._schedule_rig_push(sess, result["rod_guid"], guids)
        log.info("%s 备用渔具 userid=%s kind=%s awarded=%s rod=%s",
                 cmd, sess.userid, kind, result["awarded"], result["rod_guid"].hex())
        return b"\x00"

    def _purchase_travel(self, cmd: str, args: bytes, sess: PlayerSession) -> bytes:
        try:
            decoded, _ = px.decode_args(args)
            params = [value for _, value in decoded]
        except (ValueError, UnicodeError, IndexError, struct.error):
            raise RpcError("地图购买参数无效。") from None
        result = map_travel.process_purchase(sess.userid, cmd, params)
        if not result["allowed"]:
            messages = {
                "insufficient_funds": "余额不足，无法完成购买。",
                "price_mismatch": "价格已变化，请重新打开购买窗口。",
                "price_unavailable": "此购买方式尚未配置有效价格。",
                "unsupported_package": "此访问套餐暂不支持购买。",
            }
            raise RpcError(messages.get(result["reason"], "地图或房屋购买参数无效。"))
        if result["charged"]:
            self._push_wallet(sess)
        if cmd == "3/37":
            # The permanent-access callback consumes the entire player profile.
            return self._profile(sess)
        # House callbacks ignore the void result; profile push updates the UI.
        self._push_profile(sess)
        return b"\x00"

    @baitinventory.serialized(session_index=2)
    def handle(self, cmd: str, payload: bytes, sess: PlayerSession) -> bytes | None:
        if admincontrol.policy(sess.userid)["banned"]:
            raise RpcError("该账号已被管理员封禁。")
        if cmd == "24/10" and admincontrol.policy(sess.userid)["muted"]:
            raise RpcError("该账号处于禁言期。")
        self.stats[cmd] = self.stats.get(cmd, 0) + 1
        args = payload[5:] if payload.startswith(px.REQUEST_PREFIX) else payload
        self._maintain_tours(sess, force=cmd in ("3/1", "3/7", "1/14", "1/17", "3/38", "4/8"))
        if cmd in ("3/7", "4/8"):
            progression.session_touch(sess.userid)
        if cmd == "3/9":
            # DTO309 reports cumulative activity, not an absolute energy level.
            try:
                activity = vitals_protocol.parse_activity(args)
            except ValueError:
                log.warning("拒绝无效的玩家活动上报 userid=%s", sess.userid)
                return None
            vital_state.update_activity(sess.userid, activity,
                                        request_id=getattr(sess, "rpc_request_id", None),
                                        air_temperature=self._air_temperature(sess))
            self._push_vitals(sess)
            return None
        if cmd == "3/13":
            # 野外厨房热饭：每个游戏日一次，回满体力/饱食/舒适。
            return self._eat_hot_meal(args, sess)
        if cmd == "3/38":
            return self._purchase_fishing_tour(args, sess)
        if cmd in sparetackle.COMMANDS:
            return self._claim_spare_tackle(cmd, args, sess)
        if cmd == "1/4":
            # A failed download must terminate the RPC, not leave bootstrap
            # waiting forever. The block layer verifies bytes and fallback hashes.
            index = datablocks.arg_index(args)
            if index is None:
                raise RpcError("登录数据块请求参数无效。")
            body = datablocks.block_payload(index)
            if body is None:
                log.error("登录数据块 %d 不可用，请检查服务端数据文件", index)
                raise RpcError("登录数据块 %d 不可用，请联系管理员检查服务端更新。" % index)
            log.info("1/4 下发数据块 %d（%d 字节）", index, len(body))
            return body
        if cmd == "1/5":
            # Advertise the verified override/original selected for every block.
            patched = datablocks.hashes_payload(self._tpl("1/5"))
            if patched is not None:
                return patched
        if cmd == "1/1":
            return self.tpl.get("1/1")
        if cmd == "1/2":
            # Native clock synchronization expects UTC FILETIME, not the date
            # captured in full.json. Condition DTO308 uses the same epoch.
            return px.enc_long(int((time.time() + vitals.FILETIME_EPOCH) * 10_000_000))
        if cmd == "3/1":
            return self._profile(sess)
        if cmd == "3/16":
            # 个人资料“奖赏”页打开时客户端发无参 3/16 并等待奖赏数组；
            # 之前没有处理分支、服务端不回包，界面一直停在“正在下载”。
            # 响应与个人资料 2003.fmpbnollnmf 同构（别名 185、DTO2015）。
            log.info("3/16 奖赏列表请求")
            return award_protocol.rewards_reply(sess.userid, args)
        if cmd == "3/17":
            return trophytables.trophies_reply(sess.userid, args)
        if cmd in ("28/1", "28/2"):
            # Both calls run during native model initialization, before the
            # player opens the page. They must not depend on optional replay
            # templates or inherit another account's expired event invoice.
            qualifications.validate_no_arguments(args)
            if cmd == "28/1":
                result = qualifications.catalogue_reply()
                log.info("资格目录：8 类常驻资格，56 阶段，168 项任务，%d 字节", len(result))
            else:
                result = qualifications.progress_reply(sess.userid)
                log.info("资格进度：无活动票据，%d 字节", len(result))
            return result
        if cmd in ("24/20", "24/21"):
            try:
                return (rankings.players_reply(args) if cmd == "24/20"
                        else rankings.records_reply(args))
            except (ValueError, UnicodeError):
                raise RpcError("排行榜请求参数无效。") from None
        if cmd in competitions.COMMANDS:
            # 原生比赛大厅：6/4 创建、6/2 当前大厅、6/1 列表筛选、6/3 成员
            # 快照、6/8 取消。未支持的赛事动作返回业务错误（RPC 错误应答），
            # 不吞掉请求，否则客户端会一直转圈或等 35 秒断线。
            return competitions.reply(cmd, args, sess.userid,
                                      request_id=getattr(sess, "rpc_request_id", None))
        if cmd in ("3/33", "3/37"):
            return self._purchase_travel(cmd, args, sess)
        if cmd == "3/2":
            return self._world_state(sess)
        if cmd == "24/18":
            return playerrecords.profile_reply(args, viewer_userid=sess.userid)
        if cmd == "3/40":
            # A success DTO also routes into native inventory. Do not replay
            # a sample award or acknowledge a change until its container is known.
            raise RpcError("奖项显示设置暂未支持。")
        if cmd == "24/19":
            return playerrecords.identity_reply(args)
        if cmd in chatrooms.COMMANDS:
            return chatrooms.reply(self, cmd, args, sess)
        if cmd == "24/3":
            return self._chat_room(sess)
        if cmd == "24/10":
            return self._send_chat(sess, args)
        if cmd in ("27/1", "27/2", "27/3", "27/4"):
            return self._card_action(cmd, args, sess)
        if cmd == "1/13":
            # 1/13（类型 206）是“当前地图信息”：模板给的是官服教学图
            # level_tutorial。客户端启动/大退重进时先拉它，用它初始化
            # 当前地图（随后 1/15 就带这个名字）。不改写的话客户端始终
            # 认为自己在模板地图里，last_place 记录后的 1/14 只影响
            # 那一次进图，进程重启后又回模板值。
            return self._level_info(sess)
        if cmd == "24/22":
            # 上次游玩记录：不回客户端 6 秒后主动 close（见 _player_state_response）。
            return self._player_state_response(args, sess)
        if cmd == "24/24":
            # 明星居民页：参数 = 水域 key，响应是 JSON 文本（不是 typed DTO）。
            # 客户端 RUINamedFishesExplorerPanel 按地图一页一页拉；
            # 没有实现前只会拿到官服模板的「没有明星居民」。
            place = namedfish.parse_place_arg(args) or places.load(sess.userid)
            if not place:
                log.warning("24/24 没解析出水域 args=%s", args[:48].hex())
                return namedfish.listing_payload("")
            payload = namedfish.listing_payload(place)
            log.info("24/24 明星居民 %s：%d 条", place, namedfish.state.count(place))
            return payload
        if cmd == "3/7":
            # 船票校验：BoatWatchDog.bmhjgikafko 发（hfobnkjnhmp 票类型,
            # Guid 船/票 guid）。不回时客户端等 120 秒才走失败分支，
            # 期间按 E 的黑屏一直卡着；回一张玩家背包里的有效票即可。
            return self._boat_ticket_response(sess, args)
        if cmd == "3/11":
            # 篝火点火（无参数）。客户端期望网络类型 802（gdalkjnfiep =
            # 800 + i32 截止时间），不回的话点篝火无反应。
            log.info("3/11 篝火点火 args=%s", args[:48].hex())
            return self._ignite_campfire(sess)
        if cmd == "5/1":
            # 世界状态里带 11 个技能大类 + 子技能等级（hbhfmnncgfk）。
            # 全部大类按账号数据下发进度、已分配点数和可用点数。
            src = self.tpl.get("5/1")
            if src is not None:
                out = skills.build_world_state(
                    src, items.layouts(), sess.userid,
                    reset_cost=SKILL_RESET_GOLD * 100)
                if out is not None:
                    return out
            return src
        if cmd == "5/2":
            # 技能加点：参数 (大类 id, 子技能 id)。客户端同步等待整棵
            # 技能树（网络类型 311），不回会导致 RTCP 序列卡死后断线。
            return self._learn_skill(sess, args)
        if cmd in ("5/3", "5/4"):
            # 5/3 = 返还某个大类的全部加点（参数：大类 id）；
            # 5/4 = 顶部“返还”按钮，返还所有大类。响应同样是 311。
            return self._reset_skill(sess, cmd, args)
        if cmd == "3/18":
            # 客户端进图后的初始化命令。4/4/4/5 不再携带已购物品，
            # 这里按每个连接补推一次；等到场景初始化完成后再推，
            # 否则客户端的物品队列还没准备好。
            # 同一个网络连接里玩家可以“退回主菜单再进入”（连接不断），
            # 客户端会重新发 3/18。每次 3/18 都标记“下一笔 1/14 是自动
            # 进图”，这样自动进图时才能按账号记录回到上次地图；没有这个
            # 标记就只能替换一次，第二次进游戏仍会回默认图。
            self._place_ready.add(sess.token)
            # 退回主菜单再进图（连接不断）同样要清掉上一张图的咬钩状态。
            self._reset_bite_state(sess, "进图 3/18")
            if sess.token not in self._synced_tokens:
                self._synced_tokens.add(sess.token)
                self._schedule_inventory_sync(sess)
            # 票的状态每次进图都要重推：切图时客户端会把票的“使用中”
            # 标志清掉，而全量补推每个连接只做一次（3/18 时算好的列表
            # 也可能还不含刚买的票）。
            self._schedule_ticket_sync(sess)
            return self.tpl.get("3/18")
        if cmd in ("3/30", "3/31"):
            # Native tutorial start/end callbacks consume DTO800. Older clients
            # can still send these after opting out: acknowledge without replaying
            # captured tutorial equipment, rewards or another fishing setup.
            return USE_ITEM_OK
        if cmd == "17/7":
            # 手持竿。请求带 guid 时回显并记录；不带 guid 时回账号当前
            # 手持竿。模板 17/7 里是官服玩家的 TL16（示例 ID），直接回模板
            # 会让客户端把手上那根竿换成它。客户端内存里残留的幽灵竿
            # （3/30 旧模板创建、4/4/库存里都没有）同样不认。
            guid = first_arg_guid(args)
            if guid is not None and self._element_for_guid(sess, guid) is None:
                real = self._held_rod_guid(sess) or self._inventory_rod(sess)
                log.warning("17/7 请求的竿 %s 不在账号物品里，改用 %s",
                            guid.hex(), real.hex() if real else "空")
                guid = real
            if guid is not None:
                self._held_rod = guid
                # 持久化“玩家选的竿”：之后 3/30/跳图按它重建钓组，
                # 每根竿的钓组类型与配件都跟着 guid 走。
                equipment.remember_rod(sess.userid, guid)
            else:
                guid = self._held_rod_guid(sess) or self._inventory_rod(sess)
            tpl = self.tpl.get("17/7")
            if tpl is not None and guid is not None:
                self._push_held_rod_rig(sess, guid)
                # 切到一根“钩上已经有鱼在等”的竿：补推 14/14（复用同一条
                # 鱼）。客户端只接受当前手持竿的咬钩，非手持竿回状态 6。
                self._maybe_repush_rod_bite(sess, guid)
                return replace_guid(tpl, guid)
            return tpl
        if cmd == "14/1":
            # 当前钓组。模板里也是官服玩家的 TL16（type 158），请求不带
            # guid 时改用账号手持竿，避免客户端把钓组切到幽灵竿上。
            guid = first_arg_guid(args)
            if guid is None:
                guid = self._held_rod_guid(sess) or self._inventory_rod(sess)
            tpl = self.tpl.get("14/1")
            return self._rig_float_response(tpl, sess, guid) if tpl is not None else None
        if cmd == "11/1":
            return self._equipment_slots(sess)
        if cmd in ("11/2", "11/3"):
            # 装备槽协议：136 对象 = {u16 槽位, Guid 物品}。11/1 列出装备槽，
            # 11/2 装、11/3 卸。槽 4 = 鱼竿；状态要持久化，否则重登会回模板。
            return self._equip_slot(sess, cmd, args)
        if cmd == "17/2":
            # 装配配件：把物品按类别绑到竿的钓组上，回执带更新后的竿元素。
            return self._rig_action(sess, cmd, args)
        if cmd in ("17/1", "17/3", "17/4", "17/6"):
            # 17/6 = 选鱼饵安装方式（四参以外与钓组操作同一响应 DTO 800）。
            return self._rig_action(sess, cmd, args)
        if cmd == "17/5":
            # 换竿梢（飞德/派克竿详情页的 Quivertips 列表）。逆向：
            # `bbpmdcodcee.ligapekkdgg(容器枚举, Guid, string)` 发 main=17
            # sub=5，参数 [容器, 竿 guid, 竿梢 systemId]；入口是
            # `RUIDetailQuivertipsTableItemView` 点击列表项。成功回调只弹
            # 本地化提示，详情页靠 800 回执里的竿元素刷新。
            return self._set_rod_tip(sess, args)
        if cmd in ("17/9",):
            # 17/9（bbpmdcodcee.hikfdalijmn）：参数 = [容器, 竿 guid,
            # 配件 guid(前导线等), type 23 对象]。实测：
            #   * 咬钩瞬间发 1 条；
            #   * **挂底/满红时每 0.1~0.6 秒一条**（力度条满红信号）；
            #   * 不回会让客户端等 35 秒后 communication error 断线。
            # 条数按竿累计（17/9 第一个参数是竿 guid），见 `_on_tension`。
            self._on_tension(sess, args)
            return USE_ITEM_OK
        if cmd in ("17/12", "17/13", "17/14", "17/15"):
            return self._save_rig_setting(sess, cmd, args)
        if cmd == "17/8":
            # 实测 17/8 回 Boolean 即可，客户端不报 cast 异常。
            log.info("17/8 -> 0e args=%s", args[:40].hex())
            return b"\x0e"
        if cmd == "1/10":
            # kclleloalii 0x589f40 requests sonar metadata by name; the generic
            # callback casts to djpmeflcchp (DTO15003). Boolean crashes the client.
            # No local sonar samples are available. Native SonarEquip 0xa74e47
            # explicitly accepts a null sample array and waits for another sample.
            params = parse_typed_args(args)
            if len(params) != 1 or not isinstance(params[0], str) or not params[0]:
                raise RpcError("地图元数据请求无效。")
            return dtomodel.encode_value(items.layouts(), {"type": 15003, "fields": {
                "bmghpaphpha": params[0], "anhigambmbn": None}})
        if cmd == "1/12":
            return self._map_info(args, sess)
        if cmd == "24/1":
            name = first_arg_string(args)
            if name:
                # Preserve the requested native nav/localization key. Update
                # occupancy from local sessions instead of official captures.
                return self._chat_room(sess, name)
            return self._chat_room(sess)
        if cmd in ("1/14", "1/17"):
            return self._enter_place(cmd, args, sess)
        if cmd == "14/2":
            # 本次抛竿的竿：响应必须按这根竿的钓组构造。多杆时用
            # `_last_rig` 会拿成最近一次抛竿的竿（响应错人）。
            cast_valid = False
            rig = self._rig_of(args)
            if len(args) >= 20 and args[0] == 0x03 and args[2] == 0x0C:
                if rig is None:
                    rig = bytes(args[3:19])
                if rig == TEMPLATE_TL16_HELD_GUID:
                    # 客户端残留的幽灵钓组：换成账号真实手持竿，否则
                    # 14/14 咬钩推送会把 TL16 再写回去。
                    rig = (self._held_rod_guid(sess) or self._inventory_rod(sess)
                           or rig)
                    log.warning("14/2 钓组是模板 TL16，改用 %s", rig.hex())
                self._assert_rig_usable(sess, rig)
                self._last_rig = rig
                progression.activate_happy_hour(sess.userid)
                # 钓组（含饵）已经抛入水中：脱钩补鱼依赖这个标记，直到
                # 这根竿 14/4 收线回岸才清掉。多杆时各竿分别维护。
                st = self._rig_state(sess.userid, rig)
                if st is not None:
                    self._release_bait_quota(st)
                    st["gen"] += 1
                    st["in_water"] = True
                    st["qualification_rig_type"] = None
                    st["landing_pending"] = False
                    # 新一杆：同 14/3，上一杆的鱼/回执/提竿计数全部作废。
                    # 手杆/路亚没有 14/3，只靠这里重置，否则第二次抛竿
                    # 会被「本竿已有客户端接受的鱼」守卫拦掉。
                    st["accepted_fish"] = None
                    st["accepted_silent"] = False
                    st["push_cfg"] = None
                    st["push_fish_guid"] = None
                    st["push_at"] = None
                    st["pushed_fish"] = None
                    st["fish_guid"] = None
                    st["fish"] = None
                    st["ack8_at"] = None
                    st["fight_state"] = None
                    st["fight_count"] = 0
                    st["fight_had_fish"] = False
                    st["rehook_until"] = 0.0
                    st["rehook_count"] = 0
                    st["rehook_pending"] = False
                    st["bite_lost"] = False
                    st["clicks"] = 0
                    # 本杆的咬钩判定（含海图「接口」的抽签）只做一次：
                    # 14/2/14/3/14/11 会多次调度同一杆；新抛竿时才重新抽签。
                    st["bite_pick"] = None
                    st["bite_pick_gen"] = None
                    st["wait_bite"] = None
                    st["cast_at"] = time.time()
                    # 新一杆：上一杆的钓组就位位与续口轮数作废。
                    st["anim_mask"] = 0
                    st["settled_at"] = 0.0
                    st["settled_now"] = False
                    # 底钓等待线程的归属标记（cast_at 变了，旧线程自动让位）。
                    st["bottom_wait_cast"] = None
                    st["bottom_wait_token"] = None
                    st["resume_rounds"] = 0
                    st["resume_at"] = 0.0
                    st["resume_silent"] = 0
                    st["resume_reason"] = ""
                    st["ack3_retries"] = 0
                    st["landed_prev_pending"] = False
                    st["env_fresh"] = False
                    # 新一杆清空路亚状态记忆：上一杆的收线/拖钓位不能当成
                    # 这一杆的状态（否则抛下去没收线也会出鱼）。
                    st["lure_recent_mask"] = 0
                    st["lure_mask_at"] = 0.0
                    st["lure_min_bite_at"] = 0.0
                    st["lure_bite_at"] = 0.0
                    # 每杆只抽一次。海图无作动放行 15%，淡水路亚用自己的配置。
                    roll = random.random()
                    st["sea_interface_ok"] = roll < baitplan.SEA_NO_ACTION_CHANCE
                    st["no_action_ok"] = roll < baitplan.lure_config()["no_state_chance"]
                    # 水深/作动**不要**在新一杆清空：14/2 之后 0.25 秒就要推
                    # 14/14，而 14/7 通常还没到；清空会让海图在「水深未知」
                    # 状态下放行任何水层的鱼（30 米鱼在 15 米接口）。同一钓点
                    # 水面固定，沿用上一杆的值，14/7 每秒会覆盖；切图/换竿/
                    # 断竿仍会在 _reset_bite_state / _end_broken_cast 里清空。
                    st["qualification_from_shore"] = None
                cast_valid = True
                dist = cast_distance(args)
                # 14/2 没有水深：`hkgndoipdlc` 是 RigConnector 目标长度
                # （卷线器线长 + 端部），随放线量/浮漂设置变化，不是钓点
                # 水深。水深由 14/7 的 `halihhfpmih` 在 _wear_reel 里补上；
                # 新一竿先清空，14/7 到达前按“未知”处理。
                cast_fields = cast_state(args) or {}
                if st is not None and "kojjcjhpejj" in cast_fields:
                    st["qualification_from_shore"] = not bool(
                        cast_fields.get("kojjcjhpejj"))
                cast_observation.record(self, sess, rig, args, dist, log,
                                        distance_min=CAST_DIST_MIN,
                                        distance_max=CAST_DIST_MAX)
                if st is not None:
                    # 新抛投解析失败时用配置兜底，不能沿用上一杆落点。
                    st["cast_dist"] = dist
                if dist is not None:
                    log.info("14/2 抛竿距离 %.2fm（14/14 的鱼生成在饵边，竿 %s）",
                             dist, rig.hex()[:8])
                # 兜底调度：**只有底杆会在抛竿后发 14/3**，手杆/浮漂/路亚
                # 的抛竿流程里没有 14/3（2026-10-31 实测：路亚抛竿后只有
                # 14/7/17/14/17/15，一条 14/3 都没有），只靠 14/3 触发的话
                # 表现为“手杆/路亚一直没鱼”。这里等 BITE_POLE_DELAY 秒再推；
                # 14/3 到达时会再次调 `_schedule_bite`（同一根竿的 gen+1
                # 把这一次作废），所以底杆不会被重复推，其它竿也不受影响。
                #
                # 淡水路亚（用户 2026-11-16 口径）：饵落水 1~3 秒内不会咬钩。
                # 首推延迟改用 lure_state.json 的 min_delay_s（默认 1~3 秒
                # 随机），并且把最晚出鱼时刻记到 lure_min_bite_at——状态
                # 在首推前就满足也不能提前推 14/14。
                pole_delay = BITE_POLE_DELAY
                try:
                    # 只读钓组记录判断钓法；这里不能用 _load_rig（会按当前
                    # 背包元素初始化钓组），14/2 的响应随后才下发完整钓组。
                    rig_state = rigs.load(sess.userid, rig) or {}
                except Exception:  # noqa: BLE001 - 读不到就按原兜底延迟
                    log.exception("14/2 读取钓组类型失败")
                    rig_state = {}
                rig_type = int(rig_state.get("type") or 0)
                if rig_type and baitplan.style(rig_type) == "路亚":
                    lo, hi = baitplan.lure_config()["min_delay_s"]
                    pole_delay = random.uniform(lo, hi)
                    if st is not None:
                        st["lure_min_bite_at"] = time.time() + pole_delay
                pole_hook, pole_strength = self._rig_hook(sess, rig)
                self._schedule_bite(rig, sess.userid, delay=pole_delay,
                                    hook_guid=pole_hook,
                                    hook_strength=pole_strength,
                                    distance=st["cast_dist"] if st else dist,
                                    in_water=True,
                                    wait_bottom=True)
                log.info("14/2 已抛竿（竿 %s）：%.1f 秒后兜底推 14/14"
                         "（若期间没有 14/3）", rig.hex()[:8], pole_delay)
            # 响应必须是玩家自己的完整钓组（竿 + 钩 + 饵 + 线）：客户端
            # 靠它知道水里挂的是什么。只发竿会让它当成“空钩”，既不会
            # 进入等待咬钩状态（14/14 被跳过），收线还会直接结算鱼获。
            payload = self._throw_response(sess, rig or self._last_rig)
            if payload is not None:
                if cast_valid:
                    self._record_cast(sess, rig, dist)
                log.info("14/2 抛竿响应按账号钓组构造（%d 字节）", len(payload))
                return payload
            payload = self._sanitize_rig_arrays(self.tpl.get("14/2"), sess)
            if payload is not None and cast_valid:
                self._record_cast(sess, rig, dist)
            return payload
        if cmd == "4/1":
            cid = container_id(args)
            if cid == cardcollection.CONTAINER:
                # The card explorer has no gameplay quantity cap. Pagination
                # bounds wire sizes; capacity uses the native Int32 maximum.
                return storage_info(len(cardcollection.storage_guids(sess.userid)), 0x7fffffff, 0)
            if cid == CORF_CONTAINER:
                # 官服三次会话都是 0/100/150；容量按用户要求放宽（见 keepnet）。
                return storage_info(*keepnet.capacity(sess.userid))
            if cid is not None and cid != BACKPACK_CONTAINER:
                return storage_info(0, 0, 0)
            # 与 4/4 返回的 guid 数量保持一致：模板背包 + 已购物品。
            return self._backpack_info(sess)
        if cmd == "4/4":
            cid = container_id(args)
            if cid == cardcollection.CONTAINER:
                try:
                    return cardcollection.page(sess.userid, *cardprotocol.parse_page(args))
                except (ValueError, UnicodeError) as exc:
                    raise RpcError("卡牌列表请求无效。") from exc
            if cid == CORF_CONTAINER:
                # 鱼护：裸 Guid 数组（客户端 marker 0x06 读法），guid 是
                # 鱼自己的 cahhdnicmbn——14/5 入护时客户端登记的也是这个 guid。
                # 必须按 offset/count 切片：586 条时客户端会无限翻页，
                # 鱼护界面永远「正在下载」（同背包 4/4，见 parse_container_page）。
                bounds = parse_container_page(args)
                if bounds is not None:
                    return keepnet.page(sess.userid, *bounds)
                return keepnet.page(sess.userid)
            if cid is not None and cid != BACKPACK_CONTAINER:
                # 空容器分页：06 00 00。其它容器不返回物品，
                # 否则客户端会把背包内容当成那个容器显示。
                return b"\x06\x00\x00"
            return self._backpack_page(sess, args)
        if cmd == "4/5":
            cid = container_id(args)
            if cid == cardcollection.CONTAINER:
                try:
                    return cardcollection.details(sess.userid, cardprotocol.parse_details(args))
                except (ValueError, UnicodeError) as exc:
                    raise RpcError("卡牌详情请求无效。") from exc
            if cid == CORF_CONTAINER:
                # 鱼护详情：03 02 "61" count + 裸 type 25 鱼对象。
                return keepnet.details(sess.userid, parse_guid_array(args))
            if cid is not None and cid != BACKPACK_CONTAINER:
                return b"\x03\x02\x36\x31\x00\x00"
            return self._backpack_details(sess, args)
        if cmd == "22/1":
            # 商店货架：参数是 store id（atm_01 / tool_store_01 / fishing_store_01 ...）。
            # 官服响应 = 03 03 "140" + u16 count + bkcgemhagon 对象序列。
            store_id = first_arg_string(args)
            payload = stores.store_payload(store_id)
            log.info("22/1 store=%r 返回 %d 条", store_id, struct.unpack_from("<H", payload, 5)[0])
            return payload
        if cmd in ("22/2", "22/3"):
            # 购买：22/2 银币 / 22/3 金币。参数 = store id、item id、总价（分）。
            # 响应类型 mihapfolljh（网络 id 804），字段 lpkikacogfe(string)
            # 非空时客户端会弹“已购买 xxx”提示；物品数组里同时带上购买物，
            # 客户端在回执阶段就能入库（4/22 推送作为兜底，同 guid 幂等）。
            parsed = parse_purchase(args)
            item = parsed[1] if parsed else None
            guid = None
            stack = 1
            total = 0
            granted = False
            if parsed is not None:
                store, item, total = parsed
                deliver_id, deliver_qty = items.delivery_for(item)
                if deliver_id != item:
                    stackable, amount = items.stackable(deliver_id), None
                else:
                    stackable, amount = purchase_semantics(item)
                deliver_qty = max(1, int(deliver_qty))
                if items.length_based(deliver_id):
                    deliver_qty = 1
                # Never charge for an item that cannot be represented to the
                # client. The price and stock must match our advertised row.
                if items.supports(deliver_id):
                    self._prepare_baits(sess)
                    with stores.purchase_stock(store, item, total,
                                               gold=(cmd == "22/3")) as reservation:
                        if reservation is not None:
                            entries = inventory.purchase(
                                sess.userid, deliver_id, price=total,
                                qty=deliver_qty, amount=amount, stackable=stackable,
                                currency="gold" if cmd == "22/3" else "money")
                            if entries:
                                reservation["committed"] = True
                                guid, stack = entries[0]
                                granted = True
                    if granted:
                        if stackable:
                            self._schedule_item_push(guid, deliver_id, count=stack)
                        else:
                            self._push_many([(deliver_id, g, n) for g, n in entries])
                        log.info("购买成功 store=%r item=%r -> %r x%d 费用=%d %s",
                                 store, item, deliver_id, deliver_qty, total, cmd)
                if not granted:
                    log.info("购买被拒 store=%r item=%r 价格=%d cmd=%s",
                             store, item, total, cmd)
                    item = None
            # 官服顺序：先 2/3 推扣款后的余额（网络类型 324），再回 804 回执。
            # 客户端 HUD 的银币/金币数字只认这条推送，不推的话购买后数字不动。
            if granted:
                self._push_wallet(sess)
            # 注意：不要在购买后主动 push 3/1——3/1 是「请求资料」命令，
            # 服务端主动推（CALL_REQUEST）会让客户端把它当成待响应请求，
            # 实测购买后界面无反应、连接异常（2026-10-31）。
            return self._purchase_response(item, guid, count=stack, sess=sess,
                                           total=total if parsed is not None else 0)
        if cmd == "9/3":
            # 使用铲子/长柄勺挖饵：请求只带工具 guid，回归 803（含获得的
            # 鱼饵与大类最新进度）。未回包时客户端不弹“挖到饵”且会卡住。
            return self._dig_bait(sess, args)
        if cmd == "9/4":
            return self._craft_quote(sess, args)
        if cmd == "9/1":
            # 制作/烹调：请求是 omnkladbina（配方 id + 工具/材料槽的 guid），
            # 响应同样是 803。不回会让制作界面一直转圈（用户说的“卡住”）。
            return self._cook(sess, args)
        if cmd == "22/4":
            # 使用物品（工具）的备用入口，同一套挖饵逻辑，回 800。
            return self._dig_bait_800(sess, args)
        if cmd == "22/5":
            # 全局船票/房屋销售表（不区分商店）。
            payload = stores.sale_payload()
            log.info("22/5 返回 %d 条", struct.unpack_from("<H", payload, 5)[0])
            return payload
        if cmd == "22/6":
            # 商店时间戳同步（参数：store 名 + int64 时间戳）。客户端会同步
            # 等待响应，不回复约 35 秒后抛 HermesError communication error
            # 并主动发 CLOSE，表现为“未连接到游戏服务器”。
            # 响应是 typed value 序列（首字节即类型）。客户端反序列化器里
            # case 0x0e 就是 Boolean 且值恒为 true，不读值字节；多发一个
            # 字节会被当成下一个值（T_OBJECT）去查类型字典并抛 KeyNotFound。
            return b"\x0e"
        if cmd == "4/7":
            return self._drop_items(sess, args)
        if cmd == "14/4":
            # 收线（14/4）。是否上鱼只看**最后一条 14/8 的搏鱼快照**：
            # 客户端把鱼拉到岸边时 d0/d1 会从 ≈2.0 掉到 1.0~1.95，同时
            # 重量字段 >0。客户端在这一刻**不会**发 14/12（实测 05:43:50、
            # 05:49:08、05:56:07 三例都只发一条靠岸的 14/8 然后直接收杆），
            # 所以之前“等 14/12 状态 8”的判定永远漏鱼；而 14/12 状态 8
            # 只是“鱼实体已创建（咬钩成立）”，拿它当上鱼会让空钩/脱钩后
            # 也弹收鱼界面。
            uid = sess.userid
            # 收线的是哪根竿：14/4 的第一个 guid 就是竿 guid。多杆搏鱼时
            # 只能用**这根竿**最后的 14/8 快照判定上鱼，拿别根竿的快照
            # 会出现「A 收线弹出 B 的鱼」。
            rig = self._rig_of(args)
            st = self._rig_state(uid, rig)
            # Validate before consuming PVA/bait or awarding a new catch. A
            # committed catch can still replay its idempotent receipt after
            # later equipment damage; it must not consume gear a second time.
            committed = bool(st and st.get("fish_guid") and
                             progression.catch_awarded(uid, st["fish_guid"]))
            if (st and st.get("in_water") and
                    (st.get("accepted_fish") or st.get("fish")) and
                    fight_landed(st.get("fight_state")) and not committed):
                self._assert_rig_usable(sess, rig)
            # 收线前先记下这根竿这一轮有没有真的抛出去过：PVA 棒按
            # “收杆扣 1 个”结算，只有抛过竿的那一轮才扣（重复的 14/4
            # 第二次进来时 in_water 已经是 False，不会重复扣）。
            was_in_water = bool(st["in_water"]) if st is not None else False
            landing_before = dict(st) if st is not None else None
            snap = st["fight_state"] if st is not None else None
            cfg = None
            fish_guid = None
            # 这条「上鱼」是不是从「判定离场/咬钩超时」的旧鱼历史里捞回来的。
            # 2026-11-17 实机：12 秒咬钩超时判定鱼没在钩上并重排后，客户端
            # 仍咬着旧鱼，14/8 回报旧鱼重量，14/4 用被清历史兜底反查把旧鱼
            # 结算成上鱼。鱼获/经验照常结算（防止真拉上来的鱼丢掉），但这类
            # 鱼玩家没有真正看到上鱼界面，不能发公屏纪录播报，否则就是
            # 用户反馈的「只上了一条 3.239，却多播两条 3.4 公斤」。
            landed_from_lost = False
            if st is not None:
                st["fight_state"] = None
            landed = False
            if snap is not None:
                d0, d1, kg = snap
                has_fish = fight_landed(snap)
                # A replayed client snapshot is insufficient to create another
                # fish/reward. Require this server's live cast and fish record.
                if has_fish and was_in_water and st is not None:
                    history = list(st.get("pushed_fish") or ())
                    lost_history = [c for c in (st.get("lost_fish_history") or ()) if c]
                    for lost in lost_history:
                        if all(lost is not cfg for cfg in history):
                            history.append(lost)
                    cfg = match_landed_fish(
                        st["accepted_fish"], st["fish"], history, kg)
                    landed_from_lost = bool(
                        cfg is not None and any(cfg is lost for lost in lost_history))
                    st["landed_prev_pending"] = False
                    if cfg is not None:
                        fish_guid = cfg.get("_bite_guid")
                        if fish_guid is None and cfg is st["accepted_fish"]:
                            fish_guid = st["fish_guid"]
                landed = isinstance(fish_guid, bytes) and len(fish_guid) == 16
                if not landed and was_in_water and has_fish:
                    hist = [
                        "%s@%s" % (
                            round(cfg_physical_kg(c) or 0.0, 3),
                            (c.get("_bite_guid") or b"")[:4].hex() or "no-guid")
                        for c in (st.get("pushed_fish") or ()) if isinstance(c, dict)
                    ] if st is not None else []
                    lost = [
                        round(cfg_physical_kg(c) or 0.0, 3)
                        for c in ((st or {}).get("lost_fish_history") or ())
                        if isinstance(c, dict)
                    ]
                    log.warning("14/4 无法唯一识别钩上的鱼，竿=%s 重量=%.3fkg "
                                "prefer=%s acc=%s 历史=%s 被清历史=%s",
                                rig.hex()[:8] if rig else "?", kg,
                                "1" if (st or {}).get("landed_prev_pending") else "0",
                                "1" if (st or {}).get("accepted_fish") is not None else "0",
                                hist, lost)
                log.info(
                    "14/4 搏鱼快照 竿=%s d0=%.3f d1=%.3f 鱼=%.2fkg -> %s",
                    rig.hex()[:8] if rig else "?", d0, d1, kg,
                    "钩上有鱼 -> 上鱼" if landed else "钩上没鱼",
                )
            # 收线回岸 = **这根竿**本轮结束：饵已经不在水里，脱钩补鱼的
            # 上下文全部作废（补鱼线程也会借此自动放弃）；其它竿不受影响。
            if st is not None:
                # 立即取消本竿等待中的推送/确认窗口，避免收杆后旧线程
                # 又把 accepted_fish 写回来，或向下一轮抛竿推送旧鱼。
                st["gen"] += 1
                st["push_fish_guid"] = None
                st["push_at"] = None
                st["fight_count"] = 0
                st["in_water"] = False
                st["ack8_at"] = None
                st["fight_had_fish"] = False
                st["rehook_until"] = 0.0
                st["rehook_count"] = 0
                st["rehook_pending"] = False
                st["bite_lost"] = False
                st["landed_prev_pending"] = False
                # 「离场旧鱼」只在本轮 14/4 反查时有效：收杆即本轮结束，
                # 必须丢弃，否则累积的旧鱼会在下一杆按重量反查时被误认成
                # 当前鱼（既会影响鱼获身份，也会让正常鱼的纪录播报被吞掉）。
                st["lost_fish_history"] = None
                # 没收上鱼 = 钩上的鱼已经跑了/收走了，必须把本轮的鱼状态
                # 清掉；不清的话旧鱼会残留到下一杆，窗口判定又把它覆盖成
                # 新抽到的鱼，结算就和玩家真正拉的那条对不上
                # （2026-11-01 12:18：未上鱼收线后旧鱼 21.252kg 残留，随后
                # 被 15.857kg 的窗口误判覆盖）。
                # 上鱼的情况会在 landed 分支里取完 cfg 之后再清，不能在这里清。
                if not landed:
                    self._release_bait_quota(st)
                    st["accepted_fish"] = None
                    st["accepted_silent"] = False
                    st["fish"] = None
                    st["push_cfg"] = None
                    st["pushed_fish"] = None
            # PVA 棒（类别 30）是“抛一次用一根”的打窝棒：收杆就扣 1 个，
            # 与这一杆有没有上鱼无关。必须放在未上鱼 return 之前，否则
            # 空钩收杆永远不扣（用户反馈的“PVA 棒无法消耗”）。
            if was_in_water and not committed and not landed:
                try:
                    self._consume_pva(sess, rig)
                except Exception:  # noqa: BLE001
                    log.exception("收杆扣 PVA 棒失败")
            # 没上鱼就绝不能回带鱼获的 14/4：客户端收到带 type 25 的响应会
            # 直接打开上鱼结算界面（「空钩直接上鱼」）。这里**不依赖任何
            # 测试开关**——以前写成 `self._bite_cfg is not None`，一关
            # bite_fish.json 就退化成回放模板，空钩照样弹鱼获。
            if not landed and self._reel_state is not None:
                # 这份官服「收线完成」响应里带的是别人的 TL16（pbhkmflbgfb
                # 数组 + 竿坯/手柄子件，container=0）。原样回放会让客户端
                # 把它登记成背包物品：渔竿列表多出一根重登就消失、抛竿后
                # 又冒出来的幽灵竿。和其它模板响应一样先过一遍 TL16 替换。
                payload = self._sanitize_rig_arrays(self._reel_state, sess)
                log.info("14/4 未上鱼 -> 返回收线状态响应（%dB）",
                         len(payload or b""))
                return payload
            if not landed:
                raise RpcError("收线响应模板不可用，请重新抛竿。")
            if landed:
                try:
                    payload = self._sanitize_rig_arrays(self.tpl.get("14/4"), sess)
                    # 每次上鱼都换一个新的鱼 guid 并登记到 catch_pending：
                    # 玩家在鱼获界面点「入护」时客户端发 14/5（钓组 guid + 鱼 guid），
                    # 服务端靠这个 guid 查出这条鱼的鱼种/重量/长度/体型档。
                    # 沿用官服模板里的固定 guid 会让所有鱼共用同一条记录。
                    if st is not None:
                        st["fish_guid"] = fish_guid
                        st["accepted_fish"] = None
                        st["fish"] = None
                        st["push_cfg"] = None
                        st["pushed_fish"] = None
                    place_now = places.load(sess.userid)
                    # 鱼对象上的两个 UI 标签按**鱼种表 + 实际重量**算：
                    #   hcgnofefffh（+0xd0）1 未达标 / 2 达标 / 3 稀有鱼 /
                    #     4 超级稀有鱼（客户端青色「超级稀有鱼」）
                    #   bnldkolamai（+0x9c）0 常见 / 1 罕见 / 2 极其罕见
                    #     （客户端粉色「罕见鱼种」）
                    # 表里没有该鱼种时沿用 bite_fish.json 的配置值。
                    cfg = dict(cfg)
                    if "_bite_guid" not in cfg and not cfg.get("namedfish_id"):
                        grade = fish_market.grade_code(place_now, cfg["species"], cfg["weight_g"])
                        if grade is not None:
                            cfg["catch_fish_size"] = grade
                    rarity = fish_market.rarity_code(place_now, cfg["species"])
                    if rarity is not None:
                        cfg["catch_rarity"] = rarity
                    # 只采样一次捕获时刻，协议、鱼护排序和新鲜度共享它。
                    caught_at = time.time()
                    # 在记账前验证鱼包，模板失配不能先发放经验再返回旧鱼。
                    catch_payload = bitefish.rewrite_catch(
                        payload, cfg, fish_guid, caught_at=caught_at)
                    profile_before = self._profile(sess)
                    catchidentity.verify_catch(catch_payload, cfg, fish_guid)
                    catchprogress.validate_profile(profile_before)
                    # 饵要从本杆真实钓组里取：鱼护详情的「鱼饵」一栏就是
                    # 鱼对象的 `jnbeeajgopa`，沿用官服模板会永远写“蚯蚓”。
                    bait = ((cfg.get("bait_policy") or {}).get("caught_bait")
                            or (self._rig_bait(sess, rig) if rig else None))
                    # Persist the fish, XP ledger and account progress in one
                    # transaction. No sell/keep request can award XP again.
                    if os.path.normcase(os.path.abspath(corf.DB)) != os.path.normcase(os.path.abspath(accounts.DB)):
                        raise ValueError("catch and XP must use the same database")
                    corf.conn()  # initialize before taking the award write lock
                    card_state.conn()
                    record_state.conn()
                    catchrecords.conn()  # establish the public reset before inserting this fish
                    recordnotifications.conn()
                    skill_state.conn()
                    rod_id = self._system_id_of(sess, rig) if rig else None
                    method = skill_state.rod_fishing_style(rod_id)
                    # 竿类型枚举（celffbjpmma）：资格按类别只认自己的竿型，
                    # 手竿的鱼不能推进纺车/飞德/鲤鱼等其它资格。
                    qualification_rod_type = (
                        playerrecords.casting_equipment_types(rod_id, None)[0]
                        if rod_id else None)
                    # 竿力量标签（超轻/轻/中…），轻/超轻资格按它判定。
                    qualification_rod_power = (
                        items.rod_power(rod_id) if rod_id else None)
                    # 主线材质（手竿 4502「尼龙线或碳塑线」）与线强度
                    # （同一条件的「线强度 1.5 公斤以下」）。钓组状态里
                    # line 是主线的 guid；读不到就传 None，按未知放宽。
                    qualification_line_style = None
                    qualification_line_strength = None
                    try:
                        rig_state = self._load_rig(sess, rig) if rig else None
                        line_guid = (rig_state or {}).get("line")
                        if isinstance(line_guid, (bytes, bytearray)) and len(line_guid) == 16:
                            line_id = self._system_id_of(sess, bytes(line_guid))
                            qualification_line_style = items.line_kind(line_id)
                            qualification_line_strength = items.strength_of(line_id)
                    except Exception:  # noqa: BLE001
                        log.exception("读取主线材质/强度失败，资格线材判定按未知处理")
                    skill_bonus = self._skill_bonus(sess.userid, rig)
                    categories = (skill_bonus or {}).get("categories") or ()
                    skill_template = self.tpl.get("5/1")
                    skill_thresholds = {
                        int(cat): skills.thresholds(skill_template, items.layouts(), int(cat))
                        for cat in categories}
                    ruler_thresholds = bitefish.ruler_thresholds(cfg, place_now)
                    card_reward = {}
                    qualification_changed = False
                    # 本次鱼实际推进到的资格阶段条件；14/4 只回传这一批，
                    # 上鱼界面才不会把历史任务全部弹成“刚完成”。
                    qualification_advanced = set()
                    # 拟饵尺寸档（3102/3301/3402 的“小拟饵”）：物品定义
                    # +0x6C。放在结算事务外查，第一次会加载定义表。
                    qualification_lure_size = baitkinds.lure_size(bait)
                    qualification_game_hour = weather.game_hour(int(caught_at))
                    def register_catch(connection):
                        nonlocal qualification_changed
                        corf.remember_catch(
                            sess.userid, fish_guid, cfg["species"],
                            int(cfg["weight_g"]), float(cfg["length_m"]),
                            int(cfg.get("catch_fish_size") or 0), place_now, bait,
                            rarity=cfg.get("catch_rarity"), connection=connection,
                            caught_at=caught_at,
                            namedfish_id=cfg.get("namedfish_id"))
                        ranking_state.record_capture(
                            sess.userid, fish_guid, bait=bait,
                            fish_size=cfg.get("catch_fish_size"), connection=connection)
                        record_state.record_capture(
                            connection, sess.userid, fish_guid, species=cfg["species"],
                            weight_g=int(cfg["weight_g"]), length_m=float(cfg["length_m"]),
                            grade=cfg.get("catch_fish_size"), rarity=cfg.get("catch_rarity"),
                            bait=bait, place=place_now, caught_at=caught_at,
                            # 统计页「鱼竿种 / 钓组种」的分组依据：本竿真实
                            # 竿型枚举与钓组类型枚举（不按当前装备回填）。
                            rod_type=qualification_rod_type,
                            rig_type=(st.get("qualification_rig_type") if st else None))
                        award_state.sync(sess.userid, connection=connection)
                        qualification_changed = qualificationawards.record_catch(
                            connection, sess.userid, fish_guid,
                            st.get("qualification_rig_type") if st else None,
                            qualification_rod_type,
                            qualification_rod_power,
                            advanced=qualification_advanced,
                            line_style=qualification_line_style,
                            cast_dist=(st.get("cast_dist") if st else None),
                            depth_m=(st.get("qualification_depth_m") if st else None),
                            game_hour=qualification_game_hour,
                            line_strength=qualification_line_strength,
                            lure_size=qualification_lure_size,
                            animation=(st.get("qualification_animation") if st else None),
                            from_shore=(st.get("qualification_from_shore") if st else None)
                        ) or qualification_changed
                        card_reward.update(carddrops.award_catch(
                            sess.userid, fish_guid, cfg["species"],
                            int(cfg["weight_g"]), place=place_now,
                            connection=connection, now=int(caught_at)))
                        recordnotifications.prepare(connection, sess.userid, fish_guid)
                    prepared = {}
                    def prepare_result(connection, result):
                        # Build the complete response before commit. Decoration
                        # uses a prepared profile, never another DB write lock.
                        saved_fish = connection.execute(
                            "SELECT caught_at FROM catch_pending WHERE userid=? AND guid=? "
                            "UNION ALL SELECT caught_at FROM corf WHERE userid=? AND guid=? LIMIT 1",
                            (sess.userid, fish_guid, sess.userid, fish_guid)).fetchone()
                        result_payload = catch_payload
                        if saved_fish and saved_fish["caught_at"] != caught_at:
                            result_payload = bitefish.rewrite_catch(
                                payload, cfg, fish_guid, caught_at=saved_fish["caught_at"])
                        # 会员 ×2 与欢乐时光 ×2 同样作用于技能进度（用户口径：
                        # 每条鱼 0.1% 在两者都生效时按 ×4 计入）。
                        skill_multiplier = (
                            float(result["breakdown"].get("premium_multiplier") or 1)
                            * float(result["breakdown"].get("happy_hour_multiplier") or 1))
                        skill_awards = skill_state.award_catch_in_transaction(
                            connection, sess.userid, fish_guid, categories,
                            skill_thresholds, award=result["awarded"],
                            multiplier=skill_multiplier)
                        skill_categories = skills.build_categories_array(
                            skill_template, items.layouts(), sess.userid,
                            snapshot=skill_state.snapshot_in_transaction(connection, sess.userid))
                        if skill_categories is None:
                            raise ValueError("cannot encode authoritative catch skills")
                        # Native record markers compare this fish to the prior
                        # best. The inserted fish already updates every board
                        # atomically; exclude it only from this comparison.
                        records = catchrecords.ranges(
                            sess.userid, cfg["species"], place_now, caught_at,
                            connection=connection, exclude_catch=(sess.userid, fish_guid))
                        result["skill_points_gained"] = skillpoints.gained(
                            result["previous_level"], result["level"])
                        # 饮品加成行（酒兴 / 经验加倍）：经验总额已经含倍率，
                        # 这里只让结算面板把来源显示出来。旧流水没有 drink
                        # 明细时返回空表，保持原样。
                        drink_detail = result["breakdown"].get("drink") or {}
                        after_profile = build_profile(
                            profile_before, sess.userid, sess.nickname, result["level"],
                            trophies=record_state.trophy_count(sess.userid, connection),
                            spare_points=skillpoints.available(sess.userid, connection=connection),
                            premium_until=progression.premium_until(sess.userid),
                            **self._profile_xp_fields(result))
                        after_profile = self._inject_entitlements(after_profile, sess)
                        after_profile = playerrecords.inject_profile(
                            after_profile, sess.userid, connection=connection)
                        bonus_rows = drinkxp.bonus_rows(drink_detail)
                        # 结算面板底部的「奖励」行由 310.dmcgapifbdm 决定（客户端
                        # nhmpebihacm 只给 fopbhlmkcpe=9 的元素建卡）；这里的 kind
                        # 仍取 kDlg_Catched_Bonus_* 行序，经验值在 811/306 里。
                        reward_detail = dict(drink_detail)
                        # 全局上鱼经验倍率（catch_xp_multiplier）属于基础经验的一部分，
                        # 先乘进 base_xp，奖励卡片的百分比才与总经验同尺度。
                        reward_detail["base_xp"] = (
                            (result["breakdown"].get("base_xp") or 0)
                            * (result["breakdown"].get("catch_xp_multiplier") or 1))
                        reward_rows = drinkxp.reward_rows(reward_detail)
                        reward_detail["total_xp"] = result["catch_xp"]
                        reward_detail["breakdown"] = result["breakdown"]
                        reward_detail["rod_id"] = rod_id
                        result_bonus_items = drinkxp.result_bonus_items(reward_detail)
                        # 801 的资格进度字段（deocnichdpi.gjadbgfnnef）驱动
                        # 上鱼结算界面的“任务进度/任务完成”提示。官服模板是
                        # 空的，这里换成刚写入的本次进度；必须在 inject 之前，
                        # 因为 inject 按当前 payload 的字段区间做替换。
                        result_payload = bitefish.replace_qualification(
                            result_payload,
                            qualifications.progress_object(
                                sess.userid, connection,
                                conditions=qualification_advanced))
                        prepared["payload"] = catchprogress.inject(
                            result_payload, result, after_profile,
                            skill_awards=skill_awards, skill_categories=skill_categories,
                            primary_category={"float": 1, "spin": 2, "bottom": 3, "sea": 11}.get(method),
                            card_reward=cardcollection.reward_object(
                                sess.userid, card_reward, connection=connection),
                            ruler={**ruler_thresholds, **records},
                            bonus_rows=bonus_rows, reward_rows=reward_rows,
                            reward_alias=drinkxp.reward_alias(),
                            result_bonus_items=result_bonus_items)
                    xp = progression.award_catch(
                        sess.userid, fish_guid, cfg["species"], int(cfg["weight_g"]),
                        place=place_now, fishing_method=method,
                        equipment_ids=(rod_id,) if rod_id else (),
                        now=int(caught_at), on_award=register_catch, on_result=prepare_result)
                    # Publish only after COMMIT succeeds. A later optional push
                    # failure must retain both this fish and its complete XP UI.
                    payload = prepared["payload"]
                    sess.level = xp["level"]
                    if st is not None:
                        st["landing_pending"] = False
                    # 客户端不接受 28/2 服务器主动推送（Player.log 报
                    # Not implemented 190 并通信错误，结算界面卡住），
                    # 资格进度只走客户端打开资格页时的 28/2 请求。
                    # The same saved card is now in the native result reward
                    # array for animation and personal card storage for ownership.
                    if card_reward.get("rolled"):
                        log.info("14/4 卡牌判定 fish=%s species=%s grade=%s probability=%.6f "
                                 "roll=%.6f item=%s storage=%s",
                                 fish_guid.hex(), cfg["species"], card_reward["grade"],
                                 card_reward["probability"], card_reward["roll"],
                                 card_reward.get("item_id") or "none", card_reward["storage"])
                    drink_detail = xp["breakdown"].get("drink") or {}
                    log.info("14/4 经验 +%d，总经验 %d，等级 %d，酒类加成 +%.1f%%（%d 口）",
                             xp["gain"], xp["total"], xp["level"],
                             float(drink_detail.get("percent") or 0.0),
                             int(drink_detail.get("portions") or 0))
                    log.info("14/4 上鱼登记 guid=%s %s %.3fkg %.2fm 稀有等级=%s 罕见性=%s 饵=%s（%s）",
                             fish_guid.hex(), cfg["species"],
                             cfg["weight_g"] / 1000.0, cfg["length_m"],
                             cfg.get("catch_fish_size"),
                             cfg.get("catch_rarity"), bait or "?",
                             place_now or "?")
                except Exception as exc:  # noqa: BLE001
                    # Never respond with the sample fish after a failed award.
                    # Preserve this catch for an explicit retry, but invalidate
                    # every old worker and suppress late bite/fight messages.
                    if st is not None and landing_before is not None:
                        generation = st["gen"]
                        st.update(landing_before)
                        st["gen"] = generation
                        st["landing_pending"] = True
                    log.exception("14/4 结算失败，保留当前鱼待重试，不回放模板鱼")
                    raise RpcError("本次鱼获结算失败，鱼获尚未扣除，请重试；若仍失败请提供服务端日志。") from exc
                # Only a committed catch consumes bait/wear. Do not send
                # inventory mutations while a failing result is being built.
                if xp["awarded"]:
                    try:
                        self._publish_record_notices(sess, fish_guid,
                                                     notify=not landed_from_lost)
                    except Exception:  # noqa: BLE001
                        log.exception("领取鱼获纪录通知失败 userid=%s", sess.userid)
                    if cfg.get("randomized"):
                        try:
                            biterandom.pity_bump(sess.userid)
                        except Exception:  # noqa: BLE001
                            log.exception("发鱼保底计数失败")
                    for action in (self._consume_pva, self._consume_bait):
                        try:
                            action(sess, rig)
                        except Exception:  # noqa: BLE001
                            log.exception("结算成功后的钓具消耗失败：%s", getattr(action, "__name__", type(action).__name__))
                    try:
                        # 磨损要带本次咬钩的 cfg：海钓多饵钓组只磨鱼真正
                        # 咬中的那一组软饵/配件（见 `_wear_fish`）。
                        self._wear_fish(sess, rig, cfg)
                    except Exception:  # noqa: BLE001
                        log.exception("结算成功后的钓具消耗失败：_wear_fish")
                return payload
        if cmd == "14/5":
            # 入护（鱼获界面点「入护」）。参数 = (钓组 guid, 鱼 guid)。
            # 官服同一会话里同一条鱼在 14/4 的容器字段是 4，在 14/5 的
            # 响应里变成 5：服务端要把这条鱼登记进容器 5 并回 type 800。
            # 不能回放官服模板（那是别人钓到的 crucian 191g），否则客户端
            # 会把一条不存在的鱼加进鱼护，刷新后消失。
            return self._keep_fish(sess, args)
        if cmd == "14/6":
            # 放生（鱼获界面另一个按钮）。带名字 = 给蓝冠鱼命名并放水，
            # 这条鱼变成该水域的明星居民；不带名字就是普通放生。
            return self._release_fish(sess, args)
        if cmd == "4/8":
            # 使用/打开物品（实测点盒子后客户端发 4/8：容器 id + 物品 guid）。
            # 回执必须是 800；食物扣份数，盒子拆包，体力另经 2/2 同步。
            log.info("4/8 使用物品 args=%s", args[:48].hex())
            # Normalize legacy bait before a box/grant transaction starts.
            self._prepare_baits(sess)
            return self._use_item(sess, args)
        if cmd in ("15/1", "15/2"):
            # 拟饵组件（钩子）的安装/更换：
            #   15/1 = 容器 + 拟饵 guid + 槽位 + 钩子 guid
            #   15/2 = 容器 + 拟饵 guid + 物品类别(12 钩子) + 钩子 guid
            # Player.log 实证期望网络类型 800（pcnefbpgdhl），回 Boolean 会
            # 抛 `Unable to cast Boolean to pcnefbpgdhl`。
            return self._swap_lure_hook(sess, cmd, args)
        if cmd == "4/9":
            # 背包里的物品操作（容器, 操作, 目标状态, guid[]）。实测是
            # “我的最爱”收藏切换：物品 DTO 的 dbgaheblmei bit0。
            # 客户端同步等待 800（pcnefbpgdhl），回 Boolean 会抛
            # `Unable to cast Boolean to pcnefbpgdhl`。
            return self._pack_op(sess, args)
        if cmd == "21/1":
            # 工作坊可维修装备列表：动态按装备槽/钓组构造，不能回放官服
            # 别人的固定 guid（被丢弃后客户端没有物品对象 → 明细页 NRE）。
            return self._repair_list(sess)
        if cmd == "21/2":
            # 工作坊单件装备的部件明细：504 的部件 guid 必须与该物品
            # DTO 里的嵌套子件一致。
            return self._repair_parts(sess, args)
        if cmd == "21/3":
            return self._repair_preview(sess, args)
        if cmd == "21/4":
            return self._repair_submit(sess, args)
        if cmd in ("20/1", "20/2", "20/3", "20/4"):
            # 鱼市（fmarket）：20/1 = 询价（302[]），20/2 = 卖出（303[]），
            # 20/3 = 挂单列表（301[]），20/4 = 购买挂单（300）。价格按
            # data/fish_prices.json + 用户口径的倍率算，别再回放官服模板
            # （那是别人账号的鱼，价格与本服鱼护里的鱼无关）。
            return self._market(sess, cmd, args)
        if cmd in self.extra:
            # 其它商店类界面（workshop 工作坊、kitchen 餐厅）：
            # 官服都是请求-响应模式，不回会 35 秒后断线。这里回放官服响应。
            payload = self.extra[cmd]
            return payload
        if cmd in RESPOND_BOOL:
            # 3/8/3/10/1/15 没有业务回调，但必须占住 RTCP 序列；回 Boolean。
            log.info("%s -> 0e args=%s", cmd, args[:32].hex())
            return b""
        if cmd == "14/11":
            # 14/11 = **提竿**（参数 `04 00 0c <钓组 guid> 0c <鱼 guid>`，
            # 玩家在鱼咬钩后点击提竿时发出），不是抛竿：咬钩期间它不出现，
            # 提竿瞬间才有一条，紧跟着 14/9（右键抬杆）、14/8、14/12。
            #
            # 所以这里**不能**再调度 14/14，否则玩家一提竿就会重刷一条鱼。
            # 真正的抛竿是 14/2（带落点坐标），14/3 是抛竿动作完成。
            # 提竿只影响**这根竿**的搏鱼状态，另一根竿在水里等咬钩/搏鱼
            # 都不受影响。
            rig = self._rig_of(args)
            st = self._rig_state(sess.userid, rig)
            if st is not None and st.get("landing_pending"):
                return None
            self._reset_snag_state(sess, rig)
            if st is not None:
                st["pull_seconds"] = 0.0
                st["clicks"] = 1
                st["bite_at"] = time.time()
                st["fight_count"] = 0
                st["fight_state"] = None
                # 提竿 = 开始真正的搏鱼，14/8 的 w 从这里重新观察
                # （脱钩补鱼用的是“先见过鱼、后来 w 变 0”这个组合）。
                st["fight_had_fish"] = False
                # 玩家已经提竿：这尾鱼确实在钩上，取消咬钩保持超时。
                st["hold_deadline"] = 0.0
            if isinstance(rig, (bytes, bytearray)) and len(rig) == 16:
                self._last_rig = bytes(rig)
            if st is None or st["ack8_at"] is None:
                pushed = st["push_at"] if st is not None else None
                log.warning(
                    "14/11 提竿时本轮还没收到 14/12 状态 8（鱼还没咬钩，"
                    "客户端会报状态 1）。竿=%s 推送后 %.1f 秒",
                    rig.hex()[:8] if rig else "?",
                    time.time() - pushed if pushed else -1.0)
            log.info("14/11 提竿（竿=%s 鱼 guid=%s）",
                     rig.hex()[:8] if rig else "?",
                     args[-16:].hex() if len(args) >= 16 else "?")
            return None
        if cmd == "14/9":
            # 14/9 有两种语义（实测 2026-10-29）：
            #   * 鱼咬钩：1 条，随后 14/12 上鱼；
            #   * **右键抬杆/摇竿**：每次右键一条，挂底时连续出现。
            # 挂底状态下累计提竿次数，达到 3~6 次就把拟饵从钓组摇下来
            # （客户端重建钓组，物理卡住的对象消失，从而脱困）。
            # 第一个 guid 是竿：多杆时挂底/提竿按竿各算各的。
            rig = self._rig_of(args)
            st = self._rig_state(sess.userid, rig)
            if st is not None and st.get("landing_pending"):
                return None
            if self._is_snagged(sess, rig):
                if st is not None:
                    st["snag_clicks"] += 1
                    clicks = st["snag_clicks"]
                    if st["snag_threshold"] is None:
                        st["snag_threshold"] = random.randint(
                            SNAG_RELEASE_MIN, SNAG_RELEASE_MAX)
                    threshold = st["snag_threshold"]
                    log.info("竿 %s 挂底提竿 %d/%d 次", rig.hex()[:8],
                             clicks, threshold)
                    if clicks >= threshold:
                        self._release_snag(sess, clicks, rig)
                return None
            if st is None:
                return None
            # 咬钩 / 拉鱼提竿：累计次数（第一次是咬钩本身，之后每次右键
            # 抬杆 +1）。上鱼时用它折算本轮受力时长。
            st["clicks"] += 1
            # 玩家已经提竿/抬杆：这尾鱼确实在钩上，取消咬钩保持超时。
            st["hold_deadline"] = 0.0
            if st["clicks"] == 1:
                now = time.time()
                st["bite_at"] = now
                st["pull_seconds"] = 0.0
                # 新一轮咬钩：清掉挂底受力计数
                st["tension_since"] = now
                st["tension_last"] = now
                st["tension_count"] = 0
                # 14/8 的“见过鱼”从这一轮重新记（脱钩补鱼依赖它）
                st["fight_had_fish"] = False
            else:
                log.info("竿 %s 拉鱼提竿 %d 次", rig.hex()[:8], st["clicks"])
            return None
        if cmd == "14/7":
            # 收线/放线状态（每秒一包）：摩擦片按线杯转动的圈数消耗。
            self._wear_reel(sess, args)
            return None
        if cmd == "14/12":
            # 14/12 = 客户端对 14/14 的“处理结果”上报（参数 = 钓组 guid +
            # 鱼 guid + boekjmipdgb 状态对象）。实测状态（153 条抓包 + 开源版
            # 官服日志交叉核对）：
            #   8 = 第一次：客户端创建了鱼实体（鱼开始靠近/试探饵）；
            #       同一尾鱼之后的 8 也可能落在“鱼实体离场”路径上；
            #   3 = 没创建鱼（钓具不在“已抛竿待咬钩”状态）；
            #   6 = 鱼实体已经进入当前钓组、等待刺鱼（不是“拒收”）；
            #   1/2/5/7 = 这一尾鱼离开钓组/空钩/脱钩（不区分是否上过钩）。
            # **没有任何状态代表“钓到鱼”**：上鱼只看 14/4 前最后一条
            # 14/8 的鱼重量 + 靠岸距离（见 14/4 分支）。
            # 开源版官服实证：f0 本身不区分鱼是否上过钩，是否算脱钩以
            # 服务端记录的提竿/搏鱼证据为准（`_fish_left_rearm`）。
            state = bite_event_state(args)
            # 回执要记到发这条包的竿上：A 竿的 3/6 不能打断 B 竿的推送
            # 循环（否则 B 竿被反复重推、客户端连建多条鱼）。
            rig = self._rig_of(args)
            st = self._rig_state(sess.userid, rig)
            if st is not None:
                st["seen"] += 1
            event_args = parse_typed_args(args)
            event_fish = event_args[1] if len(event_args) > 1 else None
            if (st is None or not st["in_water"] or st.get("landing_pending")
                    or not isinstance(event_fish, bytes) or len(event_fish) != 16
                    or event_fish != st.get("fish_guid")
                    or event_fish != st.get("push_fish_guid")):
                log.info("14/12 忽略非当前咬钩回执：竿=%s 鱼=%s 状态=%s",
                         rig.hex()[:8] if rig else "?",
                         event_fish.hex()[:8] if isinstance(event_fish, bytes) else "?",
                         state)
                return None
            if state == 6:
                # 开源口径（2026-11-16 对照本机日志）：6 = 鱼实体**已经进入
                # 当前钓组、等待刺鱼**，不是"没建鱼"。本机 6 次状态 6 之后
                # 100% 在 60 秒内同竿搏到正重量（14/8），说明鱼确实在钩上。
                # 所以：按成功保留 accepted/pushed，**不重推、不删历史**——
                # 旧实现把 6 当拒收清掉，玩家拿起竿/收线时结算不到，就是
                # 「咬钩确认却没有鱼」的来源。
                if st is not None:
                    st["acks"] += 1
                    st["ack6"] += 1
                    st["rejected_at"] = time.time()
                    if st.get("push_cfg") is not None:
                        st["accepted_fish"] = st["push_cfg"]
                        st["accepted_silent"] = False
                    if st["ack8_at"] is None:
                        st["ack8_at"] = time.time()
                    # 鱼已建立：取消所有续口/重绑等待；玩家一直不提竿时
                    # 靠咬钩保持超时兜底重排。
                    st["resume_at"] = 0.0
                    self._arm_hold_timeout(st)
                log.info("14/12 状态 6：鱼已在钓组里，按成功保留（竿=%s）",
                         rig.hex()[:8] if rig else "?")
                return None
            if state == 3:
                # 开源口径：3 = 客户端还没接收鱼实体，**保留当前鱼并延迟
                # 重推同一尾**（最多 2 次），不能当鱼已离场。本机日志里
                # 状态 3 还没出现过，这条路径按防御性实现。
                if st is not None:
                    st["acks"] += 1
                    st["ack3"] += 1
                    st["rejected_at"] = time.time()
                    # 保留 pushed_fish（14/4 还要按重量反查），只让下一次
                    # 调度不再把这条当成"客户端已接受"。
                    if (st["accepted_fish"] is not None
                            and st["accepted_fish"] is st.get("push_cfg")):
                        st["accepted_fish"] = None
                        st["accepted_silent"] = False
                    st["ack8_at"] = None
                    st["hold_deadline"] = 0.0
                    retries = int(st.get("ack3_retries") or 0) + 1
                    st["ack3_retries"] = retries
                    if retries <= 2:
                        self._arm_bite_resume(st, "status3", 6.0, 6.0)
                    else:
                        st["resume_at"] = 0.0
                        log.info("14/12 状态 3 连续 %d 次，放弃这尾鱼，等重新"
                                 "抛竿（竿 %s）", retries,
                                 rig.hex()[:8] if rig else "?")
                log.info("14/12 状态 3：客户端尚未接收鱼实体（竿=%s）",
                         rig.hex()[:8] if rig else "?")
                return None
            if state == 8:
                pushed = None
                first_ack = st is not None and st["ack8_at"] is None
                if first_ack:
                    st["ack8_at"] = time.time()
                    # 客户端确认建过鱼：重新计算切竿重绑次数，并登记咬钩
                    # 保持超时（玩家一直不提竿时兜底重排，避免假咬钩卡死）。
                    st["rebind_count"] = 0
                    self._arm_hold_timeout(st)
                    # 状态 8 确认客户端创建鱼实体，搏鱼另由 14/8 确认。
                    # 必须用「这次推送的 cfg」而不是 st["fish"]：后者可能
                    # 已被后续调度覆盖成另一条鱼。
                    cur = st.get("push_cfg")
                    if cur is not None:
                        st["accepted_fish"] = cur
                        # 客户端确认过的鱼：静默接受标记作废。
                        st["accepted_silent"] = False
                        # 迟到的状态 8 说明鱼确实建好了：取消切竿重绑。
                        if st.get("resume_reason") == "rebind":
                            st["resume_at"] = 0.0
                    pushed = st["push_at"]
                    log.info("14/12 状态 8：鱼实体已创建（竿=%s%s）",
                             rig.hex()[:8] if rig else "?",
                             "，推送后 %.1f 秒" % (time.time() - pushed)
                             if pushed else "")
                    return None
                # 同一尾鱼第二次及以后的 8：开源版官服日志里 8 也会出现在
                # 「未中钩离场」路径上。隔了几秒、没有搏鱼证据、也没有状态 6
                # （6 已证明鱼在钓组里等待刺鱼）时按离场处理；其余重复 8
                # 按幂等重建忽略，不能清掉刚建好的鱼。
                since = time.time() - float(st.get("ack8_at") or 0.0)
                if (since >= BITE_LEFT_REPEAT_S
                        and not st.get("clicks")
                        and not st.get("fight_count")
                        and not st.get("ack6")):
                    log.info("14/12 重复状态 8（首次后 %.1fs）：按鱼离场处理",
                             since)
                    self._fish_left_rearm(sess, st, rig, state)
                else:
                    log.info("14/12 重复状态 8：幂等重建，忽略（竿=%s）",
                             rig.hex()[:8] if rig else "?")
                return None
            log.info("14/12 状态 %s：客户端报告空钩/脱钩/鱼离场", state)
            if state in (1, 2, 5, 7):
                # 已匹配当前实际推送的鱼：按有没有提竿/搏鱼证据分流
                # （见 `_fish_left_rearm`），未提竿的试探性离场按官方
                # 静默处理，不记脱钩、不立刻补同一条。
                self._fish_left_rearm(sess, st, rig, state)
            return None
        if cmd == "14/3":
            # 14/3 = 抛竿动作完成（竿归位、落点信息清空：参数是
            # `02 00 0c <钓组 guid> 01 13 ...`，type 19 的字段全 0）。
            #
            # 这是客户端真正进入“已抛竿、等咬钩”（`FishingSet.opmmalbglpl`
            # == 2）的时刻：日志里它稳定在 14/2 之后 5.5 秒出现，之后到
            # 玩家收线（14/4）之间的十几秒才是咬钩窗口。14/2 之后立刻推
            # 14/14 时饵还在空中/竿还在手上，客户端只会回一条 14/12
            # 状态 5（直接出鱼获）。
            rig = self._rig_of(args) or self._held_rod_guid(sess)
            if isinstance(rig, (bytes, bytearray)) and len(rig) == 16:
                rig = bytes(rig)
                # 只重置**这根竿**的搏鱼/补鱼上下文：14/3 是这根竿抛竿
                # 动作完成，不能把同账号其它竿正在进行的咬钩清掉。
                st = self._rig_state(sess.userid, rig)
                # Only 14/2 starts a cast. A late rod-ready event after
                # collection or a scene change must not create another fish.
                if st is None or not st["in_water"] or st.get("landing_pending"):
                    log.info("14/3 ignored: no active cast for rod %s", rig.hex()[:8])
                    return None
                self._last_rig = rig
                # 14/3 名义上是「抛竿动作完成」，但实测它会在**搏鱼途中**
                # 再来一条：2026-11-01 18:58:37/39/41 已经在报 14/8，42.9
                # 又发了一条 14/3。此时按「新一杆」重置并重抽鱼，会把
                # 客户端钩上已经建好的那条换掉（18:58 案例：模型是
                # a.sleeper 0.078kg，14/3 重抽 n.pike 4.570kg 并被客户端
                # 回状态 6 拒绝，14/4 却按新鱼结算——收鱼界面与拉鱼模型
                # 是两条不同的鱼）。
                # 真正的新抛竿一定会先有 14/2，而 14/2 已经把本竿状态清
                # 干净了，所以这里跳过不会漏掉新一杆。
                busy = st is not None and (
                    st["rehook_pending"]
                    or st["bite_lost"]
                    or st["accepted_fish"] is not None
                    or (st["push_cfg"] is not None and st["push_at"] is not None)
                    or st["fight_count"] > 0
                    or st["fight_state"] is not None)
                if st is not None and not busy:
                    self._release_bait_quota(st)
                    st["fight_count"] = 0
                    st["fight_state"] = None
                    st["ack8_at"] = None
                    # 新一杆：饵已入水，脱钩补鱼的计数从头算。
                    st["fight_had_fish"] = False
                    st["rehook_until"] = 0.0
                    st["rehook_count"] = 0
                    # 上一杆那条鱼的全部痕迹作废：不清的话新调度会被
                    # `_schedule_bite` 的「本竿已有客户端接受的鱼」守卫拦掉，
                    # 表现为同竿第二次抛竿永远没有鱼；`fish` 也要清，否则
                    # 切竿补推会把上一杆的鱼再推出来。
                    st["accepted_fish"] = None
                    st["accepted_silent"] = False
                    st["push_cfg"] = None
                    st["push_fish_guid"] = None
                    st["push_at"] = None
                    st["pushed_fish"] = None
                    st["fish_guid"] = None
                    st["fish"] = None
                    st["clicks"] = 0
                    # 14/3 是客户端真正「饵已入水、开始等咬钩」的时刻，
                    # 此时 14/7 的水深/作动已经更新：允许重新判定一次
                    # （14/2 时可能还在用上一杆的水深）。
                    st["bite_pick"] = None
                    st["bite_pick_gen"] = None
                    # 新一杆的钓组就位位与续口轮数从头算。
                    st["anim_mask"] = 0
                    st["settled_at"] = 0.0
                    st["resume_rounds"] = 0
                    st["resume_at"] = 0.0
                    st["resume_silent"] = 0
                    st["resume_reason"] = ""
                    st["ack3_retries"] = 0
                    st["landed_prev_pending"] = False
                if busy:
                    # 兜底推送可能早于真正入水，被状态 3/6 明确拒绝。
                    # 此时归位消息允许再试，但仍复用原鱼，不能重抽换 GUID。
                    if (st["push_at"] is not None
                            and st["rejected_at"] >= st["push_at"]
                            and st["accepted_fish"] is None
                            and st["ack8_at"] is None
                            and not st["fight_count"]
                            and st["fight_state"] is None):
                        self._maybe_repush_rod_bite(sess, rig, delay=BITE_CAST_DELAY)
                        return None
                    log.info("14/3 竿归位：竿 %s 本轮已在咬钩/搏鱼中"
                             "（accepted=%s fight=%d），保留现有鱼不重抽",
                             rig.hex()[:8],
                             "1" if st["accepted_fish"] is not None else "0",
                             st["fight_count"])
                else:
                    hook, hook_strength = self._rig_hook(sess, rig)
                    self._schedule_bite(rig, sess.userid,
                                        delay=BITE_CAST_DELAY,
                                        hook_guid=hook,
                                        hook_strength=hook_strength,
                                        distance=st["cast_dist"] if st else None,
                                        in_water=True,
                                        wait_bottom=True)
            return None
        if cmd == "14/8":
            # 搏鱼状态上报（约 2 秒一条）。前三个 float = d0、d1、钩上那条
            # 鱼的重量（kg）。14/4 收线时用最后一条快照判定鱼是否被拉到
            # 岸边（客户端不会为此发 14/12）。
            #
            # 完整 payload 也打出来：14/8 里除了前面三个 float，剩下的字节
            # 可能带鱼的位置/方向，是排查「鱼不动」的唯一双向抓手（日志
            # 默认只打 36 字节，看不到后半段）。
            # 每个 14/8 都带竿 guid：多杆同时搏鱼时快照各存各的。
            uid = sess.userid
            rig = self._rig_of(args)
            st = self._rig_state(uid, rig)
            if st is not None and (st["rehook_pending"] or st.get("landing_pending")):
                # This replacement has not been sent yet. Any fight snapshot
                # still describes the lost fish, not the pending new GUID.
                log.info("14/8 忽略补鱼等待期的旧搏鱼快照，竿=%s", rig.hex()[:8])
                return None
            if st is not None:
                st["fight_count"] += 1
                st["fight_last"] = time.time()
            log.info("14/8 完整 args=%s", args.hex())
            snap = fight_snapshot(args)
            if snap is not None:
                if st is not None:
                    st["fight_state"] = snap
                self._maybe_rehook(sess, args, snap, rig=rig)
            return None
        if cmd in NO_RESPONSE:
            return None
        tpl = self.tpl.get(cmd)
        if tpl is None and cmd not in NO_RESPONSE:
            # 没模板又不在免回复列表的命令会让客户端同步等待后断线，
            # 打日志便于定位缺口（4/9、22/6 就是这样发现的）。
            log.warning("未处理的命令 %s 不回复 args=%s", cmd, args[:48].hex())
        return tpl
