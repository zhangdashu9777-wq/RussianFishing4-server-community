"""Launcher adapter for device-authenticated HTTPS for an operator-owned gateway."""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import re
import ssl
import time


RENEW_INTERVAL = 30
SESSION_TTL = 900
MAX_SESSION_AGE = 18 * 3600
LEASE_MARGIN = 5
RETRY_DELAYS = (5, 10, 20, 30)


class GatewayError(RuntimeError):
    def __init__(self, message, *, reason="gateway_error", retryable=True,
                 status=None, error_type=None, system_code=None):
        super().__init__(message)
        self.reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,47}", reason) else "gateway_error"
        self.retryable = retryable
        self.status = status
        self.error_type = error_type
        self.system_code = system_code


def request_error(exc):
    """Classified diagnostics only: never include raw exception/server text."""
    kind = type(exc).__name__
    system_code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    if isinstance(exc, ssl.SSLCertVerificationError):
        reason, retryable = "certificate_verification_failed", False
        system_code = getattr(exc, "verify_code", None)
    elif isinstance(exc, ssl.SSLError):
        reason, retryable = "tls_transport_error", True
        tls_reason = getattr(exc, "reason", "")
        if tls_reason in {"TLSV1_ALERT_UNKNOWN_CA", "SSLV3_ALERT_BAD_CERTIFICATE",
                          "SSLV3_ALERT_CERTIFICATE_EXPIRED", "SSLV3_ALERT_CERTIFICATE_REVOKED",
                          "TLSV1_ALERT_ACCESS_DENIED", "TLSV13_ALERT_CERTIFICATE_REQUIRED"}:
            reason, retryable = "tls_device_certificate_rejected", False
    elif isinstance(exc, TimeoutError):
        reason, retryable = "network_timeout", True
    elif isinstance(exc, http.client.HTTPException):
        reason, retryable = "http_transport_error", True
    elif isinstance(exc, ConnectionRefusedError):
        reason, retryable = "connection_refused", True
    elif isinstance(exc, ConnectionResetError):
        reason, retryable = "connection_reset", True
    elif isinstance(exc, ValueError):
        reason, retryable = "invalid_gateway_response", True
    else:
        reason, retryable = "network_io_error", True
    return GatewayError("安全连接失败，请检查网络、证书和设备授权。", reason=reason,
                        retryable=retryable, error_type=kind,
                        system_code=system_code if type(system_code) is int else None)


def load_config(root: Path) -> dict:
    try:
        config = json.loads((root / "remote-client.json").read_text(encoding="utf-8-sig"))
        fields = {"deployment_id", "server_host", "server_port"}
        if set(config) not in (fields, fields | {"device_enrollment"}):
            raise ValueError()
        if "device_enrollment" in config and config["device_enrollment"] is not True:
            raise ValueError()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", config["deployment_id"]):
            raise ValueError()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", config["server_host"]):
            raise ValueError()
        if type(config["server_port"]) is not int or not 1 <= config["server_port"] <= 65535:
            raise ValueError()
        files = [("certificate", "gateway.crt")]
        if config.get("device_enrollment"):
            files.append(("api_certificate", "api.crt"))
        else:
            files.extend((("device_certificate", "device.crt"), ("device_key", "device.key")))
        for key, name in files:
            path = root / "connection" / name
            if not path.is_file():
                raise ValueError()
            config[key] = str(path)
        return config
    except (OSError, ValueError, TypeError, KeyError):
        raise GatewayError("TLS 连接配置或设备证书缺失，请联系管理员。") from None


class GatewayAPI:
    def __init__(self, owner):
        self.owner = owner

    def healthy(self):
        try:
            code, result = self.owner.request("GET", "/healthz")
            return code == 200 and result.get("service") == "rf4-tls-gateway" and result.get("protocol") == 1
        except GatewayError:
            return False

    @staticmethod
    def _credentials(name, password):
        if (not isinstance(name, str) or not 1 <= len(name) <= 32 or name != name.strip()
                or any(not (c.isalnum() or c in "_-") for c in name)):
            raise GatewayError("请输入正确的登录账号。")
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise GatewayError("登录密码长度应为 1–128 位。")
        return {"name": name, "password_sha1": hashlib.sha1(password.encode()).hexdigest()}

    def login(self, name, password, client_id):
        data = self._credentials(name, password)
        self.owner.disconnect()
        if self.owner.config.get("device_enrollment") and not self.owner.enroll(data, client_id):
            return {"success": False}
        started = time.monotonic()
        code, result = self.owner.request("POST", "/session", data)
        if code == 401:
            return {"success": False}
        if code != 200 or result.get("success") is not True:
            raise GatewayError("登录未完成，请检查设备授权或稍后重试。")
        secret = result.get("session")
        userid = result.get("userid")
        if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret) or type(userid) is not int or userid <= 0:
            raise GatewayError("服务器登录响应格式错误。")
        ttl = result.get("expires_in", SESSION_TTL)
        if type(ttl) is not int or not 1 <= ttl <= SESSION_TTL:
            raise GatewayError("服务器会话有效期格式错误。", reason="invalid_session_ttl")
        self.owner.start(secret, expires_in=ttl, lease_started=started)
        return {"success": True, "userid": userid, "host": "127.0.0.1", "port": 19341, "region": "CN"}

    def register(self, name, password, client_id, *, nickname=None):
        data = self._credentials(name, password)
        if len(password) < 6 or not isinstance(nickname, str) or not 1 <= len(nickname) <= 20 or not nickname.isprintable():
            raise GatewayError("请检查注册密码和游戏 ID。")
        data["nickname"] = nickname
        code, result = self.owner.request("POST", "/register", data)
        if code != 201 or result.get("success") is not True:
            messages = {"registration_disabled": "服务器未开放注册。",
                        "name_exists": "登录账号已存在。",
                        "name_or_nickname_exists": "登录账号或游戏 ID 已存在。",
                        "rate_limited": "请求过于频繁，请稍后重试。"}
            raise GatewayError(messages.get(result.get("error"), "注册未完成，请联系管理员。"))
        userid = result.get("userid")
        if type(userid) is not int or userid <= 0 or result.get("nickname") != nickname:
            raise GatewayError("服务器注册响应格式错误。")
        return userid
