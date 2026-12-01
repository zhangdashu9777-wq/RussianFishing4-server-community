"""Patch the three time fields of a type 25 fish without changing its layout."""
import struct

CATCH_TYPE = b"\x01\x19\x00\x00\x00"


def rewrite(payload: bytes, start: int, guid: bytes, *,
            filetime: int | None = None, ticks: int | None = None) -> bytes:
    """Capture/create times are FILETIME; the cache revision is .NET ticks.

    Locate the variable-length species and optional parent rather than relying
    on offsets from one particular fish or the differing 14/5 and 4/5 samples.
    """
    if payload[start:start + 5] != CATCH_TYPE or len(guid) != 16:
        raise ValueError("invalid fish time target")
    if start + 6 > len(payload):
        raise ValueError("truncated fish species")
    capture_pos = start + 6 + payload[start + 5] + 10
    guid_pos = payload.find(guid, capture_pos + 8)
    if guid_pos < 0 or guid_pos + 17 >= len(payload):
        raise ValueError("missing fish GUID or parent")
    parent_flag = payload[guid_pos + 16]
    if parent_flag not in (0, 1):
        raise ValueError("invalid fish parent marker")
    container_pos = guid_pos + 17 + 16 * parent_flag
    if container_pos + 29 > len(payload):
        raise ValueError("truncated fish timestamps")
    result = bytearray(payload)
    if filetime is not None:
        struct.pack_into("<q", result, capture_pos, filetime)  # dgnoilmagpc
        struct.pack_into("<q", result, container_pos + 21, filetime)  # iingicaldbk
    if ticks is not None:
        struct.pack_into("<q", result, container_pos + 13, ticks)  # adhajflcpcd
    return bytes(result)
