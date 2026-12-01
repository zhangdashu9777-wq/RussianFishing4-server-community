"""Export catalogue rules that accompany the live store_items.json shelves."""
import gzip
import json
from pathlib import Path
import struct
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, handlers, items, pricetable, stores

stores._refresh()
definitions = json.loads((root / 'data/item_defs.json').read_text('utf8'))
metadata = {}
for sid in sorted(definitions):
    if sid in stores.WORKSHOP_ONLY:
        continue
    deliver, qty = items.delivery_for(sid)
    stack, length = handlers.purchase_semantics(deliver)
    row = dict(brand=stores._item_brand(sid))
    if deliver != sid:
        row['deliver'] = deliver
    if qty != 1:
        row['qty'] = qty
    if stack:
        row['stack'] = True
    if length:
        row['length'] = length
    metadata[sid] = row
shops = {}
for sid in sorted(set(stores._store_configs()) | set(stores._STORES) | set(stores.HOUSE_STORES)):
    allow, deny = stores._brand_rules(sid)
    shops[sid] = dict(key=stores.resolve_key(sid), allow=sorted(allow), deny=sorted(deny),
                      custom=bool(stores._custom_rows(sid)) and not allow,
                      tickets=stores.ticket_rows(sid))
    if sid in stores.HOUSE_STORES:
        shops[sid]['house'] = stores.house_rows(sid)
price_probe = 0x123456789abcdef
ctx = dtomodel.encode_body(items.layouts(), 166, dict(pgdemfofgdm='', jfflfjglkhc=0,
    oegjbfmmeoe=0, phdhnkpngpc=price_probe, gbnihpkgjnk=False, dhaenhabecc=''))
ctx = b'\x01' + struct.pack('<I',166) + ctx
result = dict(items=metadata, shops=shops, custom=stores._custom_rows(stores.DEFAULT_STORE),
              prefix=list(stores.PREFIX_SPECIAL)+list(stores.PREFIX_FALLBACK),
              exceptions=sorted(stores.ITEM_DENY_EXCEPTIONS), prices=pricetable.rows(),
              context=ctx.hex(), priceOffset=ctx.index(struct.pack('<q',price_probe)))
(root/'go/shop_rules.json.gz').write_bytes(gzip.compress(json.dumps(result,separators=(',',':')).encode(),mtime=0))
