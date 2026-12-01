"""Real chat RPCs and session routing, using disposable saves and memory IO."""
import importlib
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import ACK, DATA, CALL_REQUEST, Envelope, Frame, Rc4, iter_frames
from test_chat_protocol import read_notice, request
from test_playerrecords_protocol import decode_reply


EMPTY_ARGS = px.REQUEST_PREFIX + b"\x00\x00\x01"
LAKE = "level_001_lake"
RIVER = "level_002_kirzah_river"


def read_room(data):
    """Read the captured DTO402 order without the production room codec."""
    if data == b"\x00":
        return None
    assert data[:5] == b"\x01\x92\x01\x00\x00"
    pos, strings = 5, []
    for _ in range(3):
        size = data[pos]
        assert size != 255
        strings.append(data[pos + 1:pos + 1 + size].decode("utf-8"))
        pos += 1 + size
    users = struct.unpack_from("<i", data, pos)[0]
    tail = data[pos + 4:]
    assert len(tail) == 8 and tail[0] == 0
    return dict(channel=strings[0], name=strings[1], region=strings[2],
                users=users, native_tail=tail)


class ChatIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-chat-rpc-")
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "accounts.db")
        env = patch.dict(os.environ, {
            "RF4_LOG_DIR": self.temp.name,
            "RF4_STREAM_STATE_FILE": str(Path(self.temp.name) / "streams.pkl"),
        })
        env.start()
        self.addCleanup(env.stop)
        root = Path(__file__).resolve().parents[1]
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.addCleanup(redirect.stop)
        real_connect = sqlite3.connect

        def isolated_connect(path, *args, **kwargs):
            self.assertEqual(Path(path).resolve(), Path(self.db).resolve(),
                             "chat test attempted to access a non-isolated database")
            return real_connect(path, *args, **kwargs)

        guard = patch("sqlite3.connect", side_effect=isolated_connect)
        guard.start()
        self.addCleanup(guard.stop)
        from rf4server import handlers, realtime
        from rf4server.templates import Templates
        from rf4state import accounts, dbutil, places, progression
        self.handlers, self.rt = handlers, realtime
        self.accounts, self.places, self.progression = accounts, places, progression
        self.addCleanup(dbutil.close_cached)
        self.addCleanup(self.close_online_sessions)
        for name, value in (("_OWNERS", {}), ("_STREAM_STATES", {}),
                            ("STREAM_STATE_FILE", str(Path(self.temp.name) / "streams.pkl"))):
            redirect = patch.object(realtime, name, value)
            redirect.start()
            self.addCleanup(redirect.stop)
        self.base = handlers.Handlers(Templates())
        self.hub = realtime.SessionHandlers(self.base.tpl)
        self.uids = [accounts.create(name, level=9) for name in
                     ("真实发言者", "同湖鱼友", "异图鱼友")]
        for uid, place in zip(self.uids, (LAKE, LAKE, RIVER)):
            places.save(uid, place)
        self.connections = []
        self.sequence = 0

    def close_online_sessions(self):
        for conn in getattr(self, "connections", []):
            self.progression.session_close(conn.session.userid, str(id(conn)))

    def connect(self, index=0, *, token=None):
        conn = self.rt.Conn(Mock(), ("offline-chat", len(self.connections)),
                            self.base, self.hub)
        conn.token = token or self.rt.tokenlib.generate(self.uids[index])
        conn._load_session(conn.token)
        conn.first_data = False
        conn.test_key = ("memory-chat-%d" % len(self.connections)).encode("ascii")
        conn.cipher_in = Rc4(conn.test_key)
        conn.cipher_out = Rc4(conn.test_key)
        conn._log_packet = Mock()
        # Tour expiry is unrelated to this RPC contract and can schedule pushes.
        conn.handlers._maintain_tours = Mock()
        self.connections.append(conn)
        return conn

    def rpc(self, conn, command, payload=EMPTY_ARGS, *, request_id=None):
        self.sequence += 1
        conn.session.rpc_request_id = request_id or "test-rpc-%d" % self.sequence
        return conn.handlers.handle(command, payload, conn.session)

    def join(self, conn, nav):
        return read_room(self.rpc(conn, "24/1", request(nav)))

    def envelopes(self, conn):
        raw = b"".join(call.args[0] for call in conn.sock.sendall.call_args_list)
        cipher = Rc4(conn.test_key)
        return [Envelope.decode(cipher.crypt(frame.body))[0]
                for _, frame in iter_frames(raw) if frame.type == DATA]

    def notices(self, conn):
        result = []
        for env in self.envelopes(conn):
            self.assertEqual((env.marker, env.main, env.sub), (CALL_REQUEST, 24, 27))
            result.append(read_notice(env.payload))
        return result

    def test_personal_channel_creation_reconnect_join_chat_and_return_to_public(self):
        from rf4proto.wire import RpcError
        from rf4server import dtomodel, items

        def args(*values):
            return px.REQUEST_PREFIX + px.encode_args([px.enc_string(s) for s in values])

        def decoded(payload):
            _, value, end = dtomodel.decode_value(items.layouts(), payload)
            self.assertEqual(end, len(payload))
            return value

        owner, outside, guest = [self.connect(i) for i in range(3)]
        self.progression.set_entitlements(self.uids[0], premium_until=4102444800)
        self.join(owner, "nav1_01")
        create = args("夜钓", "钓友口令", "CN")
        raw = self.rpc(owner, "24/6", create, request_id="create:1")
        fields = decoded(raw)["fields"]
        ident = fields["cahhdnicmbn"]
        self.assertEqual((fields["kdihicjpggi"], fields["ppghbodlgin"],
                          fields["kgphlaaoabg"], fields["dkphdnnbbce"], fields["nmimkghpoig"]),
                         ("夜钓", "CN", 1, True, self.uids[0]))
        self.assertEqual(self.rpc(owner, "24/6", create, request_id="create:1"), raw)
        owner.active = False
        self.hub.release(owner)
        owner = self.connect(0)
        self.assertEqual(self.rpc(owner, "24/3"), raw)
        self.assertEqual(self.rpc(owner, "24/1", request("nav1_03")), raw)
        listing = decoded(self.rpc(guest, "24/5", args("夜钓", "nav1_01")))
        self.assertEqual(listing["name"], "137")
        self.assertEqual([r["fields"]["cahhdnicmbn"] for r in listing["items"]], [ident])
        with self.assertRaises(RpcError) as denied:
            self.rpc(guest, "24/7", args(ident, "错误"))
        self.assertEqual(denied.exception.operation_code, 147)
        self.assertIsNone(read_room(self.rpc(guest, "24/3")))
        joined = decoded(self.rpc(guest, "24/7", args(ident, "钓友口令")))["fields"]
        self.assertEqual(joined["fnklbljhjpd"], {"ints": sorted([self.uids[0], self.uids[2]])})
        self.rpc(outside, "24/10", request("湖面"))
        self.rpc(owner, "24/10", request("频道内"))
        self.assertEqual([(m["text"], m["channel"]) for m in self.notices(guest)], [("频道内", ident)])
        self.assertEqual([m["text"] for m in self.notices(outside)], ["湖面"])
        self.assertEqual(self.hub.chat_cache.snapshot(userid=self.uids[1], place=RIVER), ())
        with self.assertRaises(RpcError):
            self.rpc(guest, "24/9", args(ident))
        public = read_room(self.rpc(owner, "24/2", args("nav1_01", "CN")))
        self.assertEqual(public["name"], "nav1_01")
        self.rpc(owner, "24/9", args(ident))
        self.rpc(guest, "24/10", request("尚未刷新"))
        self.assertEqual(len(self.notices(outside)), 1)
        self.assertEqual(len(self.notices(guest)), 1)
        self.assertEqual(self.rpc(guest, "24/3"), b"\x00")
        with self.assertRaises(RpcError):
            self.rpc(owner, "24/6", create, request_id="create:1")

    def test_public_personal_room_and_malformed_creation(self):
        from rf4proto.wire import RpcError
        from rf4server import dtomodel, items
        owner, guest = self.connect(), self.connect(1)
        data = px.encode_args([px.enc_string("公共频道"), b"\x00", px.enc_string("GL")])
        for bad in (data[:-1], data + b"x", data.replace(b"GL", b"\xff\xff")):
            with self.assertRaises(RpcError):
                self.rpc(owner, "24/6", bad)
        with self.assertRaisesRegex(RpcError, "高级账号"):
            self.rpc(owner, "24/6", data)
        self.progression.set_entitlements(self.uids[0], premium_until=4102444800)
        room = self.rpc(owner, "24/6", data)
        _, dto, end = dtomodel.decode_value(items.layouts(), room)
        self.assertEqual(end, len(room))
        fields = dto["fields"]
        self.assertFalse(fields["dkphdnnbbce"])
        with self.assertRaises(RpcError) as duplicate:
            self.rpc(owner, "24/6", data)
        self.assertEqual(duplicate.exception.operation_code, 154)
        ident = fields["cahhdnicmbn"]
        self.rpc(guest, "24/7", px.encode_args([px.enc_string(ident), b"\x00"]))
        users = self.rpc(guest, "24/4", px.encode_args([b"\x10"+px.i32(1), px.enc_string(ident)]))
        self.assertEqual(users, b"\x05\x02\x00" + b"".join(px.i32(u) for u in sorted(self.uids[:2])))

    def test_native_chinese_message_crosses_navs_but_not_waterbodies(self):
        author, nearby, elsewhere = [self.connect(i) for i in range(3)]
        self.assertNotEqual(self.join(author, "nav1_01")["channel"],
                            self.join(nearby, "nav1_03")["channel"])
        self.join(elsewhere, "nav_lvl2_11")
        self.assertIsNone(self.rpc(author, "24/10", request("你好，鱼友！")))
        for conn in (author, nearby):
            notices = self.notices(conn)
            self.assertEqual(len(notices), 1)
            self.assertEqual((notices[0]["kind"], notices[0]["text"],
                              notices[0]["userid"], notices[0]["channel"]),
                             (0, "你好，鱼友！", self.uids[0], ""))
        self.assertEqual(self.notices(elsewhere), [])

    def test_real_chat_cache_scope_cleanup_and_replay_protection(self):
        author, reader = self.connect(0), self.connect(1)
        with patch("rf4server.chatcache.time.time", return_value=1000):
            self.rpc(author, "24/10", request("cached message"), request_id="cache:1")
        cache = self.hub.chat_cache
        entries = cache.snapshot(userid=self.uids[1], place=LAKE)
        self.assertEqual(len(entries), 1)
        self.assertEqual(read_notice(entries[0].payload)["text"], "cached message")
        self.assertEqual(cache.snapshot(userid=self.uids[1], place=RIVER), ())
        self.assertEqual(cache.prune(8200), 0)
        self.assertEqual(cache.prune(8201), 1)
        self.rpc(author, "24/10", request("cached message"), request_id="cache:1")
        self.assertEqual(len(self.notices(reader)), 1)
        self.assertEqual(cache.snapshot(userid=self.uids[1], place=LAKE), ())
        self.assertNotIn("cached message", author.handlers._chat_requests.values())

    def test_author_resolves_from_session_and_real_24_19_identity(self):
        author, reader = self.connect(0), self.connect(1)
        author.session.nickname = "伪造的会话显示名"
        self.rpc(author, "24/10", request("只传文本"))
        notice = self.notices(reader)[0]
        self.assertEqual(notice["userid"], self.uids[0])
        self.assertEqual(notice["properties"], {})
        args = px.REQUEST_PREFIX + px.encode_args([
            b"\x10" + struct.pack("<i", notice["userid"])], tail=1)
        identity = decode_reply(self.rpc(reader, "24/19", args), blob=True)
        self.assertEqual((identity["userid"], identity["name"], identity["level"]),
                         (self.uids[0], "真实发言者", 9))
        # A second argument cannot inject a sender ID into the outgoing DTO401.
        forged = px.REQUEST_PREFIX + px.encode_args([
            px.enc_string("冒名"), bytes((px.T_INT32,)) + struct.pack("<i", self.uids[1])], tail=1)
        self.rpc(author, "24/10", forged)
        self.assertEqual(len(self.notices(reader)), 1)

    def test_room_initialization_reconnect_and_map_change_use_real_nav(self):
        conn = self.connect()
        self.assertIsNone(read_room(self.rpc(conn, "24/3")))
        first = self.join(conn, "nav1_01")
        self.assertEqual((first["channel"], first["name"], first["region"]),
                         ("nav1_01[CN]", "nav1_01", "CN"))
        conn.active = False
        self.hub.release(conn)
        resumed = self.connect(token=conn.token)
        self.assertIs(resumed.handlers, conn.handlers)
        self.assertEqual(read_room(self.rpc(resumed, "24/3")), first)
        # Actual map RPCs must clear the old nav even if no chat RPC occurs
        # between leaving a waterbody and returning to it.
        for query_room_between_maps in (True, False):
            with self.subTest(query_room_between_maps=query_room_between_maps):
                self.join(resumed, "nav1_01")
                self.places.save(self.uids[0], RIVER)
                self.rpc(resumed, "1/13")
                self.assertEqual(resumed.session.place, RIVER)
                if query_room_between_maps:
                    self.assertIsNone(read_room(self.rpc(resumed, "24/3")))
                self.places.save(self.uids[0], LAKE)
                self.rpc(resumed, "1/13")
                self.assertIsNone(read_room(self.rpc(resumed, "24/3")))
        self.places.save(self.uids[0], RIVER)
        self.rpc(resumed, "1/13")
        joined = self.join(resumed, "nav_lvl2_11")
        self.assertEqual(joined["name"], "nav_lvl2_11")
        self.assertEqual(read_room(self.rpc(resumed, "24/3")), joined)

    def test_room_counts_local_accounts_once_and_excludes_inactive_other_maps(self):
        author, nearby, elsewhere = [self.connect(i) for i in range(3)]
        duplicate = self.connect(0)
        self.assertNotEqual(duplicate.token, author.token)
        room = self.join(author, "nav1_03")  # Captured official count is 240.
        self.assertEqual(room["users"], 2)
        self.assertEqual(self.hub.online_count(LAKE), 2)
        self.assertEqual(self.hub.online_count(RIVER), 1)
        nearby.active = False
        self.assertEqual(read_room(self.rpc(author, "24/3"))["users"], 1)
        elsewhere.active = False
        self.assertEqual(self.hub.online_count(RIVER), 0)
        self.assertEqual(room["native_tail"], read_room(
            self.base.tpl.navs["nav1_03"])["native_tail"])

    def test_replayed_request_is_suppressed_but_new_id_allows_identical_text(self):
        author, reader = self.connect(), self.connect(1)
        for rid in ("stream:71", "stream:71", "stream:72"):
            self.rpc(author, "24/10", request("同一句话"), request_id=rid)
        self.assertEqual([x["text"] for x in self.notices(reader)], ["同一句话"] * 2)
        author.active = False
        self.hub.release(author)
        resumed = self.connect(token=author.token)
        self.rpc(resumed, "24/10", request("同一句话"), request_id="stream:72")
        self.assertEqual(len(self.notices(reader)), 2)
        self.rpc(resumed, "24/10", request("同一句话"), request_id="stream:73")
        self.assertEqual(len(self.notices(reader)), 3)

    def test_invalid_utf8_extra_arguments_and_control_characters_never_broadcast(self):
        author, reader = self.connect(), self.connect(1)
        invalid = [px.REQUEST_PREFIX + b"\x01\x00\x14\x02\xff\xff\x01",
                   px.REQUEST_PREFIX + px.encode_args([px.enc_string("一"),
                                                       px.enc_string("二")], tail=1),
                   request("abc\x00def"), request("abc\ndef"), request("abc\x1bdef"),
                   request("ok") + b"extra", request("ok")[:-1]]
        for payload in invalid:
            with self.subTest(payload=payload):
                self.assertIsNone(self.rpc(author, "24/10", payload))
                self.assertEqual(self.notices(author), [])
                self.assertEqual(self.notices(reader), [])
        self.rpc(author, "24/10", request("有效消息"))
        self.assertEqual(self.notices(reader)[0]["text"], "有效消息")

    def test_broken_recipient_does_not_prevent_other_recipients(self):
        broken, author, reader = self.connect(0), self.connect(1), self.connect(2)
        reader.session.place = LAKE
        broken.sock.sendall.side_effect = OSError("memory socket disconnected")
        with self.assertLogs(self.rt.log.name, level="ERROR"):
            self.assertIsNone(self.rpc(author, "24/10", request("仍然送达")))
        self.assertEqual(self.notices(author)[0]["text"], "仍然送达")
        self.assertEqual(self.notices(reader)[0]["text"], "仍然送达")

    def test_replaced_connection_and_late_release_do_not_receive_or_unbind(self):
        old, reader = self.connect(0), self.connect(1)
        self.join(old, "nav1_02")
        replacement = self.connect(token=old.token)
        self.hub.release(old)  # Delayed teardown must not affect replacement.
        self.rpc(reader, "24/10", request("只给当前连接"))
        self.assertEqual(self.notices(old), [])
        self.assertEqual(len(self.notices(replacement)), 1)
        self.assertEqual(self.hub.online_count(LAKE), 2)
        self.assertEqual(read_room(self.rpc(replacement, "24/3"))["name"], "nav1_02")

    def test_real_transport_acks_native_one_way_call_without_business_response(self):
        author, reader = self.connect(), self.connect(1)
        client = Rc4(author.test_key)
        frame = Frame(DATA, 1, client.crypt(
            Envelope(CALL_REQUEST, 71, 24, 10, request("原生单向调用")).encode()))
        with patch.object(author, "handshake", return_value=True), \
                patch.object(author, "start_keepalive"), \
                patch.object(author, "read_frame", side_effect=[frame, None]):
            author.serve()
        raw = b"".join(call.args[0] for call in author.sock.sendall.call_args_list)
        frames = [item for _, item in iter_frames(raw)]
        self.assertIn((ACK, 1), [(f.type, f.wire_id) for f in frames])
        # Its only encrypted output is the normal chat echo, never a CALL_RESPONSE.
        self.assertEqual(len(self.notices(author)), 1)
        self.assertEqual(self.notices(reader)[0]["text"], "原生单向调用")
        self.assertEqual(author.session.rpc_request_id, author._purchase_scope + ":71")


if __name__ == "__main__":
    unittest.main()
