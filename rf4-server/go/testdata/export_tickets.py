"""Build go/ticket_data.json: boat and quad tickets' vehicle types and where
a ticket element keeps its active flag (bool) and start minute (int32).

Every factory ticket is checked: patching those bytes reproduces
items.set_ticket_state.
"""
import base64
import gzip
import json
from pathlib import Path
import struct
import sys
from unittest.mock import patch

patch("time.time", return_value=1793948400).start()  # a fixed placeholder
root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, items

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())
factory = dict(pack["factory"], **json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes())))
lay = items.layouts()
types, layout = {}, {}
for sid, item in sorted(factory.items()):
    if not sid.startswith(("ticket_boat_", "ticket_quad_")):
        continue
    kind = items.ticket_type(sid)
    if kind is not None:
        types[sid] = kind
    raw = base64.b64decode(item["raw"])
    fields, end = dtomodel.decode_body(lay, int.from_bytes(raw[1:5], "little"), raw, 5)
    off = fields["_off"]
    active, expires = off[items.TICKET_ACTIVE_FIELD][0], off[items.TICKET_EXPIRES_FIELD][0]
    for state, start in ((True, 123456), (False, 0), (True, -5)):
        want = items.set_ticket_state(raw, state, start)
        got = bytearray(raw)
        got[active] = int(state)
        got[expires:expires + 4] = struct.pack("<i", start)
        assert bytes(got) == want, sid
    layout[sid] = [active, expires]
# handlers.PLACEHOLDER_TICKET: outside every container (-1), fixed GUID.
from rf4server import handlers
placeholder = items.build_element(handlers.PLACEHOLDER_TICKET, handlers.PLACEHOLDER_TICKET_GUID, container=-1).hex()
(go / "ticket_data.json").write_text(json.dumps(dict(types=types, layout=layout, placeholder=placeholder),
                                                indent=0, sort_keys=True) + "\n", encoding="utf-8")
print(len(layout), "tickets,", len(types), "with a vehicle type")
