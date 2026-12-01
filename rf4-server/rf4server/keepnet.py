"""鱼护（容器 5）的协议拼装。

依据（全部来自官服抓包与客户端反编译，见 rf4state/corf.py 的说明）：

* **14/5 = 入护**：客户端 `RUIGameResultWidget.oedkkioihbm(bool)` 在玩家
  点「入护」时发 `bbpmdcodcee.ehebgacmaom(钓组 guid, 鱼 guid)`。官服同一
  条鱼在 14/4 响应里容器字段是 4，在 14/5 响应里变成 5。
* 14/5 响应 = `01 <u32 800>` + `03 02 "61" 01 00` + **一条裸 type 25 鱼**。
  客户端收到后按鱼自身的 `mfllbndghhe`（+0x14 = 5）把它加进容器 5。
* 4/1（容器 5）= `01 <u32 133> <used> <capacity> <premium>`，官服 0/100/150。
* 4/4（容器 5）= `06 <u16 count>` + 16 字节 guid × count。
* 4/5（容器 5）= `03 02 "61" <u16 count>` + `01 19 00 00 00 <lmeocpochih>` × count。

鱼对象用官服 14/5 模板里那条真实鱼做**字节母版**，只就地替换鱼种 /
重量 / 长度 / 体型档 / guid / 容器 / 时间戳——和 `bitefish` 改 14/4
鱼获的做法一致，不重新“猜”布局。

母版结构（相对元素起点，元素以 `01 19 00 00 00` 开头）：

    0     01 19 00 00 00          type 25 lmeocpochih
    5     u8 鱼种长度 + 字节       gmafbfjkjpb（"crucian"）
    ..    i32 重量（克）           daknlhmlpbj
    ..    f32 长度（米）           hkgndoipdlc
    ..    u8  体型档               hcgnofefffh
    ..    u8  枚举                 bnldkolamai
    79    Guid 16B（裸）           cahhdnicmbn
    95    u8 odflendafcg 的空标记
    96    u8 容器                   mfllbndghhe（1 字节）
    +2..+5   i32 定义下标
    +6..+9   i32
    +10..+13 f32 完好度 1.0
    +13..+20 i64 .NET DateTime.Ticks（缓存更新版本）
    +21..+28 i64 Windows FILETIME（创建时间，等于捕获时刻）

鱼头的第 6 字段 dgnoilmagpc 也是捕获 FILETIME。两个 FILETIME 均从存档的
caught_at 写入；读取和入护只能推进版本时间，不能改变捕获时间或鱼龄。
"""

from __future__ import annotations

import json
import os
import struct
import time

from rf4state import catchtime, corf, progression
from rf4server import catchprogress, dtomodel, fish_time, market

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
TEMPLATE_PATH = os.path.join(DATA_DIR, "templates", "full.json")

# 官服 14/5 模板里的那条鱼（crucian 191g / 0.181m / 体型档 1）。
# 公开快照支持使用自行准备的模板。
# 母版里的鱼 guid（替换时用它定位 guid 字段）。
MASTER_GUID = bytes.fromhex("06f00000000000000000000000000000")
# 母版里的地点（dlfglmffeah），换成本账号上鱼的地图。
MASTER_PLACE = "level_001_lake"
# 母版里的鱼饵（jnbeeajgopa，str8）。官服玩家钓这条鱼用的是蚯蚓；
# 不替换的话玩家拿拟饵/玉米钓上来的鱼，鱼护详情里也写着“蚯蚓”。
MASTER_BAIT = "worm_01"

# 母版里各段的偏移（相对元素起点）。改动前先用 tools/test_keepnet.py 的
# noop 用例验证母版没漂。
OFF_HEAD = 5           # 鱼种长度字节
OFF_GUID = 79          # cahhdnicmbn
OFF_CONTAINER = 96     # mfllbndghhe（guid + 16 + 1 字节空标记之后）

ARR_NAME = b"\x03\x02\x36\x31"   # 03 02 "61"
CATCH_TYPE = b"\x01\x19\x00\x00\x00"      # type 25 lmeocpochih
KEEP_REPLY_HEAD = b"\x01\x20\x03\x00\x00"  # type 800 deocnichdpi

