"""The SQLite foundation: schema, migration runner, single writer, codec.

Each test states a property the Postgres version had (or the plan requires)
and fails if the SQLite version loses it.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from selko.db import Database, MigrationError, migrate
from selko.db import codec
from selko.db.errors import CheckViolation, ForeignKeyViolation, InvariantViolation
from selko.db.migrate import MIGRATIONS_DIR, available, current_version

POSTGRES_TABLES = {
    "attachments", "calendar_entries", "calendar_mirror_state",
    "calendar_sync_log", "calendar_work_items", "email_calendar_components",
    "email_folders", "email_ingestion_items", "email_sync_runs", "email_sync_state",
    "emails", "event_change_proposals", "event_identity_hints",
    "event_sources", "events", "global_limits", "graph_api_failures",
    "integration_recoveries", "integrations", "llm_call_log", "oauth_states",
    "operational_incidents", "sender_rules",
    "usage_quotas", "user_calendar_settings", "users",
}


@pytest.fixture
def db(tmp_path: Path) -> Database:
    path = tmp_path / "selko.db"
    migrate(path)
    database = Database(path)
    yield database
    database.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# --- schema -----------------------------------------------------------------


# Validates: SEL-624
def test_initial_schema_creates_every_table(tmp_path):
    path = tmp_path / "selko.db"
    applied = migrate(path)
    assert applied[0] == "0001_initial.sql" and applied == [m.name for m in available()]
    conn = sqlite3.connect(path)
    tables = _tables(conn)
    assert POSTGRES_TABLES <= tables, POSTGRES_TABLES - tables
    assert {"accounts", "auth_sessions", "auth_refresh_tokens", "schema_migrations"} <= tables
    assert current_version(conn) == len(applied)


# Validates: SEL-694
def test_action_history_is_dropped(tmp_path):
    """No code reads or writes it; undo covers review decisions only (ADR 0018)."""
    path = tmp_path / "selko.db"
    migrate(path)
    assert "action_history" not in _tables(sqlite3.connect(path))


def _migrated_to(path: Path, tmp_path: Path, version: int) -> None:
    """Apply the shipped migrations up to ``version`` only."""
    partial = tmp_path / f"migrations-to-{version}"
    partial.mkdir()
    for m in available()[:version]:
        (partial / m.name).write_text(m.sql, encoding="utf-8")
    migrate(path, partial)


# Validates: SEL-694
def test_dropping_action_history_refuses_to_destroy_rows(tmp_path):
    """A row nobody expected stops the migration, rolled back, and keeps the row."""
    path = tmp_path / "selko.db"
    _migrated_to(path, tmp_path, 2)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO users (id, email) VALUES ('u1', 'u1@example.test')")
        conn.execute(
            "INSERT INTO action_history (id, user_id, action_type, entity_type, entity_id, created_at) "
            "VALUES ('a1', 'u1', 'update', 'event', 'e1', '2026-01-01T00:00:00.000000Z')"
        )

    with pytest.raises(MigrationError, match="0003_drop_action_history.sql failed"):
        migrate(path)

    conn = sqlite3.connect(path)
    assert conn.execute("SELECT count(*) FROM action_history").fetchone()[0] == 1
    assert current_version(conn) == 2


WITHDRAWN_0004 = Path(__file__).parent / "fixtures" / "withdrawn_migrations" / "0004_drop_event_repair_audit.sql"
AUDIT_ROW = ("r1", "u1", "e1", "resolve_proposal", "duplicate repair", "operator",
             '[{"hash": "abc", "count": 2}]', "2026-08-20T10:00:00.000000Z")


def _schema_3_with_audit_rows(path: Path, tmp_path: Path, rows: int) -> None:
    _migrated_to(path, tmp_path, 3)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO accounts (id, email, password_hash, created_at, updated_at) VALUES ('u1', 'u1@example.test', 'x', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')")
        conn.execute("INSERT INTO users (id, email) VALUES ('u1', 'u1@example.test')")
        for i in range(rows):
            conn.execute("INSERT INTO event_repair_audit (id, user_id, event_id, action, reason, actor, pre_change, created_at)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (f"r{i + 1}", *AUDIT_ROW[1:]))


def _withdrawn_chain(tmp_path: Path) -> Path:
    """0001-0003 as shipped plus the withdrawn 0004, as release 769ac0cf carried them."""
    chain = tmp_path / "withdrawn-chain"
    chain.mkdir()
    for m in available()[:3]:
        (chain / m.name).write_text(m.sql, encoding="utf-8")
    (chain / WITHDRAWN_0004.name).write_text(WITHDRAWN_0004.read_text(encoding="utf-8"), encoding="utf-8")
    return chain


# Validates: SEL-696
def test_the_withdrawn_drop_fails_on_a_table_with_rows(tmp_path):
    """Why 0004 was replaced: production's table holds rows, and the old guard refused them."""
    path = tmp_path / "selko.db"
    _schema_3_with_audit_rows(path, tmp_path, 1)
    with pytest.raises(MigrationError, match="0004_drop_event_repair_audit.sql failed"):
        migrate(path, _withdrawn_chain(tmp_path))


