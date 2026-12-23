"""Regressions found by the December 2026 audit. Strictly offline."""
from __future__ import annotations

import http.client
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from system_proxy import collect, daily
from system_proxy.campaign import _execute_batch
from system_proxy.collect import Collector, normalize_endpoint
from system_proxy.d1_storage import D1Client, D1Error, plan_reference_sync
from system_proxy.destination import DestinationHealth, Observation
from system_proxy.gateway import upstream_tunnel
from system_proxy.history import History
from system_proxy.observability import load_observability
from system_proxy.project_export import export_projects, proxy_url
from system_proxy.reference import TARGET as REFERENCE
from system_proxy.retention import prune_history
from system_proxy.select import ranked_candidates
from system_proxy.verification import Check, check_one

ROOT = Path(__file__).resolve().parents[1]
TARGET = "https://example.com/"  # Previous reference site.
URL_CHECKS = """CREATE TABLE url_checks (ip TEXT, port INTEGER, protocol TEXT,
    target_url TEXT, outcome TEXT, latency_ms REAL, checked_at TEXT)"""


def utc(**delta):
    return datetime.now(timezone.utc) - timedelta(**delta)


class TempDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "campaign.sqlite3"


class TarpitTests(unittest.TestCase):
    """A peer dripping bytes resets a plain socket timeout forever."""

    def drip(self, first=b""):
        local, remote = socket.socketpair()
        stop = threading.Event()

        def feed():
            try:
                remote.sendall(first)
                while not stop.wait(0.05):
                    remote.sendall(b"x")
            except OSError:
                pass
        thread = threading.Thread(target=feed, daemon=True)
        thread.start()

        def finish():
            stop.set()
            thread.join(2)
            local.close()
            remote.close()
        self.addCleanup(finish)
        return local

    def test_checker_gives_up_within_its_total_budget(self):
        conn = self.drip(b"HTTP/1.1 200 OK\r\nX-Slow: ")
        with patch("system_proxy.socks.socket.create_connection", return_value=conn):
            start = time.monotonic()
            result = check_one("8.8.8.8", 8080, "http", 0.2)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual((result.status, result.reason), ("failed", "timeout"))

    def test_gateway_upstream_handshake_has_one_deadline(self):
        conn = self.drip(b"HTTP/1.1 200 OK\r\nX-Slow: ")
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            upstream_tunnel("8.8.8.8", 8080, "http", "example.com", timeout=0.4,
                            dial=lambda *a, **k: conn)
        self.assertLess(time.monotonic() - start, 3)


class CollectorTests(unittest.TestCase):
    def test_truncated_response_does_not_abort_other_sources(self):
        def fetch(url, timeout, size):
            if "geonode" in url:
                raise http.client.IncompleteRead(b"partial")
            return b'[{"proxy": "http://8.8.8.8:80"}]'
        report = Collector(fetch=fetch).collect(["geonode", "hproxy"])
        self.assertEqual(len(report.proxies), 1)
        self.assertEqual(len(report.sources["geonode"]["errors"]), 1)

    def test_provider_refusal_is_not_retried(self):
        url = collect.SOURCES["geonode"].page_url(1, 500)

        class Refusing:
            def open(self, *args, **kwargs):
                raise HTTPError(url, 429, "slow down", {}, None)
        with patch("system_proxy.collect.build_opener", return_value=Refusing()) as built:
            with self.assertRaises(HTTPError):
                collect.http_fetch(url)
        self.assertEqual(built.call_count, 1)

    def test_multicast_rejected_and_ipv6_export_is_bracketed(self):
        with self.assertRaises(ValueError):
            normalize_endpoint("224.0.0.1:80")
        self.assertEqual(proxy_url("http", "2606:4700::1111", 80),
                         "http://[2606:4700::1111]:80")


