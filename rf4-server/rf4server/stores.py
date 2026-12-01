"""商店货架数据（22/1、22/5）。

数据来自官服 live 抓包（同版本 4.0.25034），响应格式已由客户端反序列化器确认：

    22/1 = 03 03 "140" + u16 count + count × (01 + u32 501 + 商品字段)
    22/5 = 03 03 "149" + u16 count + count × (01 + u32 560 + 销售字段)

商品字段（bkcgemhagon，对象内偏移 +0x10/+0x28/+0x20/+0x18）::

    str8 systemId
    i64  银币价（分）    -> +0x28，客户端缺货判定读它
    i64  金币价          -> +0x20，金币按钮读它
    i32  库存            -> +0x18，客户端缺货判定读它

客户端商店列表来自本地物品定义表按类别过滤，22/1 只补价格/库存：

* 条目不在 22/1 里，或 银币价 < 1、库存 < 1 时显示
  `kDlg_Shop_OutOfStock`（在库房没有），购买按钮不可用；
* 金币按钮只要求金币价 > 0。

库存由本模块运行时维护：购买扣减、每 10 分钟补货一次（`start_restock`）。
文件里的库存是“满库存”基准值，重启服务端即恢复。

销售字段顺序（niojbdbpfld）: str8 id, f32 ?, i64 ?, f32 ?, i64 ?

前缀里的 "140"/"149" 是客户端类型解析器注册的数组元素名，必须原样带上，
否则客户端用 TypeFromString 查不到类型会抛异常。
"""

from __future__ import annotations

import json
import logging
import os
import struct
import threading
import time
from contextlib import contextmanager

from rf4server import pricetable

log = logging.getLogger("realtime")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data", "store_items.json")

STORE_ITEM_TYPE = 501
SALE_TYPE = 560
STORE_ARRAY_HEAD = b"\x03\x03\x31\x34\x30"  # 03 03 "140"
SALE_ARRAY_HEAD = b"\x03\x03\x31\x34\x39"   # 03 03 "149"

# 补货周期（秒）。用户要求每 10 分钟补一次。
RESTOCK_INTERVAL = 600


# 未单独抓包的店铺按前缀复用同类货架，避免“没货”。
# 值里的候选顺序：先精确命中 _STORES，都缺时用最后一项。
# 2026-11-07 用户要求：渔具店 / 工业品店 / 食品店全部地图统一用官服抓包
# 货架（fishingstore_012 / tool_store_012 / foodstore_volhov）。
# 分两层：先看特例前缀（有专属抓包货架的店），再按客户端商店配置
# ffnjofkofke 的 kind 归类（data/store_configs_all.json），最后才用通用
# 前缀兜底配置里没有字面量的店（例如 cafestore_002）。
PREFIX_SPECIAL = (
    ("craft_lures", "craft_lures_015"),
    ("tungus", "tungus_015"),
    ("varyag", "varyag_012"),
    ("farmstore", "farmstore_002"),
    ("kala_store", "foodstore_volhov"),
    # 集市渔具店（kind 0）的 store id 带大写 S，必须先于 ny_bazaar 食品店前缀；
    # 否则配置里没有字面量的新地图店会被误判成食品店。
    ("ny_bazaarStore", "fishingstore_012"),
    ("admin", "admin_01"),
    ("atm", "atm_01"),
    ("arm_", "atm_01"),
)
PREFIX_FALLBACK = (
    ("fishing_store", "fishingstore_012"),
    ("fishingstore", "fishingstore_012"),
    ("fishstore", "fishingstore_012"),
    ("belugastore", "fishingstore_012"),
    ("zeiman_store", "fishingstore_012"),
    ("tool_store", "tool_store_012"),
    ("sawmill", "tool_store_012"),
    ("food_store", "foodstore_volhov"),
    ("foodstore", "foodstore_volhov"),
    ("level_004_foodshop", "foodstore_volhov"),
    ("bakery", "foodstore_volhov"),
    ("milkstore", "foodstore_volhov"),
    ("mill", "foodstore_volhov"),
    ("paseka", "foodstore_volhov"),
    ("cafestore", "foodstore_volhov"),
    ("arbuz_store", "foodstore_volhov"),
    ("monkeycola", "foodstore_volhov"),
    ("angara", "foodstore_volhov"),
    ("ny_bazaar", "foodstore_volhov"),
    ("nybaazar", "foodstore_volhov"),
    ("nybazaar", "foodstore_volhov"),
)
DEFAULT_STORE = "fishingstore_012"

