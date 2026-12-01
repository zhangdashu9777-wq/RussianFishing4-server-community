"""购买物品的 4/22 推送对象构造。

客户端背包卡片按**物品定义下标**渲染：4/22 的每个元素里有一个定义下标
字段（`iofbjlaadfg`，基类 +0x58），客户端用它去静态定义表取名称、图标、
类别。元素外层是「带类型值」：`01 <u32 网络类型>` + 序列化器写出的 body。

这里的实现不再手拼字节，而是：

1. 用 `data/item_class_types.json` 把「物品类别」映射到网络类型 id；
2. 取一件**官服样例**（同一物品定义优先，否则同类型任意一件），
   解码成字段字典（`data/item_samples.json`，来源是官服 4/5 全量物品）；
3. 只覆盖「新物品」应当不同的字段：自身 guid、定义下标、类别视觉 id、
   创建时间、耐久、堆叠数量；位置/关联 guid 置空，嵌套子物品换新 guid；
4. 重新编码，得到与该类型字段顺序完全一致的字节。

硬性约束（均为实测）：
* 4/22 数组在所有元素之后必须再跟 1 个字节（官服抓包如此），缺了客户端
  会抛「count 参数不等于序列化数据大小」并断线；
* 元素类型必须与物品类别匹配，否则客户端 UI 里的强制转换会抛
  InvalidCastException，背包停在「正在下载」；
* 数组头 `03 02 "61"` 里的 "61" 是客户端类型解析器注册的元素名，必须原样。
"""

from __future__ import annotations

import copy
import json
import os
import struct
import time
import uuid

from rf4server import dtomodel, reelparams

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")

# 4/22 数组头：03 <u8 名长=2> "61"
PUSH_HEAD = b"\x03\x02\x36\x31"
PUSH_TAIL = b"\x01"

# 交易卡：客户端 class 78 -> ipdpoaiekem (11301)。详情代码 0x4ebf85
# 对 +0x78 的来源鱼 peipahjmida 判空后才显示捕获资料；名称/图像和价格
# 来自卡牌定义（0x95ed5f / 0xa24490），不要求伪造一条来源鱼。
CARD_CLASS = 78
CARD_TYPE = 11301
CARD_SOURCE_FISH_FIELD = "peipahjmida"

# Native equipment-slot switch: 5 hat, 6 upper body, 7 trousers, 8 footwear,
# 9 gloves, 10 class-24 clothing. Equipped clothes remain in container 0.
CLOTHING_SLOT_CLASSES = {5: 22, 6: 23, 7: 37, 8: 25, 9: 21, 10: 24}
CLOTHING_CLASSES = frozenset(CLOTHING_SLOT_CLASSES.values())
# apbjefgdheg.epblpgkpiin is a native static constant, not a captured player:
# .cctor RVA 0x11af270 parses the GUID literal at metadata usage 0x4099820.
CLOTHING_BODY_GUID = bytes.fromhex("d1327a94cc61b440afeea717cf3172d9")
_CLOTHING_DEF_FIELDS = ("eafhompmmjp", "ifgmepmieep", "dbpdpmampch", "pfmkddjjegc")

_DEFS: dict[str, list[int]] | None = None
_LAYOUTS: dtomodel.Layouts | None = None
_SAMPLES: dict | None = None
_CLASS_TYPES: dict[int, int] | None = None
_DEF_INDEX: dict[int, str] | None = None
_BOMS: dict[str, list[dict]] | None = None
_ENGINE_DEFS: dict[str, dict] | None = None
_STRENGTH: dict[str, float] | None = None
_STRENGTH_MTIME: float = 0.0
_LEADER_MATS: dict[str, dict] | None = None
_LEADER_MATS_MTIME: float = 0.0

# 参与「力度条满红断裂」的装备网络类型；这些元素的 nlmnpekipjc（kg）
# 会被 data/item_strength.json 里的标称值覆盖（见 apply_strength）。
# 167 = 铅芯线（类别 57，定义子类 pomkjjeekgk）；它的定义强度
# kngaaefkpka 同样要写到元素上，否则自定义铅芯线会沿用样例值。
STRENGTH_TYPES = frozenset({157, 149, 140, 138, 139, 137, 131, 167})
FIELD_STRENGTH = "nlmnpekipjc"

# 手工前导线（类别 13，网络类型 137）。客户端定义对象里这一类没有强度
# 字段（dump_def_strength.py 只能按商品名里的 LB 换算，而制作产物的
# 名字 `leader_crafted_*` 没有 LB），所以定义里的强度是 0。官方规则：
# 成品强度 = 制作材料（线 / 转环辅料）里较小的那个；减震引线配方只有
# 线，自然等于线的强度。服务端在制作时算好并按 guid 记住
# （inventory.item_strength），下发元素时写回 nlmnpekipjc。
LEADER_CLASS = 13
LEADER_TYPE = 137
# 引线元素里内嵌的材料子对象：主线（类别 11）、编织前导线（15）、转环
# 辅料（14）。客户端详情页“材料/强度/损耗”读的是这些子对象，不是顶层
# 的 nlmnpekipjc（顶层只用于物理和断裂判定），所以制作时必须把它们换成
# 玩家实际用的材料，否则永远显示官服样例那根 121LB 氟碳线的 55 公斤。
LEADER_SLOT_BY_CLASS = {11: "baadhdmaonp", 15: "mbnambppbom", 14: "lbadjgllglo"}
# 内嵌件的容器枚举：4 = 挂在父物品上（官服样例同值；0 会被当成背包物品）。
LEADER_MAT_CONTAINER = 4
# 物品状态位（onobdmohahp 基类 +0x5c，枚举 pfapfdlnfbj）：bit0 = 收藏
# （UI 的“我的最爱”星标，4/9 背包操作切换）。样例来自官服玩家，可能带
# 着别人的收藏位，必须按 guid 独立覆盖。
FIELD_FAVORITE = "dbgaheblmei"
FAVORITE_BIT = 1
# Native lcdihnabclk requirement checks use bit 0x10 of this same state field.
# This is an instance flag, never a definition-wide or account skill override.
# See docs/validation/tour-equipment-native-access.md at the repository root.
USAGE_EXEMPT_BIT = 0x10
# 辅料转环/别针是类别 14（网络类型 139），强度字段同样是 nlmnpekipjc，
# 定义对象 +0x6c（tools/fill_swivel_strength.py 已补进强度表）。

# 电动轮发动机部件（类别 81）。DTO 1470 的两个独有 float 是**额定参数**：
#   0x78 mbbdpnidheg = 收线速度（米/分钟），客户端 /60 转米/秒
#   0x7c npnlhobgfen = 发动机功率（公斤），客户端 *9.8 转牛顿
# 反编译 hejbogaiand.bocimodjeep / gpffjimamcg 确认；填 0 时电机输出为 0，
# 表现为“有发动机但 EL/AT 模式不自动收线”。
ENGINE_CLASS = 81
ENGINE_FIELD_SPEED = "mbbdpnidheg"
# 摩擦片（类别 9 / type 147）：`ppibbfgiffa` 是**实际最大拖曳力(kg)**。
# 客户端搏鱼力度条读的是元素里的这个值，不是定义下标——只换 def 不换它，
# 就会出现“详情页显示 38kg、力度条只有一点点”（2026-10-31 Beluga Furia）。
FRICBRAKE_CLASS = 9
FRICBRAKE_FIELD = "ppibbfgiffa"
ENGINE_FIELD_POWER = "npnlhobgfen"
# 齿轮（类别 52）。齿轮子元素（网络类型 610）没有强度字段；客户端读的是
# **卷线器根元素**的 `nlmnpekipjc`（定义表里没有这个值，官服元素约拖曳×4）。
GEAR_CLASS = 52


def _load_defs() -> dict[str, list[int]]:
    global _DEFS
    if _DEFS is None:
        try:
            _DEFS = json.load(open(os.path.join(DATA_DIR, "item_defs.json"), encoding="utf-8"))
        except OSError:
            _DEFS = {}
        # 自定义工作坊部件（data/custom_parts.json）在客户端定义表里不存在，
        # 定义下标由 `customparts` 接在官方表末尾分配。构建器把同一批定义
        # 写进数据块 1 后，客户端才认识它们。
        try:
            from rf4server import customparts

            for sid, row in customparts.defs().items():
                _DEFS.setdefault(sid, row)
            # 「竿×杆胚」变体定义（2026-11-18）：换杆胚后元素指向它们，
            # 客户端详情页（读定义强度）才能显示杆胚承重。
            for sid, row in customparts.variant_defs().items():
                _DEFS.setdefault(sid, row)
        except Exception:  # noqa: BLE001
            pass
    return _DEFS


def def_index_map() -> dict[int, str]:
    """定义下标 -> systemId。"""
    global _DEF_INDEX
    if _DEF_INDEX is None:
        _DEF_INDEX = {v[0]: k for k, v in _load_defs().items()}
    return _DEF_INDEX


