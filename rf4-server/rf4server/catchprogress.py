"""Fish-result experience and level-up data in the native 801 response.

The result panel reads 813.fjjpipgimlc (310), not the profile XP difference.
310.chcoimbpmbc is this catch's XP; iamiobmnmlo is the number of levels gained.
The client applies 801.bjipldipkph before constructing the panel, so deliver its
after-award profile in the same response instead of sending an early 2/1 push.
"""

from __future__ import annotations

from functools import lru_cache
import math
import struct

from rf4proto import phoenix as px
from rf4server import dtomodel, travel


RULER_FIELDS = {
    "valuable_g": "npcplhcecoo", "trophy_g": "gcfbpdfcdil",
    "super_g": "neknpkeljld", "absolute_g": "mjccpipjmbe",
    "pond_g": "jkjoaibjnpf", "weekly_g": "jnhhafmonen",
    "personal_g": "cljakkphone",
}
SKILL_CATEGORIES = frozenset((1, 2, 3, 11))
# njhhjeijlim (0xb06b40) orders hgjpmjhjkgg network attributes by ID,
# assigning ordinal aliases. nkofbcpjnam (ID 11000) is ordinal 245.
# oglgfaidkei.kgaicclaghm (0x5028c0) writes marker 7, str8 alias,
# UInt16 count and raw Int32 enum values, without per-element type markers.
SKILL_ENUM_HEADER = b"\x07\x03245"


@lru_cache(maxsize=1)
def _layouts() -> dtomodel.Layouts:
    layouts = dtomodel.Layouts()
    # The generic extractor missed this value type inside fish DTO25.
    # bncmdhbgahe.write (0xa11b70) / read (0xa11bd0) serialize exactly
    # three Int32s, in native unboxed offsets +4,+0,+8 (boxed +20,+16,+24).
    layouts.by_type[600] = {
        "dto": "femgofgonap", "type_ids": [600],
        "fields": [
            {"name": name, "kind": "val", "ctype": "System.Int32", "size": 4, "off": off}
            for name, off in (("beoopenpagb", 20), ("haajpciicbp", 16), ("pocpinajlbj", 24))
        ],
    }
    # 306（mocgolkdmnh）是上鱼结算面板的加成行。通用布局按内存偏移排字段，
    # 和客户端写入器 nkoicoaemen.write(0x673750) 的实际顺序不同：
    #   enum 字节 fopbhlmkcpe → Int32 knhkjpdnldl → Int64 pafgjdfomlj
    #   → Single cfchmikbcpd → str32 hgefgofokjb
    # 官服 14/4 抓包里 pgnhniiedkf 的三条样本（enum=4/5/7、其余为 0、
    # 字符串是 0x7fffffff null）逐字节符合这个顺序；按偏移顺序解会得到
    # enum=0 的无效值。这里显式覆盖，供 inject() 计算后续字段跨度。
    layouts.by_type[306] = {
        "dto": "mocgolkdmnh", "type_ids": [306],
        "fields": [
            {"name": "fopbhlmkcpe", "kind": "val", "ctype": "ogabdjigcde", "size": 1, "off": 20},
            {"name": "knhkjpdnldl", "kind": "val", "ctype": "System.Int32", "size": 4, "off": 40},
            {"name": "pafgjdfomlj", "kind": "val", "ctype": "System.Int64", "size": 8, "off": 24},
            {"name": "cfchmikbcpd", "kind": "val", "ctype": "System.Single", "size": 4, "off": 16},
            {"name": "hgefgofokjb", "kind": "str32", "ctype": "System.String", "off": 32},
        ],
    }
    return layouts


