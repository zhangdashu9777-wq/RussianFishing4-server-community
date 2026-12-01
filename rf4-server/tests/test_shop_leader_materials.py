"""Compare every shop leader with native BOMs and saved definition bytes."""
import importlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
import uuid
from unittest.mock import patch

from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import dbutil, inventory
from tools import build_leader_mats


DATA = Path(__file__).resolve().parents[1] / "data"


class ShopLeaderMaterialsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def load(name):
            return json.loads((DATA / name).read_text(encoding="utf-8"))
        cls.catalog = load("leader_mats.json")["items"]
        cls.defs = load("item_defs.json")
        cls.full = {r["s50"]: r for r in load("item_defs_full.json")["items"]}
        cls.boms = load("item_bom.json")["items"]

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="rf4-shop-leaders-")
        self.addCleanup(scratch.cleanup)
        for path in (DATA.parent / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.enterContext(patch.object(module, "DB", str(Path(scratch.name) / "accounts.db")))
        self.addCleanup(dbutil.close_cached)

    def source_strength(self, sid, offset):
        raw = b"".join(int(word, 16).to_bytes(8, "little") for word in self.full[sid]["ext"])
        return struct.unpack_from("<f", raw, offset - 0x60)[0]

    def assert_element(self, sid, element):
        self.assertIsNotNone(element, sid)
        fields, end = dtomodel.decode_body(items.layouts(), 137, element, 5)
        self.assertEqual(end, len(element))
        line = next(r for r in self.boms[sid] if r["off"] == 0x60)
        swivel = next((r for r in self.boms[sid] if r["off"] == 0x70), None)
        expected = [self.source_strength(line["sys"], 0x7c)]
        for slot, part, offset in ((items.LEADER_SLOT_BY_CLASS[15], line, 0x7c),
                                   (items.LEADER_SLOT_BY_CLASS[14], swivel, 0x6c)):
            if part is None:
                self.assertIsNone(fields.get(slot), sid)
                continue
            sub = fields[slot]["fields"]
            self.assertEqual(sub[dtomodel.FIELD_DEF], part["def"], sid)
            kg = self.source_strength(part["sys"], offset)
            self.assertAlmostEqual(sub[items.FIELD_STRENGTH], kg, places=3, msg=sid)
            expected.append(kg)
        self.assertIsNone(fields.get(items.LEADER_SLOT_BY_CLASS[11]), sid)
        self.assertAlmostEqual(fields[items.FIELD_STRENGTH], min(expected), places=3, msg=sid)
        return fields

    def test_complete_catalog_is_reproducible_without_game_or_localization(self):
        expected = {sid for sid, row in self.defs.items()
                    if row[1] == 13 and not sid.startswith("leader_crafted")}
        self.assertEqual(len(expected), 129)
        self.assertEqual(set(self.catalog), expected)
        self.assertEqual(build_leader_mats.build_catalog()["items"], self.catalog)

    def test_all_129_leaders_in_purchase_push_and_inventory_elements(self):
        for sid in self.catalog:
            with self.subTest(sid=sid):
                guid = uuid.uuid4().bytes
                self.assert_element(sid, items.apply_strength(items.build_element(sid, guid)))
                payload = items.build_push_payload(sid, guid)
                self.assertTrue(payload.startswith(items.PUSH_HEAD + b"\x01\x00"))
                self.assertEqual(payload[-1:], items.PUSH_TAIL)
                self.assert_element(sid, payload[len(items.PUSH_HEAD) + 2:-1])

    def test_45kg_purchase_and_existing_guid_after_relogin(self):
        sid = "hs_leader_40006"
        handler = Handlers(Templates())
        first = PlayerSession("leader-first", 9999911, "Test", 2)
        guid, _ = handler._grant_items(first, sid, 1, deferred_pushes=[])
        fields = self.assert_element(sid, handler._element_for_guid(first, guid))
        self.assertEqual(fields[items.FIELD_STRENGTH], 45)
        self.assertIsNone(inventory.strength_by_guid(guid))
        dbutil.close_cached()
        second = PlayerSession("leader-relogin", first.userid, "Test", 2)
        restored = self.assert_element(sid, Handlers(Templates())._element_for_guid(second, guid))
        self.assertEqual(restored[dtomodel.FIELD_GUID], guid)
        self.assertEqual(restored[items.FIELD_STRENGTH], 45)

    def test_all_129_existing_purchases_rebuild_from_original_materials(self):
        handler = Handlers(Templates())
        session = PlayerSession("leader-existing", 9999912, "Test", 2)
        for sid in self.catalog:
            with self.subTest(sid=sid):
                guid, _ = inventory.add_purchase(session.userid, sid, 0, stackable=False)
                self.assert_element(sid, handler._element_for_guid(session, guid))

    def test_weaker_original_swivels_and_no_swivels_for_shock_leaders(self):
        for sid, kg in (("s_leader_40001", 6), ("leader_40002", 8),
                        ("s_leader_40003", 15), ("s_leader_40004", 22),
                        ("hs_leader_40005", 30), ("hs_leader_40006", 45),
                        ("c_leader_40007", 7), ("c_leader_40008", 12)):
            with self.subTest(sid=sid):
                self.assertEqual(self.catalog[sid]["kg"], kg)
                self.assert_element(sid, items.build_element(sid, uuid.uuid4().bytes))
        for sid in self.catalog:
            if sid.startswith("sh_leader_"):
                self.assertIsNone(self.catalog[sid]["swivel"])

    def test_crafted_instance_materials_and_strength_keep_priority(self):
        sid = "leader_crafted_60"
        guid, _ = inventory.add_purchase(9999911, sid, 0, stackable=False)
        inventory.set_strength(9999911, guid, 2.4)
        inventory.set_leader_mats(9999911, guid, [
            {"item": "mono_15067", "count": 1},
            {"item": "swlock_40049", "count": 1},
        ])
        element = items.apply_strength(items.build_element(sid, guid))
        fields, _ = dtomodel.decode_body(items.layouts(), 137, element, 5)
        self.assertAlmostEqual(fields[items.FIELD_STRENGTH], 2.4, places=3)
        self.assertAlmostEqual(fields[items.LEADER_SLOT_BY_CLASS[11]]["fields"][items.FIELD_STRENGTH],
                               4.8, places=3)
        self.assertNotIn(sid, self.catalog)
