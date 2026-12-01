"""Portable IDs for synthetic examples and user-supplied inventory fixtures."""
from functools import lru_cache
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5


@lru_cache(maxsize=1)
def _backpack_ids():
    path = Path(__file__).resolve().parents[1] / "data" / "templates" / "low.json"
    if not path.is_file():
        return ()
    message = json.loads(path.read_bytes())["templates"]["4/4"]["payload"]
    raw = bytes.fromhex(message)
    if len(raw) < 3 or raw[0] != 6 or len(raw) != 3 + 16 * int.from_bytes(raw[1:3], "little"):
        raise ValueError("invalid local inventory fixture")
    return tuple(raw[i:i + 16] for i in range(3, len(raw), 16))


def fixture_id(name, backpack_slot=None):
    override = os.environ.get(f"RF4_FIXTURE_{name}_GUID")
    if override:
        return UUID(override).bytes
    if backpack_slot is not None:
        ids = _backpack_ids()
        if backpack_slot < len(ids):
            return ids[backpack_slot]
    return uuid5(NAMESPACE_URL, f"urn:rf4:public-fixture:{name}").bytes
