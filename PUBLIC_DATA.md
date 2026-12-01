# Go 嵌入资源清单

目标版本为 `f82ea4c`。公开快照收录 2 份完整资源和 8 份保留部分字段的资源。其余 10 份缺失。

下列文件原先均位于 rf4-server/go/。依据包括 go/generate_cast.py、go/testdata/export_*.py、Python 侧数据来源字段及实际解压内容。

| 文件 | 公开内容 | 来源与取舍 |
| --- | --- | --- |
| skill_bonus.json | 完整 | export_skill_bonus.py 将 Python 服务端技能类别、倍率与本服调参表导出，不依赖玩家存档。 |
| skill_layout.json | 完整 | 签名由参考模板的单向摘要、服务端所用类型 ID、字段偏移、阈值和上限组成。实际模板字节另行提供。 |
| cast_defaults.json | rules | generate_cast.py 从本服技能实现生成抛竿规则，排除 captured 和 factory 中的捕获实例及物品模板。 |
| part_swap.json.gz | compat、custom | export_part_swap.py 的 compat 从上游 MIT 兼容表过滤而成，custom 是本服自行定义的装备。模板布局、原始配件定义、BOM 和整张变体表未收入。 |
| record_boards.json | aliases | export_boards.py 采用本服 fishids.py 对八个历史系统 ID 的拼写转换；其余字段引用客户端竿型索引和本地化表。 |
| rig_parts.json.gz | limits | export_rig_parts.py 从本服 wear.LIMITS 和 wear_factor 导出磨损限制。其他字段包含客户端钓组映射及模板 GUID、布局。 |
| scene_data.json | rules | export_scene.py 读本服天气规则。其余字段引用客户端地图模板、片段、装备槽或档案响应。 |
| shop_rules.json.gz | custom、prefix、exceptions、context、priceOffset | export_shops.py 输出本服自定义商品、路由规则及由序列化器为测试常量构造的价格上下文。客户端物品、店铺和全量价格目录未收入。 |
| ticket_data.json | types、layout | export_tickets.py 核对车船票类型、激活标记和时间字段的数字偏移。排除通过物品模板构造的十六进制占位票。 |
| weekly_catalog.json | 每周饵盘的鱼种、水层、味型及拟饵系列等 | content_hash 与五份项目维护表格编译的 bait_catalog 相符，原哈希在此用作种子兼容值。去除鱼种的地图本地化显示串和由客户端导出 CSV 对照出的普通饵 ID。普通饵对应的蹲星抽取与原始版本有差异。 |
| backpack_data.json | 未收入 | export_backpack.py 的大部分内容是初始背包、商品原始序列化模板；另有静态客户端常量与钓组映射。 |
| box_data.json.gz | 未收入 | export_boxes.py 的开盒目录读取从实际客户端提取的物品盒内容及数量。 |
| kit_data.json.gz | 未收入 | export_kits.py 依赖从客户端导出的 item_kits 套装物品目录。 |
| craft_render.json.gz | 未收入 | export_craft_render.py 遍历物品模板、制作定义及样例鱼标本，生成物含原始物品字节与完整目录。 |
| lure_hook_data.json.gz | 未收入 | export_lure_hooks.py 使用整套模板，并保存嵌套鱼钩元素。 |
| repair_parts.json.gz | 未收入 | export_repair.py 遍历实际模板，建立原厂配件和实例标识定位表。 |
| retired_baits.json | 未收入 | export_retired_baits.py 直接取起始背包实例模板的原始 GUID。 |
| shop_factory.json.gz | 未收入 | 逐物品的完整原厂序列化模板、嵌套数据及字段映射。 |
| strength_patches.json.gz | 未收入 | export_strength.py 对完整物品模板逐个比较后保存修改内容。 |
| touch_ticks.json.gz | 未收入 | export_touch.py 遍历背包模板，索引所有实例内嵌物品的时间位置，包含起始模板的实例标识。 |
