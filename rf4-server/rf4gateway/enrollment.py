"""CSR enrollment. Only public certificates and signed CSRs cross the network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def device_uuid(value):
    if not isinstance(value, str):
        raise ValueError("invalid device identity")
    parsed = uuid.UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("invalid device identity")
    return value


def private_directory(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("private directory is a link")
    if os.name == "nt":
        import csv
        import subprocess
        result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                check=True, capture_output=True,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        sid = next(csv.reader(result.stdout.decode("utf-8", errors="replace").splitlines()))[1]
        if not sid.startswith("S-1-"):
            raise ValueError("invalid current user identity")
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                        "*" + sid + ":(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        path.chmod(0o700)


def device_request(directory: Path, identity: str):
    device_uuid(identity)
    private_directory(directory)
    key_path = directory / "device.key"
    if key_path.exists():
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
        with key_path.open("xb") as stream:
            stream.write(data)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 3072:
        raise ValueError("invalid device private key")
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, identity)])
    csr = x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii"), key_path


def save_certificate(directory: Path, certificate: str, key_path: Path):
    cert = x509.load_pem_x509_certificate(certificate.encode("ascii"))
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if cert.public_key().public_numbers() != key.public_key().public_numbers():
        raise ValueError("device certificate does not match local key")
    target = directory / "device.crt"
    temporary = directory / (uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(certificate.encode("ascii"))
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


class Issuer:
    def __init__(self, certificate: Path, private_key: Path, devices: Path):
        self.certificate = x509.load_pem_x509_certificate(certificate.read_bytes())
        self.key = serialization.load_pem_private_key(private_key.read_bytes(), password=None)
        if self.key.public_key().public_numbers() != self.certificate.public_key().public_numbers():
            raise ValueError("device issuer key mismatch")
        if not self.certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError("device issuer is not a CA")
        self.devices = devices

    def enroll(self, userid, identity, csr_pem):
        from rf4state import gatewaydevices

        device_uuid(identity)
        if not isinstance(csr_pem, str) or len(csr_pem) > 4096:
            raise ValueError("invalid CSR")
        csr = x509.load_pem_x509_csr(csr_pem.encode("ascii"))
        key = csr.public_key()
        if (not csr.is_signature_valid or not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072
                or csr.subject != x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, identity)])):
            raise ValueError("invalid device CSR")
        key_hash = hashlib.sha256(key.public_bytes(serialization.Encoding.DER,
                                 serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

        def blocked(fingerprint):
            import json
            devices = json.loads(self.devices.read_text(encoding="utf-8-sig"))
            if not isinstance(devices, dict):
                raise ValueError("invalid device authorization file")
            return devices.get(fingerprint) is False

        def issue():
            now = datetime.now(timezone.utc)
            expires = min(now + timedelta(days=90), self.certificate.not_valid_after_utc)
            if expires <= now + timedelta(days=1):
                raise ValueError("device CA is expiring")
            certificate = (x509.CertificateBuilder().subject_name(csr.subject)
                .issuer_name(self.certificate.subject).public_key(key).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(expires)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key), critical=False)
                .sign(self.key, hashes.SHA256()))
            pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
            return pem, certificate.fingerprint(hashes.SHA256()).hex(), int(expires.timestamp())

        return gatewaydevices.enroll(identity, key_hash, userid, issue, blocked)
