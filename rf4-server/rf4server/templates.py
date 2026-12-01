"""响应模板与动态字段修补。

模板来源: live 抓包（同一客户端版本 4.0.25034）。
静态数据（目录、地图、货币表）直接复用；个人字段（userid/昵称/等级）动态生成。
"""

from __future__ import annotations

import json
import os
import struct
import time

from rf4server import dtomodel, tutorial, weather

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL_DIR = os.path.join(ROOT, "data", "templates")

# 公开测试夹具的 TeleStick TL16。它出现在
# 4/4/4/5、3/30、14/2、14/4、14/1、17/7 等模板里，客户端会把它当成
# 玩家自己的物品创建出来。4/4 的 guid 顺序与 4/5 元素一一对应，剔除
# 时必须两边按同一 index 删，否则 _backpack_template_map 整体错位。
TEMPLATE_TL16_GUID = bytes.fromhex("00f00000000000000000000000000000")
TEMPLATE_TL16_HELD_GUID = bytes.fromhex("01f00000000000000000000000000000")
TEMPLATE_TL16_DEF = 15133


def _load(name: str) -> dict[str, dict]:
    path = os.path.join(TPL_DIR, name + ".json")
    if not os.path.exists(path):
        return {}
    raw = json.load(open(path, encoding="utf-8"))
    return {k: {"payload": bytes.fromhex(v["payload"]), "len": v["len"]} for k, v in raw["templates"].items()}


def _load_hex(name: str, key: str) -> dict[str, bytes]:
    path = os.path.join(TPL_DIR, name + ".json")
    if not os.path.exists(path):
        return {}
    raw = json.load(open(path, encoding="utf-8"))
    return {k: bytes.fromhex(v["payload"]) for k, v in raw.get(key, {}).items()}