# 官服 4/5（容器 18）的调试样本使用 **11301 ipdpoaiekem 包装条目**：
# `01 25 2c 00 00` + 嵌套 type 25 鱼 + 条目自己的 14 个基类字段（guid/
# 容器/定义/耐久/时间/kind…）。这是独立诊断模式；容器 5 的正常鱼护列表
# 使用下方 master45 的裸 type 25。两条路线遵循同一份原生 DTO25 布局。
ENTRY_PATH = os.path.join(DATA_DIR, "keepnet_entry.json")
ENTRY_PREFIX = b"\x01\x25\x2c\x00\x00"
# 条目自己那 14 个基类字段（从 cahhdnicmbn 起）的固定长度。
ENTRY_SUFFIX_LEN = 58

_entry_cache: dict | None = None


def entry_master() -> dict:
    """官服 11301 鱼护条目的字节母版。

    `data/keepnet_entry.json` 由 `tools/dump_keepnet_entry.py` 从官服抓包
    生成；公开快照要求提供独立的测试模板。
    """
    global _entry_cache
    if _entry_cache is not None:
        return _entry_cache
    try:
        with open(ENTRY_PATH, encoding="utf-8") as f:
            data = json.load(f)
        elem = bytes.fromhex(data["element"])
        if len(elem) < 100:
            raise ValueError("母版太短")
        _entry_cache = data
        return _entry_cache
    except (OSError, KeyError, ValueError):
        pass
    raise ValueError("需要本地鱼护条目模板 data/keepnet_entry.json")

# 官服 4/5(容器 5) 真值里的第一条鱼（gorbusha / 粉鲑 202g / 0.1863m /
# 体型档 1 / 罕见性 0）。母版只保留 DTO25 本身，不包含相邻数组元素或
# 父响应字段；不同样本的可变长字段不能当成固定尾部长度差异。
MASTER45_GUID = bytes.fromhex("07f00000000000000000000000000000")
MASTER45_PLACE = "level_015_tunguska"
MASTER45_BAIT = "hm_spinner_n1_cop_lq"

_master45_cache: bytes | None = None


def _fish_element(payload: bytes, start: int = 0) -> bytes:
    """Extract one native DTO25, excluding fields owned by its enclosing DTO.

    The captured 14/5 ends in two null fields of DTO800. They used to be
    retained in master(), which happened to work when concatenated back into
    800 but corrupted a fish embedded in 11301 or reused in an item array.
    """
    if payload[start:start + 5] != CATCH_TYPE:
        raise ValueError("鱼护母版缺少 DTO25")
    _, fish, end = dtomodel.decode_value(catchprogress._layouts(), payload, start)
    if not isinstance(fish, dict) or fish.get("type") != 25:
        raise ValueError("鱼护母版不是 DTO25")
    return payload[start:end]


def master45() -> bytes:
    """官服 4/5(容器 5) 里的第一条鱼（从 data/keepnet_45_real.bin 切出来）。"""
    global _master45_cache
    if _master45_cache is not None:
        return _master45_cache
    data = _read_bin(OFFICIAL_45_PATH)
    if data:
        pos = data.find(CATCH_TYPE)
        if pos >= 0:
            _master45_cache = _fish_element(data, pos)
            return _master45_cache
    raise ValueError("缺少官服 4/5 真值 data/keepnet_45_real.bin")


_master_cache: bytes | None = None


def master() -> bytes:
    """官服 14/5 模板里那条鱼（一条完整的 type 25 元素）。"""
    global _master_cache
    if _master_cache is not None:
        return _master_cache
    payload = None
    try:
        with open(TEMPLATE_PATH, encoding="utf-8") as source:
            tpl = json.load(source)["templates"]["14/5"]
        payload = bytes.fromhex(tpl["payload"])
    except (OSError, KeyError, ValueError):
        payload = None
    if payload:
        # 找到包在数组 "61" 里的那条鱼：`03 02 "61" 01 00` 之后的 `01 19 ...`
        pos = payload.find(CATCH_TYPE)
        if pos > 0:
            _master_cache = _fish_element(payload, pos)
            return _master_cache
    raise ValueError("需要本地鱼护模板 data/templates/full.json")


