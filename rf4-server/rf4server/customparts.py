"""自定义物品（轮子部件 + 商店装备/线材/辅料）。

配置在 ``data/custom_parts.json``，热加载（按修改时间 + 文件长度）。
这些物品不是官服商品，客户端定义表里没有，必须由服务端在**数据块 1**
（物品定义字典）里追加，见 ``tools/build_custom_parts_block.py``。

服务端侧的职责：
* 让 `items.item_definition` / `def_index_map` 认识这些 systemId（带
  改写后的定义下标），否则工作坊候选、换件下单、元素重建都查不到；
* 让工作坊按用户定的价格报价（银币/金币是**整件总价**，含工时）；
* 把零件参数（制动力/齿比/电机功率）合成到“定义对象扩展格”，供
  `items.def_float` 与 `items.engine_spec` 使用；
* 带 ``shop`` 字段的装备/线材进商店：`shop_rows()` 供 22/1 货架，
  `shop_catalog()` 供数据块 2 商品目录，`shop_prices()` 供数据块 3 价目表；
* `line_spec()` / `pack_qty()` 给编织线与转环辅料提供出厂长度、直径、
  强度与“一份几个”。

定义下标从官方表最后一条 +1 开始按配置顺序分配，构建器与运行时用同一
规则，所以不需要额外的索引文件。
"""

from __future__ import annotations

import json
import os
import struct
import threading

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "data")
_PATH = os.path.join(DATA_DIR, "custom_parts.json")

# 定义对象扩展格的字段映射：语义键 -> (ext 下标, 低/高 32 位, 编码)
#   ext 下标从 +0x60 起、每 8 字节一格；"lo"/"hi" 指该格的低/高 32 位。
#   "float" 按 IEEE754 单精度写，模板里同一位置若本来是整型代码位，
#   由构建器按模板值类型决定（见 `_encode_param`）。
PARAM_SLOTS = {
    # 摩擦片 pplabnmcenp(12033) +0x60 omghfmdfjpc = 实际最大拖曳力(kg)
    9: {"max_drag_kg": (0, "lo", "float")},
    # 齿轮 hmnhalpogal(12037) +0x60 dpgbopbanal = 第一齿比、
    # +0x64 ihpehdcihnk = 第二齿比（**双速齿轮**；官方 26 条双速件
    # reelgearmain_*/RGM_BLG_* 有非零值，如 4.8:1 配 1.6:1，单速件为 0）。
    52: {"ratio": (0, "lo", "float"),
         "ratio2": (0, "hi", "float")},
    # 电机 pdibmmelghc(120330) +0x60 收线速度(米/分钟)、+0x64 功率(kg)
    81: {"speed_m_per_min": (0, "lo", "float"),
         "power_kg": (0, "hi", "float")},
    # 线杯 fihklmgldio(12043) +0x68 djcepbpigpe = 储线量(米)、
    # +0x6c ciichedlnjh = 线径代码（查表下标，(线径mm−0.03)×100，
    # 客户端表上限 0.42mm=代码 39；写超出会被钳到 0.42 并重算储线量）
    8: {"capacity_m": (1, "lo", "float"),
        "line_code": (1, "hi", "int")},
}

_cache: dict | None = None
_cache_key: tuple[float, int] | None = None
_defs_cache: dict[str, list[int]] | None = None
_base_index: int | None = None


