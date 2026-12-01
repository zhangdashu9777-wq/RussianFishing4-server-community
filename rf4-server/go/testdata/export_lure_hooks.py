"""Build lure hook-slot spans and nested hook elements for 15/1 and 15/2.

Each owned lure template keeps its factory hooks at fixed byte spans. A saved
lure_hooks row replaces a span with the mounted hook's nested element (owner =
the lure) or with the null array item of an emptied slot.
"""
import base64
import gzip
import json
from pathlib import Path
import sys
from unittest.mock import patch

patch("time.time", return_value=1793948400).start()  # as export_backpack.py
root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, items
from rf4state import wear

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())
factory = dict(pack["factory"], **json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes())))
lay = items.layouts()
LURE = bytes.fromhex("b42fc3ec173b4d7289e0588edba59090")  # export_backpack placeholder
HOOK = bytes([0x5a]) * 16
definitions = json.loads((root / "data/item_defs.json").read_text("utf8"))


def nested(sid, guid, owner):
    """_apply_lure_hooks' element for one mounted hook."""
    element = items.apply_strength(items.build_element(sid, guid, count=1, keep_nested=False, container=4, favorite=False))
    if element is None:
        return None
    tid = int.from_bytes(element[1:5], "little")
    sub, _ = dtomodel.decode_body(lay, tid, element, 5)
    sub["odflendafcg"] = owner
    return element[:5] + dtomodel.encode_body(lay, tid, sub)


hooks = {}
for sid in sorted(definitions):
    if definitions[sid][1] != 12 or not items.supports(sid):
        continue
    b = nested(sid, HOOK, LURE)
    if b is None:
        continue
    fields, end = dtomodel.decode_body(lay, int.from_bytes(b[1:5], "little"), b, 5)
    assert end == len(b)
    off = fields["_off"]
    hooks[sid] = dict(raw=base64.b64encode(b).decode(), guid=off[dtomodel.FIELD_GUID][0], owner=off["odflendafcg"][0],
                      ticks=off[dtomodel.FIELD_TICKS][0],
                      cond=[off.get(name, (-1,))[0] for name in (wear.FIELD_COND, wear.FIELD_WEAR, wear.FIELD_KIND)])
    assert b[hooks[sid]["guid"]:hooks[sid]["guid"] + 16] == HOOK

lures, checked = {}, 0
for sid, spec in factory.items():
    defaults = items.default_lure_hooks(sid)
    if not spec.get("hooks") or not defaults:
        continue
    raw = base64.b64decode(spec["raw"])
    spans = []
    for slot, hook in enumerate(defaults):
        b = nested(hook, items._lure_hook_guid(LURE, slot), LURE)
        at = raw.find(b) if b else -1
        assert at > 0 and raw.find(b, at + 1) < 0, (sid, slot)
        spans.append([at, at + len(b)])
    lures[sid] = dict(defaults=defaults, spans=spans)
    if checked < 40 and len(spans) > 1:
        # The native encoder writes an emptied slot as a null array item and a
        # replaced slot as the mounted hook's nested element.
        other = next(h for h in hooks if h != defaults[1])
        want = items.build_element(sid, LURE, count=1, keep_nested=True, hooks=[(0, b"", ""), (1, HOOK, other)])
        s0, s1 = spans
        got = raw[:s0[0]] + b"\x00" + raw[s0[1]:s1[0]] + base64.b64decode(hooks[other]["raw"]) + raw[s1[1]:]
        assert want[:5] + dtomodel.encode_body(lay, int.from_bytes(want[1:5], "little"),
                                               dtomodel.decode_body(lay, int.from_bytes(want[1:5], "little"), want, 5)[0]) == want
        assert got == want, sid
        checked += 1
print(len(hooks), "hooks,", len(lures), "lures,", checked, "checked")
(go / "lure_hook_data.json.gz").write_bytes(gzip.compress(json.dumps(dict(hooks=hooks, lures=lures), separators=(",", ":")).encode(), mtime=0))
