"""Run via tools/run_tests.py --child go/testdata/export_craft.py --scratch TEMP.

Reference crafting (9/1): tea twice across 100% cooking, two mixes, a PVA
stick and bag, lures, crushed boilies, a signed leader and three failures.
New items get the GUIDs c0 00..01, c0 00..02, ... in creation order.
"""
import json
import struct
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

T0 = 1793948400
patch("time.time", return_value=T0).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, skills

uid = accounts.create("crafter", level=1)
STOCK = [
    ("kettle", 1), ("ab_tea_can", 3), ("mix_groundcrackers", 3), ("feedadds_milletporridge", 3),
    ("aroma_sunoil", 3), ("hvz_pva_material", 2), ("boil_red", 40), ("hvz_pva_string", 1),
    ("c_hook_20712", 1), ("c_hook_20713", 1), ("material_najdak", 1), ("material_colorsbox", 2),
    ("material_steel_wire", 1), ("material_balsa_bar", 1), ("tool_pure_wood_knife", 1),
    ("hvz_b_grinder", 1), ("braid_15001", 150), ("snap_n_swivel_40048", 4), ("fishing_pliers", 1),
]
G = {sid: bytes([0x31 + n]) * 16 for n, (sid, _) in enumerate(STOCK)}
with inventory.conn() as c:
    c.execute("DELETE FROM inventory WHERE userid=?", (uid,))
    for sid, count in STOCK:
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)",
                  (uid, G[sid], sid, count, T0))
PROGRESS = {6: 98, 7: 50, 8: 102}
with skills.conn() as c:
    for cat, p in PROGRESS.items():
        c.execute("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?) "
                  "ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress", (uid, cat, p))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("crafter", uid, "crafter", 1)
h._conn = Mock(session=sess)
h._schedule_item_push = Mock()
h._push_many = Mock()
h._push_removed_guids = Mock()

counter = iter(range(1, 1000))
fake = SimpleNamespace(**vars(uuid))
fake.uuid4 = lambda: uuid.UUID(bytes=b"\xc0" + next(counter).to_bytes(15, "big"))
patch.object(inventory, "uuid", fake).start()


def s8(v):
    return b"\xff" if v is None else bytes([len(v.encode())]) + v.encode()


def slots(pairs):
    out = b"\x03\x0211" + struct.pack("<H", len(pairs))
    for slot, sid in pairs:
        out += b"\x01" + struct.pack("<I", 9) + s8(slot) + G.get(sid, b"\x7f" * 16) + s8(sid)
    return out


def craft(recipe, tools, materials, name=None):
    body = b"\x01\x00\x01" + struct.pack("<I", 8) + s8(recipe) + slots(tools) + slots(materials) + b"\x00"
    body += b"\xff\xff" if name is None else s8(name)
    return body + struct.pack("<i", 0) + b"\x00"


TEA = ([("craft_tool_kettle", "kettle")], [("craft_mat_tea_pack", "ab_tea_can")])
KARAS = ([], [("craft_feed_mix_suhari", "mix_groundcrackers"), ("craft_feed_add_var_psheno", "feedadds_milletporridge"),
              ("craft_feed_aroma_sunoil", "aroma_sunoil")])
steps = [
    craft("craft_cook_thermos_tea", *TEA),
    craft("craft_cook_thermos_tea", *TEA),
    craft("craft_feed_karas", *KARAS),
    craft("craft_feed_karas", *KARAS),
    craft("craft_feed_pva_s_vend", [], [("craft_feed_generic_mix_1", "mix_groundcrackers"),
                                        ("craft_feed_generic_add_1", "feedadds_milletporridge"),
                                        ("craft_feed_generic_aroma_1", "aroma_sunoil"),
                                        ("craft_feed_pva_material", "hvz_pva_material")]),
    craft("craft_pva_stinger_pellets_5_vend", [], [("craft_mat_pellets", "boil_red"),
                                                   ("craft_feed_pva_material", "hvz_pva_string")]),
    craft("craft_lure_pureminnow_65_005", [("tool_knife_pro", "tool_pure_wood_knife")],
          [("plug_hook", "c_hook_20712"), ("plug_hook_2", "c_hook_20713"), ("plug_sandpap", "material_najdak"),
           ("plug_colors", "material_colorsbox"), ("plug_provoloka", "material_steel_wire"),
           ("plug_balsa", "material_balsa_bar")]),
    craft("craft_crushed_boils", [("craft_tool_crusher", "hvz_b_grinder")], [("craft_mat_boil", "boil_red")]),
    craft("craft_leader_carp_90", [("craft_tool_fishing_tool", "fishing_pliers")],
          [("craft_mat_line", "braid_15001"), ("craft_mat_swivels", "snap_n_swivel_40048")], name="Tahlia"),
    craft("craft_cook_thermos_tea", [], TEA[1]),
    craft("craft_feed_karas", *KARAS),
    craft("craft_no_such_recipe", [], []),
    b"\x01\x00\x01\x08\x00\x00\x00",
]
replies = [h.handle("9/1", px.REQUEST_PREFIX + args, sess).hex() for args in steps]
with inventory.conn() as c:
    stock = sorted([r[0].hex(), r[1], r[2]] for r in c.execute(
        "SELECT guid,item_id,count FROM inventory WHERE userid=?", (uid,)))
    meta = {t: sorted([r[0].hex(), r[1]] for r in c.execute(f"SELECT guid,{col} FROM {t} WHERE userid=?", (uid,)))
            for t, col in (("item_parts", "parts"), ("item_maker", "name"), ("item_strength", "kg"),
                           ("item_leader_mat", "mats"))}
progress = {cat: skills.get_progress(uid, cat) for cat in PROGRESS}
Path(__file__).with_name("craft.json").write_text(json.dumps(dict(
    stock_items=[[G[s].hex(), s, n] for s, n in STOCK], progress_before=PROGRESS,
    steps=[a.hex() for a in steps], replies=replies, stock=stock, meta=meta, progress=progress),
    indent=1) + "\n", encoding="utf-8")
print(progress, [len(r) // 2 for r in replies])
