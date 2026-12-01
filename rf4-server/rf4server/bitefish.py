"""调试开关：把每一次咬钩改成指定鱼（默认 50 kg 绿鲤）。

只改客户端已经认可的 DTO 字段，不猜包：

* 14/14（咬钩推送）的 payload 是 Phoenix typed args：
  ``03 03 "524" + count/flag + (0x0c + 钓组 guid) +
  (0x01 + u32 27 + gkfghccolil 对象) + RPC tail``。
  gkfghccolil 的写函数是 ``fgogccpglhb``（RVA 0xd1e580），字段顺序见
  ``data/dto_layouts.json``；本模块只改四个字段：
  鱼种 ``nhjofmmmngl``(+0x38, str8)、体型档 ``hpjeeckiokf``(+0x44,
  dohoaehalpj 枚举)、长度 ``hkgndoipdlc``(+0x4c, 米)、
  重量 ``daknlhmlpbj``(+0x28, 克)。模型由 ``FishFamilyAsset`` 按
  体型档 + 长度生成（``bdhlpljjnih`` 直接转调
  ``edjfiagkkmg(fishSize, length)``），重量由 ``gkfghccolil`` 的
  ``jmdbgjpglfb`` 属性读取（``+0x28 × 0.001`` 得 kg）。
* 14/4（收线响应）里的鱼获是 type 25 ``lmeocpochih``，写函数
  ``ecknbkpeeji``（RVA 0xedb4b0）；开头五个字段依次是
  ``gmafbfjkjpb``(+0xc0 鱼种)、``daknlhmlpbj``(+0x7c 克)、
  ``hkgndoipdlc``(+0xa4 米)、``hcgnofefffh``(+0xd0 体型档)、
  ``bnldkolamai``(+0x9c 枚举)。就地替换这几个字段即可，其余字节
  （物品 guid、文件时间、配件数组）原样保留。
* 14/4 里还有 type 813 ``fgfijpnidad``（上鱼标尺）：开头七个 int32 是
  达标/星鱼/蓝冠阈值，以及绝对/水域/周/个人纪录，单位克。前三项来自
  鱼种体重表，后四项由结算事务填入本服真实纪录；不使用模板纪录。

配置文件 ``data/bite_fish.json`` 不存在、或 ``enabled`` 不为 true 时
完全走原逻辑。配置示例::

    {"enabled": true, "species": "midori_g", "weight_g": 50000,
     "length_m": 1.4, "fish_size": 3, "replace_species": "c.carp",
     "sync_progress": true}
"""

from __future__ import annotations

import json
import logging
import math
import os
import struct

from rf4server import biteforce, dtomodel, fish_time, items
from rf4state import catchtime

log = logging.getLogger("realtime")

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
CONFIG_PATH = os.path.join(DATA_DIR, "bite_fish.json")
THRESHOLDS_PATH = os.path.join(DATA_DIR, "fish_thresholds.json")
# 鱼市价目表（含「达标体重」valuable_kg，fish_thresholds.json 没有这列）
PRICES_PATH = os.path.join(DATA_DIR, "fish_prices.json")

# gkfghccolil（14/14 咬钩鱼）与 lmeocpochih（14/4 鱼获物品）的固定类型 id。
BITE_TYPE = 27
CATCH_TYPE = 25
PROGRESS_TYPE = 813

# 官服 14/4 模板（data/templates/full.json）里那条鱼的 guid。type 25 的
# `cahhdnicmbn` 在元素里位于所有可变长字段之后（模板里在 marker 之后
# 78 字节处），所以不能从 marker 反推；直接按模板真值搜索替换，模板换
# 了抓包的话 tools/test_keepnet.py 会报错。
TEMPLATE_CATCH_GUID = bytes.fromhex("05f00000000000000000000000000000")

