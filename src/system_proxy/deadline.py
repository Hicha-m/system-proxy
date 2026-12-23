"""Overall time budget for one proxy conversation.

A socket timeout only bounds a single recv/send. A proxy that drips one byte
before each timeout could otherwise hold a worker for hours.
"""
from __future__ import annotations

import time


class DeadlineSocket:
    """recv/sendall limited per operation AND by a shared overall deadline."""

    def __init__(self, conn, *, per_operation: float, deadline: float):
        self._conn = conn
        self._per_operation = per_operation
        self._deadline = deadline

    def arm(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Overall time budget exhausted")
        self._conn.settimeout(min(self._per_operation, remaining))

    def recv(self, size: int) -> bytes:
        self.arm()
        return self._conn.recv(size)

    def sendall(self, data: bytes) -> None:
        self.arm()
        self._conn.sendall(data)
