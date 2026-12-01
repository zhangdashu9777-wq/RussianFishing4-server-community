"""Run via tools/run_tests.py --child go/testdata/export_xp.py --scratch TEMP.

Reference catch XP breakdowns (price_weight mode, no drinks) and the scaled
level table from the baseline's experience module.
"""
import json
from pathlib import Path

from rf4server import drinkxp, experience, market
from rf4state import accounts, progression

rules = experience.load_rules()
uid = accounts.create("xp-export")
with progression.conn() as c:
    drink = drinkxp.status(c, uid)
prices = market._load_prices()
cases = []
rods = ["spin_10001_S60L", "tele_10012_tl16", "feeder_10048_FD390", "boatr_10213_012", ""]
n = 0
for place, rows in prices.items():
    for species, row in list(rows.items())[:4]:
        for grams in (1, 217, 1500, 4000, int(float(row.get("max_kg") or 5) * 1000)):
            rod = rods[n % len(rods)]
            premium, happy = n % 3 == 0, n % 4 == 0
            n += 1
            b = experience.calculate(species, max(1, grams), place=place,
                                     fishing_method=__import__("rf4state.skills", fromlist=["x"]).rod_fishing_style(rod),
                                     equipment_ids=(rod,) if rod else (), premium=premium,
                                     happy_hour=happy, drink_multiplier=drink["multiplier"], rules=rules)
            b["drink"] = drink
            cases.append(dict(species=species, grams=max(1, grams), place=place, rod=rod,
                              premium=premium, happy=happy, xp=b["xp"],
                              json=json.dumps(b, ensure_ascii=False, sort_keys=True)))
    if len(cases) > 400:
        break
# A fish caught in a map without its own price row falls back to the first map.
species = next(iter(next(iter(prices.values()))))
b = experience.calculate(species, 700, place="level_unknown_place", rules=rules)
b["drink"] = drink
cases.append(dict(species=species, grams=700, place="level_unknown_place", rod="", premium=False,
                  happy=False, xp=b["xp"], json=json.dumps(b, ensure_ascii=False, sort_keys=True)))
levels = [row["total_xp"] for row in rules["level_thresholds"]]
Path(__file__).with_name("xp.json").write_text(json.dumps(
    dict(levels=levels, cases=cases), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(len(cases), "cases")
