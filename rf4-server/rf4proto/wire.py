"""Business errors for offline RF4 application modules."""

import struct

from rf4proto.phoenix import enc_str32

CALL_ERROR = -3


class RpcError(Exception):
    """A rejected business operation that must invoke the client's error callback."""

    def encode(self, call_id: int) -> bytes:
        # Client pkoihnefoej / okefbkgkgkn: call id, exception type, message.
        # System.Exception invokes the generic error callback without APIError parsing.
        payload = enc_str32("System.Exception") + enc_str32(str(self))
        return struct.pack("<BiI", 1, CALL_ERROR, call_id) + payload


class RpcOperationError(RpcError):
    """A native RF4 API result, localized by the client's error callback."""

    def __init__(self, operation_code: int):
        if type(operation_code) is not int or not 0 < operation_code < 2**31:
            raise ValueError("operation code must be a positive Int32")
        self.operation_code = operation_code
        super().__init__(f"RF4 operation rejected ({operation_code})")

    def encode(self, call_id: int) -> bytes:
        # fjjhcjoonmi.hopgomnfdli (0xd1a600) recognizes this exact type;
        # dchjlkidjdc.painedjbbjg (0xfc3290) parses its message as an integer.
        # 55 resolves to kOperationResult_PlayerFull in the client's language.
        payload = enc_str32("RF4.API.APIError") + enc_str32(str(self.operation_code))
        return struct.pack("<BiI", 1, CALL_ERROR, call_id) + payload
