"""Build the workshop's part replacement data for rods and reels.

* layout: where each replaceable part's fields sit in a template, and the
  root strength and definition;
* defs: what a part model writes there (definition, kind, drag, engine,
  strength) with its workshop price;
* candidates: the inputs of items.part_alternatives (reel compatibility,
  custom parts, factory parts and the rod x blank variant definitions).

Every template's every part is checked: patching the recorded bytes must
reproduce items.apply_part_overrides exactly.
"""
import base64
import gzip
import json
from pathlib import Path
import sys
from unittest.mock import patch

patch("time.time", return_value=1793948400).start()  # as export_lure_hooks.py
root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import customparts, dtomodel, items
from rf4state import wear

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())
factory = dict(pack["factory"], **json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes())))
lay = items.layouts()
defs_all = items._load_defs()
PART_FIELDS = ("def", "kind", "guid", "cond", "cond2", "ticks", "filetime", "brake", "speed", "power")
NAMES = (dtomodel.FIELD_DEF, dtomodel.FIELD_KIND, dtomodel.FIELD_GUID, dtomodel.FIELD_CONDITION,
         dtomodel.FIELD_CONDITION2, dtomodel.FIELD_TICKS, dtomodel.FIELD_FILETIME, items.FRICBRAKE_FIELD,
         items.ENGINE_FIELD_SPEED, items.ENGINE_FIELD_POWER)
CLASSES = {4, 5, 7, 8, 9, 10, 34, 36, 52, 63, 81}


def part_value(sid):
    info = items.item_definition(sid)
    cls = int(info[1])
    brake = items.def_float(int(info[0]), 0) if cls == items.FRICBRAKE_CLASS else None
    engine = items.engine_spec(sid) if cls == items.ENGINE_CLASS else None
    custom = customparts.get(sid) is not None
    return [int(info[0]), int(info[2]), cls, brake, engine and engine["speed"], engine and engine["power"],
            items.strength_of(sid), items.part_price_cents(sid, cls),
            customparts.price_gold(sid) if custom else None, custom]


def patch_like_go(raw, layout, part, sid, host):
    """What Go writes for one override; None when the override is a no-op."""
    spec = layout["parts"].get(part)
    v = part_value(sid)
    if spec is None or spec["class"] != v[2]:
        return None
    b = bytearray(raw)
    put = lambda off, fmt, value: b.__setitem__(slice(off, off + struct.calcsize(fmt)), struct.pack(fmt, value)) if off >= 0 else None
    put(spec["def"], "<i", v[0])
    if spec["kind"] >= 0:
        sample = struct.unpack_from("<i", raw, spec["kind"])[0]
        put(spec["kind"], "<i", (v[1] & ~(items.KIND_FLAG_MASK | items.KIND_BROKEN_FLAG)) | (sample & items.KIND_FLAG_MASK))
    if v[2] == items.FRICBRAKE_CLASS and v[3] is not None:
        put(spec["brake"], "<f", v[3])
    if v[2] == items.ENGINE_CLASS and v[4]:
        put(spec["speed"], "<f", v[4])
        put(spec["power"], "<f", v[5])
    if v[2] in (items.GEAR_CLASS, items.BLANK_CLASS) and v[6]:
        put(layout["strength"], "<f", v[6])
    if v[2] == items.BLANK_CLASS:
        host_sid = items.def_index_map().get(struct.unpack_from("<i", raw, layout["def"])[0])
        rod = customparts.variant_rod(host_sid or "") or host_sid or ""
        target = (customparts.variant_sid(rod, sid) if rod else None) or rod
        if target and items.item_definition(target):
            put(layout["def"], "<i", int(items.item_definition(target)[0]))
    b[spec["guid"]:spec["guid"] + 16] = items._det_guid(host, f"override/{spec['name']}/{sid}")
    put(spec["cond"], "<f", 1.0)
    put(spec["cond2"], "<f", 1.0)
    put(spec["ticks"], "<q", items._now_ticks())
    put(spec["filetime"], "<q", items._now_filetime())
    return bytes(b)


