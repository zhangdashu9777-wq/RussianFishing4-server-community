"""Starter and purchased bait share one persistent, attachment-aware inventory."""
from functools import wraps
import threading

from rf4server import dtomodel, items
from rf4state import accounts, inventory


_locks_guard = threading.Lock()
_account_locks = {}


def operation(userid):
    """One process-wide account lock, always acquired before SQLite writes.

    A split bait must stay private until the rig references it. All RPCs and
    the direct HTTP item-use entry acquire this lock before opening a DB
    transaction. Nested helpers reenter it; callers opening their own write
    transaction must acquire this operation lock first as well.
    """
    with _locks_guard:
        return _account_locks.setdefault(int(userid), threading.RLock())


def serialized(session_index=0):
    """Serialize a handler/service entry; index excludes its handler argument."""
    def decorate(function):
        @wraps(function)
        def wrapped(handler, *args, **kwargs):
            session = (args[session_index] if len(args) > session_index
                       else kwargs.get("sess", kwargs.get("session")))
            with operation(session.userid):
                return function(handler, *args, **kwargs)
        return wrapped
    return decorate


@serialized()
def prepare(handler, session):
    """Return real removed/updated GUIDs for the caller's native item refresh."""
    catalog = getattr(handler, "_bait_template_catalog", None)
    if catalog is None:
        catalog, default_rods = [], []
        definitions = items.def_index_map()
        for guid, element in handler._backpack_template_map().items():
            if items.is_rod(element):
                state = items.read_rig(element)
                if state is not None:
                    default_rods.append((guid, state))
                continue
            if len(element) < 5 or element[0] != 1:
                continue
            tid = int.from_bytes(element[1:5], "little")
            fields, _ = dtomodel.decode_body(items.layouts(), tid, element, 5)
            sid = definitions.get(int(fields.get(dtomodel.FIELD_DEF) or 0))
            info = items.item_definition(sid) if sid else None
            if info is not None and int(info[1]) == 27:
                catalog.append((guid, sid, int(fields.get(dtomodel.FIELD_COUNT) or 0)))
        handler._bait_template_catalog = catalog
        handler._bait_default_rods = default_rods
    # Default tackle is already present in native template elements. Persist it
    # before grouping inventory so its mounted starter bait is never swallowed.
    choice = accounts.starter_bait(session.userid)
    templates = [(guid, "bloodworm" if sid == "worm_01" and choice == "bloodworm" else sid, count)
                 for guid, sid, count in catalog]
    bait_ids = {sid for _guid, sid, _count in templates if items.stackable(sid)}
    # Do not enter sqlite Connection's context here: it would commit a caller's
    # box/grant transaction before the materialization savepoint is opened.
    for row in inventory.conn().execute("SELECT item_id FROM inventory WHERE userid=?",
                                         (int(session.userid),)):
        info = items.item_definition(row["item_id"])
        if info is not None and int(info[1]) == 27 and items.stackable(row["item_id"]):
            bait_ids.add(row["item_id"])
    return inventory.normalize_baits(session.userid, templates, bait_ids,
                                     default_rods=handler._bait_default_rods)