def _skip_value(payload: bytes, pos: int, depth: int = 0) -> int:
    if depth > 16:
        raise ValueError("fish-result nesting is too deep")
    travel._check(payload, pos, 1)
    mark = payload[pos]
    if mark == 1:
        travel._check(payload, pos, 5)
        tid = struct.unpack_from("<I", payload, pos + 1)[0]
        layout = _layouts().get(tid)
        if layout is None:
            raise ValueError("unknown fish-result object type")
        pos += 5
        for field in layout["fields"]:
            pos = _skip_field(payload, tid, field, pos, depth + 1)
        return pos
    if mark == 3:
        travel._check(payload, pos, 2)
        pos = travel._check(payload, pos + 2, payload[pos + 1])
        travel._check(payload, pos, 2)
        count = struct.unpack_from("<H", payload, pos)[0]
        pos += 2
        for _ in range(count):
            pos = _skip_value(payload, pos, depth + 1)
        return pos
    if mark == 7:
        if payload[pos:pos + 5] != SKILL_ENUM_HEADER:
            raise ValueError("unexpected catch unlock enum type")
        travel._check(payload, pos, 7)
        count = struct.unpack_from("<H", payload, pos + 5)[0]
        return travel._check(payload, pos + 7, count * 4)
    return travel._skip_value(_layouts(), payload, pos, depth)


def _skip_field(payload: bytes, tid: int, field: dict, pos: int, depth: int = 0) -> int:
    if field["kind"] in ("obj", "arr"):
        return _skip_value(payload, pos, depth)
    return travel._skip_field(_layouts(), tid, field, payload, pos, depth)


def _fields(payload: bytes, tid: int, pos: int, *, through: str | None = None) -> dict:
    spans = {}
    for field in _layouts().get(tid)["fields"]:
        end = _skip_field(payload, tid, field, pos)
        spans[field["name"]] = (pos, end)
        pos = end
        if field["name"] == through:
            break
    return spans


def _spans(payload: bytes) -> tuple[tuple[int, int], tuple[int, int]]:
    if not isinstance(payload, bytes) or payload[:5] != px.enc_object(801, b""):
        raise ValueError("expected a fish-result DTO 801")
    # The server awards exactly one landed fish per response. Refuse ambiguous
    # multi-catch results rather than duplicating one award across their rows.
    if payload[5:12] != b"\x03\x03174\x01\x00" or payload[12:17] != px.enc_object(813, b""):
        raise ValueError("expected one detailed catch in array 174")
    inner = _fields(payload, 813, 17)
    xp_span = inner["fjjpipgimlc"]
    start, end = xp_span
    if payload[start:end] != b"\x00":
        if payload[start:start + 5] != px.enc_object(310, b""):
            raise ValueError("expected catch progress DTO 310")
        unlock_start, unlock_end = _fields(payload, 310, start + 5)["hfahneklkcp"]
        if payload[unlock_start:unlock_end] != b"\x00":
            if payload[unlock_start:unlock_start + 5] != SKILL_ENUM_HEADER:
                raise ValueError("unexpected catch unlock enum array")
            if any(value[0] <= 0 for value in struct.iter_unpack("<i", payload[unlock_start + 7:unlock_end])):
                raise ValueError("invalid catch unlock skill ID")
    fish_start, _ = inner["dgnoilmagpc"]
    if payload[fish_start:fish_start + 5] != px.enc_object(25, b""):
        raise ValueError("expected a landed fish DTO 25")
    outer = _fields(payload, 801, 5)
    if outer["iaimladeglm"][1] != len(payload):
        raise ValueError("unexpected fish-result trailing data")
    profile_span = outer["bjipldipkph"]
    start, end = profile_span
    if payload[start:end] != b"\x00" and payload[start:start + 5] != px.enc_object(307, b""):
        raise ValueError("expected result profile DTO 307")
    return xp_span, profile_span


def validate_profile(profile: bytes) -> None:
    """Check the prepared profile before opening the award transaction."""
    if not isinstance(profile, bytes) or profile[:5] != px.enc_object(307, b""):
        raise ValueError("expected an after-award profile")
    end = travel._skip_body(_layouts(), 307, profile, 5)
    if end != len(profile):
        raise ValueError("invalid after-award profile length")


def validate(payload: bytes) -> None:
    """Validate replacement boundaries before committing the catch award."""
    _spans(payload)


