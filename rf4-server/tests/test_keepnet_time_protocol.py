"""Catch age stays stable across the three fish DTO routes and cache updates.

Fixtures are synthetic; database reads are mocked. Decode wire offsets directly
instead of testing with the same encoder that writes the timestamps.
"""
import copy
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from rf4server import bitefish, keepnet, market


DATA = Path(__file__).resolve().parents[1] / "data"
FILETIME_EPOCH_TICKS = 116_444_736_000_000_000
DOTNET_EPOCH_TICKS = 621_355_968_000_000_000
TICKS_PER_SECOND = 10_000_000
GUID = bytes.fromhex("1029384756aabbccddeeff0192837465")
CAUGHT = 1_700_000_001.125
EXPECTED_FILETIME = FILETIME_EPOCH_TICKS + 17_000_000_011_250_000


def fish_row(**overrides):
    row = {
        "guid": GUID, "system_id": "c.carp", "weight_g": 1234,
        "length_m": 0.421, "fish_size": 2, "rarity": 0,
        "place": "level_018_moskitnoe", "bait": "lure_test_long_bait",
        "caught_at": CAUGHT,
    }
    row.update(overrides)
    return row


def wire_times(packet, guid=GUID):
    """Read dgnoilmagpc, adhajflcpcd, iingicaldbk from a type 25 DTO."""
    start = packet.index(keepnet.CATCH_TYPE)
    species_length = packet[start + 5]
    # Fish-specific creation FILETIME follows species/weight/length/two enums.
    fish_time_at = start + 6 + species_length + 10
    guid_at = packet.index(guid, fish_time_at + 8)
    parent_at = guid_at + 16
    parent_present = packet[parent_at]
    if parent_present not in (0, 1):
        raise AssertionError("bad parent GUID marker")
    container_at = parent_at + 1 + (16 if parent_present else 0)
    return {
        "caught": struct.unpack_from("<q", packet, fish_time_at)[0],
        "modified": struct.unpack_from("<q", packet, container_at + 13)[0],
        "created": struct.unpack_from("<q", packet, container_at + 21)[0],
        "container": packet[container_at],
        "parent": packet[parent_at + 1:parent_at + 17] if parent_present else None,
    }


def catch_packet(caught_at=CAUGHT, *, explicit=True, species="c.carp"):
    templates = json.loads((DATA / "templates" / "full.json").read_text(encoding="utf-8"))
    payload = bytes.fromhex(templates["templates"]["14/4"]["payload"])
    cfg = {
        "replace_species": "c.carp", "species": species, "weight_g": 1234,
        "length_m": 0.421, "catch_fish_size": 2, "catch_rarity": 0,
    }
    kwargs = {"caught_at": caught_at} if explicit else {}
    return bitefish.rewrite_catch(payload, cfg, GUID, **kwargs)