def _raw() -> dict:
    global _cache, _cache_key
    try:
        st = os.stat(_PATH)
        key = (st.st_mtime, st.st_size)
    except OSError:
        _cache, _cache_key = {"enabled": False, "parts": []}, None
        return _cache
    if _cache is not None and _cache_key == key:
        return _cache
    try:
        with open(_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raw = {"enabled": False, "parts": []}
    if not isinstance(raw, dict):
        raw = {"enabled": False, "parts": []}
    raw.setdefault("enabled", True)
    parts = [p for p in (raw.get("parts") or []) if isinstance(p, dict)
             and p.get("system_id")]
    raw["parts"] = parts
    _cache, _cache_key = raw, key
    return raw


def enabled() -> bool:
    return bool(_raw().get("enabled", True))


def stamp() -> tuple[float, int]:
    """配置文件的 (mtime, size)，供商店/物品缓存判断是否要失效。"""
    _raw()
    return _cache_key or (0.0, 0)


def block_ready() -> bool:
    """自定义定义块是否已经生成（客户端才认识这些 systemId）。

    构建器把完整定义表写进 ``data/datablocks/block1.bin`` 并更新
    ``hashes.json`` 后，服务端 1/5 会让客户端重新下载块 1。没有这个文件
    时工作坊不能列出自定义件，否则 507 里是客户端查不到的 systemId。
    """
    path = os.path.join(DATA_DIR, "datablocks", "block1.bin")
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def parts() -> list[dict]:
    if not enabled():
        return []
    return list(_raw()["parts"])


def get(system_id: str) -> dict | None:
    for part in parts():
        if str(part.get("system_id")) == str(system_id):
            return part
    return None


def template_of(system_id: str) -> str | None:
    """自定义件的模板 systemId（没有配置返回 None）。

    服务端有些按 systemId 查的表（例如竿的部件 BOM item_bom.json、
    线材长度 line_defs.json）只收录官服商品；自定义件用模板的条目回落。
    """
    part = get(system_id)
    if part is None:
        return None
    template = part.get("template")
    return str(template) if template else None


def by_class(part_class: int) -> list[str]:
    """某品类可用的自定义件（工作坊候选）。"""
    out = []
    for part in parts():
        try:
            if int(part.get("class", -1)) == int(part_class):
                out.append(str(part["system_id"]))
        except (TypeError, ValueError):
            continue
    return out


# ------------------------------------------------------------------ 定义下标
def _official_defs() -> dict[str, list[int]]:
    global _defs_cache, _base_index
    if _defs_cache is None:
        try:
            with open(os.path.join(DATA_DIR, "item_defs.json"),
                      encoding="utf-8") as fh:
                _defs_cache = json.load(fh)
        except (OSError, ValueError):
            _defs_cache = {}
    if _base_index is None:
        _base_index = max((int(v[0]) for v in _defs_cache.values()), default=-1) + 1
    return _defs_cache


def base_def_index() -> int:
    _official_defs()
    return int(_base_index or 0)


def defs() -> dict[str, list[int]]:
    """systemId -> [定义下标, 品类, 类型id]，与 `data/item_defs.json` 同格式。"""
    official = _official_defs()
    out: dict[str, list[int]] = {}
    index = base_def_index()
    for part in parts():
        sid = str(part["system_id"])
        template = official.get(str(part.get("template") or ""))
        if template is None:
            continue
        out[sid] = [index, int(template[1]), int(template[2])]
        index += 1
    return out


def def_index(system_id: str) -> int | None:
    row = defs().get(str(system_id))
    return int(row[0]) if row else None


def type_id(system_id: str) -> int | None:
    row = defs().get(str(system_id))
    return int(row[2]) if row else None


# ------------------------------------------------------- 竿 × 杆胚变体定义
# 客户端物品详情页的「强度」读**物品定义**（ladpmfbekhn 12046 的
# kngaaefkpka），不读实例元素的 nlmnpekipjc；定义按 systemId 全局共享，
# 所以换杆胚后要让详情页显示新强度，只能让物品元素指向一条**预先写进
# 定义表**的「竿×杆胚」变体定义（2026-11-18 用户选择路线 1）。
#
# 变体定义复制原竿的全部字段，只改 systemId / 定义下标 / 强度；模型和
# 名称沿用原竿（icjbboidfga 原样保留）。变体追加在自定义件之后，下标
# 必须与构建器 `tools/build_custom_parts_block.py` 的追加顺序完全一致。
_VARIANTS: list[tuple[str, str, str, float]] | None = None
_VARIANT_KEY: tuple | None = None
_VARIANT_BY_PAIR: dict[tuple[str, str], str] | None = None
_VARIANT_ROD: dict[str, str] | None = None


def _bom_rods() -> list[str]:
    """有 BOM 的鱼竿（类别 3），按 systemId 排序保证下标稳定。"""
    try:
        with open(os.path.join(DATA_DIR, "item_bom.json"),
                  encoding="utf-8") as fh:
            bom = json.load(fh).get("items") or {}
    except (OSError, ValueError):
        return []
    official = _official_defs()
    rods: list[str] = []
    for sid in bom:
        info = official.get(str(sid))
        if info is not None and int(info[1]) == 3:
            rods.append(str(sid))
    return sorted(rods)


def variants() -> list[tuple[str, str, str, float]]:
    """[(变体systemId, 原竿systemId, 杆胚systemId, 承重kg)]，顺序固定。"""
    global _VARIANTS, _VARIANT_KEY, _VARIANT_BY_PAIR, _VARIANT_ROD
    key = stamp()
    if _VARIANTS is not None and _VARIANT_KEY == key:
        return _VARIANTS
    blanks: list[tuple[str, float]] = []
    for sid in by_class(36):
        kg = strength_kg(sid)
        if kg:
            blanks.append((sid, float(kg)))
    out: list[tuple[str, str, str, float]] = []
    by_pair: dict[tuple[str, str], str] = {}
    rod_of: dict[str, str] = {}
    for rod in _bom_rods():
        for sid, kg in blanks:
            vsid = "%s__b%d" % (rod, int(round(kg * 10)))
            out.append((vsid, rod, sid, kg))
            by_pair[(rod, sid)] = vsid
            rod_of[vsid] = rod
    _VARIANTS, _VARIANT_KEY = out, key
    _VARIANT_BY_PAIR, _VARIANT_ROD = by_pair, rod_of
    return out


def variant_defs() -> dict[str, list[int]]:
    """变体 systemId -> [定义下标, 3, kind]，接在自定义件之后。"""
    official = _official_defs()
    out: dict[str, list[int]] = {}
    index = base_def_index() + len(parts())
    for vsid, rod, _blank, _kg in variants():
        info = official.get(rod)
        if info is None:
            continue
        out[vsid] = [index, 3, int(info[2])]
        index += 1
    return out


def variant_sid(rod_system_id: str, blank_system_id: str) -> str | None:
    """「原竿 + 杆胚」对应的变体 systemId（没有该组合返回 None）。"""
    variants()
    return (_VARIANT_BY_PAIR or {}).get((str(rod_system_id),
                                         str(blank_system_id)))


def variant_rod(system_id: str) -> str | None:
    """变体 systemId -> 原竿 systemId；不是变体返回 None。"""
    variants()
    return (_VARIANT_ROD or {}).get(str(system_id))


# ------------------------------------------------------------------ 价格
def price_cents(system_id: str) -> int | None:
    """整件总价（银币分）。None 表示不是自定义件。

    ``price_silver`` 允许小数（例如转环 14.95 银币 = 1495 分），
    客户端按「分」显示时会还原成 14.95。
    """
    part = get(system_id)
    if part is None:
        return None
    try:
        silver = float(part.get("price_silver") or 0)
    except (TypeError, ValueError):
        return None
    if silver <= 0:
        return None
    return int(round(silver * 100))


def price_gold(system_id: str) -> int | None:
    """金币价；None = 该件不支持金币支付。"""
    part = get(system_id)
    if part is None:
        return None
    gold = part.get("price_gold")
    if gold is None:
        return None
    try:
        value = int(gold)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# ------------------------------------------------------------------ 参数
def strength_kg(system_id: str) -> float | None:
    """该件的“强度/最大拉力”（kg，写元素 nlmnpekipjc 的口径）。

    齿轮/电机沿用 ``max_pull_kg`` / ``power_kg``；钓竿、编织线、转环辅料
    用 ``strength_kg``（商店详情页的「强度」）。
    """
    part = get(system_id)
    if part is None:
        return None
    params = part.get("params") or {}
    for key in ("max_pull_kg", "power_kg", "strength_kg"):
        try:
            value = float(params.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def line_spec(system_id: str) -> dict | None:
    """自定义编织线/前导线的出厂参数（{m, d, kg}）；不是线材返回 None。

    对应官方 ``data/line_defs.json``：元素的 ``ljnnpokapig`` 是长度（米），
    ``lgjeahdobch`` 是直径（毫米），``nlmnpekipjc`` 是强度（公斤）。
    """
    part = get(system_id)
    if part is None:
        return None
    try:
        if int(part.get("class", -1)) not in (11, 15):
            return None
    except (TypeError, ValueError):
        return None
    params = part.get("params") or {}
    try:
        meters = int(params.get("length_m") or params.get("capacity_m") or 0)
        diameter = float(params.get("diameter_mm") or 0)
        strength = float(params.get("strength_kg") or 0)
    except (TypeError, ValueError):
        return None
    if meters <= 0:
        return None
    return {"m": meters, "d": diameter, "kg": strength}


def pack_qty(system_id: str) -> int | None:
    """该商品“一份”的数量（转环/别针买一次给几个）；没配置返回 None。"""
    part = get(system_id)
    if part is None:
        return None
    try:
        qty = int((part.get("params") or {}).get("pack_qty") or 0)
    except (TypeError, ValueError):
        return None
    return qty if qty > 0 else None


# ---------------------------------------------------------------- 商店
def shop_items() -> list[dict]:
    """带 ``shop`` 字段的自定义件（要上架的商品）。"""
    return [p for p in parts() if isinstance(p.get("shop"), dict)]


def shop_stock(system_id: str) -> int | None:
    part = get(system_id)
    if part is None or not isinstance(part.get("shop"), dict):
        return None
    try:
        stock = int(part["shop"].get("stock") or 0)
    except (TypeError, ValueError):
        stock = 0
    return stock if stock > 0 else 9999


def shop_rows() -> list[tuple[str, int, int, int]]:
    """22/1 货架行：(systemId, 银币分, 金币×100, 库存)。

    与官服抓包行格式一致；只列有银币价的件（金币价可以为 0）。
    """
    out: list[tuple[str, int, int, int]] = []
    for part in shop_items():
        sid = str(part["system_id"])
        silver = price_cents(sid)
        if not silver:
            continue
        gold = price_gold(sid) or 0
        out.append((sid, int(silver), int(gold) * 100,
                    int(shop_stock(sid) or 9999)))
    return out


def shop_catalog() -> list[tuple[str, int]]:
    """数据块 2 商品目录要追加的条目：(systemId, 金币×100)。"""
    out: list[tuple[str, int]] = []
    for part in shop_items():
        sid = str(part["system_id"])
        out.append((sid, int(price_gold(sid) or 0) * 100))
    return out


def shop_prices() -> list[list]:
    """数据块 3 价目表要追加的行：[systemId, 银币分, 金币×100, 库存]。

    官服价目表整表的银币字段都是 0（银币价由 22/1 下发），这里保持同样
    口径，只负责让客户端商品列表认识这条 systemId。
    """
    return [[sid, 0, gold, 1] for sid, gold in shop_catalog()]


def engine_spec(system_id: str) -> dict | None:
    part = get(system_id)
    if part is None or int(part.get("class", -1)) != 81:
        return None
    params = part.get("params") or {}
    try:
        speed = float(params.get("speed_m_per_min") or 0)
        power = float(params.get("power_kg") or 0)
    except (TypeError, ValueError):
        return None
    if speed <= 0 or power <= 0:
        return None
    return {"speed": speed, "power": power}


_full_ext_key = None
_full_ext_cache = {}
_full_ext_lock = threading.Lock()


def _official_extensions() -> dict:
    """Parse the large definition file once per version, shared by all parts."""
    global _full_ext_key, _full_ext_cache
    path = os.path.join(DATA_DIR, "item_defs_full.json")
    with _full_ext_lock:
        try:
            stat = os.stat(path)
            key = (os.path.abspath(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            _full_ext_key, _full_ext_cache = None, {}
            return _full_ext_cache
        if key != _full_ext_key:
            try:
                with open(path, encoding="utf-8") as fh:
                    full = json.load(fh)
                rows = {row["s50"]: tuple(row.get("ext") or ())
                        for row in full.get("items", []) if row.get("s50")}
            except (OSError, ValueError):
                return {}
            _full_ext_key, _full_ext_cache = key, rows
        return _full_ext_cache


def _template_ext(part: dict) -> list[str]:
    """模板定义的 24 格扩展（0x60..0x120），官方表里没有就全零。"""
    official = _official_defs()
    tpl = str(part.get("template") or "")
    info = official.get(tpl)
    out = ["0x0000000000000000"] * 24
    if info is None:
        return out
    ext = _official_extensions().get(tpl, ())
    for i in range(min(24, len(ext))):
        out[i] = str(ext[i])
    return out


def _pack_float(value: float) -> int:
    return struct.unpack("<I", struct.pack("<f", float(value)))[0]


def _encode_param(cell: int, half: str, kind: str, value: float,
                  template_cell: int) -> int:
    """把一个参数写进 8 字节格的高/低 32 位。

    ``auto`` 用模板同位置的值类型判断：模板那 32 位落在 1e6 以上说明是
    float 位模式（例如 0x42600000 = 56.0），写 float；否则模板存的是整型
    代码，按 ×100 取整写入（线径 0.5mm -> 50）。
    """
    lo = cell & 0xFFFFFFFF
    hi = (cell >> 32) & 0xFFFFFFFF
    src = lo if half == "lo" else hi
    if kind == "auto":
        if src > 1_000_000:
            bits = _pack_float(value)
        else:
            bits = int(round(float(value) * 100)) & 0xFFFFFFFF
    elif kind == "float":
        bits = _pack_float(value)
    else:
        bits = int(value) & 0xFFFFFFFF
    _ = template_cell
    if half == "lo":
        return (hi << 32) | bits
    return (bits << 32) | lo


def ext_hex(system_id: str) -> list[str] | None:
    """合成自定义件的定义扩展格（24 个 16 进制字符串，格式同 item_defs_full）。"""
    part = get(system_id)
    if part is None:
        return None
    template = _template_ext(part)
    cells = [int(c, 16) for c in template]
    slots = PARAM_SLOTS.get(int(part.get("class", -1)) or -1) or {}
    params = part.get("params") or {}
    for key, (idx, half, kind) in slots.items():
        if key not in params or idx >= len(cells):
            continue
        try:
            value = float(params[key])
        except (TypeError, ValueError):
            continue
        template_cell = int(template[idx], 16)
        cells[idx] = _encode_param(cells[idx], half, kind, value, template_cell)
    return ["0x%016x" % c for c in cells]


def ext_by_def_index(def_index: int) -> list[str] | None:
    for part in parts():
        sid = str(part["system_id"])
        if def_index(sid) == int(def_index):
            return ext_hex(sid)
    return None
