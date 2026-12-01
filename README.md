# Go 服务端支线

该分支公开原 `go支线` 在 `f82ea4ca1c16fe38623e91ca53cc35a089a70e45` 的 Go 移植代码。源码位于 [rf4-server/go](rf4-server/go)，包含账号与库存、抛竿和咬钩、上鱼结算、资格奖励、修理、商店、聊天及比赛逻辑。

## 运行离线测试

从本分支根目录执行以下命令。这组测试使用 Go 标准库和合成数据，无需游戏客户端。发布时使用 Go 1.25.14，在关闭模块下载的环境中运行，**3 项全部通过**。

```sh
cd rf4-server/go
go test -v -count=1 scrypt.go scrypt_test.go pypow.go pyformat.go rodtype.go offline_snapshot_test.go
```

三项测试分别校验密码派生结果与 Python 对照值、跨语言数值兼容、合成钓竿定义的类别判断。

## 构建与源码范围

常规的 `go test ./...` 在加载 `go:embed` 资源时停止，本次复测首先报告缺少 `backpack_data.json`。原代码引用 20 份嵌入资源。公开版本收录 2 份完整资源、8 份资源中的可公开字段，其余 10 份缺失，涉及背包、商店、制作等功能。[逐文件清单](PUBLIC_DATA.md)原网络启动入口和客户端联机所需材料也未收录，因此此版本不能直接构建为可部署的服务器。

公开版包括 Go 核心业务代码和回归用例、43 个对照数据导出脚本、Debian 打包工具和 Windows 管理端 C# 源码。核心保留账号、管理、断线状态、目录、聊天和结算等模块，带有玩家信息的用例采用合成样本。[导出工具](rf4-server/go/testdata/README.md) · [打包与验包](rf4-server/go/packaging/README.md)

### 继承的 Python 后端

`rf4-server/rf4server/`、`rf4-server/rf4state/`、`rf4-server/rf4admin/` 和 `rf4-server/rf4gateway/` 保存本分支继承的业务、持久化、管理和注册代码。市场定价、货架过滤、处理器和对应测试按 Go 分支自己的版本迁移，可与 Python 测试线对照。在 `rf4-server/` 目录运行 `python -B tools/run_public_tests.py` 可验证公开的离线用例，本次 **109 项全部通过**。

项目自有部分采用 [0BSD](LICENSE)。搏鱼相关的上游实现保留 MIT 许可，天气随机数参考算法附有三条款 BSD 声明。[第三方声明](THIRD_PARTY.md) · [原分支贡献者](CONTRIBUTORS.md) · [已知问题](KNOWN_ISSUES.md) · [仓库首页](https://github.com/zhangdashu9777-wq/RussianFishing4-server-community)
