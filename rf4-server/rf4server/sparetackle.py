"""Management-office spare gear: native item identities and this server's presets.

The client sends no-argument 3/14 or 3/15 and ignores the success return value.
Claims must be committed before delivery through the normal 4/22 inventory path.
Native definitions identify the old gear, but do not specify an official grant
quantity or cooldown; these assembled presets are explicit server policy.
"""
from rf4proto.wire import RpcError
from rf4server import dtomodel, items


COMMANDS = {"3/14": "float", "3/15": "spin"}


def validate_request(args):
    if args not in (b"", b"\x00\x00\x00", b"\x00\x00\x01"):
        raise RpcError("备用渔具领取参数无效，请重新打开管理处。")


def preset(kind, bait="bloodworm"):
    """A new usable rod; keep the player's other equipment and selected rod intact."""
    if kind == "float":
        if bait not in ("bloodworm", "worm_01"):
            raise ValueError("unsupported starter bait")
        values = [("rod", "surv_rod", 1), ("line", "surv_f_line", 100),
                  ("bob", "surv_bob", 1), ("hook", "surv_hook", 1),
                  ("sinkers", "surv_sinkers", 50), ("bait", bait, 1),
                  ("spare_bait", bait, 29)]
        rig = {"rod": "rod", "type": 1, "name": "rig_FloatSimple", "line": "line",
               "reel": None, "comps": [(28, "bob", 125), (12, "hook", 250), (27, "bait", 350)]}
    elif kind == "spin":
        values = [("rod", "old_spinrod", 1), ("line", "surv_f_line", 100),
                  ("reel", "old_spinreel", 1), ("lure", "old_spinnerlure", 1)]
        rig = {"rod": "rod", "type": 5, "name": "rig_Lure", "line": "line",
               "reel": "reel", "comps": [(17, "lure", 300)]}
    else:
        raise ValueError("unsupported spare tackle kind")
    return [dict(slot=slot, item_id=sid, count=count) for slot, sid, count in values], rig


def prepare(connection, result):
    """Validate fresh gear while its receipt, inventory and rig can still roll back.

    Do not call handler inventory readers here: some enter a SQLite connection
    context and would commit the enclosing claim. These fresh non-crafted items
    have no instance metadata; explicit favorite=False keeps construction pure.
    """
    if not connection.in_transaction:
        raise ValueError("spare tackle preparation requires its claim transaction")
    rod, rig = result["rod_guid"], result["rig"]
    attached = items.rig_guids(rig)
    available = {entry["guid"] for entry in result["entries"]}
    if not attached <= available or rod not in available:
        raise ValueError("spare tackle references missing pieces")
    for entry in result["entries"]:
        guid = entry["guid"]
        element = items.build_element(entry["item_id"], guid, count=entry["count"],
                                      keep_nested=True, allow_bare=False, favorite=False,
                                      rig=rig if guid == rod else None)
        if element is None:
            raise ValueError("cannot encode spare tackle item: " + entry["item_id"])
        if guid in attached:
            element = items.set_parent(element, rod, touch=False)
        if element is None:
            raise ValueError("cannot encode spare tackle ownership")
        _, value, end = dtomodel.decode_value(items.layouts(), element)
        if end != len(element) or value["fields"][dtomodel.FIELD_GUID] != guid:
            raise ValueError("invalid spare tackle item encoding")
        if guid == rod:
            actual = items.read_rig(element)
            if (actual is None or any(actual.get(key) != rig.get(key)
                                      for key in ("type", "name", "line", "reel"))
                    or items.rig_guids(actual) != attached):
                raise ValueError("cannot encode complete spare fishing rig")
    if not connection.in_transaction:
        raise ValueError("spare tackle encoding committed the transaction unexpectedly")
