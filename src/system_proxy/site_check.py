"""Check the working proxies against one site, once or daily until a date.

One GET of a public page per proxy and per run, without cookies or accounts.
Results go to the D1 table target_observations, where client.py reads them.
Output holds counts only: the GitHub Actions logs of this repository are public.
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from .client import Proxy, _rows, reference_proxies, report, site_key
from .d1_storage import D1Client, D1Error
from .deadline import DeadlineSocket
from .destination import classify_status
from .socks import BUDGET_FACTOR, establish

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS watched_sites ("
    "target_id TEXT PRIMARY KEY NOT NULL, path TEXT NOT NULL, "
    "expires_at TEXT NOT NULL, created_at TEXT NOT NULL)"
)
MAX_DAYS = 90
RETENTION_DAYS = 30
WALL = re.compile(rb"authwall|captcha|challenge|checkpoint|/login|/signin", re.I)


def classify_response(status: int, headers: bytes) -> str:
    if status == 999:
        return "target_denied"
    location = re.search(rb"^location:(.*)$", headers, re.I | re.M)
    if (re.search(rb"^cf-mitigated:\s*challenge", headers, re.I | re.M)
            or 300 <= status < 400 and location and WALL.search(location[1])):
        return "challenge"
    return classify_status(status) if 100 <= status <= 599 else "unknown"


def fetch(host: str, path: str, *, proxy: Proxy | None = None,
          timeout: float = 8.0) -> tuple[str, float]:
    """Outcome and duration of one GET, through a proxy or directly."""
    start = time.monotonic()
    deadline = start + BUDGET_FACTOR * timeout
    tunnelled = proxy is None
    try:
        address = (proxy.ip, proxy.port) if proxy else (host, 443)
        with socket.create_connection(address, timeout=timeout) as conn:
            raw = DeadlineSocket(conn, per_operation=timeout, deadline=deadline)
            if proxy:
                establish(raw, proxy.protocol, host)
            raw.arm()
            with ssl.create_default_context().wrap_socket(conn, server_hostname=host) as tls:
                tunnelled = True
                stream = DeadlineSocket(tls, per_operation=timeout, deadline=deadline)
                stream.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                                "User-Agent: system-proxy-checker/0.1\r\nAccept: text/html\r\n"
                                "Connection: close\r\n\r\n").encode("ascii"))
                data = bytearray()
                while b"\r\n\r\n" not in data and len(data) < 65_536:
                    chunk = stream.recv(4096)
                    if not chunk:
                        break
                    data.extend(chunk)
        headers = bytes(data).partition(b"\r\n\r\n")[0]
        match = re.match(rb"HTTP/1\.[01] (\d{3})\b", headers)
        outcome = classify_response(int(match[1]), headers) if match else "unknown"
    except (OSError, ValueError):
        outcome = "network_error" if tunnelled else "proxy_error"
    return outcome, round((time.monotonic() - start) * 1000, 1)


def check_site(client, host: str, path: str = "/", *, max_proxies: int = 150,
               workers: int = 8, fetch=fetch) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    proxies = reference_proxies(client, since=since, limit=max_proxies)
    direct, _ = fetch(host, path)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda p: fetch(host, path, proxy=p), proxies))
    for proxy, (outcome, latency) in zip(proxies, results):
        report(host, proxy, outcome, latency_ms=latency, client=client)
    counts = Counter(outcome for outcome, _ in results)
    return {"site": host, "without_proxy": direct, "checked": len(proxies),
            "working": counts["success"], "outcomes": dict(sorted(counts.items()))}


def watch(client, host: str, path: str, days: int, *, now: datetime | None = None) -> str:
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"Duration must be between 1 and {MAX_DAYS} days")
    now = now or datetime.now(timezone.utc)
    expires = (now + timedelta(days=days)).isoformat()
    client.query(SCHEMA)
    client.query(
        "INSERT INTO watched_sites (target_id,path,expires_at,created_at) VALUES (?,?,?,?) "
        "ON CONFLICT(target_id) DO UPDATE SET path=excluded.path,expires_at=excluded.expires_at",
        (host, path, expires, now.isoformat()))
    return expires


def stop(client, host: str) -> None:
    client.query(SCHEMA)
    client.query("DELETE FROM watched_sites WHERE target_id=?", (host,))


def watched(client, *, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    client.query(SCHEMA)
    return _rows(client, "SELECT target_id,path,expires_at FROM watched_sites "
                         "WHERE expires_at>? ORDER BY target_id", (now.isoformat(),))


def prune(client, *, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    client.query("DELETE FROM target_observations WHERE checked_at<?",
                 ((now - timedelta(days=RETENTION_DAYS)).isoformat(),))


def clean_path(path: str) -> str:
    if not re.fullmatch(r"/[!-~]{0,500}", path):
        raise ValueError("Path must start with / and hold no spaces")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check the proxies against a site")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check now, and daily for --days")
    check.add_argument("site")
    check.add_argument("--path", default="/", help="public page to request")
    check.add_argument("--days", type=int, default=0, help="0 checks only once")
    commands.add_parser("stop", help="end the daily checks").add_argument("site")
    commands.add_parser("list", help="sites checked daily")
    commands.add_parser("run", help="check every site still being followed")
    args = parser.parse_args(argv)
    try:
        host = site_key(args.site) if hasattr(args, "site") else None
        if args.command == "check":
            path = clean_path(args.path)
            client = D1Client.from_env()
            expires = watch(client, host, path, args.days) if args.days else None
            result = {**check_site(client, host, path), "daily_until": expires}
        elif args.command == "stop":
            stop(D1Client.from_env(), host)
            result = {"site": host, "status": "stopped"}
        else:
            client = D1Client.from_env()
            result = watched(client)
            if args.command == "run":
                result = [check_site(client, s["target_id"], s["path"]) for s in result]
                prune(client)
    except (D1Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
