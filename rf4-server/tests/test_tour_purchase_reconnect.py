"""Reconnect/restart purchase identities, using disposable saves and no network."""

from pathlib import Path
import pickle
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import CALL_REQUEST, DATA, Envelope, Frame, Rc4
from rf4server import realtime
from rf4server.handlers import PlayerSession
from rf4state import accounts, dbutil, fishing_tours


class TourPurchaseReconnectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-tour-reconnect-")
        self.addCleanup(self.temp.cleanup)
        for target, name, value in (
            (accounts, "DB", str(Path(self.temp.name) / "accounts.db")),
            (realtime, "STREAM_STATE_FILE", str(Path(self.temp.name) / "streams.pkl")),
            (realtime, "_STREAM_STATES", {}), (realtime, "_OWNERS", {}),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(dbutil.close_cached)
        self.uid = accounts.create("tour-reconnect-test")
        self.token = realtime.tokenlib.generate(self.uid)
        self.key = self.token.encode("ascii")
        self.handler = Mock()
        self.handler.tpl.merged = {}
        self.handler.extra = {}

    def conn(self):
        conn = realtime.Conn(Mock(), ("offline", 0), self.handler)
        conn.session = PlayerSession(self.token, self.uid, "test", 1)
        return conn

    def save(self, conn):
        realtime._save_stream_state(self.token, conn.cipher_in, conn.cipher_out,
                                    conn.server_call, conn.server_wire, conn._purchase_scope)

    def reconnect(self):
        conn = self.conn()
        with patch.object(conn, "recv_exact", return_value=self.key), \
                patch.object(conn, "_claim"), patch.object(conn, "_load_session"):
            self.assertTrue(conn._handshake_reconnect(len(self.key)))
        return conn

    def serve_one(self, conn, raw):
        with patch.object(conn, "handshake", return_value=True), \
                patch.object(conn, "start_keepalive"), patch.object(conn, "_log_packet"), \
                patch.object(conn, "read_frame", side_effect=[Frame(DATA, 7, raw), None]), \
                patch.object(realtime.progression, "session_touch"), \
                patch.object(realtime.progression, "session_close"):
            conn.serve()

    def test_paid_request_replay_after_disk_reload_and_rc4_rewind_is_not_charged_twice(self):
        self.assert_paid_request_replay()

    def test_rewound_purchase_start_byte_collision_still_reaches_handler_once(self):
        # This public test key deterministically produces 0x01 at the wrong
        # RC4 position, followed by an invalid marker (not a response/ACK).
        self.token = "offline-rewind-fixture-60"
        self.key = self.token.encode("ascii")
        # Authentication is outside this transport regression; keep the real
        # disk cache, reconnect, RC4 rewind and purchase transaction paths.
        with patch.object(realtime.tokenlib, "parse", return_value=self.uid):
            self.assert_paid_request_replay(malformed_header="0136dda7725c580cd8")

    def assert_paid_request_replay(self, *, malformed_header=None):
        first = self.conn()
        first.token = self.token
        first.cipher_in, first.cipher_out = Rc4(self.key), Rc4(self.key)
        client = Rc4(self.key)
        # A purchase occurs after earlier requests in the same stream.
        prefix = client.crypt(b"previous login and profile requests" * 4)
        first.cipher_in.crypt(prefix)
        payload = px.REQUEST_PREFIX + px.encode_args(
            [px.enc_string("lake"), px.enc_bool(False), px.enc_long(100)], tail=0)
        raw = client.crypt(Envelope(CALL_REQUEST, 71, 3, 38, payload).encode())
        first.cipher_in.crypt(raw)
        if malformed_header is not None:
            wrong = Rc4(self.key)
            wrong.crypt(b"\x00" * (len(prefix) + len(raw)))
            self.assertEqual(wrong.crypt(raw)[:9].hex(), malformed_header)
        original_id = first._purchase_scope + ":71"
        result = fishing_tours.purchase(self.uid, "lake", 100, "money", 7200,
                                         now=1000, request_id=original_id)
        self.assertTrue(result["allowed"])
        self.save(first)

        # Simulate process loss as well as TCP loss: restore only the disk cache.
        realtime._STREAM_STATES.clear()
        realtime._load_stream_states()
        resumed = self.reconnect()
        self.assertEqual(resumed._purchase_scope, first._purchase_scope)
        received = []

        def handle(cmd, body, session):
            self.assertEqual((cmd, body), ("3/38", payload))
            received.append(session.rpc_request_id)
            replay = fishing_tours.purchase(self.uid, "lake", 100, "money", 7200,
                                            now=1001, request_id=session.rpc_request_id)
            self.assertEqual(replay["reason"], "already_purchased")
            return b"\x00"

        self.handler.handle.side_effect = handle
        with self.assertLogs("realtime", level="WARNING") as messages:
            self.serve_one(resumed, raw)
        self.assertTrue(any("RC4 流重同步" in message for message in messages.output))
        self.assertEqual(received, [original_id])
        self.assertEqual(accounts.get_money(self.uid), 4900)
        self.assertEqual(fishing_tours.get_entitlement(self.uid, "lake", 1001)["purchase_count"], 1)

    def test_client_restart_detected_by_fresh_cipher_gets_new_purchase_scope(self):
        old = self.conn()
        old.cipher_in, old.cipher_out = Rc4(self.key), Rc4(self.key)
        old.cipher_in.crypt(b"old encrypted session bytes" * 8)
        self.save(old)
        resumed = self.reconnect()
        resumed.last_ack_wire = 27
        resumed.sent_log = {27: 1000}
        received = []
        self.handler.handle.side_effect = lambda cmd, body, session: received.append(session.rpc_request_id)
        request = Envelope(CALL_REQUEST, 1, 1, 1, px.REQUEST_PREFIX + b"\x00\x00\x00").encode()
        self.serve_one(resumed, Rc4(self.key).crypt(request))
        self.assertEqual(len(received), 1)
        self.assertNotEqual(resumed._purchase_scope, old._purchase_scope)
        self.assertEqual(received, [resumed._purchase_scope + ":1"])
        self.assertEqual((resumed.last_ack_wire, resumed.sent_log), (0, {}))
        self.assertEqual(realtime._STREAM_STATES[self.token]["purchase_scope"], resumed._purchase_scope)

    def test_new_stream_without_cache_does_not_reuse_old_call_ids(self):
        one, two = self.reconnect(), None
        realtime._STREAM_STATES.clear()
        two = self.reconnect()
        self.assertFalse(two._resumed)
        self.assertNotEqual(one._purchase_scope, two._purchase_scope)

    def test_legacy_cache_gets_one_scope_then_preserves_it_on_reconnect(self):
        realtime._STREAM_STATES[self.token] = {
            "in": Rc4(self.key), "out": Rc4(self.key), "call": 2, "wire": 3,
            "ts": time.time(), "ack": 0, "sent": {},
        }
        first = self.reconnect()
        second = self.reconnect()
        self.assertTrue(realtime._valid_purchase_scope(first._purchase_scope))
        self.assertEqual(first._purchase_scope, second._purchase_scope)

    def test_invalid_persisted_scope_is_rejected_and_touch_preserves_valid_scope(self):
        conn = self.conn()
        conn.cipher_in, conn.cipher_out = Rc4(self.key), Rc4(self.key)
        self.save(conn)
        realtime._touch_stream_state(self.token, 5, 6)
        self.assertEqual(realtime._STREAM_STATES[self.token]["purchase_scope"], conn._purchase_scope)
        data = dict(realtime._STREAM_STATES)
        data[self.token]["purchase_scope"] = {"invalid": "value"}
        with open(realtime.STREAM_STATE_FILE, "wb") as stream:
            pickle.dump(data, stream)
        realtime._STREAM_STATES.clear()
        realtime._load_stream_states()
        self.assertNotIn(self.token, realtime._STREAM_STATES)


if __name__ == "__main__":
    unittest.main()
