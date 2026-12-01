"""Real manual detach RPCs preserve bait unless its own main hook is removed."""
import copy
import struct
import unittest

from rf4proto import phoenix as px
from rf4server import items
from rf4state import dbutil, inventory, rigs
import test_lure_hook_wear as hook_tests


def rpc_args(*values):
    return (px.REQUEST_PREFIX + bytes((len(values), 0)) + b"".join(
        b"\x0c" + value if isinstance(value, bytes)
        else b"\x10" + struct.pack("<I", value) for value in values) + b"\x00")


class ManualDetachTests(unittest.TestCase):
    # Share only the disposable database fixture, not the hook test methods.
    tearDown = hook_tests.LureHookWearTests.tearDown
    reply_elements = hook_tests.LureHookWearTests.reply_elements

    def setUp(self):
        hook_tests.LureHookWearTests.setUp(self)
        self.h._prepare_baits(self.sess)
        self.rod = self.buy("feeder_10048_FD390")
        self.reel = self.buy("spin_5274")
        self.line = self.buy("braid_40907")
        self.hook = self.buy(self.hook_item)
        self.aux_hook = self.buy(self.hook_item)
        self.float = self.buy("bob_25164")
        self.leader = self.buy(next(sid for sid, info in items._load_defs().items() if info[1] == 13))
        self.bait1 = self.buy("bloodworm")
        self.bait2 = self.buy("bread")
        self.original = {"type": 13, "name": items.rig_name(13),
                         "reel": self.reel, "line": self.line,
                         "comps": [[13, self.leader, 150], [28, self.float, 125],
                                   [12, self.hook, 250], [17, self.lure, 300],
                                   [27, self.bait1, 350], [27, self.bait2, 351]]}
        rigs.save(self.uid, self.rod, copy.deepcopy(self.original))

    def buy(self, sid):
        return inventory.add_purchase(self.uid, sid)[0]

    def detach(self, category, guid, slot):
        return self.h.handle("17/3", rpc_args(0, self.rod, category, guid, slot), self.sess)

    def bait_totals(self):
        rows = inventory.list_items(self.uid)
        return {sid: sum(r["count"] for r in rows if r["item_id"] == sid)
                for sid in ("bread", "bloodworm")}

    def test_other_equipment_detaches_without_consuming_or_unmounting_bait(self):
        before = self.bait_totals()
        for category, guid, slot in ((6, self.reel, 0), (11, self.line, 0),
                                     (13, self.leader, 150), (28, self.float, 125),
                                     (17, self.lure, 300)):
            with self.subTest(category=category):
                rigs.save(self.uid, self.rod, copy.deepcopy(self.original))
                decoded = self.reply_elements(self.detach(category, guid, slot))
                state = rigs.load(self.uid, self.rod)
                self.assertIn([12, self.hook, 250], state["comps"])
                self.assertIn([27, self.bait1, 350], state["comps"])
                self.assertIn([27, self.bait2, 351], state["comps"])
                self.assertEqual(self.bait_totals(), before)
                self.assertIsNone(decoded[guid].get("odflendafcg"))
                self.assertIn(self.rod, decoded)
                self.assertEqual(state["line"], None if category == 11 else self.line)
                self.assertEqual(state["reel"], None if category == 6 else self.reel)
        dbutil.close_cached()
        persisted = rigs.load(self.uid, self.rod)
        self.assertIn([27, self.bait1, 350], persisted["comps"])
        self.assertIn([27, self.bait2, 351], persisted["comps"])

    def test_dedicated_reel_detach_keeps_line_hook_and_bait(self):
        self.h.handle("17/4", rpc_args(0, self.rod), self.sess)
        state = rigs.load(self.uid, self.rod)
        self.assertIsNone(state["reel"])
        self.assertEqual(state["line"], self.line)
        self.assertEqual(state["comps"], self.original["comps"])

    def test_actual_main_hook_removes_only_its_two_baits_and_preserves_totals(self):
        before = self.bait_totals()
        self.detach(12, self.hook, 250)
        state = rigs.load(self.uid, self.rod)
        self.assertEqual(state["comps"], [c for c in self.original["comps"] if c[0] not in (12, 27)])
        self.assertEqual(self.bait_totals(), before)
        self.assertEqual(state["line"], self.line)
        self.assertEqual(state["reel"], self.reel)
        # A delayed duplicate request must not detach newly installed bait.
        replacement = self.buy(self.hook_item)
        bait = self.buy("bloodworm")
        state["comps"].extend([[12, replacement, 250], [27, bait, 350]])
        rigs.save(self.uid, self.rod, state)
        self.detach(12, self.hook, 250)
        current = rigs.load(self.uid, self.rod)
        self.assertIn([12, replacement, 250], current["comps"])
        self.assertIn([27, bait, 350], current["comps"])

    def test_unmatched_or_mislabeled_request_cannot_remove_another_items_bait(self):
        self.detach(12, b"?" * 16, 250)
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"], self.original["comps"])
        # Actual GUID/slot says float even though the request falsely says hook.
        self.detach(12, self.float, 125)
        state = rigs.load(self.uid, self.rod)
        self.assertNotIn([28, self.float, 125], state["comps"])
        self.assertIn([12, self.hook, 250], state["comps"])
        self.assertIn([27, self.bait1, 350], state["comps"])
        self.assertIn([27, self.bait2, 351], state["comps"])

    def test_marine_auxiliary_hook_does_not_remove_main_hooks_bait(self):
        # Native rod_rigs.json MarinePilker uses 1001/1005/1009 for
        # auxiliary hooks alongside main hook 250 and its bait350.
        aux_lure = self.buy("plug_m_1630")
        extra = [[12, self.aux_hook, 1001], [17, aux_lure, 1002]]
        state = copy.deepcopy(self.original)
        state["type"] = 50
        state["name"] = "rig_MarinePilker"
        state["comps"].extend(extra)
        rigs.save(self.uid, self.rod, state)
        self.detach(12, self.aux_hook, 1001)
        current = rigs.load(self.uid, self.rod)
        self.assertIn([12, self.hook, 250], current["comps"])
        self.assertIn([27, self.bait1, 350], current["comps"])
        self.assertIn([27, self.bait2, 351], current["comps"])
        self.assertIn([17, aux_lure, 1002], current["comps"])
        rigs.save(self.uid, self.rod, state)
        self.detach(12, self.hook, 250)
        current = rigs.load(self.uid, self.rod)
        self.assertTrue(all(c[0] != 27 for c in current["comps"]))
        self.assertIn([12, self.aux_hook, 1001], current["comps"])
        self.assertIn([17, aux_lure, 1002], current["comps"])


if __name__ == "__main__":
    unittest.main()
