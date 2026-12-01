# 第三方许可

Go 分支的鱼体力、抗疲劳参数和搏鱼曲线选择逻辑移植自 Python 测试支线。`rf4-server/go/bite_rules.go` 与 `rf4-server/go/bite_pick.go` 接入的这部分逻辑引用了 `glance522/rf4_server_simulator` 的实现和数值。相关部分沿用 MIT 许可证，版权所有者为 2026 fish-localserver-simulate contributors。分发这些部分时请保留版权和许可声明。[上游项目](https://github.com/glance522/rf4_server_simulator) · [MIT 许可全文](LICENSES/glance522-rf4-server-simulator-MIT.txt)

Go 的直接依赖为 `github.com/google/uuid` 和 `modernc.org/sqlite`。依赖源码由 Go 模块系统另行获取，各模块按自己的许可证分发。可在模块清单中查看直接依赖和间接依赖的版本。[go.mod](rf4-server/go/go.mod)

天气模块 `rf4-server/go/scene_weather.go` 用 MT19937 复现 Python 随机序列。随附参考算法作者 Makoto Matsumoto 和 Takuji Nishimura 的三条款 BSD 版权与许可声明。[参考实现](https://github.com/python/cpython/blob/v3.12.0/Modules/_randommodule.c) · [BSD 许可全文](LICENSES/MT19937-BSD.txt)

本支继承的 Python 模块 `rf4server/fishstamina.py`、`rf4server/biteforce.py`、`rf4server/biterandom.py` 中的上游部分，以及 `data/fight_curves_sets.json`、`data/compat_parts.json`、`data/fish_pull_k.json` 和 `go/part_swap.json.gz` 的 `compat` 表，源自上述 MIT 项目。这些路径均相对于 `rf4-server/`。[随附的 MIT 许可](LICENSES/glance522-rf4-server-simulator-MIT.txt)