# 客户端商店配置的 kind -> 货架。kind 0 渔具/品牌钓具、1 食品杂货、
# 2 修理店、3 管理机构、4 船票站、5 ATM/当铺、6 工业品/木材、
# 7 农场/房屋/合作社、8 租车/旅游。没有列出的 kind（修理店、船票站）
# 不卖普通商品，继续走 DEFAULT_STORE 或各自的专用流程。
KIND_SHELVES = {
    0: "fishingstore_012",
    1: "foodstore_volhov",
    3: "admin_01",
    5: "atm_01",
    6: "tool_store_012",
}

STORE_CONFIG_PATH = os.path.join(ROOT, "data", "store_configs_all.json")

# 客户端商店列表来自本地价目表（数据块 3）。22/1 只覆盖**已有记录**的
# 价格/库存，按 systemId 找不到的记录客户端直接丢弃；而价目表里有记录的
# 商品客户端一定会显示、也一定能点。所以 22/1 必须给这些商品补行，否则
# 玩家看到「有货有价」点下去服务端拒单，界面就是「没反应」。
# 2026-11-11 实测：kala_12pack / tungus_12pack / sb_box 都属这一类。
# 价目表回落的商品满库存基准：客户端显示价目表的 stock=1，但服务端不能
# 真按 1 卖（买第二件就拒 = 又是「点购买没反应」）。随 10 分钟补货恢复。
PRICE_TABLE_STOCK = 9999

# 用户 2026-11-11 晚要求：「用补丁控制，让新年博览会（ny_bazaar）在食品店、
# 波莫瑞（pomor）在钓鱼站显示，不要放行所有」。客户端侧由数据块 5 把这两个
# 品牌从各店 strings1 黑名单里等长改名（tools/build_store_config_block.py）；
# 服务端 22/1 这边同样对这两个品牌放行，其余按官方 strings1/strings2 过滤。
# 22/1 的条目在客户端是绕过过滤直接进列表的，服务端不过滤等于白恢复分隔。
DENY_BRAND_EXCEPTIONS = frozenset({"pomor", "ny_bazaar", "monkey_cola",
                                  "brand_angara", "brand_varyag"})

# 品牌整体在 strings1 黑名单里、但用户点名要在普通渔具店卖的单个商品。
# 2026-11-11 晚：Pelengas（chernomorets 品牌）要上架，但同品牌其它 Pelengas
# 变体和配件不跟着放行。
ITEM_DENY_EXCEPTIONS = frozenset({"spinreel_pelengas",
                                  # 2026-11-11 晚：冬莓莫尔斯（brand_varyag 黑名单）
                                  # 用户要求放进食品店。
                                  "m_bottle_ny26"})


