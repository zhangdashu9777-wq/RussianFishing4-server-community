"""Export wire layouts and fixed test vectors from the reference implementation."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

server = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(server))
from rf4server import dtomodel, handlers, travel, vitals, weather
from rf4server.templates import Templates
from rf4state import accounts, dbutil

def b64(data):
    return base64.b64encode(data).decode("ascii")

layouts = dtomodel.Layouts()
def spans(data, kind):
    pos, result = 5, {}
    for f in layouts.get(kind)["fields"]:
        end = travel._skip_field(layouts, kind, f, data, pos)
        result[f["name"]] = (pos, end)
        pos = end
    assert pos == len(data)
    return result

t = Templates()
out = {"maps": {}, "profiles": {}, "joins": {}}
rules = weather._rules()
def clean(value):
    if isinstance(value, dict):
        return {k:clean(v) for k,v in value.items() if k!="_note"}
    return value
out["rules"] = clean(rules)
for name,raw in t.maps.items():
    fields,_ = dtomodel.decode_body(layouts,205,raw,5)
    weather_spans = fields["_off"]
    lo,hi = weather_spans[weather.PLAN_FIELD]
    fl,fh = weather_spans[weather.FORECAST_FIELD]
    assert hi<=fl
    out["maps"][name] = dict(prefix=b64(raw[:lo]),middle=b64(raw[hi:fl]),suffix=b64(raw[fh:]),
        weather=bool(fields.get(weather.PLAN_FIELD)),original=b64(raw) if not fields.get(weather.PLAN_FIELD) else None,
        climate=weather._baselines().get(name,[(15,12)]*24),fee=0 if name=="level_ban" else travel.entry_fee(name))
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
    for k,m in tuple(sys.modules.items()):
        if k.startswith("rf4state.") and hasattr(m,"DB"):m.DB=os.path.join(temp,"sample.db")
    uid=accounts.create("X",level=1)
    h=handlers.Handlers(t)
    session=handlers.PlayerSession("sample",uid,"X",1)
    out["slots"]={k:b64(v) for k,v in h._equipment_slot_map(session).items() if k!=4}
    with patch("time.time",return_value=weather.DAY_ANCHOR):
        profiles={3:h._profile(session)}
        name=b"level_001_lake"
        args=bytes([1,0,20,len(name)])+name+bytes(1)
        for sub in (14,17):
            data=h._enter_place(f"1/{sub}",args,session)
            fs=spans(data,98765)
            a,b=fs["bocobfhdpba"]; c,d=fs["bjipldipkph"]; e,f=fs["mffkgngcfgb"]
            assert a==5 and b<=c and d==e and f==len(data)
            profiles[sub]=data[c:d]
            out["joins"][sub]=b64(data[b:c])
        for k,b in profiles.items():
            # A fresh local account has no remote avatar; remove captured URLs.
            for field in ("jpjpjellifi","pglnncllkih"):
                lo,hi=spans(b,307)[field];b=b[:lo]+bytes.fromhex("ffff")+b[hi:]
            f=spans(b,307)
            # Account-owned arrays: houses, permanent access and tours (1506).
            out["profiles"][k]=dict(raw=b64(b),vitals=f["dpccpdkjhjm"][0],houses=f["nnhccgdhkfl"],
                                    owned=f["cfnabcoaakm"],tours=f["kadfpolbmlh"])
        day_hashes={n:hashlib.sha256(weather.refresh(t.maps[n],now=weather.DAY_ANCHOR)).hexdigest() for n in t.maps}
(server/"go/scene_data.json").write_text(json.dumps(out,separators=(",",":")),encoding="utf8")
(server/"go/testdata/scene_weather.json").write_text(json.dumps(day_hashes,indent=2),encoding="utf8")
