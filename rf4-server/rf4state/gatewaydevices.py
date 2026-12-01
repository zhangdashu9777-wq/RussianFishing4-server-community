"""Persistent enrollment and revocation for launcher-generated device keys."""
from __future__ import annotations

import os
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")


def _init_conn(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS gateway_devices(
        device_id TEXT PRIMARY KEY,
        key_hash TEXT NOT NULL,
        fingerprint TEXT UNIQUE NOT NULL,
        certificate TEXT NOT NULL,
        expires INTEGER NOT NULL,
        registered_by INTEGER NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0
    )""")


def conn():
    return dbutil.cached(DB, "gatewaydevices", _init_conn)


def allowed(fingerprint):
    row = conn().execute("SELECT revoked,expires FROM gateway_devices WHERE fingerprint=?", (fingerprint,)).fetchone()
    return bool(row is not None and not row["revoked"] and row["expires"] > time.time())


def enroll(device_id, key_hash, userid, issue, blocked):
    with dbutil.write_transaction(conn()) as connection:
        previous = connection.execute("SELECT * FROM gateway_devices WHERE device_id=?", (device_id,)).fetchone()
        if previous is not None:
            if previous["revoked"] or previous["key_hash"] != key_hash or blocked(previous["fingerprint"]):
                raise ValueError("device enrollment denied")
            if previous["expires"] > time.time() + 86400:
                return previous["certificate"]
        elif connection.execute("SELECT COUNT(*) FROM gateway_devices WHERE registered_by=?", (userid,)).fetchone()[0] >= 20:
            raise ValueError("device capacity reached")
        certificate, fingerprint, expires = issue()
        connection.execute("""INSERT INTO gateway_devices
            (device_id,key_hash,fingerprint,certificate,expires,registered_by)
            VALUES(?,?,?,?,?,?) ON CONFLICT(device_id) DO UPDATE SET
            fingerprint=excluded.fingerprint,certificate=excluded.certificate,expires=excluded.expires""",
            (device_id, key_hash, fingerprint, certificate, expires, userid))
        return certificate