class KeepnetTimeProtocolTests(unittest.TestCase):
    def assert_capture(self, packet, expected=EXPECTED_FILETIME):
        actual = wire_times(packet)
        self.assertEqual(actual["caught"], expected)
        self.assertEqual(actual["created"], expected)
        self.assertGreater(actual["modified"], DOTNET_EPOCH_TICKS)
        return actual

    def test_old_bait_tier_labels_render_as_original_species_without_mutating_history(self):
        row=fish_row(system_id='yotsushiro',rarity=0,fish_size=4)
        original=copy.deepcopy(row)
        expected=market.rarity_code(row['place'],row['system_id'])
        self.assertIsNotNone(expected)
        self.assertNotEqual(expected,row['rarity'])
        for packet in (keepnet.keep_reply(row),keepnet.element_for(row,use45=True),keepnet.entry_element(row)):
            start=packet.index(keepnet.CATCH_TYPE)
            grade_at=start+6+packet[start+5]+8
            self.assertEqual(packet[grade_at],4)
            self.assertEqual(packet[grade_at+1],expected)
            self.assertEqual(wire_times(packet)['caught'],EXPECTED_FILETIME)
        self.assertEqual(row,original)

    def test_unknown_species_keeps_its_saved_rarity_label(self):
        row=fish_row(system_id='unknown_species_label_test',rarity=2)
        packet=keepnet.element_for(row)
        start=packet.index(keepnet.CATCH_TYPE)
        rarity_at=start+6+packet[start+5]+9
        self.assertEqual(packet[rarity_at],2)

    def test_keep_reply_and_list_use_the_persisted_capture_time(self):
        row = fish_row()
        for label, packet in (
            ("14/5", keepnet.keep_reply(row)),
            ("4/5", keepnet.element_for(row, use45=True)),
        ):
            with self.subTest(route=label):
                self.assertEqual(self.assert_capture(packet)["container"], 5)

    def test_entry_nested_fish_and_wrapper_have_same_capture_time(self):
        packet = keepnet.entry_element(fish_row())
        self.assertEqual(self.assert_capture(packet)["parent"], GUID)
        suffix = packet[-keepnet.ENTRY_SUFFIX_LEN:]
        self.assertEqual(suffix[:16], GUID)
        self.assertEqual(struct.unpack_from("<q", suffix, 38)[0], EXPECTED_FILETIME)
        self.assertGreater(struct.unpack_from("<q", suffix, 30)[0], DOTNET_EPOCH_TICKS)

    def test_landing_and_delayed_keep_reply_share_capture_time(self):
        landed = self.assert_capture(catch_packet())
        with patch("time.time", return_value=CAUGHT + 86400 + 600):
            kept = self.assert_capture(keepnet.keep_reply(fish_row()))
        self.assertEqual(landed["container"], 4)
        self.assertEqual(kept["container"], 5)
        self.assertGreater(kept["modified"], landed["modified"])

    def test_reloading_details_never_rejuvenates_a_persisted_fish(self):
        persisted = fish_row()
        versions = []
        for elapsed in (0, 3600, 86400, 2 * 86400):
            with self.subTest(elapsed=elapsed), patch.dict("os.environ", {"RF4_CORF_DETAILS": ""}), \
                    patch.object(keepnet.corf, "list_all", return_value=[copy.deepcopy(persisted)]), \
                    patch("time.time", return_value=CAUGHT + elapsed):
                details = keepnet.details(123456, [GUID])
                self.assertEqual(details[:6], keepnet.ARR_NAME + b"\x01\x00")
                versions.append(self.assert_capture(details)["modified"])
        self.assertTrue(all(a < b for a, b in zip(versions, versions[1:])))

    def test_variable_length_species_place_and_bait_do_not_move_wrong_fields(self):
        for species, place, bait in (
            ("x", "lake", "a"),
            ("c.carp", "level_018_moskitnoe", "lure_funky_deep_minnow_150_08"),
            ("test_fish_with_long_name", "synthetic_long_waterbody_name", "test_long_bait_name"),
        ):
            row = fish_row(system_id=species, place=place, bait=bait)
            for label, packet in (("14/5", keepnet.element_for(row)),
                                  ("4/5", keepnet.element_for(row, use45=True)),
                                  ("entry", keepnet.entry_element(row))):
                with self.subTest(route=label, species=species):
                    self.assert_capture(packet)
                    self.assertIn(species.encode("utf-8"), packet)
                    self.assertIn(place.encode("utf-8"), packet)
                    self.assertIn(bait.encode("utf-8"), packet)

    def test_landing_rewrite_handles_variable_species_lengths(self):
        for species in ("x", "c.carp", "synthetic_fish_long_name"):
            with self.subTest(species=species):
                self.assert_capture(catch_packet(species=species))

    def test_legacy_rewrite_call_keeps_its_existing_time_contract(self):
        packet = catch_packet(explicit=False)
        actual = wire_times(packet)
        self.assertEqual(actual["caught"], actual["created"])
        self.assertNotEqual(actual["caught"], EXPECTED_FILETIME)

    def test_unknown_keepnet_times_do_not_leak_dates_from_either_template(self):
        for invalid in (None, 0, -1, "invalid", float("nan"), float("inf")):
            row = fish_row(caught_at=invalid)
            for label, packet in (("14/5", keepnet.element_for(row)),
                                  ("4/5", keepnet.element_for(row, use45=True)),
                                  ("entry", keepnet.entry_element(row))):
                with self.subTest(route=label, invalid=repr(invalid)):
                    self.assert_capture(packet, expected=0)

    def test_missing_keepnet_time_is_unknown_rather_than_newly_caught(self):
        row = fish_row()
        del row["caught_at"]
        self.assert_capture(keepnet.element_for(row), expected=0)
        self.assert_capture(keepnet.element_for(row, use45=True), expected=0)

    def test_explicit_unknown_landing_time_does_not_restore_template_capture(self):
        # None keeps backwards compatibility; zero explicitly denotes unknown.
        self.assert_capture(catch_packet(caught_at=0), expected=0)

    def test_protocol_capture_age_and_market_share_the_24_hour_boundary(self):
        actual = self.assert_capture(keepnet.element_for(fish_row(), use45=True))
        wire_unix = (actual["caught"] - FILETIME_EPOCH_TICKS) / TICKS_PER_SECOND
        rules = {"freshness": {"after_hours": 24}}
        with patch.object(market, "_load_rules", return_value=rules):
            for elapsed, spoiled in ((86399.999, False), (86400, False), (86400.001, True)):
                with self.subTest(elapsed=elapsed):
                    self.assertEqual(market.is_spoiled(wire_unix, now=CAUGHT + elapsed), spoiled)
                    self.assertEqual(market.is_spoiled(CAUGHT, now=CAUGHT + elapsed), spoiled)

    def test_different_capture_times_remain_orderable_after_repeated_reads(self):
        first = fish_row(caught_at=CAUGHT)
        second = fish_row(caught_at=CAUGHT + 0.125)
        for use45 in (False, True, False, True):
            older = wire_times(keepnet.element_for(first, use45=use45))
            newer = wire_times(keepnet.element_for(second, use45=use45))
            self.assertLess(older["caught"], newer["caught"])
            self.assertEqual(newer["caught"] - older["caught"], 1_250_000)

    def test_filetime_conversion_does_not_add_the_epoch_as_a_float(self):
        from rf4state import catchtime
        self.assertEqual(catchtime.filetime(1_700_000_001),
                         FILETIME_EPOCH_TICKS + 17_000_000_010_000_000)
        self.assertEqual(catchtime.filetime(CAUGHT), EXPECTED_FILETIME)
        self.assertEqual(catchtime.filetime(CAUGHT + 0.125), EXPECTED_FILETIME + 1_250_000)
        self.assertEqual(catchtime.filetime("1700000001.1234567"),
                         FILETIME_EPOCH_TICKS + 17_000_000_011_234_567)

    def test_filetime_rejects_unrepresentable_legacy_dates_without_wire_overflow(self):
        from rf4state import catchtime
        for invalid in (None, False, True, 0, -1, "invalid", float("nan"),
                        float("inf"), 253_402_300_800, 10 ** 500):
            with self.subTest(invalid=repr(invalid)):
                self.assertEqual(catchtime.filetime(invalid), 0)

    def test_modified_versions_advance_when_the_wall_clock_stalls_or_rewinds(self):
        from rf4state import catchtime
        with patch("time.time", return_value=CAUGHT), \
                patch("time.time_ns", return_value=1_700_000_001_125_000_000):
            versions = [catchtime.modified_ticks() for _ in range(20)]
        with patch("time.time", return_value=CAUGHT - 100), \
                patch("time.time_ns", return_value=1_699_999_901_125_000_000):
            versions.append(catchtime.modified_ticks())
        self.assertTrue(all(a < b for a, b in zip(versions, versions[1:])))


if __name__ == "__main__":
    unittest.main()
