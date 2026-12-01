"""客户端泄力与力度条的**同源**服务端模型（2026-11-14 反汇编确证）。

客户端把泄力算在 `lkgakdhinig`（卷线器物理组件）里，公式来自
`lkgakdhinig.mclbpbanebo`（RVA 0x955e40）与 `Reel.kabahnodibh`
（RVA 0xa7b670）：

```
档位 d = cneblbfjidi（17/14 的线上值 0~29；UI 显示 d+1）
摩擦片 F = 卷线器子件 mlfjkaoicdn（wire type 147）的 ppibbfgiffa（kg）

d >= 29  → bmpepnpmjho(+0xc0) = +∞          // 锁轮：不打滑，直到断件
d <  29  → bmpepnpmjho = 1 + (max(1, F × 9.81) − 1) × ((d+1)/29)^1.5

泄力 N = ((1 − clamp(旋钮 +0xbc, 0, 1)) × 0.05 + 0.95) × bmpepnpmjho
```

力度条顶部（满红阈值，`RodReelRigFishingSet.bdoegemdipn` @0xb3e300）：

```
顶部 N = min(73575, F × 9.81 × 1.125)
```

⇒ 28 档张力正好等于摩擦片值，顶部是它的 1.125 倍，所以 29 档
（UI 29）恒为 88.9% 满红，**这是原版设计**；只有 30 档（线上 29）锁轮
不再打滑，张力才可能冲到 100%。

服务端不参与实时力学，这里算出来只用于：17/9 诊断日志、磨损账与
后台查询。`nlmnpekipjc` / `dakogfmkclb` 不进入这两个公式。
"""
from __future__ import annotations

import math

from rf4server import dtomodel, items

GRAVITY = 9.81
# 力度条顶部 = min(基类需求负载, 摩擦片 × 9.81 × 1.125)。
BASE_LOAD_NEWTONS = 73575.0            # 基类 RodRigFishingSet 搏鱼态常量 500×9.81×15
TIP_MULTIPLIER = 1.125
# 17/14 的线上档位：0~28 是制动力刻度，29 = 锁轮（UI 30）。
LOCKED_SETTING = 29
MAX_SETTING = 29
# 旋钮对泄力的影响只有 0.95~1.0（Reel+0xbc），不影响档位曲线。
# 实测 29 档张力/顶部 = 88.9%，对应因子 1.0，所以默认取 knob=0（满）。
MIN_KNOB_FACTOR = 0.95
# 摩擦片子件的 wire type（149 卷线器里 mlfjkaoicdn 的嵌套对象类型）。
FRICBRAKE_WIRE_TYPE = 147


def clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def setting_curve(setting: int) -> float:
    """档位曲线 ((d+1)/29)^1.5，d 合法范围 0~28。"""
    d = int(setting)
    if d < 0:
        d = 0
    if d >= LOCKED_SETTING:
        d = LOCKED_SETTING - 1
    return clamp01((d + 1.0) / 29.0) ** 1.5


def drag_newtons(friction_kg: float, setting: int, *, knob: float = 0.0) -> float:
    """当前档位的泄力（牛顿）。setting>=29（锁轮）返回 +inf。"""
    if setting >= LOCKED_SETTING:
        return math.inf
    friction = float(friction_kg or 0.0)
    if friction <= 0.0:
        # 摩擦片缺失时客户端返回 max(1, 0)=1N（几乎全松），不是 0。
        base = 1.0
    else:
        base = max(1.0, friction * GRAVITY)
    knob_factor = (1.0 - clamp01(float(knob))) * 0.05 + MIN_KNOB_FACTOR
    return knob_factor * (1.0 + (base - 1.0) * setting_curve(setting))


def drag_kg(friction_kg: float, setting: int, *, knob: float = 0.0) -> float:
    """泄力换算成 kgf（+inf 原样透传），对应 17/9 的 cdjnfjinpom。"""
    return drag_newtons(friction_kg, setting, knob=knob) / GRAVITY


def tip_newtons(friction_kg: float) -> float:
    """力度条满红阈值（牛顿）。"""
    friction = float(friction_kg or 0.0)
    if friction <= 0.0:
        return 0.0
    return min(BASE_LOAD_NEWTONS, friction * GRAVITY * TIP_MULTIPLIER)


def tip_kg(friction_kg: float) -> float:
    return tip_newtons(friction_kg) / GRAVITY


def table(friction_kg: float) -> list[dict]:
    """整条档位表的调试快照（0~29）。"""
    rows = []
    for setting in range(0, MAX_SETTING + 1):
        newtons = drag_newtons(friction_kg, setting)
        rows.append({
            "setting": setting,
            "ui": setting + 1,
            "curve": setting_curve(setting),
            "drag_kg": (None if math.isinf(newtons) else newtons / GRAVITY),
            "locked": setting >= LOCKED_SETTING,
        })
    return rows


def friction_kg_from_element(element: bytes | None) -> float | None:
    """从卷线器物品元素里读摩擦片当前制动力（kg）。

    `element` 是 `01 <u32 wire type> <body>` 形式的物品元素。读不到
    嵌套摩擦片（空壳/历史存档）时返回 None，调用方按“缺数据”处理，
    不要把 0 当成“摩擦片已磨穿”以外的含义。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return None
    try:
        tid = int.from_bytes(element[1:5], "little")
        lay = items.layouts()
        if lay.get(tid) is None:
            return None
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    brake = fields.get("mlfjkaoicdn")
    if not isinstance(brake, dict) or brake.get("type") != FRICBRAKE_WIRE_TYPE:
        return None
    sub = brake.get("fields")
    if not isinstance(sub, dict):
        return None
    value = sub.get(items.FRICBRAKE_FIELD)
    if not isinstance(value, (int, float)):
        return None
    return float(value)


def describe(friction_kg: float, setting: int) -> str:
    """一行诊断文本（日志/调试端点共用）。"""
    if friction_kg is None or friction_kg <= 0:
        return "摩擦片缺失"
    if setting >= LOCKED_SETTING:
        return ("摩擦片 %.2fkg 档位 %d(UI %d)=锁轮：泄力 +∞、不打滑，"
                "顶部 %.2fkg" % (friction_kg, setting, setting + 1,
                                tip_kg(friction_kg)))
    return ("摩擦片 %.2fkg 档位 %d(UI %d)：泄力 %.2fkg、顶部 %.2fkg（%.1f%%）"
            % (friction_kg, setting, setting + 1, drag_kg(friction_kg, setting),
               tip_kg(friction_kg),
               100.0 * drag_kg(friction_kg, setting) / tip_kg(friction_kg)))
