"""Build static rig type names and wear checks from the reference wire items."""
import base64
import gzip
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, items
from rf4state import wear

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())
factory = dict(pack["factory"], **json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes())))
lay = items.layouts()


def offsets(fields):
    """Start offsets of the condition, depreciation and kind fields, or -1."""
    off = fields.get("_off", {})
    return [off.get(name, (-1,))[0] for name in (wear.FIELD_COND, wear.FIELD_WEAR, wear.FIELD_KIND)]


def wear_layout(b):
    """Where wear.inject writes each part's condition in this element."""
    tid = int.from_bytes(b[1:5], "little")
    if tid not in (wear.NET_ROD, wear.NET_REEL, wear.NET_LURE, *wear.SELF_PART):
        return None
    fields, end = dtomodel.decode_body(lay, tid, b, 5)
    assert end == len(b)
    parts = [[part, *offsets(sub)] for part, sub in wear._parts_of_object(lay, tid, fields)]
    mode = {wear.NET_ROD: "rod", wear.NET_REEL: "reel"}.get(tid, "")
    # Breaking compares the element's own strength (kg) and, for a lure,
    # each mounted hook slot's nominal strength.
    hooks = [[h["slot"], h["kg"]] for h in items.lure_hooks_in_element(b)]
    return dict(mode=mode, root=offsets(fields), parts=parts,
                strength=wear.element_strength(b) or 0, hooks=hooks)


parts, layouts = {}, {}
for key, item in list(factory.items()) + [(base64.b64decode(t["raw"])[t["guid"]:t["guid"]+16].hex(), t)
                                          for t in pack["starter"]["worm_01"]]:
    raw = base64.b64decode(item["raw"])
    names = wear.parts_in_element(raw)
    if names:
        parts[key] = names
    spec = wear_layout(raw)
    if spec and (spec["parts"] or spec["mode"]):
        layouts[key] = spec
data = dict(types=json.loads((root/"data/rig_mounts.json").read_bytes())["types"],
            limits={part:cap / wear.wear_factor(part) for part,cap in wear.LIMITS.items() if cap}, parts=parts,
            wear=layouts)
(go/"rig_parts.json.gz").write_bytes(gzip.compress(json.dumps(data,separators=(',',':')).encode(),mtime=0))