# 鱼的行为参数（客户端 `ackcocopopk..ctor(gkfghccolil)` 直接把 meta 的
# 这些字段原样抄进游动/挣扎参数，`nmhcohgdjon` 的属性 getter 再原样返回）。
#
# 官服 10 条不同鱼的 14/14 样本（`fish_14_14_samples.json`）
# 实测规律：
#   ehankclajep（游动幅度）≈ 体长 × 6.3：鲫鱼 0.20m→1.25、拟鲤 0.263m→1.96、
#       狗鱼 0.681m→4.30（唯一随体长线性增长的字段）
#   hlmajchojod（摆动频率）0.45~1.06，与体长几乎无关（拟鲤 0.64、狗鱼 1.06）
#   hdbmdboaecp（冲刺强度）4 = 鲤鱼/鲫鱼、6 = 欧鳊、8 = 狗鱼、15 = 大拟鲤、
#       40 = 鲈鱼（官服最猛）
#   mgcgpgcjmil（冲刺触发）0.001~0.002 = 静鱼，1.0 = 鲈鱼/小狗鱼/欧鳊
#   lcejaaenejf（体力/持久）0.45 = 狗鱼 ~ 1.50 = 鲈鱼
#   oeflihacoij（活跃度）0.40~0.80，客户端 getter 把 [0,1] 之外的值 clamp 掉
#   obephhmklbi 0.15~0.50，gjebjkpbigo（转向）0.80~1.39
#
# 2026-10-30 用户要求「暴力挣扎、有冲刺、快到岸边第二轮冲刺、鱼越大越快
# 体力越慢」：以官服最猛的鲈鱼为基线，游动幅度按体长线性放大（大鱼游得
# 快），频率保持官服上限附近（以前按体长放大到 3.4，比官服最大值高 3 倍，
# 游动会抽搐），冲刺/体力取官服上限。
BEHAVIOUR_SWIM_PER_M = 6.3      # 游动幅度 = 体长 × 该系数
BEHAVIOUR_SWIM_MAX = 20.0       # 幅度上限（防止超大鱼把鱼拉飞出水面）
BEHAVIOUR_FREQ = 1.04           # 摆动频率（官服上限 1.06）
BEHAVIOUR_ACTIVE = {
    "oeflihacoij": 0.90,        # 活跃度（客户端 clamp 到 0~1）
    "hdbmdboaecp": 40.0,        # 冲刺强度（官服最高 = 鲈鱼 40）
    "mgcgpgcjmil": 1.0,         # 冲刺触发率（官服活跃鱼 1.0，静鱼 0.001）
    "lcejaaenejf": 1.5,         # 体力/持久（官服最高 = 鲈鱼 1.5）
    "obephhmklbi": 0.50,        # 官服最高 0.50
    "gjebjkpbigo": 1.40,        # 转向（官服最高 1.39）
}
# 体力随体重增加：lcejaaenejf 以鲈鱼 1.5 为底，鱼越大越耐跑（对数缩放，
# 50kg 的大鱼约 2.0）。超过官服最大值是刻意的——用户要“鱼越大体力消耗
# 越慢”。`behaviour` 里的显式值仍然优先。
BEHAVIOUR_STAMINA_BASE = 1.5
BEHAVIOUR_STAMINA_REF_G = 500.0
BEHAVIOUR_STAMINA_GAIN = 0.25

# 14/14 +0x2c `lmjpapepndf` 是咬钩成功概率的输入：原生 getter
# 0xe25550 -> 0xc52e10 -> 0xa05c00，再乘客户端当前受力条件。
# Use 0.97 for bottom rigs, close to several official 2026-11-01 samples.
# The client still applies its phase and force checks.
RIG_FACTOR_FLOAT = 1.0
RIG_FACTOR_BOTTOM = 0.97
RIG_FACTOR_LURE = 1.0


def rig_factor_for(rig_type: int | None) -> float | None:
    """按钓组类型取 `lmjpapepndf`；识别不出来返回 None（沿用配置值）。"""
    if not rig_type:
        return None
    try:
        name = (items.rig_name(int(rig_type)) or "").lower()
    except Exception:  # noqa: BLE001
        return None
    if not name:
        return None
    if "bottom" in name:
        return RIG_FACTOR_BOTTOM
    if "float" in name:
        return RIG_FACTOR_FLOAT
    # 路亚系：rig_Lure / rig_MarinePilker / rig_SimpleJig / rig_Texas …
    if any(k in name for k in ("lure", "pilker", "jig", "texas",
                               "carolina", "drop")):
        return RIG_FACTOR_LURE
    return None


