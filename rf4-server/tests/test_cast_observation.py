"""Cast diagnostics use synthetic wire bytes; no DB, game, network or workers."""
import json
import sqlite3
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4server import cast_observation as observation, handlers


UID = 990096
ROD = b"R" * 16
OTHER_ROD = b"S" * 16


def report(distance=29.0, *, rod=ROD, x=800.0, z=-500.0, timestamp=123.0,
           native_a=9.0, native_b=2.0, text=b"test_water", boolean=1, tail=None):
    """Independent native DTO19 prefix, including the real 20-byte value tail.

    This intentionally does not use the generic/incomplete DTO325 schema.
    """
    string = b"\xff" if text is None else bytes([len(text)]) + text
    if tail is None:
        tail = struct.pack("<fffff", 1.0, 2.0, 3.0, 4.0, 5.0)
    return (b"\x03\x00\x0c" + rod + b"\x01\x13\x00\x00\x00"
            + struct.pack("<fff", distance, native_a, native_b) + string
            + struct.pack("<iBffBf", 7, boolean, x, z, 1, timestamp)
            + tail + b"\x0d" + struct.pack("<i", 123) + b"\x00")


class NoDatabaseTest(unittest.TestCase):
    def setUp(self):
        guard = patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected DB access"))
        guard.start()
        self.addCleanup(guard.stop)


class ParserTests(NoDatabaseTest):
    def test_native_prefix_has_distinct_distance_position_and_timestamp(self):
        result = observation.parse(report())
        self.assertEqual(result["parse_status"], "ok_known_prefix")
        self.assertEqual(result["horizontal_distance_m"], 29.0)
        self.assertEqual((result["landing_scene_x"], result["landing_scene_z"]), (800.0, -500.0))
        self.assertEqual(result["client_timestamp"], 123.0)
        self.assertEqual(result["native_cdhmoecfblh"], 9.0)
        self.assertEqual(result["native_hkgndoipdlc"], 2.0)
        self.assertIsNone(result["water_depth_m"])
        self.assertEqual(result["water_depth_reason"], "not_in_confirmed_cast_fields")
        self.assertFalse(result["tail_decoded"])

    def test_optional_wrapper_and_bytearray(self):
        self.assertEqual(observation.parse(px.REQUEST_PREFIX + report()), observation.parse(report()))
        self.assertEqual(observation.parse(bytearray(report())), observation.parse(report()))

    def test_string_lengths_do_not_shift_scene_coordinates(self):
        for text in (None, b"", b"X" * 254, "中文水面".encode()):
            with self.subTest(length=None if text is None else len(text)):
                parsed = observation.parse(report(text=text))
                self.assertEqual(parsed["parse_status"], "ok_known_prefix")
                self.assertEqual(parsed["landing_scene_z"], -500.0)

    def test_zero_is_observed_and_does_not_mean_unknown(self):
        result = observation.parse(report(0.0, x=0.0, z=0.0, timestamp=0.0))
        for field in ("horizontal_distance_m", "landing_scene_x", "landing_scene_z", "client_timestamp"):
            self.assertEqual(result[field], 0.0)
        self.assertIsNone(result["water_depth_m"])

    def test_non_finite_values_are_null_and_json_stays_strict(self):
        result = observation.parse(report(float("nan"), x=float("inf"), z=-float("inf")))
        self.assertEqual(result["parse_status"], "non_finite")
        self.assertEqual(result["invalid_number_fields"],
                         ["horizontal_distance_m", "landing_scene_x", "landing_scene_z"])
        self.assertIsNone(result["horizontal_distance_m"])
        self.assertIsNone(result["landing_scene_x"])
        self.assertNotIn("NaN", json.dumps(result, allow_nan=False))

    def test_unknown_tail_is_not_treated_as_invalid_prefix(self):
        self.assertEqual(observation.parse(report(tail=b"uninterpreted tail"))["parse_status"],
                         "ok_known_prefix")
        self.assertEqual(observation.parse(report(tail=b""))["landing_scene_x"], 800.0)

    def test_short_legacy_report_keeps_available_distance(self):
        args = report()[:32]
        result = observation.parse(args)
        self.assertEqual(handlers.cast_distance(args), 29.0)
        self.assertEqual(result["parse_status"], "truncated")
        self.assertEqual(result["horizontal_distance_m"], 29.0)
        self.assertIsNone(result["landing_scene_x"])

    def test_all_prefix_truncations_are_bounded(self):
        args = report(text=b"")
        # The last known timestamp ends at byte 55. No tail is required.
        for length in range(55):
            with self.subTest(length=length):
                self.assertEqual(observation.parse(args[:length])["parse_status"], "truncated")
        self.assertEqual(observation.parse(args[:55])["parse_status"], "ok_known_prefix")

    def test_invalid_prefix_dto_string_and_boolean_have_fixed_reasons(self):
        good = report()
        cases = [(b"\x02" + good[1:], "invalid_prefix"),
                 (good[:19] + b"\x01\x14\x00\x00\x00" + good[24:], "unexpected_dto"),
                 (report(text=b"\xff"), "invalid_string"),
                 (report(boolean=2), "invalid_boolean"),
                 (None, "invalid_type")]
        for args, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(observation.parse(args)["parse_status"], reason)

    def test_oversized_data_is_not_decoded(self):
        for args in (report() + b"X" * observation.MAX_REPORT_BYTES,
                     px.REQUEST_PREFIX + b"X" * (observation.MAX_REPORT_BYTES + 1)):
            self.assertEqual(observation.parse(args)["parse_status"], "oversized")