def _replace_str8(body: bytes, old: str, new: str) -> bytes:
    """把 str8 字段（1 字节长度 + UTF-8）从 old 换成 new。"""
    old_raw = old.encode("utf-8")
    new_raw = new.encode("utf-8")
    if not new_raw or len(new_raw) >= 0xFF:
        return body
    marker = bytes((len(old_raw),)) + old_raw
    pos = body.find(marker)
    if pos < 0:
        return body
    return body[:pos] + bytes((len(new_raw),)) + new_raw + body[pos + len(marker):]


def _rebuild(species: str, weight_g: int, length_m: float, fish_size: int,
             guid: bytes, container: int, ticks: int | None,
             filetime: int | None, place: str | None = None,
             bait: str | None = None,
             parent: bytes | None = None,
             rarity: int | None = None,
             valuable: int | None = None,
             base: bytes | None = None,
             base_guid: bytes | None = None,
             base_place: str | None = None,
             base_bait: str | None = None) -> bytes:
    """用母版重建一条鱼对象。

    ``rarity`` 是「鱼种的罕见性」（`bnldkolamai`，0=常见/1=罕见/2=极其
    罕见）；None 时沿用母版的字节（0=常见鱼种）。

    ``valuable`` 是「达标/珍贵」标志（客户端 `lmeocpochih.dblnmjilggn`
    +0x98）：1=过达标体重、0=没达标。**不写这个字节的话鱼护详情的
    「稀有鱼等级」永远显示「非稀有鱼」**——母版 crucian/gorbusha 都是 0，
    而上鱼界面用 14/4 模板（c.carp 是 1）所以那边会显示绿色的「珍贵的」。
    位置固定在 guid 前第 2 字节（官服真值 `ff ff 00 X V 00` 里的 V）。

    ``base`` / ``base_guid`` / ``base_place`` / ``base_bait`` 用于切换母版：
    14/5 响应用 14/5 的鱼（默认），4/5(容器 5) 用官服 4/5 真值里的鱼。
    母版均为独立 DTO25；父响应的字段由各自响应构造函数负责。
    """
    base = base if base is not None else master()
    base_guid = base_guid or MASTER_GUID
    base_place = base_place or MASTER_PLACE
    base_bait = base_bait or MASTER_BAIT
    if base[:5] != CATCH_TYPE:
        raise ValueError("鱼护母版结构变了：请先跑 tools/test_keepnet.py")
    name = species.encode("utf-8")
    if len(name) > 0xFE:
        raise ValueError("鱼种 id 过长")
    old_len = base[OFF_HEAD]
    # 头部：类型 + 鱼种 + 重量 + 长度 + 体型档 + 枚举
    head = (
        CATCH_TYPE
        + bytes((len(name),))
        + name
        + struct.pack("<i", int(weight_g))
        + struct.pack("<f", float(length_m))
        + bytes((int(fish_size) & 0xFF,
                 base[OFF_HEAD + 1 + old_len + 9] if rarity is None
                 else int(rarity) & 0xFF))
    )
    # 剩余部分从母版的「第 6 字段（i64）」开始，后面全是固定宽度字段
    tail_start = OFF_HEAD + 1 + old_len + 10
    body = head + base[tail_start:]

    # 地点（dlfglmffeah）：母版是官服的地图，换成本账号上鱼的图，
    # 否则在任何别的地图上钓到的鱼，鱼护详情里都显示“科马林诺湖”。
    if place:
        body = _replace_str8(body, base_place, place)
    # 鱼饵（jnbeeajgopa）：母版是官服玩家的饵。玩家用拟饵/玉米/蛆钓上来
    # 的鱼必须显示自己那只饵，否则鱼护详情一眼假。
    # 「达标/珍贵」标志（+0x98）：鱼饵 str8 的**长度字节前 1 字节**。
    # 官服真值：14/4 c.carp(490g，达标线 138g)=1、4/5 gorbusha(202g，达标线
    # 231g)=0、perch(114g，123g)=0。必须在替换鱼饵之前写——换成别的饵以后
    # 母版那串字节就不在了，找不到锚点。
    if valuable is not None:
        old_bait = base_bait.encode("utf-8")
        marker = bytes((len(old_bait),)) + old_bait
        bpos = body.find(marker)
        if bpos < 1:
            raise ValueError("鱼护母版里找不到鱼饵字段，无法定位达标标志")
        body = (body[:bpos - 1] + bytes((int(bool(valuable)),))
                + body[bpos:])
    if bait:
        body = _replace_str8(body, base_bait, bait)

    pos = body.find(base_guid)
    if pos < 0:
        raise ValueError("鱼护母版里找不到 guid")
    # 母版的 guid 只应出现一次；出现多次说明母版被污染，拒绝生成。
    if body.find(base_guid, pos + 1) >= 0:
        raise ValueError("鱼护母版里 guid 出现多次")
    body = body[:pos] + bytes(guid) + body[pos + 16:]
    # odflendafcg（父物件）：guid 后 1 字节标记，0x00=null。4/5 的 11301
    # 条目要求鱼挂在自己名下，这里插入 0x01 + 父 guid（+16 字节）。
    flag_pos = pos + 16
    if parent is not None:
        if body[flag_pos] != 0x00:
            raise ValueError("鱼母版的 odflendafcg 不是 null，无法挂父物件")
        body = (body[:flag_pos] + b"\x01" + bytes(parent)
                + body[flag_pos + 1:])
    # 容器：紧跟 odflendafcg 之后 1 字节
    cpos = flag_pos + 1 + (16 if parent is not None else 0)
    body = body[:cpos] + bytes((int(container) & 0xFF,)) + body[cpos + 1:]
    # 捕获时间 dgnoilmagpc 与创建时间 iingicaldbk 都取持久化捕获时刻；
    # adhajflcpcd 单独作为缓存更新版本，不能拿读取时刻刷新鱼龄。
    return fish_time.rewrite(body, 0, guid, ticks=ticks, filetime=filetime)


