"""Native permanent qualification catalogue and account progress wire values.

28/1 and 28/2 return typed objects directly, without a blob envelope. The
recorded 28/2 belongs to another account and contains an expired event invoice;
account progress is rebuilt from this server's qualified catches.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import struct

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, items
from rf4server.fishids import wire_species_id
from rf4state import catchtime, qualificationawards


MINIMUM_LEVEL = 10  # pdmmfipdfkb.mfbljnemjnh, native RVA 0xca7e10.
_DATA = Path(__file__).resolve().parents[1] / "data" / "qualification_defs.json"
_THRESHOLDS = Path(__file__).resolve().parents[1] / "data" / "fish_thresholds.json"
_PRICES = Path(__file__).resolve().parents[1] / "data" / "fish_prices.json"


@lru_cache(maxsize=1)
def _catalogue():
    data = json.loads(_DATA.read_text(encoding="utf-8"))
    payload = bytes.fromhex(data["wire_catalogue_hex"])
    identifiers = frozenset(row["id"] for row in data["qualifications"])
    if (identifiers != frozenset(range(1, 9))
            or payload[:6] != px.enc_object(5011, b"\x00")
            or hashlib.sha256(payload).hexdigest()
            != data["source"]["wire_catalogue_sha256"]):
        raise ValueError("invalid permanent qualification catalogue")
    return payload, identifiers


def catalogue_reply() -> bytes:
    """Keep native tasks, conditions, rewards and aliases byte-for-byte.

    Zero retains the native automatic public qualification badge selection.
    It does not select or unlock a category in the task explorer.
    """
    payload, _ = _catalogue()
    return payload


def _request_body(args: bytes) -> bytes:
    if not isinstance(args, bytes):
        raise RpcError("资格任务请求参数无效。")
    return args[len(px.REQUEST_PREFIX):] if args.startswith(px.REQUEST_PREFIX) else args


def validate_no_arguments(args: bytes) -> None:
    # Empty bytes are used by internal dispatch callers. Native requests carry
    # a zero count, flags and tail; unrelated account IDs must not be accepted.
    if _request_body(args) not in (b"", b"\x00\x00\x00", b"\x00\x00\x01"):
        raise RpcError("资格任务请求参数无效。")


def badge_objects(userid) -> list[dict]:
    """Completed qualification stages for the profile's 5010 badge array.

    2003.njbceopennj carries nilojekmnip[]; RUIProfileQualificationsExplorerPanel
    lists them and RUIProfileQualificationTableItemView renders name, rank and
    date. Category id, stage number and FILETIME completion time are native.
    """
    return [{"type": 5010, "fields": {
        "fopbhlmkcpe": int(row["qualification_id"]),
        "mkmfmjoeaem": int(row["stage"]),
        "djklnnfnalh": catchtime.filetime(row["awarded_at"]) if row["awarded_at"] else 0,
    }} for row in qualificationawards.badges(userid)]


def _empty_array(alias: int) -> bytes:
    return b"\x03" + px.enc_str8(str(alias)) + px.u16(0)


@lru_cache(maxsize=1)
def _fish_names() -> dict[str, str]:
    """鱼种 systemId -> 中文名。

    ``fish_thresholds.json`` 覆盖 252 种；``fish_prices.json`` 按地图收录
    611 条，含阈值表没有的鱼。两表都缺时显示 systemId 本身。
    """
    names: dict[str, str] = {}
    try:
        table = json.loads(_PRICES.read_text(encoding="utf-8"))
        for rows in (table.get("places") or {}).values():
            for species, row in (rows or {}).items():
                name = str((row or {}).get("name_cn") or "")
                if name:
                    names.setdefault(species, name)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        table = json.loads(_THRESHOLDS.read_text(encoding="utf-8"))
        for species, row in (table.get("fish") or {}).items():
            name = str((row or {}).get("name_cn") or "")
            if name:
                names.setdefault(species, name)
    except (OSError, ValueError, AttributeError):
        pass
    return names


def _fish_name(species: str) -> str:
    table = _fish_names()
    for key in (species, species.replace("_", "."), species.replace(".", "_")):
        name = table.get(key)
        if name:
            return name
    return species


def progress_reply(userid=None, connection=None) -> bytes:
    """Return native DTO5003 with recorded condition progress and no event invoice."""
    return px.enc_object(5003, _progress_body(userid, connection))


def progress_object(userid=None, connection=None, conditions=None) -> dict:
    """28/2 的同一个 DTO5003，供 14/4 的上鱼结算界面使用。

    ``deocnichdpi.gjadbgfnnef``（801 的资格进度字段）就是 mkooaaknoee，
    客户端 ``gnpoalgmakh.eiajfagcpfm.cpmeihcedob`` 用它刷新上鱼界面的
    任务进度/“任务完成”提示。模板里这一段是空的，所以以前上鱼只看得到
    普通结算，看不到资格任务。

    ``conditions`` 给定时只返回这些条件（本次鱼推进到的阶段），否则返回
    全量。上鱼界面只该提示本次相关的任务，不能把历史任务全弹一遍。
    """
    return {"type": 5003,
            "fields": _decoded_progress_body(userid, connection, conditions)}


def _decoded_progress_body(userid, connection=None, conditions=None) -> dict:
    """结构化版本（dtomodel 能直接编码），字段顺序与原生序列化器一致。"""
    catches = {}
    all_conditions = {}
    for row in qualificationawards.progress(userid, connection) if userid is not None else ():
        if conditions is not None and row["condition_id"] not in conditions:
            continue
        guid = bytes(row["guid"])
        all_conditions.setdefault(row["condition_id"], []).append(row)
        if guid not in catches:
            species = row["species"]
            catches[guid] = {"type": 5005, "fields": {
                "cahhdnicmbn": guid, "cemjmlpafmc": row["place"],
                "gkfbafmbpam": row["grade"], "dhlkahnodoo": row["weight_g"] / 1000,
                "hkgndoipdlc": row["length_m"], "dhmdgifbcme": row["rig_type"],
                "cdhcchllalj": wire_species_id(species),
                # djjaaijiamp 是鱼饵：RUIQualificationFishTableItemView
                # .jfbjamcjcak（RVA 0xf02890）读 DTO5005+0x28，按 ';'
                # 分段后取第一段查物品定义（类别 27 = 鱼饵 / 17 = 拟饵），
                # 再把本地化名称加入 m_details。以前没填，任务详情只显示
                # 鱼名；填上后详情里能看到这条鱼用的饵。
                "djjaaijiamp": row["bait"] or None,
                # RUIQualificationFishTableItemView.OnInvalidate 的标题优先读
                # kdihicjpggi（已本地化文本），为空才回退到 cemjmlpafmc（水域
                # key，会被翻译成地图名）。原来不填这一项，任务详情只显示
                # “克马羚诺也湖”，看不到钓到的是什么鱼。
                "kdihicjpggi": _fish_name(species),
                # oajeeklppia 是鱼图 key 的主体：客户端
                # pgadiedjfkc_eefiicolpif 拼成 "Previews/<skin>_s|_m|_b"
                # （grade 1/2/3-4 选 s/m/b），resources.assets 里每条鱼都有
                # <species>_s/_m/_b 贴图。为空时客户端退化为用 place，
                # 结果只显示到 No image。
                "oajeeklppia": wire_species_id(species),
            }}
    tasks = []
    targets = qualificationawards.targets()
    for condition, rows in all_conditions.items():
        target = targets.get(condition)
        if not target:
            continue
        # 完成时刻是达到目标数量那一条鱼的时间，不是该条件下最后一条。
        completed = (catchtime.filetime(rows[target - 1]["caught_at"])
                     if len(rows) >= target and rows[target - 1]["caught_at"] else 0)
        tasks.append({"type": 5004, "fields": {
            "cahhdnicmbn": condition,
            "aknbobdjjnk": {"guids": [bytes(row["guid"]) for row in rows]},
            "mdgfipapfpl": completed,
        }})
    return {
        "omkaicmkgkd": {"type": 5012, "fields": {
            "johbncgkime": {"name": "210", "items": []}}},
        "aknbobdjjnk": {"name": "202", "items": list(catches.values())},
        "cpmeihcedob": {"name": "201", "items": tasks},
    }


def _progress_body(userid, connection=None) -> bytes:
    return dtomodel.encode_body(items.layouts(), 5003,
                                _decoded_progress_body(userid, connection))
