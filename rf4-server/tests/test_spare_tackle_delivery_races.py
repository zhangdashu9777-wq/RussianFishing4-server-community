"""Committed spare gear delivery must serialize with edits and tolerate thread failure."""
import struct
import threading
import unittest
from unittest.mock import Mock, patch

import test_spare_tackle_integration as fixtures
from rf4server import dtomodel, handlers, items
from rf4state import dbutil, inventory, rigs


class SpareTackleDeliveryRaceTests(unittest.TestCase):
    def setUp(self):
        # Compose the existing disposable fixture without inheriting its test
        # methods: discovery must not execute the integration suite twice.
        self.case = fixtures.SpareTackleIntegrationTests()
        self.case.setUpClass()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def test_drop_waits_for_snapshot_and_send_then_retry_reads_current_inventory(self):
        c = self.case
        awarded = c.claim("3/15", request_id="delivery-race")
        rod = next(guid for guid in awarded if rigs.load(c.uid, guid) is not None)
        lure = rigs.load(c.uid, rod)["comps"][0][1]
        worker_target = c.jobs.pop()
        c.jobs.clear()
        snapshot_ready, resume_send = threading.Event(), threading.Event()
        drop_started, drop_done = threading.Event(), threading.Event()
        errors, order = [], []
        original_elements = c.h._rig_elements
        other = c.new_handler()
        first = True

        def paused_snapshot(*args, **kwargs):
            nonlocal first
            result = original_elements(*args, **kwargs)
            if first:
                first = False
                snapshot_ready.set()
                if not resume_send.wait(5):
                    raise AssertionError("snapshot test did not release delivery")
            return result

        def after_first_send(seconds):
            if seconds == 1.8 and not drop_done.wait(5):
                raise AssertionError("drop did not complete before the second snapshot")

        def push(main, sub, body):
            order.append("push")
            c.pushes.append((main, sub, body))

        def worker():
            try:
                worker_target()
            except BaseException as error:
                errors.append(error)
            finally:
                dbutil.close_cached()

        def discard():
            try:
                drop_started.set()
                guid_array = b"\x06" + struct.pack("<H", 1) + lure
                response = c.call("4/7", fixtures.enc_int(0), guid_array, handler=other)
                self.assertTrue(response.startswith(b"\x01" + struct.pack("<I", 800)))
                self.assertTrue(response.endswith(guid_array))
                order.append("drop")
            except BaseException as error:
                errors.append(error)
            finally:
                drop_done.set()
                dbutil.close_cached()

        c.h._conn.push.side_effect = push
        with patch.object(c.h, "_rig_elements", side_effect=paused_snapshot), \
                patch.object(handlers.time, "sleep", side_effect=after_first_send):
            delivery = fixtures.REAL_THREAD(target=worker)
            dropping = fixtures.REAL_THREAD(target=discard)
            delivery.start()
            try:
                self.assertTrue(snapshot_ready.wait(5))
                dropping.start()
                self.assertTrue(drop_started.wait(5))
                self.assertFalse(drop_done.wait(0.1),
                                 "discard entered between inventory snapshot and send")
                self.assertIsNotNone(inventory.find_by_guid(c.uid, lure))
            finally:
                resume_send.set()
                delivery.join(10)
                if dropping.ident is not None:
                    dropping.join(10)
            self.assertFalse(delivery.is_alive())
            self.assertFalse(dropping.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(order, ["push", "drop", "push"])
        self.assertIsNone(inventory.find_by_guid(c.uid, lure))
        self.assertNotIn(lure, items.rig_guids(rigs.load(c.uid, rod)))
        self.assertEqual(len(c.pushes), 2)
        first_push, second_push = c.pushes
        c.pushes = [first_push]
        self.assertIn(lure, c.inventory_pushes())
        c.pushes = [second_push]
        self.assertNotIn(lure, c.inventory_pushes())
        current_rod = c.inventory_pushes()[rod]
        encoded_rod = b"\x01" + struct.pack("<I", current_rod["type"]) + dtomodel.encode_body(
            c.layouts, current_rod["type"], current_rod["fields"])
        self.assertNotIn(lure, items.rig_guids(items.read_rig(encoded_rod)))

    def test_delivery_thread_start_failure_keeps_success_and_reconnectable_ownership(self):
        c = self.case
        before = {row["guid"] for row in c.rows()}
        thread = Mock()
        thread.start.side_effect = RuntimeError("injected thread exhaustion")
        with patch.object(handlers.threading, "Thread", return_value=thread):
            self.assertEqual(c.call("3/15"), b"\x00")
        awarded = {row["guid"] for row in c.rows()} - before
        self.assertTrue(awarded)
        self.assertEqual(inventory.conn().execute(
            "SELECT count(*) FROM spare_tackle_claims WHERE userid=?", (c.uid,)).fetchone()[0], 1)
        dbutil.close_cached()
        c.h = c.new_handler()
        self.assertTrue(awarded <= set(c.page()))
        self.assertEqual(set(c.details(sorted(awarded))), awarded)


if __name__ == "__main__":
    unittest.main()
