"""Account operations serialized with gameplay and audited in the same transaction."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from rf4server import baitinventory, experience, items
from rf4state import accounts, admincontrol, dbutil, inventory, places, progression, skills

ROOT = Path(__file__).resolve().parents[1]
MAX_INT = (1 << 63) - 1
ACTIONS = ("credit_silver", "debit_silver", "credit_gold", "debit_gold", "set_level",
           "add_xp", "ban", "unban", "mute", "unmute", "confine", "release",
           "teleport", "kick", "set_skill", "reset_points", "rename", "reset_password",
           "premium", "revoke_login", "grant_item")


def integer(value, label, lo=0, hi=MAX_INT):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{label}必须是 {lo}~{hi} 之间的整数。")
    return value


def text(value, label, maximum=200):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or not value.isprintable():
        raise ValueError(f"请填写有效的{label}（最多{maximum}字）。")
    return value.strip()


class Service:
    def __init__(self, sessions, templates, *, log_dir=None, backup_dir=None):
        self.sessions, self.templates = sessions, templates
        self.log_dir = Path(log_dir or os.environ.get("RF4_LOG_DIR", ROOT / "data/logs"))
        self.backup_dir = Path(backup_dir or ROOT / "data/admin-backups")
        self.started = time.time()

    def connection(self):
        # Initialize dependencies before opening the account write transaction.
        for module in (accounts, places, skills, inventory, progression):
            module.conn()
        return admincontrol.conn()

    def maps(self):
        names = {}
        source = ROOT / "data/F_DATA/map_fish_manual.json"
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
            for key, val in data.items():
                if isinstance(val, dict):
                    names[key] = val.get("name_cn", key)
        except (OSError, ValueError):
            pass
        return [{"id": key, "name": names.get(key, key)} for key in sorted(self.templates.maps)]

    def online(self):
        return self.sessions.admin_online() if self.sessions is not None else []

    def status(self):
        c = self.connection()
        rules = experience.load_rules()
        return dict(version="1.0", uptime=int(time.time() - self.started),
                    accounts=c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
                    online=self.online(), maps=self.maps(), actions=list(ACTIONS),
                    max_level=len(rules["level_thresholds"]),
                    catch_xp_multiplier=float(rules.get("catch_xp_multiplier", 1)),
                    level_threshold_scaling=rules.get("level_threshold_scaling"),
                    database_bytes=Path(accounts.DB).stat().st_size)

    def _account(self, c, uid):
        row = c.execute("SELECT userid,login_name,name,level,exp,money,gold,created_at,last_login "
                        "FROM accounts WHERE userid=?", (uid,)).fetchone()
        if row is None:
            raise ValueError("账号不存在。")
        result = dict(row)
        row = c.execute("SELECT place FROM last_place WHERE userid=?", (uid,)).fetchone()
        result["place"] = row[0] if row else None
        result["policy"] = admincontrol.policy(uid, connection=c)
        result["skills"] = [dict(r) for r in c.execute(
            "SELECT category,progress FROM skill_state WHERE userid=? ORDER BY category", (uid,))]
        result["allocated_points"] = c.execute(
            "SELECT COALESCE(SUM(points),0) FROM skill_points WHERE userid=?", (uid,)).fetchone()[0]
        result["inventory_count"] = c.execute("SELECT COUNT(*) FROM inventory WHERE userid=?", (uid,)).fetchone()[0]
        row = c.execute("SELECT premium_until FROM xp_entitlements WHERE userid=?", (uid,)).fetchone()
        result["premium_until"] = row[0] if row else 0
        return result

    def account(self, uid):
        return self._account(self.connection(), integer(uid, "玩家ID", 1))

    def search(self, query="", offset=0):
        c = self.connection()
        if not isinstance(query, str) or len(query) > 100:
            raise ValueError("搜索词过长。")
        offset = integer(offset, "分页偏移", 0, 10000000)
        needle = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where = "WHERE name LIKE ? ESCAPE '\\' OR login_name LIKE ? ESCAPE '\\' OR CAST(userid AS TEXT)=?"
        args = (needle, needle, query)
        rows = c.execute("SELECT userid,login_name,name,level,exp,money,gold,last_login FROM accounts "
                         + where + " ORDER BY userid LIMIT 100 OFFSET ?", (*args, offset)).fetchall()
        online = {r["userid"] for r in self.online()}
        result = []
        for row in rows:
            value = dict(row)
            value.update(online=value["userid"] in online, policy=admincontrol.policy(value["userid"], connection=c))
            result.append(value)
        return dict(rows=result, total=c.execute("SELECT COUNT(*) FROM accounts " + where, args).fetchone()[0], offset=offset)

    def audit(self, uid=0, before=MAX_INT):
        c = self.connection()
        integer(uid, "玩家ID"); integer(before, "记录序号")
        return [dict(row) for row in c.execute(
            "SELECT id,request_id,at,operator,userid,action,reason,before_json,after_json "
            "FROM admin_audit WHERE (?=0 OR userid=?) AND id<? ORDER BY id DESC LIMIT 100",
            (uid, uid, before))]

    def player_data(self, uid, kind="inventory"):
        uid = integer(uid, "玩家ID", 1)
        table, columns, order = {
            "inventory": ("inventory", "hex(guid) AS guid,item_id,count,bought_at", "bought_at DESC"),
            "keepnet": ("corf", "hex(guid) AS guid,system_id,weight_g,place,caught_at", "caught_at DESC"),
            "pending": ("catch_pending", "hex(guid) AS guid,system_id,weight_g,place,caught_at", "caught_at DESC"),
            "catches": ("catch_xp_awards", "hex(guid) AS guid,species,weight_g,xp,level_after,place,awarded_at", "awarded_at DESC"),
        }.get(kind, (None, None, None))
        if table is None:
            raise ValueError("玩家数据类型无效。")
        c = self.connection()
        self._account(c, uid)
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None:
            return []
        return [dict(r) for r in c.execute(f"SELECT {columns} FROM {table} WHERE userid=? ORDER BY {order} LIMIT 200", (uid,))]

    def execute(self, request):
        if not isinstance(request, dict) or set(request) != {"request_id", "operator", "userid", "action", "reason", "params"}:
            raise ValueError("管理请求字段无效。")
        rid = request["request_id"]
        if not isinstance(rid, str) or not re.fullmatch(r"[a-f0-9]{32}", rid):
            raise ValueError("操作编号无效。")
        uid = integer(request["userid"], "玩家ID", 1)
        actor = text(request["operator"], "操作人", 40)
        reason = text(request["reason"], "操作原因")
        action, params = request["action"], request["params"]
        if action not in ACTIONS or not isinstance(params, dict):
            raise ValueError("不支持的操作。")
        safe = dict(request)
        safe["params"] = dict(params)
        if "password" in safe["params"]:
            # Never persist a password or its reusable hash in the audit trail.
            safe["params"]["password"] = "[已隐藏]"
        encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True)
        with baitinventory.operation(uid):
            c = self.connection()
            with dbutil.write_transaction(c):
                old = c.execute("SELECT * FROM admin_audit WHERE request_id=?", (rid,)).fetchone()
                if old is not None:
                    if old["request_json"] != encoded:
                        raise ValueError("操作编号已用于其他请求。")
                    return dict(replayed=True, account=json.loads(old["after_json"]), disconnected=0)
                before = self._account(c, uid)
                self._apply(c, uid, action, params, reason, before)
                after = self._account(c, uid)
                c.execute("INSERT INTO admin_audit(request_id,at,operator,userid,action,reason,before_json,after_json,request_json) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (rid, int(time.time()), actor, uid, action, reason,
                          json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), encoded))
            # Refresh every cached profile by reconnecting all of this account's
            # sessions, while gameplay is excluded by the same account lock.
            kicked = self.sessions.admin_disconnect(uid) if self.sessions is not None else 0
            return dict(replayed=False, account=after, disconnected=kicked,
                        notice="修改已保存。在线玩家需完全退出游戏后重新登录。")

    def _place(self, c, uid, place):
        c.execute("INSERT INTO last_place(userid,place,at) VALUES(?,?,?) "
                  "ON CONFLICT(userid) DO UPDATE SET place=excluded.place,at=excluded.at",
                  (uid, place, int(time.time())))

    def _apply(self, c, uid, action, p, reason, before):
        expected = {
            "credit_silver": {"amount"}, "debit_silver": {"amount"},
            "credit_gold": {"amount"}, "debit_gold": {"amount"},
            "set_level": {"level"}, "add_xp": {"amount"},
            "ban": {"minutes"}, "mute": {"minutes"}, "confine": {"minutes"},
            "teleport": {"place"}, "set_skill": {"category", "progress"},
            "rename": {"name"}, "reset_password": {"password"},
            "premium": {"days"}, "grant_item": {"item_id", "count"},
        }.get(action, set())
        if set(p) != expected:
            raise ValueError("操作参数不匹配。")
        if action.startswith(("credit_", "debit_")):
            amount = integer(p["amount"], "数量", 1)
            column = "money" if action.endswith("silver") else "gold"
            delta = amount if action.startswith("credit_") else -amount
            if not 0 <= before[column] + delta <= MAX_INT:
                raise ValueError("操作后余额超出范围。")
            c.execute(f"UPDATE accounts SET {column}={column}+? WHERE userid=?", (delta, uid))
        elif action in ("set_level", "add_xp"):
            rules = experience.load_rules()
            if action == "set_level":
                level = integer(p["level"], "等级", 1, len(rules["level_thresholds"]))
                total = rules["level_thresholds"][level - 1]["total_xp"]
                from rf4state import skillpoints
                if before["allocated_points"] > skillpoints.total_for_level(level) + skillpoints.EXTRA_INITIAL_POINTS:
                    raise ValueError("降低等级后技能点不足，请先重置已分配技能点。")
            else:
                total = before["exp"] + integer(p["amount"], "经验", 1)
                integer(total, "累计经验")
                level = experience.level_progress(total, before["level"], rules=rules)["level"]
            c.execute("UPDATE accounts SET level=?,exp=? WHERE userid=?", (level, total, uid))
        elif action in ("ban", "unban", "mute", "unmute", "confine", "release"):
            c.execute("INSERT OR IGNORE INTO admin_restrictions(userid) VALUES(?)", (uid,))
            column = {"ban": "banned_until", "unban": "banned_until", "mute": "muted_until",
                      "unmute": "muted_until", "confine": "confined_until", "release": "confined_until"}[action]
            if "minutes" in p:
                minutes = integer(p["minutes"], "时长（分钟，0为永久）", 0, 5256000)
                until = int(time.time()) + minutes * 60 if minutes else -1
            else:
                until = 0
            c.execute(f"UPDATE admin_restrictions SET {column}=?,reason=? WHERE userid=?", (until, reason, uid))
            if action == "confine":
                if "level_ban" not in self.templates.maps:
                    raise ValueError("惩戒池塘地图配置缺失。")
                if not before["policy"]["confined"]:
                    back = before["place"] if before["place"] != "level_ban" else "level_001_lake"
                    c.execute("UPDATE admin_restrictions SET return_place=? WHERE userid=?", (back, uid))
                self._place(c, uid, "level_ban")
            elif action == "release":
                back = before["policy"].get("return_place") or "level_001_lake"
                self._place(c, uid, back if back in self.templates.maps and back != "level_ban" else "level_001_lake")
        elif action == "teleport":
            place = p["place"]
            if not isinstance(place, str) or place not in self.templates.maps or place == "level_ban":
                raise ValueError("请选择普通地图；惩戒池塘请使用惩戒操作。")
            if before["policy"]["confined"]:
                raise ValueError("请先解除惩戒。")
            self._place(c, uid, place)
        elif action == "set_skill":
            cat = integer(p["category"], "技能类别", 1, 11)
            value = p["progress"]
            if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= skills.max_progress(cat):
                raise ValueError("熟练度超出该技能允许范围。")
            c.execute("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?) "
                      "ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress", (uid, cat, value))
        elif action == "reset_points":
            c.execute("DELETE FROM skill_points WHERE userid=?", (uid,))
        elif action == "rename":
            name = text(p["name"], "昵称", 20)
            c.execute("UPDATE accounts SET name=? WHERE userid=?", (name, uid))
        elif action == "reset_password":
            password = text(p["password"], "新密码", 128)
            if len(password) < 8:
                raise ValueError("新密码至少8位。")
            digest = hashlib.sha1(password.encode("utf-8")).hexdigest()
            c.execute("UPDATE accounts SET password_hash=?,logintoken=NULL,logintoken_expires=0 WHERE userid=?", (digest, uid))
        elif action == "premium":
            days = integer(p["days"], "会员天数（0为取消）", 0, 36500)
            until = int(time.time()) + days * 86400 if days else 0
            c.execute("INSERT INTO xp_entitlements(userid,premium_until) VALUES(?,?) "
                      "ON CONFLICT(userid) DO UPDATE SET premium_until=excluded.premium_until", (uid, until))
        elif action == "revoke_login":
            c.execute("UPDATE accounts SET logintoken=NULL,logintoken_expires=0 WHERE userid=?", (uid,))
        elif action == "grant_item":
            sid = text(p["item_id"], "物品编号", 100)
            count = integer(p["count"], "数量", 1, 100)
            definition = items.item_definition(sid)
            if definition is not None and (definition[1] == 78 or sid.startswith("card_")):
                raise ValueError("鱼卡需通过真实鱼获来源获得，不能作为普通背包物品发放。")
            if definition is None or items.build_element(sid, uuid.uuid4().bytes_le, favorite=False) is None:
                raise ValueError("物品不存在或尚不能构造，不能发放。")
            # Use the existing inventory transaction implementation on this
            # same connection, never a second writer under our audit lock.
            if items.stackable(sid):
                values = [(uuid.uuid4().bytes_le, count)]
            else:
                values = [(uuid.uuid4().bytes_le, 1) for _ in range(count)]
            for guid, amount in values:
                c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                          (uid, guid, sid, 0, amount, int(time.time())))
        elif action != "kick":
            raise ValueError("不支持的操作。")

    def backup(self):
        self.connection()
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        path = self.backup_dir / (time.strftime("accounts-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8] + ".db")
        with sqlite3.connect(accounts.DB, timeout=10) as source:
            with sqlite3.connect(path) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("备份完整性检查未通过。")
        return dict(path=str(path), bytes=path.stat().st_size)

    def logs(self, name="server.log"):
        # Fixed names only; no arbitrary path reads through the management API.
        if name not in ("server.log", "backend-stderr.log", "backend-stdout.log", "gateway.log"):
            raise ValueError("日志名称无效。")
        path = self.log_dir / name
        if not path.is_file():
            return dict(text="日志尚未生成。", name=name)
        with path.open("rb") as stream:
            offset = max(0, path.stat().st_size - 65536)
            stream.seek(offset)
            raw = stream.read(65536).decode("utf-8", "replace")
        lines = raw.splitlines()
        if offset and lines:
            lines = lines[1:]  # A partial record may be missing its field names.
        sensitive = re.compile(
            r"password|passphrase|token|authorization|cookie|session[_-]?id|"
            r"client[_-]?secret|api[_-]?key|private[_ -]?key|bearer\s|密码|口令",
            re.IGNORECASE,
        )
        safe = [
            "[隐藏]" if sensitive.search(line) or re.fullmatch(r"[A-Za-z0-9+/=]{32,}", line.strip())
            else line for line in lines[-250:]
        ]
        return dict(text="\n".join(safe), name=name)