def build_element(species: str, weight_g: int, length_m: float,
                  fish_size: int, guid: bytes, container: int = 5,
                  ticks: int | None = None,
                  filetime: int | None = None,
                  place: str | None = None,
                  bait: str | None = None,
                  parent: bytes | None = None,
                  rarity: int | None = None,
                  valuable: int | None = None,
                  **base_kw) -> bytes:
    """构造一条鱼（4/5 元素 / 14/5 响应元素）。

    ``parent`` 非空时把鱼的 `odflendafcg`（父物件）写成它——4/5 的
    11301 条目要求鱼挂在条目 guid 下。
    """
    if len(guid) != 16:
        raise ValueError("鱼 guid 必须是 16 字节")
    if parent is not None and len(parent) != 16:
        raise ValueError("父 guid 必须是 16 字节")
    return _rebuild(species, weight_g, length_m, fish_size, guid, container,
                    ticks, filetime, place, bait, parent, rarity, valuable,
                    **base_kw)


# 体型档（`hcgnofefffh`）>= 2 就是过了达标体重（1 未达标 / 2 达标 /
# 3 稀有鱼 / 4 超级稀有鱼）。
VALUABLE_MIN_GRADE = 2


def _valuable_of(row: dict) -> int:
    """按体型档给「达标/珍贵」标志（+0x98）：达标写 1。

    只看 `fish_size`，不重算阈值——上游 handlers 已经用
    `fish_market.grade_code()` 按重量/阈值算好并存进 corf 了。
    """
    try:
        return 1 if int(row.get("fish_size") or 0) >= VALUABLE_MIN_GRADE else 0
    except (TypeError, ValueError):
        return 0


def _species_rarity(row: dict) -> int | None:
    """Restore catalog labels even for cached catches with old bait-tier labels.

    Keep the saved record unchanged; unknown species retain their snapshot.
    """
    value = market.rarity_code(row.get("place"), row.get("system_id"))
    return row.get("rarity") if value is None else value