def read_progress(payload: bytes) -> dict:
    (start, _), _ = _spans(payload)
    if payload[start] == 0:
        return {}
    spans = _fields(payload, 310, start + 5)
    fields = {}
    for name, fmt in (("chcoimbpmbc", "<q"), ("iamiobmnmlo", "<i"),
                      ("ndnngghaelp", "<B"), ("ooahcfmdjec", "<f"),
                      ("cgpjmblcjif", "<i")):
        fields[name] = struct.unpack_from(fmt, payload, spans[name][0])[0]
    pos, stop = spans["hfahneklkcp"]
    if payload[pos:stop] == b"\x00":
        fields["hfahneklkcp"] = None
    else:
        if payload[pos:pos + 5] != SKILL_ENUM_HEADER:
            raise ValueError("unexpected catch unlock array")
        fields["hfahneklkcp"] = {"name": "245", "items": [
            value[0] for value in struct.iter_unpack("<i", payload[pos + 7:stop])]}
    pos, _ = spans["dmcgapifbdm"]
    _, fields["dmcgapifbdm"], _ = dtomodel.decode_value(_layouts(), payload, pos)
    return fields


def _ruler_replacements(payload: bytes, ruler: dict) -> list:
    spans = _fields(payload, 813, 17)
    changes = []
    if not isinstance(ruler, dict) or any(key not in ruler for key in RULER_FIELDS):
        raise ValueError("ruler requires all three thresholds and four record weights")
    for key, name in RULER_FIELDS.items():
        value = ruler[key]
        if type(value) is not int or not 0 <= value < 2**31:
            raise ValueError("ruler weights must be nonnegative Int32 grams")
        changes.append((spans[name], struct.pack("<i", value)))
    return changes


def rewrite_ruler(payload: bytes, ruler: dict) -> bytes:
    """Write species thresholds and real records into the seven native marks."""
    _spans(payload)
    out = bytearray(payload)
    for (start, stop), value in _ruler_replacements(payload, ruler):
        out[start:stop] = value
    validate(bytes(out))
    return bytes(out)


def _skill_values(awards, primary_category):
    if primary_category is not None and (type(primary_category) is not int or primary_category not in SKILL_CATEGORIES):
        raise ValueError("unsupported primary fishing skill category")
    selected, unlocked, seen = [], set(), set()
    for change in awards or ():
        if not isinstance(change, dict):
            raise ValueError("invalid catch skill award")
        category, gain = change.get("category"), change.get("gain")
        if type(category) is not int or category not in SKILL_CATEGORIES:
            raise ValueError("unsupported fishing skill category")
        if type(gain) not in (int, float) or not math.isfinite(gain) or not 0 <= gain <= 200:
            raise ValueError("invalid catch skill percentage gain")
        if category in seen:
            raise ValueError("duplicate catch skill category")
        seen.add(category)
        if gain > 0:
            selected.append(change)
        for skill in change.get("unlocks", ()):
            if type(skill) is not int or not 0 < skill < 2**31:
                raise ValueError("invalid unlock skill ID")
            if gain <= 0:
                raise ValueError("unlock notification requires a skill gain")
            unlocked.add(skill)
    if len(unlocked) > 0xFFFF:
        raise ValueError("too many skill unlocks")
    primary = next((row for row in selected if row["category"] == primary_category),
                   selected[0] if selected else None)
    category = primary["category"] if primary else 0
    gain = float(primary["gain"]) if primary else 0.0
    unlocks = (SKILL_ENUM_HEADER + struct.pack("<H", len(unlocked))
               + b"".join(struct.pack("<i", skill) for skill in sorted(unlocked))) if unlocked else b"\x00"
    return category, gain, unlocks


def _validate_categories(raw: bytes) -> None:
    if not isinstance(raw, bytes) or raw[:5] != b"\x03\x03121":
        raise ValueError("expected a native skill category array 121")
    travel._check(raw, 5, 2)
    count = struct.unpack_from("<H", raw, 5)[0]
    pos, categories = 7, set()
    for _ in range(count):
        if raw[pos:pos + 5] != px.enc_object(312, b""):
            raise ValueError("expected a skill category DTO 312")
        end = _skip_value(raw, pos)
        category = raw[pos + 5]
        progress = struct.unpack_from("<f", raw, pos + 6)[0]
        if not 1 <= category <= 11 or category in categories or not math.isfinite(progress) or progress < 0:
            raise ValueError("invalid or duplicate skill category")
        categories.add(category)
        pos = end
    if pos != len(raw):
        raise ValueError("unexpected skill array trailing data")


