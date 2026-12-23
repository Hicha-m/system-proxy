"""Client and site checks against an in-memory D1. Strictly offline."""
from __future__ import annotations

import contextlib
import io
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_d1_storage import InMemoryD1

from system_proxy import client as api
from system_proxy import site_check

NOW = datetime.now(timezone.utc)


def hours_ago(hours):
    return (NOW - timedelta(hours=hours)).isoformat()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.d1 = InMemoryD1()
        self.addCleanup(self.d1.conn.close)

    def endpoint(self, ip, *, score=50, outcome="success", hours=1, protocol="http"):
        self.d1.query("INSERT INTO proxy_endpoints VALUES (?,8080,?,?,?)",
                      (ip, protocol, hours_ago(9), hours_ago(hours)))
        self.d1.query(
            "INSERT INTO ranking_snapshots (scope,ip,port,protocol,wilson_score,last_outcome,"
            "last_checked_at,computed_at) VALUES ('reference',?,8080,?,?,?,?,?)",
            (ip, protocol, score, outcome, hours_ago(hours), hours_ago(hours)))
        return api.Proxy(ip, 8080, protocol, False, score, hours_ago(hours))

    def ips(self, site="www.linkedin.com", **kwargs):
        return [p.ip for p in api.get_proxies(site, client=self.d1, **kwargs)]

    def test_verified_first_then_unknown_and_never_the_refused_ones(self):
        self.endpoint("8.8.8.1", score=90)
        works = self.endpoint("8.8.8.2", score=10)
        refused = self.endpoint("8.8.8.3", score=95)
        self.endpoint("8.8.8.4", outcome="proxy_error")
        self.endpoint("8.8.8.5", hours=100)
        api.report("www.linkedin.com", works, 200, latency_ms=12.5, client=self.d1)
        api.report("www.linkedin.com", refused, 999, client=self.d1)
        self.assertEqual(self.ips(), ["8.8.8.2", "8.8.8.1"])
        self.assertEqual(self.ips(only_verified=True), ["8.8.8.2"])
        best = api.get_proxies("https://linkedin.com/jobs", client=self.d1)[0]
        self.assertTrue(best.verified)
        self.assertEqual(best.url, "http://8.8.8.2:8080")
        self.assertEqual(best.latency_ms, 12.5)
        # Another site is not affected by what happened on LinkedIn.
        self.assertEqual(self.ips("example.org"), ["8.8.8.3", "8.8.8.1", "8.8.8.2"])

    def test_latest_outcome_wins(self):
        proxy = self.endpoint("8.8.8.1")
        api.report("example.org", proxy, "success", client=self.d1)
        api.report("example.org", proxy, "proxy_error", client=self.d1)
        self.assertEqual(self.ips("example.org"), [])

    def test_protocol_filter_and_limit(self):
        self.endpoint("8.8.8.1")
        self.endpoint("8.8.8.2", protocol="socks5")
        self.assertEqual(self.ips(protocol="socks5"), ["8.8.8.2"])
        self.assertEqual(len(self.ips(limit=1)), 1)

    def test_report_ignores_unknown_proxy_and_rejects_bad_outcome(self):
        stranger = api.Proxy("9.9.9.9", 80, "http", False, None, "")
        api.report("example.org", stranger, 200, client=self.d1)
        count = self.d1.query("SELECT COUNT(*) n FROM target_observations")[0]["results"]
        self.assertEqual(count[0]["n"], 0)
        with self.assertRaises(ValueError):
            api.report("example.org", stranger, "great", client=self.d1)

    def test_check_site_stores_results_the_client_can_read(self):
        self.endpoint("8.8.8.1")
        self.endpoint("8.8.8.2")

        def fetch(host, path, *, proxy=None):
            return ("success" if proxy is None or proxy.ip == "8.8.8.1" else "challenge"), 20.0

        result = site_check.check_site(self.d1, "www.linkedin.com", fetch=fetch)
        self.assertEqual((result["checked"], result["working"]), (2, 1))
        self.assertEqual(result["outcomes"], {"challenge": 1, "success": 1})
        self.assertNotIn("8.8.8", str(result))
        self.assertEqual(self.ips(), ["8.8.8.1"])

    def test_watch_expires_can_be_replaced_and_stopped(self):
        def sites(days):
            return [s["target_id"] for s in
                    site_check.watched(self.d1, now=NOW + timedelta(days=days))]

        site_check.watch(self.d1, "example.org", "/", 30, now=NOW)
        self.assertEqual((sites(29), sites(31)), (["example.org"], []))
        site_check.watch(self.d1, "example.org", "/", 60, now=NOW)
        self.assertEqual(sites(31), ["example.org"])
        site_check.stop(self.d1, "example.org")
        self.assertEqual(sites(0), [])
        with self.assertRaises(ValueError):
            site_check.watch(self.d1, "example.org", "/", 91)

    def test_prune_keeps_recent_observations(self):
        proxy = self.endpoint("8.8.8.1")
        api.report("example.org", proxy, 200, client=self.d1)
        site_check.prune(self.d1, now=NOW + timedelta(days=29))
        self.assertEqual(self.ips("example.org", only_verified=True), ["8.8.8.1"])
        site_check.prune(self.d1, now=NOW + timedelta(days=31))
        self.assertEqual(self.ips("example.org", only_verified=True), [])


class ResponseTests(unittest.TestCase):
    def test_refusals_and_login_walls_are_not_successes(self):
        cases = [
            (200, b"", "success"),
            (301, b"Location: https://fr.linkedin.com/", "success"),
            (302, b"Location: https://www.linkedin.com/authwall?x=1", "challenge"),
            (403, b"cf-mitigated: challenge", "challenge"),
            (403, b"", "target_denied"),
            (429, b"", "rate_limited"),
            (999, b"", "target_denied"),
            (503, b"", "unknown"),
        ]
        for status, headers, expected in cases:
            raw = b"HTTP/1.1 " + str(status).encode() + b" X\r\n" + headers + b"\r\nA: b"
            with self.subTest(status=status, headers=headers):
                self.assertEqual(site_check.classify_response(status, raw), expected)

    def test_command_line_rejects_bad_input_without_network(self):
        with patch.dict(os.environ, {}, clear=True), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(site_check.main(["check", "localhost"]), 1)
            self.assertEqual(site_check.main(["check", "example.org", "--path", "/a b"]), 1)
            self.assertEqual(site_check.main(["check", "--path=/", "--", "example.org"]), 1)
            self.assertEqual(api.main(["example.org"]), 1)
        self.assertIn("Missing Cloudflare configuration", err.getvalue())


if __name__ == "__main__":
    unittest.main()
