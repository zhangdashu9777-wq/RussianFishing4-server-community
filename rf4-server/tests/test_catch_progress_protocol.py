"""Native catch XP/level fields and byte-preserving updates of captured 801s."""

import struct
import unittest

from rf4proto import phoenix as px
from rf4server import catchprogress, vitals
from rf4server.fishing_tours import profile_spans
from rf4server.templates import Templates, build_profile


# Independently checked against the captured 14/4 messages and native writers:
# 801 -> one array-174 entry -> 813 -> 310 -> fish25 -> result profile307.
# Both captures have the same 801 layout; their standalone profiles differ.
PROGRESS_START, PROGRESS_END = 53, 86
SPECIES_START, SPECIES_END = 91, 98
PROFILE_START = 290
FISH_GUID_START = 164


def native_progress(payload):
    """Read the actual C# writer's i64/i32 fields without the DTO decoder."""
    if payload[PROGRESS_START:PROGRESS_START + 5] != px.enc_object(310, b""):
        raise AssertionError("missing native progress object")
    return struct.unpack_from("<qi", payload, PROGRESS_START + 5)


class CatchProgressProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        templates = Templates()
        cls.captures = {
            "low": (templates.get("14/4"), templates.get("3/1")),
            "full": (templates.get_full("14/4"), templates.get_full("3/1")),
        }

    def profile(self, source, *, long_fields=False):
        nickname = "钓鱼经验" * 15 if long_fields else "catch_test"
        profile = build_profile(source, 123456, nickname, 12,
                                balance=7654321, gold=8765,
                                exp_total=2**40 + 123, exp_in_level=123,
                                exp_to_next=456789)
        if long_fields:
            avatar = ("https://example.invalid/" + "头像" * 120).encode("utf-8")
            for name in ("pglnncllkih", "jpjpjellifi"):
                start, end = profile_spans(profile)[name]
                profile = (profile[:start] + struct.pack("<H", len(avatar))
                           + avatar + profile[end:])
        return vitals.inject_profile(profile, {"energy": 0.42, "hunger": 0.73}, now=1000)

    def assert_only_progress_and_profile_changed(self, before, after, profile, profile_start):
        # 310 has a fixed native 33-byte encoding when bonus arrays are empty.
        self.assertEqual(after[:PROGRESS_START], before[:PROGRESS_START])
        self.assertEqual(after[PROGRESS_END:profile_start], before[PROGRESS_END:profile_start])
        self.assertEqual(after[profile_start:profile_start + len(profile)], profile)
        self.assertEqual(after[profile_start + len(profile):], before[profile_start + 1:])

    def test_real_low_and_full_results_have_native_xp_and_level_delta(self):
        for name, (captured, original_profile) in self.captures.items():
            with self.subTest(capture=name):
                self.assertEqual(len(captured), 763)
                self.assertEqual(captured[PROFILE_START:PROFILE_START + 1], b"\x00")
                self.assertEqual(native_progress(captured), (0, 0))
                catchprogress.validate(captured)
                profile = self.profile(original_profile)
                updated = catchprogress.inject(captured, {"catch_xp": 13579, "levels_gained": 3}, profile)
                catchprogress.validate(updated)
                self.assertEqual(native_progress(updated), (13579, 3))
                fields = catchprogress.read_progress(updated)
                self.assertEqual(fields["chcoimbpmbc"], 13579)
                self.assertEqual(fields["iamiobmnmlo"], 3)
                self.assertEqual(fields["ndnngghaelp"], 0)
                self.assertEqual(fields["ooahcfmdjec"], 0)
                self.assertIsNone(fields["hfahneklkcp"])
                self.assertEqual(fields["cgpjmblcjif"], 0)
                self.assertEqual(fields["dmcgapifbdm"], {"name": "31", "items": []})
                self.assert_only_progress_and_profile_changed(captured, updated, profile, PROFILE_START)

    def test_variable_fish_name_and_long_utf8_profile_preserve_every_other_byte(self):
        for capture_name, (captured, original_profile) in self.captures.items():
            for fish_name in ("x", "salmon_atlantic", "中华鲟" * 20):
                with self.subTest(capture=capture_name, fish_name=fish_name):
                    raw = fish_name.encode("utf-8")
                    species = bytes((len(raw),)) + raw
                    changed = captured[:SPECIES_START] + species + captured[SPECIES_END:]
                    offset = PROFILE_START + len(species) - (SPECIES_END - SPECIES_START)
                    profile = self.profile(original_profile, long_fields=True)
                    updated = catchprogress.inject(changed, {"catch_xp": 800, "levels_gained": 1}, profile)
                    catchprogress.validate(updated)
                    self.assertEqual(native_progress(updated), (800, 1))
                    self.assert_only_progress_and_profile_changed(changed, updated, profile, offset)
                    # Replacing an already populated profile must not append a
                    # second profile or alter the long native str16 avatars.
                    self.assertEqual(catchprogress.inject(updated, {"catch_xp": 800,
                                                                   "levels_gained": 1}, profile), updated)

    def test_marker_bytes_in_unrelated_scalar_and_guid_are_never_patch_targets(self):
        captured, source_profile = self.captures["low"]
        altered = bytearray(captured)
        altered[45:53] = px.enc_object(310, b"") + b"ABC"
        collision_guid = px.enc_object(307, b"") + px.enc_object(310, b"") + b"guid!!"
        self.assertEqual(len(collision_guid), 16)
        altered[FISH_GUID_START:FISH_GUID_START + 16] = collision_guid
        altered = bytes(altered)
        profile = self.profile(source_profile)
        updated = catchprogress.inject(altered, {"catch_xp": 54321, "levels_gained": 2}, profile)
        self.assertEqual(native_progress(updated), (54321, 2))
        self.assert_only_progress_and_profile_changed(altered, updated, profile, PROFILE_START)

    def test_native_integer_limits_do_not_truncate_to_32_bits(self):
        captured, source_profile = self.captures["low"]
        profile = self.profile(source_profile)
        for gain, levels in ((0, 0), (2**31 + 12345, 1), (2**63 - 1, 2**31 - 1)):
            with self.subTest(gain=gain, levels=levels):
                updated = catchprogress.inject(captured, {"catch_xp": gain, "levels_gained": levels}, profile)
                self.assertEqual(native_progress(updated), (gain, levels))
                self.assertEqual(catchprogress.read_progress(updated)["chcoimbpmbc"], gain)

    def test_rejects_invalid_integer_awards(self):
        captured, source_profile = self.captures["low"]
        profile = self.profile(source_profile)
        for key, bad_values in (("catch_xp", (-1, 2**63, 1.5, True, "100")),
                                ("levels_gained", (-1, 2**31, 1.5, True, "1")),
                                ("skill_points_gained", (-1, 2**31, 1.5, True, "1"))):
            for bad in bad_values:
                with self.subTest(field=key, value=bad):
                    award = {"catch_xp": 10, "levels_gained": 1, key: bad}
                    with self.assertRaises(ValueError):
                        catchprogress.inject(captured, award, profile)

    def test_native_point_gain_and_spare_balance_are_different_fields(self):
        captured, source = self.captures["low"]
        profile = build_profile(source, 123456, "新等级", 30, spare_points=17)
        payload = catchprogress.inject(captured, {"catch_xp": 1000, "levels_gained": 2,
                                                 "skill_points_gained": 5}, profile)
        self.assertEqual(catchprogress.read_progress(payload)["cgpjmblcjif"], 5)
        start, end = profile_spans(profile)["hciiidieffn"]
        self.assertEqual(profile[start:end], struct.pack("<i", 17))

    def test_null_progress_is_replaced_at_its_structural_field(self):
        captured, source_profile = self.captures["low"]
        empty = captured[:PROGRESS_START] + b"\x00" + captured[PROGRESS_END:]
        self.assertEqual(catchprogress.read_progress(empty), {})
        profile = self.profile(source_profile)
        updated = catchprogress.inject(empty, {"catch_xp": 123, "levels_gained": 0}, profile)
        expected = catchprogress.inject(captured, {"catch_xp": 123, "levels_gained": 0}, profile)
        self.assertEqual(updated, expected)

    def test_rejects_wrong_dto_types_multiple_catches_truncation_and_trailing_data(self):
        captured, source_profile = self.captures["low"]
        profile = self.profile(source_profile)
        malformed = {
            "outer type": px.enc_object(802, captured[5:]),
            "catch type": captured[:12] + px.enc_object(812, captured[17:]),
            "progress type": captured[:53] + px.enc_object(308, captured[58:]),
            "fish type": captured[:86] + px.enc_object(26, captured[91:]),
            "profile type": captured[:290] + px.enc_object(308, b"\x00" * 40) + captured[291:],
            "two catches": captured[:10] + struct.pack("<H", 2) + captured[12:222] * 2 + captured[222:],
            "zero catches": captured[:10] + b"\x00\x00" + captured[222:],
            "trailing garbage": captured + b"\x00",
        }
        for length in (0, 4, 12, 17, 53, 65, 85, 120, 132, 290, 762):
            malformed["truncated at %d" % length] = captured[:length]
        for label, payload in malformed.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    catchprogress.validate(payload)
                with self.assertRaises(ValueError):
                    catchprogress.inject(payload, {"catch_xp": 1, "levels_gained": 0}, profile)

    def test_after_profile_must_be_one_complete_native_307(self):
        captured, source_profile = self.captures["low"]
        profile = self.profile(source_profile, long_fields=True)
        for bad in (b"", b"\x00", px.enc_object(308, b"\x00" * 40),
                    profile[:5], profile[:-1], profile + b"\x00"):
            with self.subTest(size=len(bad)):
                with self.assertRaises(ValueError):
                    catchprogress.inject(captured, {"catch_xp": 1, "levels_gained": 0}, bad)


if __name__ == "__main__":
    unittest.main()
