"""Native new-item reward array, independent of the card-drop draw and database."""
import unittest

from rf4server import cardcollection, catchprogress, dtomodel, items
from rf4server.templates import Templates, build_profile


class CardRewardProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()
        cls.card = cardcollection.pending_object({
            "item_id": "card_c_carp", "guid": b"c" * 16, "fish_guid": b"f" * 16,
            "weight_g": 2000, "length_m": .5, "grade": 3, "rarity": 0,
            "bait": "bloodworm", "place": "level_001_lake", "caught_at": 1700000000,
            "acquired_at": 1700000000,
        })
        cls.profile = build_profile(cls.templates.get("3/1"), 12345, "card-protocol", 1)
        cls.xp = {"catch_xp": 100, "levels_gained": 0}

    def rewards(self, payload):
        a, b = catchprogress._fields(payload, 801, 5)["iingicaldbk"]
        _, value, end = dtomodel.decode_value(items.layouts(), payload, a)
        self.assertEqual(end, b)
        return value

    def test_low_and_full_capture_add_card_in_native_array_and_reinjection_is_idempotent(self):
        for captured in (self.templates.get("14/4"), self.templates.get_full("14/4")):
            result = catchprogress.inject(captured, self.xp, self.profile, card_reward=self.card)
            reward = self.rewards(result)
            self.assertEqual((reward["name"], len(reward["items"])), ("61", 1))
            self.assertEqual(reward["items"][0]["type"], 11301)
            self.assertEqual(reward["items"][0]["fields"][dtomodel.FIELD_GUID], b"c" * 16)
            self.assertEqual(catchprogress.inject(result, self.xp, self.profile,
                                                 card_reward=self.card), result)

    def test_existing_noncard_awards_are_byte_preserved_when_appending(self):
        captured = self.templates.get("14/4")
        # A prior item reward may contain arbitrary bytes; append, never replace
        # the whole result array with just the new card.
        original_item = dtomodel.encode_value(items.layouts(), self.card["fields"]["peipahjmida"])
        original = b"\x03\x0261\x01\x00" + original_item
        a, b = catchprogress._fields(captured, 801, 5)["iingicaldbk"]
        prepared = captured[:a] + original + captured[b:]
        result = catchprogress.inject(prepared, self.xp, self.profile, card_reward=self.card)
        start, stop = catchprogress._fields(result, 801, 5)["iingicaldbk"]
        self.assertEqual(result[start:start + 6], b"\x03\x0261\x02\x00")
        self.assertEqual(result[start + 6:start + 6 + len(original_item)], original_item)
        self.assertEqual([item["type"] for item in self.rewards(result)["items"]], [25, 11301])
        self.assertGreater(stop - start, len(original))

    def test_empty_native_array_and_absent_reward(self):
        captured = self.templates.get("14/4")
        a, b = catchprogress._fields(captured, 801, 5)["iingicaldbk"]
        prepared = captured[:a] + b"\x03\x0261\x00\x00" + captured[b:]
        result = catchprogress.inject(prepared, self.xp, self.profile, card_reward=self.card)
        self.assertEqual(len(self.rewards(result)["items"]), 1)
        untouched = catchprogress.inject(prepared, self.xp, self.profile)
        self.assertEqual(self.rewards(untouched), {"name": "61", "items": []})

    def test_collection_card_and_wrong_native_type_are_rejected_before_delivery(self):
        captured = self.templates.get("14/4")
        for change in ({"type": 11304}, {"fields": {**self.card["fields"], dtomodel.FIELD_CONTAINER: 0}},
                       {"fields": {**self.card["fields"], "odflendafcg": b"d" * 16}},
                       {"fields": {**self.card["fields"], dtomodel.FIELD_GUID: b"bad"}}):
            with self.subTest(change=tuple(change)), self.assertRaises(ValueError):
                catchprogress.inject(captured, self.xp, self.profile,
                                     card_reward={**self.card, **change})


if __name__ == "__main__":
    unittest.main()
