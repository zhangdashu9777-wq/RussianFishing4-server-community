"""Build go/craft_render.json.gz: what crafting writes into an item element.

For every factory template with a maker name, mix ingredients, a PVA bag
pellet or a leader strength, record the field offsets in the template (built
exactly as export_backpack.py builds it). Also the recipe products' class and
stackability and the strength of leader materials (lines and swivels).
"""
import base64
import gzip
import json
import sys
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, items
from rf4state import inventory, wear

PLACEHOLDER = bytes.fromhex('b42fc3ec173b4d7289e0588edba59090')
lay = items.layouts()
factory = json.loads(gzip.decompress((root / 'go/shop_factory.json.gz').read_bytes()))
factory.update(json.loads((root / 'go/backpack_data.json').read_text('utf8'))['factory'])
recipes = json.loads((root / 'data/craft_defs.json').read_text('utf-8-sig'))['recipes']


def span(offsets, name):
    o = offsets.get(name)
    return list(o) if o else None


def feed_spec(fields, offsets):
    return dict(base=span(offsets, 'ahmhnldnemm'), adds=span(offsets, 'nlmfdpmklgd'),
                aroma=span(offsets, 'jafbhfcbeah'), mass=span(offsets, 'ijbjficbhog'),
                count=span(offsets, dtomodel.FIELD_COUNT))


render = {}
with patch('time.time', return_value=1793948400):
    for sid in sorted(factory):
        b = items.build_element(sid, PLACEHOLDER, count=1, keep_nested=True)
        if b is None:
            continue
        b = items.apply_rod_pod_alarms(b)
        if len(b) != len(base64.b64decode(factory[sid]['raw'])):
            continue
        tid = int.from_bytes(b[1:5], 'little')
        fields, _ = dtomodel.decode_body(lay, tid, b, 5)
        off = fields['_off']
        spec = {}
        if 'coaedglnojk' in off and items.item_definition(sid)[1] != items.SPECIMEN_CLASS:
            s, e = off['coaedglnojk']
            assert b[s:e] in (b'\xff', b'\xff\xff\xff\x7f'), (sid, b[s:e])
            spec['maker'] = [s, e]
        if tid == items.FEED_TYPE:
            spec['feed'] = feed_spec(fields, off)
        elif tid == items.PVA_STICK_TYPE:
            inner = fields['mhkoidjngdb']
            spec['stick'] = dict(mass=span(off, 'ijbjficbhog'), inner=feed_spec(inner['fields'], inner['fields']['_off']),
                                 span=span(off, 'mhkoidjngdb'))
            # A 803 receipt builds the stick flat: its mix comes from another sample.
            paths = {}
            derive = items._det_guid

            def track(seed, path):
                guid = derive(seed, path)
                if seed == PLACEHOLDER:
                    paths[guid] = path
                return guid
            with patch.object(items, '_det_guid', track):
                f = items.build_element(sid, PLACEHOLDER, count=1, keep_nested=False, container=0)
            ff, _ = dtomodel.decode_body(lay, tid, f, 5)
            s, e = ff['_off']['mhkoidjngdb']
            rel = {k: [v[0] - s, v[1] - s] if v else None
                   for k, v in feed_spec(ff['mhkoidjngdb']['fields'], ff['mhkoidjngdb']['fields']['_off']).items()}
            assert f[:s] == b[:spec['stick']['span'][0]] and f[e:] == b[spec['stick']['span'][1]:], sid
            inner = f[s:e]
            parts = {p: [i for i in range(len(inner) - 15) if inner.startswith(g, i)] for g, p in paths.items()}
            spec['stick']['flat'] = dict(raw=base64.b64encode(inner).decode(), inner=rel,
                                         parts={p: o for p, o in parts.items() if o})
        elif tid == items.PVA_NET_TYPE:
            spec['pellet'] = span(off, 'ienkclmalof')
        elif tid == items.LEADER_TYPE:
            spec['strength'] = span(off, items.FIELD_STRENGTH)
            spec['slots'] = {c: span(off, n) for c, n in items.LEADER_SLOT_BY_CLASS.items() if n in off}
        elif tid == 100 and 'hkgndoipdlc' in off and 'ijbjficbhog' in off:
            # Keepnet bait keeps the fish's own size unless it is a fixed cut.
            cut = inventory.cut_bait_spec(sid)
            if not (cut is not None and cut[0] > 0 and cut[1] > 0) and sid != 'baitfrog':
                spec['baitfish'] = dict(length=span(off, 'hkgndoipdlc'), weight=span(off, 'ijbjficbhog'))
        if spec:
            render[sid] = spec

