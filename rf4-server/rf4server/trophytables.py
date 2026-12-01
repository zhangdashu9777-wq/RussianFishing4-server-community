"""Native trophy tables for standalone 3/17 and personal profile 24/18."""
from __future__ import annotations

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel
from rf4state import trophytables as state


def tables(userid):
    # The profile owns the established fish-320 encoder. A local import permits
    # profile_reply to call this module without introducing an import cycle.
    from rf4server.playerrecords import _array, _fish, _object

    return [_object(323, cemjmlpafmc=table["place"],
                    aknbobdjjnk=_array(129, (_fish(cell["best_catch"], cell)
                                            for cell in table["fish"])))
            for table in state.tables(userid)]


def trophies_reply(userid, args: bytes = b"") -> bytes:
    """Return the current account's standalone trophy-table array.

    RUITrophyTablesExplorerPanel uses ldlihddppkm.pejbciknlni (0x9d4e90),
    which calls 3/17 without arguments through jdmgndldlmb<lhlbclekmin>.
    That array RPC takes a typed 132 array directly, unlike the blob-wrapped
    profile. Its model creates missing waterbody tables and fish cells from
    native definitions (bhfihebhble, 0x9d5518), including for an empty account.
    """
    if not isinstance(args, bytes):
        raise RpcError("稀有鱼请求参数无效。")
    body = args[len(px.REQUEST_PREFIX):] if args.startswith(px.REQUEST_PREFIX) else args
    if body not in (b"", b"\x00\x00\x00", b"\x00\x00\x01"):
        raise RpcError("稀有鱼请求参数无效。")
    from rf4server.playerrecords import _array, _layouts

    return dtomodel.encode_value(_layouts(), _array(132, tables(userid)))
