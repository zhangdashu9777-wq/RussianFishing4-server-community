"""从 F_DATA 生成全地图的随机发鱼配置（data/bite_random.json）。

数据来源：

* ``data/F_DATA/map_fish_manual.json`` —— 每张图的鱼种池（客户端
  ``zh_CN items`` 的协议 id）和地图中文名；
* ``data/fish_prices.json``（由 ``鱼种体重表.xlsx`` 编译）—— 每条鱼的
  达标/星鱼/蓝冠/最大重量、稀有标注。

生成规则：

* 一图（克马羚诺也湖）的 ``species_weights`` 是**人工指定**的（鲤科/狗鱼/
  小鱼高、鲶鱼中、稀有低），写死在 ``MANUAL_WEIGHTS`` 里，重跑脚本不会
  被覆盖；
* 其它地图按体重表里「稀有标注」列自动分配：普通 10、稀有 2、
  最稀有（罕见）0.5；
* 稀有度概率带（不达标 5~7%、星鱼 2~8%、蓝冠 = 星鱼率 × 1~3%）走
  ``biterandom`` 的默认值，所有地图一致，所以配置里不重复写；
* ``level_ban``（封禁图）和 ``level_tutorial``（教程图）跳过——前者不该
  有鱼，后者会干扰新手任务流程；想开的话手动加进去。

用法::

    python tools/build_bite_random.py
"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANUAL = os.path.join(ROOT, "data", "F_DATA", "map_fish_manual.json")
PRICES = os.path.join(ROOT, "data", "fish_prices.json")
OUT = os.path.join(ROOT, "data", "bite_random.json")

# 一图的人工权重：按用户口径「鲤科 / 狗鱼 / 小鱼高权重，鲶鱼中权重，
# 稀有低权重」。值为相对权重，不必凑 100。
MANUAL_WEIGHTS: dict[str, dict[str, float]] = {
    "level_001_lake": {
        # 鲤科（10 种）
        "carp": 10, "m_carp": 8, "crucian": 12, "c.carp": 10, "tench": 8,
        "bream": 8, "s.bream": 7, "e.chub": 7, "s.orfe": 8, "c.roach": 12,
        # 狗鱼
        "n.pike": 18,
        # 小鱼（6 种）
        "perch": 10, "a.sleeper": 6, "frog": 8, "ruffe": 8, "c_bleak": 10,
        "vjun": 8,
        # 鲶鱼（中）
        "w_catfish": 6,
        # 稀有（低）
        "g_tench": 0.6, "midori_g": 0.4,
    },
}

# 稀有标注 → 权重
WEIGHT_NORMAL = 10.0
WEIGHT_RARE = 2.0
WEIGHT_ULTRA = 0.5

# 不配随机发鱼的地图
SKIP_PLACES = {
    "level_ban": "封禁图，不该有鱼",
    "level_tutorial": "教程图，会干扰新手任务流程",
}

NOTE = (
    "随机发鱼配置（热加载，改完不用重启）。一图的 species_weights 是人工"
    "指定，其余地图由 tools/build_bite_random.py 按体重表的稀有标注自动"
    "生成（普通 10 / 稀有 2 / 最稀有 0.5）。稀有度概率带用 biterandom 的"
    "默认值：不达标 5~7%、星鱼 2~8%、蓝冠 = 星鱼率 × 1~3%，剩余为达标。"
    "重量区间取该鱼种在体重表里的四条线，蓝冠上界 = 表里的最大重量。"
    "刚体质量（14/14 的 daknlhmlpbj）直接用真实重量，与官服一致，不再封顶。"
)


def load_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def weight_for(rarity: str | None) -> float:
    if rarity == "罕见":
        return WEIGHT_ULTRA
    if rarity == "稀有":
        return WEIGHT_RARE
    return WEIGHT_NORMAL


def main() -> int:
    manual = load_json(MANUAL)
    prices = load_json(PRICES).get("places") or {}
    places: dict[str, dict] = {}
    skipped: list[str] = []
    for place, info in manual.items():
        if place in SKIP_PLACES:
            skipped.append(f"{place}（{SKIP_PLACES[place]}）")
            continue
        rows = prices.get(place) or {}
        fish = [f for f in (info.get("fish") or []) if f.get("id")]
        if not fish:
            skipped.append(f"{place}（没有鱼种标注）")
            continue
        if place in MANUAL_WEIGHTS:
            weights = dict(MANUAL_WEIGHTS[place])
        else:
            weights = {}
            for item in fish:
                sid = str(item["id"])
                row = rows.get(sid) or {}
                if not row.get("trophy_kg"):
                    continue          # 没阈值就抽不出来，直接不收
                weights[sid] = weight_for(row.get("rarity"))
        if not weights:
            skipped.append(f"{place}（鱼种都没有体重阈值）")
            continue
        places[place] = {
            "_note": "%s（%s）：%d 种鱼" % (
                info.get("name_cn") or place, info.get("name_en") or "",
                len(weights)),
            "enabled": True,
            "species_weights": weights,
        }
    out = {"_note": NOTE, "enabled": True, "places": places}
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    print("写入 %s" % OUT)
    print("地图 %d 张，鱼种 %d 条" % (
        len(places), sum(len(v["species_weights"]) for v in places.values())))
    for place, conf in places.items():
        print("  %-26s %3d 种" % (place, len(conf["species_weights"])))
    if skipped:
        print("跳过：")
        for item in skipped:
            print("  - " + item)
    return 0


if __name__ == "__main__":
    sys.exit(main())