class D1PriorityTests(TempDatabase):
    def test_working_proxies_are_synced_before_low_ips_and_late_failures(self):
        stamp = utc(minutes=5)
        with History(self.db) as h:
            h.import_candidates([{"ip": f"8.8.{i}.8", "port": 80, "protocols": ["http"],
                                  "sources": ["geonode"]} for i in range(60)])
            h.conn.execute(URL_CHECKS)
            # Good proxies: highest IPs, checked first, then a wave of failures.
            for order, i in enumerate(reversed(range(60))):
                h.conn.execute("INSERT INTO url_checks VALUES (?,?,?,?,?,?,?)", (
                    f"8.8.{i}.8", 80, "http", TARGET,
                    "success" if i >= 55 else "proxy_error", 10,
                    (stamp + timedelta(seconds=order)).isoformat()))
            h.conn.commit()
        plan = plan_reference_sync(self.db, max_endpoints=10, max_events=8)
        good = {f"8.8.{i}.8" for i in range(55, 60)}
        self.assertTrue(good <= {row[0] for row in plan["endpoints"]})
        self.assertTrue(good <= {row[3] for row in plan["scores"] if row[6]})
        self.assertEqual((len(plan["endpoints"]), len(plan["events"])), (10, 8))

    def test_network_glitch_is_retried_then_reported(self):
        class Flaky:
            def __init__(self, failures):
                self.failures, self.calls = failures, 0
            def open(self, request, timeout):
                self.calls += 1
                if self.calls <= self.failures:
                    raise URLError("reset")
                return self
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                pass
            def read(self, size):
                return b'{"success": true, "result": []}'
        for failures, ok in ((2, True), (3, False)):
            opener = Flaky(failures)
            client = D1Client("a" * 32, "b" * 36, "token", opener=opener,
                              sleep=lambda _: None)
            if ok:
                self.assertEqual(client.query("SELECT 1"), [])
            else:
                with self.assertRaises(D1Error):
                    client.query("SELECT 1")
            self.assertEqual(opener.calls, 3)


class DailyTests(TempDatabase):
    @staticmethod
    def fetch(url, timeout, size):
        return b"8.8.8.8:8080\n" if url.endswith("/http.txt") else b"[]"

    @staticmethod
    def failing(entries, **kwargs):
        return [Check(ip, port, proto, "failed", None, "timeout", utc().isoformat())
                for ip, port, proto in entries]

    def test_reference_outage_is_not_blamed_on_proxies(self):
        with History(self.db) as h:
            health = DestinationHealth(h)
            h.conn.execute(URL_CHECKS)
            from collections import Counter
            for reference_up, status in ((False, "unavailable"), (True, "failed")):
                totals = Counter()
                self.assertEqual(_execute_batch(
                    h, health, [("8.8.8.8", 80, "http")], 1, 1, totals,
                    self.failing, lambda: reference_up), reference_up)
                self.assertEqual(totals, {status: 1})

    def test_persistent_outage_stops_and_day_can_be_retried(self):
        def fetch(url, timeout, size):
            return (b"\n".join(b"8.8.8.%d:80" % i for i in range(1, 9))
                    if url.endswith("/http.txt") else b"[]")
        with patch.object(daily, "reference_checker", return_value=lambda: False):
            result = daily.run_daily(db=self.db, batch_size=1, fetch=fetch,
                                     verifier=self.failing)
        self.assertEqual(result["status"], "reference_unavailable")
        self.assertEqual(result["attempted"], daily.MAX_REFERENCE_OUTAGES)
        with History(self.db) as h:
            self.assertEqual(h.conn.execute(
                "SELECT COUNT(*) FROM daily_runs").fetchone()[0], 0)

    def test_run_delayed_past_midnight_does_not_cancel_the_next_one(self):
        def run(now=None):
            return daily.run_daily(db=self.db, fetch=self.fetch,
                                   verifier=self.failing, now=now)["status"]
        noon = datetime.now(timezone.utc).replace(hour=12, minute=0)
        self.assertEqual(run(noon), "ok")
        for hours, expected in ((2, "already_completed_today"), (10, "ok")):
            with History(self.db) as h, h.conn:
                h.conn.execute("UPDATE daily_runs SET ended_at=?",
                               ((noon - timedelta(hours=hours)).isoformat(),))
            self.assertEqual(run(noon), expected)

    def test_longest_waiting_rechecks_come_first(self):
        with History(self.db) as h:
            h.conn.execute(URL_CHECKS)
            for ip, days in (("1.1.1.1", 4), ("9.9.9.9", 8)):
                h.conn.execute("INSERT INTO endpoints VALUES (?,80,'http')", (ip,))
                h.conn.execute("INSERT INTO url_checks VALUES (?,80,'http',?,?,?,?)",
                               (ip, TARGET, "proxy_error", None, utc(days=days).isoformat()))
            selected, _ = daily.plan_checks(h.conn, previous_keys=set(),
                                            now=utc(), max_checks=1)
        self.assertEqual(selected[0][0], "9.9.9.9")


