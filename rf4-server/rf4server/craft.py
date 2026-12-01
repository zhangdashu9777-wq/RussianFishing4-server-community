"""制作/烹调（9/1 → 803）协议与配方表。

客户端侧逆向（Ghidra 反编译 + 运行中内存验证，4.0.25034）：

* `ojdbfepnbea.faadmcgjcgl(recipeId, recipe, callback)` 是制作入口。
  它把配方槽（工具/材料）装进 `omnkladbina`（网络类型 8），然后由
  `bbpmdcodcee.mabcaiknchp` 发 **9/1**；成功/失败回调类型都是
  `emifcdomieb`（网络类型 803，与 9/3 挖饵是同一个 DTO）。
* 收到 803 后 `UIController.bfeplgecaoj` 只看 `bekkhgffmke`（成功标记）：
  为 true 就构造 `blehdkolhfl` 结算面板（读 `nbkhfhenbag` 显示本次获得），
  为 false 就弹本地化错误文本。**不回包客户端会一直等**（“制作卡住”）。
* 配方表 `llkfgeljfkp` 不在服务端下发范围，由 `tools/dump_craft_defs.py`
  从客户端内存导出到 `data/craft_defs.json`。

请求结构（与 packets.log 里 9/1 的真实字节一致）：

    01 00                        count=1, flag=0
    01 08 00 00 00               object, type 8（omnkladbina）
    u8  len + recipeId           配方 id（cemjmlpafmc）
    03 02 "11" u16 n             工具数组（oifjpmejkob: koelkolmmee[]）
        01 09 00 00 00           object, type 9
        u8 len + slotId          槽位 id（cemjmlpafmc）
        guid16                   背包物品 guid（mphhpeldcil）
        u8 len + itemId          物品 systemId（pgnpjnfajkf）
    03 02 "11" u16 n             材料数组（odmioelpcpi）
        ...
    00                           bool（cclnmbcfmnc）
    ff ff                        str16 null（phoglfnffah）
    i32                          数量/自定义标志（ekjiebkgboh，实测 0）
    00                           tail

服务端规则（用户指定）：

* 每次制作 +5% 烹调进度（大类 6），上限 1000%。
* 基础产出 10 份；进度超过 100% 后每多 1% 额外 +10 份。
* 配置诱饵（大类 7）的基础产出 1 份，进度超过 100% 后每多 1% 追加 1 份，
  每次制作 +5% 进度（上限 10000%）：401 混合诱饵、403 PVA棒的制备。
* 材料按槽位数量扣除（速溶咖啡等“子配件”只要在槽位允许列表里就能用），
  工具只校验存在、不消耗。
"""

from __future__ import annotations

import json
import os
import struct

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

# 技能大类：4 = 捕获鱼饵（制作鱼饵/面团/饵料走这个大类）。
BAIT_CATEGORY = 4
# 技能大类：6 = 烹调术（ability_204 咖啡等 29 个子技能），与 5/1 模板一致。
COOK_CATEGORY = 6
# 技能大类：7 = 配置诱饵（401 混合诱饵 / 403 PVA棒的制备 / 404~416 成分）。
FEED_CATEGORY = 7
# 技能大类：8 = 制作拟饵（ability_601..618，loc skill_8）。
LURE_CATEGORY = 8
# 每次制作增加的进度（百分点）。
GAIN_PER_COOK = 5.0
GAIN_PER_LURE = 5.0
# 烹调：基础 10 份，进度超过 100% 后每多 1% 追加 10 份（用户规则：
# 1 份速溶咖啡 → 10 份咖啡）。
BASE_OUTPUT = 10
BONUS_PER_PERCENT = 10
# 制作鱼饵：基础 10 份 × (1 + 子技能点数)，进度超过 100% 后每多 1% 追加 1 份
# （与挖饵的 bait_quantity 同一个公式）。
BAIT_BASE_OUTPUT = 10
# 制作拟饵：一次基础 1 个，进度超过 100% 后每多 1% 追加 1 个（用户规则）。
LURE_BASE_OUTPUT = 1
LURE_BONUS_PER_PERCENT = 1
# 配置诱饵成品（类别 46 的 feed_*）：制作一次 = 一组 60 份（官服规则）。
# 技能等级影响的是可用成分与质量，不改变每组的份数。
FEED_OUTPUT = 60
# PVA 水溶网（类别 61 的 pvas_*）：DTO（3103 mdagojpmfba）没有数量字段
# `ljnnpokapig`，客户端把每个 guid 当独立物品（+0x78 数量为 0），**无法
# 堆叠**；官服也是一次做几个就是几个独立网袋。官服一次最多 5 个，这里
# 先用 RF4_PVA_NET_OUTPUT=10 试，不行改回 5。
PVA_NET_OUTPUT = int(os.environ.get("RF4_PVA_NET_OUTPUT", "10"))

