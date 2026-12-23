"""Minimal HTTP CONNECT, SOCKS4a and SOCKS5 NO-AUTH tunnels for a fixed HTTPS test target.

No external dependencies, credentials or arbitrary destination requests.
The proxy resolves example.com; the TLS client verifies its certificate.
"""
from __future__ import annotations

import socket
import ssl
import struct
import time
from urllib.error import HTTPError

from .collect import normalize_endpoint
from .deadline import DeadlineSocket

HOST = "example.com"
PORT = 443
# Connect, handshake, TLS and HTTP may each take up to one timeout.
BUDGET_FACTOR = 4


class SocksNegotiationError(ConnectionError):
    """Safe and stable protocol-stage failure; never contains endpoint details."""

    def __init__(self, reason: str, *, unavailable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.unavailable = unavailable


def recv_exact(conn: socket.socket, size: int) -> bytes:
    if not 0 <= size <= 65535:
        raise ValueError("Invalid SOCKS read size")
    result = bytearray()
    while len(result) < size:
        chunk = conn.recv(size - len(result))
        if not chunk:
            raise SocksNegotiationError("socks_early_eof")
        result.extend(chunk)
    return bytes(result)


def establish(conn: socket.socket, protocol: str) -> None:
    target = HOST.encode("ascii")
    if protocol == "socks5":
        conn.sendall(b"\x05\x01\x00")  # version 5, one auth method, NO-AUTH
        if recv_exact(conn, 2) != b"\x05\x00":
            raise SocksNegotiationError("socks5_auth_unavailable", unavailable=True)
        conn.sendall(b"\x05\x01\x00\x03" + bytes([len(target)]) +
                     target + struct.pack("!H", PORT))
        header = recv_exact(conn, 4)
        if header[0] != 5 or header[1] != 0 or header[2] != 0:
            raise SocksNegotiationError("socks5_connect_rejected", unavailable=True)
        if header[3] == 1:
            recv_exact(conn, 4 + 2)
        elif header[3] == 4:
            recv_exact(conn, 16 + 2)
        elif header[3] == 3:
            count = recv_exact(conn, 1)[0]
            recv_exact(conn, count + 2)
        else:
            raise SocksNegotiationError("socks5_malformed_reply")
    elif protocol == "socks4":
        # SOCKS4a name resolution through the proxy, avoids local DNS.
        conn.sendall(b"\x04\x01" + struct.pack("!H", PORT) +
                     b"\x00\x00\x00\x01\x00" + target + b"\x00")
        response = recv_exact(conn, 8)
        if response[0] != 0 or response[1] != 0x5A:
            raise SocksNegotiationError("socks4_connect_rejected", unavailable=True)
    elif protocol == "http":
        authority = target + b":" + str(PORT).encode("ascii")
        conn.sendall(b"CONNECT " + authority + b" HTTP/1.1\r\nHost: " + authority +
                     b"\r\nUser-Agent: system-proxy-checker/0.1\r\n\r\n")
        header = bytearray()
        # One byte at a time: never swallow the first TLS bytes.
        while not header.endswith(b"\r\n\r\n"):
            if len(header) >= 8192:
                raise OSError("Oversized CONNECT reply")
            header += recv_exact(conn, 1)
        fields = bytes(header).split(b"\r\n", 1)[0].split(b" ", 2)
        if (len(fields) < 2 or not fields[0].startswith(b"HTTP/1.")
                or fields[1] != b"200"):
            raise OSError("CONNECT not established")
    else:
        raise ValueError("Unsupported tunnel protocol")


def probe_tunnel(ip: str, port: int, timeout: float, protocol: str) -> tuple[bool, str]:
    """Fixed HTTPS check through one proxy, within a hard overall time budget."""
    normalize_endpoint(f"{ip}:{port}")
    if protocol not in {"http", "socks4", "socks5"} or not (0 < timeout <= 30):
        raise ValueError("Invalid checker configuration")
    deadline = time.monotonic() + BUDGET_FACTOR * timeout
    with socket.create_connection((ip, port), timeout=timeout) as conn:
        raw = DeadlineSocket(conn, per_operation=timeout, deadline=deadline)
        establish(raw, protocol)
        raw.arm()  # The TLS handshake is bounded as a whole by this timeout.
        with ssl.create_default_context().wrap_socket(conn, server_hostname=HOST) as tls:
            stream = DeadlineSocket(tls, per_operation=timeout, deadline=deadline)
            stream.sendall(b"GET / HTTP/1.1\r\nHost: example.com\r\n"
                           b"User-Agent: system-proxy-checker/0.1\r\n"
                           b"Connection: close\r\n\r\n")
            result = bytearray()
            while len(result) < 128_000:
                chunk = stream.recv(min(8192, 128_000 - len(result)))
                if not chunk:
                    break
                result.extend(chunk)
                if b"Example Domain" in result and b"\r\n\r\n" in result:
                    break
            headers, divider, body = bytes(result).partition(b"\r\n\r\n")
            fields = headers.split(b"\r\n", 1)[0].split(b" ", 2)
            if (not divider or len(fields) < 2 or not fields[0].startswith(b"HTTP/1.")
                    or not fields[1].isdigit()):
                return False, "unexpected_response"
            status = int(fields[1])
            if status in (403, 407, 429) or status >= 500:
                # Authenticated by TLS: the target answered, not the proxy.
                raise HTTPError(f"https://{HOST}/", status, "target status", {}, None)
            if status != 200 or b"Example Domain" not in body:
                return False, "unexpected_response"
            return True, "verified_https_content"


def probe_socks(ip: str, port: int, timeout: float, protocol: str) -> tuple[bool, str]:
    if protocol not in {"socks4", "socks5"}:
        raise ValueError("Invalid checker configuration")
    return probe_tunnel(ip, port, timeout, protocol)