# Taxidermy (class 71) carries the keepnet fish and the plaque's name; it has
# no factory template, so the element is built around a placeholder catch.
FISH = dict(guid='ab' * 16, system_id='pike', weight_g=1234, length_m=0.55, fish_size=0, rarity=None,
            place='level_001_lake', bait='worm_01', caught_at=1793948000.5, namedfish_id=None)
specimens = {}
with patch('time.time', return_value=1793948400), patch('rf4server.keepnet.catchtime.modified_ticks', return_value=5):
    for r in recipes.values():
        sid = r.get('product') or ''
        info = items.item_definition(sid)
        if info is None or info[1] != items.SPECIMEN_CLASS or sid in specimens:
            continue
        b = items.build_element(sid, PLACEHOLDER, keep_nested=False, container=0,
                                feed={'specimen_fish': FISH, 'specimen_name': ''})
        if b is None:
            continue
        tid = int.from_bytes(b[1:5], 'little')
        fields, end = dtomodel.decode_body(lay, tid, b, 5)
        assert end == len(b)
        off = fields['_off']
        assert b.count(PLACEHOLDER) == 1, sid
        specimens[sid] = dict(raw=base64.b64encode(b).decode(), id=sid, guid=off[dtomodel.FIELD_GUID][0],
                              count=off.get(dtomodel.FIELD_COUNT, (-1,))[0], parent=off['odflendafcg'][0], slot=0,
                              context=off['effnpjlfjai'][0], modified=off['adhajflcpcd'][0], created=off['iingicaldbk'][0])
        render[sid] = dict(specimen=dict(fish=span(off, 'peipahjmida'), name=span(off, 'coaedglnojk')))

products = {}
flat_differs = []
with patch('time.time', return_value=1793948400):
    for r in recipes.values():
        sid = r.get('product')
        info = items.item_definition(sid or '')
        if info:
            products[sid] = dict(cls=info[1], stackable=items.stackable(sid))
            a = items.build_element(sid, PLACEHOLDER, count=1, keep_nested=True)
            b = items.build_element(sid, PLACEHOLDER, count=1, keep_nested=False, container=0)
            if a != b and int.from_bytes(a[1:5], 'little') != items.PVA_STICK_TYPE:
                flat_differs.append(sid)
print('flat differs', len(flat_differs), flat_differs[:10])

kg, mats = {}, {}
for sid, info in items._load_defs().items():
    if info[1] not in items.LEADER_SLOT_BY_CLASS:
        continue
    with patch.object(items, 'instance_strength', lambda g: None):
        el = items.build_element(sid, PLACEHOLDER, count=1)
        if el is not None:
            el = items.apply_strength(el)
        v = wear.element_strength(el) if el is not None else None
    if v:
        kg[sid] = v
    # The element a crafted leader nests for this material (_apply_leader_mats).
    paths = {}
    derive = items._det_guid

    def track(seed, path):
        guid = derive(seed, path)
        if seed == PLACEHOLDER:
            paths[guid] = path
        return guid
    with patch.object(items, '_det_guid', track), patch('time.time', return_value=1793948400):
        el = items.build_element(sid, PLACEHOLDER, count=1, keep_nested=False, container=items.LEADER_MAT_CONTAINER)
        el = items.apply_strength(el) if el is not None else None
    if el is None:
        continue
    tid = int.from_bytes(el[1:5], 'little')
    fields, end = dtomodel.decode_body(lay, tid, el, 5)
    assert end == len(el)
    off = fields['_off']
    guid = off[dtomodel.FIELD_GUID][0]
    assert el[guid:guid + 16] == PLACEHOLDER and el.count(PLACEHOLDER) == 1, sid
    found = {p: [i for i in range(len(el) - 15) if el.startswith(g, i)] for g, p in paths.items()}
    mats[sid] = dict(cls=info[1], raw=base64.b64encode(el).decode(), guid=guid,
                     count=off.get(dtomodel.FIELD_COUNT, (-1,))[0],
                     created=off[dtomodel.FIELD_FILETIME][0], modified=off[dtomodel.FIELD_TICKS][0],
                     parts={p: o for p, o in found.items() if o})

(root / 'go/craft_render.json.gz').write_bytes(gzip.compress(json.dumps(
    dict(render=render, products=products, kg=kg, mats=mats, specimens=specimens), separators=(',', ':')).encode(), mtime=0))
print(len(render), len(products), len(kg))