class Templates:
    def __init__(self):
        self.low = _load("low")
        self.full = _load("full")
        self._strip_template_tl16()
        # 优先小号模板（等级 2，地图 level_002）
        self.merged = dict(self.full)
        self.merged.update(self.low)
        # 跳图：每张地图的 1/12 响应（地图对象，类型 205）
        self.maps = _load_hex("maps", "maps")
        # DTO205 contains scene name, weather and flags, not spawn coordinates.
        # Reuse the local freshwater weather model for the internal penalty
        # scene; do not publish it as an ordinary purchasable travel map.
        if "level_ban" not in self.maps and "level_001_lake" in self.maps:
            raw = self.maps["level_001_lake"]
            _, obj, end = dtomodel.decode_value(dtomodel.Layouts(), raw)
            if end != len(raw) or obj.get("type") != 205:
                raise ValueError("惩戒地图母版必须是完整 DTO205")
            lo, hi = obj["fields"]["_off"]["nhjofmmmngl"]
            name = b"level_ban"
            self.maps["level_ban"] = raw[:lo] + bytes([len(name)]) + name + raw[hi:]
        # Historical capture for offline protocol comparisons only. 24/27 is
        # a real chat message, never a keepalive or a live response template.
        self.keepalive = _load_hex("keepalive", "pushes")
        # 导航点：24/1 必须按名字回应，否则客户端会无限重试
        self.navs = _load_hex("navs", "navs")
        # 4/5 里可复制的简单物品对象（type 100），懒加载
        self._item_template: tuple[bytes, int] | None = None
        # 4/22 推送模板（type 131），懒加载
        self._push_template: tuple[bytes, int] | None = None
        # 天气计划按 (地图, 天编号, 规则版本) 缓存；模板里是 2026-10-25 的旧天编号。
        # 规则文件改了必须让旧结果失效，否则改配置后要等重启或跨天才生效。
        self._weather_cache: dict[tuple[str, int, float], bytes] = {}

    def _strip_template_tl16(self) -> None:
        """从 4/4/4/5 模板背包里删掉官服玩家的 TeleStick TL16。

        `low.json` 的 4/4 第 31 项、`full.json` 的第 1 项就是它。客户端
        打开背包会把它当成玩家自己的竿渲染出来（丢弃过的也会「突然
        多出来」）。4/4 的 guid 顺序与 4/5 的元素一一对应，两边必须按
        同一 index 删：只删一边会让 `_backpack_template_map` 整体错位，
        客户端把别的物品卡片渲染成 TL16，同时原物品消失。
        """
        lay = dtomodel.Layouts()
        for base in (self.full, self.low):
            page = base.get("4/4")
            det = base.get("4/5")
            if not page or not det:
                continue
            p4 = page["payload"]
            p5 = det["payload"]
            if not p4 or p4[0] != 0x06 or p5[:4] != b"\x03\x02\x36\x31":
                continue
            n4 = struct.unpack_from("<H", p4, 1)[0]
            n5 = struct.unpack_from("<H", p5, 4)[0]
            if len(p4) != 3 + n4 * 16:
                continue
            guids = [p4[3 + i * 16: 3 + (i + 1) * 16] for i in range(n4)]
            elems: list[bytes] = []
            pos = 6
            ok = True
            for _ in range(n5):
                start = pos
                try:
                    _k, _v, pos = dtomodel.decode_value(lay, p5, pos)
                except Exception:  # noqa: BLE001
                    ok = False
                    break
                elems.append(p5[start:pos])
            if not ok or len(elems) != len(guids):
                continue
            drop: set[int] = set()
            for i, el in enumerate(elems):
                if len(el) < 5 or el[0] != 0x01:
                    continue
                tid = struct.unpack_from("<I", el, 1)[0]
                if tid != 157:
                    continue
                try:
                    fields, _end = dtomodel.decode_body(lay, tid, el, 5)
                except Exception:  # noqa: BLE001
                    continue
                if int(fields.get(dtomodel.FIELD_DEF) or 0) == TEMPLATE_TL16_DEF:
                    drop.add(i)
            if not drop:
                continue
            kept_guids = [g for i, g in enumerate(guids) if i not in drop]
            kept_elems = [e for i, e in enumerate(elems) if i not in drop]
            page["payload"] = (b"\x06" + struct.pack("<H", len(kept_guids))
                               + b"".join(kept_guids))
            page["len"] = len(page["payload"])
            det["payload"] = (b"\x03\x02\x36\x31" + struct.pack("<H", len(kept_elems))
                              + b"".join(kept_elems))
            det["len"] = len(det["payload"])

    def get(self, cmd: str) -> bytes | None:
        item = self.merged.get(cmd)
        return item["payload"] if item else None

    def push_item_template(self) -> tuple[bytes, int] | None:
        """4/22 推送模板（官服抓包原样，type 131 装备对象）。

        客户端的 4/22 handler 只接受 type 131（peomolgjoeh）元素；
        type 100（fhnkampepof）会被判为 count 与数据长度不符。
        返回 (payload, guid 偏移)。
        """
        if self._push_template is not None:
            return self._push_template or None
        path = os.path.join(TPL_DIR, "item_push.json")
        try:
            raw = json.load(open(path, encoding="utf-8"))["4/22"]
            payload = bytes.fromhex(raw["payload"])
            self._push_template = (payload, int(raw["guid_offset"]))
        except Exception:  # noqa: BLE001
            self._push_template = (b"", 0)
        return self._push_template or None

    def backpack_item_template(self) -> tuple[bytes, int] | None:
        """一个最简单的 type 100 物品对象，以及其中 guid 字段的偏移。

        4/5 响应 = 03 02 "61" + u16 count + count × (01 + u32 typeid + body)，
        元素顺序与 4/4 的 guid 顺序一一对应。新购物品复制模板里一个
        type 100 对象（字段最少、无嵌套引用），只替换其中的 guid。

        返回 (元素字节, guid 的 flag 偏移)；guid 编码为 1 字节 flag +
        16 字节 guid，flag 为 0 表示空 guid。找不到时返回 None。
        """
        if self._item_template is not None:
            return self._item_template or None
        payload = self.get("4/5")
        best: tuple[bytes, int] | None = None
        if payload:
            needle = b"\x01\x64\x00\x00\x00"
            pos = payload.find(needle)
            while pos >= 0:
                end = type100_end(payload, pos)
                if end is not None:
                    off = type100_guid_offset(payload, pos)
                    if off is not None:
                        # 取第一个可解析的 type 100 对象：模板里它是地图类
                        # （+0x10 物品定义 id 最小），复制它显示为地图。
                        best = (payload[pos:end], off - pos)
                        break
                pos = payload.find(needle, pos + 1)
        self._item_template = best or (b"", 0)
        return best

    def get_full(self, cmd: str) -> bytes | None:
        item = self.full.get(cmd)
        return item["payload"] if item else None

    def map_object(self, name: str | None) -> bytes | None:
        """地图对象（DTO205），天气计划的天编号已同步到当前游戏日。

        模板是 2026-10-25 抓包，计划里的天编号 98482 已经过期，客户端
        查不到当前天气就不肯切换天气（Player.log 每 25 秒报一次
        ``current & next weather info not found``）。这里按天缓存改写结果，
        跨天后自动重新生成。
        """
        if not name:
            return None
        raw = self.maps.get(name)
        if not raw:
            return None
        now = time.time()
        day = weather.day_number(now)
        version = weather.rules_version()
        key = (name, day, version)
        cached = self._weather_cache.get(key)
        if cached is None:
            cached = weather.refresh(raw, now=now)
            # 只保留最近两天、当前规则版本，避免无限增长。
            self._weather_cache = {
                k: v for k, v in self._weather_cache.items()
                if k[1] >= day - 1 and k[2] == version}
            self._weather_cache[key] = cached
        return cached

    def map_object_raw(self, name: str | None) -> bytes | None:
        """未刷新天气计划的地图对象。

        1/14/1/17 的响应用 ``base[5 + 地图对象长度:]`` 切出后缀，模板里
        内嵌的地图对象是原始抓包字节，长度必须取原值，不能用刷新后
        （多了一天计划）的对象长度。
        """
        return self.maps.get(name) if name else None


