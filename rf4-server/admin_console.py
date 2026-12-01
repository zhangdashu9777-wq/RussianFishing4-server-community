"""Native Windows operator console. Talks only to the local authenticated API."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import urllib.error
import urllib.request
import uuid

LABELS = {
    "credit_silver": "增加银币", "debit_silver": "扣除银币", "credit_gold": "增加金币",
    "debit_gold": "扣除金币", "set_level": "设置等级", "add_xp": "增加经验",
    "confine": "强制移入惩戒池塘", "release": "解除惩戒并送回", "teleport": "强制传送地图",
    "ban": "封禁账号", "unban": "解除封禁", "mute": "禁言", "unmute": "解除禁言",
    "kick": "踢下全部会话", "set_skill": "设置技能熟练度", "reset_points": "重置已分配技能点",
    "rename": "修改游戏昵称", "reset_password": "重置登录密码", "premium": "设置会员天数",
    "revoke_login": "撤销自动登录", "grant_item": "发放物品",
}
FIELDS = {
    "credit_silver": [("amount", "银币数量", "100")],
    "debit_silver": [("amount", "银币数量", "100")],
    "credit_gold": [("amount", "金币数量（原生整数单位）", "100")],
    "debit_gold": [("amount", "金币数量（原生整数单位）", "100")],
    "set_level": [("level", "目标等级（经验同步到该级起点）", "10")],
    "add_xp": [("amount", "增加的经验值", "1000")],
    "confine": [("minutes", "时长（分钟，0为永久）", "60")],
    "ban": [("minutes", "时长（分钟，0为永久）", "1440")],
    "mute": [("minutes", "时长（分钟，0为永久）", "60")],
    "teleport": [("place", "目标地图", "level_001_lake")],
    "set_skill": [("category", "技能类别", "1"), ("progress", "目标熟练度（%）", "100")],
    "rename": [("name", "新游戏昵称", "")],
    "reset_password": [("password", "新密码（至少8位）", "")],
    "premium": [("days", "会员天数（0为取消）", "30")],
    "grant_item": [("item_id", "物品 systemId（可在玩家数据页查询）", "bloodworm"), ("count", "数量（1~100）", "1")],
}
HELP = {
    "confine": "保存原地图并持续限制切图。在线玩家会断开连接，重新登录进入惩戒池塘。",
    "release": "解除限制并恢复原地图。定时惩戒到期后，重新进图也会自动恢复。",
    "set_level": "累计经验同步为目标等级的起始经验；降级若技能点超额，需先重置技能点。",
    "grant_item": "发放可由服务端构造的真实物品；不创建随机鱼获、鱼卡或虚构奖励来源。",
    "reset_points": "只清除已分配的技能点，保留技能熟练度及历史鱼获。",
    "reset_password": "重置密码并撤销旧自动登录凭据。新密码不会写入操作记录。",
    "credit_gold": "填写与服务端 accounts.gold 一致的原生整数单位；按原值增加，不做隐式倍率换算。",
}
SKILL_NAMES = {
    1: "浮子钓鱼", 2: "纺车钓法", 3: "水底钓鱼", 4: "捕获鱼饵", 5: "操船",
    6: "烹调术", 7: "配置诱饵", 8: "制作拟饵", 9: "原生类别9", 10: "原生类别10", 11: "海洋钓鱼",
}
# Desktop fallback for the existing 1.0 API; the server always validates caps.
SKILL_CAPS = {category: (200 if category in (1, 2, 3, 11) else 1000 if category == 6 else 10000)
              for category in SKILL_NAMES}
SKILL_CHOICES = [f"{category} · {name}" for category, name in SKILL_NAMES.items()]
SKILLS = " · ".join(SKILL_CHOICES)


def skill_category(choice):
    if choice not in SKILL_CHOICES:
        raise ValueError("请选择有效的技能类别。")
    return int(choice.split(" · ", 1)[0])


def skill_progress(value, category):
    progress = float(value)
    if not math.isfinite(progress) or not 0 <= progress <= SKILL_CAPS[category]:
        raise ValueError(f"{SKILL_NAMES[category]}熟练度须为0~{SKILL_CAPS[category]}%。")
    return progress


def stamp(value):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(value)) if value else "—"


class ApiRejected(ValueError):
    """A request definitely rejected before account changes committed."""


def api_call(config, route, data=None):
    if config.get("host") != "127.0.0.1" or type(config.get("port")) is not int or not 1 <= config["port"] <= 65535:
        raise ValueError("管理端只连接服务器本机 127.0.0.1。请在服务器远程桌面运行本软件。")
    token = config.get("token")
    if not isinstance(token, str) or len(token) < 32:
        raise ValueError("配置缺少有效管理密钥。")
    request = urllib.request.Request(f"http://127.0.0.1:{config['port']}{route}",
        data=json.dumps(data or {}, ensure_ascii=False, allow_nan=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"}, method="POST")
    # Never send local credentials through an environment-configured HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as response:
            return json.load(response)["result"]
    except urllib.error.HTTPError as exc:
        try:
            detail = json.load(exc).get("error", str(exc.code))
        except (ValueError, OSError):
            detail = "管理接口返回错误。"
        raise (ApiRejected(detail) if exc.code < 500 else ValueError(detail)) from None


class Console(tk.Tk):
    def __init__(self, config_path=None):
        super().__init__()
        self.title("RF4 服务器管理中心 1.0.3")
        self.geometry("1260x840")
        self.minsize(1100, 760)
        self.configure(bg="#eef2f7")
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.events = queue.Queue()
        self.config_data = None
        self.selected = None
        self.skill_values = {}
        self.offset = 0
        self.search_rows = []
        self.maps = []
        self.pending = None
        self.busy = False
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._style()
        self._build()
        self.after(80, self.poll)
        if config_path:
            self.after(100, lambda: self.load_config(config_path))

    def _style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Microsoft YaHei UI", 10), background="#eef2f7")
        style.configure("TButton", padding=(12, 7))
        style.configure("Accent.TButton", foreground="white", background="#126b89")
        style.map("Accent.TButton", background=[("active", "#0b536f")])
        style.configure("TNotebook.Tab", padding=(20, 11))
        style.configure("Treeview", rowheight=29, background="white", fieldbackground="white")
        style.configure("Treeview.Heading", padding=(5, 8), background="#dde6ef")
        style.configure("Header.TLabel", font=("Microsoft YaHei UI", 23, "bold"), foreground="#163d52")
        style.configure("Small.TLabel", foreground="#526779")

    def _build(self):
        header = ttk.Frame(self, padding=(24, 18))
        header.pack(fill="x")
        ttk.Label(header, text="RF4 服务器管理中心", style="Header.TLabel").pack(side="left")
        ttk.Button(header, text="打开管理连接配置", command=self.choose_config).pack(side="right")
        self.summary = tk.StringVar(value="未连接 · 在服务器上打开 data/admin-control.json")
        ttk.Label(self, textvariable=self.summary, padding=(26, 0, 20, 14), style="Small.TLabel").pack(fill="x")
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=20, pady=(0, 10))
        players = ttk.Frame(self.tabs, padding=14)
        audit = ttk.Frame(self.tabs, padding=14)
        logs = ttk.Frame(self.tabs, padding=14)
        maintenance = ttk.Frame(self.tabs, padding=22)
        player_data = ttk.Frame(self.tabs, padding=14)
        for frame, label in [(players, "玩家与操作"), (audit, "操作记录"), (logs, "运行日志"), (maintenance, "服务器与备份")]:
            self.tabs.add(frame, text=label)
        self.tabs.add(player_data, text="玩家数据")
        searchbar = ttk.Frame(players)
        searchbar.pack(fill="x", pady=(0, 12))
        self.query = tk.StringVar()
        ttk.Label(searchbar, text="账号 / 昵称 / 玩家ID").pack(side="left")
        entry = ttk.Entry(searchbar, textvariable=self.query, width=26)
        entry.pack(side="left", padx=10)
        entry.bind("<Return>", lambda _: self.search(0))
        ttk.Button(searchbar, text="搜索", command=lambda: self.search(0)).pack(side="left")
        ttk.Button(searchbar, text="上一页", command=lambda: self.search(max(0, self.offset - 100))).pack(side="left", padx=(16, 4))
        ttk.Button(searchbar, text="下一页", command=lambda: self.search(self.offset + 100)).pack(side="left")
        self.page_label = tk.StringVar(value="每页100人")
        ttk.Label(searchbar, textvariable=self.page_label).pack(side="left", padx=12)
        self.players = self.tree(players, [("userid", "玩家ID", 90), ("name", "昵称", 140),
            ("login_name", "登录账号", 140), ("level", "等级", 60), ("money", "银币", 100),
            ("gold", "金币原值", 90), ("online", "连接", 65), ("policy", "限制状态", 130)], height=6)
        self.players.bind("<<TreeviewSelect>>", self.select_player)
        lower = ttk.Panedwindow(players, orient="horizontal")
        lower.pack(fill="both", expand=True, pady=(14, 0))
        left, right = ttk.Frame(lower, padding=8), ttk.Frame(lower, padding=8)
        lower.add(left, weight=1); lower.add(right, weight=1)
        ttk.Label(left, text="玩家详情", font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
        self.details = tk.Text(left, height=10, width=44, wrap="word", font=("Microsoft YaHei UI", 10), relief="flat", padx=10, pady=10)
        self.details.pack(fill="both", expand=True, pady=8)
        action_bar = ttk.Frame(right); action_bar.pack(fill="x")
        ttk.Label(action_bar, text="管理操作", font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        ttk.Button(action_bar, text="修改熟练度", command=self.edit_skill).pack(side="right")
        self.action = tk.StringVar(value=LABELS["credit_silver"])
        combo = ttk.Combobox(right, textvariable=self.action, values=list(LABELS.values()), state="readonly")
        combo.pack(fill="x", pady=8); combo.bind("<<ComboboxSelected>>", lambda _: self.make_fields())
        self.fields_frame = ttk.Frame(right); self.fields_frame.pack(fill="x")
        self.help = tk.StringVar()
        ttk.Label(right, textvariable=self.help, wraplength=480, style="Small.TLabel").pack(fill="x", pady=7)
        ttk.Label(right, text="操作人 / 原因（必填）").pack(anchor="w")
        line = ttk.Frame(right); line.pack(fill="x", pady=5)
        self.operator = tk.StringVar(value=os.environ.get("USERNAME", "Administrator"))
        self.reason = tk.StringVar()
        ttk.Entry(line, textvariable=self.operator, width=16).pack(side="left", padx=(0, 8))
        ttk.Entry(line, textvariable=self.reason).pack(side="left", fill="x", expand=True)
        buttons = ttk.Frame(right); buttons.pack(fill="x", pady=8)
        self.apply_button = ttk.Button(buttons, text="预览并执行", style="Accent.TButton", command=self.preview)
        self.apply_button.pack(side="left")
        ttk.Button(buttons, text="重试上次操作", command=self.retry).pack(side="left", padx=8)
        self.make_fields()
        tools = ttk.Frame(audit); tools.pack(fill="x", pady=(0, 10))
        ttk.Button(tools, text="全部记录", command=lambda: self.read_audit(0)).pack(side="left")
        ttk.Button(tools, text="当前玩家", command=lambda: self.read_audit(self.selected or 0)).pack(side="left", padx=8)
        ttk.Button(tools, text="导出当前页 CSV", command=self.export_audit).pack(side="right")
        self.audit_tree = self.tree(audit, [("id", "序号", 60), ("at", "时间", 140), ("operator", "操作人", 120),
            ("userid", "玩家ID", 100), ("action", "操作", 160), ("reason", "原因", 350)], height=10)
        self.audit_tree.bind("<<TreeviewSelect>>", self.audit_detail)
        self.audit_text = tk.Text(audit, height=12, wrap="word", font=("Consolas", 10))
        self.audit_text.pack(fill="both", expand=True, pady=(12, 0))
        bar = ttk.Frame(logs); bar.pack(fill="x", pady=(0, 10))
        self.log_name = tk.StringVar(value="server.log")
        ttk.Combobox(bar, textvariable=self.log_name, values=["server.log", "backend-stderr.log", "backend-stdout.log", "gateway.log"], state="readonly", width=24).pack(side="left")
        ttk.Button(bar, text="刷新末尾250行", command=self.read_logs).pack(side="left", padx=8)
        self.log_filter = tk.StringVar()
        ttk.Entry(bar, textvariable=self.log_filter, width=24).pack(side="left", padx=8)
        ttk.Button(bar, text="筛选", command=self.filter_logs).pack(side="left")
        ttk.Button(bar, text="入护问题 14/5", command=lambda: self.filter_logs("14/5")).pack(side="left", padx=8)
        self.logs = tk.Text(logs, wrap="none", font=("Consolas", 10), bg="#122b3b", fg="#d7e7ee", padx=12, pady=10)
        self.logs.pack(fill="both", expand=True)
        data_bar = ttk.Frame(player_data); data_bar.pack(fill="x", pady=(0, 12))
        self.data_kind = tk.StringVar(value="背包物品")
        ttk.Combobox(data_bar, textvariable=self.data_kind, values=["背包物品", "鱼护", "待入护鱼获", "鱼获经验记录"], state="readonly").pack(side="left")
        ttk.Button(data_bar, text="查询当前玩家（最多200条）", command=self.read_player_data).pack(side="left", padx=10)
        self.data_text = tk.Text(player_data, wrap="none", font=("Consolas", 11), padx=12, pady=10)
        self.data_text.pack(fill="both", expand=True)
        ttk.Label(maintenance, text="服务器状态", font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w")
        self.server_text = tk.Text(maintenance, height=10, wrap="word", font=("Microsoft YaHei UI", 11), padx=12, pady=10)
        self.server_text.pack(fill="x", pady=16)
        ttk.Button(maintenance, text="刷新状态和在线会话", command=self.refresh).pack(anchor="w", pady=6)
        ttk.Button(maintenance, text="创建数据库一致性备份", command=self.backup).pack(anchor="w", pady=6)
        lifecycle = ttk.Frame(maintenance); lifecycle.pack(anchor="w", pady=8)
        ttk.Button(lifecycle, text="查询后台计划任务", command=lambda: self.server_task("query")).pack(side="left")
        ttk.Button(lifecycle, text="启动游戏后台", command=lambda: self.server_task("start")).pack(side="left", padx=8)
        ttk.Button(lifecycle, text="停止游戏后台", command=lambda: self.server_task("stop")).pack(side="left")
        ttk.Label(maintenance, text="备份使用 SQLite 在线备份并执行完整性检查，保存在服务器 data/admin-backups。\n\n管理操作会让目标玩家重新登录，以刷新游戏缓存。惩戒、封禁、禁言保存在数据库中，重启后继续执行。\n\n管理端口只监听服务器本机；无需开放公网端口。操作记录中的操作人由本机管理员填写。\n\n" + SKILLS, wraplength=1050, style="Small.TLabel").pack(anchor="w", pady=18)
        self.message = tk.StringVar(value="就绪")
        ttk.Label(self, textvariable=self.message, padding=(24, 6, 24, 12), style="Small.TLabel").pack(fill="x")

    def tree(self, parent, columns, height=10):
        frame = ttk.Frame(parent); frame.pack(fill="x")
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", height=height, selectmode="browse")
        for key, label, width in columns:
            tree.heading(key, text=label); tree.column(key, width=width, minwidth=50)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True); scroll.pack(side="right", fill="y")
        return tree

    def put_text(self, widget, text):
        widget.configure(state="normal"); widget.delete("1.0", "end"); widget.insert("1.0", text); widget.configure(state="disabled")

    def choose_config(self):
        name = filedialog.askopenfilename(title="打开服务器 data/admin-control.json", filetypes=[("管理配置", "*.json")])
        if name: self.load_config(name)

    def load_config(self, name):
        try:
            config = json.loads(Path(name).read_text(encoding="utf-8-sig"))
            if config.get("host") != "127.0.0.1": raise ValueError("请选择本机管理配置。")
            self.config_data = config
            self.refresh()
        except Exception as exc:
            messagebox.showerror("连接失败", str(exc))

    def submit(self, route, data, callback):
        if self.busy:
            self.message.set("上一项请求仍在执行，请稍候。")
            return
        if not self.config_data:
            messagebox.showinfo("尚未连接", "请先打开服务器 data/admin-control.json。")
            return
        self.busy = True; self.apply_button.configure(state="disabled")
        self.message.set("正在处理…")
        config = dict(self.config_data)
        def work():
            try: self.events.put((callback, api_call(config, route, data), None, False))
            except Exception as exc: self.events.put((callback, None, str(exc), isinstance(exc, ApiRejected)))
        self.pool.submit(work)

    def poll(self):
        try:
            callback, result, error, rejected = self.events.get_nowait()
            self.busy = False; self.apply_button.configure(state="normal")
            if error:
                if rejected: self.pending = None
                self.message.set("请求失败：" + error)
                messagebox.showerror("请求失败", error + ("\n若是超时或连接中断，请使用“重试上次操作”，避免重复发放。" if self.pending else ""))
            else:
                self.message.set("完成 · " + time.strftime("%H:%M:%S"))
                callback(result)
        except queue.Empty:
            pass
        self.after(80, self.poll)

    def refresh(self):
        self.submit("/status", {}, self.show_status)

    def show_status(self, data):
        self.maps = data["maps"]
        online = len({r["userid"] for r in data["online"]})
        self.summary.set(f"已连接本机 · 在线 {online} 人 / {len(data['online'])} 个会话 · 总账号 {data['accounts']} · 运行 {data['uptime']//60} 分钟")
        scaling = data.get("level_threshold_scaling") or {}
        scaling_text = (f"，{scaling.get('after_level')} 级后每级经验 ×{scaling.get('factor'):g}"
                        if scaling else "")
        lines = [f"管理接口版本：{data['version']}",
                 f"等级范围：1~{data['max_level']}{scaling_text}",
                 f"上鱼经验倍率：×{data.get('catch_xp_multiplier', 1):g}",
                 f"数据库大小：{data['database_bytes']/1048576:.2f} MB", "", "在线会话："]
        lines += [f"{r['userid']}  {r['nickname']}  {r.get('place') or '未进图'}" for r in data["online"]]
        self.put_text(self.server_text, "\n".join(lines))
        self.make_fields()
        self.search(0)

    def search(self, offset=0):
        self.submit("/search", {"query": self.query.get(), "offset": offset}, self.show_players)

    def show_players(self, data):
        self.offset = data["offset"]; self.search_rows = data["rows"]
        self.players.delete(*self.players.get_children())
        for row in self.search_rows:
            restrictions = " / ".join(label for key, label in [("banned", "封禁"), ("muted", "禁言"), ("confined", "惩戒")] if row["policy"][key]) or "正常"
            self.players.insert("", "end", iid=str(row["userid"]), values=(row["userid"], row["name"], row["login_name"], row["level"],
                format(Decimal(row["money"])/100, ".2f"), row["gold"], "在线" if row["online"] else "离线", restrictions))
        self.page_label.set(f"共 {data['total']} 人 · 第 {self.offset//100+1} 页")

    def select_player(self, _=None):
        selected = self.players.selection()
        if selected:
            uid = int(selected[0])
            self.submit("/account", {"uid": uid}, self.show_account)

    def show_account(self, row):
        self.selected = row["userid"]
        self.skill_values = {s["category"]: s["progress"] for s in row["skills"]}
        policy = row["policy"]
        lines = [f"{row['name']}  ·  ID {row['userid']}", f"登录账号：{row['login_name']}",
                 f"等级 {row['level']}  /  累计经验 {row['exp']}",
                 f"银币 {Decimal(row['money'])/100:.2f}  /  金币原值 {row['gold']}",
                 f"地图：{row['place'] or '未进图'}", f"购入/制作库存条目：{row['inventory_count']}",
                 f"已分配技能点：{row['allocated_points']}", f"会员到期：{stamp(row['premium_until'])}",
                 f"最后登录：{stamp(row['last_login'])}"]
        for kind, label in [("banned", "封禁"), ("muted", "禁言"), ("confined", "惩戒")]:
            if policy[kind]:
                end = policy[kind+"_until"]
                lines.append(f"{label}：{'永久' if end == -1 else stamp(end)}")
        if policy.get("reason"): lines.append("管理原因：" + policy["reason"])
        lines += ["", "熟练度（当前 / 上限）："] + [
            f"{name}：{self.skill_values.get(category, 0):g}% / {SKILL_CAPS[category]}%"
            for category, name in SKILL_NAMES.items()]
        self.put_text(self.details, "\n".join(lines))
        if self.action_key() == "set_skill": self.fill_skill()

    def edit_skill(self):
        self.action.set(LABELS["set_skill"])
        self.make_fields()

    def fill_skill(self, _=None):
        category = skill_category(self.field_values["category"].get())
        current = self.skill_values.get(category, 0)
        self.field_values["progress"].set(f"{current:g}")
        current_label = f"当前 {current:g}%" if self.selected is not None else "请先选择玩家并加载详情"
        self.help.set(f"{SKILL_NAMES[category]}：{current_label}；允许0~{SKILL_CAPS[category]}%。\n"
                      "直接输入目标百分比，例如150.5代表150.5%。仅修改所选技能熟练度，保留已分配技能点。保存后玩家需完全退出游戏重新登录。")

    def action_key(self):
        return next(key for key, label in LABELS.items() if label == self.action.get())

    def make_fields(self):
        for widget in self.fields_frame.winfo_children(): widget.destroy()
        self.field_values = {}
        key = self.action_key()
        for name, label, default in FIELDS.get(key, []):
            cell = ttk.Frame(self.fields_frame)
            cell.pack(side="left", fill="x", expand=True, padx=(0, 8))
            ttk.Label(cell, text=label).pack(anchor="w", pady=(4, 2))
            variable = tk.StringVar(value=default); self.field_values[name] = variable
            if key == "set_skill" and name == "category":
                variable.set(SKILL_CHOICES[0])
                combo = ttk.Combobox(cell, textvariable=variable, values=SKILL_CHOICES, state="readonly", width=18)
                combo.pack(fill="x")
                combo.bind("<<ComboboxSelected>>", self.fill_skill)
            elif name == "place":
                choices = [m["id"] for m in self.maps if m["id"] != "level_ban"]
                ttk.Combobox(cell, textvariable=variable, values=choices, state="readonly").pack(fill="x")
            else:
                ttk.Entry(cell, textvariable=variable, show="●" if name == "password" else "").pack(fill="x")
        self.help.set(HELP.get(key, "修改会保存操作记录，并断开该玩家全部在线会话，重新登录后生效。"))
        if key == "set_skill": self.fill_skill()

    def preview(self):
        if self.busy: return
        if self.selected is None:
            messagebox.showinfo("选择玩家", "请先选择玩家并加载详情。")
            return
        if self.pending:
            messagebox.showinfo("上次操作尚未确认", "请先使用“重试上次操作”确认结果。")
            return
        try:
            action = self.action_key()
            params = {}
            for name, variable in self.field_values.items():
                value = variable.get()
                if name == "amount" and action.endswith("silver"):
                    number = Decimal(value)
                    if not number.is_finite() or number * 100 != (number * 100).to_integral_value():
                        raise ValueError("银币最多保留两位小数。")
                    params[name] = int(number * 100)
                elif name == "category" and action == "set_skill":
                    params[name] = skill_category(value)
                elif name in ("amount", "minutes", "level", "category", "count", "days"):
                    params[name] = int(value)
                elif name == "progress": params[name] = skill_progress(value, params["category"])
                else: params[name] = value
            if not self.reason.get().strip() or not self.operator.get().strip():
                raise ValueError("请填写操作人和操作原因。")
            preview = {k: ("[隐藏]" if k == "password" else v) for k, v in params.items()}
            if action == "set_skill":
                category = params["category"]
                preview = {"技能": SKILL_NAMES[category], "原熟练度": f"{self.skill_values.get(category, 0):g}%",
                           "目标熟练度": f"{params['progress']:g}%"}
            if not messagebox.askyesno("确认管理操作", f"玩家：{self.selected}\n操作：{LABELS[action]}\n参数：{json.dumps(preview, ensure_ascii=False)}\n原因：{self.reason.get()}\n\n目标玩家全部在线会话将断开。确认执行？"):
                return
            self.pending = dict(request_id=uuid.uuid4().hex, operator=self.operator.get(), userid=self.selected,
                                action=action, reason=self.reason.get(), params=params)
            self.retry()
        except (ValueError, InvalidOperation, OverflowError) as exc:
            messagebox.showerror("参数无效", str(exc))

    def retry(self):
        if not self.pending:
            messagebox.showinfo("没有待确认操作", "上次操作已确认，或尚未执行。")
            return
        self.submit("/execute", self.pending, self.applied)

    def applied(self, data):
        self.pending = None
        if "password" in self.field_values: self.field_values["password"].set("")
        self.show_account(data["account"])
        self.message.set("操作已保存" + ("（重复请求，未重复执行）" if data["replayed"] else f" · 已断开 {data['disconnected']} 个会话"))
        messagebox.showinfo("操作完成", "操作已保存。目标玩家请完全退出游戏后重新登录。")

    def read_audit(self, uid=0):
        self.submit("/audit", {"uid": uid}, self.show_audit)

    def show_audit(self, data):
        self.audit_rows = data
        self.audit_tree.delete(*self.audit_tree.get_children())
        for row in data:
            self.audit_tree.insert("", "end", iid=str(row["id"]), values=(row["id"], stamp(row["at"]), row["operator"],
                row["userid"], LABELS.get(row["action"], row["action"]), row["reason"]))

    def audit_detail(self, _=None):
        selected = self.audit_tree.selection()
        if not selected: return
        row = next(r for r in self.audit_rows if str(r["id"]) == selected[0])
        self.put_text(self.audit_text, "操作编号：" + row["request_id"] + "\n\n修改前：\n" +
                      json.dumps(json.loads(row["before_json"]), ensure_ascii=False, indent=2) + "\n\n修改后：\n" +
                      json.dumps(json.loads(row["after_json"]), ensure_ascii=False, indent=2))

    def export_audit(self):
        if not getattr(self, "audit_rows", None): return
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="RF4-操作记录.csv")
        if path:
            with open(path, "w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["序号", "时间戳", "操作人", "玩家ID", "操作", "原因", "操作编号"])
                for r in self.audit_rows:
                    values = [r[k] for k in ("id", "at", "operator", "userid", "action", "reason", "request_id")]
                    writer.writerow(["'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v for v in values])
            self.message.set("已导出操作记录。")

    def read_logs(self):
        def done(data): self.log_text = data["text"]; self.filter_logs()
        self.submit("/logs", {"name": self.log_name.get()}, done)

    def read_player_data(self):
        if self.selected is None:
            messagebox.showinfo("选择玩家", "先在玩家页选择一个玩家。")
            return
        kind = {"背包物品": "inventory", "鱼护": "keepnet", "待入护鱼获": "pending", "鱼获经验记录": "catches"}[self.data_kind.get()]
        self.submit("/player-data", {"uid": self.selected, "kind": kind},
                    lambda rows: self.put_text(self.data_text, json.dumps(rows, ensure_ascii=False, indent=2)))

    def filter_logs(self, word=None):
        if word is not None: self.log_filter.set(word)
        word = self.log_filter.get()
        self.put_text(self.logs, "\n".join(line for line in getattr(self, "log_text", "").splitlines() if not word or word.casefold() in line.casefold()))

    def backup(self):
        self.submit("/backup", {}, lambda result: messagebox.showinfo("备份已完成", f"{result['path']}\n{result['bytes']} 字节，完整性检查通过。"))

    def server_task(self, action):
        if self.busy: return
        if os.name != "nt":
            messagebox.showinfo("Windows 功能", "计划任务控制仅适用于 Windows 服务器。")
            return
        if action != "query" and not messagebox.askyesno("确认服务器操作", "操作现有 RF4LearningBackend 计划任务。\n停止会断开全部玩家；启动会使用服务器现有配置。\n\n确认继续？"):
            return
        commands = {"query": ["/Query", "/TN", "RF4LearningBackend", "/V", "/FO", "LIST"],
                    "start": ["/Run", "/TN", "RF4LearningBackend"]}
        self.busy = True; self.apply_button.configure(state="disabled")
        def work():
            try:
                if action == "stop":
                    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent/"deployment/admin"
                    script = base/"Stop-Backend.ps1"
                    if not script.is_file(): raise ValueError("缺少 Stop-Backend.ps1，请完整解压新版管理软件。")
                    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
                else:
                    command = ["schtasks.exe", *commands[action]]
                result = subprocess.run(command, capture_output=True,
                    timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
                output = (result.stdout + result.stderr).decode("mbcs", "replace")
                if result.returncode: raise ValueError(output)
                self.events.put((lambda value: messagebox.showinfo("计划任务结果", value), output, None, False))
            except Exception as exc: self.events.put((lambda _: None, None, str(exc), False))
        self.pool.submit(work)

    def close(self):
        if self.pending and not messagebox.askyesno("操作结果尚未确认", "建议先重试确认结果，避免之后重复执行。仍然关闭？"):
            return
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.destroy()


def main():
    parser = argparse.ArgumentParser(description="RF4 Windows 服务器管理中心")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    config = args.config
    if config is None:
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
        candidates = [base / "data/admin-control.json", base / "admin-control.json",
                      Path("C:/RF4Remote/project/rf4-server/data/admin-control.json")]
        config = next((p for p in candidates if p.is_file()), None)
    Console(config).mainloop()


if __name__ == "__main__":
    main()
