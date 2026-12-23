"""The single, fixed HTTPS destination used to check proxies.

example.com was used until December 2026, but its owner asks not to rely on it
for testing. generate_204 is a tiny endpoint intended for connectivity checks:
it answers "204 No Content" and nothing else.
"""
from __future__ import annotations

HOST = "www.gstatic.com"
PORT = 443
PATH = "/generate_204"
EXPECTED_STATUS = 204
TARGET = f"https://{HOST}{PATH}"
# Earlier results measured the same thing (a verified HTTPS request through
# the proxy). They stay valid for scheduling and scoring until they age out.
REFERENCE_TARGETS = (TARGET, "https://example.com/")
IN_TARGETS = "target_url IN (?,?)"


def request_bytes(user_agent: str) -> bytes:
    return (f"GET {PATH} HTTP/1.1\r\nHost: {HOST}\r\nUser-Agent: {user_agent}\r\n"
            "Connection: close\r\n\r\n").encode("ascii")