# Validates: SEL-696
def test_retiring_event_repair_audit_keeps_its_rows(tmp_path):
    path = tmp_path / "selko.db"
    _schema_3_with_audit_rows(path, tmp_path, 1)

    assert migrate(path)[:1] == ["0004_retire_event_repair_audit.sql"]

    conn = sqlite3.connect(path)
    assert "event_repair_audit" not in _tables(conn)
    (source, user_id, row_json), = conn.execute("SELECT source_table, user_id, row_json FROM retired_rows").fetchall()
    assert (source, user_id) == ("event_repair_audit", "u1")
    assert json.loads(row_json) == {
        "id": "r1", "user_id": "u1", "event_id": "e1", "action": "resolve_proposal",
        "reason": "duplicate repair", "actor": "operator",
        "pre_change": [{"hash": "abc", "count": 2}], "created_at": "2026-08-20T10:00:00.000000Z",
    }
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# Validates: SEL-696
def test_retiring_an_empty_event_repair_audit(tmp_path):
    path = tmp_path / "selko.db"
    _schema_3_with_audit_rows(path, tmp_path, 0)

    migrate(path)

    conn = sqlite3.connect(path)
    assert "event_repair_audit" not in _tables(conn)
    assert conn.execute("SELECT count(*) FROM retired_rows").fetchone()[0] == 0


# Validates: SEL-696
def test_a_database_that_applied_the_withdrawn_drop_migrates_to_the_replacement(tmp_path):
    """A development database that ran release 769ac0cf on an empty table."""
    from selko.db.migrate import WITHDRAWN
    import hashlib

    assert hashlib.sha256(WITHDRAWN_0004.read_bytes()).hexdigest() == WITHDRAWN[0].sha256
    path = tmp_path / "selko.db"
    _schema_3_with_audit_rows(path, tmp_path, 0)
    migrate(path, _withdrawn_chain(tmp_path))
    assert "event_repair_audit" not in _tables(sqlite3.connect(path))

    assert migrate(path)[:1] == ["0004_retire_event_repair_audit.sql"]

    conn = sqlite3.connect(path)
    assert conn.execute("SELECT name FROM schema_migrations WHERE version = 4").fetchone()[0] == \
        "0004_retire_event_repair_audit.sql"
    assert {"retired_rows"} <= _tables(conn) and "event_repair_audit" not in _tables(conn)
    assert migrate(path) == []


# Validates: SEL-697
def test_deleting_an_account_deletes_its_retired_rows(tmp_path):
    from selko.db import accounts as account_rows

    path = tmp_path / "selko.db"
    _schema_3_with_audit_rows(path, tmp_path, 2)
    migrate(path)
    database = Database(path)
    try:
        assert account_rows.delete_account(database, "u1")
        assert database.query("SELECT count(*) AS n FROM retired_rows")[0]["n"] == 0
    finally:
        database.close()


# Validates: SEL-619
def test_every_table_is_strict(tmp_path):
    path = tmp_path / "selko.db"
    migrate(path)
    conn = sqlite3.connect(path)
    for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"):
        assert sql.rstrip().endswith("STRICT"), name


# Validates: SEL-621
def test_check_domains_hold(db):
    """The Postgres CHECK domains survive: an unknown processing_status is refused."""
    with pytest.raises(CheckViolation, match="emails_processing_status_check"):
        with db.transaction() as tx:
            tx.execute(
                "INSERT INTO accounts (id, email, password_hash, created_at, updated_at) "
                "VALUES ('00000000-0000-0000-0000-000000000001', 'a@b.c', 'x', '2026', '2026')"
            )
            tx.execute(
                "INSERT INTO users (id, email) VALUES ('00000000-0000-0000-0000-000000000001', 'a@b.c')"
            )
            tx.execute(
                "INSERT INTO emails (id, user_id, provider_message_id, processing_status) "
                "VALUES ('00000000-0000-0000-0000-0000000000e1', '00000000-0000-0000-0000-000000000001', 'm1', 'bogus')"
            )