# 3/1 profile 对象（网络类型 307）序列化器 ghfbofgdflm 的字段顺序：
#   i32 userid, str8 nickname, i32 level,
#   i64 累计经验, i64 本级经验, i64 本级升级所需经验, i32,
#   i64 银币余额(分), i64 金币
# 昵称是变长字段，所以余额位置必须按实际昵称长度算。
PROFILE_FIXED_TAIL = 28  # level 之后到银币字段的固定长度

# 客户端资料页的会员状态取自 307.fpfbjmehfoe（nlkaoehlkel 枚举，线上 1 字节）
# 和 307.lgjnnipnlej（.NET DateTime ticks，Int64）。客户端
# RUIUserPremiumWidget 的刷新逻辑（GameAssembly 0x180c6d60d 起）对类型 1
# 用「到期时间 − 当前时间 > 0」判定，类型 2 直接视为永久会员；模板里两个
# 字段都是 0，所以只在服务端记录 xp_entitlements 时页面一直显示“未激活”。
# 时钟基准是 FILETIME（1601-01-01 起算的 100ns）：客户端 new DateTime(ticks)
# 内部还会再加 0x701CE1722770000（1601→0001 偏移），所以下发值必须用
# (unix + 11644473600) × 10^7，不能下发 0001 起算的 ticks，否则会多出 1600 年。
PREMIUM_TIMED = 1
DOTNET_TICKS_PER_SECOND = 10_000_000
FILETIME_UNIX_EPOCH_SECONDS = 11644473600
DOTNET_MAX_TICKS = 0x24C85A5ED1C03FFF  # DateTime.MaxValue.Ticks（客户端构造参数上限）


def premium_expiry_ticks(premium_until: int) -> int:
    """Unix 秒 → FILETIME ticks（1601-01-01 起算），供 307.lgjnnipnlej 下发。"""
    ticks = (int(premium_until) + FILETIME_UNIX_EPOCH_SECONDS) * DOTNET_TICKS_PER_SECOND
    if not 0 < ticks <= DOTNET_MAX_TICKS:
        raise ValueError("premium expiry is outside the .NET DateTime range")
    return ticks


def inject_premium(profile: bytes, premium_until: int, *,
                   now: int | None = None) -> bytes:
    """把服务端会员权益写进客户端会读的 307 字段。

    premium_until 是服务端 xp_entitlements 的 Unix 秒；过期或 0 时写回
    未激活（类型 0、到期 0），与官服非会员模板一致。
    """
    active = int(premium_until) > (int(time.time()) if now is None else int(now))
    out = bytearray(profile)
    start, end = tutorial._field_span(bytes(out), 307, "fpfbjmehfoe")
    if end - start != 1:
        raise ValueError("premium type must be one byte")
    out[start] = PREMIUM_TIMED if active else 0
    start, end = tutorial._field_span(bytes(out), 307, "lgjnnipnlej")
    if end - start != 8:
        raise ValueError("premium expiry must be Int64")
    struct.pack_into("<q", out, start,
                     premium_expiry_ticks(premium_until) if active else 0)
    return bytes(out)


