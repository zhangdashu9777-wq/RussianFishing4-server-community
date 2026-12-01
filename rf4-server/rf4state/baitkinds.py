"""鱼饵与拟饵的分类数据，供资格任务条件判定使用。

资格条件里存的是客户端枚举，而渔获记录里只有物品 systemId：

- ``imppbceanki``（lhmjakkphdn）拟饵类型：1/20 旋转亮片、2 勺子、
  4 鱼形硬饵（wobbler）、5 表水路亚、7 抽停（jerkbait）。
- ``miodejimbap``（bcgkdhnfdbn）鱼饵类别：2 幼虫、7 昆虫、8/9 颗粒、
  10 人造玉米。
- ``adfoflagmpf`` / ``dggdjkodemm`` 拟饵长度下界（毫米）与上界（厘米）。

映射来自仓库里的 ``lures.csv`` / ``baits.csv``（由客户端物品定义表导出）。
这两个文件是人工维护的导出物，服务端运行时只读它们，不碰物品定义表。

判定原则：**已知则严格，未知则放宽**。分类不到的物品返回空集合，
调用方不要因为空集合就拒绝这条鱼，否则某个未收录的鱼饵会让任务永远
无法完成。
"""
from __future__ import annotations

import csv
from functools import lru_cache
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LURES_CSV = ROOT / "lures.csv"
BAITS_CSV = ROOT / "baits.csv"
ITEM_DEFS_FULL = ROOT / "data" / "item_defs_full.json"

# 拟饵类型：条件里的 imppbceanki 是 lhmjakkphdn 枚举。1 与 20 都是
# “旋转亮片”的两种客户端分类（普通 spinner 与 spinnerbait），官服条件
# 也总是把两者写在一起（例如 [1,20]），所以这里视为同一类。
_LURE_PREFIX_TYPES = {
    "spinner": frozenset({1, 20}),
    "spinnerbaits": frozenset({1, 20}),
    "spoon": frozenset({2}),
    "crank": frozenset({4}),
    "crankbaits": frozenset({4}),
    "plug": frozenset({4}),
    "jerkbaits": frozenset({4, 7}),
    "topwater": frozenset({5}),
    "popper": frozenset({5}),
    "poppers": frozenset({5}),
}

# 英文名兜底关键词（system_prefix 缺失或不认识时才用）。
_LURE_NAME_TYPES = (
    ("spinner", frozenset({1, 20})),
    ("spoon", frozenset({2})),
    ("crank", frozenset({4})),
    ("wobbler", frozenset({4})),
    ("jerk", frozenset({4, 7})),
    ("topwater", frozenset({5})),
    ("popper", frozenset({5})),
)

# 鱼饵类别：条件里的 miodejimbap 是 bcgkdhnfdbn 枚举。
_BAIT_PREFIX_KINDS = {
    "bloodworm": frozenset({2}),
    "maggot": frozenset({2}),
    "fly": frozenset({7}),
    "maybug": frozenset({7}),
    "gadfly": frozenset({7}),
    "caddisfly": frozenset({7}),
    "cricket": frozenset({7}),
    "plt": frozenset({8, 9}),
    "boils": frozenset({8, 9}),
    "zbb": frozenset({8}),
    "zbs": frozenset({8}),
    "crn": frozenset({10}),
}

# 中文名兜底关键词：只在 system_prefix 认不出时使用。
_BAIT_NAME_KINDS = (
    ("红虫", frozenset({2})),
    ("蛆", frozenset({2})),
    ("幼虫", frozenset({2})),
    ("苍蝇", frozenset({7})),
    ("马蝇", frozenset({7})),
    ("甲虫", frozenset({7})),
    ("蟋蟀", frozenset({7})),
    ("蚱蜢", frozenset({7})),
    ("蜉蝣", frozenset({7})),
    ("颗粒", frozenset({8, 9})),
    ("玉米", frozenset({10})),
)


@lru_cache(maxsize=1)
def _rows(path: str) -> dict[str, dict]:
    """systemId -> CSV 行。文件缺失时返回空表，判定退化为“未知放宽”。"""
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            return {row["system_id"]: row for row in csv.DictReader(handle)}
    except (OSError, KeyError, csv.Error):
        return {}


def has_lure(system_id: str | None) -> bool:
    """systemId 是否是拟饵（类别 17，lures.csv 收录）。"""
    return bool(system_id) and system_id in _rows(str(LURES_CSV))


def has_bait(system_id: str | None) -> bool:
    """systemId 是否是鱼饵（类别 27，baits.csv 收录）。"""
    return bool(system_id) and system_id in _rows(str(BAITS_CSV))


