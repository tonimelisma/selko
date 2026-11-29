"""What an idle Selko reads: every statement on the idle paths uses an index.

An idle process runs the same few things forever: the health roll-up behind
``/health`` (every 30 s from the container and every minute from outside), the
incident evaluation after every mail sync, and the idle syncs themselves. On
production's 300 MB database a full scan of a table that grows with mail
(``emails``, ``email_ingestion_items``, ``attachments``, ...) read tens of MB per
call and pushed everything else out of a ~50 MB file cache on a disk that
serves about 20 random reads per second (2026-11-29). So each statement those
paths run is captured as it runs and its ``EXPLAIN QUERY PLAN`` must not scan
such a table: a new query that does fails here, whoever writes it.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from types import SimpleNamespace

import pytest

from selko.db import health, stats
from selko.db.codec import new_id, to_timestamp, utc_now
from selko.services.email_sync_health import EmailSyncHealthEvaluator

# Tables whose size grows with the mail Selko has read. Scanning one costs
# the whole table; the small ones (integrations, email_sync_state,
# email_folders, operational_incidents) hold a row per account or folder.
GROWING_TABLES = {
    "emails", "email_ingestion_items", "attachments", "email_sync_runs", "llm_call_log",
    "events", "event_sources", "event_change_proposals", "calendar_entries",
    "calendar_work_items", "calendar_sync_log", "email_calendar_components",
    "event_identity_hints", "graph_api_failures", "retired_rows",
}
# "SCAN t", "SCAN t USING INDEX i", "SCAN t USING COVERING INDEX i": all read every
# row of t or of one of its indexes, unless that index is partial (it holds
# only the rows its WHERE admits, such as the running sync runs).
_SCAN = re.compile(r"^SCAN (\w+)(?: USING (?:COVERING )?INDEX (\w+))?")


@pytest.fixture
def statements(monkeypatch):
    """Every (sql, params) a database connection executes while the test runs."""
    seen: list[tuple[str, object]] = []
    original = stats.Connection.execute

    def recording(self, sql, parameters=()):
        seen.append((sql, parameters))
        return original(self, sql, parameters)

    monkeypatch.setattr(stats.Connection, "execute", recording)
    return seen


def scans_of_growing_tables(db, statements) -> list[str]:
    """``table: sql`` for each captured statement whose plan scans a growing table."""
    from selko.db.migrate import _register_trigger_functions

    conn = sqlite3.connect(db.path)
    _register_trigger_functions(conn)  # plans of writes whose triggers call selko_*()
    partial = {
        name for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'")
        if sql and " WHERE " in sql.upper()
    }
    found = []
    try:
        for sql, params in statements:
            head = sql.lstrip().split(None, 1)[0].upper()
            if head not in {"SELECT", "UPDATE", "DELETE", "INSERT", "WITH"}:
                continue
            for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params):
                detail = row[3]
                match = _SCAN.match(detail)
                if match is None:
                    continue
                table, index = match.group(1), match.group(2)
                if index in partial:
                    continue
                # An alias names its table in the SQL: map ``SCAN i`` back.
                alias = re.search(rf"\b(\w+)\s+(?:AS\s+)?{table}\b", sql)
                if table not in GROWING_TABLES and alias and alias.group(1) in GROWING_TABLES:
                    table = alias.group(1)
                if table in GROWING_TABLES:
                    found.append(f"{table}: {' '.join(sql.split())[:200]}")
    finally:
        conn.close()
    return found


def _quiet_mailbox(db, factory):
    user = factory.user()
    integration = factory.integration(user, provider="gmail")
    with db.write() as tx:
        tx.execute(
            "UPDATE email_sync_state SET last_success_at = ?, next_poll_at = ? WHERE integration_id = ?",
            (tx.now_text, tx.ts(600), integration),
        )
    return user, integration


# Validates: SEL-800
def test_health_roll_up_reads_through_indexes(db, factory, statements):
    _quiet_mailbox(db, factory)
    statements.clear()
    health.health_work_state(db, 1800)
    health.pending_email_metrics(db)
    assert statements, "the roll-up ran no statement through selko.db.stats.Connection"
    assert scans_of_growing_tables(db, statements) == []


# Validates: SEL-800
def test_incident_evaluation_reads_through_indexes(db, factory, statements):
    _quiet_mailbox(db, factory)
    config = SimpleNamespace(email_health_warning_seconds=1800, email_health_critical_seconds=3600)
    statements.clear()
    asyncio.run(EmailSyncHealthEvaluator(db, config).evaluate_once())
    assert statements
    assert scans_of_growing_tables(db, statements) == []


# Validates: SEL-800
def test_the_guard_sees_a_scan(db, factory, statements):
    """The check above goes red on a statement that scans: it is not a signal that cannot fail."""
    statements.clear()
    db.query("SELECT count(*) FROM email_ingestion_items WHERE last_error_code = 'x'")
    assert scans_of_growing_tables(db, statements) == [
        "email_ingestion_items: SELECT count(*) FROM email_ingestion_items WHERE last_error_code = 'x'"
    ]


# Validates: SEL-800
def test_dead_letter_counts_are_still_counted(db, factory):
    """The indexes change how the dead letters are found, not what is counted."""
    user, integration = _quiet_mailbox(db, factory)
    now = to_timestamp(utc_now())
    email = factory.email(user, processing_status="processed")
    factory._insert("email_ingestion_items", {
        "id": new_id(), "integration_id": integration, "user_id": user, "provider": "gmail",
        "provider_message_id": "dead", "acquisition_status": "dead_letter", "created_at": now,
    })
    factory._insert("attachments", {
        "id": new_id(), "user_id": user, "email_id": email, "filename": "a.pdf",
        "ingestion_status": "dead_letter",
    })
    rolled = health.health_work_state(db, 1800)
    assert (rolled["items_dead_letter"], rolled["attachments_dead_letter"]) == (1, 1)
    from selko.db import email_sync

    with db.write() as tx:
        tx.execute("UPDATE emails SET integration_id = ? WHERE id = ?", (integration, email))
    assert email_sync.dead_letter_item_integration_ids(db) == {integration}
    assert email_sync.dead_letter_attachment_integration_ids(db) == {integration}


# Validates: SEL-800
def test_startup_lease_release_reads_through_indexes(db, factory, statements):
    """Every start releases leftover leases before serving: on a slow disk a scan here delays /health."""
    from selko.db.startup import reset_leases_at_startup

    _quiet_mailbox(db, factory)
    statements.clear()
    reset_leases_at_startup(db)
    assert statements
    assert scans_of_growing_tables(db, statements) == []


# Validates: SEL-807
def test_connections_use_the_measured_cache_sizes_and_no_mmap(db):
    """The page cache sizes are measured (selko.db.connection); mmap stays off on every connection."""
    from selko.db.connection import READER_CACHE_KIB, WRITER_CACHE_KIB

    with db.write() as tx:
        writer = (tx.execute("PRAGMA cache_size").fetchone()[0], tx.execute("PRAGMA mmap_size").fetchone()[0])
    with db.reading() as conn:
        reader = (conn.execute("PRAGMA cache_size").fetchone()[0], conn.execute("PRAGMA mmap_size").fetchone()[0])
    assert writer == (-WRITER_CACHE_KIB, 0)
    assert reader == (-READER_CACHE_KIB, 0)
    assert WRITER_CACHE_KIB + 4 * READER_CACHE_KIB <= 32_000, "page caches stay a small share of 400 MB"


# Validates: SEL-807
def test_nothing_runs_vacuum_analyze_or_integrity_checks_on_a_timer():
    """Each reads the whole database; none belongs on an idle server's schedule."""
    from pathlib import Path

    import re

    statement = re.compile(
        r"""["']\s*(VACUUM|ANALYZE|PRAGMA\s+(?:INTEGRITY_CHECK|QUICK_CHECK|OPTIMIZE))\b""", re.I
    )
    root = Path(__file__).resolve().parents[2] / "selko"
    offenders = [
        f"{path.name}: {match.group(1)}"
        for path in root.rglob("*.py")
        for match in statement.finditer(path.read_text())
    ]
    assert offenders == []
