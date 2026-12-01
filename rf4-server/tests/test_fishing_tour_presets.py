"""Local rental presets assemble real item DTOs without touching player saves."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, fishing_tours, items
from rf4state import accounts, dbutil, equipment, inventory, rigs, wear
from rf4state import fishing_tours as state


class RentalPresetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-tour-presets-")
        self.stack = ExitStack()
        db = str(Path(self.tmp.name) / "accounts.db")
        for module in (accounts, inventory, equipment, rigs, wear):
            self.stack.enter_context(patch.object(module, "DB", db))
        self.userid = accounts.create("tour-preset-fixture")
        self.rules = fishing_tours.load_rules()

    def tearDown(self):
        dbutil.close_cached()
        self.stack.close()
        self.tmp.cleanup()

    def start(self, place):
        rec = self.rules["tours"][place]
        self.assertTrue(state.purchase(self.userid, place, 0, "money", 7200, 1000,
                                      asset_specs=rec["rental_items"])["allowed"])
        result = state.enter(self.userid, place, 1001)
        self.assertTrue(result["allowed"])
        return {row["slot"]: row for row in result["added"]}

    def equip(self, place):
        return fishing_tours.equip_rentals(self.userid, place, rules=self.rules, now=1002)

    def test_both_presets_build_complete_item_and_rod_dtos(self):
        self.assertFalse(self.rules["rental_preset_source"]["official_loadout"])
        for place, rec in self.rules["tours"].items():
            with self.subTest(place=place):
                assets = self.start(place)
                rods = self.equip(place)
                self.assertEqual(rods, [assets["rod"]["guid"]])
                rig = rigs.load(self.userid, rods[0])
                self.assertEqual(rig["type"], rec["rigs"][0]["rig_type"])
                expected = {assets["line"]["guid"], assets["reel"]["guid"]}
                expected.update(assets[c["slot"]]["guid"] for c in rec["rigs"][0]["comps"])
                self.assertEqual(items.rig_guids(rig), expected)
                for asset in assets.values():
                    if asset["guid"] in expected:
                        # 鱼线的数量字段是长度（米）：整轴按出厂长度配发，
                        # 不能用“1 件”的规则（否则客户端显示长度 1 米）。
                        meters = (items.line_spec(asset["item_id"]) or {}).get("m")
                        self.assertEqual(asset["count"], int(meters) if meters else 1)
                with ExitStack() as patches:
                    for name in ("instance_strength", "instance_maker", "instance_leader_mats",
                                 "instance_favorite"):
                        patches.enter_context(patch.object(items, name, return_value=None))
                    for slot, asset in assets.items():
                        element = items.build_element(asset["item_id"], asset["guid"],
                                                      count=asset["count"], keep_nested=True,
                                                      rig=rig if slot == "rod" else None)
                        self.assertIsNotNone(element, asset["item_id"])
                        _kind, obj, end = dtomodel.decode_value(items.layouts(), element)
                        self.assertEqual(end, len(element))
                        self.assertEqual(obj["fields"][dtomodel.FIELD_DEF],
                                         items.item_definition(asset["item_id"])[0])
                        if slot == "rod":
                            self.assertEqual(items.rig_guids(items.read_rig(element)), expected)
                        if slot == "lure":
                            self.assertTrue(items._lure_has_hook(element, 1))
                self.assertEqual(self.equip(place), [])

    def test_oversized_mounted_stack_is_not_installed(self):
        place = "level_018_moskitnoe"
        assets = self.start(place)
        with state.conn() as c:
            c.execute("UPDATE inventory SET count=100 WHERE userid=? AND guid=?",
                      (self.userid, assets["bait"]["guid"]))
        self.assertEqual(self.equip(place), [])
        self.assertIsNone(rigs.load(self.userid, assets["rod"]["guid"]))

    def test_player_dismantled_rig_stays_dismantled(self):
        place = "level_018_moskitnoe"
        assets = self.start(place)
        self.equip(place)
        rigs.save(self.userid, assets["rod"]["guid"],
                  {"type": 24, "name": "rig_BottomHair", "comps": []})
        before = rigs.load(self.userid, assets["rod"]["guid"])
        self.assertEqual(self.equip(place), [])
        self.assertEqual(rigs.load(self.userid, assets["rod"]["guid"]), before)

    def test_missing_component_does_not_create_partial_rig(self):
        place = "level_018_moskitnoe"
        assets = self.start(place)
        with state.conn() as c:
            c.execute("DELETE FROM inventory WHERE userid=? AND guid=?",
                      (self.userid, assets["hook"]["guid"]))
        self.assertEqual(self.equip(place), [])
        self.assertIsNone(rigs.load(self.userid, assets["rod"]["guid"]))

    def test_component_moved_to_another_rod_is_not_taken_back(self):
        place = "level_012_north_sea"
        assets = self.start(place)
        rigs.save(self.userid, b"X" * 16,
                  {"type": 50, "name": "rig_MarinePilker", "comps": [],
                   "line": assets["line"]["guid"]})
        self.assertEqual(self.equip(place), [])
        self.assertIsNone(rigs.load(self.userid, assets["rod"]["guid"]))
        self.assertEqual(rigs.load(self.userid, b"X" * 16)["line"], assets["line"]["guid"])

    def test_expired_entitlement_does_not_equip(self):
        place = "level_012_north_sea"
        self.start(place)
        state.tick(self.userid, 19002)
        self.assertEqual(fishing_tours.equip_rentals(self.userid, place,
                                                   rules=self.rules, now=19002), [])

    def test_concurrent_first_equip_creates_one_rig(self):
        place = "level_018_moskitnoe"
        self.start(place)

        def worker(_index):
            try:
                return self.equip(place)
            finally:
                dbutil.close_cached()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(4)))
        self.assertEqual(sum(len(result) for result in results), 1)
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM rod_rigs").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
