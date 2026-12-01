"""Qualification startup calls must survive missing or stale replay templates."""
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server.handlers import Handlers
from test_qualifications_protocol import read
from tools.extract_qualification_defs import Codec


ROOT = Path(__file__).resolve().parents[1]


class QualificationHandlerTests(unittest.TestCase):
    def handler(self):
        # These startup routes need neither account writes nor live services.
        handler = Handlers.__new__(Handlers)
        handler.stats = {}
        handler._maintain_tours = Mock()
        handler.tpl = Mock()
        handler.tpl.get.side_effect = AssertionError("replayed an account template")
        handler.extra = {"28/1": b"\x00", "28/2": b"\xff"}
        return handler

    def test_startup_returns_all_permanent_tasks_without_replay_templates(self):
        handler = self.handler()
        session = Mock(userid=100001)
        payload = handler.handle("28/1", px.REQUEST_PREFIX + b"\x00\x00\x00", session)
        codec = Codec(json.loads((ROOT / "data/dto_layouts.json").read_text("utf-8")))
        graph, end = codec.value(payload)
        self.assertEqual(end, len(payload))
        self.assertEqual(graph["type"], 5011)
        categories = graph["fields"]["eeodpaplgmo"]["items"]
        stages = [s for q in categories for s in q["fields"]["jigggeglllm"]["items"]]
        tasks = [t for s in stages for t in s["fields"]["cjombjebfdg"]["items"]]
        self.assertEqual((len(categories), len(stages), len(tasks)), (8, 56, 168))
        handler.tpl.get.assert_not_called()

    def test_progress_initializes_both_collections_without_event_invoice(self):
        handler = self.handler()
        result = read(handler.handle("28/2", b"\x00\x00\x00", Mock(userid=100001)))
        self.assertEqual(result["type"], 5003)
        fields = result["fields"]
        self.assertEqual(fields["invoices"]["fields"]["invoices"]["items"], [])
        self.assertEqual(fields["fish"], {"alias": "202", "items": []})
        self.assertEqual(fields["tasks"], {"alias": "201", "items": []})
        handler.tpl.get.assert_not_called()

    def test_initialization_does_not_block_low_level_profiles_or_change_level(self):
        # Native initialization runs even below level 10; the client gates page
        # entry itself. Rejecting either startup call would poison its cache.
        handler = self.handler()
        for level in (2, 9, 10, 40):
            session = Mock(userid=100001, level=level)
            with self.subTest(level=level):
                for cmd in ("28/1", "28/2"):
                    self.assertIsInstance(handler.handle(cmd, b"", session), bytes)
                self.assertEqual(session.level, level)

    def test_malformed_request_is_an_rpc_error_and_next_valid_call_succeeds(self):
        handler = self.handler()
        for cmd in ("28/1", "28/2"):
            with self.subTest(cmd=cmd):
                with self.assertRaises(RpcError):
                    handler.handle(cmd, b"\x01\x00\x0d\x01\x00\x00\x00\x00", Mock(userid=100001))
                self.assertIsInstance(handler.handle(cmd, b"\x00\x00\x00", Mock(userid=100001)), bytes)


if __name__ == "__main__":
    unittest.main()
