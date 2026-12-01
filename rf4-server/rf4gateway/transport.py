"""Bounded stream helpers for the gateway and its loopback launcher adapter."""
from __future__ import annotations

import select
import socket
import ssl


def read_exact(stream, length: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < length:
        data = stream.recv(length - len(chunks))
        if not data:
            raise ConnectionError("connection closed")
        chunks.extend(data)
    return bytes(chunks)


def read_headers(stream) -> bytes:
    # Do not read past the CONNECT response into the following game stream.
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        if len(data) >= 8192:
            raise ValueError("headers too large")
        data.extend(read_exact(stream, 1))
    return bytes(data)


def relay(first, second, active) -> None:
    """One thread owns each SSL socket, including its reads and writes."""
    first.settimeout(5)
    second.settimeout(5)
    while active():
        ready = [s for s in (first, second)
                 if isinstance(s, ssl.SSLSocket) and s.pending()]
        if not ready:
            ready, _, _ = select.select([first, second], [], [], 1)
        for source in ready:
            target = second if source is first else first
            data = source.recv(16384)
            if not data:
                return
            target.sendall(data)


class NestedTLS:
    """Terminate the game's HTTPS inside an already authenticated TLS tunnel.

    MemoryBIO preserves the outer TLS layer. Wrapping an SSLSocket directly
    would detach its descriptor and discard that outer encryption state.
    """

    def __init__(self, transport: socket.socket, context: ssl.SSLContext):
        self.transport = transport
        self.incoming = ssl.MemoryBIO()
        self.outgoing = ssl.MemoryBIO()
        self.connection = context.wrap_bio(self.incoming, self.outgoing, server_side=True)
        self._call(self.connection.do_handshake)

    def _flush(self):
        while self.outgoing.pending:
            self.transport.sendall(self.outgoing.read())

    def _call(self, operation):
        while True:
            try:
                result = operation()
                self._flush()
                return result
            except ssl.SSLWantWriteError:
                self._flush()
            except ssl.SSLWantReadError:
                self._flush()
                data = self.transport.recv(16384)
                if not data:
                    raise ConnectionError("nested TLS connection closed")
                self.incoming.write(data)

    def recv(self, size):
        return self._call(lambda: self.connection.read(size))

    def sendall(self, data):
        remaining = memoryview(data)
        while remaining:
            written = self._call(lambda: self.connection.write(remaining))
            remaining = remaining[written:]
