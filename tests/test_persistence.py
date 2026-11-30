"""P0: offline regression for Codespace rebuilds and SQLite recovery."""
from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import stat
import tempfile
import zipfile
import unittest
from pathlib import Path

from system_proxy.history import History
from system_proxy.persistence import (
    StorageError, _backup_dir, data_directory, main, prepare, restore_artifact, snapshot, status,
)


class PersistentCodespaceStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspaces"
        self.workspace.mkdir()
        self.state = self.workspace / ".system-proxy-state"
        self.legacy = self.root / "home/.local/share/system-proxy/campaign.sqlite3"
        self.legacy.parent.mkdir(parents=True)
        self._make_db(self.legacy)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _make_db(path: Path):
        with History(path) as h:
            h.import_candidates([{
                "ip": "8.8.8.8", "port": 8080,
                "protocols": ["http"], "sources": ["test-source"]
            }])

    @staticmethod
    def _count(path: Path):
        with sqlite3.connect(path) as conn:
            return conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0]

    def test_codespace_defaults_to_persistent_workspace_and_home_fallback(self):
        selected = data_directory(
            env={"CODESPACES": "true", "HOME": str(self.root / "home")},
            workspace_root=self.workspace)
        self.assertEqual(selected, self.state)
        fallback = data_directory(
            env={"HOME": str(self.root / "home")},
            workspace_root=self.root / "missing")
        self.assertEqual(fallback, self.root / "home/.local/share/system-proxy")
        with self.assertRaises(StorageError):
            data_directory(env={"CODESPACES": "true"}, workspace_root=self.root / "missing")
        override = self.root / "override"
        self.assertEqual(data_directory(
            env={"SYSTEM_PROXY_DATA_DIR": str(override)}, workspace_root=self.workspace),
            override)

    def test_legacy_migration_is_consistent_and_idempotent(self):
        result = prepare(self.state, legacy=self.legacy)
        self.assertEqual(result, "migrated")
        self.assertEqual(self._count(self.state / "campaign.sqlite3"), 1)
        self.assertTrue(self.legacy.exists())  # never remove the source
        self.assertEqual(prepare(self.state, legacy=self.legacy), "existing")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "campaign.sqlite3").stat().st_mode), 0o600)

    def test_snapshot_survives_simulated_rebuild_and_restores_missing_db(self):
        prepare(self.state, legacy=self.legacy)
        self.assertEqual(snapshot(self.state), "saved")
        backed = _backup_dir(self.state) / "latest.sqlite3"
        self.assertEqual(stat.S_IMODE(backed.stat().st_mode), 0o600)
        # Simulate rebuilt disposable HOME and a missing working SQLite file.
        self.legacy.unlink()
        (self.state / "campaign.sqlite3").unlink()
        self.assertEqual(prepare(self.state, legacy=self.legacy), "restored")
        self.assertEqual(self._count(self.state / "campaign.sqlite3"), 1)
        self.assertEqual(status(self.state)["status"], "ok")

    def test_previous_backup_is_used_when_latest_is_corrupt(self):
        prepare(self.state, legacy=self.legacy)
        snapshot(self.state)
        with sqlite3.connect(self.state / "campaign.sqlite3") as conn:
            conn.execute("INSERT INTO endpoints (ip,port,protocol) VALUES ('9.9.9.9',8080,'http')")
        snapshot(self.state)
        self.assertEqual(self._count(self.state / "campaign.sqlite3"), 2)
        backups = _backup_dir(self.state)
        (backups / "latest.sqlite3").write_bytes(b"corrupt!")
        (self.state / "campaign.sqlite3").unlink()
        self.assertEqual(prepare(self.state, legacy=self.legacy), "restored")
        self.assertEqual(self._count(self.state / "campaign.sqlite3"), 1)

    def test_corrupt_primary_is_not_replaced_automatically(self):
        prepare(self.state, legacy=self.legacy)
        snapshot(self.state)
        db = self.state / "campaign.sqlite3"
        db.write_bytes(b"corrupt!")
        with self.assertRaises(StorageError):
            prepare(self.state, legacy=self.legacy)
        self.assertEqual(db.read_bytes(), b"corrupt!")
        self.assertEqual(status(self.state)["status"], "corrupt")

    def test_no_legacy_or_backup_does_not_create_fake_history(self):
        self.legacy.unlink()
        self.assertEqual(prepare(self.state, legacy=self.legacy), "empty")
        self.assertEqual(status(self.state)["status"], "no_database")
        self.assertEqual(snapshot(self.state), "no_database")
        self.assertFalse((self.state / "campaign.sqlite3").exists())

    def test_bad_legacy_fails_without_overwriting_anything(self):
        self.legacy.write_bytes(b"not sqlite")
        with self.assertRaises(StorageError):
            prepare(self.state, legacy=self.legacy)
        self.assertFalse((self.state / "campaign.sqlite3").exists())


    def test_restore_artifact_restores_new_layout_and_both_backup_generations(self):
        source_dir = self.root / "artifact-source"
        source_dir.mkdir()
        source_db = source_dir / "campaign.sqlite3"
        self._make_db(source_db)
        self.assertEqual(snapshot(source_dir), "saved")
        with sqlite3.connect(source_db) as conn:
            conn.execute(
                "INSERT INTO endpoints (ip,port,protocol) VALUES ('9.9.9.9',8080,'http')"
            )
        self.assertEqual(snapshot(source_dir), "saved")

        archive_path = self.root / "new-layout.zip"
        source_backups = _backup_dir(source_dir)
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(source_db, ".state/campaign.sqlite3")
            archive.write(source_backups / "latest.sqlite3",
                          ".state-backups/latest.sqlite3")
            archive.write(source_backups / "previous.sqlite3",
                          ".state-backups/previous.sqlite3")

        result = restore_artifact(archive_path, self.state)
        self.assertEqual(result["storage"], "restored")
        self.assertEqual(set(result["archive_backups"]),
                         {"latest.sqlite3", "previous.sqlite3"})
        self.assertEqual(result["initialized_backups"], 0)
        self.assertTrue(result["latest_backup"])
        self.assertTrue(result["previous_backup"])
        self.assertEqual(self._count(self.state / "campaign.sqlite3"), 2)
        self.assertEqual(self._count(_backup_dir(self.state) / "latest.sqlite3"), 2)
        self.assertEqual(self._count(_backup_dir(self.state) / "previous.sqlite3"), 1)

    def test_restore_artifact_supports_legacy_flat_layout_and_seeds_backups(self):
        source_db = self.root / "legacy-campaign.sqlite3"
        self._make_db(source_db)
        archive_path = self.root / "legacy-layout.zip"
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(source_db, "campaign.sqlite3")

        result = restore_artifact(archive_path, self.state)
        self.assertEqual(result["storage"], "restored")
        self.assertEqual(result["archive_backups"], [])
        self.assertEqual(result["initialized_backups"], 2)
        self.assertTrue(result["latest_backup"])
        self.assertTrue(result["previous_backup"])
        self.assertEqual(self._count(self.state / "campaign.sqlite3"), 1)
        self.assertEqual(status(self.state)["status"], "ok")

    def test_cli_rebuild_status_and_snapshot(self):
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            rc = main(["prepare", "--data-dir", str(self.state),
                       "--legacy", str(self.legacy)])
        self.assertEqual(rc, 0)
        self.assertEqual(stream.getvalue().strip(), str(self.state))
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(main(["snapshot", "--data-dir", str(self.state)]), 0)
        self.assertIn('"saved"', stream.getvalue())


if __name__ == "__main__":
    unittest.main()
