"""Native profile award DTOs, separate from purchasable inventory objects.

RUIProfileRewardsExplorerPanel (0xcfe210) reads profile +0x38: array 185,
element iidloljandl/2015. enikeammfen (0x13c1cc0) writes rank, one-byte
visibility flags, then the full item base. Native trophy_* definitions have
category 3 and render Honorary Fisherman plus the corresponding waterbody.
Flag bit 0 is HIDDEN: 0x127a47e returns its inverse; 0xca09c4 selects the
shown icon when true and 0xca0a34 selects the Hide action. Default 0 is visible.
"""
from __future__ import annotations

from rf4server import items
from rf4state import catchtime, profileawards as state


def award_object(row):
    info = items.item_definition(row["item_id"])
    if not info or info[1] != 72:
        raise ValueError("profile award must use a native award definition")
    filetime = catchtime.filetime(row.get("awarded_at"))
    return {"type": 2015, "fields": {
        "ijahnpdddfc": int(row.get("position") or 0),
        "edodllbkggk": int(row.get("flags") or 0),
        "cahhdnicmbn": bytes(row["guid"]), "odflendafcg": None,
        # Profile arrays render these directly; they never enter inventory.
        # Do not reuse this object as an inventory-mutating RPC response until
        # the native award container is independently established.
        "mfllbndghhe": 0, "iofbjlaadfg": info[0],
        "hjilekjlgbk": 1.0, "nmidlgejlcp": 1.0,
        "adhajflcpcd": (filetime + catchtime.DOTNET_EPOCH_TICKS - catchtime.FILETIME_EPOCH_TICKS)
        if filetime else 0,
        "iingicaldbk": filetime, "hgaijieklek": info[2],
        "bkmnbppciao": None, "effnpjlfjai": None,
        "dnmfciolgep": 0, "dbgaheblmei": 0,
    }}


def awards(userid, *, viewer_userid=None):
    """Return awards for alias 185; hidden awards are sent only to their owner."""
    return [award_object(row) for row in state.sync(userid)
            if viewer_userid == userid or not row["flags"] & 1]


def rewards_reply(userid, args: bytes = b"") -> bytes:
    """Standalone reward list for the profile reward page.

    bbpmdcodcee.cfbomeockod (0x5f3460) sends 3/16 without arguments and its
    response is awaited by the reward explorer. Return the same alias-185
    array the profile carries, so the page shows card-deck and qualification
    awards instead of staying on the download spinner. Hidden flags stay
    owner-only, matching the profile query.
    """
    from rf4proto import phoenix as px
    from rf4proto.wire import RpcError
    from rf4server import dtomodel
    from rf4server.playerrecords import _array, _layouts

    if not isinstance(args, bytes):
        raise RpcError("奖赏请求参数无效。")
    body = args[len(px.REQUEST_PREFIX):] if args.startswith(px.REQUEST_PREFIX) else args
    if body not in (b"", b"\x00\x00\x00", b"\x00\x00\x01"):
        raise RpcError("奖赏请求参数无效。")
    return dtomodel.encode_value(_layouts(), _array(185, awards(userid, viewer_userid=userid)))
