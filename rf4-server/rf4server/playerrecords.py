"""Personal profile records from persistent, account-scoped catch history.

24/18 returns a Phoenix blob containing type 2003, whose statistics are type
321 and whose fish records are type 320. 24/19 similarly wraps public type
2002. These are binary objects, unlike the 24/20 and 24/21 JSON leaderboards.
"""
from __future__ import annotations

from functools import lru_cache
import struct

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import cardcollection, dtomodel, items, profileawards, qualifications, trophytables
from rf4server.fishids import wire_species_id
from rf4state import catchtime, playerrecords as state, playerstats, progression


INT32_MAX = (1 << 31) - 1
INT64_MAX = (1 << 63) - 1


@lru_cache(maxsize=1)
def _layouts():
    return dtomodel.Layouts()


def _object(tid, **fields):
    return {"type": tid, "fields": fields}


def _array(name, values=()):
    return {"name": str(name), "items": list(values)}


def _i32(value):
    return min(INT32_MAX, max(0, int(value or 0)))


def _i64(value):
    return min(INT64_MAX, max(0, int(value or 0)))


def requested_userid(args: bytes) -> int:
    if args.startswith(px.REQUEST_PREFIX):
        args = args[len(px.REQUEST_PREFIX):]
    # Native 24/19 boxes System.Int32 (@604be2), whose serializer @a899b9
    # writes 0x10. Retain 0x0d for older local tools; both require a positive
    # signed 32-bit ID. Do not accept arbitrary extra account fields.
    if (len(args) != 8 or args[:2] != b"\x01\x00"
            or args[2] not in (0x0d, 0x10) or args[-1] not in (0, 1)):
        raise RpcError("个人主页请求参数无效。")
    userid = struct.unpack_from("<i", args, 3)[0]
    if userid <= 0:
        raise RpcError("个人主页账号无效。")
    return userid


def _snapshot(userid):
    progression.session_touch(userid)
    try:
        result = state.profile(userid)
    except LookupError:
        raise RpcError("未找到此玩家。") from None
    if not result or not result.get("account"):
        raise RpcError("未找到此玩家。")
    return result


def _bait_class(bait):
    info = items.item_definition(bait) if bait else None
    return info[1] if info and 0 <= info[1] < 128 else 0


def _fish(record, counts=None):
    if record is None:
        return None
    counts = counts or {}
    return _object(320,
        cemjmlpafmc=wire_species_id(record["species"]),
        ijmpmjeogmo=int(record.get("grade") or 0),
        daknlhmlpbj=_i32(record["weight_g"]),
        hkgndoipdlc=float(record.get("length_m") or 0),
        opebcdmjcek=_i64(record.get("xp")),
        hblahbfgngj=_bait_class(record.get("bait")),
        ndmhgbbpoch=record.get("bait"), dlfglmffeah=record.get("place"),
        dgnoilmagpc=catchtime.filetime(record.get("caught_at")),
        ipmijfogljh=_i32(counts.get("total_count")),
        leklbplmgkj=_i32(counts.get("trophy_count")),
        iidphfokfdd=_i32(counts.get("super_count")),
        # nkebgeoajep uses an unrelated client enum, not the fish rarity enum.
        hcfimhgdhfm=0, oajeeklppia=None, nkebgeoajep=0)