import struct  # noqa: E402

layouts, checked, candidates_seen = {}, 0, set()
starters = [(base64.b64decode(t["raw"])[t["guid"]:t["guid"] + 16].hex(), t)
            for bait in ("worm_01", "bloodworm") for t in pack["starter"][bait]]
for key, item in list(factory.items()) + starters:
    raw = base64.b64decode(item["raw"])
    tid = int.from_bytes(raw[1:5], "little")
    if tid not in (items.ROD_TYPE, items.REEL_TYPE):
        continue
    fields, end = dtomodel.decode_body(lay, tid, raw, 5)
    off = fields["_off"]
    mapping = wear.ROD_FIELD_PARTS if tid == items.ROD_TYPE else wear.REEL_FIELD_PARTS
    by_class = items.part_field_classes(lay, tid)
    layout = {"strength": off.get(items.FIELD_STRENGTH, (-1,))[0], "def": off[dtomodel.FIELD_DEF][0], "parts": {}}
    for name, part in mapping.items():
        sub = fields.get(name)
        if not isinstance(sub, dict) or not isinstance(sub.get("fields"), dict) or name not in by_class:
            continue
        so = sub["fields"]["_off"]
        spec = {k: so.get(n, (-1,))[0] for k, n in zip(PART_FIELDS, NAMES)}
        spec.update(name=name, **{"class": by_class[name]})
        layout["parts"][part] = spec
    if not layout["parts"]:
        continue
    layouts[key] = layout
    host = raw[item["guid"]:item["guid"] + 16]
    for part, spec in layout["parts"].items():
        installed = items.def_index_map().get(struct.unpack_from("<i", raw, spec["def"])[0]) or ""
        cands = items.part_candidates(item["id"], spec["class"], installed)
        candidates_seen.update(cands)
        for sid in cands[:2]:
            want = items.apply_part_overrides(raw, {part: sid})
            got = patch_like_go(raw, layout, part, sid, host)
            assert (got or raw) == want, (key, part, sid)
            checked += 1

defs = {}
for sid, info in defs_all.items():
    if int(info[1]) in CLASSES:
        defs[sid] = part_value(sid)
compat = {reel: by_cat for reel, by_cat in items._compat_parts().items() if reel in factory}
custom = {str(c): customparts.by_class(c) for c in CLASSES} if customparts.block_ready() else {}
bom = {}
for key, item in list(factory.items()) + starters:
    if key in layouts:
        bom[item["id"]] = {str(p["class"]): p["sys"] for p in items._boms().get(item["id"]) or [] if p.get("sys")}
variants = {}
for key, item in list(factory.items()) + starters:
    if key not in layouts:
        continue
    for blank in custom.get(str(items.BLANK_CLASS), []):
        v = customparts.variant_sid(item["id"], blank)
        key = item["id"]
        if v and items.item_definition(v):
            variants.setdefault(key, {})[blank] = int(items.item_definition(v)[0])
print(len(layouts), "templates,", checked, "overrides checked,", len(defs), "part models")
(go / "part_swap.json.gz").write_bytes(gzip.compress(json.dumps(dict(
    layouts=layouts, defs=defs, compat=compat, custom=custom, bom=bom, variants=variants),
    separators=(",", ":"), ensure_ascii=False).encode(), mtime=0))

# Candidate lists to compare with Go.
every = dict(factory, **dict(starters))
cases = []
for key in sorted(layouts)[::37] + [k for k, _ in starters if k in layouts]:
    for part, spec in layouts[key]["parts"].items():
        raw = base64.b64decode(every[key]["raw"])
        installed = items.def_index_map().get(struct.unpack_from("<i", raw, spec["def"])[0]) or ""
        cases.append([every[key]["id"], key, part, installed,
                      items.part_candidates(every[key]["id"], spec["class"], installed)])
(go / "testdata" / "part_candidates.json").write_text(json.dumps(cases, indent=0) + "\n", encoding="utf-8")
print(len(cases), "candidate cases")
