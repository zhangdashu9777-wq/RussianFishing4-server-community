"""Native skill/record result fields, with byte-preserving variable profiles."""

import struct
import unittest
from unittest.mock import patch

from rf4proto import phoenix as px
from rf4server import catchprogress, dtomodel, skills, vitals
from rf4server.fishing_tours import profile_spans
from rf4server.templates import Templates, build_profile
from rf4state import skills as skill_state


class CatchDetailProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tpl = Templates()
        cls.lay = dtomodel.Layouts()

    def profile(self, source, *, long=False):
        result = build_profile(source, 4321, "钓鱼" * 25 if long else "skill-test", 12,
                               balance=123456, gold=100, exp_total=2**40,
                               exp_in_level=0, exp_to_next=1000)
        if long:
            avatar = ("https://example.invalid/" + "鱼" * 160).encode()
            for name in ("pglnncllkih", "jpjpjellifi"):
                start, end = profile_spans(result)[name]
                result = result[:start] + struct.pack("<H", len(avatar)) + avatar + result[end:]
        return vitals.inject_profile(result, {"energy": .9, "hunger": .8}, now=1000)

    def categories(self, progress=None, points=None):
        snapshot = {category: {"progress": (progress or {}).get(category, 100.0),
                               "points": (points or {}).get(category, {})}
                    for category in skill_state.ALL_CATEGORIES}
        with patch.object(skill_state, "get_progress", side_effect=AssertionError("separate DB read")), \
                patch.object(skill_state, "capped_points", side_effect=AssertionError("separate DB read")):
            return skills.build_categories_array(self.tpl.get("5/1"), self.lay, 4321, snapshot=snapshot)

    def native_progress(self, data):
        # The first seven ruler Int32s and next scalar fields put 310 at 53.
        self.assertEqual(data[53:58], px.enc_object(310, b""))
        xp, level, category, gain = struct.unpack_from("<qiBf", data, 58)
        pos = 75
        if data[pos] == 0:
            unlocks = []
            pos += 1
        else:
            self.assertEqual(data[pos:pos + 5], b"\x07\x03245")
            count = struct.unpack_from("<H", data, pos + 5)[0]
            unlocks = list(struct.unpack_from("<" + "i" * count, data, pos + 7))
            pos += 7 + count * 4
        self.assertEqual(data[pos:pos + 10], b"\x00" * 4 + b"\x03\x0231\x00\x00")
        return (xp, level, category, gain, unlocks), pos + 10

    def ruler(self):
        return {"valuable_g": 501, "trophy_g": 15002, "super_g": 20003,
                "absolute_g": 30004, "pond_g": 25005, "weekly_g": 17006, "personal_g": 13007}

    def test_real_captures_deliver_primary_skill_gain_all_category_totals_and_unlocks(self):
        awards = [{"category": 1, "gain": .1, "unlocks": [506]},
                  {"category": 2, "gain": .1, "unlocks": [719, 506]}]
        categories = self.categories({1: 45.0, 2: 100.1})
        for get in (self.tpl.get, self.tpl.get_full):
            with self.subTest(capture=get.__name__):
                before, profile = get("14/4"), self.profile(get("3/1"))
                after = catchprogress.inject(before, {"catch_xp": 2**40, "levels_gained": 2}, profile,
                                             skill_awards=awards, skill_categories=categories,
                                             primary_category=2, ruler=self.ruler())
                native, end = self.native_progress(after)
                self.assertEqual(native[:3], (2**40, 2, 2))
                self.assertAlmostEqual(native[3], .1, places=6)
                self.assertEqual(native[4], [506, 719])
                self.assertEqual(struct.unpack_from("<7i", after, 17), tuple(self.ruler().values()))
                delta = end - 86
                # Fish/record details between progress and profile retain all bytes.
                self.assertEqual(after[end:289 + delta], before[86:289])
                self.assertEqual(after[289 + delta:289 + delta + len(categories)], categories)
                profile_pos = 289 + delta + len(categories)
                self.assertEqual(after[profile_pos:profile_pos + len(profile)], profile)
                self.assertEqual(after[profile_pos + len(profile):], before[291:])
                self.assertEqual(catchprogress.read_progress(after)["hfahneklkcp"],
                                 {"name": "245", "items": [506, 719]})
                catchprogress.validate(after)
                self.assertEqual(catchprogress.inject(
                    after, {"catch_xp": 2**40, "levels_gained": 2}, profile,
                    skill_awards=awards, skill_categories=categories,
                    primary_category=2, ruler=self.ruler()), after)

    def test_capped_or_replayed_skills_do_not_show_a_false_gain_or_unlock(self):
        before, profile = self.tpl.get("14/4"), self.profile(self.tpl.get("3/1"))
        for awards, primary, expected_category in (
            ([{"category": 1, "gain": 0, "unlocks": []}], 1, 0),
            ([{"category": 1, "gain": 0, "unlocks": []},
              {"category": 2, "gain": .1, "unlocks": []}], 1, 2),
        ):
            with self.subTest(awards=awards):
                result = catchprogress.inject(before, {"catch_xp": 1, "levels_gained": 0}, profile,
                                              skill_awards=awards, primary_category=primary)
                native, _ = self.native_progress(result)
                self.assertEqual(native[2], expected_category)
                self.assertEqual(native[4], [])

    def test_long_names_avatars_and_guid_marker_collisions_preserve_all_unrelated_bytes(self):
        before = bytearray(self.tpl.get("14/4"))
        # Deliberate lookalikes in fish GUID/scalars must never become patch sites.
        guid = b"\x07\x03245" + px.enc_object(310, b"") + b"\x03\x03121!"
        self.assertEqual(len(guid), 16)
        before[164:180] = guid
        before[45:53] = px.enc_object(310, b"") + b"xyz"
        fish_name = px.enc_str8("long_fish_name_for_structural_validation")
        before = bytes(before[:91]) + fish_name + bytes(before[98:])
        profile_pos = 290 + len(fish_name) - 7
        profile = self.profile(self.tpl.get_full("3/1"), long=True)
        categories = self.categories({11: 123.4})
        after = catchprogress.inject(before, {"catch_xp": 77, "levels_gained": 0}, profile,
                                     skill_awards=[{"category": 11, "gain": .1, "unlocks": [1007]}],
                                     skill_categories=categories)
        _, end = self.native_progress(after)
        delta = end - 86
        self.assertEqual(after[:53], before[:53])
        self.assertEqual(after[end:profile_pos - 1 + delta], before[86:profile_pos - 1])
        new_profile_pos = profile_pos - 1 + delta + len(categories)
        self.assertEqual(after[new_profile_pos:new_profile_pos + len(profile)], profile)
        self.assertEqual(after[new_profile_pos + len(profile):], before[profile_pos + 1:])
        self.assertIn(guid, after)
        catchprogress.validate(after)

    def test_ruler_zero_records_are_omitted_and_never_use_theoretical_max_as_record(self):
        before = self.tpl.get("14/4")
        ruler = self.ruler()
        for field in ("absolute_g", "pond_g", "weekly_g", "personal_g"):
            ruler[field] = 0
        after = catchprogress.rewrite_ruler(before, ruler)
        self.assertEqual(struct.unpack_from("<7i", after, 17), (501, 15002, 20003, 0, 0, 0, 0))
        self.assertEqual(after[:17], before[:17])
        self.assertEqual(after[45:], before[45:])

    def test_snapshot_encodes_real_unlock_thresholds_and_keeps_legacy_db_calls_optional(self):
        thresholds = skills.thresholds(self.tpl.get("5/1"), self.lay, 1)
        threshold = min(value for value in thresholds.values() if value > 0)
        array = self.categories({1: threshold}, {1: {501: 3}})
        _, decoded, end = dtomodel.decode_value(self.lay, array)
        self.assertEqual(end, len(array))
        fields = next(row["fields"] for row in decoded["items"] if row["fields"]["ndnngghaelp"] == 1)
        self.assertAlmostEqual(fields["ggflehiachl"], threshold)
        for sub in fields["hfahneklkcp"]["items"]:
            sub = sub["fields"]
            self.assertEqual(bool(sub["amfiahegdje"]), thresholds[sub["iiijkdapekg"]] <= threshold)
            self.assertEqual(sub["dlmaaeecbci"], thresholds[sub["iiijkdapekg"]])
        with patch.object(skill_state, "get_progress", return_value=100.0) as get, \
                patch.object(skill_state, "capped_points", return_value={}):
            legacy = skills.build_categories_array(self.tpl.get("5/1"), self.lay, 4321)
        self.assertTrue(get.called)
        self.assertEqual(legacy, self.categories())

    def test_invalid_skill_awards_ruler_values_and_arrays_are_rejected(self):
        before, profile = self.tpl.get("14/4"), self.profile(self.tpl.get("3/1"))
        for awards in (
            [{"category": 4, "gain": .1}], [{"category": 1, "gain": float("nan")}],
            [{"category": 1, "gain": -.1}], [{"category": True, "gain": .1}],
            [{"category": 1, "gain": 0, "unlocks": [506]}],
            [{"category": 1, "gain": .1, "unlocks": [2**31]}],
            [{"category": 1, "gain": .1}, {"category": 1, "gain": .1}],
        ):
            with self.subTest(awards=awards), self.assertRaises(ValueError):
                catchprogress.inject(before, {"catch_xp": 1, "levels_gained": 0}, profile, skill_awards=awards)
        for value in (-1, 2**31, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                catchprogress.rewrite_ruler(before, {**self.ruler(), "personal_g": value})
        categories = self.categories()
        for bad in (b"", categories[:-1], categories + b"\x00", categories.replace(b"121", b"120", 1)):
            with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                catchprogress.inject(before, {"catch_xp": 1, "levels_gained": 0}, profile, skill_categories=bad)

    def test_unlock_array_requires_correct_native_type_and_complete_raw_ints(self):
        before, profile = self.tpl.get("14/4"), self.profile(self.tpl.get("3/1"))
        result = catchprogress.inject(before, {"catch_xp": 1, "levels_gained": 0}, profile,
                                      skill_awards=[{"category": 1, "gain": .1, "unlocks": [506]}])
        self.assertEqual(result[75:80], b"\x07\x03245")
        for bad in (result[:79] + b"6" + result[80:],
                    result[:80] + b"\xff\xff" + result[82:], result[:85],
                    result[:82] + struct.pack("<i", -1) + result[86:]):
            with self.assertRaises(ValueError):
                catchprogress.validate(bad)


if __name__ == "__main__":
    unittest.main()