# 307.pdomjfdnghk 是 745（dlgnjgfjcaj）：<u8 状态><u32 游戏内剩余分钟><i64 下次可用>。
# 客户端 RUIHappyHourWidget.kanomlofomo 按状态枚举切换文案
# （kDlg_CP_HappyHour_Status_*）：0=需要高级会员、1=就绪、3=已激活倒计时、
# 4=今日已结束。
#
# 反编译证据（GameAssembly idb，0x18011A21B0 kanomlofomo 状态 3 分支）：
#   v17 = TimeSpan.FromMinutes(*(i32)(对象+0x10)).Ticks
#   v16 = 游戏时钟 = 基准ticks + TimeSpan.FromSeconds((秒表 - 基准秒) * 24).Ticks
#   显示 = round((v17 - v16) / 6e8 / 24) 分钟
# 也就是说这个 i32 存的是**游戏内分钟**，客户端再除以游戏速度 24 换算成
# 现实分钟。游戏时钟比现实快 24 倍（同一个 24.0 常量也出现在基准换算里），
# 所以现实 1 分钟 = 游戏内 24 分钟。写成 Unix 分钟会被显示成
# 「剩余 1,244,108 分钟」（Unix 分钟 ÷ 24，2026-11-11 实测）。
GAME_CLOCK_SPEED = 24
# 临时探针（标定客户端游戏时钟用）：非 0 时状态 3 固定下发这个游戏分钟数，
# 只在用户做一次读数标定时使用，标定完必须改回 0。
HAPPY_HOUR_PROBE_MINUTES = 0
HAPPY_HOUR_READY = 1
HAPPY_HOUR_ACTIVATED = 3
HAPPY_HOUR_FINISHED = 4


def happy_hour_game_minutes(remaining_seconds: int) -> int:
    """现实剩余秒 → 745 要下发的游戏内分钟（现实分钟 × 24）。"""
    seconds = max(0, int(remaining_seconds))
    return int(round(seconds * GAME_CLOCK_SPEED / 60.0))


def inject_happy_hour(profile: bytes, *, premium: bool, activated: bool,
                      remaining_seconds: int, elapsed_seconds: int = 0,
                      now: int | None = None) -> bytes:
    """把欢乐时光的每日状态写进 307 资料，供会员页面显示。

    i32 字段是**游戏内绝对分钟**：客户端用
    display = (i32 − 322.dijnfpacgko) / 24 显示现实剩余分钟，其中
    dijnfpacgko = 玩家累计在线秒 × 24 / 60（playerrecords.activity_object），
    即客户端游戏时钟 = 在线时长。所以这里必须写
    「累计在线游戏分钟 + 现实剩余分钟 × 24」= (online_seconds + remaining) × 0.4。
    elapsed_seconds 就是**累计在线秒数** online_seconds（不是本次登录时长：
    该值跨客户端重启累计，用登录时长会在重启后差出几十小时）。
    i64 字段是「下次可用」的 FILETIME ticks（只有状态 2 会读）。
    """
    now = int(time.time()) if now is None else int(now)
    out = bytearray(profile)
    start, end = tutorial._field_span(bytes(out), 307, "pdomjfdnghk")
    if (end - start != 18
            or bytes(out)[start:start + 5] != b"\x01\xe9\x02\x00\x00"):
        raise ValueError("profile happy hour must be DTO 745")
    remaining = max(0, int(remaining_seconds))
    elapsed = max(0, int(elapsed_seconds))
    if not premium:
        state, game_minutes = 0, 0
    elif activated and remaining > 0:
        state, game_minutes = (HAPPY_HOUR_ACTIVATED,
                               happy_hour_game_minutes(remaining + elapsed))
    elif activated:
        state, game_minutes = HAPPY_HOUR_FINISHED, 0
    else:
        state, game_minutes = HAPPY_HOUR_READY, 0
    if state == HAPPY_HOUR_ACTIVATED and HAPPY_HOUR_PROBE_MINUTES:
        game_minutes = int(HAPPY_HOUR_PROBE_MINUTES)
    out[start + 5] = state
    if not 0 <= game_minutes < (1 << 31):
        raise ValueError("happy hour game minutes are outside Int32")
    struct.pack_into("<i", out, start + 6, game_minutes)
    # 745 的第三个字段（dlgnjgfjcaj.aipmfmhlfgk，Int64）只在状态 2
    # （kDlg_CP_HappyHour_Status_NextTimeInDetail）里被客户端当成 DateTime 用，
    # 显示「可在 {日期} {时间} 获取」。状态 1/3/4 都不读它，所以激活时写成
    # 结束时刻、其它情况写 0 即可。基准与 307.lgjnnipnlej 相同：客户端
    # new DateTime(ticks) 会再加 1601→0001 偏移，必须下发 FILETIME（1601 起算）。
    end_ticks = ((now + remaining + FILETIME_UNIX_EPOCH_SECONDS) * DOTNET_TICKS_PER_SECOND
                 if premium and activated and remaining > 0 else 0)
    struct.pack_into("<q", out, start + 10, end_ticks)
    return bytes(out)