_RECIPES: dict[str, dict] | None = None


def _load() -> dict[str, dict]:
    global _RECIPES
    if _RECIPES is None:
        try:
            raw = json.load(open(os.path.join(DATA_DIR, "craft_defs.json"),
                                 encoding="utf-8"))
            _RECIPES = raw.get("recipes", {})
        except OSError:
            _RECIPES = {}
    return _RECIPES


def recipes() -> dict[str, dict]:
    return _load()


def recipe(recipe_id: str) -> dict | None:
    return _load().get(recipe_id)


def output_quantity(progress: float, skill: int | None = None,
                    points: int = 0) -> int:
    """一次制作的产出份数。

    * 捕获鱼饵（大类 4）：10 × (1 + 子技能点数) + max(0, ⌊进度⌋ - 100)，
      与挖饵一致（0 点 10 份、1 点 20 份）。
    * 烹调（大类 6）：10 + 10 × max(0, ⌊进度⌋ - 100)
    * 配置诱饵（大类 7）的成品混合饵料固定一组 60 份（见 FEED_OUTPUT），
      PVA 棒/串一次 1 个；这里只保留配置诱饵的默认分支给未知调用方。
    * 制作拟饵（大类 8）及其它：1 + 1 × max(0, ⌊进度⌋ - 100)
    """
    bonus = max(0, int(progress) - 100)
    if skill == COOK_CATEGORY:
        return BASE_OUTPUT + BONUS_PER_PERCENT * bonus
    if skill == BAIT_CATEGORY:
        return BAIT_BASE_OUTPUT * (1 + max(0, int(points))) + bonus
    return LURE_BASE_OUTPUT + LURE_BONUS_PER_PERCENT * bonus


