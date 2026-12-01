"""把旧的资格进度行迁移到“按任务描述”的去重键。

旧实现只有“按鱼种”特判，其余条件都按鱼 GUID 计数，于是“用 N 种不同的
拟饵/鱼饵”用同一只饵钓 N 条就算完成。这个工具把 ``qualification_jig_catches``
里计数维度为 1/2/3/5 的旧行按渔获记录里的真实鱼饵与钓组重新生成 match_key：

    python -X utf8 tools/repair_qualification_match_keys.py            # 只统计
    python -X utf8 tools/repair_qualification_match_keys.py --apply    # 写入

默认是 dry-run。迁移只改资格进度表里的 ``match_key``，不动渔获、经验、
奖励账本或背包；重复运行不会产生额外变化。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rf4state import qualificationawards  # noqa: E402

MODES = {
    qualificationawards._COUNT_BAIT,
    qualificationawards._COUNT_LURE_TYPE,
    qualificationawards._COUNT_FLAVOR,
    qualificationawards._COUNT_RIG,
}


def _rules() -> dict[int, dict]:
    return {rule["cahhdnicmbn"]: rule
            for stages in qualificationawards._all_stages().values()
            for stage in stages for rule in stage}


def repair(db_path: Path, *, apply: bool, userid: int | None) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rules = _rules()
    stats = {"scanned": 0, "kept": 0, "renamed": 0, "dropped": 0, "conflict": 0}
    # dry-run 不写库，用内存集合模拟已被占用的新键，避免统计高估。
    reserved: set[tuple[int, int, str]] = set()
    try:
        query = """SELECT j.userid,j.condition_id,j.match_key,j.guid,j.rig_type,
                          h.species,h.weight_g,h.grade,h.place,h.bait,h.rarity,h.xp
                   FROM qualification_jig_catches j
                   LEFT JOIN catch_history h
                     ON h.userid=j.userid AND h.guid=j.guid"""
        params: tuple = ()
        if userid is not None:
            query += " WHERE j.userid=?"
            params = (userid,)
        rows = conn.execute(query, params).fetchall()
        for row in rows:
            rule = rules.get(int(row["condition_id"]))
            if rule is None or int(rule["kecjbbmcegl"]) not in MODES:
                continue
            stats["scanned"] += 1
            if row["species"] is None:
                continue
            fish = {"species": row["species"], "weight_g": row["weight_g"],
                    "bait": row["bait"], "rarity": row["rarity"], "xp": row["xp"],
                    "grade": row["grade"], "place": row["place"]}
            # 迁移只保留按当前描述仍能通过条件过滤的鱼（例如颗粒饵条件
            # 里的蚯蚓会被剔除）。历史行没有竿力量标签，rod_strict=False
            # 避免把轻/超轻的旧进度全部判死。
            if not qualificationawards._matches(rule, fish, row["rig_type"],
                                                rod_strict=False):
                stats["dropped"] += 1
                if apply:
                    conn.execute("DELETE FROM qualification_jig_catches "
                                 "WHERE userid=? AND condition_id=? AND match_key=?",
                                 (row["userid"], row["condition_id"], row["match_key"]))
                continue
            key = qualificationawards._match_key(rule, fish, row["rig_type"],
                                                bytes(row["guid"]))
            if key is None:
                stats["dropped"] += 1
                if apply:
                    conn.execute("DELETE FROM qualification_jig_catches "
                                 "WHERE userid=? AND condition_id=? AND match_key=?",
                                 (row["userid"], row["condition_id"], row["match_key"]))
                continue
            if key == row["match_key"]:
                stats["kept"] += 1
                continue
            exists = conn.execute(
                "SELECT 1 FROM qualification_jig_catches "
                "WHERE userid=? AND condition_id=? AND match_key=?",
                (row["userid"], row["condition_id"], key)).fetchone()
            slot = (int(row["userid"]), int(row["condition_id"]), key)
            if exists or slot in reserved:
                stats["conflict"] += 1
                if apply:
                    conn.execute("DELETE FROM qualification_jig_catches "
                                 "WHERE userid=? AND condition_id=? AND match_key=?",
                                 (row["userid"], row["condition_id"], row["match_key"]))
                continue
            stats["renamed"] += 1
            reserved.add(slot)
            if apply:
                conn.execute("UPDATE qualification_jig_catches SET match_key=? "
                             "WHERE userid=? AND condition_id=? AND match_key=?",
                             (key, row["userid"], row["condition_id"], row["match_key"]))
        if apply:
            conn.commit()
    finally:
        conn.close()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(ROOT / "data" / "accounts.db"))
    parser.add_argument("--userid", type=int)
    parser.add_argument("--apply", action="store_true",
                        help="真正写入；不加时只统计")
    args = parser.parse_args()
    stats = repair(Path(args.db), apply=args.apply, userid=args.userid)
    print(("已写入" if args.apply else "仅统计（未写入）") + "：" +
          "，".join(f"{key}={value}" for key, value in stats.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