def statistics_object(snapshot):
    overall = snapshot["overall"]
    best_xp = snapshot.get("best_xp")
    methods = snapshot.get("best_by_method", {})
    bait_rows = [_object(319, fopbhlmkcpe=_bait_class(row["bait"]),
                         cemjmlpafmc=row["bait"], kpmfeicbogo=None,
                         nomdkkcbclc=_i32(row["total_count"]))
                 for row in snapshot.get("by_bait", []) if row.get("bait")]
    # 统计页「鱼竿种」：客户端 mjbgjbpacbb 把 pbcgilmjibg（竿型枚举）转
    # 本地化名，稀有列自己把星鱼 + 蓝冠相加。
    rod_rows = [_object(316, pbcgilmjibg=int(row["rod_type"]),
                        fbjhcmjdhbm=_i32(row["total_count"]),
                        leklbplmgkj=_i32(row["trophy_count"]),
                        iidphfokfdd=_i32(row["super_count"]))
                for row in snapshot.get("by_rod_type", [])]
    # 「钓组种」：dhmdgifbcme 是 jppmjnahbpo（rig_FloatSimple=1 …）。
    rig_rows = [_object(317, dhmdgifbcme=int(row["rig_type"]),
                        fbjhcmjdhbm=_i32(row["total_count"]),
                        leklbplmgkj=_i32(row["trophy_count"]),
                        iidphfokfdd=_i32(row["super_count"]))
                for row in snapshot.get("by_rig_type", [])]
    # 「食物」页（RUIStatisticsFoodPanel）读 318：只有名称与吃掉次数。
    food_rows = [_object(318, cemjmlpafmc=row["item_id"],
                         nomdkkcbclc=_i32(row["count"]))
                 for row in snapshot.get("eaten", []) if row.get("item_id")]
    # 「制作」页（RUIStatisticsCraftPanel）读 319：类别枚举 + 名称 + 次数。
    craft_rows = [_object(319, fopbhlmkcpe=_bait_class(row["item_id"]),
                          cemjmlpafmc=row["item_id"], kpmfeicbogo=None,
                          nomdkkcbclc=_i32(row["count"]))
                  for row in snapshot.get("crafted", []) if row.get("item_id")]
    return _object(321,
        ipmijfogljh=_i32(overall["total_count"]),
        leklbplmgkj=_i32(overall["trophy_count"]),
        iidphfokfdd=_i32(overall["super_count"]),
        lhfgbohodag=_i32(snapshot.get("activity", {}).get("escaped_fish")),
        pbgialbpnlj=_i32(overall["species_count"]),
        cpenllldpnk=overall["total_weight_g"] / 1000.0,
        aknbobdjjnk=_array(129, (_fish(row["best_catch"], row) for row in snapshot["species"])),
        cchenhmaoaf=_fish(snapshot.get("best_weight")),
        dlfiholkamb=None, gidohknpaaa=None, ogfnepkmcjh=None, nfghicbojmk=0,
        mmmnddljhpl=_fish(best_xp), dpeoohhjfmh=_i64(best_xp.get("xp") if best_xp else 0),
        imngnlddioh=_fish(methods.get("float")), onbbfpfmhni=_fish(methods.get("spin")),
        pioijnhapgi=_fish(methods.get("bottom")),
        kodppdgljcg=_array(125, rod_rows), hihfakalacd=_array(126, rig_rows),
        aencaeapdpp=_array(127, food_rows),
        iplfdflplfp=_array(128, craft_rows), pdfpkmjpmkl=_array(128, bait_rows),
        piamgnkpkle=0)


def statistics_reply(userid: int) -> bytes:
    return dtomodel.encode_value(_layouts(), statistics_object(_snapshot(userid)))


