"""Bottom rod packets retain tackle and use the client's actual cast position.

Build and decode production DTOs without connecting a game or using player saves.
"""
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import Mock, patch

from rf4server import bitefish, dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates


DATA = Path(__file__).resolve().parents[1] / "data"
ROD = b"R" * 16
REEL = b"E" * 16
LINE = b"L" * 16
HOOK = b"H" * 16


class BottomThrowPacketTests(unittest.TestCase):
    def setUp(self):
        self.session = PlayerSession("", 990072, "bottom-packet-test", 1)
        self.h = Handlers.__new__(Handlers)
        self.h.tpl = Templates()
        self.h._rig_owners = Mock(return_value={})
        self.lay = items.layouts()

    def check_rod(self, system_id, rig_type, weight_id, include_leadcore=False):
        specs = [("hook_20862", HOOK, 250),
                 ("leader_40002", b"P" * 16, 150),
                 (weight_id, b"W" * 16, 200),
                 ("worm_01", b"B" * 16, 350)]
        if include_leadcore:
            specs.append(("lc_40200", b"C" * 16, 175))
        state = {"type": rig_type, "name": items.rig_name(rig_type),
                 "line": LINE, "reel": REEL,
                 "comps": [[items.item_definition(sid)[1], guid, slot]
                           for sid, guid, slot in specs]}
        elements = {}
        # Purchased leader construction may consult instance properties; these
        # test items have none, so keep all account database access mocked.
        with patch.object(items, "instance_strength", return_value=None), \
                patch.object(items, "instance_maker", return_value=None):
            for sid, guid, _slot in specs:
                elements[guid] = items.build_element(sid, guid, keep_nested=True)
            elements[REEL] = items.build_element("bclp_5004", REEL, keep_nested=True)
            elements[LINE] = items.build_element("braid_15001", LINE, keep_nested=True)
            elements[ROD] = items.build_element(system_id, ROD, rig=state,
                                               keep_nested=True)
            # An unrelated inventory item must not leak into the cast reply.
            unrelated = b"U" * 16
            elements[unrelated] = items.build_element("worm_01", unrelated)
        self.assertTrue(all(elements.values()))
        self.h._load_rig = Mock(return_value=state)
        self.h._element_for_guid = Mock(
            side_effect=lambda sess, guid, **kwargs: elements.get(guid))

        payload = self.h._throw_response(self.session, ROD)
        self.assertIsNotNone(payload)
        body, end = dtomodel.decode_body(self.lay, 800, payload, 5)
        self.assertEqual(end, len(payload))
        entries = body["pbhkmflbgfb"]["items"]
        by_guid = {entry["fields"][dtomodel.FIELD_GUID]: entry
                   for entry in entries}
        expected = items.rig_guids(state) | {ROD}
        self.assertEqual(set(by_guid), expected)
        self.assertEqual(len(entries), len(expected))
        self.assertEqual(entries[-1]["fields"][dtomodel.FIELD_GUID], ROD)
        self.assertFalse(body["iaimladeglm"])
        self.assertNotIn(unrelated, by_guid)
        self.assertEqual(by_guid[REEL]["type"], 149)
        for sid, guid, _slot in specs:
            self.assertEqual(by_guid[guid]["fields"][dtomodel.FIELD_DEF],
                             items.item_definition(sid)[0])
        rod_body = dtomodel.encode_body(self.lay, items.ROD_TYPE,
                                        by_guid[ROD]["fields"])
        rod_state = items.read_rig(b"\x01" + struct.pack("<I", items.ROD_TYPE)
                                  + rod_body)
        self.assertEqual(items.rig_guids(rod_state), expected - {ROD})
        self.assertEqual(rod_state["type"], rig_type)

    def test_feeder_retains_reel_leader_feeder_and_bait(self):
        self.check_rod("feeder_10048_FD390", 13, "feeder_30027")

    def test_picker_retains_reel_leader_sinker_and_bait(self):
        self.check_rod("picker_10052_P300-MH", 12, "arsinker_30076")

    def test_carp_retains_reel_leader_sinker_leadcore_and_bait(self):
        self.check_rod("carp_10046_360H", 24, "arsinker_30076", True)


class BiteCastDistanceTests(unittest.TestCase):
    def setUp(self):
        self.template = bytes.fromhex(json.loads(
            (DATA / "templates" / "push.json").read_text(encoding="utf-8"))
            ["14/14"]["payload"])
        self.cfg = json.loads((DATA / "bite_fish.json").read_text(encoding="utf-8"))
        self.cfg.update(raw_sample=False, behaviour_scale=0.0, behaviour={},
                        cast_mult=1.2, distance_m=14.0, bait_offset_m=0.4)

    def rewrite(self, distance):
        payload = bitefish.rewrite_bite(self.template, ROD, self.cfg,
                                       b"F" * 16, HOOK, distance=distance)
        body, _end = dtomodel.decode_body(items.layouts(), 27, payload, 29)
        return body

    def test_actual_cast_multiplier_does_not_change_fish_force(self):
        expected = self.rewrite(80.0)
        for cast_mult in (1.0, 1.2, 1.5):
            self.cfg["cast_mult"] = cast_mult
            for distance in (2.5, 80, 150):
                body = self.rewrite(distance)
                self.assertEqual(body["fanpgngohlp"], expected["fanpgngohlp"])
                self.assertEqual(body["hcehpnihaia"], expected["hcehpnihaia"])
                self.assertEqual(body["cakmkehfkfk"], HOOK)

    def test_missing_actual_cast_keeps_same_force(self):
        body = self.rewrite(None)
        self.assertEqual(body["fanpgngohlp"], self.rewrite(80)["fanpgngohlp"])


if __name__ == "__main__":
    unittest.main()
