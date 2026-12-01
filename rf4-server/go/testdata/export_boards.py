"""Export immutable client equipment classes and localized map labels for 24/21."""
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
from rf4server import fishids, rankings

assets = dict(rods={k: sorted(v) for k,v in rankings._record_rods().items()},
              places={k: [v.get("name_en"),v.get("name_cn")] for k,v in rankings._maps().items()},
              aliases=fishids.WIRE_SPECIES)
(root / 'go/record_boards.json').write_text(json.dumps(assets,ensure_ascii=False,separators=(',',':')),encoding='utf8')
