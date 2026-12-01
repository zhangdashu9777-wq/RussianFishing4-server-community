"""Run via tools/run_tests.py --child go/testdata/export_skill_bonus.py --scratch TEMP.

Export the four fishing categories' skill tables (go/skill_bonus.json) and
reference skills.fishing_skill_bonus on random progress, points, rods, reels
and rig types (testdata/skill_bonus_cases.json).
"""
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rf4state import accounts, skills as sk

go = Path(__file__).resolve().parents[1]


def tuples(table):
    return {str(k): list(v) if isinstance(v, (tuple, list)) else [v] for k, v in table.items()}


def rig_table(table):
    return {str(rig): {kind: (list(v) if isinstance(v, (tuple, list)) else [v]) for kind, v in skills.items()}
            for rig, skills in table.items()}


cats = {
    "float": dict(category=sk.FLOAT_CATEGORY, caps=sk.FLOAT_SKILL_MAX_LEVEL, prefixes=sorted(sk.FLOAT_ROD_PREFIXES),
                  rigTypes=sorted(sk.FLOAT_RIG_TYPES), rods=tuples(sk.FLOAT_ROD_SKILLS), reels={"spin": [sk.SPINNING_REEL_SKILL]},
                  rigs=rig_table(sk.FLOAT_RIG_SKILLS), control=None, castPer=sk.FLOAT_CAST_PER_LEVEL,
                  controlPer=sk.FLOAT_CONTROL_PER_LEVEL, techPer=sk.FLOAT_TECH_RARE_PER_LEVEL,
                  catchPer=sk.FLOAT_CATCH_PER_LEVEL, rigCastPer=None),
    "spin": dict(category=sk.SPIN_CATEGORY, caps=sk.SPIN_SKILL_MAX_LEVEL, prefixes=sorted(sk.SPIN_ROD_PREFIXES),
                 rigTypes=sorted(sk.SPIN_RIG_TYPES), rods=tuples(sk.SPIN_ROD_SKILLS), reels=tuples(sk.SPIN_REEL_SKILLS),
                 rigs=rig_table(sk.SPIN_RIG_SKILLS), control=None, castPer=sk.SPIN_CAST_PER_LEVEL,
                 controlPer=sk.SPIN_CONTROL_PER_LEVEL, techPer=sk.SPIN_TECH_RARE_PER_LEVEL,
                 catchPer=sk.SPIN_CATCH_PER_LEVEL, rigCastPer=None),
    "bottom": dict(category=sk.BOTTOM_CATEGORY, caps=sk.BOTTOM_SKILL_MAX_LEVEL, prefixes=sorted(sk.BOTTOM_ROD_PREFIXES),
                   rigTypes=sorted(sk.BOTTOM_RIG_TYPES), rods=tuples(sk.BOTTOM_ROD_SKILLS), reels=tuples(sk.BOTTOM_REEL_SKILLS),
                   rigs=rig_table(sk.BOTTOM_RIG_SKILLS), control=sorted(sk.BOTTOM_CONTROL_SKILLS),
                   castPer=sk.BOTTOM_CAST_PER_LEVEL, controlPer=sk.BOTTOM_CONTROL_PER_LEVEL,
                   techPer=sk.BOTTOM_TECH_RARE_PER_LEVEL, catchPer=sk.BOTTOM_CATCH_PER_LEVEL,
                   rigCastPer=sk.BOTTOM_RIG_CAST_PER_LEVEL),
    "sea": dict(category=sk.SEA_CATEGORY, caps=sk.SEA_SKILL_MAX_LEVEL, prefixes=sorted(sk.SEA_ROD_PREFIXES),
                rigTypes=sorted(sk.SEA_RIG_TYPES), rods=tuples(sk.SEA_ROD_SKILLS), reels=tuples(sk.SEA_REEL_SKILLS),
                rigs=rig_table(sk.SEA_RIG_SKILLS), control=None, castPer=sk.SEA_CAST_PER_LEVEL,
                controlPer=sk.SEA_CONTROL_PER_LEVEL, techPer=sk.SEA_TECH_RARE_PER_LEVEL,
                catchPer=sk.SEA_CATCH_PER_LEVEL, rigCastPer=None),
}
for c in cats.values():
    c["caps"] = {str(k): v for k, v in c["caps"].items()}
table = dict(styles=cats, sizeFrom=sk.SIZE_FROM, sizeUntil=sk.SIZE_UNTIL, sizePer=sk.SIZE_PER_POINT,
             sizeMax=sk.SIZE_MAX, rareFrom=sk.RARE_FROM, rarePer=sk.RARE_PER_POINT, rareMax=sk.RARE_MAX,
             rareGain=sk.RARE_WEIGHT_GAIN, defaultProgress=sk.DEFAULT_PROGRESS)
(go / "skill_bonus.json").write_text(json.dumps(table, indent=1) + "\n", encoding="utf-8")

gen = random.Random(1127)
rods = ["tele_1", "bolo_2", "match_3", "spin_4", "cast_5", "jerk_6", "feeder_7", "picker_8", "carp_9",
        "spod_1", "mark_2", "pilkr_3", "boatr_4", "odd_5", ""]
reels = ["spin_1", "conv_2", "bcr_3", "bclp_4", "odd_5", ""]
rig_types = sorted({r for c in cats.values() for r in c["rigTypes"]} | {0, 33, 99})
uid = accounts.create("skillbonus", level=1)
cases = []
for n in range(150):
    progress = {c["category"]: round(gen.uniform(0, 200), 3) for c in cats.values()}
    points = {}
    for c in cats.values():
        for skill in c["caps"]:
            if gen.random() < 0.5:
                points[(c["category"], int(skill))] = gen.randint(0, 9)
    with sk.conn() as db:
        db.execute("DELETE FROM skill_points WHERE userid=?", (uid,))
        db.execute("DELETE FROM skill_state WHERE userid=?", (uid,))
        for cat, value in progress.items():
            db.execute("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)", (uid, cat, value))
        for (cat, skill), value in points.items():
            db.execute("INSERT INTO skill_points(userid,category,skill,points) VALUES(?,?,?,?)", (uid, cat, skill, value))
    rod, reel, rig = gen.choice(rods), gen.choice(reels), gen.choice(rig_types)
    bonus = sk.fishing_skill_bonus(uid, rig, rod or None, reel or None)
    out = None if bonus is None else {k: bonus[k] for k in ("size_mult", "catch_mult", "star_bonus",
                                                           "rare_weight_mult", "strength_mult", "cast_mult", "categories")}
    cases.append(dict(progress={str(k): v for k, v in progress.items()},
                      points=[[c, s, v] for (c, s), v in points.items()], rod=rod, reel=reel, rig=rig, bonus=out))
(go / "testdata" / "skill_bonus_cases.json").write_text(json.dumps(cases, indent=0) + "\n", encoding="utf-8")
print(sum(1 for c in cases if c["bonus"]), "of", len(cases), "cases have a bonus")
