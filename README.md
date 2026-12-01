# Python 服务端测试支线

本分支公开原 `test-baseline` 在 `ba036dc465cfe0643050ea19ba01d6673f30ad9e` 的服务端业务代码。钓鱼、装备、商店和奖励逻辑位于 `rf4-server/rf4server/`，账号、库存、技能、记录和奖励的持久化逻辑位于 `rf4-server/rf4state/`。

## 运行离线测试

使用 Python 3.12，在本分支根目录执行以下命令。附带的用例只依赖 Python 标准库。

```sh
cd rf4-server
python -B tools/run_public_tests.py
```

本次在独立副本中运行，**109 项全部通过**，测试覆盖咬钩、技能、聊天、搏鱼、鱼护、钓线与装备磨损、钓竿状态、协议类型和体力。Windows 管理端的技能编辑界面另有 5 项测试通过。可运行 `python -B -m unittest discover -s tests -p test_admin_skill_editor.py` 单独复测管理界面。

## 快照范围

源码保留原有目录，包括业务处理器、账号和库存持久化、本地管理端、注册与设备票据模块、回归用例和业务数据工具。项目自有数据包括鱼价、搏鱼、经验、卡牌、装备、天气及旅行租赁预设。更多历史用例位于 `tests/` 和 `tools/`，其中一部分需要另行准备的游戏目录与模板。

业务异常编码与本地管理接口已保留。客户端登录桥、原始抓包和部署身份文件未随源码公开。部分业务模块仍依赖完整物品目录、协议布局和模板，此快照无法单独启动完整联机服务。

项目自有部分采用 [0BSD](LICENSE)。搏鱼曲线、体力算法和维修配件兼容表中使用的上游材料保留原 MIT 许可。[第三方声明](THIRD_PARTY.md) · [原分支贡献者](CONTRIBUTORS.md) · [已知问题](KNOWN_ISSUES.md) · [仓库首页](https://github.com/zhangdashu9777-wq/RussianFishing4-server-community)