class RecordTests(NoDatabaseTest):
    def setUp(self):
        super().setUp()
        self.h = SimpleNamespace()
        self.session = SimpleNamespace(userid=UID, place="level_001_lake", rpc_request_id="scope:1")
        self.log = Mock()

    def emit(self, args=None, rod=ROD, accepted=29.0):
        observation.record(self.h, self.session, rod, report() if args is None else args,
                           accepted, self.log, distance_min=1.0, distance_max=120.0)

    def events(self):
        result = []
        for call in self.log.info.call_args_list:
            self.assertEqual(call.args[0], "CAST_OBSERVATION %s")
            self.assertNotIn("\n", call.args[1])
            result.append(json.loads(call.args[1]))
        return result

    def test_retransmission_is_logged_once_for_account_and_rod(self):
        self.emit()
        self.emit()
        self.emit(rod=OTHER_ROD)
        self.session.userid += 1
        self.emit()
        events = self.events()
        self.assertEqual(len(events), 3)
        self.assertEqual([(e["userid"], e["rod"]) for e in events],
                         [(UID, ROD.hex()[:8]), (UID, OTHER_ROD.hex()[:8]), (UID + 1, ROD.hex()[:8])])

    def test_new_request_has_new_values_without_previous_position_fallback(self):
        self.emit()
        self.session.rpc_request_id = "scope:2"
        self.emit(args=report()[:32])
        self.assertEqual(self.events()[0]["landing_scene_x"], 800.0)
        self.assertIsNone(self.events()[1]["landing_scene_x"])
        self.assertEqual(self.events()[1]["parse_status"], "truncated")

    def test_out_of_range_raw_distance_is_preserved(self):
        for i, distance in enumerate((0.0, -1.0, 121.0)):
            self.session.rpc_request_id = f"scope:{i}"
            self.emit(report(distance), accepted=None)
        self.assertEqual([e["horizontal_distance_m"] for e in self.events()], [0.0, -1.0, 121.0])
        self.assertTrue(all(e["distance_use"] == "not_used_out_of_range" for e in self.events()))

    def test_boundaries_and_invalid_distance_have_distinct_usage(self):
        for i, distance in enumerate((1.0, 120.0)):
            self.session.rpc_request_id = f"scope:{i}"
            self.emit(report(distance), accepted=distance)
        self.session.rpc_request_id = "scope:invalid"
        self.emit(report(float("nan")), accepted=None)
        self.assertEqual([e["distance_use"] for e in self.events()],
                         ["used", "used", "not_used_unavailable"])

    def test_no_raw_client_text_request_id_or_credentials_in_log(self):
        secret = "SECRET_PASSWORD_TOKEN\ncontrol"
        self.session.rpc_request_id = secret
        self.session.place = secret
        self.emit(report(text=secret.encode()))
        text = self.log.info.call_args.args[1]
        self.assertNotIn("SECRET", text)
        self.assertNotIn("control", text)
        self.assertIsNone(self.events()[0]["map"])

    def test_identity_cache_is_bounded_and_missing_request_id_is_not_fabricated(self):
        for i in range(observation.MAX_SEEN_REQUESTS + 2):
            self.session.rpc_request_id = f"scope:{i}"
            self.emit()
        self.assertEqual(len(self.h._cast_observation_requests), observation.MAX_SEEN_REQUESTS)
        self.assertNotIn((UID, ROD, "scope:0"), self.h._cast_observation_requests)
        self.session.rpc_request_id = None
        count = self.log.info.call_count
        self.emit()
        self.emit()
        self.assertEqual(self.log.info.call_count, count + 2)
        self.assertEqual(len(self.h._cast_observation_requests), observation.MAX_SEEN_REQUESTS)

    def test_logger_failure_does_not_escape_or_mark_request_completed(self):
        self.log.info.side_effect = RuntimeError("test failure")
        self.emit()
        self.assertEqual(len(self.h._cast_observation_requests), 0)
        self.log.info.side_effect = None
        self.emit()
        self.assertEqual(len(self.h._cast_observation_requests), 1)

    def test_unexpected_parser_failure_cannot_escape(self):
        with patch.object(observation, "parse", side_effect=RuntimeError("test failure")):
            self.emit()
        self.log.info.assert_not_called()

    def test_missing_or_invalid_identity_is_never_misattributed(self):
        for rod in (None, b"short", "private text"):
            self.emit(rod=rod)
        self.session.userid = 0
        self.emit()
        self.log.info.assert_not_called()