# Validates: SEL-621
def test_foreign_keys_are_enforced(db):
    with pytest.raises(ForeignKeyViolation):
        with db.transaction() as tx:
            tx.execute(
                "INSERT INTO emails (id, user_id, provider_message_id) "
                "VALUES ('00000000-0000-0000-0000-0000000000e1', '00000000-0000-0000-0000-00000000dead', 'm1')"
            )


# --- migration runner -------------------------------------------------------


def _write(dir_: Path, name: str, sql: str) -> None:
    (dir_ / name).write_text(sql, encoding="utf-8")


# Validates: SEL-624
def test_migrate_is_idempotent(tmp_path):
    path = tmp_path / "selko.db"
    migrate(path)
    assert migrate(path) == []


# Validates: SEL-625
def test_pending_migration_is_applied_after_a_backup(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    path = tmp_path / "data" / "selko.db"
    path.parent.mkdir()
    migrate(path, mdir)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO t VALUES (7)")
    conn.commit()
    conn.close()
    _write(mdir, "0002_b.sql", "ALTER TABLE t ADD COLUMN y INTEGER;")
    assert migrate(path, mdir) == ["0002_b.sql"]
    backup = path.parent / "backups" / "pre-0002.db"
    assert backup.exists()
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT x FROM t").fetchall() == [(7,)]
    assert [r[1] for r in copy.execute("PRAGMA table_info(t)")] == ["x"]


# Validates: SEL-625
def test_the_backup_is_a_paced_sequential_copy_that_includes_the_wal(tmp_path):
    """The copy before a migration reads the file in large chunks under a rate cap.

    VACUUM INTO, and the backup API after it, read 4 KiB pages one by one: 124 s
    for 317 MB on a disk serving 20 random reads a second, where 8 MiB reads
    took 6 s. A release that migrated did not answer /health inside the
    server's 180 s (2026-11-29). The copy sleeps between chunks to stay under
    its cap, and a checkpoint first folds the WAL into the file it copies.
    """
    from selko.db.migrate import backup_copy

    path = tmp_path / "selko.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("BEGIN")
    for _ in range(600):
        conn.execute("INSERT INTO t VALUES (?)", ("x" * 4000,))
    conn.execute("COMMIT")  # left in the WAL: the copy must include it
    assert (tmp_path / "selko.db-wal").stat().st_size > 0

    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    target = tmp_path / "backups" / "pre-0002.db"
    target.parent.mkdir()
    chunk = 256 * 1024
    result = backup_copy(conn, path, target, max_mib_per_second=1.0, chunk_bytes=chunk,
                         sleep=sleep, clock=lambda: now[0])
    conn.close()

    size_mib = path.stat().st_size / 2**20
    assert len(slept) >= path.stat().st_size // chunk - 1, "one pause per chunk, not one burst"
    assert now[0] == pytest.approx(size_mib, rel=0.05), "1 MiB/s: the copy took its size in seconds"
    assert result["mib"] == pytest.approx(size_mib)
    copy = sqlite3.connect(target)
    assert copy.execute("SELECT count(*) FROM t").fetchone()[0] == 600
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    copy.close()
    assert (target.stat().st_mode & 0o777) == 0o600, "the copy holds mail: owner-only"
    assert not target.with_name(target.name + ".partial").exists()


# Validates: SEL-625
def test_no_copy_is_taken_while_another_connection_holds_the_wal(tmp_path):
    """A copy of the file alone would miss what a reader keeps in the WAL: refuse instead."""
    from selko.db.migrate import backup_copy

    path = tmp_path / "selko.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (x INTEGER)")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM t").fetchone()  # pins the WAL
    conn.execute("INSERT INTO t VALUES (1)")
    target = tmp_path / "pre-0002.db"
    with pytest.raises(MigrationError, match="no consistent copy"):
        backup_copy(conn, path, target, max_mib_per_second=0)
    assert not target.exists() and not target.with_name(target.name + ".partial").exists()
    reader.execute("COMMIT")
    backup_copy(conn, path, target, max_mib_per_second=0)
    assert sqlite3.connect(target).execute("SELECT x FROM t").fetchall() == [(1,)]


# Validates: SEL-625
def test_migrate_takes_its_copy_with_backup_copy(tmp_path, monkeypatch):
    import sys

    migrate_module = sys.modules["selko.db.migrate"]  # selko.db.migrate the name is the function

    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    path = tmp_path / "data" / "selko.db"
    path.parent.mkdir()
    migrate(path, mdir)
    copies = []
    real = migrate_module.backup_copy
    monkeypatch.setattr(migrate_module, "backup_copy",
                        lambda conn, db_path, target, **kw: copies.append(target) or real(conn, db_path, target, **kw))
    _write(mdir, "0002_b.sql", "ALTER TABLE t ADD COLUMN y INTEGER;")
    migrate(path, mdir)
    assert copies == [path.parent / "backups" / "pre-0002.db"]