def _append_card_reward(raw: bytes, card: dict) -> bytes:
    """801.iingicaldbk feeds blehdkolhfl.kjkpjnjdahl and stack_item_tcard.

    Keep every existing award byte intact. Native container 18 with no parent
    places this independent card in the profile's pending-card storage.
    """
    if not isinstance(card, dict) or card.get("type") != 11301:
        raise ValueError("expected a native trading card DTO 11301")
    fields = card["fields"]
    guid = fields.get(dtomodel.FIELD_GUID)
    if (not isinstance(guid, bytes) or len(guid) != 16
            or fields.get(dtomodel.FIELD_CONTAINER) != 18
            or fields.get("odflendafcg") is not None):
        raise ValueError("catch card requires its saved GUID and unparented card storage")
    encoded = dtomodel.encode_value(_layouts(), card)
    if raw == b"\x00":
        return b"\x03\x0261\x01\x00" + encoded
    if raw[:4] != b"\x03\x0261" or len(raw) < 6:
        raise ValueError("expected catch new-item array 61")
    count = struct.unpack_from("<H", raw, 4)[0]
    pos = 6
    for _ in range(count):
        end = _skip_value(raw, pos)
        if raw[pos:pos + 5] == px.enc_object(11301, b""):
            start, stop = _fields(raw, 11301, pos + 5)[dtomodel.FIELD_GUID]
            if raw[start:stop] == guid:
                return raw
        pos = end
    if pos != len(raw) or count == 0xFFFF:
        raise ValueError("invalid or full catch new-item array")
    return raw[:4] + struct.pack("<H", count + 1) + raw[6:] + encoded


BONUS_TYPE = 306
BONUS_ARRAY_ALIAS = b"115"

# 310 pblgcopjhff.dmcgapifbdm（jmdgdopocdp[]，数组别名 "31"）是结算面板底部
# 「奖励」行的清单：客户端 nhmpebihacm 遍历它，只有中间字段 fopbhlmkcpe == 9
# 的元素才建一行（RUIPlayerProgressStackItemExpBonus）。
# 数组声明类型是 jmdgdopocdp（只有 3 个枚举字段），但元素实际按 jfjklaifgle
# （网络类型 111）序列化：多出经验值 Int64、百分比 Single 和来源物品 Guid，
# 正好对应官服截图「奖励 +4 XP ML 渔具」的三项数据。
RESULT_BONUS_ITEM_ALIAS = b"31"
RESULT_BONUS_ITEM_TYPE = 111
RESULT_BONUS_ITEM_KIND = 9


def encode_bonus_rows(rows) -> bytes:
    """把经验加成行编码成 801.pgnhniiedkf（mocgolkdmnh[]）。

    字段顺序照客户端写入器 0x673750：enum 字节、Int32、Int64、Single、str32。
    ``type`` 是客户端 ogabdjigcde 枚举（酒兴 / 经验加倍 等），只影响显示；
    ``percent`` 是百分点（27.5 = +27.5%），经验总额已经含倍率，面板按行展示。
    """
    if not rows:
        return b"\x00"
    body = bytearray(b"\x03\x03" + BONUS_ARRAY_ALIAS + struct.pack("<H", len(rows)))
    for row in rows:
        kind = row.get("type")
        if type(kind) is not int or not 1 <= kind <= 0xFF:
            raise ValueError("bonus row type must be a byte enum")
        percent = float(row.get("percent"))
        if not math.isfinite(percent) or not 0 <= percent <= 1_000_000:
            raise ValueError("bonus row percent must be a finite nonnegative float")
        int32 = int(row.get("int32") or 0)
        int64 = int(row.get("int64") or 0)
        if not -(2 ** 31) <= int32 < 2 ** 31 or not -(2 ** 63) <= int64 < 2 ** 63:
            raise ValueError("bonus row numeric fields out of range")
        body += b"\x01" + struct.pack("<I", BONUS_TYPE)
        body += struct.pack("<B", kind)        # fopbhlmkcpe
        body += struct.pack("<i", int32)       # knhkjpdnldl
        body += struct.pack("<q", int64)       # pafgjdfomlj
        body += struct.pack("<f", percent)     # cfchmikbcpd
        # hgefgofokjb（str32）：官服样例是 null。客户端 cmeohkcpjge 上的记录卡片
        # 只按枚举取本地化文案，不读这个字符串；保留可填文本的口子便于后续实验。
        body += px.enc_str32(row.get("text") or None)
    return bytes(body)


