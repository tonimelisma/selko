"""Apply Selko's SQLite migrations at startup, before anything is served.

Files in ``selko/db/migrations/`` named ``NNNN_description.sql`` are applied in
order, each in its own transaction, and recorded with their SHA-256 in
``schema_migrations``. Rules:

- An applied migration whose file has changed since is refused: the database
  and the code would disagree about the schema, silently.
- Before the first pending migration, the database is copied to
  ``<data dir>/backups/pre-<NNNN>.db`` with SQLite's online backup API
  (:func:`backup_copy`) -- a consistent copy to go back to if the new version
  has to be rolled back (the previous image refuses a database with a
  migration it does not know, so the copy is what a rollback starts from).
- A migration that fails rolls back whole; the error propagates and the process
  must not start serving (the previous image keeps running).
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from selko.db.codec import now_text

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_BACKUP = re.compile(r"^pre-(\d{4})\.db$")
# Each migration first copies the whole database, ~300 MB in production, and
# nothing removed the old copies. Keep the newest few: the one taken before the
# latest migration, and one before that.
BACKUPS_KEPT = 2

# The copy before a migration reads the whole database in page order, BACKUP_STEP_PAGES
# pages a step, at most BACKUP_MAX_MIB_PER_SECOND (SELKO_BACKUP_MAX_MIB_PER_SECOND):
# a paced sequential read the disk can serve alongside the host's other services,
# where VACUUM INTO read it in b-tree order and rebuilt every table and index
# first, in one burst of random reads. A release that migrated on 2026-11-29 did
# not answer /health inside the server's 180 s and was rolled back. At the
# default 16 MiB/s a 300 MB database copies in about 20 s; the copy logs its
# progress, and its duration is the ``migrations`` startup phase.
BACKUP_STEP_PAGES = 256
DEFAULT_BACKUP_MAX_MIB_PER_SECOND = 16.0
BACKUP_PROGRESS_LOG_SECONDS = 10.0


def _backup_rate_setting() -> float:
    import os

    try:
        return max(float(os.environ.get("SELKO_BACKUP_MAX_MIB_PER_SECOND", DEFAULT_BACKUP_MAX_MIB_PER_SECOND)), 0.0)
    except ValueError:
        return DEFAULT_BACKUP_MAX_MIB_PER_SECOND


def backup_copy(
    conn: sqlite3.Connection,
    target: Path,
    *,
    max_mib_per_second: float | None = None,
    step_pages: int = BACKUP_STEP_PAGES,
    sleep=None,
    clock=None,
) -> dict[str, float]:
    """Copy the open database to ``target`` with the backup API, paced.

    ``max_mib_per_second`` 0 copies unpaced. Writes to a temporary name and
    renames it into place when complete, so ``target`` is never a partial
    copy. Returns ``{"mib", "seconds"}``.
    """
    import os
    import time

    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    rate = _backup_rate_setting() if max_mib_per_second is None else max_mib_per_second
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    partial = target.with_name(target.name + ".partial")
    for stale in (partial, target):
        if stale.exists():
            stale.unlink()
    started = last_log = clock()
    copied_pages = 0

    def progress(_status: int, remaining: int, total: int) -> None:
        nonlocal copied_pages, last_log
        copied_pages = total - remaining
        now = clock()
        if rate > 0:
            due = started + copied_pages * page_size / (rate * 1024 * 1024)
            if due > now:
                sleep(due - now)
                now = clock()
        if now - last_log >= BACKUP_PROGRESS_LOG_SECONDS and remaining:
            last_log = now
            logger.info(
                "migrate: backup %d of %d MiB (%.0f s)",
                copied_pages * page_size // 2**20, total * page_size // 2**20, now - started,
            )

    destination = sqlite3.connect(str(partial))
    try:
        conn.backup(destination, pages=max(int(step_pages), 1), progress=progress)
    finally:
        destination.close()
    os.chmod(partial, 0o600)
    partial.replace(target)
    seconds = clock() - started
    mib = target.stat().st_size / 2**20
    logger.info(
        "migrate: copied the database to %s before migrating (%.0f MiB in %.1f s, cap %s MiB/s)",
        target, mib, seconds, f"{rate:g}" if rate > 0 else "none",
    )
    return {"mib": mib, "seconds": seconds}


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Withdrawn:
    """A migration that shipped, was withdrawn, and whose number was reused.

    A database that applied it is returned to the state before it, by
    ``undo_sql``, and its ledger row removed, so the replacement applies as on
    any other database. Only a migration whose undo is exact may be listed.
    """

    version: int
    name: str
    sha256: str
    undo_sql: str


# 0004_drop_event_repair_audit.sql dropped the table only when it was empty
# (its guard failed otherwise, which is what stopped production's start), so
# re-creating the empty table from 0001_initial.sql restores the state exactly.
# Production never applied it; a development database may have (ADR 0019).
WITHDRAWN: tuple[Withdrawn, ...] = (
    Withdrawn(
        4,
        "0004_drop_event_repair_audit.sql",
        "1ffed729b82d7833e9fb6f22f0d682ad709a1609d90216f9c61605ee94b627a9",
        """CREATE TABLE event_repair_audit (
    id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    event_id TEXT,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    pre_change TEXT NOT NULL DEFAULT '[]' CHECK (pre_change IS NULL OR json_valid(pre_change)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f','now') || '000Z'),
    CONSTRAINT event_repair_audit_action_check CHECK ((action IN ('merge_duplicate_group', 'merge_source', 'cancel_event', 'resolve_proposal'))),
    CONSTRAINT event_repair_audit_pkey PRIMARY KEY (id),
    CONSTRAINT event_repair_audit_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) STRICT;
CREATE INDEX event_repair_audit_event_created_idx ON event_repair_audit (event_id, created_at DESC);
CREATE INDEX event_repair_audit_user_created_idx ON event_repair_audit (user_id, created_at DESC);
""",
    ),
)


def _undo_withdrawn(conn: sqlite3.Connection, done: dict[int, tuple[str, str]]) -> None:
    """Return a database that applied a withdrawn migration to the state before it."""
    for w in WITHDRAWN:
        if done.get(w.version) != (w.name, w.sha256):
            continue
        later = sorted(v for v in done if v > w.version)
        if later:
            raise MigrationError(
                f"database applied withdrawn {w.name} and later migrations {later}; restore a backup"
            )
        conn.executescript(
            "BEGIN IMMEDIATE;\n" + w.undo_sql
            + f"\nDELETE FROM schema_migrations WHERE version = {w.version};\n"
            + f"PRAGMA user_version = {w.version - 1};\n"
        )
        conn.execute("COMMIT")
        del done[w.version]
        logger.warning("migrate: undid the withdrawn migration %s", w.name)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    sha256: str


def available(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        match = _NAME.match(path.name)
        if not match:
            raise MigrationError(f"migration file name must be NNNN_name.sql: {path.name}")
        sql = path.read_text(encoding="utf-8")
        found.append(
            Migration(int(match.group(1)), path.name, sql, hashlib.sha256(sql.encode()).hexdigest())
        )
    versions = [m.version for m in found]
    if versions != list(range(1, len(found) + 1)):
        raise MigrationError(f"migration versions must be 1..n with no gaps: {versions}")
    return found


def _ensure_ledger(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, sha256 TEXT NOT NULL,"
        " applied_at TEXT NOT NULL) STRICT"
    )


def applied(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    _ensure_ledger(conn)
    return {v: (n, h) for v, n, h in conn.execute("SELECT version, name, sha256 FROM schema_migrations")}


def _register_trigger_functions(conn: sqlite3.Connection) -> None:
    """The functions the triggers call, for writes a migration makes.

    Migrations run before anything subscribes, so live hints and work signals
    have no audience; the timestamp is fixed for the whole run.
    """
    from datetime import timedelta

    from selko.db.codec import to_timestamp, utc_now

    started = utc_now()
    conn.create_function("selko_now", 0, lambda: to_timestamp(started))
    conn.create_function("selko_ts", 1, lambda s: to_timestamp(started + timedelta(seconds=s)))
    conn.create_function("selko_emit_live", 3, lambda *_: None)
    conn.create_function("selko_emit_work", 1, lambda *_: None)
    conn.create_function("selko_touch_event", 1, lambda *_: None)


def migrate(
    db_path: Path | str,
    directory: Path = MIGRATIONS_DIR,
    backup_dir: Path | None = None,
) -> list[str]:
    """Bring the database at ``db_path`` up to date. Returns the names applied."""
    db_path = Path(db_path)
    migrations = available(directory)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _register_trigger_functions(conn)
        done = applied(conn)
        _undo_withdrawn(conn, done)
        for version, (name, sha) in done.items():
            match = next((m for m in migrations if m.version == version), None)
            if match is None:
                raise MigrationError(f"database has migration {name} that this build does not know")
            if match.sha256 != sha:
                raise MigrationError(f"applied migration {name} has changed since it was applied")
        pending = [m for m in migrations if m.version not in done]
        if not pending:
            return []
        if done:
            backup_dir = backup_dir or db_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            target = backup_dir / f"pre-{pending[0].version:04d}.db"
            backup_copy(conn, target)
        names: list[str] = []
        for migration in pending:
            try:
                # executescript commits any open transaction before it starts,
                # never after: the script opens the transaction and leaves it
                # open, so the foreign keys are checked before anything commits.
                conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + migration.sql
                    + "\nINSERT INTO schema_migrations (version, name, sha256, applied_at) VALUES "
                    + f"({migration.version}, '{migration.name}', '{migration.sha256}', '{now_text()}');\n"
                    + f"PRAGMA user_version = {migration.version};\n"
                )
                problems = conn.execute("PRAGMA foreign_key_check").fetchall()
                if problems:
                    raise MigrationError(f"{migration.name} left foreign key violations: {problems[:5]}")
                conn.execute("COMMIT")
            except (sqlite3.Error, MigrationError) as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if isinstance(exc, MigrationError):
                    raise
                raise MigrationError(f"{migration.name} failed and was rolled back: {exc}") from exc
            logger.info("migrate: applied %s", migration.name)
            names.append(migration.name)
        if done:
            prune_backups(backup_dir)
        return names
    finally:
        conn.close()


def prune_backups(backup_dir: Path, keep: int = BACKUPS_KEPT) -> list[str]:
    """Remove all but the ``keep`` newest ``pre-NNNN.db`` copies; returns the names removed.

    Runs only after every pending migration applied, so the copy just taken is
    always kept. Files of any other name are never touched.
    """
    copies = sorted(
        (int(m.group(1)), path)
        for path in backup_dir.iterdir()
        if path.is_file() and (m := _BACKUP.match(path.name))
    )
    removed = []
    for _version, path in copies[: max(len(copies) - keep, 0)]:
        path.unlink()
        logger.info("migrate: removed the old backup %s", path.name)
        removed.append(path.name)
    return removed


def current_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])