def strengths() -> dict[str, float]:
    """商品 -> 标称强度（kg）。来源 tools/dump_item_strength.py（商店目录）。"""
    global _STRENGTH, _STRENGTH_MTIME
    path = os.path.join(DATA_DIR, "item_strength.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        if _STRENGTH is None:
            _STRENGTH = {}
        return _STRENGTH
    if _STRENGTH is None or mtime != _STRENGTH_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _STRENGTH = {
                str(k): float(v)
                for k, v in (raw.get("items") or {}).items()
                if isinstance(v, (int, float)) and float(v) > 0
            }
        except (OSError, ValueError):
            _STRENGTH = {}
        _STRENGTH_MTIME = mtime
    return _STRENGTH


def strength_of(system_id: str) -> float | None:
    # 自定义部件的强度写在配置里（齿轮最大拉力/电机功率），不走官方强度表。
    try:
        from rf4server import customparts

        custom = customparts.strength_kg(system_id)
        if custom is not None:
            return custom
    except Exception:  # noqa: BLE001
        pass
    return strengths().get(system_id)


def leader_default_mats(system_id: str) -> dict | None:
    """商店成品引线（类别 13）的默认内嵌材料。

    返回 ``{"line": 线 systemId, "swivel": 转环 systemId, "kg": 成品强度}``
    （来自 data/leader_mats.json，按原始 item_bom.json 配件及定义强度生成）。

    客户端详情页/背包卡片的「材料 / 强度」读的是元素里**内嵌的线、转环
    子对象**，顶层 `nlmnpekipjc` 只用于物理和断裂判定。商店买的成品引线
    没有制作材料记录（inventory.item_leader_mat 只有 9/1 制作时才写），
    不补默认材料的话 `_apply_leader_mats` 会把三个槽位清空 → 详情页只有
    标题、卡片显示「强度 0 克」。官服样例（mn_leader_40332）的内嵌件是
    同品牌的 12LB 材料线 + 转环，映射表使用全部商品的原始配件引用。
    """
    global _LEADER_MATS, _LEADER_MATS_MTIME
    path = os.path.join(DATA_DIR, "leader_mats.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        if _LEADER_MATS is None:
            _LEADER_MATS = {}
        return _LEADER_MATS.get(system_id)
    if _LEADER_MATS is None or mtime != _LEADER_MATS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _LEADER_MATS = {
                str(k): v for k, v in (raw.get("items") or {}).items()
                if isinstance(v, dict) and v.get("line")
            }
        except (OSError, ValueError):
            _LEADER_MATS = {}
        _LEADER_MATS_MTIME = mtime
    return _LEADER_MATS.get(system_id)


def instance_strength(guid: bytes | None) -> float | None:
    """制作产物按实例记录的强度（kg）；没有记录返回 None。

    guid 是 uuid4，全局唯一，所以不需要 userid。
    """
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
        return None
    try:
        from rf4state import inventory
        return inventory.strength_by_guid(bytes(guid))
    except Exception:  # noqa: BLE001
        return None


def instance_maker(guid: bytes | None) -> str | None:
    """制作产物按实例记录的制作者名；没有记录返回 None。"""
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
        return None
    try:
        from rf4state import inventory
        return inventory.maker_by_guid(bytes(guid))
    except Exception:  # noqa: BLE001
        return None


def instance_leader_mats(guid: bytes | None) -> list[dict] | None:
    """手工引线按实例记录的材料（[{"item": systemId, "count": 长度}]）。"""
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
        return None
    try:
        from rf4state import inventory
        return inventory.leader_mats_by_guid(bytes(guid))
    except Exception:  # noqa: BLE001
        return None


def instance_favorite(guid: bytes | None) -> bool | None:
    """按物品 guid 取收藏状态（“我的最爱”）；没有记录返回 None。"""
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
        return None
    try:
        from rf4state import inventory
        return inventory.favorite_by_guid(bytes(guid))
    except Exception:  # noqa: BLE001
        return None


def element_count(element: bytes | None) -> int | None:
    """读物品元素的数量字段 `ljnnpokapig`（物品对象 +0x78）。

    只有可堆叠物品（鱼饵/食品/饵料）是真数量；鱼线（类别 11/15）的
    同名字段是**长度（米）**，调用方要按类别自己判断。没有该字段或
    解析失败返回 None。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return None
    lay = layouts()
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    value = fields.get(dtomodel.FIELD_COUNT)
    return int(value) if value is not None else None


def set_element_count(element: bytes | None, count: int) -> bytes | None:
    """把物品元素的数量字段改成 ``count``；没有该字段时返回 None。

    模板背包的元素是官服抓包原样字节，数量写死在模板里（红虫 30、
    蚯蚓 1…）。鱼饵被吃掉以后只能在下发副本上改写，源模板不能动，
    所以这里只返回新元素，调用方负责把剩余数量存起来。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return None
    lay = layouts()
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    if dtomodel.FIELD_COUNT not in fields:
        return None
    fields.pop("_off", None)
    fields[dtomodel.FIELD_COUNT] = int(count)
    body = dtomodel.encode_body(lay, tid, fields)
    return b"\x01" + tid.to_bytes(4, "little") + body


def apply_favorite(element: bytes | None, guid: bytes | None) -> bytes | None:
    """把收藏位写进物品元素的状态字段（模板物品也走这里）。

    只改 bit0，其它状态位（如 8）保留。没有记录时按未收藏处理——样例
    是官服玩家的物品，不能把别人的收藏状态带给玩家。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return element
    lay = layouts()
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None:
        return element
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        if FIELD_FAVORITE not in fields:
            return element
        fields.pop("_off", None)
        base = int(fields.get(FIELD_FAVORITE) or 0) & ~FAVORITE_BIT
        fields[FIELD_FAVORITE] = base | (
            FAVORITE_BIT if instance_favorite(guid) else 0)
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return element
    return b"\x01" + tid.to_bytes(4, "little") + body


def set_usage_exempt(element: bytes | None, enabled: bool) -> bytes | None:
    """Set only the root item's native level/skill exemption bit.

    The caller must authorize the inventory instance. Internal parts and
    separately owned rig accessories do not inherit this bit here. Patch the
    serialized field in place so opaque nested payloads and unrelated state
    (favorite, damage, ownership, timestamps) remain byte-for-byte intact.
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return element
    lay = layouts()
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None:
        return element
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        span = fields.get("_off", {}).get(FIELD_FAVORITE)
        if span is None or int(span[1]) - int(span[0]) != 2:
            return element
        start, end = map(int, span)
        # The native enum is Int32 in memory but serialized as UInt16.
        before = struct.unpack_from("<H", element, start)[0]
        after = (before | USAGE_EXEMPT_BIT) if enabled else (before & ~USAGE_EXEMPT_BIT)
        if before == after:
            return element
        return element[:start] + struct.pack("<H", after) + element[end:]
    except (dtomodel.DecodeError, ValueError, TypeError, KeyError, IndexError, struct.error):
        return element


def apply_strength(element: bytes | None) -> bytes | None:
    """把商品标称强度写进元素的 `nlmnpekipjc`（kg）。

    服务端下发的物品元素骨架来自官服 4/5 样例，强度字段是**别人那件
    装备的当前值**（受磨损影响，例如前导样例 5.16kg，而商品标称 3.4kg）。
    客户端的物理/详情页和服务端的断裂判定都读这个字段，所以统一改写成
    标称值。没有 strength 表的商品原样返回。

    制作出来的前导线（网络类型 137）例外：它们的强度是制作时按材料
    算好的（见 handlers._cook），按 guid 记录在 inventory 里，优先级高于
    任何标称值。

    卷线器（网络类型 149）优先采用 reel_parameters.json 的逐型号调整，
    同时更新根拖曳和已有摩擦片，保留实例身份、损耗和状态位。无配置时用
    官服抓包口径：``nlmnpekipjc = 出厂最大拖曳 × 1.2``
    （2026-10-31 04:22 的 4/22 抓包实测 4.0 → 4.83），不再用
    ``item_strength.json`` 里旧的 ×4 拟合值（那会把 15kg 的轮写成 60kg）。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return element
    tid = int.from_bytes(element[1:5], "little")
    if tid not in STRENGTH_TYPES:
        return element
    lay = layouts()
    if lay.get(tid) is None:
        return element
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
        value = None
        def_index = int(fields.get(dtomodel.FIELD_DEF) or 0)
        sid = def_index_map().get(def_index)
        reel_changed = False
        if tid == REEL_TYPE:
            spec = reelparams.lookup(sid or "")
            if spec:
                reel_changed = _apply_reel_parameters(fields, spec)
                value = spec["locked_strength_kg"]
        if tid == LEADER_TYPE:
            value = instance_strength(fields.get(dtomodel.FIELD_GUID))
            if value is None:
                # 商店成品引线：定义里没有强度字段，标称值在 leader_mats.json
                # （名字带 LB 的那批 strengths() 里也有同样的值）。
                default = leader_default_mats(sid or "")
                if default:
                    value = default.get("kg")
        if value is None and tid == REEL_TYPE:
            value = reel_strength_kg(def_index)
        if value is None:
            value = strength_of(sid or "")
        if value is None:
            return element
        current = fields.get(FIELD_STRENGTH)
        if (not reel_changed and isinstance(current, (int, float))
                and abs(float(current) - value) < 1e-4):
            return element
        fields[FIELD_STRENGTH] = float(value)
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return element
    return b"\x01" + tid.to_bytes(4, "little") + body


def apply_rod_pod_alarms(element: bytes | None,
                         override: dict | None = None) -> bytes | None:
    """给杆架元素补上咬钩信号器配置数组 `cfpajgilkng`（类别 79）。

    **官服真值（2026-11-02 抓包，call_id=55 的 22/2 购买响应）**：买
    Kingfisher RDIII AL（`rod_pod_03al`）时服务端下发的元素是

        miecmmbpolk = 0
        cfpajgilkng = 03 03 "369" 03 00
                      01 ee2c0000 | 01 01 08 0000803f   ← 启用/类型1/型号8/灵敏度1
                      01 ee2c0000 | 01 00 09 0000803f   ← 启用/类型0/型号9
                      01 ee2c0000 | 01 02 0a 0000803f   ← 启用/类型2/型号10

    对应客户端 UI 的「左边的(绿,声音9) / 中央(蓝,声音10) / 右边的(红,声音11)」
    ——型号是 0-based，所以显示编号 = model + 1。

    三个关键点（之前实现全错，导致私服杆架详情页信号器面板整片空白）：
      1. **数组名是 `"369"`**，不是"十进制(元素类型 - 71)"推导出来的
         "11431"。名字错时客户端整段反序列化失败，面板就什么都不显示。
      2. 三个槽的 `dnnmfodkgac`(类型/颜色) 和 `lfadcphlpdi`(型号/声音)
         **各不相同**，不能三个槽都写 1/1。
      3. `miecmmbpolk` 在 RDIII 上是 **0**，SFR-123（`rod_pod`）才是 23；
         照抄 SFR-123 骨架会给 RDIII 发 23。

    SFR-123 的 4/5 元素里 `cfpajgilkng` 是 null（它没有信号器槽），
    所以 `default.count` 保持 0，只有 `by_item` 里列出的型号才注入。

    配置在 `data/rod_pod_alarms.json`（热重载）：``default`` 是默认值，
    ``by_item`` 按 systemId 覆盖，``slots`` 可以逐槽给
    (enabled, kind, model, sensitivity)；没有 ``slots`` 时全部槽用
    顶层的 kind/model/sensitivity。count=0 或文件缺失时原样返回。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return element
    tid = int.from_bytes(element[1:5], "little")
    if tid != ROD_POD_TYPE:
        return element
    cfg = _rod_pod_alarms()
    if not cfg:
        return element
    try:
        fields, _end = dtomodel.decode_body(layouts(), tid, element, 5)
    except Exception:  # noqa: BLE001
        return element
    span = (fields.get("_off") or {}).get("cfpajgilkng")
    if not span:
        return element
    system_id = def_index_map().get(
        int(fields.get(dtomodel.FIELD_DEF) or 0)) or ""
    spec: dict = {}
    default = cfg.get("default")
    if isinstance(default, dict):
        spec.update(default)
    # by_prefix：整系列共用一份配置（RDIII 全系 rod_pod_03* 都是 3 个信号器，
    # 商店截图逐个确认）。取最长匹配，by_item 最后覆盖（单型号特例优先）。
    prefixes = cfg.get("by_prefix")
    if isinstance(prefixes, dict):
        best = None
        for pre, val in prefixes.items():
            if not isinstance(val, dict):
                continue
            key = str(pre)
            if system_id.startswith(key) and (best is None or len(key) > len(best[0])):
                best = (key, val)
        if best is not None:
            spec.update(best[1])
    over = (cfg.get("by_item") or {}).get(system_id)
    if isinstance(over, dict):
        spec.update(over)
    if override:
        # 调试端点（?pod_alarm=1&name=...&count=...）用来在不重登的
        # 情况下逐个试数组名/元素编码，避免每次试错都卡登录。
        spec.update(override)
    try:
        count = max(0, int(spec.get("count") or 0))
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        return element
    try:
        kind = int(spec.get("kind") or 0) & 0xFF
        model = int(spec.get("model") or 0) & 0xFF
        sensitivity = float(spec.get("sensitivity") or 0.0)
    except (TypeError, ValueError):
        return element
    enabled = bool(spec.get("enabled", True))
    # 数组元素是普通引用对象：`01 <u32 类型 11502>` + body。
    # body 的 wire 顺序来自客户端序列化器 nldiapcifdp 的 write
    # （RVA 0x10d45a0）：bool(启用) → u8(类型) → u8(型号) → f32(灵敏度)。
    #
    # 官服三个槽的颜色/声音各不相同（左绿/中蓝/右红 + 声音 9/10/11），
    # 所以支持 `slots` 逐槽给值；顶层 kind/model/sensitivity 是没写
    # slots 时的兜底（调试端点走这条路）。
    slots = spec.get("slots")
    if not isinstance(slots, list) or not slots:
        slots = [None] * count
    items_blob = bytearray()
    for i in range(count):
        slot = slots[i] if i < len(slots) else (slots[-1] if slots else None)
        if isinstance(slot, dict):
            try:
                s_enabled = bool(slot.get("enabled", enabled))
                s_kind = int(slot.get("kind", kind)) & 0xFF
                s_model = int(slot.get("model", model)) & 0xFF
                s_sens = float(slot.get("sensitivity", sensitivity))
            except (TypeError, ValueError):
                return element
        else:
            s_enabled, s_kind, s_model, s_sens = enabled, kind, model, sensitivity
        items_blob += (b"\x01" + ROD_POD_ALARM_TYPE.to_bytes(4, "little")
                       + (b"\x01" if s_enabled else b"\x00")
                       + bytes((s_kind, s_model)) + struct.pack("<f", s_sens))
    # 数组名不是"类型 - 71"推出来的：杆架信号器数组在官服真实数据里
    # 叫 **"369"**（22/2 购买响应实测）。空名或错名会让客户端整段
    # 反序列化失败（面板空白 / 4/5 卡在“载入个人资料”）。
    name = str(spec.get("array_name") or "369").encode("ascii", "ignore")
    new = (b"\x03" + bytes((len(name),)) + name
           + struct.pack("<H", count) + bytes(items_blob))
    start, end = int(span[0]), int(span[1])
    out = element[:start] + new + element[end:]
    # miecmmbpolk 也按型号给值：官服 RDIII 是 0，SFR-123 是 23。骨架全是
    # SFR-123 的，不覆盖就会给 RDIII 发 23（客户端拿它当杆架型号标志）。
    mspan = (fields.get("_off") or {}).get("miecmmbpolk")
    if mspan and "miecmmbpolk" in spec:
        try:
            mval = int(spec["miecmmbpolk"])
        except (TypeError, ValueError):
            return out
        # 这个字段在原元素 offset 5..9，一定在 cfpajgilkng 之前，直接按
        # 原 span 覆盖不会影响已经拼好的数组（两者互不重叠）。
        ms, me = int(mspan[0]), int(mspan[1])
        out = out[:ms] + struct.pack("<i", mval) + out[me:]
    return out


def force_strength(element: bytes | None, kg: float,
                   types=frozenset({131})) -> bytes | None:
    """调试：把指定类型元素（默认钩 131）的强度强制写成 `kg`。

    咬钩测试里 50 kg 的鱼按真实比例要 100+ kg 的力量，普通钩（本例
    69 kg）一挣扎就滑口。只改下发给客户端的元素，不动 `item_strength.json`
    的标称表。`kg <= 0` 时原样返回。
    """
    if not element or len(element) < 5 or element[0] != 0x01 or kg <= 0:
        return element
    tid = int.from_bytes(element[1:5], "little")
    if tid not in types:
        return element
    lay = layouts()
    if lay.get(tid) is None:
        return element
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
        if isinstance(fields.get(FIELD_STRENGTH), (int, float))                 and abs(float(fields[FIELD_STRENGTH]) - kg) < 1e-4:
            return element
        fields[FIELD_STRENGTH] = float(kg)
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return element
    return b"" + tid.to_bytes(4, "little") + body


def layouts() -> dtomodel.Layouts:
    global _LAYOUTS
    if _LAYOUTS is None:
        _LAYOUTS = dtomodel.Layouts(os.path.join(DATA_DIR, "dto_layouts.json"))
    return _LAYOUTS


def _samples() -> dict:
    global _SAMPLES
    if _SAMPLES is None:
        try:
            raw = json.load(open(os.path.join(DATA_DIR, "item_samples.json"), encoding="utf-8"))
            by_def = {int(k): bytes.fromhex(v) for k, v in raw.get("by_def", {}).items()}
            by_type = {int(k): bytes.fromhex(v) for k, v in raw.get("by_type", {}).items()}
            _SAMPLES = {
                "by_def": by_def,
                "by_type": by_type,
                "top_by_def": {int(k): bytes.fromhex(v) for k, v in raw.get("top_by_def", {}).items()}
                or by_def,
                "top_by_type": {int(k): bytes.fromhex(v) for k, v in raw.get("top_by_type", {}).items()}
                or by_type,
                "nested_by_def": {int(k): bytes.fromhex(v) for k, v in raw.get("nested_by_def", {}).items()},
            }
        except OSError:
            empty = {"by_def": {}, "by_type": {}, "top_by_def": {}, "top_by_type": {}, "nested_by_def": {}}
            _SAMPLES = empty
    return _SAMPLES


def _class_types() -> dict[int, int]:
    global _CLASS_TYPES
    if _CLASS_TYPES is None:
        raw = json.load(open(os.path.join(DATA_DIR, "item_class_types.json"), encoding="utf-8"))
        _CLASS_TYPES = {int(k): int(v) for k, v in raw.get("classes", {}).items()}
    return _CLASS_TYPES


def _boms() -> dict[str, list[dict]]:
    """物品 -> 官方部件组成（scriptId 级别，来自客户端定义对象的指针字段）。"""
    global _BOMS
    if _BOMS is None:
        try:
            raw = json.load(open(os.path.join(DATA_DIR, "item_bom.json"), encoding="utf-8"))
            _BOMS = raw.get("items", {})
        except OSError:
            _BOMS = {}
    return _BOMS


def item_bom(system_id: str) -> list[dict]:
    return _boms().get(system_id, [])


def _engine_defs() -> dict[str, dict]:
    """发动机 systemId -> 额定 {speed, power}（tools/dump_engine_defs.py）。"""
    global _ENGINE_DEFS
    if _ENGINE_DEFS is None:
        try:
            raw = json.load(open(os.path.join(DATA_DIR, "engine_defs.json"),
                                 encoding="utf-8"))
            _ENGINE_DEFS = raw.get("engines", {})
        except OSError:
            _ENGINE_DEFS = {}
    return _ENGINE_DEFS


def engine_spec(system_id: str) -> dict | None:
    # 自定义电机（data/custom_parts.json）在官方 engine_defs.json 之外。
    try:
        from rf4server import customparts

        custom = customparts.engine_spec(system_id)
        if custom:
            return custom
    except Exception:  # noqa: BLE001
        pass
    return _engine_defs().get(system_id)


_DEF_EXT: dict[int, list[str]] | None = None


def _def_ext() -> dict[int, list[str]]:
    """定义下标 -> 定义对象的 ext 字节数组（0x60 起，每 8 字节一格）。

    来自 `tools/dump_item_defs_full.py`。部件的“实际参数”（摩擦片拖曳力、
    线杯容量等）就存在这里；DTO 元素里的同名字段必须与它一致，否则
    详情页（读定义）和实际行为（读元素）会对不上。
    """
    global _DEF_EXT
    if _DEF_EXT is None:
        try:
            raw = json.load(open(os.path.join(DATA_DIR, "item_defs_full.json"),
                                encoding="utf-8"))
            _DEF_EXT = {int(d["i"]): list(d.get("ext") or [])
                        for d in raw.get("items") or [] if "i" in d}
        except (OSError, ValueError, KeyError, TypeError):
            _DEF_EXT = {}
        # 自定义部件的参数格（制动力/齿比/电机额定/储线）由配置合成，
        # 官方 dump 里没有这些定义下标。
        try:
            from rf4server import customparts

            for part in customparts.parts():
                sid = str(part.get("system_id"))
                idx = customparts.def_index(sid)
                ext = customparts.ext_hex(sid)
                if idx is not None and ext:
                    _DEF_EXT.setdefault(int(idx), list(ext))
        except Exception:  # noqa: BLE001
            pass
    return _DEF_EXT


def def_float(def_index: int, ext_index: int = 0) -> float | None:
    """定义表某格的低 32 位 float（越界/非法返回 None）。"""
    ext = _def_ext().get(int(def_index)) or []
    if ext_index < 0 or ext_index >= len(ext):
        return None
    try:
        raw = int(str(ext[ext_index]), 16) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return None
    value = struct.unpack("<f", struct.pack("<I", raw))[0]
    if value != value or abs(value) > 1e7:
        return None
    return value


def clothing_spec(system_id: str) -> dict[str, float] | None:
    """Fresh clothing's native parameters, matched by field name, not order.

    Matching-build metadata field offsets: jndcfogaede definition +60/+64/
    +68/+6c contains eaf/ifg/dbpd/pfm, while apbjefgdheg DTO +78/+7c/+80/
    +84 contains dbpd/eaf/ifg/pfm. Gloves add palld/oeip at definition +70/
    +74; their DTO stores these at +8c/+88. These are definition parameters;
    this helper does not infer a wear or weather simulation.
    """
    info = item_definition(system_id)
    if info is None or info[1] not in CLOTHING_CLASSES:
        return None
    names = _CLOTHING_DEF_FIELDS
    if info[1] == 21:
        names += ("palldhcidpl", "oeipnfdajio")
    ext = _def_ext().get(info[0]) or []
    try:
        raw = b"".join(int(str(ext[i]), 16).to_bytes(8, "little")
                       for i in range(len(names) // 2))
        values = struct.unpack("<" + "f" * len(names), raw)
    except (IndexError, TypeError, ValueError, OverflowError, struct.error):
        return None
    if any(value != value or abs(value) > 1e7 for value in values):
        return None
    return dict(zip(names, values))


_BOXES: dict[str, dict] | None = None

def _boxes() -> dict[str, dict]:
    """盒子/饵料包 -> 内容物（客户端定义 +0x10，见 tools/dump_item_boxes.py）。"""
    global _BOXES
    if _BOXES is None:
        try:
            raw = json.load(open(os.path.join(DATA_DIR, "item_boxes.json"), encoding="utf-8"))
            _BOXES = raw.get("boxes", {})
        except OSError:
            _BOXES = {}
    return _BOXES


# ---------------------------------------------------------------------------
# 商店的“一包数量”与购买发放
# ---------------------------------------------------------------------------
# 客户端商店标签上的“数量 N 个”就是一次购买实际应得的数量：鱼饵/食品/
# 材料按包卖（红虫一包 30 只，1.80 银币），盒装 box_<content>_<N> 是 N 盒
# （box_bloodworm_50 = 50 盒 × 30 只 = 1500 只，85.50）。每包数量来自
# 客户端商店目录伪实例（容器 17）的数量字段，`tools/dump_store_packs.py`
# 导出到 data/store_packs.json。
_STORE_PACKS: dict[str, int] | None = None
_STORE_PACKS_MTIME: float = 0.0


def _store_packs() -> dict[str, int]:
    global _STORE_PACKS, _STORE_PACKS_MTIME
    path = os.path.join(DATA_DIR, "store_packs.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return _STORE_PACKS or {}
    if _STORE_PACKS is None or mtime != _STORE_PACKS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _STORE_PACKS = {str(k): int(v) for k, v in (raw.get("packs") or {}).items()}
            _STORE_PACKS_MTIME = mtime
        except (OSError, ValueError):
            _STORE_PACKS = _STORE_PACKS or {}
    return _STORE_PACKS or {}


def pack_qty(system_id: str) -> int:
    """该商品“一包”的数量（客户端商店标签显示的数量）。

    自定义件优先用 data/custom_parts.json 的 ``params.pack_qty``（例如
    900kg 转环一份 5 个），其余走 data/store_packs.json。
    """
    try:
        from rf4server import customparts

        custom = customparts.pack_qty(system_id)
    except Exception:  # noqa: BLE001
        custom = None
    if custom:
        return max(1, int(custom))
    return max(1, int(_store_packs().get(system_id) or 1))


def delivery_for(system_id: str) -> tuple[str, int]:
    """商店购买该商品时实际发放的 (物品, 数量)。

    * 基础可堆叠商品：一次购买 = 一包（红虫 30 只）；
    * 盒装 `box_<content>_<N>`：直接发内容物 N 盒 × 每盒数量，不再发盒子
      （客户端标签显示的“数量”就是总数，玩家不需要再解开）；
    * **套装分组除外**（`is_kit_box`：浮子/纺车/飞德/拟饵/鱼饵套装、
      Nature 蚯蚓盒）：仍发盒子，由玩家 4/8 解开；
    * 未知包数量时退回 1 件原物品。
    """
    if is_kit_box(system_id):
        return system_id, 1
    # 鱼线/编织前导线的“数量”是长度（米），商店每个 SKU 就是一轴：
    # 一次购买只发 1 条，长度写在物品的数量字段里（见 line_spec）。
    if length_based(system_id):
        return system_id, 1
    box = _boxes().get(system_id)
    if box and box.get("content"):
        content = str(box["content"])
        boxes_n = max(1, int(box.get("qty") or 1))
        return content, boxes_n * pack_qty(content)
    return system_id, pack_qty(system_id)


# ---------------------------------------------------------------------------
# 鱼线 / 编织前导线的“数量”字段 = 长度（米）
# ---------------------------------------------------------------------------
# 逆向依据（客户端 4.0.25034）：
#   * 类别 11（鱼线，网络类型 140 `ofjgdndfipm`）与类别 15（编织前导线，
#     类型 138 `anihaacmeka`）都继承 `phdchabilin`，其 `ljnnpokapig`（+0x78）
#     对这两类就是**剩余长度（米）**，不是堆叠数量；
#   * 客户端信息串由 `dgmaokfcpke.bpmppbifpfm(System.String, ofjgdndfipm)`
#     直接读 `[item+0x78]` 拼出“长度 … 米”，所以服务端下发 1 就显示 1 米；
#   * 同类的 +0x80 `lgjeahdobch` 是直径、+0x84 `nlmnpekipjc` 是强度（公斤），
#     两者随磨损按比例下降（官服 4/5 里旧线的值 ≈ 出厂值 × +0x60 磨损）。
# 出厂标称值来自客户端自己的商店目录伪物品实例（容器枚举 17），由
# `tools/dump_line_defs.py` 导出到 data/line_defs.json。
LINE_CLASSES = frozenset({11, 15})
LINE_FIELD_DIAMETER = "lgjeahdobch"
LINE_FIELD_STRENGTH = "nlmnpekipjc"
LINE_DEFAULT_METERS = 100  # 目录和名称都拿不到长度时的兜底（会打警告）

_LINE_DEFS: dict[str, dict] | None = None
_LINE_DEFS_MTIME: float = 0.0
_LINE_WARNED: set[str] = set()


def _line_defs() -> dict[str, dict]:
    """商品 -> 出厂参数 {m: 米, d: 直径, kg: 强度}（按 mtime 热重载）。"""
    global _LINE_DEFS, _LINE_DEFS_MTIME
    path = os.path.join(DATA_DIR, "line_defs.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _LINE_DEFS = {}
        return _LINE_DEFS
    if _LINE_DEFS is None or mtime != _LINE_DEFS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _LINE_DEFS = {
                str(k): {
                    "m": int(v.get("m") or 0),
                    "d": float(v.get("d") or 0.0),
                    "kg": float(v.get("kg") or 0.0),
                }
                for k, v in (raw.get("items") or {}).items()
            }
        except (OSError, ValueError):
            _LINE_DEFS = {}
        _LINE_DEFS_MTIME = mtime
    return _LINE_DEFS


def length_based(system_id: str) -> bool:
    """该商品的数量字段是长度（米）而不是堆叠份数。"""
    info = item_definition(system_id)
    return info is not None and int(info[1]) in LINE_CLASSES


def _sample_amount(def_index: int) -> dict | None:
    """从官服 4/5 样例里取一件同类物品的 (长度, 直径, 强度)。

    样例是玩家用过的线（长度可能已经消耗），只作最后兜底。
    """
    samples = _samples()
    for key in ("top_by_def", "nested_by_def", "by_def"):
        el = samples[key].get(int(def_index))
        if not el:
            continue
        try:
            tid = struct.unpack_from("<I", el, 1)[0]
            fields, _end = dtomodel.decode_body(layouts(), tid, el, 5)
        except Exception:  # noqa: BLE001
            continue
        meters = int(fields.get(dtomodel.FIELD_COUNT) or 0)
        if meters <= 0:
            continue
        return {
            "m": meters,
            "d": float(fields.get(LINE_FIELD_DIAMETER) or 0.0),
            "kg": float(fields.get(LINE_FIELD_STRENGTH) or 0.0),
        }
    return None


def line_spec(system_id: str) -> dict | None:
    """鱼线/编织前导线的出厂参数；不是这类商品返回 None。

    取值优先级：自定义配置（data/custom_parts.json 的 length_m/diameter_mm/
    strength_kg）→ 客户端目录（权威，等于商店详情里显示的长度）→ 官服 4/5
    样例（可能已消耗）→ 兜底 100 米。直径/强度缺失时返回 0，调用方保留
    骨架样例里的值。
    """
    if not length_based(system_id):
        return None
    try:
        from rf4server import customparts

        custom = customparts.line_spec(system_id)
    except Exception:  # noqa: BLE001
        custom = None
    if custom is not None:
        return custom
    hit = _line_defs().get(system_id)
    spec = dict(hit) if hit else {}
    if int(spec.get("m") or 0) <= 0:
        info = item_definition(system_id)
        sample = _sample_amount(info[0]) if info else None
        if sample:
            spec = sample
    if int(spec.get("m") or 0) <= 0:
        spec["m"] = LINE_DEFAULT_METERS
        if system_id not in _LINE_WARNED:
            _LINE_WARNED.add(system_id)
            print(f"[items] {system_id} 没有出厂长度（目录/样例都缺失），按 "
                  f"{LINE_DEFAULT_METERS} 米处理；可在 data/line_defs.json 里补")
    return spec


_KITS: dict[str, list[dict]] | None = None
_KITS_MTIME: float = 0.0


def _kits() -> dict[str, list[dict]]:
    """套装 -> 内容物清单（tools/dump_kit_contents.py 从客户端内存导出）。

    item_kits.json 会随着逐个套装录入不断变化，按 mtime 热重载，省得每次
    录入后重启服务端。
    """
    global _KITS, _KITS_MTIME
    path = os.path.join(DATA_DIR, "item_kits.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _KITS = {}
        return _KITS
    if _KITS is None or mtime != _KITS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _KITS = raw.get("kits", {})
        except OSError:
            _KITS = {}
        _KITS_MTIME = mtime
    return _KITS


def kit_contents(system_id: str) -> list[dict] | None:
    """套装（钓具、鱼饵、饮品礼盒）的内容物及实际件数。"""
    hit = _kits().get(system_id)
    return [dict(x) for x in hit] if hit else None


def box_info(system_id: str) -> tuple[str, int] | None:
    """拆包得到的 (内容物 systemId, 数量)；不是可拆的盒子返回 None。"""
    # 原生套装的 +0x68 存完整内容清单。旧盒装导出误把部分饮品礼盒的
    # systemId 当作内容物，若先走该映射，拆一盒会再发一盒。明确的套装
    # 清单优先交给 4/8 的 kit 分支，数量是瓶数，不再乘商店包装数量。
    if kit_contents(system_id):
        return None
    hit = _boxes().get(system_id)
    if not hit or not hit.get("content") or hit["content"] == system_id:
        return None
    return str(hit["content"]), max(1, int(hit.get("qty") or 1))


# 钓鱼站“套装”分组里的 Nature 品牌蚯蚓盒：`box_worm_<brand>_100` 是
# 100 条散装，不是“100 盒 × 每包 30 条”。它们在客户端商店里归在“套装”
# 页签，用户明确要求这类保持盒子形式、不要按包数量换算。
_KIT_BOX_IDS = frozenset({
    "box_worm_asurv_100", "box_worm_msor_100", "box_worm_orlen_100",
    "box_worm_sur_100", "box_worm_volh_100",
})


def is_kit_box(system_id: str) -> bool:
    """是否属于“套装”分组（购买发盒子；拆开时 qty 就是总数量）。

    * `data/item_kits.json` 里的套装（浮子/纺车/飞德/拟饵/鱼饵套装，
      多件不同物品，走 4/8 的 kit_contents 分支）；
    * `box_worm_<brand>_100` 这类“N 条散装”蚯蚓盒。
    """
    return bool(kit_contents(system_id)) or system_id in _KIT_BOX_IDS


def reload_tables() -> None:
    """数据文件改动后热重载（调试用）。"""
    global _DEFS, _LAYOUTS, _SAMPLES, _CLASS_TYPES, _DEF_INDEX, _BOMS, _BOXES, _KITS
    global _RIG_TABLE, _LURE_HOOK_SAMPLES, _LINE_DEFS, _ENGINE_DEFS
    global _RIG_BAIT_SLOTS, _RIG_BAIT_SLOTS_MTIME
    _DEFS = _LAYOUTS = _SAMPLES = _CLASS_TYPES = _DEF_INDEX = _BOMS = _BOXES = _KITS = None
    _LINE_DEFS = None
    _RIG_TABLE = None
    _RIG_BAIT_SLOTS = None
    _RIG_BAIT_SLOTS_MTIME = 0.0
    _LURE_HOOK_SAMPLES = {}
    _ENGINE_DEFS = None
    reelparams.reload_config()


def item_definition(system_id: str) -> tuple[int, int, int] | None:
    """返回 (定义下标, 物品类别, 制造类型 id)；未知商品返回 None。"""
    hit = _load_defs().get(system_id)
    if not hit:
        return None
    return int(hit[0]), int(hit[1]), int(hit[2])


# 鱼竿定义 +0x90（befnkekakei ndpfblpkagj）是“竿力量标签”枚举，与型号后缀一致：
#   1 超轻(UL) 2 轻(L) 3 中轻(ML) 4 中(M) 5 中重(MH) 6 重(H) 7 超重(XH)
#   8/9/10 海洋（海竿/船竿档）。资格条件 bpcdghohdlf 用的就是这个枚举。
ROD_POWER_EXT_SLOT = 6


def rod_power(system_id: str) -> int | None:
    """鱼竿力量标签（Ultralight/Light/Medium…），非鱼竿返回 None。"""
    info = item_definition(system_id)
    if info is None or info[1] != 3:
        return None
    ext = _def_ext().get(info[0]) or []
    if len(ext) <= ROD_POWER_EXT_SLOT:
        return None
    try:
        return int(str(ext[ROD_POWER_EXT_SLOT]), 16) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return None


# 钓线的 kgdcbmmmana 枚举：资格条件 4502「尼龙线或碳塑线」写的是 [1, 2]。
# 主线的 systemId 前缀能可靠区分材质（mono=尼龙、fluoro=碳氟、braid=编织）：
#   1 尼龙 monofilament   2 碳氟/碳塑 fluorocarbon   0 编织或其它已知材质
LINE_KIND_MONO = 1
LINE_KIND_FLUORO = 2
LINE_KIND_OTHER = 0


def line_kind(system_id: str | None) -> int | None:
    """主线材质枚举；未知返回 None（调用方按“未知放宽”处理）。"""
    if not system_id:
        return None
    sid = str(system_id)
    if sid.startswith("mono_") or sid.startswith("pom_mono"):
        return LINE_KIND_MONO
    if sid.startswith("fluoro_"):
        return LINE_KIND_FLUORO
    if sid.startswith(("braid_", "wireline_", "surv_")):
        return LINE_KIND_OTHER
    return None


# ---------------------------------------------------------------------------
# 鱼竿的钓组（rig）
# ---------------------------------------------------------------------------
# 鱼竿 157 里有一个 `ahlghkiigkl`（网络类型 153）对象，字段：
#   nhjofmmmngl 钓组类型名（rig_FloatSimple / rig_Lure / rig_BottomSimple…）
#   fopbhlmkcpe 钓组类型枚举（data/rod_rigs.json 的 rig_names）
#   kifjgajijkb capalgjkpgk（type 152）组件数组
# 每个组件 {opbohcdkhlo 槽位, jgobhijiihn guid, fopbhlmkcpe 物品类别}，
# 其中 **jgobhijiihn 就是背包里那件物品实例的 guid**（官服 4/5 全量
# 161/161 个组件都能在背包物品里找到），类别与物品定义 +0x48 完全一致。
# 所以「换配件」= 改这个组件数组；配件本身仍在背包容器 0 里，不消耗。
ROD_TYPE = 157
REEL_TYPE = 149
# 卷线器元素里的“最大拖曳力(kg)”；骨架样例常常是别的轮子的值（多为 4.0）。
REEL_DRAG_FIELD = "dakogfmkclb"
# 卷线器「齿轮承受拉力」与出厂最大拖曳的比值。
# 官服 4/22 抓包实测（2026-10-31 凌晨 realtime_s2c.bin）：
#   def=13743 拖曳 4.0 → nlmnpekipjc 4.83（×1.207）
#   摩擦片 def=5342 ppibbfgiffa=4.504（≈ 拖曳 × 1.13）
# 早期按「定义拖曳 × 4」拟合是错的（会把 15kg 的轮写成 60kg），
# 也试过「锁轮值 ≈ 摩擦片 × 3.5」。未配置型号保留 1.2 的旧默认；
# reel_parameters.json 有逐型号值时优先采用用户表，不用通用倍数覆盖。
REEL_STRENGTH_RATIO = float(os.environ.get("RF4_REEL_STRENGTH_RATIO", "1.2"))

# 轮根（锁轮承力）兜底系数（2026-11-14 用户口径）：
#   纺车轮（spin/c_spin/spinreel）= 摩擦片最大拉力 × 5
#   传统轮（conv/elcon 电动传统）  = × 10
#   水滴轮（bclp 低轮廓 / bcr 圆型）= × 8
# 只用于 reel_parameters.json 没有收录的型号；摩擦片取不到时返回 None，
# 保持模板原值。旧口径「轮定义 ext[7] × 1.2」已被这套替换。
REEL_LOCK_RATIO_BY_PREFIX = {
    "spin": 5.0,
    "c_spin": 5.0,
    "spinreel": 5.0,
    "conv": 10.0,
    "elcon": 10.0,
    "bclp": 8.0,
    "bcr": 8.0,
    # 飞钓轮（fly）用户未单独指定，按传统轮口径处理，待实测确认。
    "fly": 10.0,
}


def reel_lock_ratio(system_id: str | None) -> float | None:
    """按轮型前缀返回锁轮/摩擦片倍率；未知型号返回 None。"""
    sid = str(system_id or "")
    if sid.startswith("old_spinreel"):
        return REEL_LOCK_RATIO_BY_PREFIX["spinreel"]
    for prefix, ratio in REEL_LOCK_RATIO_BY_PREFIX.items():
        if sid.startswith(prefix + "_"):
            return ratio
    return None


def friction_brake_max_kg(system_id: str) -> float | None:
    """该轮 BOM 里摩擦片子件的定义额定拉力（`ext[0]`，kg）。

    与 `_apply_bom` 给摩擦片 `ppibbfgiffa` 填的值同源：有逐型号规格时用
    `brake_kg`，没有时就是摩擦片定义 ext[0]。
    """
    for part in _boms().get(system_id) or []:
        if int(part.get("class") or 0) != FRICBRAKE_CLASS:
            continue
        value = def_float(int(part.get("def") or 0), 0)
        if value and value > 0:
            return float(value)
    return None


def reel_strength_kg(def_index: int) -> float | None:
    """逐型号锁轮强度（= 客户端承力链读的 `nlmnpekipjc`）。

    优先用 reel_parameters.json 的 `locked_strength_kg`；未收录的型号按轮型
    兜底：纺车 ×5、传统 ×10、水滴 ×8（乘 BOM 摩擦片的定义额定值）。
    摩擦片数据缺失时返回 None，保留模板原值，不猜。
    """
    sid = def_index_map().get(int(def_index), "")
    spec = reelparams.lookup(sid)
    if spec:
        return spec["locked_strength_kg"]
    ratio = reel_lock_ratio(sid)
    if ratio is None:
        # 未知轮型：保留旧的 1.2 口径，避免把不认识的轮种算成 0。
        drag = def_float(int(def_index), 7)
        if not drag or drag <= 0:
            return None
        return float(drag) * REEL_STRENGTH_RATIO
    brake = friction_brake_max_kg(sid)
    if brake is None:
        return None
    return brake * ratio


def _apply_reel_parameters(fields: dict, spec: dict) -> bool:
    """Adjust known reel values only; never rebuild or replace existing parts."""
    changed = False
    for name, value in ((REEL_DRAG_FIELD, spec["brake_kg"]),
                        (FIELD_STRENGTH, spec["locked_strength_kg"])):
        if fields.get(name) != value:
            fields[name] = value
            changed = True
    brake = fields.get("mlfjkaoicdn")
    sub = brake.get("fields") if isinstance(brake, dict) and brake.get("type") == 147 else None
    if isinstance(sub, dict) and FRICBRAKE_FIELD in sub:
        if sub[FRICBRAKE_FIELD] != spec["brake_kg"]:
            sub[FRICBRAKE_FIELD] = spec["brake_kg"]
            changed = True
    return changed


RIG_OBJECT_CTYPE = "ahlghkiigkl"
RIG_COMP_CTYPE = "capalgjkpgk[]"
RIG_COMP_TYPE = 152
RIG_TYPE_FIELD = "fopbhlmkcpe"
RIG_NAME_FIELD = "nhjofmmmngl"
RIG_COMPS_FIELD = "kifjgajijkb"
# 鱼饵安装方式（bait mount）：客户端 `RUIBaitMountTypesExplorerPanel` 打开
# 鱼饵的「安装方式」列表时，用钓组对象的这两个字段决定显示什么：
#   fihgclhkkci(+0x10) 当前选中的安装方式（cacifnemgdl 位值）
#   cfdddmphebg(+0x40) 该钓组允许的安装方式位掩码
# 客户端没有静态映射表，列表完全由服务端下发的掩码决定；掩码 0（手杆
# 骨架的值）会列出 0 项，表现成「无法选择鱼饵安装方式、也无法安装鱼饵」。
RIG_MOUNT_FIELD = "fihgclhkkci"
RIG_MOUNT_MASK_FIELD = "cfdddmphebg"

# 竿型前缀 -> 出厂钓组类型枚举（名字见 data/rod_rigs.json 的 rig_names）。
# 官服 4/5 只覆盖 24 个型号（rig_default 优先），其余竿此前会直接照抄骨架
# 的手杆钓组（rig_FloatSimple/rig_FloatWaggler），所以枪柄、飞德、派克、
# 抽停、鲤鱼、spod、标记、亮片、深海竿全都显示浮标钓组。这里按竿型归类：
#   cast  枪柄   -> 6  rig_SimpleJig（官服 cast 样例）
#   spin  纺车   -> 5  rig_Lure
#   jerk  抽停   -> 5  rig_Lure
#   pilkr 亮片   -> 50 rig_MarinePilker（官服样例）
#   boatr 船竿   -> 55 rig_MarineBottomClassic（海水底钓竿 Poseidon 等。
#                   以前写成 12 rig_BottomSimple，钓组图是淡水底钓的槽位，
#                   海竿的辅助钩/铅坠槽一个都不出现，配件自然装不上）
#   feeder 飞德  -> 12 rig_BottomSimple
#   picker 派克  -> 12 rig_BottomSimple
#   carp  鲤鱼   -> 24 rig_BottomHair
#   spod         -> 18 rig_BottomFeedRocket
#   mark  标记   -> 12 rig_BottomSimple
#   bolo  博洛尼亚 -> 2 rig_FloatBolognese
#   match 竞赛   -> 21 rig_FloatWaggler
#   tele  手杆   -> 1  rig_FloatSimple
_ROD_RIG_BY_PREFIX = {
    "cast": 6,
    "spin": 5,
    "jerk": 5,
    "pilkr": 50,
    "boatr": 55,
    "feeder": 12,
    "picker": 12,
    "carp": 24,
    "spod": 18,
    "mark": 12,
    "bolo": 2,
    "match": 21,
    "tele": 1,
    "surv": 1,
    "old": 5,
    "pomor": 2,
    "rouba": 2,
}
# 鱼竿 DTO 上不经过钓组组件的配件字段（用途见 read_rig）：
#   bghbekmllgp  鱼线 guid（物品类别 11，网络类型 140）
#   neangpifoka  卷线器 guid（物品类别 6，网络类型 149）
# ddbadcmdkcl 是嵌套的网络 type 159（卷线器座），属于竿身固定部件，
# 客户端从不在 17/x 里单独装/卸它。
ROD_LINK_FIELDS = {"line": "bghbekmllgp", "reel": "neangpifoka"}
ROD_SEAT_FIELD = "ddbadcmdkcl"
# 竿梢：157 的 `kjphlnnlflh`（str32）存的是**竿梢物品的 systemId**，
# 不是背包里的物品实例 guid。客户端换竿梢走 17/5
# （`bbpmdcodcee.ligapekkdgg` → main=17 sub=5，参数
# [容器枚举, 竿 guid, 竿梢 systemId]），由
# `RUIDetailQuivertipsTableItemView` 点击列表项触发；成功回调只弹提示，
# 界面靠 800 回执里的竿元素刷新，所以服务端必须记住选择并下发。
ROD_TIP_FIELD = "kjphlnnlflh"
# 杆架（类别 79）的网络类型 11500（pphmpibfgea），以及它自带的
# 咬钩信号器配置数组元素类型 11502（cmdhipmffij）。见
# `apply_rod_pod_alarms` 与 data/rod_pod_alarms.json。
ROD_POD_TYPE = 11500
ROD_POD_ALARM_TYPE = 11502
ROD_POD_CLASS = 79
_RIG_TABLE: dict | None = None
_RIG_MOUNTS: dict | None = None
_RIG_MOUNTS_MTIME: float = 0.0
_RIG_BAIT_SLOTS: dict | None = None
_RIG_BAIT_SLOTS_MTIME: float = 0.0
_ROD_POD_ALARMS: dict | None = None
_ROD_POD_ALARMS_MTIME: float = 0.0


def _rig_table() -> dict:
    global _RIG_TABLE
    if _RIG_TABLE is None:
        try:
            _RIG_TABLE = json.load(
                open(os.path.join(DATA_DIR, "rod_rigs.json"), encoding="utf-8"))
        except OSError:
            _RIG_TABLE = {"slots": {}, "rig_names": {}, "rods": {}}
    return _RIG_TABLE


def _rod_pod_alarms() -> dict:
    """data/rod_pod_alarms.json（热重载）：杆架信号器默认配置。

    结构::

        {"_comment": "...",
         "default": {"count": 3, "enabled": true, "kind": 1,
                     "model": 1, "sensitivity": 1.0},
         "by_item": {"rod_pod_02": {"count": 2}}}

    ``count`` 是杆架自带的信号器个数（RDIII 三个杆槽 = 3）；
    ``kind`` 对应客户端 jhodhbkgjgh（信号器类型），``model`` 对应
    hjelifnjgdc（型号/材质索引），``sensitivity`` 是 0~1 的灵敏度。
    缺文件时返回空表（行为退回旧逻辑，不补数组）。
    """
    global _ROD_POD_ALARMS, _ROD_POD_ALARMS_MTIME
    path = os.path.join(DATA_DIR, "rod_pod_alarms.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _ROD_POD_ALARMS = _ROD_POD_ALARMS or {}
        return _ROD_POD_ALARMS
    if _ROD_POD_ALARMS is None or mtime != _ROD_POD_ALARMS_MTIME:
        try:
            _ROD_POD_ALARMS = json.load(open(path, encoding="utf-8"))
            _ROD_POD_ALARMS_MTIME = mtime
        except (OSError, ValueError):
            _ROD_POD_ALARMS = _ROD_POD_ALARMS or {}
    return _ROD_POD_ALARMS


def _rig_mounts() -> dict:
    """data/rig_mounts.json（热重载，调完 HSV 不用重启服务端）。

    结构见文件头部 _comment：``types`` 是全量钓组类型名，
    ``mount_flags`` 是 21 个安装方式位，``rigs`` 是每种钓组的
    ``{default, mask, source}``。缺文件时返回空表（行为退回旧逻辑）。
    """
    global _RIG_MOUNTS, _RIG_MOUNTS_MTIME
    path = os.path.join(DATA_DIR, "rig_mounts.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _RIG_MOUNTS = _RIG_MOUNTS or {}
        return _RIG_MOUNTS
    if _RIG_MOUNTS is None or mtime != _RIG_MOUNTS_MTIME:
        try:
            _RIG_MOUNTS = json.load(open(path, encoding="utf-8"))
            _RIG_MOUNTS_MTIME = mtime
        except (OSError, ValueError):
            _RIG_MOUNTS = _RIG_MOUNTS or {}
    return _RIG_MOUNTS


def rig_slot(item_class: int) -> int:
    """物品类别在钓组图上的槽位（官服统计；未知类别回退到鱼饵位 350）。"""
    return int(_rig_table()["slots"].get(str(int(item_class)), 350))


def rig_class_for_slot(slot: int) -> int | None:
    """槽位反查物品类别（客户端 17/2 只给槽位、不给类别时兜底）。"""
    for cls, pos in _rig_table()["slots"].items():
        if int(pos) == int(slot):
            return int(cls)
    return None


def rig_name(rig_type: int) -> str | None:
    """钓组类型枚举 -> 类型名（rig_Lure 等）。

    优先用 rig_mounts.json 的 ``types``（全量 43 个，来自客户端
    `effjdeblglh.mpifcejjbmc` 的 switch），它比 rod_rigs.json 的
    ``rig_names``（官服抓包只出现 13 个）完整。
    """
    hit = (_rig_mounts().get("types") or {}).get(str(int(rig_type)))
    if hit:
        return str(hit)
    return _rig_table()["rig_names"].get(str(int(rig_type)))


def _rig_bait_slots() -> dict:
    """data/rig_bait_slots.json（热重载）：每种钓组类型下客户端不显示的饵槽。

    客户端切换钓组类型后按新类型的 prefab 重建钓组面板，旧类型残留在
    `rod_rigs.comps` 里的槽位不会出现在 UI 上。结构见文件 `_comment`：
    ``types`` 是逐类型表，``groups`` 按类型分组兜底，``default`` 给其余
    类型。缺文件时返回空表（行为退回旧逻辑：所有槽位都可见）。
    """
    global _RIG_BAIT_SLOTS, _RIG_BAIT_SLOTS_MTIME
    path = os.path.join(DATA_DIR, "rig_bait_slots.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _RIG_BAIT_SLOTS = _RIG_BAIT_SLOTS or {}
        return _RIG_BAIT_SLOTS
    if _RIG_BAIT_SLOTS is None or mtime != _RIG_BAIT_SLOTS_MTIME:
        try:
            _RIG_BAIT_SLOTS = json.load(open(path, encoding="utf-8"))
            _RIG_BAIT_SLOTS_MTIME = mtime
        except (OSError, ValueError):
            _RIG_BAIT_SLOTS = _RIG_BAIT_SLOTS or {}
    return _RIG_BAIT_SLOTS


def rig_hidden_bait_slots(rig_type: int) -> frozenset[int]:
    """该钓组类型下客户端不显示的饵槽（空集合表示全部可见）。"""
    table = _rig_bait_slots()
    hidden: object = None
    types = table.get("types") or {}
    if str(int(rig_type)) in types:
        hidden = types[str(int(rig_type))]
    else:
        groups = table.get("groups") or {}
        for name, group in groups.items():
            if name == "default" or not isinstance(group, dict):
                continue
            if int(rig_type) in (group.get("rigs") or []):
                hidden = group.get("hidden_slots")
                break
        else:
            default = groups.get("default") or {}
            hidden = default.get("hidden_slots") if isinstance(default, dict) else None
    if not isinstance(hidden, list):
        return frozenset()
    out = set()
    for slot in hidden:
        try:
            out.add(int(slot))
        except (TypeError, ValueError):
            continue
    return frozenset(out)


def bait_slot_visible(rig_type: int, slot: int) -> bool:
    """该槽位在当前钓组类型下是否可见（发鱼/扣饵只能碰可见槽）。

    未知钓组类型（0 / 解析失败）返回 True，保持旧行为，避免把正常钓组
    的饵误判成隐藏槽。
    """
    try:
        rig_type = int(rig_type)
        slot = int(slot)
    except (TypeError, ValueError):
        return True
    if rig_type <= 0:
        return True
    return slot not in rig_hidden_bait_slots(rig_type)


def rig_mount_def(rig_type: int) -> dict | None:
    """该钓组类型的鱼饵安装方式配置 {default, mask, source}，没有返回 None。"""
    hit = (_rig_mounts().get("rigs") or {}).get(str(int(rig_type)))
    if not isinstance(hit, dict):
        return None
    try:
        return {
            "default": int(hit.get("default") or 0),
            "mask": int(hit.get("mask") or 0),
            "source": hit.get("source"),
        }
    except (TypeError, ValueError):
        return None


def mount_allowed(rig_type: int, mount: int) -> bool:
    """安装方式是否属于该钓组允许的位集合。

    没有配置的钓组类型一律拒绝（旧行为：客户端本来也不会发 17/6）。
    掩码里每一位是一个独立的安装方式，值不是序号而是位值，所以判断
    必须是 ``mount & mask == mount``（单个 bit 时等价于包含）。
    """
    info = rig_mount_def(rig_type)
    if info is None:
        return False
    mask = int(info.get("mask") or 0)
    return bool(mount) and (int(mount) & mask) == int(mount)


def rig_default(def_index: int) -> dict | None:
    """该竿型号的出厂钓组 {type, name, comps:[[类别, 槽位], …]}。"""
    hit = _rig_table()["rods"].get(str(int(def_index)))
    if not hit:
        return None
    return {
        "type": int(hit.get("type") or 0),
        "name": hit.get("name"),
        "comps": [[int(c), int(p)] for c, p in hit.get("comps") or []],
    }


def rig_default_for(system_id: str, def_index: int | None = None) -> dict | None:
    """出厂钓组：官服型号表优先，否则按竿型前缀归类。

    骨架样例可能来自完全不同玩法的竿（最短的官服鱼竿是手杆），直接照抄
    它的 rig 会让枪柄/飞德/鲤鱼等竿全部显示浮标钓组。
    """
    if def_index is not None:
        hit = rig_default(def_index)
        if hit and hit.get("type"):
            return hit
    pre = system_id.split("_", 1)[0].lower()
    rid = _ROD_RIG_BY_PREFIX.get(pre)
    if rid is None:
        return None
    return {"type": int(rid), "name": rig_name(rid), "comps": []}


_ROD_TIPS: dict[str, str] | None = None
_ROD_TIPS_MTIME: float = 0.0


def rod_tip(system_id: str) -> str | None:
    """该鱼竿的出厂竿梢（Quiver Tip，类别 56）systemId。

    飞德/派克竿 DTO 的 `kjphlnnlflh` 就是竿梢的 systemId（官服 4/5 里
    所有 feeder 竿都有值，手杆/枪柄/纺车为 null）。骨架取的是手杆时该
    字段为空，客户端详情页就没有竿梢；号码来自 data/rod_tips.json。
    按 mtime 热重载。
    """
    global _ROD_TIPS, _ROD_TIPS_MTIME
    path = os.path.join(DATA_DIR, "rod_tips.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return (_ROD_TIPS or {}).get(system_id)
    if _ROD_TIPS is None or mtime != _ROD_TIPS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _ROD_TIPS = {str(k): str(v) for k, v in (raw.get("tips") or {}).items()}
            _ROD_TIPS_MTIME = mtime
        except (OSError, ValueError):
            _ROD_TIPS = _ROD_TIPS or {}
    return _ROD_TIPS.get(system_id)


def _rod_fields() -> tuple[object, str | None, str | None, int | None]:
    """返回 (布局, 鱼竿的钓组字段名, 钓组的组件数组字段名, 组件元素类型)。"""
    lay = layouts()
    layout = lay.get(ROD_TYPE)
    if layout is None:
        return lay, None, None, None
    rig_field = None
    for f in layout["fields"]:
        if f["ctype"] == RIG_OBJECT_CTYPE:
            rig_field = f["name"]
            break
    rig_tid = lay.class_to_type.get(RIG_OBJECT_CTYPE)
    comps_field = None
    comp_tid = RIG_COMP_TYPE
    rig_layout = lay.get(rig_tid) if rig_tid is not None else None
    if rig_layout is not None:
        for f in rig_layout["fields"]:
            if f["ctype"] == RIG_COMP_CTYPE:
                comps_field = f["name"]
                comp_tid = lay.class_to_type.get(f["ctype"][:-2], RIG_COMP_TYPE)
                break
    return lay, rig_field, comps_field, comp_tid


def is_rod(element: bytes) -> bool:
    return (len(element) >= 5 and element[0] == 0x01
            and struct.unpack_from("<I", element, 1)[0] == ROD_TYPE)


# Native effjdeblglh sends these DTO153 scalars via 17/12..15.
# f27730 -> +0x18, f19320 -> +0x44, f1d2a0 -> +0x28, f0f8a0 -> +0x2c.
# Reel restoration f85010 reads +0x28/+0x2c into friction/retrieve speed.
RIG_SETTING_FIELDS = ("cjdcmkigbce", "emcfgollbac", "cneblbfjidi", "mbkplnbfajf")


def read_rig(element: bytes) -> dict | None:
    """从 157 元素里读出钓组状态。

    返回 {type, name, comps:[[类别, guid, 槽位], …], line, reel, tip}：
    * ``line`` 鱼线 guid（字段 `bghbekmllgp`，物品类别 11）
    * ``reel`` 卷线器 guid（字段 `neangpifoka`，类别 6）
    * ``tip`` 竿梢 systemId（字段 `kjphlnnlflh`，类别 56）

    线/轮都不在钓组组件数组里，而是 157 自己的字段；客户端点它们
    右侧的 × 走 17/3（类别 6 / 11），服务端必须单独记。竿梢走 17/5。
    """
    lay, rig_field, comps_field, comp_tid = _rod_fields()
    if lay is None or comps_field is None or not is_rod(element):
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, ROD_TYPE, element, 5)
    except Exception:  # noqa: BLE001
        return None
    rig = fields.get(rig_field)
    if not isinstance(rig, dict):
        return None
    rf = rig.get("fields") or {}
    out = {
        "type": int(rf.get(RIG_TYPE_FIELD) or 0),
        "name": rf.get(RIG_NAME_FIELD),
        "comps": [],
        "line": None,
        "reel": None,
        "tip": None,
        "mount": None,
        "settings": {key: rf[key] for key in RIG_SETTING_FIELDS if type(rf.get(key)) is int},
    }
    mount = rf.get(RIG_MOUNT_FIELD)
    if isinstance(mount, int) and mount > 0:
        out["mount"] = int(mount)
    for key, fname in ROD_LINK_FIELDS.items():
        value = fields.get(fname)
        out[key] = bytes(value) if isinstance(value, (bytes, bytearray)) else None
    tip = fields.get(ROD_TIP_FIELD)
    if isinstance(tip, str) and tip:
        out["tip"] = tip
    arr = rf.get(comps_field)
    if isinstance(arr, dict):
        for item in arr.get("items") or []:
            if not isinstance(item, dict):
                continue
            f = item.get("fields") or {}
            guid = f.get("jgobhijiihn")
            if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
                continue
            out["comps"].append([
                int(f.get(RIG_TYPE_FIELD) or 0),
                bytes(guid),
                int(f.get("opbohcdkhlo") or 0),
            ])
    return out


def apply_rig(element: bytes, state: dict) -> bytes | None:
    """把钓组状态写回 157 元素：类型名/类型枚举/组件数组/线/轮/竿梢。

    已记录的操作设置写回 DTO153；未记录的字段保留原元素默认值。
    返回 None 表示元素不是鱼竿或无法解析。
    """
    lay, rig_field, comps_field, comp_tid = _rod_fields()
    if lay is None or comps_field is None or not is_rod(element):
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, ROD_TYPE, element, 5)
    except Exception:  # noqa: BLE001
        return None
    fields.pop("_off", None)
    rig = fields.get(rig_field)
    if not isinstance(rig, dict):
        return None
    rf = rig.setdefault("fields", {})
    rf.pop("_off", None)
    if state.get("type") is not None:
        rf[RIG_TYPE_FIELD] = int(state["type"])
    if state.get("name"):
        rf[RIG_NAME_FIELD] = str(state["name"])
    for key, value in (state.get("settings") or {}).items():
        if key in RIG_SETTING_FIELDS and type(value) is int:
            rf[key] = value
    # 鱼饵安装方式（当前选中 + 允许掩码）。客户端 UI 的列表完全由这里的
    # 掩码决定，骨架来自手杆（rig_FloatSimple）时两个字段都是 0，鲤鱼系
    # 钓组就会「无法选择安装方式、也无法装饵」。所以只要该钓组类型在
    # rig_mounts.json 里有配置，就必须覆盖骨架值。
    rig_type = state.get("type")
    mount_def = rig_mount_def(int(rig_type)) if rig_type is not None else None
    if mount_def is not None:
        mask = int(mount_def.get("mask") or 0)
        mount = state.get("mount")
        if (not isinstance(mount, int) or mount <= 0
                or (int(mount) & mask) != int(mount)):
            # 玩家还没选过（或旧记录里的值不在该钓组允许集合里）时用该
            # 钓组的默认安装方式，保证「当前值一定在列表里」。
            mount = int(mount_def.get("default") or 0)
        rf[RIG_MOUNT_FIELD] = int(mount)
        rf[RIG_MOUNT_MASK_FIELD] = mask
    # 线/卷线器：state 里出现该键就整体覆盖（None = 卸下）。
    for key, fname in ROD_LINK_FIELDS.items():
        if key in state:
            value = state[key]
            fields[fname] = bytes(value) if isinstance(value, (bytes, bytearray)) else None
    # 竿梢：只有服务端记录过玩家选择才覆盖；没有记录时保留元素的出厂
    # 竿梢（build_element 按 data/rod_tips.json 填的那个）。竿梢不是可
    # 卸下的配件，None 不能当“清空”用，否则飞德/派克竿会丢掉出厂竿梢。
    tip = state.get("tip")
    if isinstance(tip, str) and tip:
        fields[ROD_TIP_FIELD] = tip
    arr = rf.get(comps_field)
    if not isinstance(arr, dict):
        arr = {"name": "81", "items": []}
        rf[comps_field] = arr
    arr.pop("_off", None)
    items = []
    for comp in state.get("comps") or []:
        cls, guid, pos = comp
        if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
            continue
        # 组件类别字段在 152 里是 u8，客户端也只接受 0..255；越界值必须
        # 丢弃，否则 to_bytes 抛异常会把整条连接打断（RC4 流错位）。
        if not 0 <= int(cls) <= 0xFF:
            continue
        items.append({
            "type": comp_tid,
            "fields": {
                "opbohcdkhlo": int(pos),
                "jgobhijiihn": bytes(guid),
                RIG_TYPE_FIELD: int(cls),
            },
        })
    # 组件数组必须按槽位升序下发（官服 4/22 实测：47→13→57→29→58 对应
    # 槽位 100→150→175→200→450）。客户端 `gkghkfcgaic` 按这个数组的
    # 类别顺序逐环建链，顺序乱了铅芯线（57，最后装的）会被挂到链尾，
    # 表现成钓组上拖出一条很长的线。同槽位保持稳定顺序（鱼饵 350/351）。
    items.sort(key=lambda it: it["fields"]["opbohcdkhlo"])
    arr["items"] = items
    # 编码异常（字段值超出布局宽度等）不能把整条连接打断：异常会让响应
    # 发不出去、RC4 流错位，客户端从此每帧都解不开。这里退化成“不带
    # 钓组”的元素，宁可配件状态不生效也不能踢掉玩家。
    try:
        body = dtomodel.encode_body(lay, ROD_TYPE, fields)
    except Exception:  # noqa: BLE001
        return None
    return b"\x01" + struct.pack("<I", ROD_TYPE) + body


def rig_guids(state: dict | None) -> set[bytes]:
    """钓组状态里所有配件 guid（线、卷线器、组件数组）。"""
    out: set[bytes] = set()
    if not state:
        return out
    for key in ("line", "reel"):
        value = state.get(key)
        if isinstance(value, (bytes, bytearray)) and len(value) == 16:
            out.add(bytes(value))
    for comp in state.get("comps") or []:
        if len(comp) != 3:
            continue
        guid = comp[1]
        if isinstance(guid, (bytes, bytearray)) and len(guid) == 16:
            out.add(bytes(guid))
    return out


def set_parent(element: bytes, parent_guid: bytes | None,
               touch: bool = True) -> bytes | None:
    """把物品元素的 `odflendafcg`（父物品）设为 parent_guid 并刷新修改时间。

    官服 4/5 里装在竿上的配件（线 140 / 卷线器 149 / 拟饵 141）该字段
    就是竿 guid；17/2 回执也会带一份 odflendafcg=竿 的配件元素。客户端
    `eegjkjenhoe.ppcleebjjpk` 只有在**新元素的 adhajflcpcd 大于已有对象**
    时才用新数据覆盖旧对象，所以推送/回执里的元素必须刷新这个时间戳，
    否则同 guid 的 4/22 推送会被静默丢弃（表现为“要重新登录才看得到”）。
    """
    lay = layouts()
    if len(element) < 5 or element[0] != 0x01:
        return None
    tid = struct.unpack_from("<I", element, 1)[0]
    layout = lay.get(tid)
    if layout is None:
        return None
    names = {f["name"] for f in layout["fields"]}
    if "odflendafcg" not in names and not touch:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
        if "odflendafcg" in names:
            fields["odflendafcg"] = (
                bytes(parent_guid) if isinstance(parent_guid, (bytes, bytearray))
                and len(parent_guid) == 16 else None)
        if touch:
            fields[dtomodel.FIELD_TICKS] = _now_ticks()
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return None
    return b"\x01" + struct.pack("<I", tid) + body


def set_clothing_equipped(element: bytes, equipped: bool,
                          touch: bool = False) -> bytes | None:
    """Set the native clothing owner marker without removing backpack ownership."""
    if not isinstance(element, bytes) or len(element) < 5 or element[0] != 1:
        return None
    tid = struct.unpack_from("<I", element, 1)[0]
    lay = layouts()
    if lay.get(tid) is None:
        return None
    try:
        fields, end = dtomodel.decode_body(lay, tid, element, 5)
        sid = def_index_map().get(fields.get(dtomodel.FIELD_DEF))
        info = item_definition(sid) if sid is not None else None
        if (end != len(element) or info is None or info[1] not in CLOTHING_CLASSES
                or class_type(info[1]) != tid):
            return None
        fields.pop("_off", None)
        fields["odflendafcg"] = CLOTHING_BODY_GUID if equipped else None
        fields[dtomodel.FIELD_CONTAINER] = dtomodel.CONTAINER_BACKPACK
        if touch:
            fields[dtomodel.FIELD_TICKS] = max(
                _now_ticks(), int(fields.get(dtomodel.FIELD_TICKS) or 0) + 1)
        return b"\x01" + struct.pack("<I", tid) + dtomodel.encode_body(lay, tid, fields)
    except (dtomodel.DecodeError, ValueError, TypeError, KeyError, struct.error):
        return None


def touch_element(element: bytes) -> bytes | None:
    """只刷新物品元素的修改时间（`adhajflcpcd`），供在线刷新使用。"""
    return set_parent(element, None, touch=True)


def _bump_ticks(lay, tid: int, fields: dict) -> None:
    layout = lay.get(tid)
    if layout is None:
        return
    now = _now_ticks()
    for f in layout["fields"]:
        name = f["name"]
        value = fields.get(name)
        if name == dtomodel.FIELD_TICKS:
            fields[name] = now
        elif isinstance(value, dict) and "type" in value:
            _bump_ticks(lay, value["type"], value.setdefault("fields", {}))
        elif isinstance(value, dict) and "items" in value:
            for item in value["items"]:
                if isinstance(item, dict) and "type" in item:
                    _bump_ticks(lay, item["type"], item.setdefault("fields", {}))


def touch_element_deep(element: bytes) -> bytes | None:
    """递归刷新元素里**所有**对象（含嵌套子件）的修改时间。

    客户端 `eegjkjenhoe.ppcleebjjpk` 只在元素的 `adhajflcpcd` 大于本地
    对象时才用新数据覆盖。在线改耐久/维修后如果只刷新顶层，嵌套子件
    （竿坯/手柄/导环、线杯/齿轮/轴承…）的损耗不会更新——实测 4/22 推了
    两次，背包详情里仍是 0%。
    """
    lay = layouts()
    if len(element) < 5 or element[0] != 0x01:
        return None
    tid = struct.unpack_from("<I", element, 1)[0]
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
        _bump_ticks(lay, tid, fields)
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return None
    return b"\x01" + struct.pack("<I", tid) + body


# 这些类别用任何已知网络类型推送都会让客户端背包永久卡「正在下载」，
# 且 Player.log 不报异常（实测：fish_board_m_03 类别 71、ny_2024_extra_cup
# 类别 72、spinning_book 类别 80；它们都是奖章/奖品/书籍这类收藏品，
# 卡片渲染依赖定义之外的专用数据，而官服 4/5 里从未出现过这些类别，
# 没有可参考的 DTO 样例）。购买时跳过 4/22 推送，避免把整个背包搞卡死。
UNSAFE_CLASSES = frozenset({71, 72, 80})
# 类别71只有附带真实来源鱼的制作实例可用13001；普通零售仍拒绝。
SPECIMEN_CLASS = 71
SPECIMEN_TYPE = 13001

# 类别 39 = 船票（网络类型 162 = ckdficiaaji，见 item_class_types.json）。
# 反编译客户端 BoatWatchDog / jfnimfgkepk 确认票的租用状态就存在这两个字段：
#   `knpoijanngk`(+0x7c) 已激活标志，false 时 `pioghgjeelp` 直接返回 0（无票）；
#   `oieepfcgjgn`(+0x78) 过期基准时间戳，配合定义表里的票时长算剩余分钟
#   （`eggndfflngi`：剩余 <= 0 即过期）。
# 本地服务端不做租船计时，统一按"长期有效"下发，玩家按 E 直接上船。
TICKET_CLASS = 39
TICKET_NET_TYPE = 162
TICKET_ACTIVE_FIELD = "knpoijanngk"
TICKET_EXPIRES_FIELD = "oieepfcgjgn"
# 票的有效期（秒）。int32 存 Unix 秒，取 5 年避开 2038 上限。
TICKET_VALID_SECONDS = 5 * 365 * 86400


def _ticket_expires() -> int:
    return int(time.time()) + TICKET_VALID_SECONDS


# 物品 `hgaijieklek`（+0x10）低位的运行时标志：
#   0x400 / 0x800 = 常规标记位（同类别物品大体一致，照抄骨架）；
#   0x80 = **耐久耗尽 / 已损坏**。官服 4/5 里只有 cond2==0 的消耗品
#   （例如用完的荧光棒）带这一位。骨架样例如果恰好是损坏品，照抄会让
#   刚买的物品一进背包就显示“已损坏、不可以使用”——荧光棒/荧光管的
#   全部官服骨架都是 cond2=0 的耗尽品，正是这个原因。
KIND_FLAG_MASK = 0x400 | 0x800
KIND_BROKEN_FLAG = 0x80

# 类别 17（拟饵）。官服完整 4/5 里 514 件拟饵中，硬饵（spinnerbaits/plug/
# crank/jerkbait/pilker 等）全部带一个 gpoaffnjbdo 数组，元素是 type 131
# 三本钩子（def 15563~15708 的 triple_*）；软饵（softplastic 102 件）则
# 全部没有钩子。用类型样例造硬饵会得到一个 68 字节的无钩元素，客户端
# 认为拟饵没有钩子：装上竿后无法抛竿，详情页的钩子槽也点不动。
LURE_CLASS = 17

# 类别 46（干混合 / 做好的混合诱饵，feed_dry / feedcompleted）的网络类型。
# 这类 DTO 带三个成分数组：
#   ahmhnldnemm lenbligbndi[]  基础料，元素只有 cemjmlpafmc（systemId）
#   nlmfdpmklgd hpnbeddmloc[]  添加剂，元素 ciljlnhcknb + cemjmlpafmc
#   jafbhfcbeah bmmmppphipf[]  增香剂，元素只有 cemjmlpafmc
# 官服样例里是别的玩家的配方，直接沿用会让做出来的饵料显示错误成分。
FEED_CLASS = 46
FEED_TYPE = 120
# 混合饵料一组 60 份（制作一次正好一组；官服背包里同 guid 最多 60）。
FEED_STACK = 60
# 类别 30（PVA 棒，pva_stick_s/m/l）的网络类型。它的 mhkoidjngdb 字段里
# 嵌着一个完整的 type 120 饵料对象（棒里装的混合饵料），外层还有质量、
# 名称和数量；_clear_nested 默认会把这个嵌套对象清掉，需要按配方重建。
PVA_STICK_CLASS = 30
PVA_STICK_TYPE = 145
# 类别 61（PVA 水溶网 pvas_p5/p10/p15/p25、b5/b10/b15/b25）。官服 4/5
# 没有样例，但客户端 RUIObjectCell 渲染该类别的物品时会 cast 到
# `mdagojpmfba`（网络类型 3103）。试推 120/100/12008 会分别报
# “Unable to cast alnkhghngmm/fhnkampepof/nbbafldmffa to mdagojpmfba”，
# 制作结算界面的“确定”按钮也会因此点不动。
# 3103 的字段：ienkclmalof（型号）、coaedglnojk（作者/名称）、
# ejgaamlipgc（数量，充当数量字段）、ijbjficbhog（单袋质量）、
# phoglfnffah（自定义名）+ 物品基类字段。
PVA_NET_CLASS = 61
PVA_NET_TYPE = 3103
# 制作一次产出“一组 60 个”、并按 60 分堆的类别（配好的饵料 / PVA 棒）。
# PVA 水溶网（61）的 DTO 没有数量字段，客户端按独立实例处理，不走分堆。
GROUPED_CLASSES = (FEED_CLASS, PVA_STICK_CLASS)
# 钩子槽位数（官服完整 4/5 统计）：
#   plug/crankbaits/monojig = 2 个同型号三本钩（前后槽）
#   spinnerbaits/pilkerlures = 1 个
#   软饵（softplastic/color/fire/okt/p/shr）= 0 个
# 缺钩子时客户端认为拟饵不完整：装上竿后不能抛竿，详情页的钩子槽点不动。
LURE_HOOKS_2 = frozenset({
    "plug", "jerkbaits", "crankbaits", "crank", "topwater", "popper",
    "poppers", "wobbler", "monojig", "hjig", "jhead",
})
# 不需要三本钩的前缀（软饵 / 颜色测试饵）。
SOFT_LURE_PREFIXES = frozenset({"softplastic", "color", "fire", "okt", "p", "shr"})
_LURE_HOOK_SAMPLES: dict[int, bytes | None] = {}

_LURE_HOOK_DEFAULTS: dict[str, list[str]] | None = None
_LURE_NO_HOOKS: frozenset[str] = frozenset()
_LURE_HOOK_DEFAULTS_MTIME: float = 0.0


def _lure_hook_defaults() -> dict[str, list[str]]:
    """拟饵 -> 出厂三本钩 systemId 列表（按槽位顺序）。

    数据来自客户端静态物品定义对象 +0x88 的默认组件数组
    （`tools/dump_lure_hooks.py` 导出到 data/lure_hooks.json）。官服 4/5
    的抓包样本只覆盖部分型号，这里才是每件商品真实的出厂钩，商店详情页
    的“组件”一栏读的也是同一份数据。按 mtime 热重载。
    """
    global _LURE_HOOK_DEFAULTS, _LURE_NO_HOOKS, _LURE_HOOK_DEFAULTS_MTIME
    path = os.path.join(DATA_DIR, "lure_hooks.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return _LURE_HOOK_DEFAULTS or {}
    if _LURE_HOOK_DEFAULTS is None or mtime != _LURE_HOOK_DEFAULTS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _LURE_HOOK_DEFAULTS = {
                # 出厂钩不都叫 triple_*：Gummi Makk 系列是 gmhook_*，所以
                # 不过滤名字，dump 端已按定义类别 12（钩子）筛选。
                sid: [str(h) for h in hooks]
                for sid, hooks in (raw.get("items") or {}).items()
            }
            # 表里明确“无钩”的拟饵（软饵/软虫等 1306 个）：不能退回按前缀
            # 猜槽位数，否则会给本该无钩的拟饵凭空加一个三本钩。
            _LURE_NO_HOOKS = frozenset(raw.get("no_hooks") or ())
            _LURE_HOOK_DEFAULTS_MTIME = mtime
        except (OSError, ValueError):
            _LURE_HOOK_DEFAULTS = _LURE_HOOK_DEFAULTS or {}
    return _LURE_HOOK_DEFAULTS or {}


def default_lure_hooks(system_id: str) -> list[str] | None:
    """该拟饵的出厂钩 systemId 列表。

    空列表 = 客户端定义明确无钩；None = 表里没有该商品（退回前缀规则）。
    """
    defaults = _lure_hook_defaults()
    if system_id in defaults:
        return defaults[system_id]
    if system_id in _LURE_NO_HOOKS:
        return []
    return None


def _lure_hook_count(system_id: str) -> int:
    # An explicit empty definition is authoritative; only unknown models use
    # the historical prefix fallback.
    defaults = default_lure_hooks(system_id)
    if defaults is not None:
        return len(defaults)
    pre = system_id.split("_", 1)[0].lower()
    if pre in SOFT_LURE_PREFIXES:
        return 0
    return 2 if pre in LURE_HOOKS_2 else 1


def _lure_hook_children(fields: dict) -> list[dict]:
    arr = fields.get("gpoaffnjbdo")
    if not isinstance(arr, dict):
        return []
    return [
        item for item in (arr.get("items") or [])
        if isinstance(item, dict) and item.get("fields", {}).get(dtomodel.FIELD_DEF) is not None
    ]


def _lure_has_hook(element: bytes, count: int) -> bool:
    """判断一个 141 元素里是否带指定数量的真钩子子物品。

    官服 4/5 里有 74 字节的样例数组只含 null 元素，必须要求子物品
    带定义下标，否则会把它当成「有钩子」而选错骨架。
    """
    if len(element) < 6:
        return False
    try:
        tid = struct.unpack_from("<I", element, 1)[0]
        fields, _ = dtomodel.decode_body(layouts(), tid, element, 5)
    except Exception:  # noqa: BLE001
        return False
    return len(_lure_hook_children(fields)) >= count >= 1


def _lure_hook_sample(count: int) -> bytes | None:
    """取最短的「官方拟饵 + ``count`` 个三本钩」样例作为骨架。

    只从 top_by_def（4/4 顶层物品的官服原始元素）里找，避免把嵌套件当
    骨架。钩子的 def 是官服默认三本钩（15621 = triple_20669），客户端
    详情页会把它显示成拟饵的默认钩子。
    """
    if count in _LURE_HOOK_SAMPLES:
        return _LURE_HOOK_SAMPLES[count]
    lure_type = class_type(LURE_CLASS)
    if lure_type is None:
        return None
    best: bytes | None = None
    for element in _samples()["top_by_def"].values():
        if len(element) < 6 or struct.unpack_from("<I", element, 1)[0] != lure_type:
            continue
        if best is not None and len(element) >= len(best):
            continue
        if _lure_has_hook(element, count):
            best = element
    _LURE_HOOK_SAMPLES[count] = best
    return best


def _lure_hook_guid(lure_guid: bytes, slot: int) -> bytes:
    """出厂钩的确定性 guid：同一件拟饵的同一个槽每次构造都一致。

    客户端换钩请求里带的是它当前持有的钩子 guid（15/2 卸钩），服务端
    只有用派生值才能反查到槽位。
    """
    return uuid.uuid5(uuid.NAMESPACE_OID, lure_guid.hex() + f"/lurehook/{slot}").bytes


def _hook_nominal_strength(fields: dict) -> float | None:
    """钩子元素按定义下标查标称强度（kg）。"""
    def_index = int(fields.get(dtomodel.FIELD_DEF) or 0)
    sid = def_index_map().get(def_index)
    return strength_of(sid or "")


def lure_hooks_in_element(element: bytes | None) -> list[dict]:
    """拟饵元素里的钩子槽：[{"slot", "guid", "kg"}]（空槽跳过）。

    断裂判定用：拟饵的三本钩嵌套在 `gpoaffnjbdo` 数组里，不在 rigs 的
    组件表中，只能从元素内部读。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return []
    lay = layouts()
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None or class_type(LURE_CLASS) != tid:
        return []
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return []
    arr = fields.get("gpoaffnjbdo")
    if not isinstance(arr, dict):
        return []
    out: list[dict] = []
    for slot, item in enumerate(arr.get("items") or []):
        if not isinstance(item, dict):
            continue
        sub = item.get("fields") or {}
        guid = sub.get(dtomodel.FIELD_GUID)
        if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
            continue
        if bytes(guid) == b"\x00" * 16:
            continue
        # 优先用标称强度：模板拟饵的元素直接来自官服抓包，钩子里是原主人
        # 那根钩的当前值，不能拿来做断裂阈值。
        kg = _hook_nominal_strength(sub)
        if kg is None:
            raw = sub.get(FIELD_STRENGTH)
            kg = float(raw) if isinstance(raw, (int, float)) else None
        if kg is None or kg <= 0:
            continue
        out.append({"slot": slot, "guid": bytes(guid), "kg": float(kg)})
    return out


def _apply_lure_hooks(lay, fields: dict, lure_guid: bytes,
                      hooks: list[tuple[int, bytes, str]] | None,
                      system_id: str | None = None) -> None:
    """把拟饵的钩子数组定稿：换成该商品的出厂钩型号、固定出厂钩 guid，
    再按玩家换钩记录覆盖/卸空。

    骨架元素来自官服某个拟饵样本，它自带的钩子型号属于那个样本
    （以前所有双钩拟饵都显示 triple_20382 = TRPL-11 S3/0），而客户端
    按**定义表** +0x88 渲染商店组件与卡片参数。这里按
    data/lure_hooks.json 把每个槽的 `iofbjlaadfg` 换成本商品的出厂钩。

    卸空的槽必须保留**数组位置**（元素写 None），官服「有槽但空」的拟饵
    就是 `gpoaffnjbdo = {"items": [None]}`（74 字节样例）。把整个数组置
    None 会让客户端连钩子槽一起删掉，玩家就再也点不到那个槽了。
    """
    defaults = default_lure_hooks(system_id) if system_id else None
    if defaults is not None:
        # Build each actual factory part. Captured lure skeletons have at most
        # two hooks, while 82 known models need three; copying the skeleton
        # previously left those lures with no usable hook array at all.
        override = {int(slot): (guid, sid) for slot, guid, sid in (hooks or [])}
        slot_count = len(defaults)
        if not defaults:
            # Older prefix guessing let users mount owned hooks on models
            # whose native definition has no slots. Keep those saved hooks
            # visible for removal; empty historical slots must not reappear.
            slot_count = max((slot + 1 for slot, (guid, sid) in override.items()
                              if slot >= 0 and sid and isinstance(guid, bytes)
                              and len(guid) == 16), default=0)
        result = []
        for slot in range(slot_count):
            factory_sid = defaults[slot] if slot < len(defaults) else ""
            guid, sid = override.get(slot, (_lure_hook_guid(lure_guid, slot), factory_sid))
            if not sid or not isinstance(guid, bytes) or len(guid) != 16:
                result.append(None)
                continue
            element = build_element(sid, guid, count=1, keep_nested=False,
                                    container=4, favorite=False)
            element = apply_strength(element)
            if element is None:
                result.append(None)
                continue
            tid = int.from_bytes(element[1:5], "little")
            sub, _end = dtomodel.decode_body(lay, tid, element, 5)
            sub["odflendafcg"] = lure_guid
            result.append({"type": tid, "fields": sub})
        fields["gpoaffnjbdo"] = {"name": "60", "items": result}
        return
    kids = _lure_hook_children(fields)
    # Unknown definitions retain their captured skeleton and legacy overrides.
    for i, kid in enumerate(kids):
        kid["fields"][dtomodel.FIELD_GUID] = _lure_hook_guid(lure_guid, i)
        # 出厂钩的强度也要换成该型号的标称值：骨架来自官服样本，带着
        # 原主人那根钩的当前强度。断裂判定要拿它和主线/前导比较。
        kg = _hook_nominal_strength(kid["fields"])
        if kg is not None:
            kid["fields"][FIELD_STRENGTH] = float(kg)
    arr = fields.get("gpoaffnjbdo")
    if not hooks:
        return
    name = (arr.get("name") if isinstance(arr, dict) and arr.get("name") else "60")
    override = {int(slot): (guid, item) for slot, guid, item in hooks}
    count = max(len(kids), max(override) + 1, 1)
    out: list[dict | None] = []
    for i in range(count):
        if i in override:
            hook_guid, hook_item = override[i]
            if not hook_item or len(hook_guid) != 16:
                out.append(None)  # 空槽：保留位置
                continue
            element = build_element(hook_item, hook_guid, keep_nested=False, container=4)
            if element is None:
                out.append(None)
                continue
            # 玩家换上的钩子同样按标称强度下发（不然断裂判定读到的是
            # build_element 骨架里别人那根钩的值）。
            element = apply_strength(element)
            if element is None:
                out.append(None)
                continue
            tid = struct.unpack_from("<I", element, 1)[0]
            hook_fields, _ = dtomodel.decode_body(lay, tid, element, 5)
            hook_fields[dtomodel.FIELD_GUID] = hook_guid
            hook_fields["odflendafcg"] = lure_guid
            out.append({"type": tid, "fields": hook_fields})
        elif i < len(kids):
            out.append(kids[i])
        else:
            out.append(None)
    fields["gpoaffnjbdo"] = {"name": name, "items": out}


def apply_saved_lure_hooks(element: bytes,
                           hooks: list[tuple[int, bytes, str]]) -> bytes:
    """Normalize factory hooks and apply saved changes to template lures."""
    if len(element) < 5 or element[0] != 1:
        return element
    tid = struct.unpack_from("<I", element, 1)[0]
    if tid != class_type(LURE_CLASS):
        return element
    lay = layouts()
    fields, _ = dtomodel.decode_body(lay, tid, element, 5)
    guid = fields.get(dtomodel.FIELD_GUID)
    if not isinstance(guid, bytes) or len(guid) != 16:
        return element
    sid = def_index_map().get(fields.get(dtomodel.FIELD_DEF))
    _apply_lure_hooks(lay, fields, guid, hooks, system_id=sid)
    return element[:5] + dtomodel.encode_body(lay, tid, fields)


def lure_default_hook_item(system_id: str, slot: int = 0) -> str | None:
    """该拟饵指定槽位出厂钩的 systemId（卸钩时要把这个物品放回背包）。

    优先用客户端定义表里的出厂型号（data/lure_hooks.json）；表里没有的
    商品才退回官服样本骨架的钩子。
    """
    defaults = default_lure_hooks(system_id)
    if defaults:
        if 0 <= slot < len(defaults):
            return defaults[slot]
        return None
    count = _lure_hook_count(system_id)
    if not count:
        return None
    element = _lure_hook_sample(count)
    if element is None:
        return None
    try:
        tid = struct.unpack_from("<I", element, 1)[0]
        fields, _ = dtomodel.decode_body(layouts(), tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    kids = _lure_hook_children(fields)
    if not kids:
        return None
    return def_index_map().get(kids[0]["fields"].get(dtomodel.FIELD_DEF))


def class_type(item_class: int) -> int | None:
    if int(item_class) == SPECIMEN_CLASS:
        return SPECIMEN_TYPE
    if int(item_class) == PVA_NET_CLASS:
        return PVA_NET_TYPE
    return _class_types().get(int(item_class))


def supports(system_id: str, *, feed: dict | None = None) -> bool:
    info = item_definition(system_id)
    if info is None:
        return False
    if (info[1] in UNSAFE_CLASSES
            and not (info[1] == SPECIMEN_CLASS and feed and feed.get("specimen_fish"))):
        return False
    tid = class_type(info[1])
    if tid is None:
        return False
    return tid in layouts().by_type


def stackable(system_id: str) -> bool:
    """该物品能否在背包里堆叠。

    客户端按 DTO 是否带数量字段 `ljnnpokapig`（物品对象 +0x78）决定
    卡片是否显示“x N”。食品/鱼饵/饵料包等有，鱼竿/卷线器/钓钩等没有。
    可堆叠物品复用同一 guid 累加数量，客户端只会刷新卡片上的数字。

    鱼线（类别 11）和编织前导线（类别 15）虽然也有这个字段，但它是
    **长度（米）**，合并 guid 会把两条不同的线加在一起，因此不参与堆叠。
    """
    if length_based(system_id):
        return False
    # 饵鱼（`*_lf`，活饵）在客户端按独立实例处理：每条有自己的重量/状态，
    # 合成一条 count=N 客户端只显示 1 条（用户实测）。制作/购买都按 N 个 guid。
    if system_id.endswith("_lf"):
        return False
    info = item_definition(system_id)
    if info is None:
        return False
    tid = class_type(info[1])
    if tid is None:
        return False
    lay = layouts().get(tid)
    if lay is None:
        return False
    return any(f["name"] == dtomodel.FIELD_COUNT for f in lay["fields"])


def _now_ticks() -> int:
    """当前时间的 .NET DateTime.Ticks（自 0001-01-01 起的 100ns）。"""
    return int(time.time() * 10_000_000) + 621_355_968_000_000_000


def _now_filetime() -> int:
    """当前时间的 Windows FILETIME（自 1601-01-01 起的 100ns）。"""
    return int(time.time() * 10_000_000) + 116_444_736_000_000_000


def _new_guid() -> bytes:
    return uuid.uuid4().bytes


# 工作坊维修协议（21/x）的元素类型与数组名，全部来自官服抓包逐字节核对：
#   21/1 = 03 03 "144" u16 n + n×(01 <505> guid f32 状况 i32 等级 07 03 "293" 00 00)
#   21/2 = 01 <503> <物品 guid> 03 03 "143" u16 n + n×(01 <504> ...)
# 504 末尾的对象数组名是 "146"（507 ojoboopbaec[]），505 末尾的枚举数组
# 标记是 0x07（不是普通对象数组的 0x03），漏掉这两个字节客户端就解析失败。
REPAIR_LIST_TYPE = 505
REPAIR_ORDER_TYPE = 503
REPAIR_PART_TYPE = 504
REPAIR_PRICE_TYPE = 17497
# 504 末尾数组 lclolblpgmg 的元素类型（507 = ojoboopbaec，可替换的新零件）
REPAIR_REPLACE_TYPE = 507


def repair_item_element(guid: bytes, cond: float, level: int) -> bytes:
    """21/1 数组里的一个 505 元素（36 字节，与官服 21/1 抓包一致）。"""
    return (b"\x01" + struct.pack("<I", REPAIR_LIST_TYPE) + bytes(guid)
            + struct.pack("<f", float(cond)) + struct.pack("<i", int(level))
            + b"\x07\x03" + b"293" + b"\x00\x00")


def repair_replace_element(system_id: str, work_silver: int = 0,
                           work_gold: int = 0, part_silver: int = 0,
                           part_gold: int = 0, work_hours: int = 0) -> bytes:
    """507：504 里的「新零件/手工费」选项。

    字段顺序（官服 21/2 抓包 `rcs_basic_spin` 那条逐字节核对，并反编译
    `RUIRepairFooter.OnInvalidate` / `RUIRepairOrder.OnInvalidate` 确认语义）::

        str8 systemId | 17497#1{银币,金币} | 17497#2{银币,金币} | i32 工时

    * **17497#1 = 手工费**：客户端「工作 / 修理费用」行显示它（截图实测：
      给 1000 分显示 10.00 银、给 999 显示 9.99 金），所选各行相加；
    * **17497#2 = 含手工费的总价**：底部「共计」累加它，不能再加工费；
    * 两者都是 ``{i64 银币价(分), i64 金币价(百分之一金币)}``，没有库存字段——
      之前把库存塞进第二个 i64，才出现「金币 9.99 / 银币 0.01」这种乱数。

    替换件卡的材料净价为第二价格减第一价格；合计为第二价格减赎回价。
    赎回价在 504 自己的 17497 里（订单界面显示为负）。
    """
    sid = system_id.encode("ascii", "ignore")
    return (b"\x01" + struct.pack("<I", REPAIR_REPLACE_TYPE)
            + bytes((len(sid) & 0xFF,)) + sid
            + b"\x01" + struct.pack("<I", REPAIR_PRICE_TYPE)
            + struct.pack("<q", int(work_silver))
            + struct.pack("<q", int(work_gold))
            + b"\x01" + struct.pack("<I", REPAIR_PRICE_TYPE)
            + struct.pack("<q", int(part_silver))
            + struct.pack("<q", int(part_gold))
            + struct.pack("<i", int(work_hours)))


def repair_part_element(guid: bytes, cond: float, level: int,
                        silver_cents: int = 0, gold: int = 0,
                        restriction: int = 0,
                        system_id: str | None = None,
                        part_silver: int = 0, part_gold: int = 0,
                        work_cents: int = 0, work_hours: int = 0,
                        replacements: list[dict] | None = None) -> bytes:
    """21/2 数组里的一个 504 元素（官服空数组版 58 字节）。

    末尾的 17497 是 ``{i64 银币价(分), i64 金币价}``，客户端「赎买已
    安装的零件」按它显示（取负）。手工费/新零件费在 507 里，见
    `repair_replace_element`。``restriction`` 是 fopghcfbnnb：0 可更换，
    非零会显示不可维修并禁用按钮，不能把它当成 replaceable 布尔值。

    ``replacements`` 是 507 工单列表（已安装件排第一，其余为同品类替代
    型号）；客户端「选择替代品（有 N 种可选的变体）」的 N 就是它的长度。
    不给时退回单条 ``system_id`` 的老行为。
    """
    if replacements is not None:
        entries = [repair_replace_element(
            row["system_id"], int(row.get("work_silver", 0)),
            int(row.get("work_gold", 0)), int(row.get("part_silver", 0)),
            int(row.get("part_gold", 0)), int(row.get("hours", 0)))
            for row in replacements if row.get("system_id")]
        replace = (b"\x03\x03" + b"146" + struct.pack("<H", len(entries))
                   + b"".join(entries))
    elif system_id:
        replace = b"\x03\x03" + b"146" + struct.pack("<H", 1) + repair_replace_element(
            system_id, work_cents, 0, part_silver, part_gold, work_hours)
    else:
        replace = b"\x03\x03" + b"146" + b"\x00\x00"
    return (b"\x01" + struct.pack("<I", REPAIR_PART_TYPE) + bytes(guid)
            + struct.pack("<f", float(cond)) + struct.pack("<i", int(level))
            + b"\x01" + struct.pack("<I", REPAIR_PRICE_TYPE)
            + struct.pack("<q", int(silver_cents))
            + struct.pack("<q", int(gold))
            + bytes((int(restriction) & 0xFF,))
            + replace)


# ---------------------------------------------------------------------------
# 工作坊换件（21/2 的 507 候选 / 21/3 预览 / 21/4 付款）
# ---------------------------------------------------------------------------
# 只允许修复、不提供替代型号的品类（与官方工坊一致）：
#   5 = 竿尾导环。轮子本体（类别 6）不是可替换零件。
# 竿坯（36）2026-11-18 起按用户要求放开为「通用改件」：竿完好时可换成
# 工作坊杆胚（换完竿的强度按杆胚承重，见 apply_part_overrides）；断杆后
# 整根竿报废，21/2 不再给任何维修/换件候选（handlers._repair_parts）。
NO_REPLACE_CLASSES = frozenset({5})
# 竿坯品类：子元素（type 155）没有强度字段，承重写在竿根元素 nlmnpekipjc。
BLANK_CLASS = 36
# 零件没有独立商店价目时的基准价（银币）。数值沿用开源模拟器按官服样本
# 标定的口径；同一品类的不同型号暂按同一价位结算。
PART_BASE_PRICE_SILVER = {
    4: 600,   # 竿柄/手柄
    7: 845,   # 轴承
    8: 900,   # 线杯
    9: 754,   # 摩擦片
    10: 50,   # 轮油
    34: 300,  # 摇把
    52: 296,  # 齿轮
    63: 1000,  # 电机
    81: 1200,  # 发动机
}
PART_PRICE_FALLBACK_SILVER = 500
# 507 每行的固定工时（银币分）。必须与 handlers.REPAIR_WORK_CENTS 一致；
# 自定义部件的配置价是整件总价，材料价 = 总价 − 工时。
PART_WORK_CENTS = 10000

_COMPAT_PARTS: dict | None = None


def _compat_parts() -> dict:
    """轮子 systemId -> {品类: [可换型号]}，来自 data/compat_parts.json。

    数据由开源模拟器 `server_data/compat_parts.json` 提供（579 只轮子、
    12599 个出厂兼容件，按客户端定义表整理的精确兼容表）。表里没有收录的
    轮子退回「同品类 + 同命名族」前缀匹配，宁少不错。
    """
    global _COMPAT_PARTS
    if _COMPAT_PARTS is None:
        try:
            with open(os.path.join(DATA_DIR, "compat_parts.json"),
                      encoding="utf-8") as src:
                raw = json.load(src)
            _COMPAT_PARTS = {
                str(reel): {str(cat): [str(i) for i in ids]
                            for cat, ids in (by_cat or {}).items()}
                for reel, by_cat in raw.items() if isinstance(by_cat, dict)
            }
        except (OSError, ValueError, AttributeError):
            _COMPAT_PARTS = {}
    return _COMPAT_PARTS


def _family_prefix(system_id: str) -> str:
    """同命名族前缀（取到最后一个 - / _ 为止）。"""
    k = max(system_id.rfind("-"), system_id.rfind("_"))
    return system_id[:k + 1] if k >= 0 else ""


def part_price_cents(system_id: str, part_class: int) -> int:
    """一个替代件的材料价（分）。

    自定义部件（`data/custom_parts.json`）的配置价是**整件总价**（含
    工作坊工时），这里按「总价 − 工时」返回，让 507 的「新零件和材料」
    （= 工时 + 材料价）正好等于用户定的价格。
    轮油（类别 10）按 `data/reel_oils.json` 的银币价定价：不同油从
    4.9 到 318.8 银差了 65 倍，不能再套统一的 50 银品类基准价。
    其它品类仍用 `PART_BASE_PRICE_SILVER`（工作坊既有的固定材料费）。
    """
    # 延迟导入：customparts 只读 data 文件，不会与 items 成环。
    try:
        from rf4server import customparts

        total = customparts.price_cents(system_id)
        if total is not None:
            return max(0, total - PART_WORK_CENTS)
    except Exception:  # noqa: BLE001
        pass
    info = item_definition(system_id)
    cls = int(info[1]) if info is not None else int(part_class)
    if cls == 10:
        # 延迟导入：reeloil 顶部依赖 items，模块级导入会成环。
        from rf4server import reeloil

        row = reeloil.info(system_id)
        cents = int((row or {}).get("silver_cents") or 0)
        if cents > 0:
            return cents
    return int(PART_BASE_PRICE_SILVER.get(cls, PART_PRICE_FALLBACK_SILVER)) * 100


def part_gold(system_id: str, silver_cents: int) -> int:
    """507 条目的金币价。

    自定义部件按配置的整件金币价（用户按件定价，不按 100 银 = 1 金折算）；
    没有配金币价的部件（500kg 摩擦片、齿轮、电机）返回 0——客户端只要
    银币价 > 0 就不会显示「在库房没有」。这个0只用于展示，服务端必须
    通过 part_accepts_gold 拒绝该币种。其余品类沿用100银=1金的折算。
    """
    try:
        from rf4server import customparts

        if customparts.get(system_id) is not None:
            custom = customparts.price_gold(system_id)
            return max(0, int(custom or 0))
    except Exception:  # noqa: BLE001
        pass
    # 与 handlers.repair_gold 同一口径（100 银 = 1 金，四舍五入）。
    return int((int(silver_cents) + 5000) // 10000)


def part_accepts_gold(system_id: str) -> bool:
    """A missing custom gold price is an unavailable currency, not a free offer."""
    from rf4server import customparts

    return (customparts.get(system_id) is None
            or customparts.price_gold(system_id) is not None)


def is_custom_shop_rod(system_id: str | None) -> bool:
    """自定义商店鱼竿（class 3 + shop 段）。

    这些竿没有 `data/item_bom.json` 条目，也没有「竿×杆胚」变体定义，
    工作坊换杆胚/换导环都会得到不完整的元素（2026-11-18 用户口径：
    界面直接显示「无法修理的零件」，整根竿禁止维修和更换）。
    """
    sid = str(system_id or "")
    if not sid:
        return False
    try:
        from rf4server import customparts

        spec = customparts.get(sid)
        return bool(spec) and int(spec.get("class", -1)) == 3
    except Exception:  # noqa: BLE001
        return False


def part_alternatives(host_system_id: str, part_class: int,
                      installed_system_id: str | None = None,
                      limit: int = 32) -> list[str]:
    """21/2 的 507 候选替代型号（不含已安装件）。

    * 轮油（类别 10）是通用保养耗材：所有同品类油都能换；
    * 轴承/线杯/摩擦片/齿轮/发动机按 `data/compat_parts.json` 精确兼容表，
      表里没收录的轮子按「同品类 + 同命名族」前缀回退；
    * 竿坯（类别 36）只列自定义「通用杆胚」，不列官方 800+ 型号（前缀
      回退会把整族杆坯都倒出来）；原厂件由 `part_candidates` 补「原件」；
    * 导环（`NO_REPLACE_CLASSES`）只修不换，返回空。
    """
    cls = int(part_class)
    if cls in NO_REPLACE_CLASSES:
        return []
    defs = _load_defs()
    out: list[str] = []
    seen: set[str] = set()
    if installed_system_id:
        seen.add(str(installed_system_id))

    def add(sid: str) -> None:
        if not sid or sid in seen:
            return
        info = defs.get(sid)
        if not info or int(info[1]) != cls:
            return
        seen.add(sid)
        out.append(sid)

    # 自定义部件是「通用件」：不分轮子型号，全部同品类都能换。
    # 只有客户端真的加载过我们下发的定义块（data/datablocks/block1.bin）
    # 才列出来——否则 507 里出现客户端不认识的 systemId 会显示成空白/报错。
    # 它们**追加在官方候选之后**，不占 `limit` 的名额：官方候选的顺序与
    # 数量保持原样（客户端的「原件」卡片和既有替代型号不受影响）。
    def custom_tail() -> list[str]:
        tail: list[str] = []
        try:
            from rf4server import customparts

            if customparts.block_ready():
                for sid in customparts.by_class(cls):
                    if not sid or sid in seen:
                        continue
                    info = defs.get(sid)
                    if not info or int(info[1]) != cls:
                        continue
                    seen.add(sid)
                    tail.append(sid)
        except Exception:  # noqa: BLE001
            pass
        return tail

    if cls == 10:
        for sid in sorted(defs, key=lambda s: defs[s][0]):
            add(sid)
        return out[:limit]

    if cls == BLANK_CLASS:
        # 竿坯是「通用改件」：只列自定义杆胚。官方杆坯没有强度字段，装上去
        # 只会把竿的强度换回原厂值，对玩家没有意义；而且前缀回退会列出
        # rodblank_* 整族（809 条）。原厂件由 part_candidates 补「原件」。
        return custom_tail()

    compat = _compat_parts().get(host_system_id or "")
    if compat is not None:
        for sid in compat.get(str(cls)) or []:
            add(sid)
        return out[:limit] + custom_tail()

    prefix = _family_prefix(installed_system_id or "")
    if not prefix:
        return custom_tail()
    for sid in sorted(defs, key=lambda s: defs[s][0]):
        if sid.startswith(prefix):
            add(sid)
    return out[:limit] + custom_tail()


def element_system_id(element: bytes | None) -> str | None:
    """物品元素 -> systemId（按定义下标反查）。"""
    if not element or len(element) < 5 or element[0] != 1:
        return None
    lay = layouts()
    tid = struct.unpack_from("<I", element, 1)[0]
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    return def_index_map().get(int(fields.get(dtomodel.FIELD_DEF) or 0))


def part_candidates(host_system_id: str, part_class: int,
                    installed_system_id: str | None = None,
                    limit: int = 32) -> list[str]:
    """21/2 下发的全部候选型号（也用于 21/4 的订单校验）。

    在 `part_alternatives` 的基础上补上 **BOM 原厂件**：客户端会把定义里的
    原厂件渲染成「原件」卡片，玩家也可以点它换回原厂件。21/2 与 21/4 必须
    用同一份列表，否则换回原件会被服务端判成「不匹配」并弹内部错误。
    """
    alts = part_alternatives(host_system_id, part_class, installed_system_id,
                             limit=limit)
    default = bom_part_system_id(host_system_id, part_class)
    installed = str(installed_system_id or "")
    if default and default.lower() != installed.lower() and default not in alts:
        alts.append(default)
    return alts


def bom_part_system_id(host_system_id: str, part_class: int) -> str | None:
    """该装备在客户端定义里的原厂部件 systemId（BOM 对应品类）。

    客户端工坊会把定义里的原厂件单独显示成「原件」卡片；替代品 507 列表
    里没有它时，卡片价格是 0，界面显示「在库房没有」。把它也列进候选，
    既消除缺货，也让玩家能换回原厂件。

    ``host_system_id`` 可能是「竿×杆胚」变体（换过杆胚），BOM 按原竿查。
    """
    host = str(host_system_id or "")
    try:
        from rf4server import customparts

        host = customparts.variant_rod(host) or host
    except Exception:  # noqa: BLE001
        pass
    for part in _boms().get(host) or []:
        try:
            if int(part.get("class", -1)) != int(part_class):
                continue
        except (TypeError, ValueError):
            continue
        sid = str(part.get("sys") or "")
        if sid:
            return sid
    return None


def part_field_classes(lay, tid: int) -> dict[str, int]:
    """DTO 子件字段名 -> 物品品类（与 `_apply_bom` 的匹配方式同源）。"""
    layout = lay.get(tid)
    if layout is None:
        return {}
    type_to_class = {int(t): int(c) for c, t in _class_types().items()}
    out: dict[str, int] = {}
    for f in layout["fields"]:
        if f["kind"] != "obj":
            continue
        part_type = lay.class_to_type.get(f["ctype"])
        part_class = (type_to_class.get(int(part_type))
                      if part_type is not None else None)
        if part_class is not None:
            out[f["name"]] = part_class
    return out


def apply_part_overrides(element: bytes | None,
                         overrides: dict[str, str] | None) -> bytes | None:
    """把工作坊换上的零件型号写进物品元素。

    ``overrides`` 是「部件键（`wear.ROD_FIELD_PARTS` 的值）-> 新件
    systemId」。物品元素每次按 BOM 动态构造，换件状态不能写回模板，
    下发前在这里覆盖对应子件：定义下标、视觉 id、摩擦片制动力/发动机
    额定、子件 guid（父 guid + 槽位 + 型号确定性派生，与 21/2 上报的
    部件 guid 一致）以及新件的耐久/时间戳。
    """
    if not overrides or not element or len(element) < 5 or element[0] != 1:
        return element
    tid = struct.unpack_from("<I", element, 1)[0]
    if tid not in (ROD_TYPE, REEL_TYPE):
        return element
    # 延迟导入：rf4state.wear 会导入 items，顶层互相导入会成环。
    from rf4state import wear
    lay = layouts()
    if lay.get(tid) is None:
        return element
    fields_by_part = {part: name for name, part in
                      (wear.ROD_FIELD_PARTS if tid == ROD_TYPE
                       else wear.REEL_FIELD_PARTS).items()}
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return element
    fields.pop("_off", None)
    host_guid = fields.get(dtomodel.FIELD_GUID)
    valid_host = (isinstance(host_guid, (bytes, bytearray))
                  and len(host_guid) == 16)
    by_class = part_field_classes(lay, tid)
    changed = False
    for part, sid in overrides.items():
        name = fields_by_part.get(part)
        if not name or not sid:
            continue
        info = item_definition(str(sid))
        if info is None:
            continue
        part_class = int(info[1])
        if by_class.get(name) != part_class:
            continue
        value = fields.get(name)
        sub = value.get("fields") if isinstance(value, dict) else None
        if not isinstance(sub, dict):
            continue
        sub[dtomodel.FIELD_DEF] = int(info[0])
        if dtomodel.FIELD_KIND in sub:
            sample_kind = int(sub[dtomodel.FIELD_KIND] or 0)
            sub[dtomodel.FIELD_KIND] = (
                int(info[2]) & ~(KIND_FLAG_MASK | KIND_BROKEN_FLAG)
            ) | (sample_kind & KIND_FLAG_MASK)
        if part_class == FRICBRAKE_CLASS:
            kg = def_float(int(info[0]), 0)
            if kg is not None and FRICBRAKE_FIELD in sub:
                sub[FRICBRAKE_FIELD] = float(kg)
        elif part_class == ENGINE_CLASS:
            spec = engine_spec(str(sid))
            if spec:
                if ENGINE_FIELD_SPEED in sub:
                    sub[ENGINE_FIELD_SPEED] = float(spec["speed"])
                if ENGINE_FIELD_POWER in sub:
                    sub[ENGINE_FIELD_POWER] = float(spec["power"])
        elif part_class == GEAR_CLASS and tid == REEL_TYPE:
            # 齿轮子元素（type 610）没有强度字段：客户端读的是卷线器根
            # 元素的 nlmnpekipjc（= 齿轮承受拉力）。换齿轮必须同时改写
            # 根值，否则详情页和力度条仍按出厂齿轮算。
            kg = strength_of(str(sid))
            if kg and FIELD_STRENGTH in fields:
                fields[FIELD_STRENGTH] = float(kg)
        elif part_class == BLANK_CLASS and tid == ROD_TYPE:
            # 竿坯子元素（type 155）没有强度字段：客户端详情页、力度条
            # 顶部和服务端断裂判定都读竿根元素的 nlmnpekipjc。换杆胚后竿
            # 的强度按杆胚承重（用户口径 2026-11-18：没换过杆胚时用商店
            # 购买的原厂强度，换过就按杆胚）。官方杆坯没有 strength 表条目，
            # strength_of 返回 None -> 保留 apply_strength 写入的原厂值。
            kg = strength_of(str(sid))
            if kg and FIELD_STRENGTH in fields:
                fields[FIELD_STRENGTH] = float(kg)
            # 详情页的「强度」读**定义表**（kngaaefkpka），不读实例字段。
            # 定义按 systemId 全局共享，所以把竿元素指向预生成的
            # 「原竿×杆胚」变体定义（customparts.variant_defs），换回原厂
            # 杆坯时再指回原竿定义。
            try:
                from rf4server import customparts

                host_sid = def_index_map().get(
                    int(fields.get(dtomodel.FIELD_DEF) or 0))
                rod_sid = (customparts.variant_rod(host_sid or "")
                           or host_sid or "")
                target = (customparts.variant_sid(rod_sid, str(sid))
                          if rod_sid else None)
                if target is None and rod_sid:
                    target = rod_sid          # 换回原厂杆坯
                info = item_definition(target) if target else None
                if info is not None:
                    fields[dtomodel.FIELD_DEF] = int(info[0])
            except Exception:  # noqa: BLE001
                pass
        if valid_host:
            sub[dtomodel.FIELD_GUID] = _det_guid(
                bytes(host_guid), f"override/{name}/{sid}")
        sub[dtomodel.FIELD_CONDITION] = 1.0
        sub[dtomodel.FIELD_CONDITION2] = 1.0
        sub[dtomodel.FIELD_TICKS] = _now_ticks()
        if dtomodel.FIELD_FILETIME in sub:
            sub[dtomodel.FIELD_FILETIME] = _now_filetime()
        if "odflendafcg" in sub:
            sub["odflendafcg"] = bytes(host_guid) if valid_host else None
        changed = True
    if not changed:
        return element
    try:
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return element
    return b"\x01" + struct.pack("<I", tid) + body


def _blank_fields(lay, tid: int) -> dict | None:
    """按布局生成一份全零字段字典（没有官服样例时用来兜底）。"""
    layout = lay.get(tid)
    if layout is None:
        return None
    out: dict = {}
    for f in layout["fields"]:
        kind = f["kind"]
        if kind == "val":
            out[f["name"]] = 0.0 if f["ctype"] == "System.Single" else 0
        elif kind == "guidraw":
            out[f["name"]] = bytes(16)
        elif kind in ("guid", "str8", "str32", "obj", "arr"):
            out[f["name"]] = None
    return out


def _feed_element(tid: int, fields: dict) -> dict:
    return {"type": tid, "fields": fields}


def _apply_feed_parts(fields: dict, parts: dict, count: int) -> None:
    """把制作时选的配料写进混合饵料的三个成分数组。

    ``parts`` 由 `craft.feed_parts()` 按 9/1 请求的槽位分类得到：
        base  -> ahmhnldnemm（type 121，基础料，元素只有 cemjmlpafmc）
        adds  -> nlmfdpmklgd（type 122，添加剂，元素 ciljlnhcknb + cemjmlpafmc）
        aroma -> jafbhfcbeah（type 123，增香剂，元素只有 cemjmlpafmc）

    数组名 "50"/"51"/"52" 是客户端类型解析器注册的元素名，必须原样保留。
    ``coaedglnojk`` 是官服样例里的制作者名（原作者的署名），不清掉的话
    玩家做出来的饵料会顶着别人的名字。
    """
    base = [str(s) for s in (parts.get("base") or []) if s]
    adds = parts.get("adds") or []
    aroma = [str(s) for s in (parts.get("aroma") or []) if s]
    fields["ahmhnldnemm"] = {
        "name": "50",
        "items": [_feed_element(121, {"cemjmlpafmc": sid}) for sid in base],
    }
    add_items = []
    for entry in adds:
        if isinstance(entry, (list, tuple)):
            sid = entry[0]
            name = entry[1] if len(entry) > 1 else None
        else:
            sid, name = entry, None
        if not sid:
            continue
        # 官服普通添加剂元素是 ciljlnhcknb=None + cemjmlpafmc=物品 systemId
        # （客户端用 cemjmlpafmc 查本地化名称）；只有 crushed_boils 这类
        # “类别 + 具体型号”的添加剂才把型号写进 ciljlnhcknb。
        add_items.append(_feed_element(122, {
            "ciljlnhcknb": name,
            "cemjmlpafmc": sid,
        }))
    fields["nlmfdpmklgd"] = {"name": "51", "items": add_items}
    fields["jafbhfcbeah"] = {
        "name": "52",
        "items": [_feed_element(123, {"cemjmlpafmc": sid}) for sid in aroma],
    }
    # 官服样例：20 份 → ijbjficbhog=200.0（每份 10 克）。
    fields["ijbjficbhog"] = float(max(0, int(count)) * 10)
    for name in ("coaedglnojk", "phoglfnffah"):
        if name in fields:
            fields[name] = None


def _apply_pva_stick(lay, fields: dict, parts: dict | None,
                     system_id: str = "") -> None:
    """PVA 棒（type 145）外层与内嵌饵料对象都按实际配方重建。

    官服 PVA 棒的 ``mhkoidjngdb`` 是完整的 type 120 混合饵料（棒里装的
    东西），外层 ``ijbjficbhog`` 是整根棒的质量（短/中/长 = 10/20/50 克，
    正好是配方消耗的 1/2/5 份干混合 × 10），``phoglfnffah``/``coaedglnojk``
    是别的玩家的自定义名和昵称，必须清掉。``parts['qty']`` 是这次消耗的
    干混合份数；没有记录时按 PVA 棒型号（s/m/l）取 1/2/5。
    """
    parts = dict(parts or {})
    qty = int(parts.pop("qty", 0) or 0)
    if qty <= 0:
        qty = {"pva_stick_s": 1, "pva_stick_m": 2, "pva_stick_l": 5}.get(
            system_id, 1)
    fields["ijbjficbhog"] = float(qty * 10)
    for name in ("coaedglnojk", "phoglfnffah"):
        if name in fields:
            fields[name] = None
    inner = fields.get("mhkoidjngdb")
    if not isinstance(inner, dict) or not isinstance(inner.get("fields"), dict):
        sample = _samples()["top_by_type"].get(FEED_TYPE)
        inner_fields: dict = {}
        if sample is not None:
            inner_fields, _end = dtomodel.decode_body(lay, FEED_TYPE, sample, 5)
            inner_fields.pop("_off", None)
            inner_fields = copy.deepcopy(inner_fields)
        inner = {"type": FEED_TYPE, "fields": inner_fields}
    _apply_feed_parts(inner["fields"], parts, qty * FEED_STACK)
    # 内嵌饵料自己也是一条“一组 60 份”的混合饵料：数量 = 干混合份数 × 60。
    inner["fields"][dtomodel.FIELD_COUNT] = qty * FEED_STACK
    fields["mhkoidjngdb"] = inner


def _apply_pva_net(fields: dict, system_id: str, count: int,
                   parts: dict | None = None) -> None:
    """PVA 水溶网（type 3103）：写袋内材料、颗粒数与单袋质量。

    官服卡片显示“下沉香煮成饵 5/10/25 个”，这个“N 个”就是
    `ejgaamlipgc`（每袋颗粒数），不是堆叠数量；质量 = 颗粒数 × 1.5 克。
    **`ienkclmalof` 是袋内材料的 systemId**（香子兰香煮饵等），客户端
    用它显示对应的饵料属性/名称；不写就会是一个没有材料的空网袋。
    每个 guid 是一袋独立物品，客户端不堆叠。
    """
    suffix = system_id.rsplit("_", 1)[-1]
    digits = "".join(ch for ch in suffix if ch.isdigit())
    pellets = int(digits) if digits else 1
    pellet_id = None
    if parts:
        base = parts.get("base") or []
        if base:
            pellet_id = base[0]
    if "ienkclmalof" in fields:
        fields["ienkclmalof"] = pellet_id
    fields["ejgaamlipgc"] = max(1, pellets)
    fields["ijbjficbhog"] = float(pellets) * 1.5
    for name in ("coaedglnojk", "phoglfnffah"):
        if name in fields:
            fields[name] = None


def _apply_leader_mats(lay, fields: dict, guid: bytes,
                       system_id: str | None = None) -> None:
    """把引线内嵌的线/转环子对象换成该物品真正的材料。

    客户端详情页显示的是这些子对象（材料型号 / 强度 / 损耗），不是顶层
    `nlmnpekipjc`。材料来源按优先级：

    1. 手工引线（9/1 制作）：inventory.item_leader_mat 里按 guid 记录的
       实际用料（线/编织前导线 + 转环/别针）；
    2. 商店成品引线：data/leader_mats.json 的原始定义配件（线材
       和可选转环，成品取两者强度较小值），见 `leader_default_mats`；
    3. 都没有：清空，避免继续显示官服样例里别人那根 121LB 氟碳线。

    三个槽位必须先全部清空再写：没有精确样例的产物会退到「同类型任意
    一根引线」的骨架，那个骨架里可能带着 138 编织前导线等其它槽位，
    不清掉的话详情页会多显示一件没用到的材料。

    商店材料各自使用原始定义强度；成品取 min(线, 转环)，减震引线只有线。
    """
    for name in LEADER_SLOT_BY_CLASS.values():
        if name in fields:
            fields[name] = None
    mats = instance_leader_mats(guid)
    default = None
    if not mats:
        default = leader_default_mats(system_id or "")
        if not default:
            return
        mats = [{"item": default["line"], "count": 0}]
        if default.get("swivel"):
            mats.append({"item": default["swivel"], "count": 1})
    for mat in mats:
        item_id = str(mat.get("item") or "")
        info = item_definition(item_id)
        if info is None:
            continue
        mat_class = int(info[1])
        name = LEADER_SLOT_BY_CLASS.get(mat_class)
        if not name or name not in fields:
            continue
        count = max(1, int(mat.get("count") or 1))
        # 子物品 guid 必须稳定：4/5、4/22、803 每次重建元素都用同一个，
        # 否则客户端会把同一根线当成多件新物品。
        sub_guid = uuid.uuid5(uuid.NAMESPACE_URL,
                              f"{bytes(guid).hex()}:{item_id}:{name}").bytes
        el = build_element(item_id, sub_guid, count=count,
                           keep_nested=False, container=LEADER_MAT_CONTAINER)
        if el is None:
            continue
        # 线的强度由 build_element 按 line_spec 写入，转环要靠标称强度表
        # 覆盖（样例里是别人那件的值）。
        el = apply_strength(el)
        if el is None:
            continue
        if default is not None:
            # 商店成品保留原始材料各自的强度；成品取 min(线, 转环)。
            # 不把线改成成品值，也不沿用样例/名字换算出的材料强度。
            kg = default.get("line_kg" if mat_class in LINE_CLASSES else "swivel_kg")
            if isinstance(kg, (int, float)) and kg > 0:
                fixed = force_strength(el, float(kg), types=frozenset({140, 138, 139}))
                if fixed is not None:
                    el = fixed
        tid = struct.unpack_from("<I", el, 1)[0]
        try:
            sub, _end = dtomodel.decode_body(lay, tid, el, 5)
        except Exception:  # noqa: BLE001
            continue
        sub.pop("_off", None)
        fields[name] = {"type": tid, "fields": sub}


def _clear_nested(lay, tid: int, fields: dict) -> None:
    """把对象里的嵌套物品/数组字段置空（保留位置对象以外的所有标量字段）。"""
    layout = lay.get(tid)
    if layout is None:
        return
    for f in layout["fields"]:
        name = f["name"]
        if name in ("_off", dtomodel.FIELD_LOCATION):
            continue
        # 拟饵的 gpoaffnjbdo 是它的出厂三本钩：不是可有可无的嵌套件，
        # 缺了客户端认为拟饵残缺（装上竿不能抛竿、详情页钩子槽点不动），
        # 而且数组名 "60" 必须原样保留，写错会解析成 jmdgdopocdp 并断线。
        if name == "gpoaffnjbdo":
            continue
        if f["kind"] in ("obj", "arr") and isinstance(fields.get(name), dict):
            fields[name] = None


def _clear_link_guids(lay, tid: int, fields: dict, keep: tuple[str, ...] = ()) -> None:
    """把对象里所有 guid 字段置空（只保留 ``keep`` 里的字段）。

    物品对象上的 guid 字段分两类：
    * 自身 guid（cahhdnicmbn）必须保留；
    * 其余（关联物品、装配引用如鱼竿的线/钓组）指向同批推送里的另一件物品。
      单件购买时这些物品并不存在，留着旧 guid 会让客户端按 guid 查字典时
      抛 KeyNotFoundException（实测单独推 157 就是这样断线的）。
    """
    layout = lay.get(tid)
    if layout is None:
        return
    for f in layout["fields"]:
        name = f["name"]
        if name in keep:
            continue
        if f["kind"] == "guid":
            fields[name] = None
        elif f["kind"] == "guidraw":
            fields[name] = bytes(16)


def _replace_guid_refs(lay, tid: int, fields: dict, old, new: bytes | None) -> None:
    """把对象里所有等于 ``old`` 的 guid 引用替换成 ``new``（含嵌套子物品）。"""
    if old is None:
        return
    layout = lay.get(tid)
    if layout is None:
        return
    for f in layout["fields"]:
        name = f["name"]
        value = fields.get(name)
        if f["kind"] in ("guid", "guidraw") and value == old:
            fields[name] = new
        elif isinstance(value, dict) and "type" in value:
            _replace_guid_refs(lay, value["type"], value.setdefault("fields", {}), old, new)
        elif isinstance(value, dict) and "items" in value:
            for item in value["items"]:
                if isinstance(item, dict) and "type" in item:
                    _replace_guid_refs(lay, item["type"], item.setdefault("fields", {}), old, new)


def _det_guid(seed: bytes | None, path: str) -> bytes:
    """由父物品 guid + DTO 字段路径派生的子件 guid（确定性）。

    以前每次构造都用 uuid4：同一件已购装备每登录一次就换一批子件 guid，
    客户端累积孤儿对象；更关键的是维修界面 21/2 需要返回**客户端当前
    持有的子件 guid**（504.cahhdnicmbn），随机值永远对不上，客户端按
    guid 查不到部件对象就抛 NullReferenceException（维修界面无限转圈）。
    """
    if not seed or len(seed) != 16:
        return _new_guid()
    return uuid.uuid5(uuid.NAMESPACE_OID,
                      f"{bytes(seed).hex()}/part{path}").bytes


def _refresh_guids(lay, tid: int, fields: dict, keep: tuple[str, ...] = (),
                   keep_values: frozenset = frozenset(),
                   seed: bytes | None = None, path: str = "") -> None:
    """给对象里所有非空 guid 换新值（保持非空/为空的状态不变）。

    ``keep_values`` 里的 guid 是「子物品指回父物品」的引用，必须保留：
    钩子子物品的 odflendafcg 指向拟饵自身，刷新成随机值会让客户端按
    guid 找不到父物品。``seed`` 是顶层物品 guid，给了就用确定性派生值，
    保证同一件物品每次构造出的子件 guid 一致。
    """
    layout = lay.get(tid)
    if layout is None:
        return
    for f in layout["fields"]:
        name = f["name"]
        value = fields.get(name)
        if f["kind"] in ("guid", "guidraw"):
            if name not in keep and value and value not in keep_values:
                fields[name] = _det_guid(seed, f"{path}/{name}")
        elif isinstance(value, dict) and "type" in value:
            _refresh_guids(lay, value["type"], value.setdefault("fields", {}),
                           keep_values=keep_values, seed=seed,
                           path=f"{path}/{name}")
        elif isinstance(value, dict) and "items" in value:
            for idx, item in enumerate(value["items"]):
                if isinstance(item, dict) and "type" in item:
                    _refresh_guids(lay, item["type"], item.setdefault("fields", {}),
                                   keep_values=keep_values, seed=seed,
                                   path=f"{path}/{name}/{idx}")


def _apply_bom(lay, tid: int, fields: dict, system_id: str,
               parent_guid: bytes | None = None) -> None:
    """把 DTO 里的部件对象换成该商品自己的官方部件。

    装备参数（卷线器大小/传动比/摩擦制动力/线轴容量、鱼竿长度/硬度…）
    由 DTO 里各部件对象查到的**定义**计算（Ghidra 反编译 `agiihhhlbhe`
    的 getter：`onobdmohahp.hchddbnelpe(部件) -> 定义 +0x60/+0x64/+0x70`
    …）。骨架来自别型号的样例时，部件也来自那个样例，于是新买的
    Venga II 30000 会显示成 Lacerti 的传动比/摩擦力。

    客户端自己的定义对象里写明了每件物品该配哪些部件
    （`tools/dump_item_bom.py` 导出到 data/item_bom.json），这里按
    部件类别把样例部件的定义下标/视觉 id 换成目标物品的官方部件。

    **槽位为空时要按 BOM 新建部件**：官服 4/5 里最短的鱼竿骨架是手杆
    （`tele_10179_8`），它的 `ddbadcmdkcl`（type 159 = 卷线器座/杆尾导环）
    是 null；枪柄/飞德/派克/抽停/鲤鱼/spod/标记/亮片/深海竿都配 class 5
    部件，只替换不新建的话客户端详情页就缺“杆尾导环”。
    """
    parts = _boms().get(system_id)
    if not parts:
        # 自定义竿没有官方 BOM 条目：用模板的竿坯/手柄/导环，否则客户端
        # 详情页会沿用骨架样例（最短的手杆 tele_10179_8）的 Ataman 部件。
        try:
            from rf4server import customparts

            template = customparts.template_of(system_id)
        except Exception:  # noqa: BLE001
            template = None
        if template:
            parts = _boms().get(template)
    if not parts:
        return
    layout = lay.get(tid)
    if layout is None:
        return
    reel_spec = reelparams.lookup(system_id) if tid == REEL_TYPE else None
    by_class: dict[int, dict] = {}
    for p in parts:
        by_class.setdefault(int(p["class"]), p)
    type_to_class = {int(t): int(c) for c, t in _class_types().items()}
    flag_mask = KIND_FLAG_MASK | KIND_BROKEN_FLAG
    for f in layout["fields"]:
        if f["kind"] != "obj":
            continue
        part_type = lay.class_to_type.get(f["ctype"])
        part_class = type_to_class.get(int(part_type)) if part_type else None
        part = by_class.get(part_class) if part_class is not None else None
        if part is None:
            continue
        value = fields.get(f["name"])
        sub = value.get("fields") if isinstance(value, dict) else None
        if not isinstance(sub, dict):
            part_type = int(part_type)
            blank = _blank_fields(lay, part_type)
            if blank is None:
                continue
            blank[dtomodel.FIELD_GUID] = _new_guid()
            blank[dtomodel.FIELD_CONTAINER] = 4
            blank[dtomodel.FIELD_CONDITION] = 1.0
            blank[dtomodel.FIELD_CONDITION2] = 1.0
            blank[dtomodel.FIELD_FILETIME] = _now_filetime()
            blank[dtomodel.FIELD_TICKS] = _now_ticks()
            blank["odflendafcg"] = parent_guid
            fields[f["name"]] = {"type": part_type, "fields": blank}
            sub = blank
        sub[dtomodel.FIELD_DEF] = int(part["def"])
        # 子对象的 systemId 也要换成该商品自己的部件：客户端详情页的
        # 「型式 / 竿坯名称」按它查本地化与图标，沿用样例会显示成
        # 骨架手杆的 Ataman 竿坯/手柄。
        if part.get("sys") and "nhjofmmmngl" in sub:
            sub["nhjofmmmngl"] = str(part["sys"])
        if dtomodel.FIELD_KIND in sub:
            sample_kind = int(sub[dtomodel.FIELD_KIND] or 0)
            sub[dtomodel.FIELD_KIND] = (
                int(part["visual"]) & ~flag_mask
            ) | (sample_kind & KIND_FLAG_MASK)
        if part_class == ENGINE_CLASS:
            # 发动机的额定收线速度/功率必须随实例下发：客户端
            # hejbogaiand.bocimodjeep/gpffjimamcg 直接读这两个 float，
            # 为 0 时 EL/AT 模式电机不转。
            spec = engine_spec(str(part.get("sys") or ""))
            if spec:
                if ENGINE_FIELD_SPEED in sub:
                    sub[ENGINE_FIELD_SPEED] = float(spec["speed"])
                if ENGINE_FIELD_POWER in sub:
                    sub[ENGINE_FIELD_POWER] = float(spec["power"])
        elif part_class == FRICBRAKE_CLASS:
            # 摩擦片（type 147）的 `ppibbfgiffa` = **该摩擦片型号的拉力**，
            # 直接取定义表 `ext[0]` 低 32 位（ext[14] 是同系列基础值）。
            # 例：fricbrake_5834 = 34.9kg（Venga II 30000 详情页显示 34.9），
            # fricbrake_5836 = 38.55kg（Furia）。
            # 骨架样例里是别的型号的值（3.5852），不换的话 29 档力度条
            # 只有一点点（2026-10-31 用户反馈）。不要拿卷线器标称拖曳代替：
            # 摩擦片拉力、齿比（齿轮定义 ext[0]）、齿轮承受上限都由客户端
            # 从各自定义读，服务端只需保证部件 def 正确 + 这个值一致。
            # Overrides belong to the parent reel. Several models can share
            # this same brake definition while requiring different values.
            kg = (reel_spec["brake_kg"] if reel_spec
                  else def_float(int(part["def"]), 0))
            if kg is not None and FRICBRAKE_FIELD in sub:
                sub[FRICBRAKE_FIELD] = float(kg)


# 客户端游戏时钟流速：kdcpbdibcnk.hnfdenakipa 里 (真实秒 * 24.0) 就是游戏秒
# （DAT_183becee0 = 24.0），即 1 游戏天 = 1 真实小时。
GAME_SECONDS_PER_REAL_SECOND = 24.0


def ticket_game_days(item_id: str) -> float:
    """票面时长（游戏内天）：ticket_boat_*_24/48/72/120 -> 1/2/3/5 天。"""
    tail = (item_id or "").rsplit("_", 1)[-1]
    if tail == "2min":
        return 2.0 / 1440.0
    if tail.isdigit():
        return int(tail) / 24.0
    return 1.0


_TICKET_TYPE_CACHE: dict[str, int] | None = None


def ticket_type(system_id: str) -> int | None:
    """票的载具类型：客户端定义 `ext[1]` 的高 32 位，与 3/7 请求里的 i32 同值。

    实测（`data/item_defs_full.json`）：
    * `1` = B 类船（`ticket_boat_ladoga_24`、`ticket_boat_norw_sea_b_24`、
      `ticket_boat_komar_24`）；
    * `2` = A 类船/快艇（`ticket_boat_ladoga_fast_24`、
      `ticket_boat_norw_sea_a_24`）；
    * `4` = 四轮摩托车（`ticket_quad_carp_24`）。

    客户端按 E 时把该值放进 3/7 参数，服务端必须按它过滤，否则同一地图的
    A/B 两种船会共用一张票（2026-11-12 用户实测拉多加湖）。
    """
    global _TICKET_TYPE_CACHE
    if _TICKET_TYPE_CACHE is None:
        cache: dict[str, int] = {}
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "item_defs_full.json")
        try:
            with open(path, encoding="utf-8") as source:
                raw = json.load(source)
        except (OSError, ValueError):
            raw = {}
        for item in raw.get("items") or []:
            sid = str(item.get("s50") or "")
            if not sid.startswith(("ticket_boat_", "ticket_quad_")):
                continue
            ext = item.get("ext") or []
            if len(ext) < 2:
                continue
            try:
                packed = int(str(ext[1]), 16)
            except ValueError:
                continue
            cache[sid] = (packed >> 32) & 0xFFFFFFFF
        _TICKET_TYPE_CACHE = cache
    return _TICKET_TYPE_CACHE.get(system_id)


def ticket_online_anchor(item_id: str, remaining_seconds: int,
                         online_game_minutes: int) -> int:
    """船票 `oieepfcgjgn`：客户端游戏时钟上的开始分钟。

    客户端 `jfnimfgkepk.pioghgjeelp`（0x705e30）：
    `N = game_clock_minutes - 1`，`剩余 = definition.duration +
    min(oieepfcgjgn, N) - N`，duration 是票面游戏分钟（1 天 = 1440）。

    `game_clock_minutes` 是 profile 322 的 `dijnfpacgko`（账号累计在线秒
    × 24/60，见 playerrecords.activity_object），**不是** .NET DateTime
    分钟。旧实现写 DateTime 时 start ≫ N，客户端 `min` 永远取 N，于是
    每张票都显示满票面（实测 5 天票永远显示「5 天 0 小时 1 分」）。

    反推：要让客户端剩余等于 R（游戏分钟），
    `start = N - (D - R)`，这里 N 取下发时的游戏时钟 C。
    服务端余额是现实秒：R = remaining_seconds × 24 / 60。
    """
    duration = ticket_game_days(item_id) * 1440.0
    game_remaining = max(0, int(remaining_seconds)) * GAME_SECONDS_PER_REAL_SECOND / 60.0
    return int(int(online_game_minutes) - 1 - (duration - game_remaining))


def set_ticket_state(element: bytes, active: bool,
                     expires: int = 0) -> bytes | None:
    """改写船票元素的激活标志/过期时间（3/7 响应要用激活版本）。"""
    if not element or len(element) < 5:
        return None
    lay = layouts()
    tid = struct.unpack_from("<I", element, 1)[0]
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    fields.pop("_off", None)
    fields[TICKET_ACTIVE_FIELD] = bool(active)
    fields[TICKET_EXPIRES_FIELD] = int(expires)
    return b"" + struct.pack("<I", tid) + dtomodel.encode_body(lay, tid, fields)


def build_element(system_id: str, guid: bytes, count: int | None = None,
                  type_override: int | None = None,
                  raw_sample: bool = False,
                  keep_nested: bool = False,
                  allow_bare: bool = True,
                  container: int | None = None,
                  hooks: list[tuple[int, bytes, str]] | None = None,
                  rig: dict | None = None,
                  feed: dict | None = None,
                  favorite: bool | None = None) -> bytes | None:
    """构造 4/22 数组里的一个元素（含 `01 <u32 类型>` 头）。

    ``type_override`` 仅用于调试：强制使用某个网络类型（探明客户端期望的
    DTO 时会故意推错类型，从 Player.log 的 InvalidCastException 读期望值）。
    ``hooks`` 是拟饵的钩子覆盖表（来自 inventory.lure_hooks），
    (槽位, 钩子 guid, 钩子 systemId)，hook_item 为空表示该槽已卸空。
    ``rig`` 是鱼竿的钓组状态（来自 rf4state.rigs），构造完元素后写回去。
    ``feed`` 是混合饵料的真实成分（base/adds/aroma）：None 或空 dict 表示
    没有记录（按空成分下发，绝不沿用官服样例里别人的配方）。
    ``favorite`` 显式值用于新发放物品的事务内编码，避免读取实例收藏连接。
    """
    supplied_count = count
    count = 1 if count is None else int(count)
    if len(guid) != 16:
        return None
    info = item_definition(system_id)
    if info is None:
        return None
    def_index, item_class, visual_id = info
    # type_override 是调试路径（手工指定网络类型探明客户端期望），保持可用；
    # 正常构造一律拒绝会卡背包的类别。
    if (item_class in UNSAFE_CLASSES and type_override is None
            and not (item_class == SPECIMEN_CLASS and feed and feed.get("specimen_fish"))):
        return None
    type_id = type_override if type_override is not None else class_type(item_class)
    if type_id is None:
        return None
    lay = layouts()
    if lay.get(type_id) is None:
        return None

    samples = _samples()
    exact = False
    if type_override is not None:
        # 调试：用覆盖类型的样例做骨架，保证头里的类型与 body 布局一致
        sample = samples["by_type"].get(type_override)
    else:
        # 精确样例（同一个定义）优先：竿/轮的子物品定义天然匹配，可以保留；
        # 顶层样例其次；再退到官服嵌套子物品样例（竿坯/手柄/线杯/线轴这些
        # 类别只以嵌套件形式出现在官服 4/5 里），最后才用同类型任意样例。
        sample = samples["top_by_def"].get(def_index)
        if sample is not None:
            exact = True
        if sample is None:
            sample = samples["nested_by_def"].get(def_index)
        # 拟饵必须自带与描槽数量一致的三本钩：官方精确样例若钩子数不对
        # （玩家把钩拆了/官服样例只有单钩），换成件数正确的骨架。
        hook_count = _lure_hook_count(system_id) if item_class == LURE_CLASS else 0
        if hook_count:
            if sample is None or not _lure_has_hook(sample, hook_count):
                hooked = _lure_hook_sample(hook_count)
                if hooked is not None:
                    sample = hooked
        if sample is None:
            sample = samples["top_by_type"].get(type_id)
        if sample is None:
            sample = samples["by_type"].get(type_id)
    if (sample is None or sample[0] != 0x01) and not allow_bare:
        return None
    if sample is None:
        # 没有样例：按布局造一个全零物品（仅调试/未映射类别探测用）
        sample_type = type_id
        fields = _blank_fields(lay, sample_type)
        if fields is None:
            return None
    else:
        sample_type = struct.unpack_from("<I", sample, 1)[0]
        if lay.get(sample_type) is None:
            return None
        fields, _end = dtomodel.decode_body(lay, sample_type, sample, 5)
        fields.pop("_off", None)
        fields = copy.deepcopy(fields)

    def put(name, value):
        if name in fields:
            fields[name] = value

    sample_guid = fields.get(dtomodel.FIELD_GUID)

    if raw_sample:
        # 调试：只替换 guid / 定义下标 / 清空存储位置，其余保持官服样例原样
        put(dtomodel.FIELD_GUID, guid)
        put(dtomodel.FIELD_DEF, def_index)
        put(dtomodel.FIELD_LOCATION, None)
        body = dtomodel.encode_body(lay, sample_type, fields)
        return b"" + struct.pack("<I", type_id) + body

    put(dtomodel.FIELD_GUID, guid)
    put(dtomodel.FIELD_DEF, def_index)
    if sample_type == 100 and feed and "baitfish_length_mm" in feed:
        put("hkgndoipdlc", feed["baitfish_length_mm"])
        put("ijbjficbhog", feed["baitfish_weight_g"])
    if system_id == "baitfrog":
        put("ijbjficbhog", 50.0)
    from rf4state import inventory as _inventory
    _cut_spec = _inventory.cut_bait_spec(system_id)
    if _cut_spec is not None and _cut_spec[0] > 0 and _cut_spec[1] > 0:
        # 切鱼饵（鱼块 fish_pieces、fb_lf_/fb_sf_/fb_bf_/fb_gf_ 鱼片系列）
        # 按客户端标称单件质量/长度下发（data/craft_yield_rules.json）。
        # 旧库存的 parts 里可能存着整条鱼的尺寸（592g、350mm），这里统一
        # 纠正：卡片、鱼护与上钩后的模型都按标准尺寸渲染。
        put("ijbjficbhog", _cut_spec[0])
        put("hkgndoipdlc", _cut_spec[1])
    # +0x10 = 物品定义 +0x2c 的视觉 id，叠加运行时状态标志位（0x80/0x400/0x800，
    # 官服数据里同类别物品的这些位大体一致）。位标志来自样例，低位换成目标
    # 物品的 i2c：整体覆盖会让客户端卡片渲染 NRE（空白卡片 + 锁图标）。
    if dtomodel.FIELD_KIND in fields:
        sample_kind = int(fields[dtomodel.FIELD_KIND] or 0)
        FLAG_MASK = KIND_FLAG_MASK | KIND_BROKEN_FLAG
        fields[dtomodel.FIELD_KIND] = (
            visual_id & ~FLAG_MASK) | (sample_kind & KIND_FLAG_MASK)
    put(dtomodel.FIELD_FILETIME, _now_filetime())
    put(dtomodel.FIELD_TICKS, _now_ticks())
    # 新物品的完好度/耐久都是 1.0。之前耐久字段名拼错（hjilejkjlgbk），
    # 无样例的类别会留下 0 → 客户端把装备当成已损坏。
    put(dtomodel.FIELD_CONDITION, 1.0)
    put(dtomodel.FIELD_CONDITION2, 1.0)
    put(dtomodel.FIELD_COUNT, int(count))
    if item_class in CLOTHING_CLASSES:
        # Buying a rain jacket must not inherit the old shirt sample's zero
        # protection and worn parameters. Condition was reset to 1 above, so
        # its matching definition supplies the fresh item values as well.
        for name, value in (clothing_spec(system_id) or {}).items():
            put(name, value)
    # 卷线器的最大拖曳力 `dakogfmkclb`（+?）必须按型号写：骨架样例是别的
    # 轮子的值（绝大多数是 4.0），玩家把拖曳档位调到最大也只有 4kg 的
    # 力度条——2026-10-31 用户反馈“29 档摩擦力度条只有一点点”。
    #
    # 2026-10-31 官服 4/22 抓包实测口径：`dakogfmkclb` = 出厂最大拖曳
    # （定义 ext[7]）；`nlmnpekipjc` 在未收录到 reel_parameters.json 时按
    # 轮型兜底：纺车 ×5、传统 ×10、水滴 ×8 的摩擦片额定值（2026-11-14
    # 用户口径，见 `reel_strength_kg`）。
    if type_id == REEL_TYPE:
        reel_spec = reelparams.lookup(system_id)
        drag = def_float(def_index, 7)
        if reel_spec:
            _apply_reel_parameters(fields, reel_spec)
        elif drag is not None and drag > 0:
            fields[REEL_DRAG_FIELD] = float(drag)
            locked = reel_strength_kg(def_index)
            if locked is not None and FIELD_STRENGTH in fields:
                fields[FIELD_STRENGTH] = float(locked)
    # 鱼线/编织前导线：数量字段是长度（米），直径/强度也要换成该商品自己的
    # 出厂值（骨架样例常常来自别的型号，直接沿用会显示错的直径/强度）。
    # 只有未提供数量才用出厂长度；断线后真实余量 1m 不能恢复成整卷。
    if item_class in LINE_CLASSES:
        spec = line_spec(system_id) or {}
        meters = int(spec.get("m") or 0)
        if meters > 0:
            put(dtomodel.FIELD_COUNT, meters if supplied_count is None else count)
        if float(spec.get("d") or 0) > 0:
            put(LINE_FIELD_DIAMETER, float(spec["d"]))
        if float(spec.get("kg") or 0) > 0:
            put(LINE_FIELD_STRENGTH, float(spec["kg"]))
    # 收藏位（“我的最爱”）：样例可能带着官服玩家的收藏状态，必须按 guid
    # 独立覆盖；没有记录就是未收藏。
    if FIELD_FAVORITE in fields:
        # A captured sample cannot grant another account a rental exemption.
        # Authorized tour instances receive the bit at final delivery instead.
        base = int(fields.get(FIELD_FAVORITE) or 0) & ~(FAVORITE_BIT | USAGE_EXEMPT_BIT)
        fields[FIELD_FAVORITE] = base | (
            FAVORITE_BIT if (instance_favorite(guid) if favorite is None else favorite) else 0)
    # 前导线：强度由制作材料决定（min(线, 辅料)），定义/样例里的值不可用
    # （定义没有强度字段，样例是别人那根线的值）。商店成品引线没有材料
    # 记录，用 data/leader_mats.json 的标称强度；两者都没有就保持样例。
    # 制作者名同理：官服样例是原作者做的那根，沿用会让玩家顶着
    # 别人的名字。
    if item_class == LEADER_CLASS:
        kg = instance_strength(guid)
        if kg is None:
            default = leader_default_mats(system_id)
            if default:
                kg = default.get("kg")
        if kg is not None:
            put(FIELD_STRENGTH, float(kg))
        if "coaedglnojk" in fields:
            fields["coaedglnojk"] = instance_maker(guid)
    put(dtomodel.FIELD_LOCATION, None)
    put("odflendafcg", None)
    # 容器枚举：0 = 背包。购买的东西必须进背包；官服 4/5 里很多子物品
    # （手柄/线杯/鱼竿部件）的该字段是 4，照抄会把购买物塞进装备容器，
    # 背包界面里根本看不到。
    put(dtomodel.FIELD_CONTAINER,
        dtomodel.CONTAINER_BACKPACK if container is None else int(container))

    # 置空嵌套子对象：官服 4/5（背包详情）里竿/卷线器会带 blank/handle/spool 等
    # 子物品，但通过 4/22 推送时客户端会把它们**当成独立物品再注册一遍**，
    # 产生额外的空白卡片，并在卡片 OnInvalidate（RUIBelongingsCell）里
    # 抛 NullReferenceException（实测：带嵌套的 157 鱼竿会刷 NRE 日志）。
    # 物品名称、图标和参数都来自定义表，子物品对背包卡片没有作用，直接去掉。
    # `keep_nested=True` 仅用于离线对比官服原始结构。
    if not keep_nested:
        _clear_nested(lay, sample_type, fields)
    else:
        # 子物品的 odflendafcg 指向父物品的旧 guid，跟着换成新 guid，
        # 否则客户端按 guid 找父物品时会失败。
        _replace_guid_refs(lay, sample_type, fields, sample_guid, guid)
        # 部件必须是这件商品自己的官方部件，否则详情面板显示的是样例
        # 型号的参数（大小/传动比/摩擦制动力/线容量/长度/硬度…）。
        _apply_bom(lay, sample_type, fields, system_id, parent_guid=guid)
    # 混合饵料的三个成分数组必须在 _clear_nested 之后写回：_clear_nested
    # 会把所有 obj/arr 字段置 None，先写会被清掉。没有成分记录时按空数组
    # 处理——官服样例里永远是别的玩家的配方，照抄一定显示错误成分。
    if type_id == FEED_TYPE:
        _apply_feed_parts(fields, feed or {}, int(count))
    elif type_id == PVA_STICK_TYPE:
        _apply_pva_stick(lay, fields, feed, system_id)
    elif type_id == PVA_NET_TYPE:
        _apply_pva_net(fields, system_id, int(count), feed)
    # 制作者名 `coaedglnojk`：只有食物/饮料（type 128）、饵料（120）、
    # PVA 棒（145）、引线（137）这几类 DTO 带这个字段。玩家自己制作时
    # 由 9/1 按 guid 记下当前账号昵称，这里写回；商店购买、奖励、模板物品
    # 没有记录，一律清成 null——否则会沿用官服样例里原作者的署名，
    # 玩家看到的每一份食物/饮料都顶着别人的名字。
    # 标本（类别 71）的署名是玩家自定义的标本名，由下面的 SPECIMEN 分支
    # 写入，这里不能清掉。
    if "coaedglnojk" in fields and item_class != SPECIMEN_CLASS:
        fields["coaedglnojk"] = instance_maker(guid)
    if item_class == CARD_CLASS and type_id == CARD_TYPE:
        # 随机赠卡没有与其鱼种对应的捕获记录。始终清掉样例来源鱼，
        # 包括 keep_nested=True 的登录/推送路径，避免复制别人的鱼获，
        # 或把历史诊断用的 11301 鱼护包装条目带进背包。
        fields[CARD_SOURCE_FISH_FIELD] = None
    # 顶层对象上的其它 guid 都是跨物品引用（鱼竿的线、钓组…），单件购买时
    # 目标物品不存在，必须清空；嵌套子物品的 guid 保留并换新。
    _clear_link_guids(lay, sample_type, fields, keep=(dtomodel.FIELD_GUID,))
    _refresh_guids(lay, sample_type, fields, keep=(dtomodel.FIELD_GUID,),
                   keep_values=frozenset({guid}), seed=guid)
    if item_class == SPECIMEN_CLASS and type_id == SPECIMEN_TYPE:
        # Native class-71 factory: 0x18792a3 -> lcadlijehco ctor 0xc60480.
        # The source is an owned catch, preserved separately from the new item GUID.
        if not feed or not feed.get("specimen_fish"):
            return None
        from rf4server import keepnet
        source = dict(feed["specimen_fish"])
        source["guid"] = bytes.fromhex(source["guid"])
        fish = keepnet.element_for(source)
        fields["peipahjmida"] = dtomodel.decode_value(lay, fish, 0)[1]
        fields["coaedglnojk"] = feed.get("specimen_name") or ""
        fields["nkebgeoajep"] = 0  # Native constructor default; no guessed enum.
    # 拟饵钩子：出厂钩的 guid 固定成「拟饵 guid + 槽位」派生值，客户端
    # 换钩（15/1/15/2）里带的就是这些 guid，服务端才能反查槽位；玩家换过
    # 的钩子按 lure_hooks 记录覆盖。
    if item_class == LURE_CLASS:
        _apply_lure_hooks(lay, fields, guid, hooks, system_id)
    # 竿梢必须在编码前写入 fields：飞德/派克竿 DTO 的 kjphlnnlflh 是竿梢
    # systemId，手杆骨架里是 null，不补的话详情页没有竿梢。
    if type_id == ROD_TYPE and not fields.get("kjphlnnlflh"):
        tip = rod_tip(system_id)
        if tip:
            fields["kjphlnnlflh"] = tip
    if type_id == TICKET_NET_TYPE:
        # 船票（类别 39）的租用状态写在这两个字段里，见文件顶部常量。
        # 这里只写「新建的、未使用的票」（+0x7c=false）；已经起租的票由
        # `handlers._element_for_guid` 按 inventory.used_at 用
        # `set_ticket_state(element, True, 起租基准)` 覆盖成使用中版本，
        # 4/5、4/22、3/7 三条下发路径都走那一处，状态必须一致。
        fields[TICKET_ACTIVE_FIELD] = False
        fields[TICKET_EXPIRES_FIELD] = 0
    # 引线的内嵌材料最后写：必须在 _clear_nested / _refresh_guids 之后，
    # 否则子对象会被清掉或 guid 被换成随机值。手工产物用实例记录，
    # 商店成品用 data/leader_mats.json 的默认材料。
    if item_class == LEADER_CLASS:
        _apply_leader_mats(lay, fields, guid, system_id)
    body = dtomodel.encode_body(lay, sample_type, fields)
    element = b"\x01" + struct.pack("<I", type_id) + body
    # 钓组状态必须在「刷新子物品 guid」之后写回：rig 组件数组里引用的是
    # 背包物品实例 guid，不能被乱改成随机值。
    if type_id == ROD_TYPE:
        state = rig if (rig and rig.get("type")) else None
        default = rig_default_for(system_id, def_index)
        if state is None and default is not None:
            # 出厂钓组只有类型，组件数组为空（官服样例的 kifjgajijkb 也是
            # 空数组）；rig_default 里的 “类别+槽位” 只是该型号可用的槽位表，
            # 不能当组件写进去。
            state = {"type": default.get("type"), "name": default.get("name"),
                     "comps": []}
            if rig:  # 玩家有配件记录但没类型：保留组件，只补类型
                state["comps"] = rig.get("comps") or []
        if state is not None:
            fixed = apply_rig(element, state)
            if fixed is not None:
                element = fixed
    return element


_STORE_INDEX: dict[int, list[str]] | None = None


def store_items_of_class(item_class: int, limit: int = 1) -> list[str]:
    """商店里属于该类别的前若干个 systemId（调试/探测用）。"""
    global _STORE_INDEX
    if _STORE_INDEX is None:
        _STORE_INDEX = {}
        defs = _load_defs()
        try:
            store = json.load(open(os.path.join(DATA_DIR, "store_items.json"), encoding="utf-8"))
        except OSError:
            store = {"stores": {}}
        for rows in store.get("stores", {}).values():
            for row in rows:
                sid = row[0] if isinstance(row, (list, tuple)) else row.get("systemId")
                hit = defs.get(sid or "")
                if not hit:
                    continue
                bucket = _STORE_INDEX.setdefault(int(hit[1]), [])
                if sid not in bucket:
                    bucket.append(sid)
    return _STORE_INDEX.get(int(item_class), [])[:limit]


def build_push_payload(system_id: str, guid: bytes, count: int | None = None,
                       type_override: int | None = None,
                       raw_sample: bool = False,
                       keep_nested: bool = True,
                       allow_bare: bool = True,
                       container: int | None = None,
                       hooks: list[tuple[int, bytes, str]] | None = None,
                       rig: dict | None = None,
                       feed: dict | None = None) -> bytes | None:
    """4/22 推送 payload：数组头 + u16 数量 + 元素 + 单个尾字节。"""
    element = build_element(system_id, guid, count=count,
                            type_override=type_override, raw_sample=raw_sample,
                            keep_nested=keep_nested, allow_bare=allow_bare,
                            container=container, hooks=hooks, rig=rig,
                            feed=feed)
    if element is None:
        return None
    # 杆架（类别 79）：4/22 也必须带咬钩信号器数组。购买/制作后的首推走
    # 这里直接用模板骨架，不经过 handlers._finish_element，不补的话客户端
    # 拿到的是 SFR-123 骨架（miecmmbpolk=23、cfpajgilkng=null），
    # RDIII 详情页的信号器面板就是空的（2026-11-08 实测）。
    if (len(element) >= 5 and element[0] == 0x01
            and int.from_bytes(element[1:5], "little") == ROD_POD_TYPE):
        fixed = apply_rod_pod_alarms(element)
        if fixed is not None:
            element = fixed
    return PUSH_HEAD + struct.pack("<H", 1) + element + PUSH_TAIL


def element_to_obj(element: bytes) -> dict | None:
    """把「带类型值」的物品元素解码成可重新编码的 dict。

    3/30 这类集合响应需要按账号状态重建数组，元素本身来自 4/5 模板或
    ``_element_for_guid`` 构造结果，解码后原样塞进数组即可，避免手拼字节。
    """
    if len(element) < 5 or element[0] != 0x01:
        return None
    lay = layouts()
    tid = struct.unpack_from("<I", element, 1)[0]
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    fields.pop("_off", None)
    return {"type": tid, "fields": fields}


def encode_object_array(elements: list[bytes], name: str = "61") -> bytes:
    """把物品元素编码成 ``03 02 "61" u16 count 元素…`` 数组。

    数组名必须是客户端类型解析器注册的 ``"61"``（onobdmohahp 元素名），
    换成别的名字客户端会按错误类型解析并断线。
    """
    lay = layouts()
    objs = [element_to_obj(el) for el in elements]
    objs = [obj for obj in objs if obj is not None]
    return dtomodel.encode_value(lay, {"name": name, "items": objs})
