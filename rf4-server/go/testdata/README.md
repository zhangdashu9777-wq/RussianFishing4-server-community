# Go 与 Python 的对照数据生成器

这里的 Python 脚本根据本机提供的服务端定义、模板与合成测试账号生成回归数据。有些脚本在导入时即操作数据库。请在临时工作副本中使用脚本文件头指定的离线测试入口，生成的数据会写入该副本。生成的文件包含哪些数据取决于本机提供的定义和模板。

依赖初始背包模板的三个生成器从环境变量读取本机测试模板的物品标识。

| 生成器 | 需要的环境变量 |
| --- | --- |
| `export_cast.py` | `RF4_FIXTURE_ROD_GUID`、`RF4_FIXTURE_REEL_GUID` |
| `export_consume.py` | `RF4_FIXTURE_BLOODWORM_GUID` |
| `export_pack_ops.py` | `RF4_FIXTURE_BREAD_GUID` |

各变量取对应测试物品的 UUID。部分导出器依赖前一步生成的背包、商店或钓具模板。公开仓库中缺少这些数据时，对照生成和相应的完整回归无法运行。