def activity_object(activity, level=0):
    """Native 322: game minutes, broken gear, record cast and orders.

    ``idlonejkjfo`` 与 profile 307 的奖励卡片开关同源：客户端
    RUIPlayerProgressModernWidget 只在它 > 15 时创建资料/结算页的奖励卡，
    因此必须与 ``templates.build_profile`` 的 ``max(level, 16)`` 同口径，
    否则 3/1 资料刷新会把 14/4 写入的值抹成 0。
    """
    cast = None
    if activity.get("cast_distance_m") and activity.get("cast_rod_id"):
        cast = _object(315, cdhmoecfblh=float(activity["cast_distance_m"]),
                       pbcgilmjibg=int(activity["cast_rod_type"]),
                       jbibbkccecg=activity["cast_rod_id"],
                       dgalmklankg=int(activity["cast_reel_type"]),
                       aicdkooicnn=activity["cast_reel_id"])
    return _object(322,
        # Native TimeSpan.FromMinutes(), then 24 game seconds per real second.
        dijnfpacgko=_i32(int(activity.get("online_seconds", 0)) * 24 // 60),
        # >15 才建奖励卡；与 build_profile 一致（最低 16）。
        idlonejkjfo=min(INT32_MAX, max(16, int(level or 0))),
        kcffmbgklni=_i32(activity.get("broken_rods")),
        hdknlnmaibo=_i32(activity.get("broken_reels")), bmddmjhnpgc=cast,
        bnmkchknemg=_i32(activity.get("cafe_orders")),
        okkmgclnoeb=_i32(activity.get("competitions_played")),
        aiihoeiebnc=_i32(activity.get("competitions_won")))


def casting_equipment_types(rod_id, reel_id):
    """Read real rod/reel enums, not item_definition's unrelated visual flags."""
    result = []
    for system_id, category, offset in ((rod_id, 3, 164), (reel_id, 6, 224)):
        info = items.item_definition(system_id) if system_id else None
        value = 0
        if info and info[1] == category:
            extension = items._def_ext().get(info[0], [])
            index, byte = divmod(offset - 96, 8)
            if len(extension) > index:
                value = (int(extension[index], 16) >> (8 * byte)) & 255
        result.append(value)
    return tuple(result)


def inject_profile(profile, userid, *, connection=None):
    """Replace captured login activity with this account's real statistics."""
    from rf4server import fishing_tours
    from rf4state import accounts
    if connection is None:
        progression.session_touch(userid)
    account = (connection if connection is not None else accounts.conn()).execute(
        "SELECT level FROM accounts WHERE userid=?", (int(userid),)).fetchone()
    level = int(account["level"]) if account is not None else 0
    activity = playerstats.snapshot(userid, connection=connection)
    start, end = fishing_tours.profile_spans(profile)["doibcbkdbee"]
    encoded = dtomodel.encode_value(_layouts(), activity_object(activity, level))
    # 307 contains two special str16 URLs. Preserve their bytes and all other
    # fields instead of round-tripping the profile through generic str8 layouts.
    return profile[:start] + encoded + profile[end:]


def profile_reply(args: bytes, *, viewer_userid=None) -> bytes:
    snapshot = _snapshot(requested_userid(args))
    # Empty collections still carry the client's actual array aliases. In
    # particular, the profile view enumerates dkbcoaojndk without a null guard.
    profile = _object(2003, jdkmkhobpap=snapshot["account"]["userid"],
        eifcfomcfea=activity_object(snapshot["activity"]), lldednnnmmi=statistics_object(snapshot),
        mffkgngcfgb=_array(186), cejlkcaplkh=_array(311),
        fmpbnollnmf=_array(185, profileawards.awards(
            snapshot["account"]["userid"], viewer_userid=viewer_userid)),
        dkbcoaojndk=_array(132, trophytables.tables(snapshot["account"]["userid"])),
        njbceopennj=_array(207, qualifications.badge_objects(
            snapshot["account"]["userid"])), mnnkjkchlhk=None,
        kiflcpfmehe=_array(364, cardcollection.decks(snapshot["account"]["userid"])))
    return px.enc_blob(dtomodel.encode_value(_layouts(), profile))


def identity_reply(args: bytes) -> bytes:
    snapshot = _snapshot(requested_userid(args))
    account = snapshot["account"]
    # The badge counts both trophy grades; keep the statistics' two exclusive
    # categories intact and use this same snapshot for the public identity.
    trophies = snapshot["overall"]["trophy_count"] + snapshot["overall"]["super_count"]
    with progression._online_lock:
        online = bool(progression._online.get(progression._online_key(account["userid"])))
    # bec8c0: ID, str8 name, str16 avatar, role, level, trophies,
    # online, region and packed qualification. Authentication fields are absent.
    body = (px.i32(account["userid"]) + px.enc_str8(account["name"])
            + px.enc_str16(None) + b"\x00" + px.i32(_i32(account["level"]))
            + px.i32(_i32(trophies))
            + bytes((int(online), 0)) + px.i32(0))
    return px.enc_blob(px.enc_object(2002, body))
