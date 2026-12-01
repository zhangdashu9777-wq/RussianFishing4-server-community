"""A fish DTO ends before its enclosing response's following fields.

Synthetic rows and read-only packet fixtures; handler tests use temporary saves.
"""
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import catchprogress, dtomodel, keepnet


class KeepnetDtoBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.layouts = catchprogress._layouts()
        self.row = {
            "guid": b"F" * 16, "system_id": "perch", "weight_g": 1234,
            "length_m": .41, "fish_size": 2, "rarity": 0,
            "place": "level_001_lake", "bait": "bloodworm",
            "caught_at": 1_700_000_001.125,
        }

    def decode_complete(self, packet, expected_type):
        _, obj, end = dtomodel.decode_value(self.layouts, packet)
        self.assertEqual(obj["type"], expected_type)
        self.assertEqual(end, len(packet), "DTO includes bytes owned by its enclosing response")
        return obj["fields"]

    def test_captured_keep_master_is_exactly_one_fish_object(self):
        self.decode_complete(keepnet.master(), 25)

    def test_fallback_keep_master_is_exactly_one_fish_object(self):
        self.decode_complete(bytes.fromhex(keepnet.MASTER_HEX), 25)

    def test_list_master_is_exactly_one_fish_object(self):
        self.decode_complete(keepnet.master45(), 25)

    def test_both_element_routes_return_only_the_fish(self):
        for use45 in (False, True):
            with self.subTest(use45=use45):
                fields = self.decode_complete(keepnet.element_for(self.row, use45=use45), 25)
                self.assertEqual(fields["cahhdnicmbn"], self.row["guid"])
                self.assertEqual(fields["daknlhmlpbj"], self.row["weight_g"])

    def test_keep_response_owns_its_two_remaining_fields(self):
        fields = self.decode_complete(keepnet.keep_reply(self.row), 800)
        updated = fields["iingicaldbk"] or fields["pbhkmflbgfb"]
        self.assertEqual(len(updated["items"]), 1)
        self.assertEqual(updated["items"][0]["fields"]["cahhdnicmbn"], self.row["guid"])
        self.assertIsNone(fields["iaimladeglm"])

    def test_legacy_entry_has_no_embedded_response_nulls(self):
        fields = self.decode_complete(keepnet.entry_element(self.row), 11301)
        self.assertEqual(fields["cahhdnicmbn"], self.row["guid"])

    def test_missing_capture_file_uses_the_same_complete_fish_fallback(self):
        expected = keepnet.master()
        with patch.object(keepnet, "_master_cache", None), \
             patch("builtins.open", side_effect=FileNotFoundError):
            actual = keepnet.master()
        self.assertEqual(actual, expected)
        self.decode_complete(actual, 25)

    def test_missing_legacy_entry_file_uses_a_complete_fallback(self):
        with patch.object(keepnet, "_entry_cache", None), \
             patch("builtins.open", side_effect=FileNotFoundError):
            fallback = bytes.fromhex(keepnet.entry_master()["element"])
        self.decode_complete(fallback, 11301)

    def test_reusing_two_keep_elements_does_not_insert_null_array_entries(self):
        first = keepnet.element_for(self.row)
        second = keepnet.element_for(dict(self.row, guid=b"S" * 16, system_id="tench"))
        packet = keepnet.ARR_NAME + b"\x02\x00" + first + second
        _, array, end = dtomodel.decode_value(self.layouts, packet)
        self.assertEqual(end, len(packet))
        self.assertEqual([item["fields"]["cahhdnicmbn"] for item in array["items"]],
                         [b"F" * 16, b"S" * 16])


class EmptyKeepResponseBoundaryTests(unittest.TestCase):
    """Real 14/5 handlers for missing catches, with every DB redirected."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-empty-keep-")
        self.redirects = []
        self.environment = patch.dict(os.environ, {
            "RF4_LOG_DIR": str(Path(self.temp.name) / "logs"),
            "RF4_STREAM_STATE_FILE": str(Path(self.temp.name) / "streams.pkl")})
        self.environment.start()
        for source in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + source.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                redirect.start()
                self.redirects.append(redirect)
        from rf4server.handlers import Handlers, PlayerSession
        from rf4server.templates import Templates
        from rf4state import accounts
        self.uid = accounts.create("empty-keep-test", level=1)
        self.session = PlayerSession("empty-keep", self.uid, "empty-keep-test", 1)
        self.handler = Handlers(Templates())

    def tearDown(self):
        from rf4state import dbutil
        dbutil.close_cached()
        for redirect in reversed(self.redirects):
            redirect.stop()
        self.environment.stop()
        self.temp.cleanup()

    def check_empty_response(self, args):
        from rf4state import corf
        packet = self.handler.handle("14/5", args, self.session)
        _, obj, end = dtomodel.decode_value(catchprogress._layouts(), packet)
        self.assertEqual(end, len(packet))
        self.assertEqual(obj["type"], 800)
        for name in ("iingicaldbk", "pbhkmflbgfb"):
            items = obj["fields"][name]
            self.assertFalse(items and items["items"])
        self.assertIsNone(obj["fields"]["iaimladeglm"])
        self.assertEqual(corf.count(self.uid), 0)

    def test_missing_fish_guid_returns_a_complete_empty_800(self):
        self.check_empty_response(b"\x00\x00")

    def test_unknown_fish_guid_returns_a_complete_empty_800(self):
        self.check_empty_response(b"\x02\x00\x0c" + b"R" * 16 + b"\x0c" + b"F" * 16 + b"\x00")


if __name__ == "__main__":
    unittest.main()
