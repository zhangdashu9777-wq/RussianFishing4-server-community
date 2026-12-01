"""Export static DTO defaults and cast skill definitions for the native service.

Run from rf4-server with python go/generate_cast.py. All baseline item builders
use the offline runner's disposable SQLite database.
"""
from pathlib import Path
import json
import sys


def export():
    from rf4server import dtomodel, handlers, items, reeloil
    from rf4server.templates import Templates
    from rf4state import skills

    def numbers(value):
        return [value] if isinstance(value, int) else list(value or ())

    rules = []
    for title in ("FLOAT", "SPIN", "BOTTOM", "SEA"):
        get = lambda suffix: getattr(skills, title + "_" + suffix)
        category = get("CATEGORY")
        rods = {p: numbers(ids) for p, ids in get("ROD_SKILLS").items()}
        reels = ({"spin": [skills.SPINNING_REEL_SKILL]} if title == "FLOAT"
                 else {p: numbers(ids) for p, ids in get("REEL_SKILLS").items()})
        rigs = {k: numbers(v.get("cast")) for k, v in get("RIG_SKILLS").items()}
        ids = {i for m in (rods, reels, rigs) for group in m.values() for i in group}
        rules.append(dict(category=category, styles=sorted(get("ROD_PREFIXES")),
                          types=sorted(get("RIG_TYPES")), rods=rods, reels=reels,
                          rigs={k: v for k, v in rigs.items() if v},
                          caps={i: skills.max_level(category, i) for i in ids},
                          per=get("CAST_PER_LEVEL"), rigPer=getattr(
                              skills, title + "_RIG_CAST_PER_LEVEL", get("CAST_PER_LEVEL"))))

    def defaults(sid, cls, element):
        out = {}
        if cls == 3:
            state = items.read_rig(element) if element else None
            if state is None:
                raw = items.rig_default_for(sid) or {}
                state = dict(type=raw.get("type", 0), name=raw.get("name"),
                             comps=[[c, bytes(16), slot] for c, slot in raw.get("comps", [])])
            out["rig"] = state
        if cls == 6:
            out["oil"] = reeloil.oil_id(element)
        if cls == 17:
            native = items.default_lure_hooks(sid)
            out["limit"] = len(native) if native else 0
            out["hooks"] = [h["slot"] for h in items.lure_hooks_in_element(element)]
        return {k: v for k, v in out.items() if v}

    root = Path(__file__).resolve().parents[1]
    definitions = json.loads((root / "data/item_defs.json").read_text(encoding="utf8"))
    factory, captured = {}, {}
    from unittest.mock import patch
    seed = bytes([35]) * 16
    paths = {}
    original = items._det_guid

    def record_part(owner, path):
        guid = original(owner, path)
        if owner == seed:
            paths[guid] = path
        return guid

    def guid_values(state):
        return [state.get("line"), state.get("reel")] + [comp[1] for comp in state.get("comps", [])]

    for sid, (_, cls, *_) in definitions.items():
        if cls not in (3, 6, 17):
            continue
        with patch.object(items, "_det_guid", record_part):
            el = items.build_element(sid, seed, count=1, keep_nested=True, favorite=False)
        entry = defaults(sid, cls, el)
        # Purchased rods derive nested GUIDs from their owner's GUID. Keep the
        # DTO path for each placeholder so two copies get distinct components.
        if cls == 3:
            parts = {v.hex(): paths[v] for v in guid_values(entry["rig"]) if v in paths}
            if parts:
                entry["parts"] = parts
        if entry:
            factory[sid] = entry
    h = handlers.Handlers.__new__(handlers.Handlers)
    h.tpl, h._bp_map, h._starter_bait_map = Templates(), None, {}
    for guid, el in h._backpack_template_map().items():
        _, val, _ = dtomodel.decode_value(items.layouts(), el)
        sid = items.def_index_map().get(val["fields"].get(dtomodel.FIELD_DEF))
        if sid and definitions[sid][1] in (3, 6, 12, 17):
            normalized = items.apply_saved_lure_hooks(el, [])
            captured[guid.hex()] = dict(id=sid, **defaults(sid, definitions[sid][1], normalized))

    result = dict(rules=rules, factory=factory, captured=captured)
    output = json.dumps(result, separators=(",", ":"), sort_keys=True,
                        default=lambda b: b.hex() if isinstance(b, bytes) else list(b))
    (root / "go/cast_defaults.json").write_bytes(output.encode() + b"\n")


if __name__ == "__main__":
    # The baseline runner initializes and redirects all state modules first.
    if "rf4state.skills" in sys.modules:
        export()
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        from run_tests import run_one
        result = run_one("go/generate_cast.py", 600)
        if result["status"] != "PASS":
            raise SystemExit(str(result))