def profile_silver_offset(template: bytes) -> int:
    """银币余额（分）在 profile 对象里的绝对偏移。"""
    if len(template) < 10 or template[0] != 0x01:
        raise ValueError("profile 模板不是对象")
    nick_len = template[9]
    return 5 + 4 + 1 + nick_len + 4 + PROFILE_FIXED_TAIL


def build_profile(template: bytes, userid: int, nickname: str, level: int,
                  balance: int | None = None, gold: int | None = None, *,
                  exp_total: int | None = None, exp_in_level: int | None = None,
                  exp_to_next: int | None = None, trophies: int | None = None,
                  spare_points: int | None = None,
                  premium_until: int | None = None) -> bytes:
    """3/1 玩家资料：替换 userid/昵称/等级，其余字段保留模板。

    模板布局（客户端序列化器 ghfbofgdflm 确认）:
        01 <u32 type=307> <i32 userid> <str8 nickname> <i32 level>
        <i64 累计经验> <i64 本级经验> <i64 升级所需> <i32>
        <i64 银币余额(分)> <i64 金币> ...
    抓包交叉校验：full=等级1/0/0/300，low=等级2/342/42/400。
    银币余额单位是分（抓包值 5000 = 50.00 银币），金币字段紧随其后。
    """
    if template[:1] != b"\x01":
        raise ValueError("profile 模板不是对象")
    pos = 5
    pos += 4
    nlen = template[pos]
    nick_start = pos + 1
    nick_end = nick_start + nlen
    level_off = nick_end
    old_level = struct.unpack_from("<i", template, level_off)[0]

    raw = nickname.encode("utf-8")
    if len(raw) > 0xFE:
        raise ValueError("昵称过长")
    out = bytearray(
        template[:5]
        + struct.pack("<i", userid)
        + bytes((len(raw),))
        + raw
        + struct.pack("<i", level)
        + template[level_off + 4 :]
    )
    for index, value in enumerate((exp_total, exp_in_level, exp_to_next)):
        if value is not None:
            if not 0 <= int(value) < (1 << 63):
                raise ValueError("profile XP is outside the signed 64-bit range")
            struct.pack_into("<q", out, 14 + len(raw) + index * 8, int(value))
    # 重建后昵称长度可能和模板不同，余额偏移要按新昵称长度算。
    money_off = 42 + len(raw)
    if balance is not None and len(out) >= money_off + 8:
        struct.pack_into("<q", out, money_off, int(balance))
    gold_off = money_off + 8
    if gold is not None and len(out) >= gold_off + 8:
        struct.pack_into("<q", out, gold_off, int(gold))
    # 14/4 calls hncnmlgnhjm.nfegbblgion (0x68e1a0) before the result UI.
    # It copies 307.hciiidieffn (+0x20) to cached 311.ifieemgdomp (+0x28)
    # and invalidates the skill model: this is the native live balance update.
    for name, value in (("kgpgemhhiik", trophies), ("hciiidieffn", spare_points)):
        if value is None:
            continue
        if type(value) is not int or not 0 <= value < (1 << 31):
            raise ValueError("profile counter is outside the signed 32-bit range")
        # Walk the fields to preserve variable strings, avatars and ownership.
        start, end = tutorial._field_span(bytes(out), 307, name)
        if end - start != 4:
            raise ValueError("profile counter must be Int32")
        struct.pack_into("<i", out, start, value)
    # Bonus cards use DTO310; preserve the DTO322 activity counters.
    if premium_until is not None:
        out = bytearray(inject_premium(bytes(out), premium_until))
    return tutorial.skip_profile(bytes(out))


