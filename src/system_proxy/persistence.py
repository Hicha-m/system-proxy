"""Rebuild-safe, private SQLite state for system-proxy.

In Codespaces the project source checkout is disposable; /workspaces persists
across container rebuilds. No Cloudflare credentials or data leave the machine.
A deleted Codespace is NOT covered; off-site backups are a separate decision.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import stat
import tempfile
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path


class StorageError(RuntimeError):
    """Invalid or unsafe local SQLite state; never silently overwrite."""


def data_directory(*, env=None, workspace_root: Path = Path("/workspaces")) -> Path:
    env = os.environ if env is None else env
    if env.get("SYSTEM_PROXY_DATA_DIR"):
        return Path(env["SYSTEM_PROXY_DATA_DIR"]).expanduser().resolve()
    if workspace_root.is_dir():
        return (workspace_root / ".system-proxy-state").resolve()
    if env.get("CODESPACES", "").lower() == "true":
        raise StorageError("Codespace workspace volume is missing; refusing ephemeral state")
    return (Path(env.get("HOME", str(Path.home()))) /
            ".local/share/system-proxy").resolve()


def _private_dir(path: Path):
    if path.is_symlink():
        raise StorageError("Refusing a symlinked storage directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def _backup_dir(data_dir: Path) -> Path:
    # Outside the state folder and outside the Git checkout.
    return data_dir.parent / ("." + data_dir.name.lstrip(".") + "-backups")


@contextmanager
def _locked(data_dir: Path):
    _private_dir(data_dir)
    with (data_dir / ".storage.lock").open("a+b") as lock:
        os.chmod(data_dir / ".storage.lock", 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _check(db: Path) -> None:
    if not db.is_file() or db.is_symlink():
        raise StorageError("SQLite database missing or unsafe")
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as conn:
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise StorageError("SQLite integrity check failed")
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='endpoints'"
            ).fetchone():
                raise StorageError("Not a system-proxy campaign database")
    except sqlite3.DatabaseError as exc:
        raise StorageError("SQLite integrity check failed") from exc


def _copy_consistent(source: Path, target: Path):
    """SQLite backup API handles WAL and active readers/writers correctly."""
    _check(source)
    _private_dir(target.parent)
    fd, name = tempfile.mkstemp(prefix=".system-proxy-", suffix=".sqlite3", dir=target.parent)
    os.close(fd)
    tmp = Path(name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as src:
            with closing(sqlite3.connect(tmp, timeout=15)) as dst:
                src.backup(dst, pages=256, sleep=0.1)
        _check(tmp)
        tmp.chmod(0o600)
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _artifact_member(infos: list[zipfile.ZipInfo], candidates: tuple[str, ...]):
    """Select one known artifact path; reject ambiguous or non-regular entries."""
    matches = [info for info in infos if info.filename in candidates]
    if len(matches) > 1:
        raise StorageError("Ambiguous SQLite files in saved artifact")
    if not matches:
        return None
    info = matches[0]
    mode = (info.external_attr >> 16) & 0xFFFF
    if info.is_dir() or stat.S_ISLNK(mode):
        raise StorageError("Unsafe SQLite entry in saved artifact")
    return info


def _restore_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo,
                        target: Path) -> None:
    """Restore one fixed-name ZIP member through a checked temporary file."""
    if target.is_symlink():
        raise StorageError("Refusing a symlinked SQLite restore target")
    _private_dir(target.parent)
    fd, name = tempfile.mkstemp(prefix=".system-proxy-restore-",
                                suffix=".sqlite3", dir=target.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as output, archive.open(info, "r") as source:
            while chunk := source.read(1024 * 1024):
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        tmp.chmod(0o600)
        _check(tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def restore_artifact(archive_path: Path, data_dir: Path) -> dict:
    """Restore the campaign and two backups from old or current GH artifacts.

    Older artifacts contain campaign.sqlite3 at the ZIP root. Artifacts
    uploaded with both .state/ and .state-backups/ retain those folder names.
    Missing backup generations are safely initialized from the
    integrity-checked campaign database so the first migrated run is healthy.
    """
    if data_dir.is_symlink():
        raise StorageError("Refusing a symlinked storage directory")
    data_dir = data_dir.expanduser().resolve()
    _private_dir(data_dir)
    backups = _backup_dir(data_dir)
    _private_dir(backups)
    database = data_dir / "campaign.sqlite3"

    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            infos = archive.infolist()
            db_info = _artifact_member(infos, ("campaign.sqlite3", ".state/campaign.sqlite3"))
            if db_info is None:
                raise StorageError("Saved artifact has no campaign SQLite database")
            _restore_zip_member(archive, db_info, database)

            restored_backups = []
            for filename in ("latest.sqlite3", "previous.sqlite3"):
                info = _artifact_member(
                    infos, (f".state-backups/{filename}", filename)
                )
                if info is not None:
                    _restore_zip_member(archive, info, backups / filename)
                    restored_backups.append(filename)
    except zipfile.BadZipFile as exc:
        raise StorageError("Saved artifact is not a valid ZIP archive") from exc

    # Legacy artifacts have no backup directory. Seed two real, verified
    # generations from the restored campaign instead of reporting false
    # missing-backup alerts on every fresh GitHub-hosted runner.
    snapshots_created = 0
    for _ in range(2):
        current = status(data_dir)
        if current["latest_backup"] is True and current["previous_backup"] is True:
            break
        if snapshot(data_dir) != "saved":
            raise StorageError("Could not initialize SQLite backup generations")
        snapshots_created += 1

    final_status = status(data_dir)
    return {
        "storage": "restored",
        "archive_backups": restored_backups,
        "initialized_backups": snapshots_created,
        "latest_backup": final_status["latest_backup"],
        "previous_backup": final_status["previous_backup"],
    }


def prepare(data_dir: Path, *, legacy: Path | None = None) -> str:
    """Idempotent startup: use existing DB, restore snapshot or migrate legacy."""
    if data_dir.is_symlink():
        raise StorageError("Refusing a symlinked storage directory")
    data_dir = data_dir.resolve()
    db = data_dir / "campaign.sqlite3"
    with _locked(data_dir):
        if db.exists() or db.is_symlink():
            _check(db)  # fail closed on corruption; never silently replace
            db.chmod(0o600)
            return "existing"
        backups = _backup_dir(data_dir)
        found_corrupt_backup = False
        for candidate in (backups / "latest.sqlite3", backups / "previous.sqlite3"):
            if candidate.is_file():
                try:
                    _copy_consistent(candidate, db)
                    return "restored"
                except StorageError:
                    found_corrupt_backup = True
                    continue
        if legacy and legacy.resolve() != db and legacy.is_file():
            _copy_consistent(legacy, db)
            return "migrated"
        if found_corrupt_backup:
            raise StorageError("All available SQLite backups are invalid")
        return "empty"


def snapshot(data_dir: Path) -> str:
    """Keep two verified generations; never overwrite the only valid copy."""
    data_dir = data_dir.resolve()
    db = data_dir / "campaign.sqlite3"
    with _locked(data_dir):
        if not db.is_file():
            return "no_database"
        _check(db)
        backups = _backup_dir(data_dir)
        _private_dir(backups)
        staging = backups / ".incoming.sqlite3"
        # Remove abandoned staging output from a killed previous process.
        staging.unlink(missing_ok=True)
        _copy_consistent(db, staging)
        latest = backups / "latest.sqlite3"
        previous = backups / "previous.sqlite3"
        if latest.exists():
            try:
                _check(latest)
            except StorageError:
                # Do not replace a good previous with a corrupt latest.
                latest.unlink()
            else:
                os.replace(latest, previous)
        os.replace(staging, latest)
        return "saved"


def status(data_dir: Path) -> dict:
    data_dir = data_dir.resolve()
    db = data_dir / "campaign.sqlite3"
    state = {"database": str(db), "status": "no_database",
             "latest_backup": False, "previous_backup": False}
    for kind, filename in (("latest_backup", "latest.sqlite3"),
                           ("previous_backup", "previous.sqlite3")):
        f = _backup_dir(data_dir) / filename
        if f.is_file():
            try:
                _check(f)
                state[kind] = True
            except StorageError:
                state[kind] = "corrupt"
    if db.exists():
        try:
            _check(db)
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                state["endpoints"] = conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0]
            state["status"] = "ok"
        except StorageError:
            state["status"] = "corrupt"
    return state


def main(argv=None):
    parser = argparse.ArgumentParser(description="Codespace rebuild-safe SQLite lifecycle")
    parser.add_argument("action", choices=("prepare", "snapshot", "status", "restore-artifact"))
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--legacy", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args(argv)
    root = args.data_dir or data_directory()
    try:
        if args.action == "prepare":
            legacy = args.legacy or (Path.home() / ".local/share/system-proxy/campaign.sqlite3")
            result = prepare(root, legacy=legacy)
            if result == "migrated":
                snapshot(root)  # Ensure a protected first generation immediately.
            print(str(root))  # For scripts; no credentials or private data.
            print(json.dumps({"storage": result}), file=__import__("sys").stderr)
        elif args.action == "snapshot":
            print(json.dumps({"storage_backup": snapshot(root)}))
        elif args.action == "restore-artifact":
            if args.archive is None:
                parser.error("--archive is required for restore-artifact")
            print(json.dumps(restore_artifact(args.archive, root), sort_keys=True))
        else:
            print(json.dumps(status(root), sort_keys=True))
        return 0
    except (StorageError, OSError, sqlite3.DatabaseError) as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}),
              file=__import__("sys").stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
