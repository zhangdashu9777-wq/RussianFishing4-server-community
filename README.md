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

常规的 `go test ./...` 在加载 `go:embed` 资源时停止，本次复测首先报告缺少 `backpack_data.json`。源码中共有 20 个嵌入资源路径未随快照分发，涉及背包、商店、制作等功能。原网络启动入口和客户端联机所需材料也未收录，因此此版本不能直接构建为可部署的服务器。

在原 Go 模块的源码和模块清单中，117 个文件逐字节保留，8 个文件经过局部裁剪或换用合成样本。原启动入口和对应的握手测试未收录。公开版另附一个可独立运行的测试文件 `offline_snapshot_test.go`。

项目自有部分采用 [0BSD](LICENSE)。搏鱼相关的上游实现保留 MIT 许可，天气随机数参考算法附有三条款 BSD 声明。[第三方声明](THIRD_PARTY.md) · [原分支贡献者](CONTRIBUTORS.md) · [已知问题](KNOWN_ISSUES.md) · [仓库首页](https://github.com/zhangdashu9777-wq/RussianFishing4-server-community)