def keepnet_cut_quantity(product: str | None, weight_g: float,
                         progress: float, skill: int | None = None,
                         points: int = 0) -> int | None:
    """从鱼护切鱼饵的产量：鱼体重 ÷ 单件标称质量（至少 1 件）。

    标称值来自 ``data/craft_yield_rules.json``（热加载，取自 baits.csv）：
    鱼块 7 克/块 → 500 克鱼出 71 块；小块鱼片 15 克/片 → 1 千克鱼出
    66 片；巨大鱼片 350 克/片 → 592 克鱼只出 1 片。
    ``skill_scaling`` 打开时再乘「捕获鱼饵」技能倍率（相对 100%、0 点
    = 10 份的基准），默认关闭，产量只由鱼体重决定。
    不是切鱼产物（活饵/青蛙等）返回 None，调用方继续用技能产量。
    """
    from rf4state import inventory

    spec = inventory.cut_bait_spec(product)
    if spec is None or spec[0] <= 0 or not spec[3]:
        return None
    qty = max(1, int(max(0.0, float(weight_g or 0.0)) // spec[0]))
    if inventory.craft_yield_rules().get("skill_scaling"):
        ref = output_quantity(100.0, BAIT_CATEGORY, 0) or 1
        qty = max(1, int(round(
            qty * (output_quantity(progress, skill, points) / ref))))
    if spec[2] > 0:
        qty = min(qty, spec[2])
    return qty


def _read_str8(args: bytes, pos: int) -> tuple[str | None, int]:
    if pos >= len(args):
        raise ValueError("truncated string length")
    n = args[pos]
    pos += 1
    if n == 0xFF:
        return None, pos
    if pos + n > len(args):
        raise ValueError("truncated string")
    return args[pos:pos + n].decode("utf-8"), pos + n


def _read_slot_array(args: bytes, pos: int) -> tuple[list[dict], int]:
    """解析 `03 02 "11" u16 n` 数组；每个元素是 type 9 的 koelkolmmee。"""
    if args[pos:pos + 4] != b'\x03\x0211':
        raise ValueError("invalid slot array header")
    pos += 4
    if pos + 2 > len(args):
        raise ValueError("truncated slot array count")
    count = struct.unpack_from("<H", args, pos)[0]
    pos += 2
    out: list[dict] = []
    slots: set[str] = set()
    for _ in range(count):
        if pos + 5 > len(args) or args[pos] != 0x01:
            raise ValueError("truncated slot object")
        pos += 1
        type_id = struct.unpack_from("<I", args, pos)[0]
        pos += 4
        if type_id != 9:
            raise ValueError("invalid slot object type")
        slot, pos = _read_str8(args, pos)
        if not slot or slot in slots or pos + 16 > len(args):
            raise ValueError("invalid or truncated slot")
        slots.add(slot)
        guid = args[pos:pos + 16]
        pos += 16
        item, pos = _read_str8(args, pos)
        if not item:
            raise ValueError("missing slot item")
        out.append({"slot": slot, "guid": guid, "item": item})
    return out, pos


def parse_request(args: bytes) -> dict | None:
    """解析 9/1 参数（args 已去掉 5 字节请求前缀）。"""
    try:
        return _parse_request(args)
    except (ValueError, struct.error):
        return None


def _parse_request(args: bytes) -> dict | None:
    if len(args) < 8 or args[:3] != b"\x01\x00\x01":
        return None
    type_id = struct.unpack_from("<I", args, 3)[0]
    if type_id != 8:
        return None
    pos = 7
    recipe_id, pos = _read_str8(args, pos)
    if not recipe_id:
        return None
    tools, pos = _read_slot_array(args, pos)
    materials, pos = _read_slot_array(args, pos)
    if pos >= len(args) or args[pos] not in (0, 1):
        return None
    extra = {
        "flag": bool(args[pos]),
        "custom_name": None,
        "count": 0,
    }
    pos += 1
    if args[pos:pos + 2] != b"\xff\xff":
        name, pos = _read_str8(args, pos)
        extra["custom_name"] = name
    else:
        pos += 2
    if pos + 4 > len(args):
        return None
    extra["count"] = struct.unpack_from("<i", args, pos)[0]
    pos += 4
    # The DTO ends at count. Its enclosing argument frame may add one or two
    # zero terminators; callers can also provide just the complete DTO body.
    if args[pos:] not in (b"", b"\x00", b"\x00\x00"):
        return None
    return {"recipe": recipe_id, "tools": tools, "materials": materials,
            **extra}


def slot_accepts(slot_def: dict, item_id: str | None) -> bool:
    """槽位是否接受该物品。

    允许列表为空表示“任意物品”（客户端用槽位类别过滤，例如
    `bait_fishForCut` 是“任意一条鱼”），服务端放行让客户端自己把关。
    """
    if not item_id:
        return False
    allowed = slot_def.get("items") or []
    if not allowed:
        return True
    return item_id in allowed


def required_quantity(slot_def: dict) -> int:
    """槽位需要的数量；0 表示“有这件工具就行”，按 1 处理。"""
    return max(1, int(slot_def.get("qty") or 1))


def feed_part_kind(slot_id: str | None) -> str | None:
    """把配置诱饵的配方槽位归类：base（基础料）/ adds（添加剂）/ aroma（增香剂）。

    槽位 id 来自客户端配方定义（craft_defs.json）：
      craft_feed_mix_* / craft_mat_*          -> 基础料
      craft_feed_add_* / craft_feed_generic_add_* -> 添加剂
      craft_feed_aroma_*                      -> 增香剂
      craft_feed_pva_material                 -> PVA 材料，不属于成分
      craft_mat_feed_dry                      -> PVA 棒的半成品槽（一袋干混合），
                                                 成分要继承那袋干混合本身
    """
    slot = slot_id or ""
    if not slot:
        return None
    if "pva_material" in slot:
        return None
    if slot == "craft_mat_feed_dry":
        return None
    if "aroma" in slot:
        return "aroma"
    if "add" in slot:
        return "adds"
    if "mix" in slot or slot.startswith("craft_mat_"):
        return "base"
    return None


def feed_parts(materials: list[dict], recipe: dict | None = None) -> dict:
    """按 9/1 请求的材料生成产物成分表（供 items._apply_feed_parts 使用）。

    产物 DTO（网络类型 120）里的基础料/添加剂/增香剂三个数组必须反映
    玩家这次实际放进去的东西；官服样例里是别人的配方，直接沿用会显示
    错误成分。同一件材料填多个槽时按槽各列一次，与客户端配饵界面一致。

    ``qty`` 是 PVA 棒配方里 ``craft_mat_feed_dry`` 消耗的干混合份数
    （短/中/长 = 1/2/5），外层质量和内嵌饵料数量按它计算。
    """
    out = {"base": [], "adds": [], "aroma": [], "qty": 0}
    if recipe:
        for slot in recipe.get("materials") or []:
            if slot.get("slot") == "craft_mat_feed_dry":
                out["qty"] = required_quantity(slot)
                break
    for mat in materials or []:
        kind = feed_part_kind(mat.get("slot"))
        item_id = mat.get("item")
        if kind is None or not item_id:
            continue
        if kind == "adds":
            out["adds"].append([item_id, None])
        else:
            out[kind].append(item_id)
    return out
