"""Player HUD state wire encoding and preservation of unrelated profile data."""

import json
import math
import struct
import unittest

from rf4proto import phoenix as px
from rf4server import vitals
from rf4server.templates import Templates


def native_condition(raw):
    if raw[:5] != b"\x01\x34\x01\x00\x00" or len(raw) != 45:
        raise AssertionError("expected native condition DTO 308")
    values = struct.unpack("<7fqi", raw[5:])
    return dict(zip(("energy", "hunger", "gcljiimpfdm", "comfort",
                     "luck_penalty", "temperature", "cogbdbniaop",
                     "filetime", "clock_offset"), values))


class VitalsCodecTests(unittest.TestCase):
    STATE = {"energy": 0.2, "hunger": 0.4, "comfort": 0.6,
             "luck_penalty": 0.125, "temperature": 15.0}

    def test_hud_float_order_and_filetime_with_signed_game_minute_offset(self):
        condition = native_condition(vitals.element(self.STATE, now=1000,
                                                    game_clock_offset=-675))
        for field in ("energy", "hunger", "comfort", "luck_penalty", "temperature"):
            self.assertAlmostEqual(condition[field], self.STATE[field])
        self.assertEqual(condition["filetime"], 116444746000000000)
        self.assertEqual(condition["clock_offset"], -675)

    def test_2_2_is_a_single_308_request_with_same_world_clock_offset(self):
        packet = vitals.push_payload(self.STATE, now=1000, game_clock_offset=212)
        self.assertEqual(packet[:7], px.REQUEST_PREFIX + b"\x01\x00")
        self.assertEqual(packet[-1:], b"\x01")
        self.assertEqual(len(packet), 53)
        self.assertEqual(native_condition(packet[7:-1])["clock_offset"], 212)

    def test_profile_patch_updates_state_but_preserves_all_other_bytes_and_clock(self):
        templates = Templates()
        for original in (templates.get("3/1"), templates.get_full("3/1")):
            with self.subTest(profile_size=len(original)):
                start, end = vitals.profile_span(original)
                before = native_condition(original[start:end])
                updated = vitals.inject_profile(original, self.STATE, now=1000)
                start2, end2 = vitals.profile_span(updated)
                after = native_condition(updated[start2:end2])
                self.assertEqual(updated[:start2], original[:start])
                self.assertEqual(updated[end2:], original[end:])
                self.assertEqual(after["clock_offset"], before["clock_offset"])
                self.assertEqual(after["filetime"], 116444746000000000)
                self.assertAlmostEqual(after["energy"], 0.2)
                self.assertAlmostEqual(vitals.read_profile(updated)["odmpgbjjlnc"], 0.4)

    def test_long_utf8_avatar_fields_are_preserved_without_generic_reencoding(self):
        from rf4server.fishing_tours import profile_spans

        original = Templates().get("3/1")
        avatar = ("https://example.invalid/avatar/" + "鱼" * 120).encode("utf-8")
        for name in ("pglnncllkih", "jpjpjellifi"):
            start, end = profile_spans(original)[name]
            original = original[:start] + struct.pack("<H", len(avatar)) + avatar + original[end:]
        updated = vitals.inject_profile(original, self.STATE, now=1000)
        for name in ("pglnncllkih", "jpjpjellifi"):
            start, end = profile_spans(updated)[name]
            self.assertEqual(updated[start:end], struct.pack("<H", len(avatar)) + avatar)

    def test_bounds_and_invalid_clock_values(self):
        fields = native_condition(vitals.element({"energy": 5, "hunger": -5}, now=0))
        self.assertEqual(fields["energy"], 1)
        self.assertEqual(fields["hunger"], 0)
        for offset in (True, 2.5, 2**31, -(2**31)-1):
            with self.subTest(offset=offset):
                with self.assertRaises(ValueError):
                    vitals.element(self.STATE, game_clock_offset=offset)
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    vitals.element({"energy": value, "hunger": 1}, now=0)

    def test_food_catalog_covers_real_definitions_and_preserves_eligibility(self):
        definitions_path = vitals.RULES_PATH.with_name("item_defs.json")
        with definitions_path.open(encoding="utf-8") as source:
            definitions = json.load(source)
        rules = vitals.food_rules()
        expected = {name: row for name, row in definitions.items() if row[1] == 26}
        self.assertEqual(set(rules["items"]), set(expected))
        for name, entry in rules["items"].items():
            with self.subTest(item=name):
                self.assertEqual(entry["definition_index"], expected[name][0])
                self.assertIs(type(entry["edible"]), bool)
                self.assertIs(type(entry["initial_servings"]), int)
                self.assertGreaterEqual(entry["initial_servings"], 0)
                effect = vitals.food_effect(name)
                self.assertEqual(effect is not None, entry["edible"])
                if effect:
                    for key in ("energy_delta", "hunger_delta", "comfort_delta"):
                        value = float(effect.get(key, 0))
                        self.assertTrue(math.isfinite(value))
                        self.assertGreaterEqual(value, 0)
                        self.assertLessEqual(value, 1)

    def test_ingredients_and_unknown_objects_cannot_restore_stamina(self):
        for name in ("ab_tea_can", "big_coffee_can", "beef", "not_a_real_food"):
            with self.subTest(item=name):
                self.assertIsNone(vitals.food_effect(name))
        self.assertGreater(vitals.food_effect("thermos_coffee")["energy_delta"],
                           vitals.food_effect("thermos_tea")["energy_delta"])


if __name__ == "__main__":
    unittest.main()