def _float(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def lure_types(system_id: str | None) -> frozenset[int]:
    """拟饵的 lhmjakkphdn 类型集合；鱼饵或未收录拟饵返回空集合。"""
    if not system_id:
        return frozenset()
    row = _rows(str(LURES_CSV)).get(system_id)
    if row is None:
        return frozenset()
    prefix = (row.get("system_prefix") or "").strip().lower()
    types = _LURE_PREFIX_TYPES.get(prefix)
    if types:
        return types
    name = (row.get("name_en") or "").lower()
    for keyword, values in _LURE_NAME_TYPES:
        if keyword in name:
            return values
    return frozenset()


def lure_length_mm(system_id: str | None) -> float | None:
    """拟饵标称长度（毫米）；鱼饵或未知返回 None。"""
    if not system_id:
        return None
    row = _rows(str(LURES_CSV)).get(system_id)
    return None if row is None else _float(row.get("length_mm"))


@lru_cache(maxsize=1)
def _lure_sizes() -> dict[str, int]:
    """拟饵尺寸档（客户端 ``cbjenjdnflh``）：物品定义 +0x6C。

    IDA 依据：``fabmjpefgml_mfmhhmojcnf``（RVA 0x1153e70）读取物品定义
    ``+0x6C``（``data/item_defs_full.json`` 的 ``ext[1]`` 高 32 位）。
    枚举值与本地化键一一对应：

    1 = ``kLureSizeMicro`` 小型的、2 = ``kLureSizeNormal`` 中型、
    3 = ``kLureSizeBig`` 大拟饵、4 = ``kLureSizeHuge`` 巨大的、
    5 = ``kLureSizeGigantic`` 巨大拟饵、6 = ``kLureSizeSuperGigantic``
    超级巨大拟饵；0 表示未设置（手工拟饵等）。

    该文件是客户端定义表的静态导出物；缺失时返回空表，调用方按未知放宽。
    """
    try:
        raw = json.loads(ITEM_DEFS_FULL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    sizes: dict[str, int] = {}
    for item in raw.get("items") or ():
        system_id = (item or {}).get("s50")
        ext = (item or {}).get("ext") or ()
        if not system_id or len(ext) < 2:
            continue
        try:
            value = int(ext[1], 16) >> 32
        except (TypeError, ValueError):
            continue
        if 0 < value <= 6:
            sizes[str(system_id)] = value
    return sizes


def lure_size(system_id: str | None) -> int | None:
    """拟饵尺寸档（1 小型 … 6 超级巨大）；鱼饵、未知或 0 返回 None。"""
    if not system_id:
        return None
    return _lure_sizes().get(system_id)


def bait_length_mm(system_id: str | None) -> float | None:
    """鱼饵标称长度/颗粒直径（毫米）；拟饵或未知返回 None。

    颗粒条件是 ``dggdjkodemm=10``（不超过 10 毫米）这种毫米值，
    与拟饵条件的厘米值不同，调用方要分开解释。
    """
    if not system_id:
        return None
    row = _rows(str(BAITS_CSV)).get(system_id)
    return None if row is None else _float(row.get("length_mm"))


def bait_flavor(system_id: str | None) -> str | None:
    """颗粒饵的“味道”键：同味道的 8/14/18/24 毫米算一种。

    7002「10 种不同味道的颗粒」按味道去重，不能按 systemId 去重，
    否则同一味道换 4 个尺寸就凑满 4 种。优先用客户端家族 id
    （``hvz_pel_amino`` 等），缺失时去掉末尾尺寸数字回退。
    """
    if not system_id:
        return None
    row = _rows(str(BAITS_CSV)).get(system_id)
    if row is None:
        return None
    family = (row.get("family_id") or "").strip()
    if family:
        return family
    return system_id.rstrip("0123456789").rstrip("_")


def bait_kinds(system_id: str | None) -> frozenset[int]:
    """鱼饵的 bcgkdhnfdbn 类别集合；拟饵或未收录鱼饵返回空集合。"""
    if not system_id:
        return frozenset()
    row = _rows(str(BAITS_CSV)).get(system_id)
    if row is None:
        return frozenset()
    prefix = (row.get("system_prefix") or "").strip().lower()
    kinds = _BAIT_PREFIX_KINDS.get(prefix)
    if kinds:
        return kinds
    name = row.get("name_zh") or ""
    for keyword, values in _BAIT_NAME_KINDS:
        if keyword in name:
            return values
    return frozenset()


@lru_cache(maxsize=1)
def all_lures() -> tuple[str, ...]:
    """全部拟饵 systemId（按 CSV 行序），测试与反查用。"""
    return tuple(_rows(str(LURES_CSV)))


@lru_cache(maxsize=1)
def all_baits() -> tuple[str, ...]:
    """全部鱼饵 systemId（按 CSV 行序），测试与反查用。"""
    return tuple(_rows(str(BAITS_CSV)))


def lures_of_types(types) -> list[str]:
    """属于给定拟饵类型集合的 systemId 列表。"""
    wanted = set(types or ())
    return [sid for sid in all_lures() if wanted & lure_types(sid)]


def baits_of_kinds(kinds) -> list[str]:
    """属于给定鱼饵类别集合的 systemId 列表。"""
    wanted = set(kinds or ())
    return [sid for sid in all_baits() if wanted & bait_kinds(sid)]