def load_config(place: str | None = None) -> dict | None:
    """读取开关；无效/未启用返回 None（调用方保持原逻辑）。

    `place` 命中 `places.<地图名>` 时，用该地图的配置覆盖全局配置（只写
    想改的字段即可）。地图名来自 `rf4state.places` 的记录；没配的地图
    沿用全局那条。
    """
    try:
        raw = json.load(open(CONFIG_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not raw.get("enabled"):
        return None
    # 按地图覆盖：`places` 里的某一格只写要改的字段，其余沿用全局配置。
    # 用途：在一张图里放一条专属测试鱼（比如 level_001_lake 放鲈鱼去测
    # 浮漂/路亚钓组），其它图仍然用全局那条。
    if place:
        patch = (raw.get("places") or {}).get(place)
        if isinstance(patch, dict):
            merged = {**raw, **patch}
            if (isinstance(raw.get("behaviour"), dict)
                    and isinstance(patch.get("behaviour"), dict)):
                merged["behaviour"] = {**raw["behaviour"],
                                       **patch["behaviour"]}
            raw = merged
    species = raw.get("species")
    if not isinstance(species, str) or not species:
        log.warning("bite_fish.json 缺少 species，忽略")
        return None
    try:
        cfg = {
            "species": species,
            "weight_g": int(raw.get("weight_g", 50000)),
            "length_m": float(raw.get("length_m", 1.4)),
            "fish_size": int(raw.get("fish_size", 3)),
            # 物理重量（克）：写进 14/14 的 daknlhmlpbj，客户端直接拿它当
            # Rigidbody 的质量。官服实测 0.7kg 的鱼在 force≈0.1N 下加速度
            # 0.14 m/s²、能正常挣扎；80kg 只有 0.0015 m/s²，肉眼完全不动。
            # 想让「大鱼」也有搏鱼感，就把物理重量压到 1~3kg，
            # 显示重量（14/4 鱼获）仍然用 weight_g。
            "physical_weight_g": int(raw.get("physical_weight_g")
                                     or raw.get("weight_g", 50000)),
            # 14/4 鱼获里显示的稀有度档。留空就用 fish_size。
            # 为什么分开：14/14 的 hpjeeckiokf 同时决定「用哪个模型」
            # （FishFamilyAsset.edjfiagkkmg：1→small、2→medium、3/4→large）
            # 和稀有度；实测 large 模型（3/4 档）的鱼在搏鱼时一动不动，
            # small（1 档）会正常挣扎。所以建鱼固定用 1，结算显示用 4。
            "catch_fish_size": int(raw.get("catch_fish_size")
                                   or raw.get("fish_size") or 3),
            # 14/4 鱼获里「鱼种的罕见性」那一行（`bnldkolamai`，枚举
            # `jmpghlofkoc`，3 档）。客户端
            # `danefpkhooj.mgfijkmilek` 的分支是：1 → 罕见鱼种、
            # 2 → 极其罕见鱼种、其它（0）→ 常见鱼种。
            # 留空（None）就沿用官服模板的字节（金鲫 = 0 常见鱼种）。
            "catch_rarity": (None if raw.get("catch_rarity") is None
                             else int(raw.get("catch_rarity"))),
            "replace_species": str(raw.get("replace_species") or "c.carp"),
            "sync_progress": bool(raw.get("sync_progress", True)),
            # 鱼离玩家的距离（米）。官服样本里这个值就是抛竿距离：拟鲤
            # 4.65m、狗鱼 61.3m，而且 14/14 鱼群数组每条的 +0x38/+0x20
            # 与它几乎相同。用模板原值（4.65m）时鱼就在岸边，收线一下
            # 就上岸，客户端不会进入搏鱼。
            # 服务端现在优先用 14/2 落点算出的真实抛竿距离（见
            # handlers.cast_distance），鱼直接生成在饵边，客户端立刻
            # 咬钩；这个值只是解析不到时的兜底。
            "distance_m": float(raw.get("distance_m", 35.0)),
            # 鱼比饵远多少米。0.4 = 鱼生成在饵后方 0.4m（几乎贴着饵，
            # 客户端一两秒内就会咬钩，但不会因为和饵完全重合而卡住）。
            "bait_offset_m": float(raw.get("bait_offset_m", 0.4)),
            # 14/14 +0x2c 钓组/咬钩方式系数：手杆样本 1.0，底杆样本 0.6737。
            "rig_factor": float(raw.get("rig_factor", 0.6737)),
            # 按重量缩放 +0x9c（官服样本里约等于重量×2.0~2.7，越小鱼越
            # 没力气/越快靠岸）。保持 0 或 false 时沿用模板值。
            "strength_scale": bool(raw.get("strength_scale", True)),
            # 对照实验开关：true 时完全不改字段，原样回放官服抓包（只换
            # 14/14 的钓组 guid）。用来区分“时机/链路问题”和“鱼参数问题”。
            "raw_sample": bool(raw.get("raw_sample", False)),
            # 诊断开关：14/14 的 arg0 轮换“钓组 guid / 鱼 guid /
            # payload.cakmkehfkfk / Guid.Empty”，看哪一种能让客户端不再
            # 回报 14/12（= 真的进入咬钩）。
            "guid_probe": bool(raw.get("guid_probe", False)),
            # 调试：把下发给客户端的钩元素强度强制改成这个值（kg）。
            # 50 kg 的鱼按真实比例有 ~100 kg 力量，普通钩（69 kg）一挣扎
            # 就滑口；拔高钩强度比压低鱼力量好——后者会让鱼完全不动。
            "hook_strength_kg": float(raw.get("hook_strength_kg") or 0) or None,
            # 行为参数缩放：按“目标长度 / 模板长度（0.263m）”放大游动幅度与
            # 频率，并把活跃度/转向/冲刺换成官服活跃鱼的系数。0 = 完全沿用
            # 模板（小拟鲤的参数，鱼几乎不动）。
            "behaviour_scale": float(raw.get("behaviour_scale", 1.0) or 0.0),
            # 逐字段覆盖（字段名见 BEHAVIOUR_LENGTH_FIELDS / gkfghccolil）。
            "behaviour": dict(raw.get("behaviour") or {}),
        }
    except (TypeError, ValueError):
        log.warning("bite_fish.json 数值字段非法，忽略")
        return None
    if not 1 <= cfg["fish_size"] <= 4:
        cfg["fish_size"] = 3
    if cfg["distance_m"] <= 0:
        cfg["distance_m"] = 35.0
    # 体型配置：达标 / 星鱼 / 蓝冠 / 生成上限，单位克；record_g 不作为本服纪录下发。
    # **以鱼市价目表 `data/fish_prices.json`（由 鱼种体重表.xlsx 生成）为准**，
    # 它是用户维护的最终数据源；缺项才回退 fish_thresholds.json。
    cfg["valuable_g"] = 0
    cfg["trophy_g"] = cfg["super_g"] = cfg["record_g"] = 0
    try:
        prices = json.load(open(PRICES_PATH, encoding="utf-8")).get("places") or {}
        prow = (prices.get(place or "") or {}).get(species) or {}
        if not prow:
            for rows in prices.values():
                if species in rows:
                    prow = rows[species]
                    break
        for key, field in (("valuable_kg", "valuable_g"),
                           ("trophy_kg", "trophy_g"),
                           ("super_kg", "super_g"),
                           ("max_kg", "record_g")):
            value = prow.get(key)
            if value:
                cfg[field] = int(round(float(value) * 1000))
    except (OSError, ValueError, TypeError):
        pass
    if not (cfg["trophy_g"] and cfg["super_g"] and cfg["record_g"]):
        try:
            table = json.load(open(THRESHOLDS_PATH, encoding="utf-8"))
            row = (table.get("fish") or {}).get(species) or {}
            cfg["trophy_g"] = cfg["trophy_g"] or int(row.get("trophy_g") or 0)
            cfg["super_g"] = cfg["super_g"] or int(row.get("super_trophy_g") or 0)
            cfg["record_g"] = cfg["record_g"] or int(row.get("max_record_g") or 0)
        except (OSError, ValueError, TypeError):
            pass
    return cfg


def describe(cfg: dict | None, distance: float | None = None) -> str:
    """日志用的一句话摘要。`distance` 是本轮真实抛竿距离（有值时优先）。"""
    if not cfg:
        return "未启用"
    if cfg.get("raw_sample"):
        return "原样回放官服样本（只换钓组 guid）"
    shown = cfg["distance_m"]
    if distance is not None:
        shown = max(0.5, float(distance) + cfg.get("bait_offset_m", 0.0))
    return ("%s %.3fkg(物理%.3fkg) %.2fm 体型档=%d 距离=%.1fm 行为×%.2f"
            % (cfg["species"], cfg["weight_g"] / 1000.0,
               cfg["physical_weight_g"] / 1000.0, cfg["length_m"],
               cfg["fish_size"], shown,
               cfg.get("behaviour_scale", 1.0)))


def rewrite_bite(tpl: bytes | None, rig: bytes, cfg: dict,
                 fish_guid: bytes | None = None,
                 hook_guid: bytes | None = None,
                 fish_strength: float | None = None,
                 distance: float | None = None,
                 rig_factor: float | None = None) -> bytes | None:
    """把 14/14 模板里的咬钩鱼换成配置的鱼；结构不符时原样返回。

    `fish_guid` 是这条咬钩鱼的 guid（`gkfghccolil.cahhdnicmbn`，payload
    里 type 27 对象开头的 16 字节，也是客户端 14/12 回传的那个）。
    官服模板里是别人的固定 guid，重复推送同一个值会让客户端把第二条鱼
    当成“已处理过”，所以每次咬钩都换一个新的。

    `distance` 是本轮真实抛竿距离（14/2 落点）。官服样本里鱼的距离字段
    就等于抛竿距离——鱼和饵一起落在同一点，客户端几乎立刻咬钩。服务端
    以前写死 6m，鱼要在水里游一段才到饵，玩家提前提竿时客户端就报
    14/12 状态 1（空钩）。传 None 时退回 `cfg["distance_m"]`。
    """
    if not tpl or len(tpl) < 29:
        return tpl
    if tpl[:5] != b"\x03\x03524" or tpl[5] != 2:
        return tpl
    if len(rig) != 16:
        return tpl
    lay = items.layouts()
    pos = 7
    if tpl[pos] != 0x0C:            # arg0 = 0x0c + 钓组 guid
        return tpl
    pos += 17
    if tpl[pos] != 0x01:            # arg1 = 对象
        return tpl
    tid = struct.unpack_from("<I", tpl, pos + 1)[0]
    if tid != BITE_TYPE:
        return tpl
    try:
        body, end = dtomodel.decode_body(lay, tid, tpl, pos + 5)
    except dtomodel.DecodeError:
        log.exception("14/14 咬钩对象解码失败，保持模板")
        return tpl
    if fish_guid is not None and len(fish_guid) == 16:
        body["cahhdnicmbn"] = fish_guid
    # `cakmkehfkfk` 是**钩的 guid**：官服 14/14 样本里这个值 (`示例 ID`)
    # 正好等于同一抓包里 14/2 响应钩元素的 guid。客户端靠它在钓组里找
    # 鱼咬住的那个钩；沿用官服别人的钩 guid 时找不到，鱼的位置/咬钩状态
    # 算不出来，鱼一出现就被判定“已上岸”（客户端回 14/12 状态 5）。
    if hook_guid is not None and len(hook_guid) == 16:
        body["cakmkehfkfk"] = hook_guid
    if cfg.get("raw_sample"):
        # 对照模式：除上面几个 guid 外一律保持官服样本原值。
        try:
            obj = dtomodel.encode_body(lay, tid, body)
        except (ValueError, TypeError):
            log.exception("14/14 官服样本重编码失败，保持模板")
            return tpl
        out = bytearray(tpl[:5])
        out += bytes((2, 0))
        out += b"" + bytes(rig)
        out += b"" + struct.pack("<I", tid) + obj
        out += tpl[end:]
        return bytes(out)
    template_distance = body.get("fanpgngohlp")
    body["nhjofmmmngl"] = cfg["species"]
    body["hpjeeckiokf"] = cfg["fish_size"]
    body["hkgndoipdlc"] = cfg["length_m"]
    # 这里下发的是**物理重量**（客户端拿它当刚体质量），不是显示重量。
    # 14/4 的鱼获仍然用 cfg["weight_g"]，两者可以不同。
    body["daknlhmlpbj"] = cfg["physical_weight_g"]
    # Native fanpgngohlp and stage cpglhiegahi/fanpgngohlp are force
    # parameters, not cast distances. Official packets vary them with mass.
    # Actual cast geometry stays in the cast/session state, never in this DTO.
    native_force, native_stages, _reference = biteforce.calibrated(
        cfg["species"], cfg["physical_weight_g"])
    body["fanpgngohlp"] = native_force
    # 保留现有咬钩概率配置；它不控制钓法，也不保证钩住。
    body["lmjpapepndf"] = (float(rig_factor) if rig_factor is not None
                           else cfg["rig_factor"])
    if fish_strength is not None:
        # 按钩的承受强度压住鱼的拉力（单位克）：按重量直算 50 kg 会得到
        # ~100000，远超普通钩几公斤的强度，客户端物理每帧超限 → 一挣扎
        # 就滑口。压到钩强度 90% 以内，鱼会一直拉但不会脱钩。
        body["odbiihjlfop"] = float(fish_strength)
    elif cfg["strength_scale"]:
        # +0x9c odbiihjlfop 随鱼种/重量变化（官服 roach 286g→582、
        # carp 490g→1286、pike 3500g→9115），按拟鲤样本的比值放大。
        body["odbiihjlfop"] = 582.12 / 286.0 * cfg["weight_g"]
    # 行为参数：游动幅度按体长线性放大（大鱼游得快），摆动频率用官服上限
    # （以前按体长放大到 3.4 倍，比官服最大值还高 3 倍，客户端游动会抽搐），
    # 活跃度/冲刺/转向取官服最猛的鲈鱼基线，体力按体重对数增长（越大越耐跑）。
    scale = cfg.get("behaviour_scale") or 0.0
    if scale:
        swim = cfg["length_m"] * BEHAVIOUR_SWIM_PER_M * scale
        body["ehankclajep"] = max(0.5, min(BEHAVIOUR_SWIM_MAX, swim))
        body["hlmajchojod"] = BEHAVIOUR_FREQ
        for name, value in BEHAVIOUR_ACTIVE.items():
            body[name] = float(value)
        stamina = max(1.0, float(cfg["weight_g"]) / BEHAVIOUR_STAMINA_REF_G)
        body["lcejaaenejf"] = BEHAVIOUR_STAMINA_BASE * (
            1.0 + BEHAVIOUR_STAMINA_GAIN * math.log10(stamina))
    for name, value in (cfg.get("behaviour") or {}).items():
        if name == "lmjpapepndf":
            # 保持上面已选择的咬钩概率，避免行为配置重复覆盖。
            continue
        try:
            body[name] = float(value)
        except (TypeError, ValueError):
            log.warning("behaviour.%s 不是数字：%r", name, value)
    # Use the matching species' observed stage sequence and scale only its
    # two force bounds by actual mass; retain durations/probabilities/counts.
    # Apply after overrides so top-level and phase force cannot diverge.
    body["fanpgngohlp"] = native_force
    body["hcehpnihaia"] = native_stages
    try:
        obj = dtomodel.encode_body(lay, tid, body)
    except (ValueError, TypeError):
        log.exception("14/14 咬钩对象编码失败，保持模板")
        return tpl
    out = bytearray(tpl[:5])
    out += bytes((2, 0))
    out += b"\x0c" + bytes(rig)
    out += b"\x01" + struct.pack("<I", tid) + obj
    out += tpl[end:]               # 保留外层 RPC 封装尾字节
    return bytes(out)


def _rewrite_catch_object(payload: bytes, cfg: dict,
                          new_guid: bytes | None = None, *,
                          caught_at: float | None = None) -> bytes:
    """替换 14/4 里那条鱼获（type 25）的鱼种/重量/长度/体型档/guid。

    ``new_guid`` 是这次上鱼真正下发给客户端的鱼 guid：玩家点「入护」时
    客户端 14/5 会原样带回它，服务端靠它在 ``catch_pending`` 里查这条鱼
    的鱼种/重量。官方模板里的 guid 是官服玩家那一条，所有鱼共用会让
    14/5 分不清是哪条鱼。
    """
    marker = b"\x01\x19\x00\x00\x00"
    want = cfg["replace_species"].encode("utf-8")
    new_species = cfg["species"].encode("utf-8")
    pos = payload.find(marker)
    while pos >= 0:
        p = pos + 5
        if p >= len(payload):
            break
        n = payload[p]
        if 0 < n < 0xFF and payload[p + 1:p + 1 + n] == want:
            q = p + 1 + n
            # species 之后：i32 重量、f32 长度、u8 体型档、u8 枚举。
            if q + 11 > len(payload):
                return payload
            weight = struct.unpack_from("<i", payload, q)[0]
            length = struct.unpack_from("<f", payload, q + 4)[0]
            if weight > 0 and 0.0 < length < 10.0:
                # type 25 的 cahhdnicmbn 在所有可变长字段之后，按模板真值定位。
                old_guid = b""
                if new_guid is not None and len(new_guid) == 16:
                    gi = payload.find(TEMPLATE_CATCH_GUID)
                    if gi >= 0:
                        old_guid = TEMPLATE_CATCH_GUID
                        # 「达标/珍贵」标志（客户端 +0x98）在鱼饵 str8 的
                        # 长度字节前 1 字节（官服 14/4 真值：c.carp 490g=1）。
                        # 不改就沿用模板的 1，没达标的鱼在上鱼界面也会显示
                        # 「珍贵的」；鱼护那边则是反方向（母版是 0）。
                        size = cfg.get("catch_fish_size")
                        if size is not None:
                            valuable = 1 if int(size or 0) >= 2 else 0
                            bmark = b"\x07worm_01"
                            bp = payload.find(bmark)
                            if bp >= 1:
                                payload = (payload[:bp - 1]
                                           + bytes((valuable,))
                                           + payload[bp:])
                        payload = (payload[:gi] + bytes(new_guid)
                                   + payload[gi + 16:])
                head = marker + bytes((len(new_species),)) + new_species
                head += struct.pack("<i", cfg["weight_g"])
                head += struct.pack("<f", cfg["length_m"])
                # 体型档（稀有鱼等级）用配置值；bnldkolamai（鱼种的
                # 罕见性）默认沿用模板字节，配置了 catch_rarity 就覆盖。
                rarity = payload[q + 9]
                if cfg.get("catch_rarity") is not None:
                    rarity = int(cfg["catch_rarity"]) & 0xFF
                head += bytes((cfg["catch_fish_size"], rarity))
                log.info(
                    "14/4 鱼获替换 %s %.3fkg -> %s %.3fkg guid=%s->%s",
                    want.decode("utf-8", "replace"), weight / 1000.0,
                    cfg["species"], cfg["weight_g"] / 1000.0,
                    old_guid.hex() or "?",
                    bytes(new_guid).hex() if new_guid else "?",
                )
                result = payload[:pos] + head + payload[q + 10:]
                if caught_at is not None:
                    result = fish_time.rewrite(
                        result, pos, new_guid or TEMPLATE_CATCH_GUID,
                        filetime=catchtime.filetime(caught_at),
                        ticks=catchtime.modified_ticks())
                return result
        pos = payload.find(marker, pos + 1)
    return payload


def ruler_thresholds(cfg: dict, place: str | None = None) -> dict[str, int]:
    """Species size thresholds in grams; these are not historical records.

    Read the maintained fish weight table even when the old debug toggle is
    disabled. Missing species use explicit configuration, never captured fish
    thresholds or a theoretical maximum disguised as an absolute record.
    """
    from rf4server import market

    species = cfg.get("species") or ""
    row = (market.lookup(place, species)
           or market.lookup(place, species.replace(".", "_"))
           or market.lookup(place, species.replace("_", ".")))
    result = {}
    for key, table_key in (("valuable_g", "valuable_kg"),
                           ("trophy_g", "trophy_kg"), ("super_g", "super_kg")):
        value = round(float(row.get(table_key) or 0) * 1000) if row else int(cfg.get(key) or 0)
        if not 0 <= value < 2**31:
            raise ValueError("invalid fish ruler threshold")
        result[key] = value
    return result


def _rewrite_progress(payload: bytes, cfg: dict) -> bytes:
    """Remove captured public/personal records; the handler supplies real ones."""
    from rf4server import catchprogress

    return catchprogress.rewrite_ruler(payload, {
        **ruler_thresholds(cfg), "absolute_g": 0, "pond_g": 0,
        "weekly_g": 0, "personal_g": 0})


def rewrite_catch(payload: bytes | None, cfg: dict,
                  new_guid: bytes | None = None, *,
                  caught_at: float | None = None) -> bytes | None:
    """改写 14/4 收线响应里的鱼获与标尺；没有匹配项时原样返回。

    ``new_guid`` 是本次上鱼的鱼 guid（服务端生成并登记到 catch_pending）。
    ``caught_at`` 与存档共用同一个 UTC Unix 捕获时刻；None 保留母版时间。
    """
    if not payload:
        return payload
    out = _rewrite_catch_object(payload, cfg, new_guid, caught_at=caught_at)
    # 明星居民：蓝冠鱼的「可命名」标志、名字与捕获历史（type 25 对象整体
    # 解码/重编码，见 rf4server/namedfish.py）。失败只影响这几个可选字段，
    # 绝不能挡住上鱼结算。
    try:
        from rf4server import namedfish
        out = namedfish.rewrite_catch_object(out, cfg)
    except Exception:  # noqa: BLE001
        log.exception("14/4 明星居民字段写入失败")
    return _rewrite_progress(out, cfg)


def replace_qualification(payload: bytes | None, progress: dict | None) -> bytes | None:
    """把 801 的资格进度字段换成当前账号的 DTO5003。

    ``deocnichdpi.gjadbgfnnef`` 是客户端上鱼结算界面的资格进度对象
    （``gnpoalgmakh.eiajfagcpfm.cpmeihcedob``）；官服模板里这一段是空的，
    所以不填就永远看不到“任务完成/进度 +1”的提示。``progress`` 是
    ``qualifications.progress_object()`` 的返回值。
    """
    if not payload or progress is None or len(payload) < 5 or payload[0] != 0x01:
        return payload
    if struct.unpack_from("<I", payload, 1)[0] != 801:
        return payload
    lay = items.layouts()
    try:
        body, end = dtomodel.decode_body(lay, 801, payload, 5)
    except dtomodel.DecodeError:
        log.exception("14/4 资格进度注入：801 解码失败，保持模板")
        return payload
    body["gjadbgfnnef"] = progress
    try:
        encoded = dtomodel.encode_body(lay, 801, body)
    except (ValueError, TypeError):
        log.exception("14/4 资格进度注入：801 编码失败，保持模板")
        return payload
    return payload[:5] + encoded + payload[end:]
