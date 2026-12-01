"""Real starter, purchase, mounting and replenishment identities on disposable saves."""
import importlib
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from rf4server.fixtureids import fixture_id
from rf4server import baitinventory, dtomodel, items, travel
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs


RealThread = threading.Thread


def rig_args(*values):
    return (bytes((len(values), 0)) + b"".join(
        b"\x0c" + value if isinstance(value, bytes) else b"\x10" + struct.pack("<I", value)
        for value in values) + b"\x00")


class ImmediateThread:
    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


class BaitInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-bait-inventory-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("bait-test")
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.sess = PlayerSession("bait-test", self.uid, "bait-test", 2)
        self.h = Handlers(Templates())
        self.h._conn = Mock(session=self.sess)
        self.pushes = []
        self.h._conn.push.side_effect = lambda main, sub, body: self.pushes.append((main, sub, body))
        for change in (patch("rf4server.handlers.threading.Thread", ImmediateThread),
                       patch("rf4server.handlers.time.sleep", return_value=None)):
            change.start()
            self.patches.append(change)

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        import gc
        gc.collect()  # Release cyclic mock/SQLite references before Windows deletes the fixture.
        self.temp.cleanup()

    def rows(self, sid):
        return [r for r in inventory.list_items(self.uid) if r["item_id"] == sid]

    def total(self, sid):
        return sum(int(r["count"]) for r in self.rows(sid))

    def free(self, sid):
        mounted = rigs.attached_guids(self.uid)
        return [r for r in self.rows(sid) if bytes(r["guid"]) not in mounted]

    def prepare(self):
        return baitinventory.prepare(self.h, self.sess)

    def rod(self):
        guid, _ = inventory.add_purchase(self.uid, "feeder_10048_FD390")
        rigs.save(self.uid, guid, {"type": 13, "name": items.rig_name(13), "comps": [],
                                  "line": None, "reel": None})
        return guid

    def mount_starter_piece(self):
        for guid, element in self.h._backpack_template_map().items():
            tid = int.from_bytes(element[1:5], "little")
            fields, _ = dtomodel.decode_body(items.layouts(), tid, element, 5)
            if fields.get(dtomodel.FIELD_DEF) == 16041 and fields.get(dtomodel.FIELD_COUNT) == 1:
                rod = self.rod()
                rigs.save(self.uid, rod, {"type": 13, "comps": [[27, guid, 350]]})
                return guid
        self.fail("starter single bait missing")

    def test_starter_compaction_is_idempotent_and_preserves_mounted_identity(self):
        self.mount_starter_piece()
        result = self.prepare()
        self.assertEqual(self.total("bloodworm"), 149)
        self.assertEqual(len(self.free("bloodworm")), 1)
        mounted = [r for r in self.rows("bloodworm") if bytes(r["guid"]) in rigs.attached_guids(self.uid)]
        self.assertEqual([r["count"] for r in mounted], [1])
        self.assertTrue(result["removed"])
        self.assertEqual(self.prepare(), {"removed": [], "updated": []})
        self.assertFalse(self.rows("worm_01"))

    def test_purchase_preserves_mounted_bait_and_increases_only_stock(self):
        self.mount_starter_piece()
        self.prepare()
        mounted = {bytes(r["guid"]): r["count"] for r in self.rows("bloodworm")
                   if bytes(r["guid"]) in rigs.attached_guids(self.uid)}
        stock = bytes(self.free("bloodworm")[0]["guid"])
        guid, count = inventory.add_purchase(self.uid, "bloodworm", stackable=True, qty=50)
        self.assertEqual((guid, count), (stock, 198))
        for guid, count in mounted.items():
            self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], count)
        self.assertEqual(self.total("bloodworm"), 199)

    def test_discard_and_saved_consumption_are_not_granted_again(self):
        source = fixture_id("BLOODWORM", 7)
        inventory.set_template_count(self.uid, source, 12)
        self.prepare()
        self.assertEqual(self.total("bloodworm"), 131)
        for row in self.rows("bloodworm"):
            inventory.consume(self.uid, bytes(row["guid"]), row["count"])
        self.h = Handlers(Templates())
        self.prepare()
        self.assertEqual(self.total("bloodworm"), 0)
        self.assertTrue(inventory.template_bait_materialized(self.uid, source))

    def test_legacy_full_mounted_stack_keeps_guid_and_separates_surplus(self):
        self.prepare()
        rod = self.rod()
        bait, _ = inventory.add_purchase(self.uid, "worm_01", qty=40)
        rigs.save(self.uid, rod, {"type": 13, "comps": [[27, bait, 350]]})
        self.prepare()
        self.assertEqual(inventory.find_by_guid(self.uid, bait)["count"], 1)
        self.assertEqual(rigs.load(self.uid, rod)["comps"][0][1], bait)
        self.assertEqual([r["count"] for r in self.free("worm_01")], [39])

    def test_metadata_and_livebait_instances_do_not_merge(self):
        self.prepare()
        one, _ = inventory.add_purchase(self.uid, "worm_01", qty=2, parts={"scent": "a"})
        two, _ = inventory.add_purchase(self.uid, "worm_01", qty=3, parts={"scent": "b"})
        live_ids = [sid for sid in items.def_index_map().values()
                    if sid.endswith("_lf") and items.item_definition(sid)[1] == 27]
        self.assertTrue(live_ids)
        live = [inventory.add_purchase(self.uid, live_ids[0])[0] for _ in range(2)]
        self.prepare()
        self.assertEqual(inventory.find_by_guid(self.uid, one)["count"], 2)
        self.assertEqual(inventory.find_by_guid(self.uid, two)["count"], 3)
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) for guid in live))

    def test_merge_never_consumes_another_rods_mounted_piece(self):
        a, _ = inventory.add_purchase(self.uid, "worm_01")
        b, _ = inventory.add_purchase(self.uid, "worm_01")
        rod = self.rod()
        rigs.save(self.uid, rod, {"type": 13, "comps": [[27, a, 350]]})
        self.assertIsNone(inventory.merge_one(self.uid, a))
        self.assertIsNone(inventory.merge_one(self.uid, b))
        self.assertEqual(inventory.find_by_guid(self.uid, a)["count"], 1)

    def test_merged_alias_tracks_stock_without_reviving_consumed_bait(self):
        result = self.prepare()
        source = result["removed"][0]
        target = inventory.resolve_merged_guid(self.uid, source)
        self.assertIn(target, {bytes(r["guid"]) for r in self.free("bloodworm")})
        inventory.consume(self.uid, target, 100000)
        self.assertIsNone(inventory.resolve_merged_guid(self.uid, source))

    def test_real_swap_and_unmount_return_old_bait_to_stock_and_remove_card(self):
        self.prepare()
        rod = self.rod()
        stock = bytes(self.free("bloodworm")[0]["guid"])
        self.h.handle("17/2", rig_args(0, rod, 0, stock, 350), self.sess)
        old = rigs.load(self.uid, rod)["comps"][0][1]
        self.assertNotEqual(old, stock)
        self.assertEqual(inventory.find_by_guid(self.uid, old)["count"], 1)
        worms, _ = self.h._grant_items(self.sess, "worm_01", 10)
        self.pushes.clear()
        result = self.h.handle("17/2", rig_args(0, rod, 0, worms, 350), self.sess)
        self.assertIsNone(inventory.find_by_guid(self.uid, old))
        self.assertEqual(len(self.free("bloodworm")), 1)
        self.assertEqual(self.total("bloodworm"), 149)
        self.assertTrue(any((main, sub) == (4, 21) and old in body for main, sub, body in self.pushes))
        current = rigs.load(self.uid, rod)["comps"][0][1]
        self.assertEqual(self.h._system_id_of(self.sess, current), "worm_01")
        self.h.handle("17/3", rig_args(0, rod, 27, current, 350), self.sess)
        self.assertIsNone(inventory.find_by_guid(self.uid, current))
        self.assertEqual([r["count"] for r in self.free("worm_01")], [10])
        end = travel._skip_value(items.layouts(), result, 0)
        self.assertEqual(end, len(result))
        self.assertEqual(result[:5], b"\x01\x20\x03\x00\x00")

    def test_automatic_rebait_never_steals_another_rods_last_bait(self):
        self.prepare()
        a, _ = inventory.add_purchase(self.uid, "worm_01")
        b, _ = inventory.add_purchase(self.uid, "worm_01")
        rod_a, rod_b = self.rod(), self.rod()
        rigs.save(self.uid, rod_a, {"type": 13, "comps": [[27, a, 350]]})
        rigs.save(self.uid, rod_b, {"type": 13, "comps": [[27, b, 350]]})
        self.h._consume_bait(self.sess, rod_a)
        self.assertIsNone(inventory.find_by_guid(self.uid, a))
        self.assertEqual(inventory.find_by_guid(self.uid, b)["count"], 1)
        self.assertEqual(rigs.load(self.uid, rod_b)["comps"][0][1], b)

    def test_concurrent_other_handler_cannot_merge_a_split_before_rig_save(self):
        self.prepare()
        rod = self.rod()
        stock = bytes(self.free("bloodworm")[0]["guid"])
        other = Handlers(Templates())
        split_ready = threading.Barrier(2)
        normalizer_ready = threading.Barrier(2)
        allow_save = threading.Event()
        finished = threading.Event()
        errors, children, lock_was_free = [], [], []
        original_split = inventory.split_one

        def pause_after_split(uid, guid):
            child = original_split(uid, guid)
            children.append(child)
            split_ready.wait(timeout=5)
            if not allow_save.wait(timeout=5):
                raise TimeoutError("test did not release rig save")
            return child

        def run_mount():
            try:
                self.h.handle("17/2", rig_args(0, rod, 0, stock, 350), self.sess)
            except BaseException as exc:
                errors.append(exc)
            finally:
                dbutil.close_cached()

        def run_normalize():
            try:
                lock = baitinventory.operation(self.uid)
                acquired = lock.acquire(blocking=False)
                lock_was_free.append(acquired)
                if acquired:
                    lock.release()
                normalizer_ready.wait(timeout=5)
                other._prepare_baits(self.sess, notify=False)
                finished.set()
            except BaseException as exc:
                errors.append(exc)
            finally:
                dbutil.close_cached()

        with patch.object(inventory, "split_one", side_effect=pause_after_split):
            mounting = RealThread(target=run_mount)
            normalizing = RealThread(target=run_normalize)
            mounting.start()
            try:
                split_ready.wait(timeout=5)
                normalizing.start()
                normalizer_ready.wait(timeout=5)
                self.assertEqual(lock_was_free, [False])
                self.assertFalse(finished.is_set())
            finally:
                allow_save.set()
                mounting.join(timeout=10)
                if normalizing.ident is not None:
                    normalizing.join(timeout=10)
        self.assertFalse(mounting.is_alive())
        self.assertFalse(normalizing.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(finished.is_set())
        mounted = rigs.load(self.uid, rod)["comps"][0][1]
        self.assertEqual(mounted, children[0])
        self.assertEqual(inventory.find_by_guid(self.uid, mounted)["count"], 1)
        self.assertEqual(self.total("bloodworm"), 149)

    def test_late_unmount_of_merged_or_exhausted_old_bait_keeps_current_bait(self):
        self.prepare()
        rod = self.rod()
        stock = bytes(self.free("bloodworm")[0]["guid"])
        self.h.handle("17/2", rig_args(0, rod, 0, stock, 350), self.sess)
        old = rigs.load(self.uid, rod)["comps"][0][1]
        worms, _ = self.h._grant_items(self.sess, "worm_01", 10)
        self.h.handle("17/2", rig_args(0, rod, 0, worms, 350), self.sess)
        current = rigs.load(self.uid, rod)["comps"][0][1]
        self.assertEqual(inventory.resolve_merged_guid(self.uid, old), stock)
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted):
                if exhausted:
                    inventory.consume(self.uid, stock, 100000)
                    self.assertIsNone(inventory.resolve_merged_guid(self.uid, old))
                self.h.handle("17/3", rig_args(0, rod, 27, old, 350), self.sess)
                self.assertEqual(rigs.load(self.uid, rod)["comps"][0][1], current)
                self.assertEqual(inventory.find_by_guid(self.uid, current)["count"], 1)
                self.assertEqual(self.total("worm_01"), 10)

    def test_page_capacity_and_details_share_unique_live_bait_guids(self):
        page = self.h._backpack_page(self.sess)
        guids = [page[p:p+16] for p in range(3, len(page), 16)]
        self.assertEqual(len(guids), len(set(guids)))
        self.assertEqual(struct.unpack_from("<I", self.h._backpack_info(self.sess), 5)[0], len(guids))
        details = self.h._backpack_details(self.sess, b"")
        _, value, end = dtomodel.decode_value(items.layouts(), details)
        self.assertEqual(end, len(details))
        self.assertEqual([entry["fields"][dtomodel.FIELD_GUID] for entry in value["items"]], guids)
        stock = bytes(self.free("bloodworm")[0]["guid"])
        inventory.consume(self.uid, stock, 100000)
        self.assertIsNone(self.h._element_for_guid(self.sess, stock))
        self.assertNotIn(stock, [self.h._backpack_page(self.sess)[p:p+16]
                                for p in range(3, len(self.h._backpack_page(self.sess)), 16)])

    def test_materialized_mounted_starter_survives_collection_and_throw(self):
        bait = self.mount_starter_piece()
        rod = next(rod for rod, state in rigs.list_all(self.uid)
                   if any(c[1] == bait for c in state["comps"]))
        self.prepare()
        self.assertIn(bait, inventory.discarded_guids(self.uid))
        for payload in (self.h._rig_collection(self.sess), self.h._throw_response(self.sess, rod)):
            _, obj, end = dtomodel.decode_value(items.layouts(), payload)
            self.assertEqual(end, len(payload))
            entries = [entry for name in ("iingicaldbk", "pbhkmflbgfb")
                       for entry in (obj["fields"][name] or {}).get("items", [])]
            found = [entry["fields"] for entry in entries
                     if entry["fields"][dtomodel.FIELD_GUID] == bait]
            self.assertTrue(found)
            self.assertEqual(found[0][dtomodel.FIELD_DEF], 661)
            self.assertEqual(found[0][dtomodel.FIELD_COUNT], 1)
            self.assertEqual(found[0]["odflendafcg"], rod)

    def test_delayed_bait_pushes_recheck_removed_identity_in_both_paths(self):
        self.prepare()
        for many in (False, True):
            with self.subTest(batch=many):
                stock, _ = inventory.add_purchase(self.uid, "worm_01", qty=5)
                detached, _ = inventory.add_purchase(self.uid, "worm_01")
                queued = []

                class QueuedThread:
                    def __init__(self, target, **kwargs):
                        self.target = target
                    def start(self):
                        queued.append(self.target)

                self.pushes.clear()
                with patch("rf4server.handlers.threading.Thread", QueuedThread):
                    if many:
                        self.h._push_many([("worm_01", detached, 1)])
                    else:
                        self.h._schedule_item_push(detached, "worm_01")
                self.assertTrue(queued)
                changes = self.prepare()
                self.assertIn(detached, changes["removed"])
                for target in queued:
                    target()
                self.assertFalse(any(detached in payload for _a, _b, payload in self.pushes))

    def test_materializing_starter_inside_outer_transaction_rolls_back(self):
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with baitinventory.operation(self.uid), dbutil.write_transaction(inventory.conn()):
                self.prepare()
                raise RuntimeError("rollback")
        self.assertFalse(inventory.list_items(self.uid))
        self.prepare()
        self.assertEqual(self.total("bloodworm"), 149)

    def test_split_helper_cannot_duplicate_already_materialized_stock(self):
        self.prepare()
        stock = bytes(self.free("bloodworm")[0]["guid"])
        before = self.total("bloodworm")
        split = self.h._split_template_bait(self.sess, stock)
        self.assertIsNotNone(split)
        self.assertEqual(self.total("bloodworm"), before)
        self.assertEqual(inventory.find_by_guid(self.uid, split)["count"], 1)

    def test_first_bait_box_joins_starter_stock_without_duplicating_it(self):
        box, _ = inventory.add_purchase(self.uid, "box_bloodworm_10")
        self.h.handle("4/8", rig_args(0, box), self.sess)
        self.assertIsNone(inventory.find_by_guid(self.uid, box))
        self.assertEqual(self.total("bloodworm"), 149 + 10 * items.pack_qty("bloodworm"))
        self.assertEqual(len(self.free("bloodworm")), 1)

    def test_tour_bait_never_merges_into_owned_starter_stock(self):
        from rf4state import fishing_tours as tours
        self.prepare()
        place = "level_012_north_sea"
        tours.purchase(self.uid, place, 0, "money", 7200, 100,
                       asset_specs=[{"slot": "bait", "item_id": "bloodworm", "count": 30}])
        rental = tours.enter(self.uid, place, 1000)["added"][0]["guid"]
        self.prepare()
        self.assertEqual(inventory.find_by_guid(self.uid, rental)["count"], 30)
        self.assertEqual(self.total("bloodworm"), 179)
        # 到期由在线累计时间驱动；expire 本身不把离线墙钟算作在线。
        tours.tick(self.uid, 19000)
        tours.expire(self.uid, 19000)
        self.assertIsNone(inventory.find_by_guid(self.uid, rental))
        self.assertEqual(self.total("bloodworm"), 149)


if __name__ == "__main__":
    unittest.main()
