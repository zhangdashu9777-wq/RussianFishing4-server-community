"""Workshop RPCs use native orders and disposable account databases."""
import importlib
import concurrent.futures
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, wear


def order_args(guid, rows, *, gold=False, amount=0):
    order = {"type": 17510, "fields": {
        "mphhpeldcil": guid,
        "kifjgajijkb": {"name": "503", "items": [
            {"type": 17509, "fields": {
                "nahhmhnnibl": cls, "plimblkibon": sid,
            }} for cls, sid in rows]},
        "hljfpolpjeg": gold, "obcephkkfhi": amount,
    }}
    store = b"workshop_19"
    return (b"\x02\x00\x14" + bytes((len(store),)) + store
            + dtomodel.encode_value(items.layouts(), order) + b"\x00")


class WorkshopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-workshop-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("workshop-integration")
        self.sess = PlayerSession("workshop", self.uid, "workshop", 2)
        self.h = Handlers(Templates())
        self.h._maintain_tours = Mock()
        self.h._push_wallet = Mock()
        self.h._push_element_refresh = Mock()
        self.reel, _ = inventory.add_purchase(self.uid, "bclp_5004")
        self.rod, _ = inventory.add_purchase(self.uid, "feeder_10048_FD390")
        accounts.set_money(self.uid, 100000)
        accounts.set_gold(self.uid, 0)

    def tearDown(self):
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def parts(self, guid):
        return wear.repair_parts(self.h._element_for_guid(self.sess, guid))

    def rows(self, guid, keys):
        return [(items.item_definition(p["system_id"])[1], p["system_id"])
                for p in self.parts(guid) if p["part"] in keys]

    def damage(self, guid, part, fraction=.25):
        wear.tick(self.uid, guid, part, wear.LIMITS[part] * fraction)

    def test_native_silver_button_uses_21_4_with_false_currency_flag(self):
        self.damage(self.reel, "reel.gear")
        self.damage(self.reel, "reel.bearing")
        payload = order_args(self.reel, self.rows(self.reel, {"reel.gear"}), amount=12500)
        response = self.h.handle("21/4", payload, self.sess)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), 1)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.bearing"), .75)
        self.assertEqual(accounts.get_money(self.uid), 87500)
        self.assertEqual(accounts.get_gold(self.uid), 0)
        self.assertEqual(int.from_bytes(response[1:5], "little"), 149)
        _, end = dtomodel.decode_body(items.layouts(), 149, response, 5)
        self.assertEqual(end, len(response))
        self.h._push_wallet.assert_called_once()
        self.h.handle("21/4", payload, self.sess)
        self.assertEqual(accounts.get_money(self.uid), 87500)

    def test_native_gold_button_preserves_silver_balance(self):
        wear.break_gear(self.uid, self.reel, "reel.gear")
        accounts.set_gold(self.uid, 10)
        payload = order_args(self.reel, self.rows(self.reel, {"reel.gear"}), gold=True, amount=2)
        self.h.handle("21/4", payload, self.sess)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), 1)
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(accounts.get_gold(self.uid), 8)

    def test_stale_or_forged_price_is_rejected_without_charging(self):
        self.damage(self.rod, "rod.rings")
        payload = order_args(self.rod, self.rows(self.rod, {"rod.rings"}), amount=1)
        with self.assertRaises(RpcError):
            self.h.handle("21/4", payload, self.sess)
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(wear.cond(self.uid, self.rod, "rod.rings"), .75)

    def test_silver_only_custom_part_rejects_zero_gold_without_installing(self):
        from rf4state import partoverride

        accounts.set_money(self.uid, 0)
        accounts.set_gold(self.uid, 0)
        before = wear.snapshot(self.uid, self.reel)
        for amount in (0, 160000):
            with self.subTest(amount=amount), self.assertRaisesRegex(RpcError, "银币"):
                self.h.handle("21/4", order_args(
                    self.reel, [(9, "custom_drag_500")], gold=True, amount=amount), self.sess)
        self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), (0, 0))
        self.assertEqual(partoverride.load(self.uid, self.reel), {})
        self.assertEqual(wear.snapshot(self.uid, self.reel), before)

    def test_silver_only_custom_part_can_be_paid_in_silver_once(self):
        from rf4state import partoverride
        from rf4server import customparts

        price = customparts.price_cents("custom_drag_500")
        accounts.set_money(self.uid, price + 321)
        request = order_args(self.reel, [(9, "custom_drag_500")], amount=price)
        self.h.handle("21/4", request, self.sess)
        self.h.handle("21/4", request, self.sess)
        dbutil.close_cached()
        self.assertEqual(accounts.get_money(self.uid), 321)
        self.assertEqual(accounts.get_gold(self.uid), 0)
        self.assertEqual(partoverride.load(self.uid, self.reel)["reel.brake"], "custom_drag_500")

    def test_wrong_part_class_cannot_select_same_named_part(self):
        self.damage(self.reel, "reel.gear")
        cls, sid = self.rows(self.reel, {"reel.gear"})[0]
        payload = order_args(self.reel, [((cls + 1) % 255, sid)])
        with self.assertRaises(RpcError):
            self.h.handle("21/4", payload, self.sess)
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), .75)

    def test_insufficient_money_is_an_error_and_preserves_damage(self):
        self.damage(self.reel, "reel.gear")
        accounts.set_money(self.uid, 12499)
        payload = order_args(self.reel, self.rows(self.reel, {"reel.gear"}), amount=12500)
        with self.assertRaises(RpcError):
            self.h.handle("21/4", payload, self.sess)
        self.assertEqual(accounts.get_money(self.uid), 12499)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), .75)

    def quote(self, guid):
        store = b"workshop_19"
        args = b"\x02\x00\x14" + bytes((len(store),)) + store + b"\x0c" + guid + b"\x00"
        payload = self.h.handle("21/2", args, self.sess)
        fields, end = dtomodel.decode_body(items.layouts(), 503, payload, 5)
        self.assertEqual(end, len(payload))
        self.assertEqual(fields[dtomodel.FIELD_GUID], guid)
        return {p["fields"][dtomodel.FIELD_GUID]: p["fields"]
                for p in fields["kifjgajijkb"]["items"]}

    def test_rod_blank_has_no_offer_and_cannot_be_repaired_in_either_currency(self):
        wear.break_rod_blank(self.uid, self.rod)
        part = next(p for p in self.parts(self.rod) if p["part"] == "rod.blank")
        quote = self.quote(self.rod)[part["guid"]]
        self.assertEqual(quote["fopghcfbnnb"], 1)  # Native nonzero means non-repairable.
        self.assertEqual(quote["dglgjadcnno"], 0)
        self.assertEqual(quote["lclolblpgmg"]["items"], [])
        accounts.set_gold(self.uid, 10)
        for cmd in ("21/3", "21/4"):
            for gold in (False, True):
                with self.subTest(cmd=cmd, gold=gold), self.assertRaisesRegex(RpcError, "杆胚"):
                    self.h.handle(cmd, order_args(self.rod, self.rows(self.rod, {"rod.blank"}),
                                                 gold=gold, amount=2 if gold else 20000), self.sess)
        self.assertTrue(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), (100000, 10))

    def test_mixed_order_with_forbidden_blank_cannot_charge_or_repair_allowed_parts(self):
        wear.break_rod_blank(self.uid, self.rod)
        self.damage(self.rod, "rod.rings")
        before = wear.snapshot(self.uid, self.rod)
        with self.assertRaisesRegex(RpcError, "杆胚"):
            self.h.handle("21/4", order_args(self.rod,
                self.rows(self.rod, {"rod.rings", "rod.blank"}), amount=32500), self.sess)
        self.assertEqual(wear.snapshot(self.uid, self.rod), before)
        self.assertEqual(accounts.get_money(self.uid), 100000)

    def test_part_selection_is_preview_even_if_order_contains_a_currency_flag(self):
        self.damage(self.reel, "reel.gear")
        for flag in (False, True):
            payload = order_args(self.reel, self.rows(self.reel, {"reel.gear"}),
                                 gold=flag, amount=12500)
            response = self.h.handle("21/3", payload, self.sess)
            self.assertEqual(int.from_bytes(response[1:5], "little"), 149)
            fields, end = dtomodel.decode_body(items.layouts(), 149, response, 5)
            self.assertEqual(end, len(response))
            self.assertEqual(fields["oiaplokhcii"]["fields"][wear.FIELD_COND], 1)
            self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), .75)
            self.assertEqual(accounts.get_money(self.uid), 100000)
        self.h._push_wallet.assert_not_called()

    def test_quote_preview_and_payment_roundtrip_uses_current_saved_wear(self):
        wear.break_gear(self.uid, self.reel, "reel.gear")
        self.damage(self.reel, "reel.bearing")
        original = self.h._element_for_guid(self.sess, self.reel)
        before, _ = dtomodel.decode_body(items.layouts(), 149, original, 5)
        part = next(p for p in self.parts(self.reel) if p["part"] == "reel.gear")
        offer = self.quote(self.reel)[part["guid"]]["lclolblpgmg"]["items"][0]["fields"]
        rows = [(items.item_definition(offer["cemjmlpafmc"])[1], offer["cemjmlpafmc"])]
        preview = self.h.handle("21/3", px.REQUEST_PREFIX + order_args(self.reel, rows), self.sess)
        predicted, end = dtomodel.decode_body(items.layouts(), 149, preview, 5)
        self.assertEqual(end, len(preview))
        self.assertEqual(predicted[dtomodel.FIELD_GUID], self.reel)
        self.assertEqual(predicted["oiaplokhcii"]["fields"][dtomodel.FIELD_GUID], part["guid"])
        self.assertEqual(predicted["oiaplokhcii"]["fields"][wear.FIELD_COND], 1)
        self.assertFalse(predicted["oiaplokhcii"]["fields"][wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        self.assertEqual(predicted["fkmdfljgann"], before["fkmdfljgann"])
        self.assertEqual(predicted[wear.FIELD_COND], .75)
        self.assertTrue(wear.is_broken(self.uid, self.reel, "reel.gear"))
        self.assertEqual(accounts.get_money(self.uid), 100000)
        total = offer["nnkleleehbb"]["fields"]["pkdlooielib"]
        self.assertEqual(total, 20000)
        response = self.h.handle("21/4", px.REQUEST_PREFIX + order_args(
            self.reel, rows, amount=total), self.sess)
        actual, end = dtomodel.decode_body(items.layouts(), 149, response, 5)
        self.assertEqual(end, len(response))
        self.assertEqual(actual["oiaplokhcii"]["fields"][wear.FIELD_COND], 1)
        self.assertEqual(actual[wear.FIELD_COND], .75)
        self.assertEqual(accounts.get_money(self.uid), 80000)
        dbutil.close_cached()
        self.assertEqual(accounts.get_money(self.uid), 80000)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), 1)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.bearing"), .75)

    def test_rod_ring_preview_keeps_forbidden_broken_blank_and_does_not_persist(self):
        wear.break_rod_blank(self.uid, self.rod)
        self.damage(self.rod, "rod.rings")
        preview = self.h.handle("21/3", order_args(self.rod,
            self.rows(self.rod, {"rod.rings"})), self.sess)
        fields, _ = dtomodel.decode_body(items.layouts(), 157, preview, 5)
        self.assertEqual(fields["ddbadcmdkcl"]["fields"][wear.FIELD_COND], 1)
        self.assertEqual(fields["ajkflmejnih"]["fields"][wear.FIELD_COND], 0)
        self.assertTrue(fields[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        self.assertEqual(wear.cond(self.uid, self.rod, "rod.rings"), .75)

    def test_empty_payment_is_an_error_instead_of_silent_success(self):
        self.damage(self.reel, "reel.gear")
        for gold in (False, True):
            for amount in (0, 12500):
                with self.subTest(gold=gold, amount=amount), self.assertRaisesRegex(RpcError, "选择"):
                    self.h.handle("21/4", order_args(self.reel, [], gold=gold, amount=amount), self.sess)
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), .75)
        self.h._push_wallet.assert_not_called()

    def test_deselecting_all_parts_returns_current_item_without_work_or_payment(self):
        self.damage(self.reel, "reel.gear")
        before = wear.snapshot(self.uid, self.reel)
        response = self.h.handle("21/3", order_args(self.reel, []), self.sess)
        fields, _ = dtomodel.decode_body(items.layouts(), 149, response, 5)
        self.assertEqual(fields["oiaplokhcii"]["fields"][wear.FIELD_COND], .75)
        self.assertEqual(wear.snapshot(self.uid, self.reel), before)
        self.assertEqual(accounts.get_money(self.uid), 100000)

    def test_negative_quote_is_rejected_even_when_selected_part_is_fresh(self):
        with self.assertRaisesRegex(RpcError, "报价"):
            self.h.handle("21/4", order_args(self.reel,
                self.rows(self.reel, {"reel.gear"}), amount=-1), self.sess)
        self.assertEqual(accounts.get_money(self.uid), 100000)

    def test_multi_part_gold_quote_equals_actual_total_and_does_not_add_work_twice(self):
        for key in ("reel.gear", "reel.bearing"):
            self.damage(self.reel, key, .4)
        selected = [p for p in self.parts(self.reel) if p["part"] in {"reel.gear", "reel.bearing"}]
        quotes = self.quote(self.reel)
        silver = gold = 0
        for part in selected:
            offer = quotes[part["guid"]]["lclolblpgmg"]["items"][0]["fields"]
            total = offer["nnkleleehbb"]["fields"]
            silver += total["pkdlooielib"]
            gold += total["hljfpolpjeg"]
        accounts.set_gold(self.uid, 100)
        self.h.handle("21/4", order_args(self.reel,
            self.rows(self.reel, {"reel.gear", "reel.bearing"}), gold=True, amount=gold), self.sess)
        self.assertEqual(accounts.get_gold(self.uid), 100 - gold)
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), 1)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.bearing"), 1)

    def test_foreign_and_discarded_items_cannot_be_repaired(self):
        self.damage(self.reel, "reel.gear")
        payload = order_args(self.reel, self.rows(self.reel, {"reel.gear"}), amount=12500)
        other_id = accounts.create("workshop-other")
        other = PlayerSession("other", other_id, "other", 2)
        with self.assertRaises(RpcError):
            self.h.handle("21/4", payload, other)
        inventory.try_consume(self.uid, self.reel)
        with self.assertRaises(RpcError):
            self.h.handle("21/4", payload, self.sess)
        self.assertEqual(accounts.get_money(self.uid), 100000)

    def test_duplicate_rows_and_concurrent_connections_only_charge_once(self):
        self.damage(self.reel, "reel.gear")
        rows = self.rows(self.reel, {"reel.gear"})
        payload = order_args(self.reel, rows + rows, amount=12500)
        other_handler = Handlers(Templates())
        other_handler._maintain_tours = Mock()
        other_handler._push_wallet = Mock()

        def pay(handler):
            try:
                return handler.handle("21/4", payload, self.sess)
            finally:
                dbutil.close_cached()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(pay, (self.h, other_handler)))
        self.assertTrue(all(result for result in results))
        self.assertEqual(accounts.get_money(self.uid), 87500)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), 1)

    def test_malformed_payment_never_repairs_or_debits(self):
        self.damage(self.reel, "reel.gear")
        packet = order_args(self.reel, self.rows(self.reel, {"reel.gear"}))
        for payload in (packet[:20], packet[:-4], packet + b"unexpected"):
            with self.subTest(payload=payload):
                with self.assertRaises(RpcError):
                    self.h.handle("21/4", payload, self.sess)
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.gear"), .75)


if __name__ == "__main__":
    unittest.main()
