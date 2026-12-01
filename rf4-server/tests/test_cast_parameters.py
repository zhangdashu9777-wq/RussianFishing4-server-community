"""Cast requests must use the requested rod, including fallback paths.

Only production packet templates and mocked account reads are used here.
"""
import unittest
from unittest.mock import Mock, patch

from rf4server import dtomodel, handlers, items
from rf4server.templates import Templates


SPIN = b"S" * 16
FLOAT = b"F" * 16


class CastParameterTests(unittest.TestCase):
    def setUp(self):
        self.session = handlers.PlayerSession("", 990081, "cast-test", 1)
        self.h = handlers.Handlers.__new__(handlers.Handlers)
        self.h.tpl = Templates()
        self.h.stats = {}
        self.h._maintain_tours = Mock()
        self.h._held_rod_guid = Mock(return_value=FLOAT)
        self.h._inventory_rod = Mock(return_value=SPIN)
        self.h._rig_oil_id = Mock(return_value=None)
        self.h._rig_hook = Mock(side_effect=lambda sess, rod: (
            {SPIN: b"H" * 16, FLOAT: b"K" * 16}[rod], None))
        self.h._skill_bonus = Mock(side_effect=lambda uid, rod: {
            "cast_mult": {SPIN: 1.6, FLOAT: 1.0}[rod]})

    def reply(self, rod=None):
        args = b"\x01\x00\x0c" + rod if rod is not None else b"\x00\x00"
        payload = self.h.handle("14/1", args, self.session)
        self.assertEqual(payload[:5], b"\x01\x9e\x00\x00\x00")
        fields, end = dtomodel.decode_body(items.layouts(), 158, payload, 5)
        self.assertEqual(end, len(payload))
        return fields

    def test_query_spin_rod_uses_its_skills_while_holding_float(self):
        with patch.object(self.h, "_cast_target_m",
                          wraps=self.h._cast_target_m) as target:
            fields = self.reply(SPIN)
        target.assert_called_once_with(self.session, SPIN)
        self.h._skill_bonus.assert_called_once_with(self.session.userid, SPIN)
        self.h._held_rod_guid.assert_not_called()
        self.h._inventory_rod.assert_not_called()
        self.assertEqual(fields[dtomodel.FIELD_GUID], SPIN)
        self.assertAlmostEqual(fields["gaaciajpnjg"], 80.0)
        self.assertEqual(self.h._cast_target_m(self.session, SPIN), 80.0)

    def test_query_float_rod_does_not_borrow_held_spin_bonus(self):
        self.h._held_rod_guid.return_value = SPIN
        fields = self.reply(FLOAT)
        self.h._skill_bonus.assert_called_once_with(self.session.userid, FLOAT)
        self.h._held_rod_guid.assert_not_called()
        self.assertEqual(fields[dtomodel.FIELD_GUID], FLOAT)
        self.assertAlmostEqual(fields["gaaciajpnjg"], 50.0)
        self.assertEqual(self.h._cast_target_m(self.session, FLOAT), 50.0)

    def test_missing_request_uses_held_rod_consistently(self):
        fields = self.reply()
        self.assertEqual(fields[dtomodel.FIELD_GUID], FLOAT)
        self.h._held_rod_guid.assert_called_once_with(self.session)
        self.h._skill_bonus.assert_called_once_with(self.session.userid, FLOAT)

    def test_missing_request_and_held_rod_use_inventory_rod(self):
        self.h._held_rod_guid.return_value = None
        fields = self.reply()
        self.assertEqual(fields[dtomodel.FIELD_GUID], SPIN)
        self.h._inventory_rod.assert_called_once_with(self.session)
        self.h._skill_bonus.assert_called_once_with(self.session.userid, SPIN)

    def test_unknown_rod_cannot_sum_unrelated_or_uncapped_float_points(self):
        self.h._skill_bonus.return_value = None
        self.h._skill_bonus.side_effect = None
        with patch.object(handlers.skill_state, "get_points",
                          return_value={501: 15, 503: 15, 507: 15, 514: 15}) as points:
            self.assertEqual(self.h._cast_target_m(self.session, SPIN), 50.0)
        points.assert_not_called()

    def test_no_rod_uses_base_without_reading_any_skill_points(self):
        self.h._held_rod_guid.return_value = None
        self.h._inventory_rod.return_value = None
        with patch.object(handlers.skill_state, "get_points") as points:
            self.assertEqual(self.h._cast_target_m(self.session), 50.0)
        points.assert_not_called()
        self.h._skill_bonus.assert_not_called()

    def test_cast_binds_both_guids_and_keeps_template_dispersion(self):
        template, _ = dtomodel.decode_body(items.layouts(), 158,
                                          self.h.tpl.get("14/1"), 5)
        for rod, hook in ((FLOAT, b"K" * 16), (SPIN, b"H" * 16)):
            with self.subTest(rod=rod):
                fields = self.reply(rod)
                self.assertEqual(fields[dtomodel.FIELD_GUID], rod)
                self.assertEqual(fields["hhfadijinob"], hook)
                self.assertEqual(fields["pemikkekblo"], template["pemikkekblo"])

    def test_no_hook_or_rod_clears_template_references(self):
        self.h._rig_hook.side_effect = None
        self.h._rig_hook.return_value = (None, None)
        self.assertEqual(self.reply(SPIN)["hhfadijinob"], bytes(16))
        self.h._held_rod_guid.return_value = None
        self.h._inventory_rod.return_value = None
        fields = self.reply()
        self.assertEqual(fields[dtomodel.FIELD_GUID], bytes(16))
        self.assertEqual(fields["hhfadijinob"], bytes(16))


if __name__ == "__main__":
    unittest.main()
