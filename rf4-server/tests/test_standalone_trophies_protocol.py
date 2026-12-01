"""Independent wire checks for the main-menu trophy page's separate 3/17 RPC."""
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import CALL_RESPONSE, DATA, Envelope, Frame, RpcError
from rf4server import playerrecords as profile, trophytables as protocol
from rf4server.handlers import Handlers, PlayerSession
from rf4state import accounts, dbutil, playerrecords, trophytables
from test_playerrecords_protocol import decode_reply


class StandaloneTrophiesProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-standalone-trophies-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.patches.append(patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db")))
        self.patches.append(patch.object(trophytables, "definitions", return_value={
            "level_001_lake": ("c.carp", "frog"),
            "level_002_lake": ("c.carp", "crucian"),
        }))
        for mocked in self.patches:
            mocked.start()
        self.uid = accounts.create("Trophy page angler", level=1)
        self.other = accounts.create("Other trophy page angler", level=1)
        self.c = playerrecords.conn()

    def tearDown(self):
        dbutil.close_cached()
        for mocked in reversed(self.patches):
            mocked.stop()
        self.temp.cleanup()

    def caught(self, number, *, userid=None, grade=3, weight=1000, place="level_001_lake"):
        with self.c:
            self.c.execute("""INSERT INTO catch_history(userid,guid,species,weight_g,
                length_m,grade,rarity,bait,place,caught_at,xp,fishing_method,source)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.uid if userid is None else userid, number.to_bytes(16, "big"),
                 "c_carp", weight, .4, grade, 0, "bloodworm", place,
                 1700000000 + number, 123, "float", "live"))

    def test_empty_account_sends_a_typed_array_in_a_response_frame(self):
        # The native model creates empty waterbody tables itself. A missing
        # response hangs its synchronous request; null/blob is not an array.
        response = protocol.trophies_reply(self.uid, px.REQUEST_PREFIX + b"\x00\x00\x01")
        self.assertEqual(response, b"\x03\x03132\x00\x00")
        wire = Frame(DATA, 31, Envelope(CALL_RESPONSE, 17, payload=response).encode()).encode()
        self.assertEqual(struct.unpack_from("<IBQBiI", wire), (25, DATA, 31, 1, -2, 17))
        self.assertEqual(decode_reply(wire[22:], blob=False), {"alias": "132", "items": []})

    def test_only_empty_native_arguments_are_accepted(self):
        for args in (b"", b"\x00\x00\x00", b"\x00\x00\x01",
                     px.REQUEST_PREFIX + b"\x00\x00\x00",
                     px.REQUEST_PREFIX + b"\x00\x00\x01"):
            with self.subTest(args=args):
                self.assertEqual(protocol.trophies_reply(self.uid, args), b"\x03\x03132\x00\x00")
        with patch.object(protocol, "tables", side_effect=AssertionError("must reject before querying")):
            for args in (None, bytearray(), b"\x00", b"\x00\x00\x02",
                         b"\x01\x00\x0d" + struct.pack("<i", self.other) + b"\x00"):
                with self.subTest(args=args), self.assertRaises(RpcError):
                    protocol.trophies_reply(self.uid, args)

    def test_standalone_and_profile_use_the_same_account_records(self):
        self.caught(1)
        self.caught(2, grade=4, weight=1500)
        self.caught(3, grade=4, weight=99000, userid=self.other)
        self.caught(4, grade=2, weight=9000)
        standalone = decode_reply(protocol.trophies_reply(self.uid), blob=False)
        request = b"\x01\x00\x0d" + struct.pack("<i", self.uid) + b"\x00"
        personal = decode_reply(profile.profile_reply(request, viewer_userid=self.uid), blob=True)
        self.assertEqual(standalone, personal["dkbcoaojndk"])
        self.assertEqual(standalone["alias"], "132")
        self.assertEqual(len(standalone["items"]), 1)
        table = standalone["items"][0]
        self.assertEqual((table["type"], table["place"]), (323, "level_001_lake"))
        self.assertEqual(table["fish"]["alias"], "129")
        fish = table["fish"]["items"][0]
        self.assertEqual((fish["type"], fish["species"], fish["grade"], fish["weight_g"]),
                         (320, "c.carp", 4, 1500))
        self.assertEqual((fish["total_count"], fish["trophy_count"], fish["super_count"]), (2, 1, 1))

    def test_next_request_observes_new_capture_without_caching_account_data(self):
        before = protocol.trophies_reply(self.uid)
        self.caught(1)
        after = protocol.trophies_reply(self.uid)
        self.assertNotEqual(before, after)
        self.assertEqual(protocol.trophies_reply(self.other), before)
        dbutil.close_cached()
        self.assertEqual(protocol.trophies_reply(self.uid), after)

    def test_handler_routes_without_a_template_and_uses_session_account(self):
        template = Mock()
        template.get.side_effect = AssertionError("3/17 must not replay a template")
        handler = Handlers(template)
        session = PlayerSession("trophy-route", self.uid, "Angler", 1)
        other = PlayerSession("other-trophy-route", self.other, "Other angler", 1)
        request = px.REQUEST_PREFIX + b"\x00\x00\x01"
        self.assertEqual(handler.handle("3/17", request, session), b"\x03\x03132\x00\x00")
        self.caught(1, weight=1200)
        self.caught(2, userid=self.other, grade=4, weight=99000)
        for sess, weight in ((session, 1200), (other, 99000)):
            with self.subTest(userid=sess.userid):
                response = decode_reply(handler.handle("3/17", request, sess), blob=False)
                fish = response["items"][0]["fish"]["items"][0]
                self.assertEqual(fish["weight_g"], weight)
        template.get.assert_not_called()

    def test_handler_rejects_an_injected_account_argument_with_rpc_error(self):
        template = Mock()
        template.get.side_effect = AssertionError("invalid 3/17 must not reach fallback")
        handler = Handlers(template)
        session = PlayerSession("trophy-route", self.uid, "Angler", 1)
        request = px.REQUEST_PREFIX + b"\x01\x00\x0d" + struct.pack("<i", self.other) + b"\x01"
        with patch.object(protocol, "tables", side_effect=AssertionError("must reject before querying")):
            with self.assertRaisesRegex(RpcError, "稀有鱼请求参数无效"):
                handler.handle("3/17", request, session)
        template.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
