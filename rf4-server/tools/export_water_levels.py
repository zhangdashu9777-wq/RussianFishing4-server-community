# 从 rf4_x64_Data/level* 场景导出各地图水面高度与水体范围。
#
# 背景：客户端 `deghjmihlcf_eioinjodlag` 返回水体 Transform 的世界 Y，
# 14/7 DTO20 的 `halihhfpmih` 是 `水面Y - 水面下第一个地形/碰撞面Y`。
# RF4 场景把所有水体对象的盒顶都放在 y=0，水体盒从 -50 到 0。
# 本工具把每个地图的水体对象、世界包围盒、水面高度导出为
# data/water_levels.json，供服务端算 `饵深 = water_y - 14/7 钓组y`。
#
# 只读游戏资源，不改任何文件；输出 JSON 由调用方指定（默认 data/water_levels.json）。
#
# 用法（在 rf4-server 目录）：
#   python -X utf8 tools/export_water_levels.py
#   python -X utf8 tools/export_water_levels.py --data-dir <游戏 rf4_x64_Data> --out <json>

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys

try:
    import UnityPy
except ImportError:  # pragma: no cover - 环境缺依赖时给出明确提示
    UnityPy = None

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER_ROOT = os.path.dirname(HERE)
DEFAULT_DATA_DIR = os.path.join(os.path.dirname(SERVER_ROOT), "rf4_x64_Data")
DEFAULT_OUT = os.path.join(SERVER_ROOT, "data", "water_levels.json")

# 只认这些名字为水体容器；水面脚本实例名在 RF4 里不统一。
# ClipWater = Water 插件的裁剪体、WaterZPlane/PlaneOpenWater* = 视觉水面网格、
# domain_water = 水域音效/域，都保留但按 kind 区分，不计入 water_y。
WATER_NAME = re.compile(
    r"^(p_water\d*|WATER\d*|_WATER|Crest[\w ]*|River Polygon|WaterZPlane|"
    r"ClipWater(?: \(\d+\))?|WaterCrestOcean|PlaneOpenWater\w*|domain_water|water)$",
    re.I,
)


def body_kind(name: str) -> str:
    n = (name or "").lower()
    if n.startswith("clipwater"):
        return "clip"
    if n == "waterzplane" or n.startswith("planeopenwater"):
        return "visual"
    if n == "domain_water":
        return "domain"
    if n == "water":
        return "mesh_water"
    return "water"



def _mat_mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def _identity():
    return [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]]


def _local_matrix(d):
    """Transform 的本地矩阵 T * R * S（Unity 左手系，四元数直接按标准公式）。"""
    lp, q, sc = d.m_LocalPosition, d.m_LocalRotation, d.m_LocalScale
    x, y, z, w = q.x, q.y, q.z, q.w
    r = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w), 0.0],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w), 0.0],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y), 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    s = [[sc.x, 0.0, 0.0, 0.0], [0.0, sc.y, 0.0, 0.0],
         [0.0, 0.0, sc.z, 0.0], [0.0, 0.0, 0.0, 1.0]]
    t = [[1.0, 0.0, 0.0, lp.x], [0.0, 1.0, 0.0, lp.y],
         [0.0, 0.0, 1.0, lp.z], [0.0, 0.0, 0.0, 1.0]]
    return _mat_mul(_mat_mul(t, r), s)


def _transform_world(tr, tid, memo):
    """沿父链累乘本地矩阵；memo 缓存 path_id -> 世界矩阵。"""
    if tid in memo:
        return memo[tid]
    d = tr.get(tid)
    if d is None:
        return _identity()
    father = d.m_Father.path_id if d.m_Father else 0
    parent = _transform_world(tr, father, memo) if father else _identity()
    world = _mat_mul(parent, _local_matrix(d))
    memo[tid] = world
    return world


def _apply(m, p):
    x, y, z = p
    return (
        m[0][0] * x + m[0][1] * y + m[0][2] * z + m[0][3],
        m[1][0] * x + m[1][1] * y + m[1][2] * z + m[1][3],
        m[2][0] * x + m[2][1] * y + m[2][2] * z + m[2][3],
    )


def _box_world_aabb(m, center, size):
    cx, cy, cz = center
    hx, hy, hz = size[0] / 2.0, size[1] / 2.0, size[2] / 2.0
    pts = [
        _apply(m, (cx + sx * hx, cy + sy * hy, cz + sz * hz))
        for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)
    ]
    return {
        "xmin": round(min(p[0] for p in pts), 3), "xmax": round(max(p[0] for p in pts), 3),
        "ymin": round(min(p[1] for p in pts), 3), "ymax": round(max(p[1] for p in pts), 3),
        "zmin": round(min(p[2] for p in pts), 3), "zmax": round(max(p[2] for p in pts), 3),
    }


