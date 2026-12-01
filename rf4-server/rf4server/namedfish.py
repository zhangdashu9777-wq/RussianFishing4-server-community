"""明星居民协议层：24/24 列表、14/6 命名放生、14/4 上鱼字段。

当前协议（沿用 2026-11-16 既有客户端证据）
---------------------------------------
* 24/24 请求参数为 ``[placeid]``，响应为 Phoenix ``0x08`` blob + JSON。
  history 的 ``id`` 为玩家 userid，``catched`` 为数字 Unix 秒，weight 为千克。
  2501/2502 不在客户端 OpenTypeResolver 注册表里，不作为线上 typed DTO 下发。
* 14/6 = 「命名并放生」：参数 ``[Guid 钓组, Guid 鱼, string 名字]``，
  响应是 type 807 ``bnininmemgm``（全 null 即可：客户端只用来同步背包）。
  名字为空时就是普通放生。
* 14/4 type 25 的 ``hgaijieklek & 0x400000`` 表示蓝冠可命名，
  ``phoglfnffah`` 为居民名字。默认不发送 ``jfhjlnelijm`` 历史数组。
* 捕获历史保存、命名/改名及入护注销与 pending 移动使用同一个事务。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import struct
import time
import uuid

from rf4proto import phoenix as px
from rf4server import dtomodel
from rf4state import dbutil, namedfish as state

log = logging.getLogger("realtime")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")

# 蓝冠 / 可命名标志位（客户端 RUIPlayerProgressStackItemTrophy 判断
# ``(fish.hgaijieklek & 0x400000)``，只有蓝冠鱼才显示命名输入框）。
SUPER_TROPHY_FLAG = 0x400000
# 捕获档位：4 = 超级奖杯（蓝冠）。
CATCH_SUPER = 4
# 24/24 数组元素类型（客户端 ``dmlghjiaelp``）。
LIST_TYPE = 2502
# 14/4 鱼获对象（type 25）与历史元素（type 2501）的网络类型 id。
CATCH_TYPE = 25
HISTORY_TYPE = 2501
# 历史条目里 ``ffgojdlggan`` 的结构类型（``femgofgonap``，12 字节值类型）。
HISTORY_STAMP_TYPE = 600
# .NET DateTime 的 Unix 纪元偏移（100ns ticks）。
DOTNET_EPOCH_OFFSET = 621355968000000000
# 历史条目的字段预设。客户端 `bdffkgnamff.pejbciknlni` 只要有一个字段解析
# 失败，整个 24/24 响应就作废、面板永远「正在下载」；这些预设用来逐字段
# 二分（规则 `listing_preset` 热切换，端点 ?namedfish_listing=<名字>）。
HISTORY_FIELDS = ("id", "catched", "weight", "length", "baitID")
HISTORY_PRESETS = {
    "full": HISTORY_FIELDS,
    "no_catched": ("id", "weight", "length", "baitID"),
    "only_id": ("id",),
    "only_catched": ("catched",),
    "only_weight": ("weight",),
    "only_length": ("length",),
    "only_bait": ("baitID",),
    "blank": (),
}


def _ticks(stamp: int | float | None = None) -> int:
    """Unix 秒 → .NET DateTime ticks（Kind=Unspecified，FromBinary 可读）。"""
    seconds = float(stamp if stamp is not None else time.time())
    return int(seconds * 10_000_000) + DOTNET_EPOCH_OFFSET


def _kg(weight_g: int | float) -> float:
    return round(float(weight_g) / 1000.0, 6)


def history_entry(row: dict, angler_name: str | None = None,
                  stamp: int | float | None = None,
                  entry_id: int | None = None) -> dict:
    """一条捕获历史（``bdffkgnamff``）。

    ``userid`` 是**钓到这条鱼的玩家**：24/24 的 history ``id`` 就是它，
    客户端按它查昵称/头像（查不到显示 ``<id>``）。
    """
    weight, length = (row.get("weight_g"), row.get("length_m"))
    if weight is None or length is None:
        weight, length = state.current_size(
            row["base_weight_g"], row["base_length_m"], row["created_at"],
            row.get("caught_count") or 0, int(stamp or time.time()))
    return {
        "id": int(entry_id if entry_id is not None
                  else (row.get("caught_count") or 0) + 1),
        "userid": int(row.get("userid") or 0),
        "catched": _ticks(stamp),
        "weight": _kg(weight),
        "length": round(float(length), 6),
        "baitID": row.get("bait_id") or "",
    }


def _guid_bytes(fish_id: str) -> bytes:
    """字符串 Guid → .NET 内存字节序（``bytes_le``）。

    客户端把 16 字节裸值当作 ``System.Guid`` 的内存表示；用 ``bytes_le``
    下发，它 ``ToString()`` 出来的字符串才与库里的 ``id`` 一致。
    """
    try:
        return uuid.UUID(str(fish_id)).bytes_le
    except (ValueError, AttributeError, TypeError):
        return os.urandom(16)


def history_array(history: list | None) -> dict:
    """历史列表 → ``bdffkgnamff[]`` 的带类型数组（数组名 "2501"）。"""
    items = []
    for index, entry in enumerate(history or []):
        if not isinstance(entry, dict):
            continue
        items.append({"type": HISTORY_TYPE,
                      "fields": _history_fields(entry, index)})
    return {"name": str(HISTORY_TYPE), "items": items}


def listing_json(place: str, now: int | float | None = None,
                 connection=None) -> dict:
    """24/24 响应体（JSON）。

    客户端 ``dmlghjiaelp`` 不在 OpenTypeResolver 的注册表里——它只能从
    JSON 走，所以 24/24 必须是 Phoenix ``0x08`` blob + JSON 文本。
    元素同时给出英文 key 与混淆字段名两套：JSON 多字段没有副作用，
    客户端用哪套都能取到值（``pejbciknlni(JObject)`` 的 key 是运行时
    字符串字面量，静态 dump 读不出具体拼写）。
    """
    stamp = int(now if now is not None else time.time())
    conf = state.rules()
    with_history = bool(conf.get("listing_history", True))
    rows = state.list_place(place, stamp, connection)
    named = []
    for row in rows:
        history = []
        if with_history:
            history = _listing_history(row, stamp)
        named.append({
            # 英文 key
            "id": row["id"],
            "name": row["name"],
            "systemID": row["system_id"],
            "systemId": row["system_id"],
            "history": history,
            # 混淆字段名（客户端反射读字段名时命中这一套）
            "cahhdnicmbn": row["id"],
            "kdihicjpggi": row["name"],
            "cemjmlpafmc": row["system_id"],
            "jfhjlnelijm": history,
        })
    return {"success": True, "modified": stamp, "placeid": place,
            "placeID": place, "namedfish": named}


def _unix_seconds_from_ticks(ticks: int) -> int:
    """历史条目的 ``catched``：.NET ticks → **Unix 秒**。

    客户端 ``bdffkgnamff.pejbciknlni`` 的处理链（RVA 0x131a350 →
    0x182618e10）是::

        值 * 1000      → 毫秒
        * 10000        → ticks
        + new DateTime(1970,1,1)   // 并有范围检查，越界直接抛

    所以 ``catched`` 是**数字形式的 Unix 秒**。给 .NET ticks（1e17）或
    毫秒（1e12）都会被再放大到超出 DateTime 范围 → 抛异常 → 整个 24/24
    响应作废 → 面板永远「正在下载」；给字符串则取不到整数。
    """
    if not ticks:
        return 0
    return max(0, int(ticks) // 10000000 - 62135596800)


def _listing_history(row: dict, stamp: int) -> list[dict]:
    """24/24 元素里的 history，**至少一条**。

    客户端 ``RUINamedFishTableCell.OnInvalidate()`` 直接对 history 调
    ``Enumerable.First()``：空数组会抛 ``InvalidOperationException:
    Sequence contains no elements``，单元格就停在 Prefab 的占位文本。
    所以库里没有历史时用放生那一刻补一条。

    key 名由运行时探针确认（``tools/probe_namedfish_keys.py``）：
    ``id / catched / weight / length / baitID``。
    ``weight`` 单位是千克（客户端乘 1000 转克，常数静态读出为 1000.0）；
    ``catched`` 是 Unix 秒；``id`` 是玩家 userid（客户端按它查昵称/头像，
    查不到就显示 ``<id>``）。
    """
    conf = state.rules()
    preset = str(conf.get("listing_preset") or "full").lower()
    fields = HISTORY_PRESETS.get(preset, HISTORY_FIELDS)
    entries = [entry for entry in (row.get("history") or [])
               if isinstance(entry, dict)]
    if not entries:
        weight, length = state.current_size(
            row["base_weight_g"], row["base_length_m"], row["created_at"],
            row.get("caught_count") or 0, stamp)
        entries = [{
            "id": 0,
            "catched": _ticks(row.get("created_at") or stamp),
            "weight": _kg(weight),
            "length": round(float(length), 6),
            "baitID": row.get("bait_id") or "",
        }]
    out = []
    for index, entry in enumerate(entries):
        gram = int(round(float(entry.get("weight") or 0.0) * 1000))
        length_m = float(entry.get("length") or 0.0)
        if not length_m:
            length_m = float(row.get("base_length_m") or 0.0)
        if not gram:
            gram = int(row.get("base_weight_g") or 0)
        bait = str(entry.get("baitID") or row.get("bait_id") or "")
        catched = int(entry.get("catched") or 0)
        catcher = int(entry.get("userid") or row.get("owner_userid") or 0)
        use_userid = bool(conf.get("listing_history_userid"))
        full = {
            "id": catcher if use_userid else int(entry.get("id") or index + 1),
            "catched": _unix_seconds_from_ticks(catched),
            "weight": round(gram / 1000.0, 6),
            "length": round(length_m, 6),
            "baitID": bait,
        }
        out.append({k: full[k] for k in fields})
    return out


def listing_payload(place: str, now: int | float | None = None,
                    connection=None) -> bytes:
    """24/24 的响应：``0x08 + u32 长度 + UTF-8 JSON``。"""
    body = json.dumps(listing_json(place, now, connection),
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return px.enc_blob(body)


def listing_records(place: str, now: int | float | None = None,
                    connection=None) -> list[dict]:
    """``dmlghjiaelp[]`` 的带类型数组形式（调试用）。

    注意：客户端 ``OpenTypeResolver`` 没有注册 2502，这种形式下 24/24 会
    报 ``OpenTypeResolver.GetType not found: 2502``。保留它只为离线比对，
    不要拿去回包。
    """
    stamp = int(now if now is not None else time.time())
    out = []
    for row in state.list_place(place, stamp, connection):
        out.append({
            "type": LIST_TYPE,
            "fields": {
                "cahhdnicmbn": _guid_bytes(row["id"]),
                "cemjmlpafmc": row["system_id"],
                "kdihicjpggi": row["name"],
                "jfhjlnelijm": history_array(row.get("history") or []),
            },
        })
    return out


def parse_args(args: bytes) -> dict:
    """解析 14/6 参数：``[Guid 钓组, Guid 鱼, string 名字]``。

    客户端的 typed args 布局与 14/5 相同（``typed_guids`` 的注释），只是在
    后面多一个字符串参数；名字可能缺省（null 或整段不存在 = 普通放生）。
    """
    if len(args) < 2 or args[0] not in (2, 3) or args[1] != 0:
        raise ValueError("放生参数头无效")
    count = args[0]
    pos = 2
    out = {"name": None, "count": count}
    for field in ("rod", "fish"):
        if pos + 17 > len(args) or args[pos] != 0x0C:
            raise ValueError("放生参数必须包含完整钓组和鱼GUID")
        value = bytes(args[pos + 1:pos + 17])
        if not any(value):
            raise ValueError("放生GUID不能为空")
        out[field] = value
        pos += 17
    if count == 3:
        if pos >= len(args) or args[pos] not in (0x00, 0x14):
            raise ValueError("放生名字类型无效")
        mark = args[pos]
        pos += 1
        if mark == 0x14:
            if pos >= len(args):
                raise ValueError("放生名字缺少长度")
            size = args[pos]
            pos += 1
            if pos + size > len(args):
                raise ValueError("放生名字被截断")
            out["name"] = args[pos:pos + size].decode("utf-8", "strict")
            pos += size
    if args[pos:] not in (b"", b"\x00"):
        raise ValueError("放生参数含多余数据")
    return out


def parse_place_arg(args: bytes) -> str | None:
    """24/24 参数：一个字符串（placeid）。"""
    values, _tail = px.decode_args(args)
    for kind, value in values:
        if kind == px.T_STRING and isinstance(value, str) and value:
            return value
    return None


def validate_name(name: str | None) -> tuple[bool, str]:
    """命名校验：长度按字符数，禁止控制字符。空名字表示「放生但不命名」。"""
    conf = state.rules()
    if name is None:
        return True, ""
    text = str(name).strip()
    if not text:
        return True, ""
    low = int(conf.get("name_min_length") or 1)
    high = int(conf.get("name_max_length") or 24)
    if len(text) < low:
        return False, f"名字至少 {low} 个字符"
    if len(text) > high:
        return False, f"名字最多 {high} 个字符"
    if any(ord(ch) < 0x20 for ch in text):
        return False, "名字不能包含控制字符"
    return True, ""


# ---------------------------------------------------------------------------
# 发鱼：蓝冠里掺明星居民
# ---------------------------------------------------------------------------

def mode() -> str:
    """当前发鱼模式：``normal`` / ``all_super``（全蓝）/ ``named``（明星）。"""
    return state.mode()


def debug_tier() -> int | None:
    """调试模式强制档位。

    * ``all_super``（全蓝模式）：每次咬钩都出蓝冠；
    * ``named``（明星模式）：每次咬钩都出蓝冠，之后一定替换成明星居民；
    * ``normal``：返回 None，按正常概率。

    只读规则文件，不碰数据库——``biterandom.pick`` 会在纯战斗测试里也调用
    它（那些用例禁止任何数据库访问）。
    """
    if not state.rules().get("enabled"):
        return None
    return CATCH_SUPER if mode() in ("all_super", "named") else None


def apply_to_bite(cfg: dict | None, place: str | None, rng,
                  connection=None) -> dict | None:
    """蓝冠档位的鱼有机会直接是某条明星居民。

    用户口径（2026-11-16）：「明星居民和蓝的上钩概率一样，但要能区分」。
    所以只在 ``tier == 超级奖杯`` 时替换，比例由
    ``data/namedfish_rules.json`` 的 ``bite_share_of_super`` 控制。

    调试模式会改变这里的比例：

    * ``all_super`` 全蓝模式：**不**替换（只发普通蓝冠）；
    * ``named`` 明星模式：``share = 1``，只要该图有活跃明星居民就必中，
      没有时回落成普通蓝冠（否则这一杆无鱼可发）。
    """
    from rf4server.biterandom import TIER_SUPER  # 延迟导入避免循环

    if not cfg or cfg.get("tier") != TIER_SUPER or not place:
        return cfg
    conf = state.rules()
    if not conf.get("enabled"):
        return cfg
    current = mode()
    if current == "all_super":
        return cfg
    if current == "named":
        share = 1.0
    else:
        share = float(conf.get("bite_share_of_super") or 0.0)
    if share <= 0 or rng.random() >= share:
        return cfg
    row = None
    try:
        row = state.pick_for_bite(place, rng, cfg.get("species"),
                                  connection=connection)
    except Exception:  # noqa: BLE001 - 明星居民不是发鱼主链路，查库失败就跳过
        log.warning("明星居民池查询失败（%s），本次按普通蓝冠发鱼", place,
                    exc_info=True)
        return cfg
    if row is None:
        if current == "named":
            log.info("明星模式：%s 没有活跃明星居民，本杆回落普通蓝冠", place)
        return cfg
    weight, length = row["weight_g"], row["length_m"]
    cfg = dict(cfg)
    cfg.update({
        "species": row["system_id"],
        "weight_g": int(weight),
        "length_m": float(length),
        "physical_weight_g": int(weight),
        "catch_fish_size": CATCH_SUPER,
        "fish_size": max(3, int(cfg.get("fish_size") or CATCH_SUPER)),
        "tier": TIER_SUPER,
        "tier_name": "明星居民",
        "namedfish": {
            "id": row["id"],
            "name": row["name"],
            "place": row["place"],
            "system_id": row["system_id"],
            "weight_g": int(weight),
            "length_m": float(length),
            "history": list(row.get("history") or []),
        },
        "namedfish_id": row["id"],
    })
    log.info("咬钩抽到明星居民：%s（%s）%.3fkg %s",
             row["name"], row["system_id"], int(weight) / 1000.0, place)
    return cfg


# ---------------------------------------------------------------------------
# 14/4：把名字 / 历史 / 可命名标志写进鱼获对象
# ---------------------------------------------------------------------------

def rewrite_catch_object(payload: bytes | None, cfg: dict) -> bytes | None:
    """改写 14/4 里 type 25 鱼获对象的明星居民字段。

    * 蓝冠（``catch_fish_size == 4``）置 ``hgaijieklek |= 0x400000``，
      客户端据此显示「命名并放生」输入框；
    * 明星居民再捕获时写 ``phoglfnffah``（名字）与 ``jfhjlnelijm``
      （捕获历史数组），客户端据此显示「再次捕获」文案与历史按钮。

    用 dtomodel 整体解码/重编码该对象：字段长度可变（名字、数组），
    比按偏移手改安全。
    """
    if not payload:
        return payload
    conf = state.rules()
    if not conf.get("enabled"):
        return payload
    is_super = int(cfg.get("catch_fish_size") or 0) == CATCH_SUPER
    named = cfg.get("namedfish") or None
    if not is_super and not named:
        return payload

    layouts = dtomodel.Layouts()
    marker = b"\x01" + struct.pack("<I", CATCH_TYPE)
    pos = payload.find(marker)
    while pos >= 0:
        try:
            _kind, value, end = dtomodel.decode_value(layouts, payload, pos)
        except Exception:  # noqa: BLE001 - 解不开就退回原样，不能挡住上鱼
            log.exception("14/4 鱼获对象解码失败，跳过明星居民字段")
            return payload
        fields = value["fields"]
        changed = False
        if is_super:
            flags = int(fields.get("hgaijieklek") or 0)
            if not flags & SUPER_TROPHY_FLAG:
                fields["hgaijieklek"] = flags | SUPER_TROPHY_FLAG
                changed = True
        if named:
            fields["phoglfnffah"] = named.get("name") or None
            history = named.get("history") or []
            # ``jfhjlnelijm`` 的元素类型 2501 不在客户端 OpenTypeResolver 的
            # 注册表里：一旦下发 ``01 c5 09 00 00``，客户端读包时抛
            # ``OpenTypeResolver.GetType not found: 2501`` 并直接断线
            # （Player.log 实测）。默认保持模板的 null，名字文案照常显示；
            # 只有规则里显式打开 catch_history 才写数组（供以后找到
            # 正确的线上格式后用）。
            if history and conf.get("catch_history"):
                fields["jfhjlnelijm"] = history_array(history)
            changed = True
        if not changed:
            return payload
        try:
            body = dtomodel.encode_value(layouts, value)
        except Exception:  # noqa: BLE001
            log.exception("14/4 鱼获对象重编码失败，跳过明星居民字段")
            return payload
        return payload[:pos] + body + payload[end:]
    return payload


def _history_fields(item: dict, index: int = 0) -> dict:
    """历史条目 → type 2501 的字段表（写序由 dto_layouts 决定）。

    ``ffgojdlggan``（type 600 ``femgofgonap``）**必须非 null**：客户端在
    ``RUINamedFishHistoryTableCell`` 里把它拆箱后格式化，null 会抛
    NullReferenceException。三个 int 只是展示用的数字，填 0 即可。
    """
    return {
        "jfflfjglkhc": int(item.get("id") or index + 1),
        "dgnoilmagpc": int(item.get("catched") or 0),
        "ffgojdlggan": {"type": HISTORY_STAMP_TYPE, "fields": {
            "beoopenpagb": 0, "haajpciicbp": 0, "pocpinajlbj": 0}},
        "daknlhmlpbj": int(round(float(item.get("weight") or 0.0) * 1000)),
        "hkgndoipdlc": float(item.get("length") or 0.0),
        "ndmhgbbpoch": str(item.get("baitID") or ""),
    }


def release_reply() -> bytes:
    """14/6 响应：type 807 ``bnininmemgm`` 全 null。"""
    layouts = dtomodel.Layouts()
    return dtomodel.encode_value(layouts, {"type": 807, "fields": {}})


# ---------------------------------------------------------------------------
# 命名 / 再捕获 / 入户
# ---------------------------------------------------------------------------

def name_fish(row: dict, name: str, owner_name: str | None = None, *,
              connection=None) -> dict | None:
    """把已经登记的鱼获变成明星居民（14/6 带名字时调用）。"""
    conf = state.rules()
    if not conf.get("enabled"):
        raise ValueError("明星居民命名暂未启用")
    if int(row.get("fish_size") or 0) != CATCH_SUPER:
        raise ValueError("只有蓝冠鱼可以命名，请选择普通放生或入护")
    ok, reason = validate_name(name)
    if not ok:
        raise ValueError(reason)
    place = row.get("place")
    system_id = row.get("system_id") or row.get("species")
    if not place or not system_id:
        raise ValueError("鱼获缺少水域或鱼种，不能命名")
    bait = row.get("bait") or row.get("bait_id") or ""
    history = []
    if bait or row.get("caught_at"):
        history.append(history_entry({
            "base_weight_g": row.get("weight_g") or 0,
            "base_length_m": row.get("length_m") or 0.0,
            "created_at": int(row.get("caught_at") or time.time()),
            "caught_count": 0,
            "bait_id": bait,
            "userid": row.get("userid"),
        }, stamp=row.get("caught_at")))
    record = state.create(
        int(row.get("userid") or 0), place, str(system_id), str(name).strip(),
        int(row.get("weight_g") or 0), float(row.get("length_m") or 0.0),
        bait_id=bait,
        owner_name=owner_name or row.get("owner_name") or "",
        history=history, now=row.get("caught_at"), connection=connection)
    return record


def recall_named(row: dict, connection=None) -> dict | None:
    """按持久化居民ID查找，校验鱼种/水域；名字不是唯一身份。"""
    fish_id = row.get("namedfish_id")
    if not fish_id:
        return None
    record = state.get(str(fish_id), connection)
    if record is not None and (
            record["place"] != row.get("place")
            or record["system_id"] != row.get("system_id")):
        raise ValueError("明星居民身份与本次鱼获不一致")
    return record


def on_released(row: dict, angler_name: str | None = None,
                stamp: int | float | None = None,
                name: str | None = None, *, connection=None) -> dict | None:
    """再次钓到明星居民并放生：追加历史 + 让它继续增长。

    ``name`` 是玩家这次在上鱼界面填的名字：非空且与原名不同就**改名**
    （用户 2026-11-16 反馈：再次钓上并重命名后，水域里还是旧名字）。
    入户（``on_kept``）不需要改名——鱼已经离开水域。
    """
    text = (name or "").strip() if isinstance(name, str) else ""
    ok, reason = validate_name(text)
    if not ok:
        raise ValueError(reason)
    c = state.conn() if connection is None else connection
    with dbutil.write_transaction(c):
        record = recall_named(row, c)
        # Another player may have kept this resident while this fish was still
        # in flight. Its stale snapshot may be released, never resurrected.
        if record is None or not record["active"]:
            return record
        if text and text != record["name"]:
            state.rename(record["id"], text, c)
        entry = history_entry({
            "weight_g": row.get("weight_g"), "length_m": row.get("length_m"),
            "caught_count": record.get("caught_count") or 0,
            "bait_id": row.get("bait") or row.get("bait_id") or "",
            "userid": row.get("userid"),
        }, angler_name, stamp)
        return state.append_history(record["id"], entry, released=True,
                                    weight_g=row.get("weight_g"), connection=c)


def on_kept(row: dict, connection=None) -> bool:
    """再次钓到明星居民并入户：它从水域里消失。"""
    if not row.get("namedfish_id"):
        return False
    c = state.conn() if connection is None else connection
    with dbutil.write_transaction(c):
        record = recall_named(row, c)
        if record is None or not record["active"]:
            raise state.NamedFishUnavailable("该明星居民已被其他玩家入护或卖出，请选择放生")
        entry = history_entry({
            "weight_g": row.get("weight_g"), "length_m": row.get("length_m"),
            "caught_count": record.get("caught_count") or 0,
            "bait_id": row.get("bait") or row.get("bait_id") or "",
            "userid": row.get("userid"),
        }, stamp=row.get("caught_at"))
        state.append_history(record["id"], entry, released=False, connection=c)
        return state.deactivate(record["id"], c)
