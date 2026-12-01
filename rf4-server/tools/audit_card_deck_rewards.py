"""逐册审计 27/4 塑封奖励：雕像、技能点与 809 回执礼物是否一一对应。

只使用 test_card_storage 的临时数据库夹具，不触碰真实账号库。
用法：python -X utf8 tools/audit_card_deck_rewards.py
"""
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_card_storage as fixture
from rf4server import cardcollection, carddrops, dtomodel, items
from rf4state import cardstorage, dbutil, skillpoints
from rf4state import carddrops as state


class Audit(fixture.CardStorageTests):
    def fill(self, name):
        definition = cardcollection.definitions()["decks"][name]
        for sid in definition["cards"]:
            with dbutil.write_transaction(state.conn()) as c, \
                    patch.object(carddrops._RANDOM, "random", return_value=0):
                reward = carddrops.award_catch(
                    self.uid, uuid.uuid4().bytes,
                    cardcollection.definitions()["cards"][sid]["species"], 2000,
                    place="level_001_lake", connection=c, length_m=.3,
                    caught_at=1700000000, now=1700000000)
            self.call("27/2", self.collect_args(reward["guid"], name=name))
        return next(d["guid"] for d in cardstorage.list_decks(self.uid)
                    if d["system_id"] == name)

    def test_audit_every_deck(self):
        skillpoints.conn()
        start = skillpoints.available(self.uid)
        print("\n%-24s %-30s %-8s %-8s %s" % ("册", "对应雕像", "点数增量", "回执礼物", "奖赏账本"))
        print("-" * 110)
        rows = []
        for name, definition in cardcollection.definitions()["decks"].items():
            before = skillpoints.available(self.uid)
            deck = self.fill(name)
            response = self.call("27/4", fixture.args(fixture.guid(deck)))
            after = skillpoints.available(self.uid)
            _, gifts, _ = dtomodel.decode_value(items.layouts(), response, 5)
            nested = gifts["items"][0]["fields"]["nbkhfhenbag"]
            gift_ids = []
            if nested:
                for obj in nested["items"]:
                    sid = items.def_index_map().get(obj["fields"]["iofbjlaadfg"])
                    gift_ids.append(sid or "?")
            ledger = [r[0] for r in state.conn().execute(
                "SELECT item_id FROM profile_awards WHERE userid=? AND source='card_deck' "
                "AND award_key LIKE ?", (self.uid, "card_deck:" + name + ":%"))]
            rows.append((name, definition["reward_items"], after - before, gift_ids, ledger))
            print("%-24s %-30s %-8d %-8s %s" % (
                name, ",".join(definition["reward_items"]), after - before,
                ",".join(gift_ids) or "-", ",".join(ledger) or "-"))
        print("-" * 110)
        total = skillpoints.available(self.uid) - start
        print("合计：%d 本册，技能点 +%d，账本奖赏 %d 条" % (
            len(rows), total,
            state.conn().execute("SELECT COUNT(*) FROM profile_awards WHERE source='card_deck'").fetchone()[0]))
        self.assertEqual(len(rows), 24)
        self.assertEqual(total, 24)
        for name, prizes, delta, gift_ids, ledger in rows:
            self.assertEqual(delta, 1, name)
            self.assertEqual(sorted(gift_ids), sorted(prizes), name)
            self.assertEqual(sorted(ledger), sorted(prizes), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
