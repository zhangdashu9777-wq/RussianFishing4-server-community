import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from rf4server.chatcache import ChatCache, next_hour


def stamp(hour, minute=0, second=0):
    return datetime(2026, 11, 5, hour, minute, second).timestamp()


class ChatCacheTests(unittest.TestCase):
    def test_hourly_cutoff_keeps_exact_boundary_and_preserves_scope(self):
        cache = ChatCache()
        for when, payload, uid, place in (
                (stamp(11, 59, 59), b"expired", None, "lake"),
                (stamp(12), b"boundary", None, "lake"),
                (stamp(13), b"other-map", None, "river"),
                (stamp(13), b"personal", 2, None),
                (stamp(13), b"global", None, None)):
            with patch("rf4server.chatcache.time.time", return_value=when):
                cache.append(payload, userid=uid, place=place)
        self.assertEqual(cache.prune(stamp(14)), 1)
        self.assertEqual([e.payload for e in cache.snapshot(userid=1, place="lake")],
                         [b"boundary", b"global"])
        self.assertEqual([e.payload for e in cache.snapshot(userid=2, place="river")],
                         [b"other-map", b"personal", b"global"])
        self.assertEqual(cache.prune(stamp(15)), 1)
        cache.close()
        cache.append(b"late-shutdown-message", place="river")
        self.assertEqual(cache.snapshot(userid=2, place="river"), ())

    def test_next_hour_is_local_clock_boundary_including_midnight(self):
        self.assertEqual(next_hour(stamp(13, 59, 59)), stamp(14))
        self.assertEqual(next_hour(stamp(14)), stamp(15))
        self.assertEqual(next_hour(stamp(23, 59)),
                         datetime(2026, 11, 6).timestamp())

    def test_idle_worker_prunes_at_hour_without_waiting_for_a_message(self):
        cache = ChatCache()
        with patch("rf4server.chatcache.time.time", return_value=stamp(11)):
            cache.append(b"old", place="lake")
        cache._stop = Mock()
        cache._stop.is_set.return_value = False
        cache._stop.wait.side_effect = [False, True]
        with patch("rf4server.chatcache.time.time", side_effect=[
                stamp(13, 59, 59), stamp(13, 59, 59), stamp(14)]):
            cache._run()
        self.assertEqual(cache._stop.wait.call_args_list[0].args, (1.0,))
        self.assertEqual(cache.snapshot(userid=1, place="lake"), ())

    def test_missed_hours_clean_against_current_time(self):
        cache = ChatCache()
        with patch("rf4server.chatcache.time.time", return_value=stamp(14)):
            cache.append(b"stale", place="lake")
        cache._stop = Mock()
        cache._stop.is_set.return_value = False
        cache._stop.wait.return_value = True
        with patch("rf4server.chatcache.time.time", side_effect=[stamp(14), stamp(18)]):
            cache._run()
        self.assertEqual(cache.snapshot(userid=1, place="lake"), ())

    def test_start_is_idempotent_and_close_stops_worker(self):
        cache = ChatCache()
        cache.start()
        worker = cache._worker
        cache.start()
        self.assertIs(cache._worker, worker)
        cache.close()
        self.assertFalse(worker.is_alive())
