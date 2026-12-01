"""Build the workshop's repairable parts of every rod and reel template.

Each row is wear.repair_parts in client order: the part key, where the
nested part's GUID sits in the template and its installed systemId.
"""
import base64
import gzip
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4state import wear

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())
factory = dict(pack["factory"], **json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes())))
parts = {}
for key, item in list(factory.items()) + [(base64.b64decode(t["raw"])[t["guid"]:t["guid"]+16].hex(), t)
                                          for bait in ("worm_01", "bloodworm") for t in pack["starter"][bait]]:
    raw = base64.b64decode(item["raw"])
    rows = []
    for p in wear.repair_parts(raw):
        at = raw.find(p["guid"])
        assert at > 0 and raw.find(p["guid"], at + 1) < 0, (key, p["part"])
        rows.append([p["part"], at, p["system_id"] or ""])
    if rows:
        parts[key] = rows
print(len(parts), "templates")
(go / "repair_parts.json.gz").write_bytes(gzip.compress(json.dumps(parts, separators=(",", ":")).encode(), mtime=0))