REWARD_TYPE = 811
# 801.jofdadhnlgd（plhpmhpadcg[]，别名 "173"，2026-11-09 从客户端类型表实测）。
# 写入顺序照客户端写入器 0xbkmnmjcfbic cmjcbaheigb 0xf51670：
#   fjfejmomhed 枚举(1) → kbobbfmmibp Int32 → nbkhfhenbag 物品数组
#   → fmpbnollnmf 物品数组
REWARD_ARRAY_ALIAS = b"173"
# 旧的 5004（kkdcklpbnek）编码保留一份，实测结算面板不消费它。
BONUS_CARD_TYPE = 5004
BONUS_CARD_ALIAS = b"201"


def encode_reward_rows(rows, alias: bytes = REWARD_ARRAY_ALIAS) -> bytes:
    """把上鱼结算的「奖励」卡片编码成 801.jofdadhnlgd（plhpmhpadcg[]，811）。

    ``fjfejmomhed`` 是 ehbdkjmbdee 枚举（7 个成员，与 kDlg_Catched_Bonus_*
    前七类的行序一致），``kbobbfmmibp`` 是这张卡的经验值；两个物品数组分别
    是来源物品和奖励物品，官服样本里可空。
    """
    if not rows:
        return b"\x00"
    if not isinstance(alias, bytes) or not alias.isdigit() or len(alias) > 3:
        raise ValueError("reward array alias must be a short decimal byte string")
    body = bytearray(b"\x03\x03" + alias + struct.pack("<H", len(rows)))
    for row in rows:
        kind = row.get("type")
        if type(kind) is not int or not 0 <= kind <= 0xFF:
            raise ValueError("reward row type must be a byte enum")
        amount = row.get("xp")
        if type(amount) is not int or not -(2 ** 31) <= amount < 2 ** 31:
            raise ValueError("reward row xp must be a nonnegative Int32")
        body += b"\x01" + struct.pack("<I", REWARD_TYPE)
        body += struct.pack("<B", kind)        # fjfejmomhed
        body += struct.pack("<i", amount)      # kbobbfmmibp
        body += b"\x00"                        # nbkhfhenbag（来源物品，可空）
        body += b"\x00"                        # fmpbnollnmf（奖励物品，可空）
    return bytes(body)


def encode_bonus_card_rows(rows, alias: bytes = BONUS_CARD_ALIAS) -> bytes:
    """旧的 5004（kkdcklpbnek）编码。``cpmeihcedob`` 实测结算面板不读，仅留档。"""
    if not rows:
        return b"\x00"
    body = bytearray(b"\x03\x03" + alias + struct.pack("<H", len(rows)))
    for row in rows:
        body += b"\x01" + struct.pack("<I", BONUS_CARD_TYPE)
        body += struct.pack("<H", int(row.get("type") or 0))
        body += b"\x00"
        body += struct.pack("<q", int(row.get("xp") or 0))
    return bytes(body)


def _reward_span(payload: bytes) -> tuple[int, int]:
    """定位 801.jofdadhnlgd（plhpmhpadcg[]）的字节区间（模板里恒为 null）。"""
    return _fields(payload, 801, 5)["jofdadhnlgd"]