def old_profile_fields(template: bytes) -> tuple[int, str, int]:
    pos = 5
    userid = struct.unpack_from("<i", template, pos)[0]
    pos += 4
    nlen = template[pos]
    nickname = template[pos + 1 : pos + 1 + nlen].decode("utf-8", "replace")
    pos += 1 + nlen
    level = struct.unpack_from("<i", template, pos)[0]
    return userid, nickname, level


def echo_guid(template: bytes, guid_start: int = 5) -> bytes:
    """把模板里的 16 字节 GUID 替换成请求里的（供 14/1、17/7 等回显命令使用）。"""
    return template


def replace_guid(payload: bytes, guid: bytes, count: int = 1) -> bytes:
    out = bytearray(payload)
    pos = 0
    done = 0
    while done < count:
        idx = out.find(b"\x01\x9e\x00\x00\x00", pos)
        if idx < 0:
            break
        start = idx + 5
        out[start : start + 16] = guid
        pos = start + 16
        done += 1
    return bytes(out)


# type 100（fhnkampepof）在 4/5 里的反序列化字段顺序（客户端
# kbnbcppjkaf_plphdfehkjl 确认）：
#   u32, u32, guid(带 flag), u32, guid(直接 16 字节), guid(带 flag), u8,
#   u32, u32, u32, u64, u64, u32, ref, ref, u32, u16
# 物品自身 guid 是第二个 guid（+0x18），直接 16 字节、没有 flag；
# 第一和第三个 guid（+0x84 / +0x3c）各有 1 字节 flag，0 表示空。
TYPE100_HEAD = b"\x01\x64\x00\x00\x00"


def _read_guid_field(payload: bytes, pos: int) -> int | None:
    """读一个带 flag 的 guid 字段（1 字节 flag，非 0 时再跟 16 字节）。"""
    if pos >= len(payload):
        return None
    flag = payload[pos]
    pos += 1
    if flag == 0:
        return pos
    if pos + 16 > len(payload):
        return None
    return pos + 16


def _read_ref_field(payload: bytes, pos: int) -> int | None:
    """只支持空引用（tag=0）；带内容的引用返回 None，避免误判边界。"""
    if pos >= len(payload):
        return None
    tag = payload[pos]
    if tag == 0:
        return pos + 1
    return None


def type100_end(payload: bytes, start: int) -> int | None:
    """解析一个 type 100 对象，返回它结束后的偏移；解析不了返回 None。"""
    if payload[start : start + 5] != TYPE100_HEAD:
        return None
    pos = start + 5
    pos += 4 + 4  # u32, u32
    pos = _read_guid_field(payload, pos)  # guid +0x84（带 flag）
    if pos is None:
        return None
    pos += 4  # u32
    pos += 16  # guid +0x18（固定 16 字节，无 flag）
    pos = _read_guid_field(payload, pos)  # guid +0x3c（带 flag）
    if pos is None:
        return None
    pos += 1  # u8
    pos += 4 + 4 + 4  # u32 ×3
    pos += 8 + 8  # u64 ×2
    pos += 4  # u32
    pos = _read_ref_field(payload, pos)
    if pos is None:
        return None
    pos = _read_ref_field(payload, pos)
    if pos is None:
        return None
    pos += 4  # u32
    pos += 2  # u16
    return pos if pos <= len(payload) else None


def type100_guid_offset(payload: bytes, start: int) -> int | None:
    """type 100 对象里物品 guid（第二个 guid 字段）的起始偏移（无 flag）。"""
    if payload[start : start + 5] != TYPE100_HEAD:
        return None
    pos = start + 5 + 4 + 4
    pos = _read_guid_field(payload, pos)
    if pos is None:
        return None
    pos += 4  # u32
    if pos + 16 > len(payload):
        return None
    return pos


def build_item_object(template: bytes, guid_off: int, guid: bytes) -> bytes:
    """复制 type 100 物品对象并把物品 guid（16 字节，无 flag）换成 guid。"""
    if len(template) < guid_off + 16:
        raise ValueError("物品模板过短")
    out = bytearray(template)
    out[guid_off : guid_off + 16] = guid
    return bytes(out)


def patch_i32(payload: bytes, offset: int, value: int) -> bytes:
    out = bytearray(payload)
    struct.pack_into("<i", out, offset, value)
    return bytes(out)
