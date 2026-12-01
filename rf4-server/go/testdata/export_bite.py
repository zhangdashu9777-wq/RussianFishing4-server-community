"""Run via tools/run_tests.py --child go/testdata/export_bite.py --scratch TEMP.

Reference 14/14 pushes from the baseline's random draw without a bait
context, then the handler's settlement grade and bitefish.rewrite_bite.
"""
import json
import random
from pathlib import Path

from rf4server import biterandom, bitefish, handlers, market
from rf4server.templates import Templates

h = handlers.Handlers(Templates())
raw = json.loads((Path(biterandom.CONFIG_PATH)).read_text("utf-8"))
places = [p for p, conf in raw["places"].items() if conf.get("species_weights")]
rod = bytes([1]) * 16
hook = bytes([2]) * 16
cases = []
for n, place in enumerate(places):
    for seed in (n * 7 + 1, n * 7 + 2, n * 7 + 3):
        cfg = biterandom.pick(place, rng=random.Random(seed))
        if cfg is None:
            continue
        grade = cfg.get("catch_fish_size") or cfg["fish_size"]
        grade = market.grade_code(place, cfg["species"], cfg["weight_g"]) or grade
        cfg = dict(cfg, fish_size=grade, catch_fish_size=grade)
        kind = (0, 1, 12, 5, 55)[seed % 5]
        fish = random.Random(seed).randbytes(16)
        factor = bitefish.rig_factor_for(kind)
        payload = bitefish.rewrite_bite(h._push_tpl, rod, cfg, fish, hook, None,
                                        distance=25.0, rig_factor=factor)
        assert payload != h._push_tpl
        cases.append(dict(place=place, seed=seed, kind=kind, fish=fish.hex(),
                          species=cfg["species"], weight=cfg["weight_g"],
                          tier=cfg["catch_fish_size"], payload=payload.hex()))
Path(__file__).with_name("bite.json").write_text(json.dumps(
    dict(rod=rod.hex(), hook=hook.hex(), cases=cases), indent=1) + "\n", encoding="utf-8")
print(len(cases), "cases")
