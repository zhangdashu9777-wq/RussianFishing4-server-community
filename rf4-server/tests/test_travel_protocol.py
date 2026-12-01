import copy
import os
import struct
import tempfile
import unittest
from unittest.mock import patch

from rf4proto import phoenix
from rf4server import travel
from rf4server.templates import Templates, build_profile
from rf4state import accounts, dbutil, travel as state


class TravelProtocolTests(unittest.TestCase):
    RULES = {
        "schema_version": 1,
        "maps": {"lake": {"entry_fee_cents": 100, "permanent_gold": 7, "house_id": "lake_house"}},
        "houses": {"lake_house": {"place": "lake", "silver_cents": 1200, "gold": 12}},
    }

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patch = patch.object(accounts, "DB", os.path.join(self.temp.name, "account.db"))
        self.patch.start()
        self.userid = accounts.create("travel-protocol")
        accounts.set_gold(self.userid, 100)

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.temp.cleanup()

    def request(self, cmd, params, rules=None):
        return travel.process_purchase(self.userid, cmd, params, rules=self.RULES if rules is None else rules)

    def test_permanent_request_uses_gold_and_house_uses_selected_currency(self):
        self.assertTrue(self.request("3/37", ["lake", 1, 7])["allowed"])
        self.assertTrue(self.request("3/33", ["lake_house", 1200, False])["allowed"])
        self.assertEqual(accounts.get_gold(self.userid), 93)
        self.assertEqual(accounts.get_money(self.userid), 3800)
        self.assertEqual(state.ownership(self.userid, "lake"), {"permanent": True, "house": True})

    def test_duplicate_request_never_debits_twice(self):
        self.request("3/33", ["lake_house", 12, True])
        result = self.request("3/33", ["lake_house", 12, True])
        self.assertEqual((result["reason"], result["charged"]), ("already_owned", 0))
        self.assertEqual(accounts.get_gold(self.userid), 88)

    def test_client_quote_cannot_set_price(self):
        for cmd, params in (("3/37", ["lake", 1, 1]), ("3/33", ["lake_house", 1, False])):
            self.assertEqual(self.request(cmd, params)["reason"], "price_mismatch")
        self.assertEqual(state.owned_places(self.userid), {})
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(accounts.get_gold(self.userid), 100)

    def test_unknown_package_and_wrong_argument_types_fail_without_grant(self):
        for params in (["lake", 2, 7], ["lake", 3, 7]):
            self.assertEqual(self.request("3/37", params)["reason"], "unsupported_package")
        for params in (["lake", True, 7], ["lake", 1, True], ["lake", 1]):
            self.assertEqual(self.request("3/37", params)["reason"], "invalid_arguments")
        self.assertEqual(self.request("3/33", ["lake_house", 1200, 0])["reason"], "invalid_arguments")
        self.assertEqual(state.owned_places(self.userid), {})

    def test_missing_price_and_unknown_house_fail_closed(self):
        rules = copy.deepcopy(self.RULES)
        rules["maps"]["lake"]["permanent_gold"] = None
        rules["houses"]["lake_house"]["silver_cents"] = None
        self.assertEqual(self.request("3/37", ["lake", 1, 0], rules)["reason"], "price_unavailable")
        self.assertEqual(self.request("3/33", ["lake_house", 0, False], rules)["reason"], "price_unavailable")
        self.assertEqual(self.request("3/33", ["other_house", 1, False])["reason"], "unknown_house")
        self.assertEqual(state.owned_places(self.userid), {})

    def test_profile_replaces_exact_arrays_without_losing_other_fields(self):
        tpl = Templates()
        state.purchase(self.userid, "lake", "permanent", 0)
        state.purchase(self.userid, "lake", "house", 0)
        for source in (tpl.get("3/1"), tpl.get_full("3/1")):
            profile = build_profile(source, self.userid, "traveler", 2, balance=4321, gold=98)
            spans = travel._ownership_spans(profile)
            self.assertEqual(profile[spans[travel.HOUSE_FIELD][0]:spans[travel.HOUSE_FIELD][1]], b"\x04\x00\x00")
            self.assertEqual(profile[spans[travel.PERMANENT_FIELD][0]:spans[travel.PERMANENT_FIELD][1]], b"\x04\x00\x00")
            updated = travel.inject_profile_ownership(profile, self.userid, rules=self.RULES)
            expected = profile
            replacements = {travel.HOUSE_FIELD: ["lake_house"], travel.PERMANENT_FIELD: ["lake"]}
            for name, (start, end) in sorted(spans.items(), key=lambda item: item[1][0], reverse=True):
                expected = expected[:start] + phoenix.enc_string_array(replacements[name]) + expected[end:]
            self.assertEqual(updated, expected)
            self.assertEqual(travel.inject_profile_ownership(updated, self.userid, rules=self.RULES), updated)
            other = accounts.create("no-rights")
            self.assertEqual(travel.inject_profile_ownership(updated, other, rules=self.RULES), profile)

    def test_profile_checks_real_str16_offsets_and_rejects_truncation(self):
        profile = Templates().get("3/1")
        spans = travel._ownership_spans(profile)
        self.assertEqual(spans[travel.HOUSE_FIELD], (295, 298))
        self.assertEqual(spans[travel.PERMANENT_FIELD], (299, 302))
        for payload in (b"\x00", profile[:296], profile[:300]):
            with self.assertRaises(ValueError):
                travel.inject_profile_ownership(payload, self.userid, rules=self.RULES)

    def test_missing_entry_fee_is_not_silently_free(self):
        self.assertEqual(travel.entry_fee("lake", rules=self.RULES), 100)
        self.assertIsNone(travel.entry_fee("missing", rules=self.RULES))


if __name__ == "__main__":
    unittest.main()
