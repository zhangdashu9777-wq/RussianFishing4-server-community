# Russian Fishing 4 社区服务端源码

这里公开项目自有的服务端源码，供研究钓鱼逻辑、维护代码和运行离线测试。选择下方分支查看源码、第三方声明和本次验证结果。

| 分支 | 主要内容 | 原分支版本 |
| --- | --- | --- |
| [go支线](https://github.com/zhangdashu9777-wq/RussianFishing4-server-community/tree/go%E6%94%AF%E7%BA%BF) | Go 移植，包括钓组、咬钩、技能、商店及结算逻辑 | `f82ea4c` |
| [test-baseline](https://github.com/zhangdashu9777-wq/RussianFishing4-server-community/tree/test-baseline) | Python 测试线，包括状态持久化、钓鱼规则、奖励和回归测试 | `ba036dc` |

两条公开分支均从经过筛选的源码快照开始。公开内容不含游戏客户端、提取的客户端资源、登录替代组件、私有仓库历史或安装包。单独克隆源码无法直接部署整套游戏服务。

## 贡献与许可

原分支提交署名包括 zhangdashu9777-wq、ruokeai、courver 和 Codex。项目自有源码采用 **BSD Zero Clause（0BSD）**，可自由使用、修改、再分发和商用，下游无需保留署名。第三方材料继续适用各自许可证。[贡献人员与来源](CONTRIBUTORS.md) · [0BSD 全文](LICENSE)

## 当前问题

Go 比赛排名和部分创建选项仍不完整，Python 有部分配件映射与资格界面行为待验证。两条分支的已知限制、历史验证与本次验证范围见[问题清单](KNOWN_ISSUES.md)。