class HistoryTests(TempDatabase):
    def test_non_utc_observations_are_ordered_by_instant(self):
        paris = timezone(timedelta(hours=2))
        with History(self.db) as h:
            health = DestinationHealth(h)
            for outcome, stamp in (("success", utc(minutes=30).astimezone(paris)),
                                   ("proxy_error", utc(minutes=1))):
                health.record(Observation("8.8.8.8", 80, "http", "example.com",
                                          outcome, stamp.isoformat()))
            row = health.report("example.com")["ranked"][0]
        self.assertEqual(row["destination_latest_outcome"], "proxy_error")

    def test_selection_never_reads_the_whole_inventory(self):
        with History(self.db) as h:
            h.import_candidates([{"ip": f"8.8.{i}.8", "port": 80, "protocols": ["http"],
                                  "sources": ["geonode"]} for i in range(200)])
            h.add_checks([Check("8.8.7.8", 80, "http", "passed", 5, "ok",
                                utc().isoformat())])
            statements = []
            h.conn.set_trace_callback(statements.append)
            found = ranked_candidates(h)
            h.conn.set_trace_callback(None)
        self.assertEqual([c["ip"] for c in found], ["8.8.7.8"])
        self.assertLess(len(statements), 10)

    def test_dashboard_names_real_checker_reasons(self):
        with History(self.db) as h:
            h.add_checks([Check("8.8.8.8", 80, "http", "passed", 5,
                                "verified_https_content", utc().isoformat())])
        self.assertEqual(load_observability(self.db)["check_reasons"],
                         {"verified_https_content": 1})


class ReferenceSiteTests(TempDatabase):
    def add(self, h, target, outcome, stamp, ip="8.8.8.8"):
        h.conn.execute("INSERT OR IGNORE INTO endpoints VALUES (?,80,'http')", (ip,))
        h.conn.execute("INSERT INTO url_checks VALUES (?,80,'http',?,?,?,?)",
                       (ip, target, outcome, 10, stamp.isoformat()))

    def test_history_from_previous_site_still_counts(self):
        self.assertNotIn("example.com", REFERENCE)
        with History(self.db) as h:
            h.conn.execute(URL_CHECKS)
            self.add(h, TARGET, "success", utc(days=1))
            _, plan = daily.plan_checks(h.conn, previous_keys={("8.8.8.8", 80, "http")},
                                        now=utc(), max_checks=5)
            self.assertEqual((plan["due_success"], plan["previously_unchecked"]), (1, 0))
            self.add(h, REFERENCE, "success", utc(minutes=2))
            counts = export_projects(h.conn, self.root / "out")
            self.assertEqual(counts["reference-http"], 1)
            # The newest result wins, whichever site produced it.
            self.add(h, REFERENCE, "proxy_error", utc(minutes=1))
            counts = export_projects(h.conn, self.root / "out")
            self.assertEqual(counts["reference-http"], 0)

    def test_cleaning_policy_keeps_latest_and_shrinks_the_file(self):
        with History(self.db) as h:
            h.conn.execute(URL_CHECKS)
            for i in range(200):
                ip = f"8.8.{i}.8"
                for days in (60, 50, 40, 35):
                    self.add(h, TARGET, "proxy_error", utc(days=days), ip)
            self.add(h, REFERENCE, "success", utc(days=1), "8.8.0.8")
            self.add(h, TARGET, "success", utc(days=29), "8.8.0.8")
            h.conn.commit()
        size = self.db.stat().st_size
        result = prune_history(self.db, apply=True)
        self.assertEqual((result["days"], result["deleted"]), (30, 199 * 3 + 4))
        self.assertTrue(result["vacuumed"])
        self.assertLess(self.db.stat().st_size, size)
        self.assertEqual(prune_history(self.db, apply=True)["deleted"], 0)


class BootstrapScriptTests(TempDatabase):
    def test_disabled_sync_fails_daily_but_not_bootstrap(self):
        with History(self.db):
            pass
        shim = self.root / "bin" / "python3"
        shim.parent.mkdir()
        # Skip only the networked campaign; run every other step for real.
        shim.write_text(f'#!/bin/sh\n[ "$2" = system_proxy.daily ] && exit 0\n'
                        f'exec "{sys.executable}" "$@"\n')
        shim.chmod(0o755)
        for script, expected in (("ci/daily.sh", 1), ("ci/d1-bootstrap.sh", 0)):
            env = {**os.environ, "SYSTEM_PROXY_DATA_DIR": str(self.root),
                   "PATH": f"{shim.parent}:{os.environ['PATH']}",
                   "PROXY_D1_SYNC_ENABLED": "0"}
            env.pop("PROXY_D1_BOOTSTRAP", None)
            result = subprocess.run(["bash", script], cwd=ROOT, env=env, timeout=60,
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
