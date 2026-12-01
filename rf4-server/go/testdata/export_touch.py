"""Build the nested modification ticks of every backpack template.

items.touch_element_deep refreshes every nested object's adhajflcpcd: the
client only replaces a rod's blank, a reel's gear or a lure's hook when its
own ticks advance, so a touched element must bump them all.
"""
import base64
import gzip
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, items

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())
factory = dict(pack["factory"], **json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes())))
lay = items.layouts()


def nested(fields, out, top=True):
    off = fields.get("_off", {})
    if not top and dtomodel.FIELD_TICKS in off:
        out.append(off[dtomodel.FIELD_TICKS][0])
    for value in fields.values():
        if isinstance(value, dict) and "type" in value:
            nested(value.get("fields") or {}, out, False)
        elif isinstance(value, dict) and "items" in value:
            for item in value["items"]:
                if isinstance(item, dict) and "type" in item:
                    nested(item.get("fields") or {}, out, False)


ticks = {}
for key, item in list(factory.items()) + [(base64.b64decode(t["raw"])[t["guid"]:t["guid"]+16].hex(), t)
                                          for bait in ("worm_01", "bloodworm") for t in pack["starter"][bait]]:
    raw = base64.b64decode(item["raw"])
    fields, end = dtomodel.decode_body(lay, int.from_bytes(raw[1:5], "little"), raw, 5)
    assert end == len(raw)
    out = []
    nested(fields, out)
    if out:
        ticks[key] = sorted(out)
print(len(ticks), "templates with nested objects")
(go / "touch_ticks.json.gz").write_bytes(gzip.compress(json.dumps(ticks, separators=(",", ":")).encode(), mtime=0))