def probe_level(path):
    env = UnityPy.load(path)
    tr, go, boxes, meshes, terrdatas = {}, {}, {}, {}, []
    for o in env.objects:
        t = o.type.name
        try:
            if t == "Transform":
                tr[o.path_id] = o.read()
            elif t == "GameObject":
                go[o.path_id] = o.read()
            elif t == "BoxCollider":
                d = o.read()
                if d.m_GameObject:
                    boxes.setdefault(d.m_GameObject.path_id, []).append(
                        ((d.m_Center.x, d.m_Center.y, d.m_Center.z),
                         (d.m_Size.x, d.m_Size.y, d.m_Size.z)))
            elif t == "MeshFilter":
                d = o.read()
                if d.m_GameObject:
                    try:
                        meshes.setdefault(d.m_GameObject.path_id, []).append(d.m_Mesh.read().m_Name)
                    except Exception:
                        meshes.setdefault(d.m_GameObject.path_id, []).append(None)
            elif t == "Terrain":
                d = o.read()
                try:
                    terrdatas.append(d.m_TerrainData.read().m_Name)
                except Exception:
                    pass
        except Exception:
            continue

    g2t = {}
    for pid, d in tr.items():
        try:
            g2t[d.m_GameObject.path_id] = pid
        except Exception:
            pass
    memo = {}
    bodies = []
    for gid, g in go.items():
        name = g.m_Name or ""
        if not WATER_NAME.match(name):
            continue
        tid = g2t.get(gid)
        if tid is None:
            continue
        m = _transform_world(tr, tid, memo)
        pos = _apply(m, (0.0, 0.0, 0.0))
        items = []
        for center, size in boxes.get(gid, []):
            aabb = _box_world_aabb(m, center, size)
            items.append({
                "local_center": [round(center[0], 3), round(center[1], 3), round(center[2], 3)],
                "local_size": [round(size[0], 3), round(size[1], 3), round(size[2], 3)],
                "world_aabb": aabb,
                "water_top_y": aabb["ymax"],
            })
        bodies.append({
            "name": name,
            "kind": body_kind(name),
            "world": [round(pos[0], 3), round(pos[1], 3), round(pos[2], 3)],
            "boxes": items,
            "meshes": meshes.get(gid, []),
        })
    del env, tr, go
    return terrdatas, bodies


def level_number(terrain: str) -> int | None:
    """从 TerrainData 名提取地图编号：level_006 / level_12_terrain / level_001_2_lake_r。"""
    if not terrain:
        return None
    m = re.match(r"level_?(\d{1,3})", terrain, re.I)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def match_map_key(terrain: str, keys: list[str]) -> str | None:
    n = level_number(terrain)
    if n is None:
        return None
    tag = f"level_{n:03d}"
    for k in keys:
        if k.startswith(tag):
            return k
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--levels", nargs="*", default=None,
                    help="只处理指定 level 文件（默认 level0..level28）")
    args = ap.parse_args()
    if UnityPy is None:
        print("缺少 UnityPy：请先 pip install UnityPy", file=sys.stderr)
        return 2
    if not os.path.isdir(args.data_dir):
        print(f"找不到游戏数据目录：{args.data_dir}", file=sys.stderr)
        return 2

    maps_doc = json.load(open(os.path.join(SERVER_ROOT, "data", "templates", "maps.json"),
                              encoding="utf-8"))
    map_keys = sorted(maps_doc.get("maps") or {})
    levels = args.levels or [f"level{i}" for i in range(0, 29)]

    report = {"default_water_y": None, "maps": {}, "unmatched_levels": {}, "levels": {}}
    tops = []
    for lv in levels:
        path = os.path.join(args.data_dir, lv)
        if not os.path.exists(path) or os.path.getsize(path) < 100_000:
            continue
        terrain, bodies = probe_level(path)
        entry = {"terrain": terrain, "bodies": bodies}
        report["levels"][lv] = entry
        tops.extend(box["water_top_y"] for body in bodies if body["kind"] == "water"
                    for box in body["boxes"])
        key = None
        for td in terrain:
            key = match_map_key(td, map_keys)
            if key:
                break
        if key:
            cur = report["maps"].setdefault(key, {"level_file": lv, "terrain": terrain, "bodies": []})
            cur["bodies"].extend(bodies)
        else:
            report["unmatched_levels"][lv] = entry
        print(f"{lv:8s} terrain={terrain} bodies={len(bodies)} map={key}", flush=True)

    # 水面高度：所有水体盒顶的众数；同时检查是否全图一致。
    if tops:
        from collections import Counter
        common, count = Counter(round(t, 3) for t in tops).most_common(1)[0]
        report["default_water_y"] = common
        report["water_y_consistent"] = count == len(tops)
        report["water_y_values"] = sorted({round(t, 3) for t in tops})
    for key, m in report["maps"].items():
        vals = [box["water_top_y"] for body in m["bodies"] if body["kind"] == "water"
                for box in body["boxes"]]
        m["water_y"] = round(sum(vals) / len(vals), 3) if vals else report["default_water_y"]
        m["water_y_range"] = [min(vals), max(vals)] if vals else None
    report["_comment"] = (
        "水面高度来自 rf4_x64_Data/level* 场景的水体容器（p_water2/WATER2/_WATER/"
        "Crest_*/River Polygon）BoxCollider 世界包围盒顶面。客户端 "
        "deghjmihlcf_eioinjodlag 返回水体 Transform 世界 Y；RF4 所有水体盒顶=0。"
        "服务端算饵深：bait_depth_m = water_y - 14/7(bjgjacahgkn) 的钓组世界 y。"
    )
    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(f"\n写出 {args.out}")
    print(f"默认水面 Y={report['default_water_y']} 一致性={report.get('water_y_consistent')} "
          f"取值={report.get('water_y_values')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
