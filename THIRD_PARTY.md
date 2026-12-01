# 第三方版权与许可

测试支线的鱼体力、搏鱼曲线和部件兼容表使用了上游项目的代码、算法或数据。以下文件所含上游部分继续适用 MIT 许可证。

| 发布文件 | 采用的上游材料 |
| --- | --- |
| `rf4-server/rf4server/fishstamina.py` | 鱼种体力、疲劳系数及曲线池 |
| `rf4-server/rf4server/biteforce.py` | 搏鱼阶段的曲线池和校准 |
| `rf4-server/rf4server/biterandom.py` | 鱼体力和抗疲劳计算 |
| `rf4-server/data/fight_curves_sets.json` | 上游的同名曲线表，来源记录在文件的 `_source` 字段 |
| `rf4-server/data/compat_parts.json` | 上游 `server_data/compat_parts.json` 中的部件兼容表，原测试线维修说明记录了来源 |
| `rf4-server/data/fish_pull_k.json` | 根据上游观测拟合的搏鱼参数 |

Copyright (c) 2026 fish-localserver-simulate contributors. [上游项目](https://github.com/glance522/rf4_server_simulator) · [随附的完整 MIT 许可证](LICENSES/glance522-rf4-server-simulator-MIT.txt)
