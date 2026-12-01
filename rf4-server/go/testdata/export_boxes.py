"""Build go/box_data.json.gz: what opening each purchasable box (4/8) grants.

Mirrors handlers._use_item's box branch: content, total quantity (boxes times
the content's store pack unless a kit box or a length-based line), and the
content's purchase semantics (stackable, line length).
"""
import gzip
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import handlers, items

go = root / "go"
pack = json.loads((go / "backpack_data.json").read_bytes())["factory"]
extra = json.loads(gzip.decompress((go / "shop_factory.json.gz").read_bytes()))
known = set(pack) | set(extra)
boxes = {}
for sid in sorted(known):
    box = items.box_info(sid)
    if box is None:
        continue
    content, count = box
    if content not in known or not items.supports(content):
        continue
    qty = max(1, int(count))
    if not items.is_kit_box(sid) and not items.length_based(content):
        qty *= items.pack_qty(content)
    stackable, amount = handlers.purchase_semantics(content)
    if items.length_based(content):
        qty, stackable = 1, False
    boxes[sid] = {"content": content, "qty": qty, "stack": bool(stackable), "amount": amount or 0}
(go / "box_data.json.gz").write_bytes(gzip.compress(json.dumps(boxes, separators=(",", ":"), sort_keys=True).encode(), mtime=0))
print(len(boxes), "boxes")
