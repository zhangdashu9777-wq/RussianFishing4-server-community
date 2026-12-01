"""本地账号管理：list / create / rename / level。"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4state import accounts


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    c = sub.add_parser("create")
    c.add_argument("name")
    c.add_argument("--level", type=int, default=2)
    r = sub.add_parser("rename")
    r.add_argument("userid", type=int)
    r.add_argument("name")
    lv = sub.add_parser("level")
    lv.add_argument("userid", type=int)
    lv.add_argument("level", type=int)
    a = ap.parse_args()

    if a.cmd == "list":
        for row in accounts.list_accounts():
            print(f"{row['userid']:>8}  L{row['level']:<2}  {row['name']:<24} money={row['money']}")
    elif a.cmd == "create":
        print("userid =", accounts.create(a.name, level=a.level))
    elif a.cmd == "rename":
        accounts.rename(a.userid, a.name)
        print("ok")
    elif a.cmd == "level":
        accounts.set_level(a.userid, a.level)
        print("ok")


if __name__ == "__main__":
    main()
