"""Build native inventory templates from the reference item factory."""
import base64
import gzip
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import dtomodel, handlers, items
from rf4server.templates import Templates
from rf4state import accounts, inventory

def encode(b):
    return base64.b64encode(b).decode('ascii')

def layout(b):
    fields, end = dtomodel.decode_body(items.layouts(),int.from_bytes(b[1:5],'little'),b,5)
    assert end==len(b)
    offsets=fields['_off']
    sid=items.def_index_map()[fields[dtomodel.FIELD_DEF]]
    cls=items.item_definition(sid)[1]
    spec = dict(raw=encode(b),id=sid,guid=offsets[dtomodel.FIELD_GUID][0],
        count=offsets.get(dtomodel.FIELD_COUNT,(-1,))[0],parent=offsets['odflendafcg'][0],
        slot=next((s for s,c in items.CLOTHING_SLOT_CLASSES.items() if c==cls),0),
        context=offsets["effnpjlfjai"][0],modified=offsets['adhajflcpcd'][0],created=offsets['iingicaldbk'][0])

    if items.is_rod(b) and isinstance(fields.get(items._rod_fields()[1]), dict):
        rig_field, comps_field = items._rod_fields()[1:3]
        rig = fields[rig_field]["fields"]
        spec["rod"] = {
            "line": offsets[items.ROD_LINK_FIELDS["line"]],
            "reel": offsets[items.ROD_LINK_FIELDS["reel"]],
            "rig": offsets[rig_field],
            "name": rig["_off"][items.RIG_NAME_FIELD],
            "components": rig["_off"][comps_field],
            "tip": offsets[items.ROD_TIP_FIELD],
        }
    return spec

t=Templates()
result=dict(info=encode(t.get('4/1')),starter={},factory={},body=encode(items.CLOTHING_BODY_GUID))
result["mounts"] = {n: items.rig_mount_def(n) for n in range(256) if items.rig_mount_def(n)}
reel = bytes.fromhex((root/"data/templates/reel_state.hex").read_text())
fields,end = dtomodel.decode_body(items.layouts(),801,reel,5)
assert end == len(reel)
start,stop = fields["_off"]["pbhkmflbgfb"]
assert reel[start:start+6] == bytes.fromhex("030236310100") and reel[stop:] == b"\0"
result["reelPrefix"] = encode(reel[:start+4])
placeholder=bytes.fromhex('b42fc3ec173b4d7289e0588edba59090')
definitions=json.loads((root/'data/item_defs.json').read_text('utf8'))
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp,patch('time.time',return_value=1793948400):
    for name,mod in tuple(sys.modules.items()):
        if name.startswith('rf4state.') and hasattr(mod,'DB'):
            mod.DB=str(Path(temp)/'temp.db')
    for bait in ('worm_01','bloodworm'):
        uid=accounts.create(bait)
        with accounts.conn() as c:c.execute('UPDATE accounts SET starter_bait=? WHERE userid=?',(bait,uid))
        with inventory.conn() as c:c.execute("DELETE FROM inventory WHERE userid=?",(uid,))
        h=handlers.Handlers(t)
        sess=handlers.PlayerSession(bait,uid,bait,1)
        page=h._backpack_page(sess)
        result['starter'][bait]=[]
        for i in range(3,len(page),16):
            g=page[i:i+16]
            b=h._element_for_guid(sess,g)
            assert b is not None
            result['starter'][bait].append(dict(layout(b),after_owned=inventory.find_by_guid(uid,g) is not None))
    # Keep the startup inventory in the original asset. Load additional shop
    # templates from a compressed asset only once per server process.
    extra_templates = {}
    names={k for k,v in definitions.items() if v[1] in (3,40,21,22,23,24,25,37) or (v[1]==27 and items.stackable(k))}
    names.update(('shovel_ny25','bread','worm_01','bloodworm','ny_mitts','ny_fboots','sweater_ny_2026'))
    for name in sorted(definitions):
        if not items.supports(name):continue
        paths = {}
        derive = items._det_guid
        def track(seed, path):
            guid = derive(seed, path)
            if seed == placeholder:
                paths[guid] = path
            return guid
        hooks = {}
        hook_guid = items._lure_hook_guid
        def track_hook(seed, slot):
            guid = hook_guid(seed, slot)
            if seed == placeholder:
                hooks[guid] = slot
            return guid
        with patch.object(items, "_det_guid", track), patch.object(items, "_lure_hook_guid", track_hook):
            b=items.build_element(name,placeholder,count=1,keep_nested=True)
        if b is None:continue
        # handlers._element_for_guid gives every rod pod its bite alarm slots.
        b=items.apply_rod_pod_alarms(b)
        spec=layout(b)
        assert b[spec["guid"]:spec["guid"]+16] == placeholder
        def occurrences(value):
            return [i for i in range(len(b)-15) if b.startswith(value,i)]
        refs = [i for i in occurrences(placeholder) if i != spec["guid"]]
        if refs:
            spec["owners"] = refs
        nested = {path: offsets for guid,path in paths.items() if (offsets := occurrences(guid))}
        if nested:
            spec["parts"] = nested
        if definitions[name][1] == 27 and items.stackable(name):
            spec["bait"] = True
        hook_refs = {slot: offsets for g,slot in hooks.items() if (offsets := occurrences(g))}
        if hook_refs:
            spec["hooks"] = hook_refs
        (result['factory'] if name in names else extra_templates)[name]=spec
(root/'go/shop_factory.json.gz').write_bytes(gzip.compress(json.dumps(extra_templates,separators=(',',':')).encode(),mtime=0))
(root/'go/backpack_data.json').write_text(json.dumps(result,separators=(',',':')),encoding='utf8')
