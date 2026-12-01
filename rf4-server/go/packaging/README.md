# 打包与离线验包

此目录将调用者单独提供的 Linux amd64 服务端程序打包为 Debian 软件包。程序安装到 `/usr/bin/rf4-go`，管理命令为 `rf4-go-admin`。运行服务所需的数据与配置由使用者单独准备。

```sh
python3 build_deb.py ./dist --binary /path/to/your/linux-amd64-server
sh test_deb.sh ./dist/rf4-go_0.2.0+20261201.1+public.1_amd64.deb
```

验包命令需要 Linux 上的 `dpkg-deb` 和 `md5sum`，检查架构、可执行权限及文件摘要。
