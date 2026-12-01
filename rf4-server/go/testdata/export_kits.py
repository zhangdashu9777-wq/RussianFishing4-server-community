"""Build go/kit_data.json.gz: what opening each kit (4/8) grants.

Mirrors handlers._use_item's kit branch (data/item_kits.json): each content
with its count; a content with a serving amount enters as that many separate
pieces, a line with its factory length, anything else by its stackability.
Kits with an unsupported content stay closed, so they are left out.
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
kits = {}
for sid in sorted(known):
    if items.box_info(sid) is not None:
        continue
    kit = items.kit_contents(sid)
    if not kit:
        continue
    out = []
    for part in kit:
        content = str(part.get("sys") or "")
        if not content or not items.supports(content) or content not in known:
            out = None
            break
        qty = max(1, int(part.get("count") or 1))
        amount = part.get("amount")
        if amount is not None:
            stack, amount = False, max(1, int(amount))
        else:
            stack = bool(items.stackable(content))
            if items.length_based(content):
                qty, stack = 1, False
                amount = handlers.purchase_semantics(content)[1]
        out.append({"content": content, "qty": qty, "stack": stack, "amount": int(amount or 0)})
    if out:
        kits[sid] = out
(go / "kit_data.json.gz").write_bytes(gzip.compress(json.dumps(kits, separators=(",", ":"), sort_keys=True).encode(), mtime=0))
print(len(kits), "kits")
