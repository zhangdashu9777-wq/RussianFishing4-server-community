"""Tour profile bytes checked independently of the generic DTO encoder."""

import struct
import unittest
from unittest.mock import patch

from rf4server import fishing_tours as tours
from rf4server.templates import Templates


def read_entitlements(raw):
    """Client hajlpdpmnfe serializer order; array alias is independently 181."""
    if raw[:5] != b"\x03\x03181":
        raise AssertionError("expected native 1506[] alias 181")
    count = struct.unpack_from("<H", raw, 5)[0]
    pos, result = 7, []
    for _ in range(count):
        if raw[pos:pos + 5] != b"\x01\xe2\x05\x00\x00":
            raise AssertionError("expected entitlement DTO 1506")
        pos += 5
        size = raw[pos]
        pos += 1
        place = raw[pos:pos + size].decode("utf-8")
        pos += size
        purchases, remaining, active, started = struct.unpack_from("<iiBi", raw, pos)
        if active not in (0, 1):
            raise AssertionError("DTO bool must be a raw zero/one byte")
        pos += 13
        result.append({"place": place, "purchases": purchases,
                       "remaining": remaining, "active": bool(active), "started": started})
    if pos != len(raw):
        raise AssertionError("entitlement array has trailing bytes")
    return result


class FishingTourProtocolTests(unittest.TestCase):
    RULES = {"schema_version": 1, "tours": {
        "copper": {"silver_cents": 29800, "gold": 45,
                   "duration_game_minutes": 7200,
                   "rental_items": [{"item_id": "test_rod", "count": 1}]},
        "sea": {"silver_cents": 139500, "gold": 95,
                "duration_game_minutes": 7200},
    }}

    @classmethod
    def setUpClass(cls):
        tpl = Templates()
        cls.profiles = (tpl.get("3/1"), tpl.get_full("3/1"))

    def inject(self, profile, records):
        with patch.object(tours.state, "list_entitlements", return_value=records) as listing:
            updated = tours.inject_profile(profile, 724, now=12345.0)
        listing.assert_called_once_with(724, 12345.0, include_expired=True)
        spans = tours.profile_spans(updated)
        start, end = spans[tours.TOURS_FIELD]
        return updated, spans, read_entitlements(updated[start:end])

    def test_both_profiles_encode_exact_native_array_and_rebase_current_remaining(self):
        records = [
            {"place": "level_018_moskitnoe", "purchase_count": 2,
             "remaining_game_minutes": 5319, "active": True},
            {"place": "level_012_north_sea", "purchase_count": 1,
             "remaining_game_minutes": 7200, "active": False},
        ]
        for profile in self.profiles:
            with self.subTest(profile_size=len(profile)):
                original_spans = tours.profile_spans(profile)
                original_clock = original_spans["doibcbkdbee"]
                base = struct.unpack_from("<i", profile, original_clock[0] + 5)[0]
                updated, spans, result = self.inject(profile, records)
                self.assertEqual(result, [
                    {"place": "level_018_moskitnoe", "purchases": 2,
                     "remaining": 5319, "active": True, "started": base + 3},
                    {"place": "level_012_north_sea", "purchases": 1,
                     "remaining": 7200, "active": False, "started": 0},
                ])
                # Native d6cdd0: profile resets clock B, then advances 24 game
                # minutes per real minute. Refresh cannot renew original 7200.
                active = result[0]
                for real_minutes in (0, 0.5, 10, 5319 / 24):
                    current = base + 24 * real_minutes + 3
                    displayed = active["remaining"] + min(active["started"], current) - current
                    self.assertAlmostEqual(displayed, 5319 - 24 * real_minutes)
                for name, (before_start, before_end) in original_spans.items():
                    if name != tours.TOURS_FIELD:
                        after_start, after_end = spans[name]
                        self.assertEqual(updated[after_start:after_end], profile[before_start:before_end], name)

    def test_stale_template_rights_are_removed_and_expired_purchase_limit_survives(self):
        stale = [{"place": "other_account_lake", "purchase_count": 2,
                  "remaining_game_minutes": 7200, "active": True}]
        expired = [{"place": "level_012_north_sea", "purchase_count": 3,
                    "remaining_game_minutes": 0, "active": False}]
        for original in self.profiles:
            with self.subTest(profile_size=len(original)):
                seeded, _, _ = self.inject(original, stale)
                cleared, spans, rows = self.inject(seeded, [])
                self.assertEqual(rows, [])
                start, end = spans[tours.TOURS_FIELD]
                self.assertEqual(cleared[start:end], b"\x03\x03181\x00\x00")
                updated, _, rows = self.inject(seeded, expired)
                self.assertNotIn(b"other_account_lake", updated)
                self.assertEqual(rows, [{"place": "level_012_north_sea", "purchases": 3,
                                         "remaining": 0, "active": False, "started": 0}])

    def test_long_str16_profile_urls_survive_tour_injection(self):
        for profile in self.profiles:
            with self.subTest(profile_size=len(profile)):
                spans = tours.profile_spans(profile)
                encoded = ("https://example.invalid/avatar/" + "鱼" * 120).encode("utf-8")
                self.assertGreater(len(encoded), 255)
                for name in ("pglnncllkih", "jpjpjellifi"):
                    start, end = tours.profile_spans(profile)[name]
                    profile = profile[:start] + struct.pack("<H", len(encoded)) + encoded + profile[end:]
                updated, new_spans, rows = self.inject(profile, [])
                self.assertEqual(rows, [])
                for name in ("pglnncllkih", "jpjpjellifi"):
                    start, end = new_spans[name]
                    self.assertEqual(updated[start:end], struct.pack("<H", len(encoded)) + encoded)

    def test_missing_clock_fails_before_state_read(self):
        profile = self.profiles[0]
        start, end = tours.profile_spans(profile)["doibcbkdbee"]
        without_clock = profile[:start] + b"\x00" + profile[end:]
        with patch.object(tours.state, "list_entitlements") as listing:
            with self.assertRaisesRegex(ValueError, "clock 322"):
                tours.inject_profile(without_clock, 724)
        listing.assert_not_called()

    def test_purchase_currency_uses_server_price_and_passes_transaction_identity(self):
        for place, is_gold, quote, currency in (
            ("copper", False, 29800, "money"), ("copper", True, 45, "gold"),
            ("sea", False, 139500, "money"), ("sea", True, 95, "gold"),
        ):
            with self.subTest(place=place, currency=currency):
                response = {"allowed": True, "charged": quote}
                with patch.object(tours.state, "purchase", return_value=response) as purchase:
                    result = tours.process_purchase(724, [place, is_gold, quote], rules=self.RULES,
                                                    now=100.0, request_id="session:42")
                self.assertIs(result, response)
                purchase.assert_called_once_with(
                    724, place, quote, currency, 7200, 100.0,
                    asset_specs=self.RULES["tours"][place].get("rental_items", []),
                    request_id="session:42")

    def test_bad_quotes_or_argument_types_have_no_state_side_effects(self):
        invalid = (None, "copper", [], ["copper", False], ["copper", False, 29800, 1],
                   [1, False, 29800], ["copper", 0, 29800], ["copper", 1, 45],
                   ["copper", "false", 29800], ["copper", False, True],
                   ["copper", False, 29800.0], ["copper", False, "29800"])
        with patch.object(tours.state, "purchase") as purchase:
            for params in invalid:
                with self.subTest(params=params):
                    self.assertEqual(tours.process_purchase(724, params, rules=self.RULES)["reason"],
                                     "invalid_arguments")
            for params in (["copper", False, 45], ["copper", True, 29800],
                           ["sea", False, -1], ["sea", True, 0]):
                with self.subTest(params=params):
                    self.assertEqual(tours.process_purchase(724, params, rules=self.RULES)["reason"],
                                     "price_mismatch")
            self.assertEqual(tours.process_purchase(724, ["unknown", False, 0], rules=self.RULES)["reason"],
                             "unknown_place")
        purchase.assert_not_called()


if __name__ == "__main__":
    unittest.main()
