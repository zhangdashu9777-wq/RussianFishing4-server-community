"""Build go/retired_baits.json: template bait that baitinventory.prepare
retires although the starter backpack never lists it (the bait mounted on
the default rod). Each entry is [GUID hex, system ID, template count].
"""
import base64
import json
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, handlers, items
from rf4server.templates import Templates

h = handlers.Handlers(Templates())
data = json.loads((root / "go/backpack_data.json").read_text("utf8"))
listed = {base64.b64decode(t["raw"])[t["guid"]:t["guid"] + 16] for rows in data["starter"].values() for t in rows}
definitions = items.def_index_map()
out = []
for guid, element in h._backpack_template_map().items():
    if items.is_rod(element) or len(element) < 5 or element[0] != 1 or guid in listed:
        continue
    fields, _ = dtomodel.decode_body(items.layouts(), int.from_bytes(element[1:5], "little"), element, 5)
    sid = definitions.get(int(fields.get(dtomodel.FIELD_DEF) or 0))
    info = items.item_definition(sid) if sid else None
    if info is not None and int(info[1]) == 27:
        out.append([guid.hex(), sid, int(fields.get(dtomodel.FIELD_COUNT) or 0)])
(root / "go/retired_baits.json").write_text(json.dumps(out) + "\n", encoding="utf-8")
print(out)
