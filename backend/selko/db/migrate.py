"""Apply Selko's SQLite migrations at startup, before anything is served.

Files in ``selko/db/migrations/`` named ``NNNN_description.sql`` are applied in
order, each in its own transaction, and recorded with their SHA-256 in
``schema_migrations``. Rules:

- An applied migration whose file has changed since is refused: the database
  and the code would disagree about the schema, silently. So is an applied
  migration this build does not have, unless the ledger marks it ``additive``
  (it only created non-unique indexes, :func:`is_additive`): an older build runs
  on those unchanged, so a rollback after a release that migrated past the
  server's window can still start.
- Before the first pending migration, the database is copied to
  ``<data dir>/backups/pre-<NNNN>.db`` by :func:`backup_copy` (a paced
  sequential file copy after a full WAL checkpoint): a consistent copy to go
  back to when a migration that is not additive has to be rolled back.
- A migration that fails rolls back whole; the error propagates and the process
  must not start serving (the previous image keeps running).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import time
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

# The copy before a migration is the database file read front to back in
# BACKUP_CHUNK_MIB reads, paced to at most SELKO_BACKUP_MAX_MIB_PER_SECOND (default
# 16), after a full checkpoint has folded the WAL into it. Measured on a disk that
# serves 20 random reads a second (docs/research/2026-11-29-idle-disk-reads.md):
# VACUUM INTO and the backup API read 4 KiB pages one by one, and the backup API
# took 124 s for 317 MB; 8 MiB reads took 6 s. The copy also leaves the database's
# pages in the file cache, so the migration right after it reads them from memory
# (an index build over two tables went from 125 s cold to 1.4 s), and drops its
# own written pages so they do not take that room. A release that migrated on
# 2026-11-29 did not answer /health inside the server's 180 s and was rolled back.
BACKUP_CHUNK_MIB = 8
DEFAULT_BACKUP_MAX_MIB_PER_SECOND = 16.0
BACKUP_PROGRESS_LOG_SECONDS = 10.0


def _backup_rate_setting() -> float:
    try:
        return max(float(os.environ.get("SELKO_BACKUP_MAX_MIB_PER_SECOND", DEFAULT_BACKUP_MAX_MIB_PER_SECOND)), 0.0)
    except ValueError:
        return DEFAULT_BACKUP_MAX_MIB_PER_SECOND


def _drop_cached(fd: int) -> None:
    """Tell the kernel this file's cached pages will not be read again (Linux)."""
    if hasattr(os, "posix_fadvise"):
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def backup_copy(
    conn: sqlite3.Connection,
    db_path: Path,
    target: Path,
    *,
    max_mib_per_second: float | None = None,
    chunk_bytes: int = BACKUP_CHUNK_MIB * 2**20,
    sleep=time.sleep,
    clock=time.monotonic,
) -> dict[str, float]:
    """Copy the database at ``db_path`` (open as ``conn``) to ``target``, paced.

    Consistent because nothing can change the file while it is read: a full
    checkpoint first moves every committed page into it, and a read
    transaction held on ``conn`` during the copy stops any later checkpoint
    from writing into it (a writer only appends to the WAL). If another
    connection keeps the checkpoint from finishing, or has written since,
    the copy is refused rather than taken inconsistent.

    ``max_mib_per_second`` 0 copies unpaced. The copy is written under a
    temporary name, synced, made owner-only and renamed into place, so
    ``target`` is never partial. Returns ``{"mib", "seconds"}``.
    """
    rate = _backup_rate_setting() if max_mib_per_second is None else max_mib_per_second
    busy, wal_frames, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy or wal_frames > 0:
        raise MigrationError("another connection holds the database open; no consistent copy can be taken")
    partial = target.with_name(target.name + ".partial")
    for stale in (partial, target):
        if stale.exists():
            stale.unlink()
    wal = db_path.with_name(db_path.name + "-wal")
    conn.execute("BEGIN")
    try:
        conn.execute("SELECT count(*) FROM sqlite_schema").fetchone()  # the read snapshot
        if wal.exists() and wal.stat().st_size > 0:
            raise MigrationError("the database was written to during its copy; no consistent copy taken")
        total = db_path.stat().st_size
        started = last_log = clock()
        copied = 0
        fsync = getattr(os, "fdatasync", os.fsync)
        with open(db_path, "rb") as source, open(partial, "wb") as out:
            os.chmod(partial, 0o600)
            while chunk := source.read(chunk_bytes):
                out.write(chunk)
                out.flush()
                fsync(out.fileno())
                _drop_cached(out.fileno())
                copied += len(chunk)
                now = clock()
                if rate > 0:
                    due = started + copied / (rate * 2**20)
                    if due > now:
                        sleep(due - now)
                        now = clock()
                if now - last_log >= BACKUP_PROGRESS_LOG_SECONDS and copied < total:
                    last_log = now
                    logger.info(
                        "migrate: backup %d of %d MiB (%.0f s)", copied // 2**20, total // 2**20, now - started
                    )
    except BaseException:
        if partial.exists():
            partial.unlink()
        raise
    finally:
        conn.execute("COMMIT")
    partial.replace(target)
    seconds = clock() - started
    mib = copied / 2**20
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