class HandlerIntegrationTests(NoDatabaseTest):
    def setUp(self):
        super().setUp()
        self.h = handlers.Handlers.__new__(handlers.Handlers)
        self.h.stats, self.h.extra, self.h._rig_states = {}, {}, {}
        self.h._last_rig = None
        self.h._maintain_tours = Mock()
        self.h._assert_rig_usable = Mock()
        self.h._schedule_bite = Mock()
        self.h._rig_hook = Mock(return_value=(b"H" * 16, 100))
        self.h._throw_response = Mock(return_value=b"\x00")
        self.h._record_cast = Mock()
        self.session = handlers.PlayerSession("", UID, "cast-observation-offline", 1)
        self.session.place = "level_001_lake"
        self.session.rpc_request_id = "scope:1"
        activation = patch.object(handlers.progression, "activate_happy_hour")
        activation.start()
        self.addCleanup(activation.stop)
        logger = patch.object(handlers, "log")
        self.log = logger.start()
        self.addCleanup(logger.stop)

    def events(self):
        return [json.loads(call.args[1]) for call in self.log.info.call_args_list
                if call.args[0] == "CAST_OBSERVATION %s"]

    def cast(self, args):
        self.assertEqual(self.h.handle("14/2", args, self.session), b"\x00")
        return self.h._rig_state(UID, args[3:19])

    def test_valid_cast_logs_scene_position_without_changing_bite_distance(self):
        state = self.cast(report(3.0, native_a=4.0))
        self.assertEqual(state["cast_dist"], 3.0)
        self.assertEqual(self.h._schedule_bite.call_args.kwargs["distance"], 3.0)
        self.assertEqual(self.events()[0]["horizontal_distance_m"], 3.0)
        self.assertEqual(self.events()[0]["landing_scene_x"], 800.0)

    def test_invalid_new_cast_clears_old_distance_and_keeps_other_rod(self):
        self.cast(report(80.0))
        self.session.rpc_request_id = "scope:2"
        other = self.cast(report(35.0, rod=OTHER_ROD))
        before = dict(other)
        self.session.rpc_request_id = "scope:3"
        state = self.cast(report(29.0)[:25])
        self.assertIsNone(state["cast_dist"])
        self.assertIsNone(self.h._schedule_bite.call_args.kwargs["distance"])
        self.assertEqual(other, before)
        self.assertIsNone(self.events()[-1]["landing_scene_x"])
        self.assertEqual(self.events()[-1]["parse_status"], "truncated")

    def test_short_legacy_cast_is_logged_truncated_but_still_accepted(self):
        state = self.cast(report()[:32])
        self.assertEqual(state["cast_dist"], 29.0)
        self.assertEqual(self.events()[0]["parse_status"], "truncated")
        self.assertEqual(self.events()[0]["distance_use"], "used")

    def test_ready_packet_never_replaces_or_adds_cast_observation(self):
        state = self.cast(report())
        ready = b"\x02" + report(0.0, x=0.0, z=0.0)[1:]
        self.session.rpc_request_id = "scope:ready"
        self.assertIsNone(self.h.handle("14/3", ready, self.session))
        self.assertEqual(state["cast_dist"], 29.0)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0]["landing_scene_x"], 800.0)

    def test_observer_logger_failure_does_not_change_response_or_schedule(self):
        def info(message, *args):
            if message == "CAST_OBSERVATION %s":
                raise RuntimeError("test logger failure")
        self.log.info.side_effect = info
        state = self.cast(report())
        self.assertEqual(state["cast_dist"], 29.0)
        self.assertEqual(self.h._schedule_bite.call_args.kwargs["distance"], 29.0)

    def test_observer_parser_failure_does_not_change_response_or_schedule(self):
        with patch.object(observation, "parse", side_effect=RuntimeError("test parser failure")):
            state = self.cast(report())
        self.assertEqual(state["cast_dist"], 29.0)
        self.assertEqual(self.h._schedule_bite.call_args.kwargs["distance"], 29.0)
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()