def element_for(row: dict, container: int = 5, use45: bool = False) -> bytes:
    """把一条鱼护记录构造成**裸 type 25**。

    ``use45``：选用官服 4/5(容器 5) 母版；默认使用 14/5 母版。
    两种母版都必须准确结束在 DTO25 的最后一个字段。
    """
    ticks = catchtime.modified_ticks()
    filetime = catchtime.filetime(row.get("caught_at"))
    kw = {}
    if use45:
        kw = dict(base=master45(), base_guid=MASTER45_GUID,
                  base_place=MASTER45_PLACE, base_bait=MASTER45_BAIT)
    return build_element(
        row["system_id"], int(row["weight_g"]), float(row["length_m"]),
        int(row["fish_size"] or 0), bytes(row["guid"]), container=container,
        ticks=ticks, filetime=filetime, place=row.get("place"),
        bait=row.get("bait"), rarity=_species_rarity(row),
        valuable=_valuable_of(row), **kw)


def entry_element(row: dict, container: int = 5) -> bytes:
    """构造 4/5 里的鱼护条目（type 11301，内嵌 type 25 鱼）。

    `cahhdnicmbn` 用**鱼自己的 guid**：14/5 入护时客户端记进容器 5 的就是
    鱼 guid，4/4 返回同一个，客户端才会拿它来请求 4/5。
    """
    guid = bytes(row["guid"])
    ticks = catchtime.modified_ticks()
    filetime = catchtime.filetime(row.get("caught_at"))
    fish = build_element(
        row["system_id"], int(row["weight_g"]), float(row["length_m"]),
        int(row["fish_size"] or 0), guid, container=container,
        ticks=ticks, filetime=filetime, place=row.get("place"),
        bait=row.get("bait"), parent=guid, rarity=_species_rarity(row),
        valuable=_valuable_of(row))
    master = bytes.fromhex(entry_master()["element"])
    suffix = bytearray(master[-ENTRY_SUFFIX_LEN:])
    # 条目 guid（4/4 下发的就是它）+ 容器 + 时间戳
    suffix[0:16] = guid
    suffix[17] = int(container) & 0xFF
    suffix[30:38] = struct.pack("<q", ticks)
    suffix[38:46] = struct.pack("<q", filetime)
    return ENTRY_PREFIX + fish + bytes(suffix)


# 官服 4/5(容器 5) 真值（2026-10-31 下午抓包，鱼护里 2 条鱼）：
#   data/keepnet_45_real.bin = `03 02 "61" 02 00` + 两条裸 type 25
#   data/keepnet_44_real.bin = `06 02 00` + 两条鱼的 guid
# 用来验证裸 type 25 就是 4/5 的正确格式。
OFFICIAL_45_PATH = os.path.join(DATA_DIR, "keepnet_45_real.bin")
OFFICIAL_44_PATH = os.path.join(DATA_DIR, "keepnet_44_real.bin")


def _official_mode() -> bool:
    return (os.environ.get("RF4_CORF_DETAILS") or "").strip().lower() == "official"


def _read_bin(path: str) -> bytes | None:
    try:
        with open(path, "rb") as source:
            return source.read()
    except OSError:
        return None


def page(userid: int, offset: int | None = None,
         count: int | None = None) -> bytes:
    """4/4 容器 5 的分页：裸 Guid 数组。

    客户端每页请求 500 条（`10 offset` + `10 500`）。服务端原先忽略这两个
    参数、每页都回全量：鱼护 586 条（2026-11-07 账号 yanren）时客户端认为
    “还有下一页”，每 15ms 按 offset+500 请求一次，鱼护界面永远「正在下载」。
    与背包 4/4 的分页 bug 同源（见 handlers.parse_container_page）。

    ``offset`` 为 None 时回全量，供内部调用使用。
    """
    if _official_mode():
        data = _read_bin(OFFICIAL_44_PATH)
        if data:
            return data
    guids = [bytes(r["guid"]) for r in corf.list_all(userid)]
    if offset is not None:
        guids = guids[offset:offset + (count or 0)]
    return b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)


