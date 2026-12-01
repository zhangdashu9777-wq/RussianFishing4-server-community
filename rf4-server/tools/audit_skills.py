"""核对技能页数据：客户端模板（5/1）与服务端配置的逐项对照。

只读静态数据（`data/templates/full.json` 的 5/1 模板、中文本地化表、
`rf4state.skills` 的上限配置），不读也不写玩家数据库。

输出 markdown 报告，列出：

* 11 个大类的名称、进度上限、子技能数量；
* 每个子技能的中文名、解锁阈值（客户端 `dlmaaeecbci`）、客户端等级上限
  （`dgpphdckegl`）、服务端加点上限（`rf4state.skills.max_level`）；
* 服务端上限与客户端上限不一致的项（客户端会先卡在较小值）；
* 官服模板里的 `nlhmndaggei`（同一能力的多装备类型分组，下发时已清 0）。

用法：
    python tools/audit_skills.py            # 打印摘要
    python tools/audit_skills.py --md 路径  # 同时写 markdown 报告
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import dtomodel  # noqa: E402
from rf4state import skills  # noqa: E402

LOC_PATH = os.path.join(os.path.dirname(ROOT), "gj", "loc", "zh_CN.txt")
TPL_PATH = os.path.join(ROOT, "data", "templates", "full.json")


def load_names() -> dict[str, str]:
    """systemId -> 中文名（客户端本地化表）。"""
    try:
        raw = json.load(io.open(LOC_PATH, encoding="utf-8-sig"))
    except OSError:
        return {}
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return {}
    return {k: (v.get("name") or "") for k, v in items.items()
            if isinstance(v, dict)}


def load_template() -> dict:
    raw = json.load(open(TPL_PATH, encoding="utf-8"))
    payload = bytes.fromhex(raw["templates"]["5/1"]["payload"])
    fields, _end = dtomodel.decode_body(dtomodel.Layouts(), 311, payload, 5)
    return fields


def category_rows(fields: dict, names: dict[str, str]) -> list[dict]:
    rows = []
    for category in fields["fmnfmoeopif"]["items"]:
        cf = category["fields"]
        cid = int(cf.get("ndnngghaelp") or 0)
        subs = []
        for sub in cf["hfahneklkcp"]["items"]:
            sf = sub["fields"]
            sid = int(sf.get("iiijkdapekg") or 0)
            server_cap = skills.max_level(cid, sid)
            subs.append({
                "id": sid,
                "name": names.get("ability_%d" % sid, ""),
                "threshold": float(sf.get("dlmaaeecbci") or 0.0),
                "client_cap": int(sf.get("dgpphdckegl") or 0),
                "server_cap": None if server_cap is None else int(server_cap),
                "group": int(sf.get("nlhmndaggei") or 0),
                # 官服模板里解锁状态（进度 0 下的基线，仅作参考）
                "template_unlocked": bool(sf.get("amfiahegdje")),
            })
        rows.append({
            "id": cid,
            "name": names.get("skill_%d" % cid, ""),
            "max_progress": skills.max_progress(cid),
            "template_progress": float(cf.get("ggflehiachl") or 0.0),
            "subs": subs,
        })
    return rows


def report(rows: list[dict]) -> str:
    out = []
    out.append("# 技能数据核对（客户端 5/1 模板 vs 服务端配置）\n")
    out.append("## 当前口径（2026-11-11 用户确认）\n")
    out.append("- 大类 1 浮子钓鱼 / 2 纺车钓法 / 3 水底钓鱼 / 11 海洋钓鱼："
               "服务端按客户端模板的 3/5/7 级封顶，纯解锁项（cap=0）不可加点，"
               "与 `FLOAT/SPIN/BOTTOM/SEA_SKILL_MAX_LEVEL` 完全一致；")
    out.append("- 大类 4 捕获鱼饵 / 5 技术技能 / 6 烹调术 / 7 配置诱饵 / "
               "8 制作拟饵 / 9 制作辅助用品 / 10 未知名：**服务端不限制等级**"
               "（`max_level` 返回 `None`），只受闲余点数和账号预算约束；"
               "客户端等级环仍按模板 `dgpphdckegl` 显示，超过节点数后数字照常"
               "增长、环不再增长；")
    out.append("- 下发技能树时 `nlhmndaggei` 统一清 0，技能页「存入点」= "
               "各子技能实际投入之和（`rf4server/skills.py::_apply_category`）；")
    out.append("- 大类 9（子技能 id 1~18）与大类 10（901~904）没有本地化名称，"
               "客户端可能不显示，暂不处理。\n")
    out.append("| 大类 | 名称 | 进度上限 | 子技能 | 客户端 cap | 服务端上限 | "
               "上限不一致 | 官服分组 |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        client_caps = sorted({s["client_cap"] for s in row["subs"]})
        server_caps = sorted({s["server_cap"] for s in row["subs"]},
                             key=lambda v: (v is not None, v or 0))
        mism = sum(1 for s in row["subs"] if s["server_cap"] is not None
                   and s["client_cap"] != s["server_cap"])
        groups = sorted({s["group"] for s in row["subs"] if s["group"] > 0})
        out.append("| %s | %s | %g%% | %d | %s | %s | %d | %s |" % (
            row["id"], row["name"] or "?", row["max_progress"], len(row["subs"]),
            client_caps, ["无限制" if v is None else v for v in server_caps],
            mism, groups or "-"))
    out.append("")
    out.append("## 明细\n")
    for row in rows:
        out.append("### 大类 %s：%s（进度上限 %g%%）\n" % (
            row["id"], row["name"] or "?", row["max_progress"]))
        out.append("| 子技能 | 名称 | 解锁阈值 | 客户端 cap | 服务端上限 | "
                   "官服分组 | 备注 |")
        out.append("| --- | --- | --- | --- | --- | --- | --- |")
        for sub in row["subs"]:
            notes = []
            if sub["server_cap"] is None:
                notes.append("服务端无限制")
            elif sub["client_cap"] != sub["server_cap"]:
                notes.append("上限不一致")
            if sub["client_cap"] == 0:
                notes.append("客户端纯解锁项")
            if not sub["name"]:
                notes.append("无本地化名")
            out.append("| %s | %s | %g%% | %s | %s | %s | %s |" % (
                sub["id"], sub["name"] or "?", sub["threshold"],
                sub["client_cap"],
                "无限制" if sub["server_cap"] is None else sub["server_cap"],
                sub["group"] or "-", "、".join(notes) or ""))
        out.append("")
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--md", help="把完整报告写入这个路径")
    args = parser.parse_args()

    names = load_names()
    rows = category_rows(load_template(), names)
    text = report(rows)
    if args.md:
        with io.open(args.md, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print("已写入", args.md)

    for row in rows:
        client_caps = sorted({s["client_cap"] for s in row["subs"]})
        server_caps = sorted({s["server_cap"] for s in row["subs"]},
                             key=lambda v: (v is not None, v or 0))
        mism = sum(1 for s in row["subs"] if s["server_cap"] is not None
                   and s["client_cap"] != s["server_cap"])
        print("大类 %-2s %-7s 进度上限 %6g%%  子技能 %2d  客户端cap %-14s "
              "服务端 %-16s 不一致 %d" % (
                  row["id"], row["name"] or "?", row["max_progress"],
                  len(row["subs"]), client_caps,
                  ["无限制" if v is None else v for v in server_caps], mism))


if __name__ == "__main__":
    main()