def encode_result_bonus_items(rows, alias: bytes = RESULT_BONUS_ITEM_ALIAS) -> bytes:
    """把奖励行清单编码成 310.dmcgapifbdm（jmdgdopocdp[]，别名 "31"）。

    元素体按 jfjklaifgle（type 111）：``liampcgfchp``（奖励类型枚举）、
    ``fopbhlmkcpe``（实测只有 9 才被 ``nhmpebihacm`` 建成「奖励」行）、
    ``jgjhipncckj``（布尔）、``eockhcinafl``（这张卡的经验值）、
    ``kdhkgjcjpel``（百分比）和 ``cahhdnicmbn``（来源物品 Guid）。
    空清单返回模板里的空数组，保持官服样本的字节。
    """
    if not rows:
        return b"\x03\x02" + alias + b"\x00\x00"
    body = bytearray(b"\x03\x02" + alias + struct.pack("<H", len(rows)))
    for row in rows:
        kind = row.get("kind")
        if type(kind) is not int or not 0 <= kind <= 0xFF:
            raise ValueError("result bonus item kind must be a byte enum")
        xp = int(row.get("xp") or 0)
        if not 0 <= xp < 2 ** 63:
            raise ValueError("result bonus item xp out of range")
        percent = float(row.get("percent") or 0.0)
        if not math.isfinite(percent) or not 0 <= percent <= 1_000_000:
            raise ValueError("result bonus item percent must be a finite nonnegative float")
        guid = row.get("guid") or b"\x00" * 16
        if not isinstance(guid, bytes) or len(guid) != 16:
            raise ValueError("result bonus item guid must be 16 bytes")
        body += b"\x01" + struct.pack("<I", RESULT_BONUS_ITEM_TYPE)
        # 写入顺序照客户端写入器 ffjmgigkjdg.cmjcbaheigb（0x123f5f0）：
        # kdhkgjcjpel(4) → cahhdnicmbn(16) → eockhcinafl(8)
        # → fopbhlmkcpe(1) → liampcgfchp(1) → jgjhipncckj(1)，共 31 字节。
        body += struct.pack("<f", percent)
        body += guid
        body += struct.pack("<q", xp)
        body += bytes((RESULT_BONUS_ITEM_KIND, kind, 1 if row.get("flag") else 0))
    return bytes(body)


def inject(payload: bytes, xp: dict, profile: bytes, *, skill_awards=None,
           skill_categories: bytes | None = None, ruler: dict | None = None,
           primary_category: int | None = None, card_reward: dict | None = None,
           bonus_rows=None, reward_rows=None, reward_alias=None,
           result_bonus_items=None, base_xp: int | None = None) -> bytes:
    """Update catch progress and append a fresh album reward to native result items."""
    xp_span, profile_span = _spans(payload)
    gain, levels = xp["catch_xp"], xp["levels_gained"]
    if type(gain) is not int or not 0 <= gain < 2**63:
        raise ValueError("catch experience must be a nonnegative Int64")
    if type(levels) is not int or not 0 <= levels < 2**31:
        raise ValueError("level delta must be a nonnegative Int32")
    points = xp.get("skill_points_gained", 0)
    if type(points) is not int or not 0 <= points < 2**31:
        raise ValueError("skill point gain must be a nonnegative Int32")
    validate_profile(profile)
    category, skill_gain, unlocks = _skill_values(skill_awards, primary_category)
    # 官服结算界面「点数经验」只放捕鱼本身的经验，酒/渔具等奖金由奖励卡
    # 各自列出，客户端把两者相加显示「总共经验点数」。base_xp 给了就写它，
    # 没给仍写本次获得的总经验（老路径）。
    shown_xp = gain if base_xp is None else int(base_xp)
    if type(shown_xp) is not int or not 0 <= shown_xp < 2**63:
        raise ValueError("shown catch experience must be a nonnegative Int64")
    progress = px.enc_object(310, struct.pack("<qiBf", shown_xp, levels, category, skill_gain)
                             + unlocks + struct.pack("<i", points)
                             + encode_result_bonus_items(result_bonus_items))
    changes = [(xp_span, progress), (profile_span, profile)]
    if skill_categories is not None:
        _validate_categories(skill_categories)
        changes.append((_fields(payload, 801, 5)["fmnfmoeopif"], skill_categories))
    if ruler is not None:
        changes.extend(_ruler_replacements(payload, ruler))
    if card_reward is not None:
        span = _fields(payload, 801, 5)["iingicaldbk"]
        changes.append((span, _append_card_reward(payload[span[0]:span[1]], card_reward)))
    if bonus_rows:
        span = _fields(payload, 801, 5)["pgnhniiedkf"]
        changes.append((span, encode_bonus_rows(bonus_rows)))
    if reward_rows:
        alias = REWARD_ARRAY_ALIAS if reward_alias is None else reward_alias
        changes.append((_reward_span(payload), encode_reward_rows(reward_rows, alias)))
    out = bytearray(payload)
    for (start, stop), value in sorted(changes, reverse=True):
        out[start:stop] = value
    result = bytes(out)
    validate(result)
    return result
