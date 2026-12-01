# Python 服务端测试支线

本分支公开原 `test-baseline` 在 `ba036dc465cfe0643050ea19ba01d6673f30ad9e` 的服务端业务代码。钓鱼、装备、商店和奖励逻辑位于 `rf4-server/rf4server/`，账号、库存、技能、记录和奖励的持久化逻辑位于 `rf4-server/rf4state/`。

## 运行离线测试

使用 Python 3.12，在本分支根目录执行以下命令。附带的用例只依赖 Python 标准库。

```sh
cd rf4-server
python -B -m unittest discover -s tests
```

本次在干净副本中运行 9 个测试文件，**85 项全部通过**。这些用例覆盖咬钩后的技能状态、聊天缓存、搏鱼、鱼护存放时间、钓线损失与装备磨损、协议基础类型、教程地点和体力状态。

## 快照范围

共收录 90 个运行模块、9 个测试文件和 8 份配置或数据。源码保留原有目录。公开版的 `rf4proto/wire.py` 保留了业务异常和错误序列化。`data/fish_economy_rules.json` 保留项目的定价规则，移除了外部网站汇编的价格与重量参考表。

原分支的网络启动入口、客户端资源、抓包模板和部署身份文件未收录。部分业务模块依赖完整物品目录、协议布局或历史模板，因此此快照适合源码开发及上述离线测试，不能单独启动完整联机服务。

项目自有部分采用 [0BSD](LICENSE)。搏鱼曲线、体力算法和维修配件兼容表中使用的上游材料保留原 MIT 许可。[第三方声明](THIRD_PARTY.md) · [原分支贡献者](CONTRIBUTORS.md) · [已知问题](KNOWN_ISSUES.md) · [仓库首页](https://github.com/zhangdashu9777-wq/RussianFishing4-server-community)
