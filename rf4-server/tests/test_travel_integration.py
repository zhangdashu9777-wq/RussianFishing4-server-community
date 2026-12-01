"""Exercise paid travel and both purchases through real RPC handlers offline."""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import travel
from rf4server.handlers import Handlers, PlayerSession, template_map_name
from rf4server.templates import Templates
from rf4state import accounts, dbutil, places, travel as state


class TravelIntegrationTests(unittest.TestCase):
    FREE = "level_001_lake"
    PAID = "level_003_viiveri_lake"

    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-travel-integration-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("travel-integration", level=1)
        self.sess = PlayerSession("travel-test", self.uid, "traveler", 1)
        self.h = Handlers(self.templates)
        self.h._conn = Mock()
        places.save(self.uid, self.FREE)

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def call(self, cmd, encoded):
        return self.h.handle(cmd, px.REQUEST_PREFIX + px.encode_args(encoded, tail=0), self.sess)

    def enter(self, place):
        return self.call("1/14", [px.enc_string(place), bytes((px.T_UINT32,)) + px.u32(0)])

    def rights(self, profile, field):
        start, end = travel._ownership_spans(profile)[field]
        _, values, finish = px.decode_typed(profile, start)
        self.assertEqual(finish, end)
        return values

    def test_switch_charges_real_fee_once_and_pushes_wallet(self):
        fee = travel.entry_fee(self.PAID)
        self.assertEqual(fee, 2590)
        reply = self.enter(self.PAID)
        self.assertEqual(template_map_name(reply), self.PAID)
        self.assertEqual(places.load(self.uid), self.PAID)
        self.assertEqual(accounts.get_money(self.uid), 5000 - fee)
        self.h._conn.push.assert_called_once()
        self.assertEqual(self.h._conn.push.call_args.args[:2], (2, 3))
        self.enter(self.PAID)
        self.assertEqual(accounts.get_money(self.uid), 5000 - fee)
        self.h._place_ready.add(self.sess.token)
        self.assertEqual(template_map_name(self.enter(self.FREE)), self.PAID)
        self.assertEqual(accounts.get_money(self.uid), 5000 - fee)

    def test_failed_entry_preserves_balance_place_and_bite_state(self):
        accounts.set_money(self.uid, 1)
        with patch.object(self.h, "_reset_bite_state") as reset:
            with self.assertRaises(RpcError):
                self.enter(self.PAID)
            with self.assertRaises(RpcError):
                self.enter("level_missing")
            reset.assert_not_called()
        self.assertEqual(accounts.get_money(self.uid), 1)
        self.assertEqual(places.load(self.uid), self.FREE)
        self.h._conn.push.assert_not_called()

    def test_permanent_purchase_returns_profile_survives_relogin_and_waives_entry(self):
        price = travel.load_rules()["maps"][self.PAID]["permanent_gold"]
        accounts.set_gold(self.uid, price + 10)
        args = [px.enc_string(self.PAID), bytes((px.T_INT32,)) + px.i32(1), px.enc_long(price)]
        profile = self.call("3/37", args)
        self.assertEqual(self.rights(profile, travel.PERMANENT_FIELD), [self.PAID])
        self.call("3/37", args)
        self.assertEqual(accounts.get_gold(self.uid), 10)
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.enter(self.PAID)
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.h = Handlers(self.templates)
        profile = self.call("3/1", [])
        self.assertEqual(self.rights(profile, travel.PERMANENT_FIELD), [self.PAID])

    def test_house_purchase_pushes_profile_and_is_separate_from_permanent(self):
        rules = travel.load_rules()
        house_id = travel.house_id_for_place(self.PAID, rules=rules)
        # A configured fixture tests currency and RPC flow independently of promotions.
        rules["houses"][house_id]["gold"] = 50
        rules["houses"][house_id].pop("gold_sale", None)
        accounts.set_gold(self.uid, 100)
        args = [px.enc_string(house_id), px.enc_long(50), px.enc_bool(True)]
        with patch.object(travel, "load_rules", return_value=rules):
            self.assertEqual(self.call("3/33", args), b"\x00")
            self.call("3/33", args)
            profile = self.call("3/1", [])
            self.assertEqual(self.rights(profile, travel.HOUSE_FIELD), [house_id])
            self.assertEqual(self.rights(profile, travel.PERMANENT_FIELD), [])
            self.enter(self.PAID)
        self.assertEqual(accounts.get_gold(self.uid), 50)
        self.assertEqual(accounts.get_money(self.uid), 5000)
        pushed = [call.args[:2] for call in self.h._conn.push.call_args_list]
        self.assertEqual(pushed, [(2, 3), (2, 1), (2, 1)])

    def test_raw_fixed_int64_permanent_request_grants_real_right_once(self):
        # Captured Int64 format plus the confirmed 3/37 argument order.
        packet = (b"\x03\x03\x35\x32\x34\x03\x00\x14\x16level_003_viiveri_lake"
                  b"\x0d\x01\x00\x00\x00"
                  b"\x11\xb2\x02\x00\x00\x00\x00\x00\x00\x00")
        accounts.set_gold(self.uid, 700)
        profile = self.h.handle("3/37", packet, self.sess)
        self.assertEqual(self.rights(profile, travel.PERMANENT_FIELD), [self.PAID])
        self.assertEqual(accounts.get_gold(self.uid), 10)
        self.h.handle("3/37", packet, self.sess)
        self.assertEqual(accounts.get_gold(self.uid), 10)

    def test_raw_fixed_int64_house_request_accepts_real_ordinary_sale_price(self):
        # 5900 gold units, followed immediately by standalone True and tail=0.
        packet = (b"\x03\x03\x35\x32\x34\x03\x00\x14\x1clevel_003_viiveri_lake_house"
                  b"\x11\x0c\x17\x00\x00\x00\x00\x00\x00\x0e\x00")
        accounts.set_gold(self.uid, 6000)
        self.assertEqual(self.h.handle("3/33", packet, self.sess), b"\x00")
        self.assertEqual(accounts.get_gold(self.uid), 100)
        self.assertEqual(self.rights(self.h._profile(self.sess), travel.HOUSE_FIELD),
                         ["level_003_viiveri_lake_house"])
        self.h.handle("3/33", packet, self.sess)
        self.assertEqual(accounts.get_gold(self.uid), 100)

    def test_rejected_purchase_never_grants_rights_or_debits(self):
        accounts.set_gold(self.uid, 0)
        price = travel.load_rules()["maps"][self.PAID]["permanent_gold"]
        for quote in (1, price):
            with self.assertRaises(RpcError):
                self.call("3/37", [px.enc_string(self.PAID), bytes((px.T_INT32,)) + px.i32(1), px.enc_long(quote)])
        with self.assertRaises(RpcError):
            self.h.handle("3/33", b"\x03\x00", self.sess)
        self.assertEqual(state.owned_places(self.uid), {})
        self.assertEqual(accounts.get_gold(self.uid), 0)
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.h._conn.push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
