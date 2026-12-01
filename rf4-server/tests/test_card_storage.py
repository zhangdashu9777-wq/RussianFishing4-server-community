"""Actual storage/actions with disposable accounts, encoded replies and races."""
from concurrent.futures import ThreadPoolExecutor
import struct
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

import test_card_collection_protocol as fixture
from rf4proto import phoenix as px
from rf4server import cardcollection, carddrops, cardprotocol, dtomodel, handlers, items
from rf4state import accounts, carddrops as state, cardstorage, dbutil, inventory


def args(*values):
    return bytes((len(values), 0)) + b"".join(values) + b"\x01"


def guid(value):
    return b"\x0c" + value


def text(value):
    encoded = value.encode()
    return b"\x14" + bytes((len(encoded),)) + encoded


def enum(value):
    return b"\x0d" + struct.pack("<i", value)


def integer(value):
    return b"\x10" + struct.pack("<i", value)


class CardStorageTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.CardCollectionProtocolTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.uid = self.fixture.uid
        self.other = accounts.create("other-card-owner", level=1)
        self.h = handlers.Handlers({})
        self.h._maintain_tours = Mock()
        self.h._push_wallet = Mock()
        self.sess = handlers.PlayerSession("card-actions", self.uid, "album-view", 1)
        self.award = self.fixture.award
        state.conn()

    def call(self, cmd, payload, request=None):
        self.sess.rpc_request_id = request
        return self.h.handle(cmd, px.REQUEST_PREFIX + payload, self.sess)

    def decode(self, raw):
        if raw[:5] == b"\x01\x20\x03\x00\x00":
            # DTO800's last field is native Guid[] marker06, not a DTO array.
            # Keep this independent of dtomodel's intentionally limited decoder.
            _, added, pos = dtomodel.decode_value(items.layouts(), raw, 5)
            _, changed, pos = dtomodel.decode_value(items.layouts(), raw, pos)
            if raw[pos] == 0:
                removed, pos = None, pos + 1
            else:
                self.assertEqual(raw[pos], 6)
                count = struct.unpack_from("<H", raw, pos + 1)[0]
                start = pos + 3
                removed = [raw[p:p+16] for p in range(start, start + count * 16, 16)]
                pos = start + count * 16
            self.assertEqual(pos, len(raw))
            return {"type": 800, "fields": {"iingicaldbk": added,
                    "pbhkmflbgfb": changed, "iaimladeglm": removed}}
        _, value, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        return value

    def collect_args(self, card, deck=bytes(16), name="tcdeck_carp"):
        return args(text(name), guid(deck), guid(card))

    def test_old_profile_deck_guid_can_create_the_owned_manual_deck(self):
        card = self.award()["guid"]
        old_guid = uuid.uuid5(uuid.NAMESPACE_URL,
            f"rf4:profile-card-deck:{self.uid}:tcdeck_carp:native").bytes
        response = self.decode(self.call("27/2", self.collect_args(card, old_guid), "legacy:1"))
        self.assertEqual(cardstorage.list_decks(self.uid)[0]["guid"], old_guid)
        self.assertEqual(cardstorage.get_instance(self.uid, card)["deck_guid"], old_guid)
        self.assertIsNone(response["fields"]["iaimladeglm"])

    def test_old_cached_deck_alias_refreshes_the_existing_manual_deck(self):
        first, second = self.award()["guid"], self.award()["guid"]
        canonical = cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), first)["deck"]["guid"]
        cardstorage.remove(self.uid, first)
        old_guid = uuid.uuid5(uuid.NAMESPACE_URL,
            f"rf4:profile-card-deck:{self.uid}:tcdeck_carp:native").bytes
        raw = self.call("27/2", self.collect_args(second, old_guid), "legacy:2")
        response = self.decode(raw)
        self.assertEqual(cardstorage.get_instance(self.uid, second)["deck_guid"], canonical)
        self.assertEqual(response["fields"]["iaimladeglm"], [old_guid])
        self.assertEqual(len(cardstorage.list_decks(self.uid)), 1)
        self.assertEqual(self.call("27/2", self.collect_args(second, old_guid), "legacy:2")[:5], raw[:5])

    def test_other_players_legacy_deck_guid_cannot_be_used(self):
        card = self.award()["guid"]
        foreign = uuid.uuid5(uuid.NAMESPACE_URL,
            f"rf4:profile-card-deck:{self.uid + 1}:tcdeck_carp:native").bytes
        with self.assertRaises(handlers.RpcError):
            self.call("27/2", self.collect_args(card, foreign))
        self.assertEqual(cardstorage.list_decks(self.uid), [])

    def sale_args(self, cards, quote=None):
        if quote is None:
            quote = sum(cardprotocol.sale_price(state.list_cards(self.uid)[0]["item_id"])
                        for _ in cards)
        return args(px.enc_guid_array(cards), b"\x11" + struct.pack("<q", quote))

    def money(self):
        return accounts.get_by_userid(self.uid)["money"]

    def test_duplicate_cards_stay_pending_and_details_are_account_scoped(self):
        first, second = self.award(), self.award()
        foreign = self.award(userid=self.other)
        self.assertNotEqual(first["guid"], second["guid"])
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(self.fixture.profile(), [])
        raw = self.call("4/4", args(enum(18), integer(0), integer(500)))
        self.assertEqual(set(raw[p:p+16] for p in range(3, len(raw), 16)),
                         {first["guid"], second["guid"]})
        objects = self.decode(self.call("4/5", args(enum(18), px.enc_guid_array(
            [first["guid"], second["guid"], foreign["guid"],
             cardstorage.get_instance(self.uid, first["guid"])["fish_guid"]]))))["items"]
        self.assertEqual(len(objects), 2)
        for obj in objects:
            fields = obj["fields"]
            self.assertEqual((obj["type"], fields[dtomodel.FIELD_CONTAINER]), (11301, 18))
            self.assertIsNone(fields["odflendafcg"])
            source = fields["peipahjmida"]["fields"]
            self.assertEqual(source["odflendafcg"], fields[dtomodel.FIELD_GUID])

    def test_native_storage_paginates_beyond_500_and_preserves_all_instances(self):
        for _ in range(501):
            self.award()
        first = self.call("4/4", args(enum(18), integer(0), integer(500)))
        last = self.call("4/4", args(enum(18), integer(500), integer(500)))
        empty = self.call("4/4", args(enum(18), integer(1000), integer(500)))
        self.assertEqual(len(first), 3 + 16 * 500)
        self.assertEqual(len(last), 19)
        self.assertEqual(empty, b"\x06\x00\x00")
        self.assertEqual(len(set(first[p:p+16] for p in range(3, len(first), 16)) | {last[3:]}), 501)
        self.assertEqual(self.call("4/1", args(enum(18))), handlers.storage_info(501, 2**31-1, 0))
        self.assertEqual(len(self.decode(self.call("4/5", args(enum(18), first)))["items"]), 500)

    def test_native_compressed_empty_deck_guid_really_collects_the_card(self):
        """实机 27/2（2026-11-11 20:43）：空收藏集 GUID 是单字节 0x17。

        抓到的是 `03 00 14 0c "tcdeck_float" 17 0c <卡guid> 00`；旧解析器
        只认 `0x0c`+16 个零字节，第一张卡入册就抛 invalid card argument
        type，客户端弹「发生内部错误」。
        """
        card = self.award()["guid"]
        payload = args(text("tcdeck_carp"), b"\x17", guid(card))
        raw = self.call("27/2", payload, "compressed:1")
        response = self.decode(raw)
        self.assertEqual(response["type"], 800)
        self.assertIsNone(response["fields"]["iaimladeglm"])
        changed = response["fields"]["iingicaldbk"]["items"]
        self.assertEqual([obj["type"] for obj in changed], [11304, 11301])
        deck = changed[0]["fields"][dtomodel.FIELD_GUID]
        self.assertEqual(changed[1]["fields"]["odflendafcg"], deck)
        self.assertEqual(cardstorage.list_pending(self.uid), [])
        self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "album")
        # 同一个请求号重放仍返回当前归属，不重复建册。
        self.assertEqual(self.call("27/2", payload, "compressed:1")[:5], raw[:5])
        self.assertEqual(len(cardstorage.list_decks(self.uid)), 1)

    def test_collect_and_remove_update_deck_and_card_without_deleting_moved_guid(self):
        card = self.award()["guid"]
        response = self.decode(self.call("27/2", self.collect_args(card), "collect:1"))
        self.assertEqual(response["type"], 800)
        self.assertIsNone(response["fields"]["iaimladeglm"])
        changed = response["fields"]["iingicaldbk"]["items"]
        self.assertEqual([obj["type"] for obj in changed], [11304, 11301])
        deck = changed[0]["fields"][dtomodel.FIELD_GUID]
        self.assertEqual(changed[1]["fields"]["odflendafcg"], deck)
        self.assertEqual(cardstorage.list_pending(self.uid), [])
        self.call("27/2", self.collect_args(card), "collect:1")
        self.assertEqual(len(cardstorage.list_decks(self.uid)), 1)
        dbutil.close_cached()
        self.assertEqual(cardstorage.list_decks(self.uid)[0]["guid"], deck)
        page = self.call("4/4", args(enum(18), integer(0), integer(500)))
        self.assertEqual({page[p:p+16] for p in range(3, len(page), 16)}, {deck, card})
        flat = self.decode(self.call("4/5", args(enum(18), page)))["items"]
        members = [obj for obj in flat if obj["type"] == 11301
                   and obj["fields"]["odflendafcg"] == deck]
        self.assertEqual([obj["fields"][dtomodel.FIELD_GUID] for obj in members], [card])
        self.assertEqual(next(obj for obj in flat if obj["type"] == 11304)
                         ["fields"]["mkkhpfgnjei"], 0)
        self.assertEqual(self.fixture.profile()[0]["fields"]["mjbciidhldo"]["items"][0]
                         ["fields"][dtomodel.FIELD_GUID], card)
        response = self.decode(self.call("27/3", args(guid(card)), "remove:1"))
        changed = response["fields"]["iingicaldbk"]["items"]
        self.assertIsNone(response["fields"]["iaimladeglm"])
        self.assertEqual(changed[0]["fields"]["mjbciidhldo"]["items"], [])
        self.assertIsNone(changed[1]["fields"]["odflendafcg"])
        self.assertEqual(cardstorage.list_pending(self.uid)[0]["guid"], card)
        self.call("27/3", args(guid(card)), "remove:1")
        self.assertEqual(len(cardstorage.list_pending(self.uid)), 1)

    def test_occupied_slot_and_card_in_another_deck_are_rejected(self):
        first, second = self.award()["guid"], self.award()["guid"]
        result = cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), first)
        with self.assertRaises(handlers.RpcError):
            self.call("27/2", self.collect_args(second))
        another = next(name for name, definition in cardcollection.definitions()["decks"].items()
                       if name != "tcdeck_carp" and "card_c_carp" in definition["cards"])
        with self.assertRaises(ValueError):
            cardstorage.collect(self.uid, another, bytes(16), first)
        self.assertEqual(len(cardstorage.list_decks(self.uid)), 1)
        cardstorage.collect(self.uid, another, bytes(16), second)
        self.assertEqual(len(cardstorage.list_album(self.uid)), 2)
        self.assertEqual(cardstorage.get_instance(self.uid, first)["deck_guid"], result["deck"]["guid"])

    def test_foreign_cards_decks_and_source_fish_cannot_be_mutated(self):
        mine, foreign = self.award(), self.award(userid=self.other)
        mine["fish_guid"] = cardstorage.get_instance(self.uid, mine["guid"])["fish_guid"]
        deck = cardstorage.collect(self.other, "tcdeck_carp", bytes(16), foreign["guid"])["deck"]["guid"]
        for cmd, payload in (("27/2", self.collect_args(foreign["guid"])),
                             ("27/2", self.collect_args(mine["guid"], deck)),
                             ("27/3", args(guid(foreign["guid"]))),
                             ("27/3", args(guid(mine["fish_guid"]))),
                             ("27/1", self.sale_args([foreign["guid"]])),
                             ("27/1", self.sale_args([mine["fish_guid"]]))):
            with self.subTest(cmd=cmd), self.assertRaises(handlers.RpcError):
                self.call(cmd, payload)
        self.assertEqual(cardstorage.get_instance(self.uid, mine["guid"])["state"], "pending")
        self.assertEqual(cardstorage.get_instance(self.other, foreign["guid"])["state"], "album")

    def test_sell_credits_native_price_once_and_never_resurrects_on_reconnect(self):
        cards = [self.award()["guid"] for _ in range(2)]
        before = self.money()
        quote = 2 * cardprotocol.sale_price("card_c_carp")
        payload = self.sale_args(cards, quote)
        result = self.decode(self.call("27/1", payload, "sale:1"))
        self.assertEqual(self.money(), before + quote)
        self.assertEqual(result["type"], 800)
        self.assertEqual(result["fields"]["iaimladeglm"], cards)
        self.assertEqual(cardstorage.list_pending(self.uid), [])
        self.assertEqual(len(state.list_cards(self.uid)), 2)
        for request in ("sale:1", "new-request", None):
            dbutil.close_cached()
            self.call("27/1", payload, request)
            self.assertEqual(self.money(), before + quote)
            self.assertEqual(cardcollection.storage_guids(self.uid), [])
        self.assertEqual(state.conn().execute("SELECT count(*) FROM player_card_sales").fetchone()[0], 2)
        self.h._push_wallet.assert_called()

    def test_mixed_sold_and_pending_batch_pays_only_new_card(self):
        first, second = self.award()["guid"], self.award()["guid"]
        before = self.money()
        price = cardprotocol.sale_price("card_c_carp")
        self.call("27/1", self.sale_args([first], price))
        self.call("27/1", self.sale_args([first, second], 2 * price))
        self.assertEqual(self.money(), before + 2 * price)

    def test_invalid_quote_unknown_or_collected_member_rolls_back_whole_sale(self):
        first, second = self.award()["guid"], self.award()["guid"]
        cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), second)
        before = self.money()
        for guids, quote in (([first], 1), ([first, second], 2 * cardprotocol.sale_price("card_c_carp")),
                             ([first, uuid.uuid4().bytes], 0)):
            with self.subTest(guids=guids), self.assertRaises(handlers.RpcError):
                self.call("27/1", self.sale_args(guids, quote))
            self.assertEqual(cardstorage.get_instance(self.uid, first)["state"], "pending")
            self.assertEqual(self.money(), before)
            self.assertEqual(state.conn().execute("SELECT count(*) FROM player_card_sales").fetchone()[0], 0)

    def test_native_zero_price_is_distinct_from_missing_price_and_overflow(self):
        with dbutil.write_transaction(state.conn()) as c:
            reward = carddrops.award_catch(self.uid, uuid.uuid4().bytes, "c.bream", 1234,
                place="level_001_lake", connection=c, rng=Mock(random=Mock(return_value=0)))
        self.assertEqual(reward["item_id"], "card_c_bream")
        before = self.money()
        self.call("27/1", self.sale_args([reward["guid"]], 0))
        self.assertEqual(self.money(), before)
        fresh = self.award()["guid"]
        for bad_price in (None, -1, 1.5, True, 2**63):
            with self.subTest(price=bad_price), self.assertRaises(ValueError):
                cardstorage.sell_cards(self.uid, [fresh], lambda row: bad_price, quoted_cents=0)
        with state.conn() as c:
            c.execute("UPDATE accounts SET money=? WHERE userid=?", (2**63-1, self.uid))
        with self.assertRaises(handlers.RpcError):
            self.call("27/1", self.sale_args([fresh]))
        self.assertIsNotNone(cardstorage.get_instance(self.uid, fresh))
        self.assertEqual(self.money(), 2**63-1)

    def test_encoding_failure_rolls_back_collect_remove_sale_and_request_receipt(self):
        card = self.award()["guid"]
        def failing(cmd, payload, request):
            with patch.object(cardcollection, "update", side_effect=RuntimeError("encoding failed")):
                with self.assertRaises(handlers.RpcError):
                    self.call(cmd, payload, request)
            self.assertIsNone(state.conn().execute("SELECT 1 FROM player_card_requests WHERE request_id=?",
                                                  (request,)).fetchone())
        failing("27/2", self.collect_args(card), "failed-collect")
        self.assertEqual(cardstorage.list_decks(self.uid), [])
        self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "pending")
        self.call("27/2", self.collect_args(card))
        failing("27/3", args(guid(card)), "failed-remove")
        self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "album")
        self.call("27/3", args(guid(card)))
        before = self.money()
        failing("27/1", self.sale_args([card]), "failed-sale")
        self.assertEqual(self.money(), before)
        self.assertEqual(state.conn().execute("SELECT count(*) FROM player_card_sales").fetchone()[0], 0)
        self.call("27/1", self.sale_args([card]), "failed-sale")
        self.assertGreater(self.money(), before)

    def test_late_request_replays_refresh_current_ownership_without_undoing_later_choice(self):
        card = self.award()["guid"]
        collect, remove = self.collect_args(card), args(guid(card))
        self.call("27/2", collect, "collect-old")
        self.call("27/3", remove, "remove-old")
        self.call("27/2", collect, "collect-old")
        self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "pending")
        self.call("27/2", collect, "collect-new")
        self.call("27/3", remove, "remove-old")
        self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "album")
        self.call("27/3", remove, "remove-new")
        self.call("27/1", self.sale_args([card]), "sale-final")
        dbutil.close_cached()
        result = self.decode(self.call("27/2", collect, "collect-old"))
        self.assertIsNone(cardstorage.get_instance(self.uid, card))
        self.assertIn(card, result["fields"]["iaimladeglm"])
        for obj in result["fields"]["iingicaldbk"]["items"]:
            self.assertNotEqual(obj["fields"][dtomodel.FIELD_GUID], card)

    def test_same_request_identity_with_changed_operation_is_rejected(self):
        first, second = self.award()["guid"], self.award()["guid"]
        self.call("27/2", self.collect_args(first), "one-id")
        for cmd, payload in (("27/2", self.collect_args(second)), ("27/3", args(guid(first)))):
            with self.assertRaises(handlers.RpcError):
                self.call(cmd, payload, "one-id")
        self.assertEqual(cardstorage.get_instance(self.uid, first)["state"], "album")
        self.assertEqual(cardstorage.get_instance(self.uid, second)["state"], "pending")

    def test_concurrent_sales_only_credit_once(self):
        card = self.award()["guid"]
        before = self.money()
        price = cardprotocol.sale_price("card_c_carp")
        barrier = threading.Barrier(2)
        def sell():
            try:
                barrier.wait(timeout=10)
                return cardstorage.sell_cards(self.uid, [card], lambda row: price, quoted_cents=price)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(sell) for _ in range(2)]
            result = [f.result(timeout=20) for f in futures]
        self.assertEqual(sorted(r["paid_cents"] for r in result), [0, price])
        self.assertEqual(self.money(), before + price)

    def test_concurrent_collect_and_sale_cannot_both_take_one_card(self):
        card = self.award()["guid"]
        price = cardprotocol.sale_price("card_c_carp")
        before = self.money()
        barrier = threading.Barrier(2)
        def action(collect):
            try:
                barrier.wait(timeout=10)
                try:
                    if collect:
                        cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), card)
                    else:
                        cardstorage.sell_cards(self.uid, [card], lambda row: price, quoted_cents=price)
                    return True
                except ValueError:
                    return False
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(action, collect) for collect in (True, False)]
            result = [f.result(timeout=20) for f in futures]
        self.assertEqual(sum(result), 1)
        if result[0]:
            self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "album")
            self.assertEqual(self.money(), before)
        else:
            self.assertIsNone(cardstorage.get_instance(self.uid, card))
            self.assertEqual(cardstorage.list_decks(self.uid), [])
            self.assertEqual(self.money(), before + price)


if __name__ == "__main__":
    unittest.main()
