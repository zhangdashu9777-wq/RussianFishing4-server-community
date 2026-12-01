"""Explicit legacy zero-skill/empty-inventory fixtures in disposable saves.

These tests cover migrations and restricted-account behavior, not new-player
benefits. The production defaults are separately checked by test_player_feedback.
"""
from pathlib import Path
import tempfile

from rf4state import accounts, newplayer


def legacy_start(userid):
    if not Path(accounts.DB).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise AssertionError("legacy fixtures require a disposable temporary database")
    with accounts.conn() as c:
        c.execute("DELETE FROM inventory WHERE userid=? AND item_id LIKE 'papermap_%'", (userid,))
        # 新账号注册事务会发新年礼包；旧版夹具要求空背包，先清掉再跑迁移用例。
        c.executemany("DELETE FROM inventory WHERE userid=? AND item_id=?",
                      [(userid, sid) for sid in newplayer.NEW_YEAR_GIFTS])
        c.execute("UPDATE skill_state SET progress=0 WHERE userid=?", (userid,))
