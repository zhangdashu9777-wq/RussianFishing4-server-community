"""Install a verified admin overlay into the existing, stopped Windows backend.

Run from the release folder. Does not start/stop services or restore databases.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ordinary(path):
    # Reject junctions/symlinks before traversing any installation path.
    for part in (path, *path.parents):
        if part.exists() and getattr(part.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("安装路径包含重解析点，请改用普通本地目录。")


def stopped(root):
    # Scope the check to this installation's interpreter. Do not block a
    # different RF4 checkout or mistake query errors for an online backend.
    script = """$ErrorActionPreference='Stop'; try {
 $python=Join-Path $env:RF4_ADMIN_INSTALL_ROOT 'python\\python.exe'
 $p=@(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
   $_.ExecutablePath -ieq $python -and $_.CommandLine -match 'run_server\\.py'
 }); if($p.Count){Write-Output ('PID='+(($p | ForEach-Object {$_.ProcessId}) -join ','));exit 2}
} catch {exit 3}
"""
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script],
                            capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
                            env=dict(os.environ, RF4_ADMIN_INSTALL_ROOT=str(root)))
    if result.returncode == 2:
        detail = result.stdout.decode("ascii", "replace").strip()
        raise ValueError("游戏后台子进程仍在运行（" + detail + "）。请以管理员身份运行 03-Stop-Backend.cmd，再检查安装。")
    if result.returncode:
        raise ValueError("无法查询后台进程（查询退出码 " + str(result.returncode) + "），请以管理员身份运行安装器。")
    probes = []
    try:
        for port in (18443, 19341, 18765):
            probe = socket.socket()
            probes.append(probe)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", port))
    except OSError:
        raise ValueError("游戏或管理端口仍被占用，请停止后台后安装。") from None
    finally:
        for probe in probes: probe.close()


def prepare_wrapper(raw):
    """Accept an exact existing admin argument without appending it twice."""
    text = raw.decode("utf-8-sig")
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines)
            if re.search(r"\$startInfo\.Arguments\s*=", line, re.I) and "run_server.py" in line.lower()]
    if len(hits) != 1:
        raise ValueError("未能唯一识别 Start-Backend.ps1 中的启动参数行，请提供包含 run_server.py 的那一行。")
    i = hits[0]
    match = re.fullmatch(r"(\s*\$startInfo\.Arguments\s*=\s*)(['\"])([^\r\n]*?)\2([ \t]*(?:#[^\r\n]*)?)(\r?\n)?", lines[i], re.I)
    if match is None or any(c in match[3] for c in ("$", "`")):
        raise ValueError("启动参数不是可识别的固定字符串，未修改，请提供包含 run_server.py 的那一行。")
    arguments = match[3]
    if not re.search(r"(?:^|\s)--deny-local-debug(?:\s|$)", arguments) or not re.search(r"(?:^|\s)--enable-registration(?:\s|$)", arguments):
        raise ValueError("启动脚本与当前部署不一致，未修改。")
    if "--admin-port" in arguments:
        if len(re.findall(r"--admin-port", arguments)) != 1 or not re.search(r"(?:^|\s)--admin-port\s+18765(?:\s|$)", arguments):
            raise ValueError("已有管理端口并非唯一的18765，请先核对，不自动改写。")
        return raw, True
    arguments = arguments.rstrip() + " --admin-port 18765"
    lines[i] = match[1] + match[2] + arguments + match[2] + match[4] + (match[5] or "")
    return "".join(lines).encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf8"), False


def main():
    parser = argparse.ArgumentParser(description="安装 RF4 管理模块，不启动或停止服务器")
    parser.add_argument("--root", type=Path, default=Path("C:/RF4Remote"))
    parser.add_argument("--apply", action="store_true", help="执行安装；省略时只检查")
    args = parser.parse_args()
    if os.name != "nt": raise ValueError("此安装器用于 Windows 服务器。")
    root = args.root.resolve()
    ordinary(root)
    package = Path(__file__).resolve().parent
    manifest = json.loads((package/"Install-Manifest.json").read_text(encoding="utf8"))
    app = root/"project/rf4-server"
    wrapper = root/"Start-Backend.ps1"
    if not (app/"run_server.py").is_file() or not wrapper.is_file():
        raise ValueError("找不到现有 RF4Remote 服务端及启动脚本。")
    ordinary(wrapper)
    wrapper_raw = wrapper.read_bytes()
    updated_wrapper, wrapper_ready = prepare_wrapper(wrapper_raw)
    entries = []
    for entry in manifest["files"]:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("安装清单路径无效。")
        source, target = package/"backend"/relative, app/relative
        ordinary(source); ordinary(target)
        if not target.resolve().is_relative_to(app.resolve()):
            raise ValueError("安装路径越界。")
        if digest(source) != entry["sha256"]:
            raise ValueError("安装文件校验失败：" + str(relative))
        if target.is_file() and digest(target) == entry["sha256"]:
            continue  # Already installed; preserve the file byte for byte.
        expected = entry["base_sha256"]
        if (expected is None and target.exists()) or (expected is not None and (not target.is_file() or digest(target) != expected)):
            raise ValueError("服务器文件与144b719基线不同，未覆盖：" + str(relative))
        entries.append((source, target, relative))
    if not entries and wrapper_ready:
        print("SUCCESS: 管理模块及 --admin-port 18765 已全部安装，文件校验通过，无需重复安装。")
        print("下一步：启动游戏后台；成功启动后才会生成 data/admin-control.json 文件。")
        print("如果启动后仍没有，请检查 data/logs/backend-stderr.log。")
        return
    stopped(root)
    print("检查通过：目标", root, "待安装文件数", len(entries), "；管理端口为18765（已有参数保留）。")
    if not args.apply:
        print("当前仅检查，未修改服务器。")
        return
    stopped(root)
    backup = root/("admin-install-backup-"+time.strftime("%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:8])
    ordinary(backup)
    backup.mkdir()
    shutil.copy2(wrapper, backup/"Start-Backend.ps1")
    changed = []
    db = app/"data/accounts.db"
    ordinary(db)
    if db.exists():
        # SQLite backup includes WAL contents; no state module is imported.
        with sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True) as source:
            with sqlite3.connect(backup/"accounts.db") as destination:
                source.backup(destination)
                if destination.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("数据库备份检查失败，未开始替换代码。")
    try:
        for source, target, relative in entries:
            saved = backup/"files"/relative
            existed = target.exists()
            if existed:
                saved.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(target, saved)
            changed.append((target, saved, existed))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if digest(source) != digest(target): raise ValueError("写入校验失败。")
        wrapper.write_bytes(updated_wrapper)
    except BaseException:
        wrapper.write_bytes(wrapper_raw)
        for target, saved, existed in reversed(changed):
            if existed: shutil.copy2(saved, target)
            elif target.is_file(): target.unlink()  # Only a known newly installed file.
        print("安装失败，原代码已恢复；数据库未回滚。备份：", backup)
        raise
    print("安装成功。备份保存在：", backup)
    print("请通过原计划任务或管理软件启动后台，再打开 data/admin-control.json 连接管理端。")
    print("未启动、停止或重启任何服务；未修改玩家余额或等级。")


if __name__ == "__main__":
    try: main()
    except Exception as error:
        print("安装停止：", error)
        sys.exit(1)
