"""轮油属性：轮子所有部件耐久加成与抛投距离加成。

数据来自 `data/reel_oils.json`（用户 2026-11-15 提供，21 种油的名称、
银币价、耐久加成、抛投加成）。客户端定义表里没有这些服务端要用的
数值，所以单独存一份，改完热重载、不用重启。

油是卷线器元素（wire type 149）的嵌套子件 `fblnceginlm`（wire type
150，物品类别 10）。子件的定义下标 `iofbjlaadfg` 经
`items.def_index_map()` 换成 systemId，就是 `*_reel_oil` / `oil_aquatica`。

属性口径：

* `durability_pct`：轮子所有部件（齿轮/轴承/线杯/摩擦片/油/发动机）
  的耐久加成。100 = 原样；267.3 = 磨损量除以 2.673，也就是耐久能用
  2.673 倍长。滚动成磨损系数 `100 / durability_pct`。
* `cast_pct`：抛投距离加成百分比，乘到 14/1 的抛投参数上
  （`gaaciajpnjg` = 基础 50m × 技能 × (1 + cast_pct/100)）。

没有安装油、油不在表里、元素解析失败时都返回中性值（1.0），不改变
原有行为。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading

from rf4server import dtomodel, items

log = logging.getLogger("realtime")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data", "reel_oils.json")

# 卷线器 DTO 里油子件所在的字段（wire type 150，类别 10 reel_oil）。
NET_REEL = 149
OIL_FIELD = "fblnceginlm"

_lock = threading.RLock()
_oils: dict[str, dict] | None = None
_mtime: float | None = None
_ELEMENT_CACHE: dict[bytes, str | None] = {}
_CACHE_LIMIT = 512


def _data_mtime() -> float | None:
    try:
        return os.path.getmtime(DATA_PATH)
    except OSError:
        return None


def oils() -> dict[str, dict]:
    """轮油属性表（按文件 mtime 热重载）。"""
    global _oils, _mtime
    mtime = _data_mtime()
    with _lock:
        if _oils is not None and mtime == _mtime:
            return _oils
        table: dict[str, dict] = {}
        try:
            raw = json.load(open(DATA_PATH, encoding="utf-8"))
            for sid, row in (raw.get("oils") or {}).items():
                if not isinstance(row, dict):
                    continue
                table[str(sid)] = {
                    "name": str(row.get("name") or sid),
                    "silver_cents": int(row.get("silver_cents") or 0),
                    "durability_pct": float(row.get("durability_pct") or 100.0),
                    "cast_pct": float(row.get("cast_pct") or 0.0),
                }
        except (OSError, ValueError, TypeError):
            log.exception("读取轮油属性表失败，按中性值处理")
            table = {}
        _oils, _mtime = table, mtime
        _ELEMENT_CACHE.clear()
        return _oils


def info(system_id: str | None) -> dict | None:
    if not system_id:
        return None
    return oils().get(str(system_id))


def durability_pct(system_id: str | None) -> float:
    row = info(system_id)
    value = float((row or {}).get("durability_pct") or 100.0)
    return value if value > 0 else 100.0


def durability_factor(system_id: str | None) -> float:
    """磨损量缩放：1.0 = 原样，0.5 = 磨损减半（加成 200%）。"""
    return 100.0 / durability_pct(system_id)


def cast_pct(system_id: str | None) -> float:
    row = info(system_id)
    return float((row or {}).get("cast_pct") or 0.0)


def cast_factor(system_id: str | None) -> float:
    return 1.0 + cast_pct(system_id) / 100.0


def oil_id(element: bytes | None) -> str | None:
    """从卷线器元素里读油子件的 systemId；不是卷线器/没有油时返回 None。"""
    if not element or len(element) < 5 or element[0] != 0x01:
        return None
    try:
        tid = int.from_bytes(element[1:5], "little")
        if tid != NET_REEL:
            return None
        lay = items.layouts()
        if lay.get(tid) is None:
            return None
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001 - 解析失败按“没有油”处理
        return None
    sub = fields.get(OIL_FIELD)
    if not isinstance(sub, dict):
        return None
    sub_fields = sub.get("fields")
    if not isinstance(sub_fields, dict):
        return None
    def_index = sub_fields.get(dtomodel.FIELD_DEF)
    if not isinstance(def_index, int):
        return None
    sid = items.def_index_map().get(def_index)
    if not sid:
        return None
    return str(sid) if info(str(sid)) is not None else None


def oil_id_cached(element: bytes | None) -> str | None:
    """同 `oil_id`，按元素内容做小缓存。

    卷线器元素会随耐久注入变化（4/5、4/22 每次重建），所以缓存键必须是
    元素字节的哈希，不能只用 guid；元素一变就自然失效，不需要在各处
    手动清缓存。
    """
    if not element:
        return None
    key = hashlib.blake2b(bytes(element), digest_size=8).digest()
    with _lock:
        if key in _ELEMENT_CACHE:
            return _ELEMENT_CACHE[key]
    sid = oil_id(element)
    with _lock:
        if len(_ELEMENT_CACHE) >= _CACHE_LIMIT:
            _ELEMENT_CACHE.clear()
        _ELEMENT_CACHE[key] = sid
    return sid


def describe(system_id: str | None) -> str:
    """一行诊断文本（日志/调试用）。"""
    row = info(system_id)
    if row is None:
        return "未安装轮油"
    return ("%s：耐久 %.2f%%、抛投 +%.2f%%"
            % (row["name"], row["durability_pct"], row["cast_pct"]))
