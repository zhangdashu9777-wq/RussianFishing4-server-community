"""按已保存的客户端原始配件表重建商店成品引线，不按名字猜材料。

离线运行：python tools/build_leader_mats.py
来源：item_bom.json 的 +0x60 线材 / +0x70 转环引用，以及
item_defs_full.json 的 class 15 +0x7c 线强度、class 14 +0x6c 转环强度。
这些字段是公斤原值；型号尾号不能作为磅数换算。制作产物不在此表。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import struct

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
MATERIALS = {1: "mono", 2: "fluoro", 3: "steel", 6: "braid"}


def load(name: str) -> dict:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


def definition_float(row: dict, offset: int) -> float:
    index, shift = divmod(offset - 0x60, 8)
    bits = (int(row["ext"][index], 16) >> (8 * shift)) & 0xffffffff
    value = struct.unpack("<f", struct.pack("<I", bits))[0]
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{row['s50']}: invalid strength at {offset:#x}: {value}")
    return round(value, 4)


def build_catalog() -> dict:
    definitions = load("item_defs.json")
    full = {r["s50"]: r for r in load("item_defs_full.json")["items"] if r.get("s50")}
    boms = load("item_bom.json")["items"]
    result = {}
    for sid, info in sorted(definitions.items()):
        if info[1] != 13 or sid.startswith("leader_crafted"):
            continue
        parts = boms[sid]
        lines = [r for r in parts if r["off"] == 0x60 and r["class"] == 15]
        swivels = [r for r in parts if r["off"] == 0x70 and r["class"] == 14]
        if len(lines) != 1 or len(swivels) > 1 or len(parts) != len(lines) + len(swivels):
            raise ValueError(f"{sid}: unsupported original materials: {parts}")
        # Fail before writing if source identities/classes disagree.
        for part in parts:
            if definitions[part["sys"]][0:2] != [part["def"], part["class"]]:
                raise ValueError(f"{sid}: inconsistent material definition: {part}")
        line = lines[0]["sys"]
        swivel = swivels[0]["sys"] if swivels else None
        line_kg = definition_float(full[line], 0x7c)
        swivel_kg = definition_float(full[swivel], 0x6c) if swivel else None
        material = MATERIALS[int(full[line]["ext"][1], 16) & 0xffffffff]
        result[sid] = {
            "line": line, "line_kg": line_kg,
            "swivel": swivel, "swivel_kg": swivel_kg,
            "kg": min(line_kg, swivel_kg) if swivel_kg is not None else line_kg,
            "material": material,
        }
    return {
        "source": "tools/build_leader_mats.py：item_bom.json 原始配件；item_defs_full.json 线 +0x7c / 转环 +0x6c 公斤原值",
        "count": len(result), "items": result,
    }


def main() -> None:
    catalog = build_catalog()
    output = DATA_DIR / "leader_mats.json"
    output.write_text(json.dumps(catalog, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"写出 {output}：{catalog['count']} 条原始配件映射")


if __name__ == "__main__":
    main()