def details(userid: int, requested: list[bytes] | None = None) -> bytes:
    """4/5 容器 5：按存档捕获时间排序，返回实际鱼的裸 type 25。

    默认使用官服 4/5 母版。空鱼护返回空数组。
    RF4_CORF_DETAILS 的 entry/master/official 仅用于协议诊断；后两者会
    原样回放历史样本，不能用于验收真实鱼的时间或新鲜度。
    """
    mode = (os.environ.get("RF4_CORF_DETAILS") or "").strip().lower()
    if mode == "official":
        data = _read_bin(OFFICIAL_45_PATH)
        if data:
            return data
    if mode not in ("entry", "master"):
        # 默认：真实鱼护列表。官服 4/5(容器 5) 就是 `03 02 "61"` + 裸 type 25
        # （2026-10-31 抓包确认）。每个元素严格只含 DTO25 自己的字段。
        rows = corf.list_all(userid)
        if requested:
            want = {bytes(g) for g in requested}
            rows = [r for r in rows if bytes(r["guid"]) in want]
        els = [element_for(r, container=5, use45=True) for r in rows]
        return ARR_NAME + struct.pack("<H", len(els)) + b"".join(els)
    rows = corf.list_all(userid)
    if requested:
        want = {bytes(g) for g in requested}
        rows = [r for r in rows if bytes(r["guid"]) in want]
    if not rows:
        return ARR_NAME + b"\x00\x00"
    if mode == "master":
        els = [master_entry(bytes(r["guid"])) for r in rows]
        return ARR_NAME + struct.pack("<H", len(els)) + b"".join(els)
    els = [entry_element(r, container=5) for r in rows]
    return ARR_NAME + struct.pack("<H", len(els)) + b"".join(els)


def master_entry(guid: bytes) -> bytes:
    """用官服 11301 母版生成一条**鱼护容器 5** 的条目。

    官服 4/4 下发的是条目 guid（parent），嵌套鱼的 guid 是另一个值；两个
    guid 必须不同，否则客户端字典里“鱼”和“条目”撞成同一个 key。
    条目容器（母版 0x12=18）和嵌套鱼容器（母版 4=鱼获中）都写成 5。
    """
    data = entry_master()
    base_el = bytes.fromhex(data["element"])
    fg = bytes.fromhex(data["fish_guid"])
    pg = bytes.fromhex(data["parent_guid"])
    fish_guid = bytes((guid[0] ^ 0x01,)) + guid[1:]
    e = base_el.replace(fg, fish_guid)
    e = e.replace(pg + b"\x00\x12", guid + b"\x00\x05")
    e = e.replace(pg, guid)
    anchor = fish_guid + b"\x01" + guid
    p = e.find(anchor)
    if p >= 0:
        cpos = p + 16 + 1 + 16
        e = e[:cpos] + b"\x05" + e[cpos + 1:]
    return e


def keep_reply(row: dict) -> bytes:
    """14/5（入护）的响应：type 800 + 数组 "61" + 这条鱼（容器 = 5）。

    这里保持**裸 type 25**——官服 14/5 的 800 响应就是裸鱼，客户端按
    鱼的 `mfllbndghhe`（5）把它加进容器 5。捕获时间沿用上鱼记录。
    """
    element = element_for(row, container=5)
    # iingicaldbk holds the fish; pbhkmflbgfb and iaimladeglm are null.
    # These bytes belong to DTO800, never to the embedded fish master.
    return KEEP_REPLY_HEAD + ARR_NAME + struct.pack("<H", 1) + element + b"\x00\x00"


def capacity(userid: int) -> tuple[int, int, int]:
    if _official_mode():
        # 与官服 4/5 真值配套：官服那次鱼护里 2 条鱼（used/cap/premium）。
        return (2, 100, 150)
    """4/1 容器 5 的 (已用, 容量, 会员容量)。

    官服抓包是 `0 / 100 / 150`，但用户要求放宽：普通账号 1000、高级会员
    3000（客户端容量条显示 ∞，不显示具体数字）。
    `RF4_CORF_CAPACITY` / `RF4_CORF_PREMIUM_CAPACITY` / `RF4_CORF_PREMIUM`
    可覆盖。
    """
    base = int(os.environ.get("RF4_CORF_CAPACITY", "1000"))
    premium_cap = int(os.environ.get("RF4_CORF_PREMIUM_CAPACITY", "3000"))
    cap = premium_cap if progression.premium_until(userid) > int(time.time()) else base
    premium = int(os.environ.get("RF4_CORF_PREMIUM", str(cap)))
    return corf.count(userid), cap, premium