def _load_store_kinds() -> dict[str, int]:
    """store_id -> kind，来自客户端商店配置导出（205 家店）。"""
    try:
        raw = json.load(open(STORE_CONFIG_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("缺少客户端商店配置 %s，退回纯前缀映射", STORE_CONFIG_PATH)
        return {}
    out = {}
    for row in raw.get("stores", []):
        sid, kind = row.get("store_id"), row.get("kind")
        if isinstance(sid, str) and type(kind) is int:
            out[sid] = kind
    return out


_STORE_KINDS = _load_store_kinds()

# Verified type13040/class76 client definitions, omitted by the old inventory
# definition export. These are account rights bought through 3/33, not items
# delivered through the ordinary inventory-purchase RPC.
HOUSE_STORES = {
    "housestore_003": ("level_003_viiveri_lake_house", "level_003_viiveri_lake", 8840),
    "housestore_012": ("level_012_north_sea_house", "level_012_north_sea", 8841),
}


def _house_rule(store_id: str | None) -> dict | None:
    known = HOUSE_STORES.get(store_id)
    if known is None:
        return None
    from rf4server import travel

    house_id, place, definition_index = known
    rules = travel.load_rules()
    row = rules.get("houses", {}).get(house_id)
    if not isinstance(row, dict):
        return None
    if (row.get("store_id") != store_id or row.get("place") != place
            or row.get("definition_index") != definition_index
            or travel.house_id_for_place(place, rules=rules) != house_id):
        return None
    return row


def house_rows(store_id: str | None) -> list:
    """Build only verified house offers; an unknown silver price stays disabled.

    Stock 1 is an availability flag for each account's permanent right, not a
    globally consumable house. The 3/33 transaction enforces one purchase.
    """
    row = _house_rule(store_id)
    if row is None:
        return []
    gold, silver = row.get("gold"), row.get("silver_cents")
    gold = gold if type(gold) is int and 0 < gold <= 0x7FFFFFFFFFFFFFFF else 0
    silver = silver if type(silver) is int and 0 < silver <= 0x7FFFFFFFFFFFFFFF else 0
    if not gold and not silver:
        return []
    return [(HOUSE_STORES[store_id][0], silver, gold, 1)]


def _enc_str8(s: str) -> bytes:
    raw = s.encode("utf-8")
    if len(raw) > 0xFE:
        raise ValueError(f"商店条目 id 过长: {s!r}")
    return bytes((len(raw),)) + raw


def _load() -> tuple[dict[str, list], list]:
    if not os.path.exists(DATA_PATH):
        log.warning("缺少商店数据 %s", DATA_PATH)
        return {}, []
    raw = json.load(open(DATA_PATH, encoding="utf-8"))
    return raw.get("stores", {}), raw.get("sale", [])


def _data_mtime() -> float | None:
    try:
        return os.path.getmtime(DATA_PATH)
    except OSError:
        return None


_STORES, _SALE = _load()
_STORES_MTIME = _data_mtime()
# 22/1 过滤后的缓存：客户端本地目录里没有的商品（鱼获、旧版本盒子等）
# 不能出现在价格表里——客户端根本不渲染它们，玩家也买不到；真买到时
# 服务端构造不出 DTO，只会扣钱不发货。
_FILTERED: dict[str, list] = {}
# 22/1 的「价目表补行」结果，同样按 store_id 缓存；数据/价目块变化时清空。
_EFFECTIVE: dict[str, list] = {}
_DEF_BRANDS: dict[str, str] | None = None
_CONFIG_ALL: dict[str, dict] | None = None

# 运行时库存：(店铺 key, systemId) -> 当前库存。文件里的值是满库存基准，
# 没有覆盖项的条目直接用基准值。
_STOCK: dict[tuple[str, str], int] = {}
_STOCK_LOCK = threading.RLock()


_STORE_INDEX: dict[int, list[str]] | None = None
_CUSTOM_STAMP: tuple | None = None


def _custom_stamp() -> tuple:
    """自定义商品配置版本（data/custom_parts.json 的 mtime+size）。"""
    try:
        from rf4server import customparts

        return tuple(customparts.stamp())
    except Exception:  # noqa: BLE001
        return (0.0, 0)


def _custom_rows(store_id: str | None) -> list[list]:
    """自定义装备/线材的 22/1 行：只补给普通渔具店（kind 0）。

    白名单品牌店（strings2 非空）不掺入，交给调用方按品牌规则判断；
    这里返回文件格式的 [systemId, 银币分, 金币×100, 库存] 行。
    """
    if not store_id:
        return []
    # 自制拟饵专营店（craft_lures_*）只卖 Handmade 拟饵，不掺普通装备。
    if store_id.startswith("craft_lures"):
        return []
    kind = _STORE_KINDS.get(store_id)
    if kind is None:
        # 配置里没有字面量的店：只有确实解析到默认渔具货架的才补。
        if _resolve_key(store_id) != DEFAULT_STORE:
            return []
    elif kind != 0:
        return []
    try:
        from rf4server import customparts

        return [list(row) for row in customparts.shop_rows()]
    except Exception:  # noqa: BLE001
        log.exception("读取自定义商店商品失败")
        return []


def _refresh() -> None:
    """数据文件变化后热重载，改价格/库存不必重启服务端。"""
    global _STORES, _SALE, _STORES_MTIME, _CUSTOM_STAMP
    mtime = _data_mtime()
    stamp = _custom_stamp()
    if stamp != _CUSTOM_STAMP:
        _CUSTOM_STAMP = stamp
        _EFFECTIVE.clear()
    if mtime == _STORES_MTIME:
        return
    _STORES, _SALE = _load()
    _STORES_MTIME = mtime
    _FILTERED.clear()
    _EFFECTIVE.clear()
    with _STOCK_LOCK:
        _STOCK.clear()  # 新文件就是新的满库存基准
    log.info("商店数据热重载: %d 家店, 销售 %d 条", len(_STORES), len(_SALE))


def _resolve_key(store_id: str | None) -> str | None:
    """请求的 store id 实际命中哪份货架（库存按这份货架共享）。"""
    if not store_id:
        return None
    if store_id in HOUSE_STORES:
        return store_id
    if store_id.startswith("housestore"):
        return None
    if store_id in _STORES:
        return store_id
    for prefix, fallback in PREFIX_SPECIAL:
        if store_id.startswith(prefix) and fallback in _STORES:
            return fallback
    # 其余的按客户端商店配置的 kind 归类：渔具(0) / 食品(1) / 工业品(6) /
    # 管理(3) / ATM(5)。这样 205 家店（含大小写、_sura/_volhov 后缀、
    # 品牌店）都能命中对应货架，不用逐个写前缀。
    kind = _STORE_KINDS.get(store_id)
    if kind is not None:
        shelf = KIND_SHELVES.get(kind)
        if shelf in _STORES:
            return shelf
    for prefix, fallback in PREFIX_FALLBACK:
        if store_id.startswith(prefix) and fallback in _STORES:
            return fallback
    # 地图级商店形如 `level_004_admin` / `level_002_admin`（每个水体一个
    # 管理机构）。它们卖的是地图（papermap_*）+ 管理类商品，必须复用
    # `admin_01` 那份货架；落到默认的渔具店会让 22/1 里根本没有
    # `papermap_torfynoe_01`，客户端只能显示「在库房没有」。
    if "_admin" in store_id and "admin_01" in _STORES:
        return "admin_01"
    return DEFAULT_STORE if DEFAULT_STORE in _STORES else None


def resolve_key(store_id: str | None) -> str | None:
    """_resolve_key 的公开别名（购买扣库存时用）。"""
    _refresh()
    return _resolve_key(store_id)


def resolve_store(store_id: str | None) -> list | None:
    _refresh()
    if store_id in HOUSE_STORES:
        return house_rows(store_id)
    key = _resolve_key(store_id)
    return _STORES.get(key) if key else None


def stock_of(store_key: str, item_id: str, base: int) -> int:
    with _STOCK_LOCK:
        return _STOCK.get((store_key, item_id), base)


def consume(store_key: str | None, item_id: str, qty: int = 1) -> int:
    """购买后扣库存，返回剩余。库存缺省值取自数据文件的基准库存。

    船票/摩托车票走无限库存：票是 22/1 里动态补进货架的，不在 `_STORES` 数据里，
    按普通逻辑扣会一次性把运行库存打到 0（客户端随即显示「在库房没有」）。
    """
    if not store_key or qty <= 0:
        return 0
    if store_key in HOUSE_STORES:
        return 1 if item_id == HOUSE_STORES[store_key][0] else 0
    if any(str(item_id).startswith(p) for p in TICKET_SELL_PREFIXES):
        return TICKET_STOCK
    base = None
    for row in _effective_rows(store_key):
        if row[0] == item_id:
            base = int(row[3])
            break
    if base is None:
        # A permitted block-3-only offer uses the same stock baseline as
        # purchase_row. Otherwise its first purchase incorrectly exhausts it.
        quote = pricetable.row(item_id)
        base = (PRICE_TABLE_STOCK if quote and (quote[0] > 0 or quote[1] > 0)
                else 0)
    with _STOCK_LOCK:
        cur = _STOCK.get((store_key, item_id), base)
        cur = max(0, cur - qty)
        _STOCK[(store_key, item_id)] = cur
        return cur


def restock_all() -> int:
    """把所有商店恢复到文件里的满库存，返回被重置的条目数。"""
    with _STOCK_LOCK:
        n = len(_STOCK)
        _STOCK.clear()
    if n:
        log.info("商店补货完成：%d 条库存恢复为满", n)
    return n


def start_restock(interval: float = RESTOCK_INTERVAL,
                  stop_event: threading.Event | None = None) -> threading.Thread:
    """每 interval 秒补一次货（守护线程）。"""
    if interval <= 0:
        raise ValueError("restock interval must be positive")
    stop_event = stop_event if stop_event is not None else threading.Event()

    def run() -> None:
        while not stop_event.wait(interval):
            try:
                restock_all()
            except Exception:  # noqa: BLE001
                log.exception("商店补货失败")

    t = threading.Thread(target=run, name="store-restock", daemon=True)
    t.start()
    log.info("商店补货线程启动：每 %d 分钟补一次货", int(interval // 60))
    return t


def purchase_row(store_id: str | None, item_id: str) -> tuple | None:
    """Look up the same catalog row exposed by 22/1, including boat tickets."""
    _refresh()
    # House ownership must use the dedicated, atomic 3/33 purchase path.
    if store_id in HOUSE_STORES:
        return None
    key = _resolve_key(store_id)
    if not key or not store_id:
        return None
    rows = _effective_rows(store_id)
    for row in rows:
        if row[0] == item_id:
            return tuple(row)
    for row in ticket_rows(store_id):
        if row[0] == item_id:
            return tuple(row)
    # 客户端商店列表 = 22/1 ∪ 本地价目表（数据块 3）：价目表里有、22/1 没行
    # 的商品客户端照样显示、照样能点，价格就是价目表原价。这里按同一个价
    # 成交，否则就是「点了购买没反应」。库存给满库存基准——价目表里
    # stock 恒为 1，真按它卖，买第二件就会被拒。
    hit = pricetable.row(item_id)
    if hit is not None and _brand_allowed(store_id, item_id):
        silver, gold, _stock = hit
        if int(silver) > 0 or int(gold) > 0:
            return (item_id, int(silver), int(gold), PRICE_TABLE_STOCK)
    return None


@contextmanager
def purchase_stock(store_id: str, item_id: str, price: int, *, gold: bool = False):
    """Reserve one catalog unit while the caller commits payment and delivery.

    Yield None for a stale/invalid quote or unavailable stock. The caller marks
    the reservation committed only after its SQLite transaction succeeds.
    """
    with _STOCK_LOCK:
        row = purchase_row(store_id, item_id)
        key = _resolve_key(store_id)
        expected = int(row[2 if gold else 1]) if row else 0
        current = stock_of(key, item_id, int(row[3])) if row and key else 0
        if expected <= 0 or int(price) != expected or current <= 0:
            yield None
            return
        reservation = {"committed": False}
        yield reservation
        if reservation["committed"]:
            consume(key, item_id)


# Native workshop definitions present on the raw shelves but absent from both
# retail data blocks. They cannot be delivered as standalone inventory cards.
WORKSHOP_ONLY = frozenset({
    "reellineguide_1", "reelbrakeknob_1", "reelhandle_1",
    "reelstardrag_1", "reelgearled_1", "reelgearwormshaft_1",
})

def _known_rows(name: str, rows: list) -> list:
    """去掉客户端物品定义表里不存在的商品。"""
    cached = _FILTERED.get(name)
    if cached is not None:
        return cached
    from rf4server import items

    out = []
    for row in rows:
        sid = row[0] if isinstance(row, (list, tuple)) else row.get("systemId")
        if sid and sid not in WORKSHOP_ONLY and items.item_definition(str(sid)) is not None:
            out.append(row)
    _FILTERED[name] = out
    if len(out) != len(rows):
        log.info("22/1 %s 过滤掉 %d 条客户端没有定义的商品（%d -> %d）",
                 name, len(rows) - len(out), len(rows), len(out))
    return out


def _store_configs() -> dict[str, dict]:
    """store_id -> 客户端商店配置（ffnjofkofke 导出，205 家店）。"""
    global _CONFIG_ALL
    if _CONFIG_ALL is not None:
        return _CONFIG_ALL
    out: dict[str, dict] = {}
    try:
        raw = json.load(open(STORE_CONFIG_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    for row in raw.get("stores") or []:
        sid = row.get("store_id")
        if isinstance(sid, str):
            out[sid] = row
    _CONFIG_ALL = out
    return out


def _item_brand(system_id: str) -> str:
    global _DEF_BRANDS
    if _DEF_BRANDS is None:
        table: dict[str, str] = {}
        try:
            raw = json.load(open(os.path.join(ROOT, "data", "item_defs_full.json"),
                                 encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        for x in raw.get("items") or []:
            sid = str(x.get("s50") or "")
            if sid:
                table[sid] = str(x.get("brand20") or "")
        _DEF_BRANDS = table
    return _DEF_BRANDS.get(system_id, "")


def _brand_rules(store_id: str | None) -> tuple[set[str], set[str]]:
    """(strings2 白名单, strings1 黑名单)，黑名单里用户点名的品牌放行。"""
    if not store_id:
        return set(), set()
    cfg = (_store_configs().get(store_id)
           or _store_configs().get(_resolve_key(store_id) or "")
           or {})
    allow = {str(x) for x in (cfg.get("strings2") or [])}
    deny = {str(x) for x in (cfg.get("strings1") or [])}
    return allow, deny - DENY_BRAND_EXCEPTIONS


def _brand_allowed(store_id: str | None, item_id: str) -> bool:
    """Local price-table quotes obey the same shop restrictions as 22/1."""
    allow, deny = _brand_rules(store_id)
    brand = _item_brand(item_id)
    return (item_id not in WORKSHOP_ONLY and (not allow or brand in allow)
            and (brand not in deny or item_id in ITEM_DENY_EXCEPTIONS))


def _effective_rows(store_id: str | None) -> list:
    """22/1 下发的行 = 该店抓包货架，按商店品牌规则过滤。

    客户端商店过滤恢复官方行为（不再注入 0xA68080 全放行），精确放行的
    只有 ny_bazaar / pomor（数据块 5 改了 strings1）。22/1 的条目在客户端
    绕过过滤直接进列表，所以服务端要执行同样的品牌过滤，否则补进去的行
    照样显示，等于没恢复分隔。
    """
    if not store_id:
        return []
    cached = _EFFECTIVE.get(store_id)
    if cached is not None:
        return cached
    key = _resolve_key(store_id)
    base = _STORES.get(key) if key else None
    if not base:
        return []
    rows = list(_known_rows(store_id, base))
    allow, deny = _brand_rules(store_id)
    if allow:
        rows = [row for row in rows if _item_brand(row[0]) in allow]
    if deny:
        rows = [row for row in rows
                if _item_brand(row[0]) not in deny or row[0] in ITEM_DENY_EXCEPTIONS]
    # 自定义装备/线材（data/custom_parts.json 里带 shop 的件）：普通渔具店
    # 统一上架。它们不在官方 item_defs_full.json 里，品牌为空，不会被
    # strings1 黑名单命中；白名单品牌店（allow 非空）不掺入。
    if not allow:
        custom = _custom_rows(store_id)
        if custom:
            have = {row[0] for row in rows}
            rows.extend(row for row in custom if row[0] not in have)
    _EFFECTIVE[store_id] = rows
    return rows


def resolve_store(store_id: str | None) -> list | None:
    _refresh()
    if store_id in HOUSE_STORES:
        return house_rows(store_id)
    key = _resolve_key(store_id)
    return _STORES.get(key) if key else None


def store_payload(store_id: str | None) -> bytes:
    _refresh()
    if store_id in HOUSE_STORES:
        rows = house_rows(store_id)
        out = bytearray(STORE_ARRAY_HEAD + struct.pack("<H", len(rows)))
        for name, silver, gold, available in rows:
            out += b"\x01" + struct.pack("<I", STORE_ITEM_TYPE) + _enc_str8(name)
            out += struct.pack("<qqi", silver, gold, available)
        return bytes(out)
    key = _resolve_key(store_id)
    items = _effective_rows(store_id) if _STORES.get(key) else []
    if not items:
        if _STORES.get(key) is None:
            log.warning("22/1 无商店数据（%r），返回空货架", store_id)
            key = ""
    elif store_id and store_id.startswith("rentbike"):
        # 琥珀湖租赁点（kind=8）本地目录里只有四轮摩托车票，它复用的渔具
        # 货架（1.4 万条）发过去客户端一条都不渲染，只留下面补的票。
        items = []
    elif store_id not in _STORES:
        log.info("22/1 %r 未单独抓包，复用同类货架 %d 条", store_id, len(items))
    # 售票处/租赁点：动态补上该地图的票（10 银币、满库存）。
    ticket_list = ticket_rows(store_id)
    if ticket_list:
        have = {row[0] for row in items}
        items = list(items) + [row for row in ticket_list if row[0] not in have]
    out = bytearray(STORE_ARRAY_HEAD)
    out += struct.pack("<H", len(items))
    for name, v1, v2, v3 in items:
        out += b"\x01" + struct.pack("<I", STORE_ITEM_TYPE)
        out += _enc_str8(name)
        # 客户端会用正数金币价开启购买按钮，售罄时隐藏该报价。
        stock = stock_of(key, name, v3)
        out += struct.pack("<qqi", v1, v2 if stock > 0 else 0, stock)
    return bytes(out)


def sale_payload() -> bytes:
    _refresh()
    house_ids = {row[0] for row in HOUSE_STORES.values()}
    sales = [row for row in _SALE if row[0] not in house_ids]
    for store_id, (house_id, _place, _index) in HOUSE_STORES.items():
        rule = _house_rule(store_id)
        if not rule or not house_rows(store_id):
            continue
        prices = []
        for price_key, discount_key in (("gold_sale", "gold_sale_discount_percent"),
                                         ("gold_premium_sale", "gold_premium_sale_discount_percent")):
            price, discount = rule.get(price_key), rule.get(discount_key)
            if (type(price) is int and 0 < price <= 0x7FFFFFFFFFFFFFFF
                    and type(discount) in (int, float) and 0 < discount <= 100):
                prices.extend((discount, price))
            else:
                prices.extend((0.0, 0))
        if any(prices):
            sales.append((house_id, *prices))
    out = bytearray(SALE_ARRAY_HEAD)
    out += struct.pack("<H", len(sales))
    for name, f1, i1, f2, i2 in sales:
        out += b"\x01" + struct.pack("<I", SALE_TYPE)
        out += _enc_str8(name)
        out += struct.pack("<fqfq", f1, i1, f2, i2)
    return bytes(out)


def stats() -> dict[str, int]:
    _refresh()
    return {k: len(v) for k, v in _STORES.items()}


# ---------------------------------------------------------------------------
# 售票处 / 租赁点的票
#
# 客户端商店界面按「本地商品目录 × 22/1 价格表」渲染，票是类别 39 的物品
# （ticket_boat_<地图>_<小时数>、ticket_quad_<地图>_<小时数>，brand20 =
# admin_<地图>，见 data/item_defs_full.json）。官服抓包的 store_items.json
# 只覆盖了 8 家普通商店、没有任何票，所以码头售票处和琥珀湖的四轮摩托车
# 租赁点（rentbike_14）都显示「在库房没有」。这里按店铺动态补货：
#
#   码头售票处（kind 3 管理机构 / 4 船票站）   -> ticket_boat_*
#   四轮摩托车租赁点（rentbike_*，琥珀湖）     -> ticket_quad_*
#
# 两类票统一 10 银币（=1000 分）、满库存 999，随普通商店每 10 分钟一起补货。
TICKET_PRICE_CENTS = 1000   # 10 银币，客户端显示值 = 分 ÷ 100
TICKET_STOCK = 999
TICKET_SELL_PREFIX = "ticket_boat"      # 码头/管理机构卖的船票
RENTBIKE_SELL_PREFIX = "ticket_quad"    # 租赁点卖的四轮摩托车票
TICKET_SELL_PREFIXES = (TICKET_SELL_PREFIX, RENTBIKE_SELL_PREFIX)
# 本地没有对应票定义的地图（惟有诺克河/白河/亚马河…）用通用 B 类票。
TICKET_FALLBACK_BRAND = "admin_komar"

_STORE_PLACE: dict[str, str] | None = None
_STORE_KIND: dict[str, int] = {}
_STORE_BRANDS: dict[str, list[str]] = {}
_TICKET_BY_BRAND: dict[str, list[str]] | None = None


def _sells_tickets(store_id: str, kind: int) -> bool:
    """这家店是否需要动态上架票：码头售票处 + 四轮摩托车租赁点。"""
    if kind in (3, 4):
        return True
    return store_id.startswith("rentbike")


def _load_store_places() -> dict[str, str]:
    """售票处/租赁点（kind=3/4 admin_*|boatstation_*、rentbike_*）的 store_id -> 地图名。"""
    global _STORE_PLACE
    if _STORE_PLACE is not None:
        return _STORE_PLACE
    out: dict[str, str] = {}
    path = os.path.join(ROOT, "data", "store_configs_all.json")
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except OSError:
        raw = {}
    for s in raw.get("stores") or []:
        sid = str(s.get("store_id") or "")
        kind = int(s.get("kind") or -1)
        if not sid or not _sells_tickets(sid, kind):
            continue
        out[sid] = str(s.get("extra") or "")
        _STORE_KIND[sid] = kind
        _STORE_BRANDS[sid] = [str(x) for x in (s.get("strings2") or [])]
    _STORE_PLACE = out
    return out


def _load_tickets() -> dict[str, list[str]]:
    """品牌（brand20）-> 该品牌可卖的票 systemId 列表（船票 + 摩托车票）。"""
    global _TICKET_BY_BRAND
    if _TICKET_BY_BRAND is not None:
        return _TICKET_BY_BRAND
    out: dict[str, list[str]] = {}
    path = os.path.join(ROOT, "data", "item_defs_full.json")
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except OSError:
        raw = {}
    for x in raw.get("items") or []:
        sid = str(x.get("s50") or "")
        if not any(sid.startswith(p) for p in TICKET_SELL_PREFIXES):
            continue
        # 1 分钟调试票（ticket_quad_carp_2min）不上架：客户端目录里它排在
        # 正常票旁边，买了只会显示「租期 1 分钟」。船票的 *_2min 保持现状。
        if sid.startswith(RENTBIKE_SELL_PREFIX) and sid.endswith("_2min"):
            continue
        brand = str(x.get("brand20") or "")
        if brand.startswith("admin_"):
            out.setdefault(brand, []).append(sid)
    for rows in out.values():
        rows.sort()
    _TICKET_BY_BRAND = out
    return out


def ticket_rows(store_id: str | None) -> list[tuple[str, int, int, int]]:
    """这家店要动态上架的票（与 store_payload 行格式一致：(systemId, 银币分, 金币, 库存)）。"""
    if not store_id:
        return []
    places = _load_store_places()
    if store_id not in places:
        return []
    rentbike = store_id.startswith("rentbike")
    wanted = RENTBIKE_SELL_PREFIX if rentbike else TICKET_SELL_PREFIX
    tickets = _load_tickets()
    sids: list[str] = []
    for brand in _STORE_BRANDS.get(store_id) or []:
        sids.extend(tickets.get(brand) or [])
    if not sids and not rentbike:
        # 地图没有自己的票定义时用通用 B 类船票；租赁点缺票不能拿船票顶，
        # 否则「租赁点」界面会冒出船票。
        sids = list(tickets.get(TICKET_FALLBACK_BRAND) or [])
    rows: list[tuple[str, int, int, int]] = []
    seen: set[str] = set()
    for sid in sids:
        if not sid.startswith(wanted) or sid in seen:
            continue
        seen.add(sid)
        rows.append((sid, TICKET_PRICE_CENTS, 0, TICKET_STOCK))
    return rows
