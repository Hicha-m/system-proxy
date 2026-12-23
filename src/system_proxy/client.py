"""Read the proxies that work for a given site from Cloudflare D1.

Standard library only, so any project can install and use it:

    from system_proxy.client import get_proxies
    proxies = get_proxies("www.linkedin.com", limit=10)

Reading needs a token with "D1 Read"; report() needs "D1 Write".
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .d1_storage import PROTOCOLS, D1Client, D1Error
from .destination import OUTCOMES, classify_status, domain_key, wilson_lower
from .project_export import proxy_url

MAX_ROWS = 5000


@dataclass(frozen=True)
class Proxy:
    ip: str
    port: int
    protocol: str
    verified: bool  # True: worked on this site. False: only passed the general check.
    score: float | None
    checked_at: str
    latency_ms: float | None = None

    @property
    def url(self) -> str:
        return proxy_url(self.protocol, self.ip, self.port)

    @property
    def requests(self) -> dict[str, str]:
        """Value for the `proxies` argument of requests."""
        return {"http": self.url, "https": self.url}


def site_key(site: str) -> str:
    """Hostname of a site given as a hostname or as a URL."""
    if isinstance(site, str) and "://" in site:
        site = urlsplit(site.strip()).hostname or ""
    return domain_key(site)


def _site_names(site: str) -> tuple[str, str]:
    bare = site_key(site).removeprefix("www.")
    return bare, "www." + bare


def _rows(client, sql, params=()):
    return client.query(sql, params)[0].get("results") or []


def reference_proxies(client, *, since: str, limit: int) -> list[Proxy]:
    """Proxies whose latest general connectivity check succeeded."""
    rows = _rows(client, (
        "SELECT ip,port,protocol,wilson_score,last_checked_at FROM ranking_snapshots "
        "WHERE scope='reference' AND project_id='' AND target_id='' "
        "AND last_outcome='success' AND last_checked_at>=? "
        f"ORDER BY wilson_score DESC,last_checked_at DESC LIMIT {int(limit)}"
    ), (since,))
    return [Proxy(r["ip"], r["port"], r["protocol"], False,
                  r["wilson_score"], r["last_checked_at"]) for r in rows]


def _site_history(client, site: str, since: str) -> dict:
    rows = _rows(client, (
        "SELECT ip,port,protocol,outcome,latency_ms,checked_at FROM target_observations "
        "WHERE project_id='' AND target_id IN (?,?) AND checked_at>=? "
        f"ORDER BY checked_at DESC LIMIT {MAX_ROWS}"
    ), (*_site_names(site), since))
    history = {}
    for row in rows:
        history.setdefault((row["ip"], row["port"], row["protocol"]), []).append(row)
    return history


def get_proxies(site: str, *, limit: int = 20, protocol: str | None = None,
                max_age_hours: int = 48, only_verified: bool = False,
                client=None) -> list[Proxy]:
    """Best proxies for a site, those that recently worked on it first.

    Unless only_verified is set, the list is completed with proxies that passed
    the general check and were never seen failing on this site.
    """
    if not 1 <= limit <= 1000 or not 1 <= max_age_hours <= 720:
        raise ValueError("Invalid limit or max_age_hours")
    if protocol is not None and protocol not in PROTOCOLS:
        raise ValueError("Unsupported protocol")
    client = client or D1Client.from_env()
    since = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
    history = _site_history(client, site, since)
    found = []
    for key, rows in history.items():
        latest = rows[0]
        if latest["outcome"] != "success":
            continue
        good = sum(r["outcome"] == "success" for r in rows)
        found.append(Proxy(*key, True, wilson_lower(good, len(rows) - good),
                           latest["checked_at"], latest["latency_ms"]))
    found.sort(key=lambda p: (-p.score, p.latency_ms if p.latency_ms is not None else 1e9))
    if not only_verified:
        found += [p for p in reference_proxies(client, since=since, limit=1000)
                  if (p.ip, p.port, p.protocol) not in history]
    return [p for p in found if protocol in (None, p.protocol)][:limit]


def report(site: str, proxy, outcome: str | int, *, latency_ms: float | None = None,
           client=None) -> None:
    """Record how a request to the site went: an HTTP status or an outcome name."""
    status = None
    if isinstance(outcome, int):
        # 999 is LinkedIn's refusal; it is outside the range D1 accepts.
        status = outcome if outcome != 999 else None
        outcome = classify_status(outcome) if status is not None else "target_denied"
    if outcome not in OUTCOMES:
        raise ValueError("Invalid outcome")
    client = client or D1Client.from_env()
    client.query(
        "INSERT INTO target_observations (event_id,project_id,target_id,ip,port,protocol,"
        "outcome,latency_ms,http_status,verified_https,checked_at) "
        "SELECT ?,'',?,ip,port,protocol,?,NULLIF(?,''),NULLIF(?,''),1,? "
        "FROM proxy_endpoints WHERE ip=? AND port=? AND protocol=?",
        (uuid.uuid4().hex, site_key(site), outcome, latency_ms, status,
         datetime.now(timezone.utc).isoformat(), proxy.ip, proxy.port, proxy.protocol),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="List the proxies that work for a site")
    parser.add_argument("site", help="hostname or URL, e.g. www.linkedin.com")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--protocol", choices=sorted(PROTOCOLS))
    parser.add_argument("--max-age-hours", type=int, default=48)
    parser.add_argument("--only-verified", action="store_true",
                        help="leave out proxies that were not checked on this site")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        proxies = get_proxies(args.site, limit=args.limit, protocol=args.protocol,
                              max_age_hours=args.max_age_hours,
                              only_verified=args.only_verified)
    except (D1Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps([{"url": p.url, **asdict(p)} for p in proxies], indent=2))
    else:
        for proxy in proxies:
            print(proxy.url)
    return 0 if proxies else 3


if __name__ == "__main__":
    raise SystemExit(main())
