"""清空资格任务进度（用户要求重置测试账号/全服资格积累时使用）。

默认删除三张表里与资格有关的数据：

- ``qualification_jig_catches``：所有条件进度行；
- ``qualification_badges``：已完成的阶段徽章；
- ``profile_awards`` / ``inventory`` 里的 ``qual_*``：资格类杯与总杯
  （``--keep-cups`` 可保留）。

只动资格相关数据，不碰渔获、经验、技能、钱包或其它奖励。先用 dry-run
看统计，再加 ``--apply``：

    python -X utf8 tools/reset_qualifications.py
    python -X utf8 tools/reset_qualifications.py --apply
    python -X utf8 tools/reset_qualifications.py --apply --keep-cups
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(ROOT / "data" / "accounts.db"))
    parser.add_argument("--apply", action="store_true", help="真正写入")
    parser.add_argument("--keep-cups", action="store_true",
                        help="保留已发放的资格类杯/总杯")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db, timeout=15)
    try:
        stats = {}
        for table in ("qualification_jig_catches", "qualification_badges"):
            if _table_exists(conn, table):
                stats[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if not args.keep_cups:
            for table in ("profile_awards", "inventory"):
                if _table_exists(conn, table):
                    stats[table + ".qual"] = conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE item_id LIKE 'qual\\_%' ESCAPE '\\'"
                    ).fetchone()[0]
        print(("已写入" if args.apply else "仅统计（未写入）") + "：" +
              "，".join(f"{k}={v}" for k, v in stats.items()))
        if not args.apply:
            return 0
        with conn:
            for table in ("qualification_jig_catches", "qualification_badges"):
                if _table_exists(conn, table):
                    conn.execute(f"DELETE FROM {table}")
            if not args.keep_cups:
                for table in ("profile_awards", "inventory"):
                    if _table_exists(conn, table):
                        conn.execute(
                            f"DELETE FROM {table} WHERE item_id LIKE 'qual\\_%' ESCAPE '\\'")
        print("资格进度已清空。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
