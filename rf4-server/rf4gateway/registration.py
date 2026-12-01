"""Create accounts through the running backend, never a frozen copy of its policy."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
from pathlib import Path
import re
import ssl


class RegistrationUnavailable(RuntimeError):
    """The backend did not provide a verified registration result."""


class BackendRegistration:
    def __init__(self, certificate: Path, port: int = 18443):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("registration backend port must be 1..65535")
        pem = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                        Path(certificate).read_text(encoding="ascii"), re.S)
        if pem is None:
            raise ValueError("backend API certificate is missing")
        self.port = port
        self.fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem[0])).digest()
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        # API certificates carry the native game's DNS names. The destination
        # is fixed loopback, with certificate validation plus an exact leaf pin.
        self.context.check_hostname = False
        self.context.load_verify_locations(cadata=pem[0])
        # Existing API deployments may provide a CA-issued leaf without its CA.
        # Trust that configured leaf, still enforcing validity and the exact pin.
        self.context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN

    def register(self, name: str, password_hash: str, nickname: str) -> tuple[int, dict]:
        connection = http.client.HTTPSConnection("127.0.0.1", self.port,
                                                context=self.context, timeout=5)
        try:
            connection.connect()
            peer = connection.sock.getpeercert(binary_form=True)
            if not peer or not hmac.compare_digest(hashlib.sha256(peer).digest(), self.fingerprint):
                raise RegistrationUnavailable("backend certificate mismatch")
            # Verify TLS before sending any credentials. Never follow redirects.
            body = json.dumps({"name": name, "password_sha1": password_hash,
                               "nickname": nickname}, ensure_ascii=False).encode("utf-8")
            connection.request("POST", "/register.php", body,
                               {"Content-Type": "application/json", "Connection": "close"})
            response = connection.getresponse()
            raw = response.read(4097)
            if len(raw) > 4096:
                raise RegistrationUnavailable("backend response too large")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise RegistrationUnavailable("invalid backend response")
            if (response.status == 201 and data.get("success") is True
                    and type(data.get("userid")) is int and data["userid"] > 0
                    and data.get("name") == name and data.get("nickname") == nickname):
                return 201, {"success": True, "userid": data["userid"], "nickname": nickname}
            errors = {(400, "invalid_request"): "invalid_request",
                      (403, "registration_disabled"): "registration_disabled",
                      (409, "name_exists"): "name_exists",
                      (409, "nickname_exists"): "name_or_nickname_exists"}
            error = errors.get((response.status, data.get("error"))) if isinstance(data.get("error"), str) else None
            if error:
                return response.status, {"error": error}
            raise RegistrationUnavailable("unexpected backend response")
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
            # Callers emit a fixed error, never credentials or upstream bodies.
            raise RegistrationUnavailable("registration backend unavailable") from exc
        finally:
            connection.close()
