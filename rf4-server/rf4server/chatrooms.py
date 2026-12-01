"""Native personal-channel RPCs used by the chat creation and join widgets."""
import re
import unicodedata

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, items
from rf4state import chatrooms as state


COMMANDS = {"24/2", "24/4", "24/5", "24/6", "24/7", "24/9"}


def arguments(data, count):
    if len(data) > 2048 or data[:2] != bytes((count, 0)):
        raise RpcError("频道请求格式无效。")
    pos = 2
    values = []
    for _ in range(count):
        if pos >= len(data):
            raise RpcError("频道请求不完整。")
        marker = data[pos]
        pos += 1
        if marker == px.T_NULL:
            values.append(None)
            continue
        if marker in (px.T_INT32, px.T_UINT32) and pos + 4 <= len(data):
            values.append(int.from_bytes(data[pos:pos + 4], "little", signed=True))
            pos += 4
            continue
        if marker not in (px.T_STRING, px.T_BYTES):
            raise RpcError("频道参数类型无效。")
        width = 1 if marker == px.T_STRING else 2
        if pos + width > len(data):
            raise RpcError("频道参数不完整。")
        size = int.from_bytes(data[pos:pos + width], "little")
        pos += width
        if size == (1 << (width * 8)) - 1:
            values.append(None)
            continue
        end = pos + size
        if end > len(data):
            raise RpcError("频道参数不完整。")
        try:
            values.append(data[pos:end].decode("utf-8"))
        except UnicodeDecodeError:
            raise RpcError("频道参数编码无效。") from None
        pos = end
    if data[pos:] not in (b"\x00", b"\x01"):
        raise RpcError("频道请求结尾无效。")
    return values


def string(value, *, optional=False):
    if optional and value is None:
        return ""
    if (not isinstance(value, str) or len(value.encode()) > 254
            or any(unicodedata.category(ch) == "Cc" for ch in value)
            or (not optional and not value.strip())):
        raise RpcError("频道参数无效或过长。")
    return value


def room(row, online, *, show_members=True):
    occupants = sorted(online.intersection(state.members(row["id"])))
    return dtomodel.encode_value(items.layouts(), {"type": 402, "fields": {
        "cahhdnicmbn": row["id"], "kdihicjpggi": row["name"], "ppghbodlgin": row["region"],
        "kgphlaaoabg": 1, "dkphdnnbbce": row["salt"] is not None,
        "nmimkghpoig": row["owner"], "fnklbljhjpd": {"ints": occupants} if show_members else None,
        "enmdggikpkj": len(occupants)}})


def reply(handler, cmd, data, sess):
    uid = sess.userid
    hub = getattr(handler._conn, "_sessions", None)
    online = hub.admin_online() if hub is not None else [{"userid": uid, "place": sess.place}]
    online_ids = {s["userid"] for s in online}
    if cmd == "24/6":
        # RUIChatCreateWidget passes region first to its model, but the
        # model writes the network array as [name, password, region].
        name, password, region = arguments(data, 3)
        region = string(region).upper()
        if not re.fullmatch(r"[A-Z0-9_-]{1,16}", region):
            raise RpcError("频道地区无效。")
        row = state.create(uid, region, string(name).strip(), string(password, optional=True),
                           getattr(sess, "rpc_request_id", None))
        handler._chat_channel = row["id"]
        return room(row, online_ids)
    if cmd == "24/7":
        ident, password = arguments(data, 2)
        row = state.join(uid, string(ident), string(password, optional=True))
        handler._chat_channel = row["id"]
        return room(row, online_ids)
    if cmd == "24/9":
        ident, = arguments(data, 1)
        state.delete(uid, string(ident))
        if handler._chat_channel == ident:
            handler._chat_channel = None
        return bytes((px.T_TRUE,))
    if cmd == "24/4":
        kind, ident = arguments(data, 2)
        ident = string(ident)
        if kind == 1:
            row = state.current(uid)
            if row is None or row["id"] != ident:
                raise RpcError("请先加入该频道。")
            users = online_ids.intersection(state.members(ident))
        elif kind == 0:
            users = {s["userid"] for s in online if s["place"] == sess.place} - state.selected_users()
        else:
            raise RpcError("频道类型无效。")
        return dtomodel.encode_value(items.layouts(), {"ints": sorted(users)})
    if cmd == "24/2":
        name, region = arguments(data, 2)
        name, region = string(name), string(region)
        if len(name.encode()) + len(region.encode()) + 2 > 254:
            raise RpcError("频道名称过长。")
        state.leave(uid)
        handler._chat_channel = None
        return handler._chat_room(sess, name, region=region)
    query, nav = arguments(data, 2)
    query = string(query, optional=True).strip()
    nav = string(nav, optional=True)
    rooms = []
    if nav and len(nav.encode()) <= 250 and (not query or query.casefold() in nav.casefold()):
        rooms.append(handler._nav_room(sess, nav))
    rooms.extend(room(row, online_ids, show_members=False) for row in state.list_rooms(query))
    return b"\x03" + px.enc_str8("137") + px.u16(len(rooms)) + b"".join(rooms)
