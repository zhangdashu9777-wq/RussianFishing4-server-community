"""逐条检查资格任务在当前服务端数据下是否可以完成（离线审计）。

不启动游戏、不连接账号库：只读 qualification_defs.json、bite_random.json、
lures.csv、baits.csv、物品定义。输出每条条件的候选数量与问题清单。

    python -X utf8 tools/audit_qualifications.py
    python -X utf8 tools/audit_qualifications.py --all    # 列出全部 168 条
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rf4server import items, playerrecords  # noqa: E402
from rf4state import baitkinds, qualificationawards  # noqa: E402

DATA = ROOT / "data"


def _load(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _rod_candidates():
    """(竿类型, 力量标签) -> [systemId]。"""
    out: dict[tuple[int, int], list[str]] = {}
    normal_rods = 0
    for system_id, (index, item_class, kind) in items._load_defs().items():
        if item_class != 3:
            continue
        try:
            rod_type = playerrecords.casting_equipment_types(system_id, None)[0]
        except Exception:  # noqa: BLE001
            continue
        normal_rods += 1
        out.setdefault((rod_type, items.rod_power(system_id) or 0), []).append(system_id)
    return out, normal_rods


def _fish_pools():
    """地图 -> 可出的鱼种集合。"""
    raw = _load("bite_random.json")
    pools = {}
    for place, conf in (raw.get("places") or {}).items():
        weights = (conf or {}).get("species_weights") or {}
        pools[place] = {sid for sid in weights if sid != "_note"}
    legacy = _load("bite_fish.json") if (DATA / "bite_fish.json").exists() else {}
    for place, conf in (legacy.get("places") or {}).items():
        species = {row.get("species") for row in (conf.get("fish") or [])}
        pools.setdefault(place, set()).update(s for s in species if s)
    return pools


def audit(show_all: bool) -> int:
    rods, rod_total = _rod_candidates()
    pools = _fish_pools()
    all_species = set().union(*pools.values()) if pools else set()
    problems = []
    total = 0
    print(f"鱼竿 {rod_total} 根，地图 {len(pools)} 个，可出鱼种 {len(all_species)} 种\n")
    for category in qualificationawards._catalogue():
        qid = category["id"]
        for stage_number, stage in enumerate(
                qualificationawards._all_stages()[qid], 1):
            for rule in stage:
                total += 1
                cond = rule["cahhdnicmbn"]
                issues = []
                notes = []
                allowed = qualificationawards._ALLOWED_ROD_TYPES.get(qid) or frozenset()
                rod_types = set(rule["kmhbdgfcbfd"] or allowed)
                powers = set(rule["bpcdghohdlf"] or ())
                if qid == 3:
                    rod_pool = [key for key in rods if (not powers or key[1] in powers)]
                else:
                    rod_pool = [key for key in rods
                                if (not rod_types or key[0] in rod_types)
                                and (not powers or key[1] in powers)]
                if not rod_pool:
                    issues.append("没有满足竿型/力量标签的鱼竿")
                # 鱼种
                wanted = [s.replace(".", "_") for s in (rule["okjbdjjgihe"] or ())]
                for species in wanted:
                    if species not in {s.replace(".", "_") for s in all_species}:
                        alt = species.replace("_", ".")
                        if alt not in all_species:
                            issues.append(f"鱼种 {species} 不在任何地图的出鱼池")
                # 水域
                for place in rule["kpibcoeckpk"] or ():
                    if place not in pools:
                        issues.append(f"水域 {place} 没有发鱼配置")
                if wanted and rule["kpibcoeckpk"]:
                    reachable = False
                    for place in rule["kpibcoeckpk"]:
                        pool = {s.replace(".", "_") for s in pools.get(place, set())}
                        if all(species in pool for species in wanted):
                            reachable = True
                            break
                    if not reachable:
                        issues.append("鱼种在水域限制内出不了（该图池里没有全部目标鱼）")
                # 饵
                named = rule["ogdmdeepomp"] or ()
                for bait in named:
                    if not (baitkinds.has_bait(bait) or baitkinds.has_lure(bait)):
                        issues.append(f"点名鱼饵 {bait} 不在物品目录")
                kinds = set(rule["miodejimbap"] or ())
                types = set(rule["imppbceanki"] or ())
                low, high = rule["adfoflagmpf"], rule["dggdjkodemm"]
                lure_pool = []
                for sid in baitkinds.all_lures():
                    matched = baitkinds.lure_types(sid)
                    if types and not (matched & types):
                        continue
                    length = baitkinds.lure_length_mm(sid)
                    if 0 < low < 3.0e38 and length is not None and length < low:
                        continue
                    if 0 < high < 3.0e38 and length is not None and length > high * 10:
                        continue
                    lure_pool.append(sid)
                bait_pool = [sid for sid in baitkinds.all_baits()
                             if not kinds or (baitkinds.bait_kinds(sid) & kinds)]
                if types and not lure_pool:
                    issues.append("没有满足类型/长度的拟饵")
                if kinds and not bait_pool:
                    issues.append("没有满足类别的鱼饵")
                if named and not any(baitkinds.has_bait(b) or baitkinds.has_lure(b)
                                     for b in named):
                    issues.append("点名鱼饵全部缺失")
                # 计数维度需要的样本数
                target = rule["ljnnpokapig"]
                mode = int(rule["kecjbbmcegl"])
                if mode == 1:
                    samples = len(baitkinds.all_lures()) + len(baitkinds.all_baits())
                    if kinds:
                        samples = len(bait_pool)
                    elif types:
                        samples = len(lure_pool)
                    if samples < target:
                        issues.append(f"不同饵只有 {samples} 种，目标 {target}")
                    notes.append(f"不同饵 {samples}/{target}")
                elif mode == 2:
                    available = set()
                    for sid in lure_pool:
                        available |= (baitkinds.lure_types(sid) & types) if types else baitkinds.lure_types(sid)
                    if len(available) < target:
                        issues.append(f"拟饵类型只有 {len(available)} 种，目标 {target}")
                    notes.append(f"拟饵类型 {len(available)}/{target}")
                elif mode == 3:
                    samples = len(bait_pool)
                    if samples < target:
                        issues.append(f"颗粒/味道只有 {samples} 种，目标 {target}")
                    notes.append(f"颗粒饵 {samples}/{target}")
                elif mode == 5:
                    rigs = rule["aijfabckckk"] or ()
                    if len(rigs) < target:
                        issues.append(f"钓组类型只有 {len(rigs)} 种，目标 {target}")
                    notes.append(f"钓组 {len(rigs)}/{target}")
                elif mode == 4 and rule["okjbdjjgihe"]:
                    # “钓获每种 X”：条件写死的鱼种数必须够目标。
                    if len(rule["okjbdjjgihe"]) < target:
                        issues.append(f"指定鱼种只有 {len(rule['okjbdjjgihe'])} 种，目标 {target}")
                    notes.append(f"指定鱼种 {len(rule['okjbdjjgihe'])}/{target}")
                # 稀有度/经验只记录，不判死
                if rule["lpijominkpi"]:
                    notes.append(f"稀有度 {rule['lpijominkpi']}")
                if rule["fhhfilahffi"]:
                    notes.append(f"经验 ≥{rule['fhhfilahffi']}")
                # 没有运行时数据的字段
                ignored = [name for name in (
                    "ejpaclaplhg", "nfgfflpb", "bajehibbpok", "ifjkeifehfm",
                    "kgdcbmmmana", "nhceminnkcd", "pnjgebkoipk") if rule.get(name)]
                if ignored:
                    notes.append("忽略 " + ",".join(ignored))
                status = "FAIL" if issues else "OK"
                if issues:
                    problems.append((cond, issues))
                if show_all or issues:
                    print(f"{status:4} q{qid} s{stage_number} c{cond:4} "
                          f"目标{target:2} mode{mode} {' / '.join(notes)}")
                    for issue in issues:
                        print("     -", issue)
    print(f"\n共 {total} 条条件，{len(problems)} 条有阻塞问题")
    return 1 if problems else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="列出全部条件")
    args = parser.parse_args()
    raise SystemExit(audit(args.all))
