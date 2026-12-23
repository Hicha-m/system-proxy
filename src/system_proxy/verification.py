"""Bounded HTTPS-through-HTTP-proxy checker.

A successful check means the chosen HTTPS origin returned the expected content.
It does not imply anonymity, safety, or success against other target sites.
Only public IP literals are accepted. SOCKS4a and SOCKS5 NO-AUTH supported.
"""
from __future__ import annotations

import concurrent.futures
import http.client
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from typing import Callable

from .collect import normalize_endpoint
from .socks import SocksNegotiationError, probe_socks, probe_tunnel


@dataclass(frozen=True)
class Check:
    ip: str
    port: int
    protocol: str
    status: str  # passed, failed, unavailable
    latency_ms: float | None
    reason: str
    checked_at: str


def probe_http(ip: str, port: int, timeout: float) -> tuple[bool, str]:
    """Verify TLS through HTTP CONNECT and an expected safe response body.

    The destination is fixed; this is NOT an arbitrary-URL fetch API.
    """
    return probe_tunnel(ip, port, timeout, "http")


def direct_baseline_details(timeout: float) -> dict:
    """Report DNS/TCP/TLS/HTTP stages without exposing raw network errors."""
    from .network_diagnostics import diagnose_direct_https
    return diagnose_direct_https(timeout)


def direct_baseline(timeout: float) -> bool:
    """Legacy boolean API for the global checker (fail closed)."""
    return direct_baseline_details(timeout)["status"] == "ok"


def classify_probe_exception(exc: BaseException) -> tuple[str, str]:
    """Stable, secret-safe error codes; avoid raw URL or exception text.

    A target refusal or ambiguous infrastructure failure is not evidence
    that the proxy has failed.
    """
    if isinstance(exc, SocksNegotiationError):
        return ("unavailable" if exc.unavailable else "failed"), exc.reason
    if isinstance(exc, PermissionError):
        return "unavailable", "network_policy_denied"
    if isinstance(exc, socket.gaierror):
        return "unavailable", "dns_resolution_failed"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "failed", "timeout"
    if isinstance(exc, ssl.SSLError):
        return "failed", "tls_error"
    if isinstance(exc, HTTPError):
        if exc.code in (403, 407, 429):
            return "unavailable", "proxy_or_target_denied"
        if exc.code >= 500:
            return "unavailable", "upstream_or_target_error"
        return "failed", "invalid_http_response"
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, BaseException) and reason is not exc:
            return classify_probe_exception(reason)
        return "unavailable", "url_error_unknown"
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, BrokenPipeError)):
        return "failed", "proxy_connection_error"
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return "failed", "network_or_protocol_error"
    if isinstance(exc, ValueError):
        return "unavailable", "invalid_probe_request"
    return "unavailable", "unexpected_checker_exception"


Probe = Callable[[str, int, float], tuple[bool, str]]


def check_one(ip: str, port: int, protocol: str, timeout: float,
              probe: Probe = probe_http, socks_probe=probe_socks) -> Check:
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).isoformat()
    try:
        normalize_endpoint(f"{ip}:{port}")
        if protocol not in {"http", "socks4", "socks5"}:
            return Check(ip, port, protocol, "unavailable", None, "protocol_not_implemented", stamp)
        start = time.monotonic()
        if protocol == "http":
            ok, reason = probe(ip, port, timeout)
        else:
            ok, reason = socks_probe(ip, port, timeout, protocol)
        elapsed = round((time.monotonic() - start) * 1000, 2)
        return Check(ip, port, protocol, "passed" if ok else "failed", elapsed, reason[:100], stamp)
    except Exception as exc:
        # One bad endpoint cannot abort a campaign; no raw exception text.
        status, reason = classify_probe_exception(exc)
        return Check(ip, port, protocol, status, None, reason, stamp)


def verify_candidates(candidates: list[tuple[str, int, str]], *,
                      timeout: float = 5.0, workers: int = 6,
                      max_candidates: int = 100, probe: Probe = probe_http,
                      baseline: bool = True) -> list[Check]:
    if not (0 < timeout <= 30 and 1 <= workers <= 16 and 1 <= max_candidates <= 1000):
        raise ValueError("Unsafe checker limits")
    # One check per endpoint/protocol, preserving order for reporting.
    unique = list(dict.fromkeys(candidates))[:max_candidates]
    for ip, port, _ in unique:
        normalize_endpoint(f"{ip}:{port}")
    if baseline and any(proto in {"http", "socks4", "socks5"} for _, _, proto in unique) and not direct_baseline(timeout):
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        return [Check(ip, port, proto, "unavailable", None, "check_target_unavailable", stamp)
                for ip, port, proto in unique]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(
            lambda entry: check_one(entry[0], entry[1], entry[2], timeout, probe),
            unique,
        ))
