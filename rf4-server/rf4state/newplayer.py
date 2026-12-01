"""User-selected starting benefits, granted only in the account creation transaction."""
import json
from pathlib import Path
import time
import uuid

from rf4state import inventory, skills

# 2026-11-11 用户要求：新玩家注册后登录游戏，背包里默认已经有这四件新年物品。
# 都是不可堆叠装备，每人各一份，注册事务里一次写入。
NEW_YEAR_GIFTS = ("sweater_ny_2026", "ny_fboots", "ny_mitts", "shovel_ny25")


def initialize(connection, userid):
    if not connection.in_transaction:
        raise ValueError("new-player benefits require the account creation transaction")
    skills._init_conn(connection)
    inventory._init_conn(connection)
    # 2026-11-17 用户要求：新账号从 1 级、11 类技能熟练度全部 0% 开始
    # （此前 2026-11-08 的 100% 预置已按新要求撤销，老账号数据不变）。
    connection.executemany("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,0)",
                           [(userid, category) for category in range(1, 12)])
    definitions = json.loads((Path(__file__).resolve().parents[1] / "data/item_defs.json").read_text("utf-8"))
    # The captured initial backpack already contains two starter paper maps.
    # Grant the other seventeen; keep the two original item GUIDs.
    now = int(time.time())
    connection.executemany(
        "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,1,?)",
        [(userid, uuid.uuid4().bytes, sid, now) for sid, row in sorted(definitions.items()) if row[1] == 40 and sid not in {"papermap_losinoe", "papermap_komar_01"}])
    # 新年礼包（用户 2026-11-11 点名）
    connection.executemany(
        "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,1,?)",
        [(userid, uuid.uuid4().bytes, sid, now) for sid in NEW_YEAR_GIFTS])
    connection.execute("UPDATE accounts SET new_year_gift=1 WHERE userid=?", (userid,))