# Validates: SEL-625
def test_only_the_newest_backups_are_kept(tmp_path):
    """Each migration copies the whole database (~300 MB in production); old copies go."""
    from selko.db.migrate import BACKUPS_KEPT

    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    path = tmp_path / "data" / "selko.db"
    path.parent.mkdir()
    migrate(path, mdir)
    backups = path.parent / "backups"
    for n in range(2, 6):
        _write(mdir, f"{n:04d}_m{n}.sql", f"ALTER TABLE t ADD COLUMN c{n} INTEGER;")
        migrate(path, mdir)
    (backups / "keep-me.db").write_text("not a migration backup")
    _write(mdir, "0006_m6.sql", "ALTER TABLE t ADD COLUMN c6 INTEGER;")
    assert migrate(path, mdir) == ["0006_m6.sql"]
    names = sorted(p.name for p in backups.iterdir())
    assert BACKUPS_KEPT == 2
    assert names == ["keep-me.db", "pre-0005.db", "pre-0006.db"]
    # The newest copy is the database as it stood before 0006.
    copy = sqlite3.connect(backups / "pre-0006.db")
    assert "c6" not in [r[1] for r in copy.execute("PRAGMA table_info(t)")]


# Validates: SEL-626
def test_a_failed_migration_removes_no_backup(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    path = tmp_path / "data" / "selko.db"
    path.parent.mkdir()
    migrate(path, mdir)
    for n in (2, 3):
        _write(mdir, f"{n:04d}_m{n}.sql", f"ALTER TABLE t ADD COLUMN c{n} INTEGER;")
        migrate(path, mdir)
    _write(mdir, "0004_bad.sql", "ALTER TABLE nope ADD COLUMN z INTEGER;")
    with pytest.raises(MigrationError):
        migrate(path, mdir)
    assert sorted(p.name for p in (path.parent / "backups").iterdir()) == ["pre-0002.db", "pre-0003.db", "pre-0004.db"]


# Validates: SEL-626
def test_failing_migration_rolls_back_whole(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    path = tmp_path / "selko.db"
    migrate(path, mdir)
    _write(mdir, "0002_b.sql", "CREATE TABLE u (x INTEGER) STRICT;\nINSERT INTO nowhere VALUES (1);")
    with pytest.raises(MigrationError, match="rolled back"):
        migrate(path, mdir)
    conn = sqlite3.connect(path)
    assert "u" not in _tables(conn)
    assert current_version(conn) == 1


# Validates: SEL-626
def test_foreign_key_violation_is_never_committed(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE p (id INTEGER PRIMARY KEY) STRICT;")
    path = tmp_path / "selko.db"
    migrate(path, mdir)
    _write(
        mdir,
        "0002_b.sql",
        "CREATE TABLE c (p INTEGER REFERENCES p(id)) STRICT;\nPRAGMA foreign_keys=OFF;\nINSERT INTO c VALUES (99);",
    )
    with pytest.raises(MigrationError, match="(?i)foreign key"):
        migrate(path, mdir)
    assert "c" not in _tables(sqlite3.connect(path))


# Validates: SEL-626
def test_the_foreign_key_check_reads_only_what_the_migration_changed(tmp_path):
    """A full ``PRAGMA foreign_key_check`` reads every row of every table.

    On a 300 MB database at 20 random reads a second that is minutes, after
    every migration, before the process may answer /health. Inserts, updates
    and drops are checked as they run (foreign keys are on); what a statement
    cannot check is a table the migration created or rebuilt, and the tables
    that point at one. Those are checked, and nothing else: a violation that
    was there before, in a table the migration never touched, does not stop it.
    """
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE p (id INTEGER PRIMARY KEY) STRICT;\n"
                               "CREATE TABLE old (p INTEGER REFERENCES p(id)) STRICT;")
    path = tmp_path / "selko.db"
    migrate(path, mdir)
    raw = sqlite3.connect(path)
    raw.execute("INSERT INTO old VALUES (42)")  # foreign keys off here: a violation from before
    raw.commit()
    raw.close()
    _write(mdir, "0002_index.sql", "CREATE INDEX old_p ON old (p);")
    assert migrate(path, mdir) == ["0002_index.sql"]

    from selko.db.migrate import _foreign_key_scope, _table_definitions

    conn = sqlite3.connect(path)
    before = _table_definitions(conn)
    assert _foreign_key_scope(conn, before) == [], "an index-only migration checks no table"
    conn.execute("CREATE TABLE fresh (p INTEGER REFERENCES p(id)) STRICT")
    assert _foreign_key_scope(conn, before) == ["fresh"]
    changed = dict(before, p="CREATE TABLE p (id INTEGER PRIMARY KEY, x INTEGER) STRICT")
    assert _foreign_key_scope(conn, changed) == ["fresh", "old", "p"], "a rebuilt parent checks its children"


# Validates: SEL-627
def test_changed_applied_migration_is_refused(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    path = tmp_path / "selko.db"
    migrate(path, mdir)
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER, y INTEGER) STRICT;")
    with pytest.raises(MigrationError, match="changed"):
        migrate(path, mdir)


# Validates: SEL-627
def test_database_newer_than_the_build_is_refused(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    _write(mdir, "0002_b.sql", "CREATE TABLE u (x INTEGER) STRICT;")
    path = tmp_path / "selko.db"
    migrate(path, mdir)
    (mdir / "0002_b.sql").unlink()
    with pytest.raises(MigrationError, match="does not know"):
        migrate(path, mdir)


# Validates: SEL-628
def test_shipped_migrations_are_numbered_without_gaps():
    assert [m.version for m in available(MIGRATIONS_DIR)] == list(range(1, len(available()) + 1))


# --- single writer ----------------------------------------------------------


# Validates: SEL-609
def test_writes_never_interleave(db):
    """Concurrent claimers each get a different row: what SKIP LOCKED gave Postgres."""
    with db.transaction() as tx:
        tx.execute("CREATE TABLE q (id INTEGER PRIMARY KEY, owner TEXT) STRICT")
        tx.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i < 200) "
                   "INSERT INTO q (id) SELECT i FROM n")

    claimed: list[int] = []
    lock = threading.Lock()

    def claim(worker: str) -> None:
        while True:
            with db.transaction() as tx:
                row = tx.execute(
                    "UPDATE q SET owner = ? WHERE id = (SELECT id FROM q WHERE owner IS NULL LIMIT 1) RETURNING id",
                    (worker,),
                ).fetchone()
            if row is None:
                return
            with lock:
                claimed.append(row[0])

    threads = [threading.Thread(target=claim, args=(f"w{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == list(range(1, 201))


# Validates: SEL-610
def test_after_commit_runs_only_on_commit(db):
    fired: list[str] = []
    with db.transaction() as tx:
        tx.after_commit(lambda: fired.append("committed"))
    with pytest.raises(RuntimeError):
        with db.transaction() as tx:
            tx.after_commit(lambda: fired.append("rolled back"))
            raise RuntimeError("boom")
    assert fired == ["committed"]


# Validates: SEL-610
def test_rollback_discards_writes(db):
    with pytest.raises(RuntimeError):
        with db.transaction() as tx:
            tx.execute(
                "INSERT INTO accounts (id, email, password_hash, created_at, updated_at) "
                "VALUES ('00000000-0000-0000-0000-000000000001', 'a@b.c', 'x', '2026', '2026')"
            )
            raise RuntimeError("boom")
    assert db.query_one("SELECT count(*) FROM accounts")[0] == 0


# Validates: SEL-615
def test_readers_cannot_write(db):
    with pytest.raises(sqlite3.OperationalError):
        with db.reading() as conn:
            conn.execute("DELETE FROM accounts")


# Validates: SEL-616
def test_run_moves_work_off_the_event_loop(db):
    async def go():
        return await db.run(lambda: threading.current_thread() is threading.main_thread())

    assert asyncio.run(go()) is False


# --- codec ------------------------------------------------------------------


# Validates: SEL-617
def test_timestamp_text_orders_like_time():
    base = datetime(2026, 11, 25, 7, 0, tzinfo=timezone.utc)
    moments = [base + timedelta(microseconds=n) for n in (0, 1, 999_999)] + [
        base.astimezone(timezone(timedelta(hours=-8))) + timedelta(hours=1)
    ]
    texts = [codec.to_timestamp(m) for m in moments]
    assert sorted(texts) == [codec.to_timestamp(m) for m in sorted(moments)]
    assert all(len(t) == 27 and t.endswith("Z") for t in texts)


# Validates: SEL-617
def test_timestamp_round_trips_and_refuses_naive():
    moment = datetime(2026, 3, 8, 10, 30, 1, 123456, tzinfo=timezone(timedelta(hours=-7)))
    assert codec.parse_timestamp(codec.to_timestamp(moment)) == moment
    with pytest.raises(ValueError):
        codec.to_timestamp(datetime(2026, 1, 1))


# Validates: SEL-618
def test_json_is_canonical():
    assert codec.to_json({"b": 1, "a": [1, "ä"]}) == codec.to_json({"a": [1, "ä"], "b": 1}) == '{"a":[1,"ä"],"b":1}'


# Validates: SEL-618
def test_schema_decodes_booleans_and_json(db):
    assert "is_spam" in db.schema.bool_columns["emails"]
    assert "processing_result" in db.schema.json_columns["emails"]
    row = {"is_spam": 1, "processing_result": '{"a":1}', "subject": "x"}
    assert db.schema.decode("emails", row) == {"is_spam": True, "processing_result": {"a": 1}, "subject": "x"}
    assert db.schema.encode("emails", {"is_spam": False, "processing_result": {"a": 1}}) == {
        "is_spam": 0,
        "processing_result": '{"a":1}',
    }


# --- event bus --------------------------------------------------------------


# Validates: SEL-635
def test_bus_delivers_after_commit_from_a_worker_thread(db):
    from selko.db.bus import Bus

    bus = Bus()

    async def go():
        sub = bus.subscribe("user:u1")

        def write():
            with db.transaction() as tx:
                tx.after_commit(lambda: bus.publish("user:u1", {"resource": "events"}))

        await db.run(write)
        return await sub.get(timeout=2)

    assert asyncio.run(go()) == {"resource": "events"}


# Validates: SEL-636
def test_bus_drops_oldest_for_a_slow_subscriber_and_marks_it_lagged():
    from selko.db.bus import Bus

    bus = Bus(queue_size=2)

    async def go():
        sub = bus.subscribe("t")
        for n in range(5):
            bus.publish("t", n)
        await asyncio.sleep(0)
        return [sub.queue.get_nowait() for _ in range(sub.queue.qsize())], sub.lagged

    assert asyncio.run(go()) == ([3, 4], True)


# Validates: SEL-636
def test_bus_unsubscribe_stops_delivery():
    from selko.db.bus import Bus

    bus = Bus()

    async def go():
        sub = bus.subscribe("t")
        bus.unsubscribe(sub)
        return bus.publish("t", 1), bus.subscriber_count("t")

    assert asyncio.run(go()) == (0, 0)


# --- the transaction and the triggers ---------------------------------------

USER = "00000000-0000-0000-0000-0000000000a1"
OTHER = "00000000-0000-0000-0000-0000000000b2"


def _user(tx, user_id=USER):
    tx.execute(
        "INSERT INTO accounts (id, email, password_hash, created_at, updated_at) VALUES (?, ?, 'x', ?, ?)",
        (user_id, f"{user_id[-4:]}@example.test", tx.now_text, tx.now_text),
    )
    tx.execute("INSERT INTO users (id, email) VALUES (?, ?)", (user_id, f"{user_id[-4:]}@example.test"))


def _event(tx, event_id, user_id=USER, review_status="active"):
    tx.execute(
        "INSERT INTO events (id, user_id, title, start_datetime, review_status) VALUES (?, ?, 'T', ?, ?)",
        (event_id, user_id, tx.now_text, review_status),
    )


def _columns(db, table):
    return {r[1]: r for r in db.query(f"PRAGMA table_info({table})")}


# Validates: SEL-612
def test_now_is_strictly_increasing(db):
    stamps = []
    for _ in range(50):
        with db.write() as tx:
            stamps.append(tx.now)
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)


# Validates: SEL-611
def test_trigger_functions_exist_only_inside_a_write(db, tmp_path):
    """A connection without the data layer's functions cannot write a triggered table."""
    with db.write() as tx:
        _user(tx)
    other = sqlite3.connect(db.path)
    with pytest.raises(sqlite3.OperationalError, match="no such function"):
        other.execute("UPDATE users SET email = 'x@example.test' WHERE id = ?", (USER,))


# Validates: SEL-612
def test_updated_at_is_the_transaction_time(db):
    with db.write() as tx:
        _user(tx)
    with db.write() as tx:
        tx.execute("UPDATE users SET display_name = 'Sam' WHERE id = ?", (USER,))
        expected = tx.now_text
    assert db.query_one("SELECT updated_at FROM users WHERE id = ?", (USER,))[0] == expected


# Validates: SEL-635
def test_live_hints_are_deduplicated_and_sent_after_commit(db):
    from selko.db.bus import Bus

    bus = Bus()
    db.bus = bus

    async def go():
        sub = bus.subscribe(f"user:{USER}")

        def write():
            with db.write() as tx:
                _user(tx)
                for n in range(3):
                    _event(tx, f"00000000-0000-0000-0000-00000000e00{n}")

        await db.run(write)
        await asyncio.sleep(0.05)
        return [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]

    messages = asyncio.run(go())
    assert [(m["resource"], m["operation"]) for m in messages] == [("events", "INSERT")]


# Validates: SEL-632
def test_rolled_back_write_sends_nothing(db):
    from selko.db.bus import WorkSignals

    signals = WorkSignals()
    db.signals = signals

    async def go():
        await signals.start()

        def write():
            with db.write() as tx:
                _user(tx)
                tx.execute(
                    "INSERT INTO emails (id, user_id, provider_message_id) VALUES (?, ?, 'm1')",
                    ("00000000-0000-0000-0000-0000000000e1", USER),
                )
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await db.run(write)
        await asyncio.sleep(0.05)
        return signals.event_for("email_pending").is_set()

    assert asyncio.run(go()) is False


# Validates: SEL-632
def test_pending_email_wakes_the_email_worker(db):
    from selko.db.bus import WorkSignals

    signals = WorkSignals()
    db.signals = signals

    async def go():
        await signals.start()

        def write():
            with db.write() as tx:
                _user(tx)
                tx.execute(
                    "INSERT INTO emails (id, user_id, provider_message_id) VALUES (?, ?, 'm1')",
                    ("00000000-0000-0000-0000-0000000000e1", USER),
                )

        await db.run(write)
        await asyncio.wait_for(signals.event_for("email_pending").wait(), 2)
        return signals.status()["signals_sent"]

    assert asyncio.run(go()) == 1


def test_gmail_labels_set_the_flags(db):
    with db.write() as tx:
        _user(tx)
        tx.execute(
            "INSERT INTO emails (id, user_id, provider_message_id, provider_labels) VALUES (?, ?, 'm1', ?)",
            ("00000000-0000-0000-0000-0000000000e1", USER, '["SPAM","UNREAD"]'),
        )
    row = db.query_one("SELECT is_spam, is_unread, is_starred FROM emails")
    assert tuple(row) == (1, 1, 0)
    with db.write() as tx:
        tx.execute("UPDATE emails SET provider_labels = '[\"STARRED\"]'")
    row = db.query_one("SELECT is_spam, is_unread, is_starred FROM emails")
    assert tuple(row) == (0, 0, 1)


# Validates: SEL-622
def test_calendar_work_item_must_belong_to_the_event_owner(db):
    with db.write() as tx:
        _user(tx)
        _user(tx, OTHER)
        _event(tx, "00000000-0000-0000-0000-00000000e001")
    with pytest.raises(InvariantViolation, match="owner does not match"):
        with db.write() as tx:
            tx.execute(
                "INSERT INTO calendar_work_items (id, user_id, event_id, action) VALUES (?, ?, ?, 'upsert')",
                ("00000000-0000-0000-0000-0000000000c1", OTHER, "00000000-0000-0000-0000-00000000e001"),
            )


def test_active_integration_gets_a_sync_state(db):
    with db.write() as tx:
        _user(tx)
        tx.execute(
            "INSERT INTO integrations (id, user_id, provider, status, access_token) VALUES (?, ?, 'gmail', 'active', 't')",
            ("00000000-0000-0000-0000-0000000000f1", USER),
        )
        now = tx.now_text
    row = db.query_one("SELECT next_poll_at, initial_watermark_at FROM email_sync_state")
    assert row[0] == now and row[1] < now


# Validates: SEL-622
def test_pending_proposal_requires_an_active_event(db):
    """The deferred invariant: checked at commit, so the order of writes inside does not matter."""
    event = "00000000-0000-0000-0000-00000000e001"
    with db.write() as tx:
        _user(tx)
        _event(tx, event, review_status="pending_review")
        tx.execute(
            "INSERT INTO event_sources (id, event_id, source_origin, google_calendar_source_event_id, extracted_data) "
            "VALUES (?, ?, 'google_calendar', 'g1', '{}')",
            ("00000000-0000-0000-0000-0000000000s1", event),
        )
    proposal = (
        "INSERT INTO event_change_proposals (id, user_id, event_id, source_id, kind, status, change_set, event_snapshot_before) "
        "VALUES ('00000000-0000-0000-0000-0000000000p1', ?, ?, '00000000-0000-0000-0000-0000000000s1', 'material_update', 'pending', '{\"title\":\"X\"}', '{\"title\":\"T\"}')"
    )
    with pytest.raises(InvariantViolation, match="must have active review status"):
        with db.write() as tx:
            tx.execute(proposal, (USER, event))
    # Pending before active in the same transaction is fine, as Postgres deferral allowed.
    with db.write() as tx:
        tx.execute(proposal, (USER, event))
        tx.execute("UPDATE events SET review_status = 'active' WHERE id = ?", (event,))


# Validates: SEL-617
def test_every_timestamp_default_writes_the_codec_format(db):
    """Text-compared leases misorder silently if any writer uses another format (risk E-2)."""
    import re

    pattern = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z")
    checked = 0
    for (table,) in db.query("SELECT name FROM sqlite_master WHERE type='table'"):
        for _cid, name, _type, _notnull, default, _pk in db.query(f"PRAGMA table_info({table})"):
            if default and "strftime" in default:
                value = db.query_one(f"SELECT {default}")[0]
                assert pattern.fullmatch(value), (table, name, value)
                checked += 1
    assert checked >= 40


# Validates: SEL-613
def test_readers_are_pooled_with_a_small_cache_whatever_the_thread_count(db):
    """One reader per thread with a 32 MB cache each grew a 400 MB database's
    process from 93 to 301 MiB under load; the pool bounds it."""
    import threading

    from selko.db import connection

    barrier = threading.Barrier(12)

    def read():
        barrier.wait()
        for _ in range(50):
            db.query("SELECT count(*) FROM accounts")

    threads = [threading.Thread(target=read) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert 1 <= db.reader_count() <= connection.READER_POOL_SIZE
    with db.reading() as conn:
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -connection.READER_CACHE_KIB
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1


# Validates: SEL-614
def test_a_reader_waits_for_a_free_connection_rather_than_opening_another(db):
    import threading

    from selko.db import connection

    held = [db.reading() for _ in range(connection.READER_POOL_SIZE)]
    conns = [h.__enter__() for h in held]
    assert len({id(c) for c in conns}) == connection.READER_POOL_SIZE
    got = []
    waiter = threading.Thread(target=lambda: got.append(db.query_one("SELECT 1")[0]))
    waiter.start()
    waiter.join(0.3)
    assert waiter.is_alive() and not got  # waiting: every connection is in use
    held[0].__exit__(None, None, None)
    waiter.join(5)
    assert got == [1]
    for h in held[1:]:
        h.__exit__(None, None, None)
    assert db.reader_count() == connection.READER_POOL_SIZE


# Validates: SEL-808
def test_a_build_starts_on_a_database_that_only_gained_indexes_it_does_not_know(tmp_path):
    """A rollback over an index-only migration must not be an outage.

    The release of 0005 (2026-11-29) migrated past the server's 180 s window; a
    previous image refuses any database with a migration it does not know, so a
    rollback after a migration that finished late left nothing that could
    start. An index changes no query's meaning, so an older build runs on it.
    """
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    newer = tmp_path / "newer"
    newer.mkdir()
    _write(newer, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    _write(newer, "0002_index.sql", "-- a comment\nCREATE INDEX t_x ON t (x) WHERE x > 0;\n")
    path = tmp_path / "selko.db"
    assert migrate(path, newer) == ["0001_a.sql", "0002_index.sql"]
    assert migrate(path, mdir) == [], "the older build starts and applies nothing"
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT version, additive FROM schema_migrations ORDER BY version").fetchall() == [(1, 0), (2, 1)]


# Validates: SEL-627, SEL-808
@pytest.mark.parametrize("sql", [
    "ALTER TABLE t ADD COLUMN y INTEGER;",
    "CREATE UNIQUE INDEX t_x ON t (x);",  # changes which writes succeed
    "CREATE INDEX t_x ON t (x);\nINSERT INTO t VALUES (1);",
])
def test_an_unknown_migration_that_does_more_than_add_an_index_is_still_refused(tmp_path, sql):
    mdir = tmp_path / "m"
    mdir.mkdir()
    _write(mdir, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    newer = tmp_path / "newer"
    newer.mkdir()
    _write(newer, "0001_a.sql", "CREATE TABLE t (x INTEGER) STRICT;")
    _write(newer, "0002_b.sql", sql)
    path = tmp_path / "selko.db"
    migrate(path, newer)
    with pytest.raises(MigrationError, match="does not know"):
        migrate(path, mdir)


# Validates: SEL-808
def test_a_ledger_from_before_the_column_learns_which_known_migrations_were_additive(tmp_path):
    from selko.db.migrate import MIGRATIONS_DIR, available, is_additive

    path = tmp_path / "selko.db"
    migrate(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE schema_migrations DROP COLUMN additive")  # the ledger as 0005 shipped it
    conn.commit()
    conn.close()
    assert migrate(path) == []
    conn = sqlite3.connect(path)
    recorded = dict(conn.execute("SELECT name, additive FROM schema_migrations"))
    assert recorded == {m.name: int(is_additive(m.sql)) for m in available(MIGRATIONS_DIR)}
    assert recorded["0005_dead_letter_indexes.sql"] == 1
    assert recorded["0004_retire_event_repair_audit.sql"] == 0
