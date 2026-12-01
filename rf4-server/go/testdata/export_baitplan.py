"""Run via tools/run_tests.py --child go/testdata/export_baitplan.py --scratch TEMP.

Reference baitplan: the weekly batch of one period and generated pick cases
(map, rig style, baits, depths, animation and the per-cast draws), each
drawn with its own seeded random.Random.
"""
import json
import random
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rf4server import baitplan

NOW = 1793948400
cat = baitplan.catalog()
plan = baitplan.build_plan(cat, baitplan.period_for(NOW))
fish = {sid: dict(baits=[b["name"] for b in f["baits"]], flavours=[b["name"] for b in f["flavours"]],
                  lures=[l["family_id"] for l in f["lures"]], star=(f["star_bait"] or {}).get("system_id") or "")
        for sid, f in plan["fish"].items()}

gen = random.Random(20261127)
places = sorted(cat["maps"])
lure_ids = sorted(cat["lure_items"])
bait_ids = sorted(set(cat["bait_items"]) | set(cat["flavour_by_item"]))
family_items = {}
for sid, item in cat["lure_items"].items():
    family_items.setdefault(item.get("family_id"), []).append(sid)
name_items = {}
for sid, item in cat["bait_items"].items():
    name_items.setdefault(item.get("name_zh"), []).append(sid)


def food_for(place, cls):
    species = [s for s in cat["maps"][place]["fish"] if s in plan["fish"]]
    if species and gen.random() < 0.7:
        info = plan["fish"][gen.choice(species)]
        if cls == 17 and info["lures"]:
            items = family_items.get(gen.choice(info["lures"])["family_id"]) or lure_ids
            return gen.choice(sorted(items))
        if cls == 27:
            pool = [sid for b in info["baits"] for sid in b["system_ids"]] + \
                   [sid for b in info["flavours"] for sid in b["system_ids"]]
            if pool:
                return gen.choice(pool)
    return gen.choice(lure_ids if cls == 17 else bait_ids)


cases = []
for n in range(120):
    place = gen.choice(places)
    sea = cat["maps"][place].get("is_sea")
    rig = gen.choice([50, 52] if sea and gen.random() < 0.8 else [1, 3, 12, 14, 6, 9, 50])
    style = baitplan.style(rig)
    cls = 17 if style in ("路亚", "海图") and gen.random() < 0.85 else 27
    foods = []
    for k in range(gen.choice([1, 1, 2])):
        hook = bytes([n % 250 + 1, k + 1]) * 8
        slot = 300 if k == 0 else 1002
        foods.append({"id": food_for(place, cls), "guid": bytes([k + 7]) * 16, "slot": slot, "cls": cls,
                      "arm": 0 if slot == 300 else 1, "hook_slot": 250 if slot == 300 else 1001, "hook_guid": hook})
    maybe = lambda value: value if gen.random() < 0.8 else None
    ctx = {"rig_type": rig, "mount": gen.choice([0, 1]), "foods": foods,
           "main": next((f for f in foods if f["slot"] == 300), None),
           "depth_m": maybe(round(gen.uniform(0.5, 30), 2)), "bait_depth_m": maybe(round(gen.uniform(0, 60), 2)),
           "animation": maybe(gen.choice([0, 0x400, 0x4400, 0x20, 0x800, 65536, 4194304, 128, 0x80000])),
           "lure_animation": maybe(gen.choice([0, 0x400, 0x20, 0x100])),
           "sea_interface_ok": gen.random() < 0.3, "no_action_ok": gen.random() < 0.3,
           "bobber_depth_m": maybe(round(gen.uniform(0.2, 6), 2))}
    seed = gen.randrange(1 << 40)
    with patch.object(baitplan, "load_plan", lambda now=None: plan):
        result = baitplan.pick(place, ctx, rng=random.Random(seed), now=NOW)
    caught = result.get("caught_food")
    out = {"species": result.get("species") or "", "caught": foods.index(caught) if caught else -1,
           "penalty": float(result.get("weight_penalty") or 1.0), "delay": float(result.get("bite_delay_s") or 0.0),
           "star": bool(result.get("on_star_bait")), "wait_depth": bool(result.get("wait_depth")),
           "wait_action": bool(result.get("wait_action")), "observe": bool(result.get("observe")),
           "need": result.get("lure_need") or "", "weights": [[k, v] for k, v in (result.get("weights") or {}).items()]}
    jctx = dict(ctx, foods=[dict(f, guid=f["guid"].hex(), hook_guid=f["hook_guid"].hex()) for f in foods], main=None)
    cases.append({"place": place, "seed": seed, "context": jctx, "result": out})
Path(__file__).with_name("baitplan.json").write_text(json.dumps(
    {"now": NOW, "fish": fish, "cases": cases}, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
print(sum(1 for c in cases if c["result"]["species"]), "of", len(cases), "cases bite")
