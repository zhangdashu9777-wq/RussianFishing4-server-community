"""Build go/strength_patches.json.gz: what items.apply_strength changes in each
factory template (nominal breaking strength, reel parameters), as
{system ID: [[offset, hex bytes], ...]} over the template built exactly as
export_backpack.py builds it.
"""
import base64
import gzip
import json
import sys
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import items

PLACEHOLDER = bytes.fromhex('b42fc3ec173b4d7289e0588edba59090')
factory = json.loads(gzip.decompress((root / 'go/shop_factory.json.gz').read_bytes()))
factory.update(json.loads((root / 'go/backpack_data.json').read_text('utf8'))['factory'])
out, skipped = {}, []
with patch('time.time', return_value=1793948400), patch.object(items, 'instance_strength', lambda g: None):
    for sid in sorted(factory):
        raw = base64.b64decode(factory[sid]['raw'])
        b = items.build_element(sid, PLACEHOLDER, count=1, keep_nested=True)
        if b is None:
            continue
        b = items.apply_rod_pod_alarms(b)
        if b != raw:
            continue  # the template came from another build; leave it alone
        s = items.apply_strength(b)
        if s is None or s == b:
            continue
        if len(s) != len(b):
            skipped.append(sid)
            continue
        runs, k = [], 0
        while k < len(b):
            if b[k] == s[k]:
                k += 1
                continue
            start = k
            while k < len(b) and b[k] != s[k]:
                k += 1
            runs.append([start, s[start:k].hex()])
        out[sid] = runs
(root / 'go/strength_patches.json.gz').write_bytes(gzip.compress(json.dumps(out, separators=(',', ':')).encode(), mtime=0))
print(len(out), 'patched,', len(skipped), 'skipped', skipped[:5])