_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_PLAIN_INDEX = re.compile(r"^CREATE\s+INDEX\s", re.I)


def is_additive(sql: str) -> bool:
    """True when every statement of ``sql`` creates a non-unique index.

    Such a migration changes no table, no row and no query's meaning, so a
    build that does not know it can run on a database that applied it. A
    UNIQUE index is not additive: it changes which writes succeed.
    """
    statements, current = [], ""
    for line in _COMMENT.sub("", sql).splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            if current.strip().rstrip(";").strip():
                statements.append(current.strip())
            current = ""
    if current.strip():
        statements.append(current.strip())
    return bool(statements) and all(_PLAIN_INDEX.match(s) for s in statements)


def _ensure_ledger(conn: sqlite3.Connection, known: list[Migration] | None = None) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, sha256 TEXT NOT NULL,"
        " applied_at TEXT NOT NULL,"
        " additive INTEGER NOT NULL DEFAULT 0 CHECK (additive IN (0, 1))) STRICT"
    )
    columns = [row[1] for row in conn.execute("PRAGMA table_info(schema_migrations)")]
    if "additive" not in columns:
        # A ledger from before the column: add it, and record it for the
        # migrations this build knows (by name and hash, as applied).
        conn.execute(
            "ALTER TABLE schema_migrations ADD COLUMN"
            " additive INTEGER NOT NULL DEFAULT 0 CHECK (additive IN (0, 1))"
        )
        for m in known or []:
            if is_additive(m.sql):
                conn.execute(
                    "UPDATE schema_migrations SET additive = 1 WHERE version = ? AND name = ? AND sha256 = ?",
                    (m.version, m.name, m.sha256),
                )


def applied(conn: sqlite3.Connection, known: list[Migration] | None = None) -> dict[int, tuple[str, str]]:
    _ensure_ledger(conn, known)
    return {v: (n, h) for v, n, h in conn.execute("SELECT version, name, sha256 FROM schema_migrations")}


def _additive_versions(conn: sqlite3.Connection) -> set[int]:
    return {v for (v,) in conn.execute("SELECT version FROM schema_migrations WHERE additive = 1")}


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


def _table_definitions(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table'"))


def _foreign_key_scope(conn: sqlite3.Connection, before: dict[str, str]) -> list[str]:
    """The tables a migration could have left foreign-key violations in.

    Foreign keys are on while a migration runs, so every insert, update and
    drop is checked as it executes. What no statement checks is the rows a
    created or rebuilt table holds against its references, and rows elsewhere
    that point at a table that was rebuilt or dropped: those tables, and no
    other. A whole-database ``foreign_key_check`` read every row of every
    table, minutes on production's disk before the process could serve.
    """
    after = _table_definitions(conn)
    changed = {name for name, sql in after.items() if before.get(name) != sql}
    gone = set(before) - set(after)
    if not changed and not gone:
        return []
    pointing = {
        name for name in after
        if any(row[2] in changed | gone for row in conn.execute(f'PRAGMA foreign_key_list("{name}")'))
    }
    return sorted(changed | pointing)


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
        done = applied(conn, migrations)
        _undo_withdrawn(conn, done)
        additive = _additive_versions(conn)
        newer: list[str] = []
        for version, (name, sha) in sorted(done.items()):
            match = next((m for m in migrations if m.version == version), None)
            if match is None:
                if version not in additive:
                    raise MigrationError(f"database has migration {name} that this build does not know")
                newer.append(name)
                continue
            if match.sha256 != sha:
                raise MigrationError(f"applied migration {name} has changed since it was applied")
        if newer:
            # A newer build added only indexes (a rollback after its release):
            # this build runs on them unchanged, and the newer one finds them
            # applied when it comes back.
            logger.warning(
                "migrate: the database has index-only migrations this build does not know: %s; starting",
                ", ".join(newer),
            )
        pending = [m for m in migrations if m.version not in done]
        if not pending:
            return []
        if done:
            backup_dir = backup_dir or db_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            target = backup_dir / f"pre-{pending[0].version:04d}.db"
            backup_copy(conn, db_path, target)
        names: list[str] = []
        for migration in pending:
            tables_before = _table_definitions(conn)
            try:
                # executescript commits any open transaction before it starts,
                # never after: the script opens the transaction and leaves it
                # open, so the foreign keys are checked before anything commits.
                conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + migration.sql
                    + "\nINSERT INTO schema_migrations (version, name, sha256, applied_at, additive) VALUES "
                    + f"({migration.version}, '{migration.name}', '{migration.sha256}', '{now_text()}',"
                    + f" {int(is_additive(migration.sql))});\n"
                    + f"PRAGMA user_version = {migration.version};\n"
                )
                problems = [
                    problem
                    for table in _foreign_key_scope(conn, tables_before)
                    for problem in conn.execute(f'PRAGMA foreign_key_check("{table}")').fetchall()
                ]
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
