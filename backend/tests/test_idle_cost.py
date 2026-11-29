"""What an idle Selko costs, and the instrumentation that shows it in the logs.

Production (2026-11-29): a 300 MB database on a disk serving ~20 random reads a
second, with ~50 MB of file cache. The idle process read ~250 KB/s, rebuilt its
settings on every /health, and its health check started a Python interpreter
that took 10-25 s on the busy disk. These tests hold each fix.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from selko.api.app import create_app  # noqa: F401  (configures logging before caplog attaches)
from selko.db import stats

REPO = Path(__file__).resolve().parents[2]


# Validates: SEL-802
def test_settings_are_built_once_per_process(monkeypatch):
    """Two /health requests and a credential lookup build the settings once."""
    from selko import config as config_module
    from selko.api.app import create_app

    real = config_module.load_config
    calls = []

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(config_module, "load_config", counting)
    client = TestClient(create_app())
    client.get("/health")
    client.get("/health")
    assert config_module.get_config() is config_module.get_config()
    assert len(calls) == 1, f"settings built {len(calls)} times"


# Validates: SEL-802
def test_the_credential_path_reads_the_process_settings():
    """A Gmail sync looks up credentials through get_config, not a fresh load."""
    source = (REPO / "backend/selko/services/integrations.py").read_text()
    assert "load_config()" not in source
    for path in (REPO / "backend/selko").rglob("*.py"):
        if path.name == "config.py":
            continue
        assert "load_config()" not in path.read_text(), f"{path} rebuilds the settings"


# Validates: SEL-803
def test_liveness_answers_without_touching_the_database(monkeypatch):
    """/health/live reads no page: it answers even when every statement would fail."""
    from selko.api.app import create_app

    def refuse(self, sql, parameters=()):
        raise AssertionError(f"/health/live ran {sql!r}")

    monkeypatch.setattr(stats.Connection, "execute", refuse)
    monkeypatch.setenv("GIT_COMMIT_SHA", "a" * 40)
    response = TestClient(create_app()).get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "build_sha": "a" * 40}


# Validates: SEL-803
def test_the_image_health_check_starts_no_python_and_calls_liveness():
    dockerfile = (REPO / "Dockerfile").read_text()
    match = re.search(r"^HEALTHCHECK (.*?)\n(?:\S|$)", dockerfile, re.S | re.M)
    assert match, "the image declares a HEALTHCHECK"
    check = match.group(1)
    assert "python" not in check, "a Python start reads dozens of files from a busy disk"
    assert "/health/live" in check
    timeout = int(re.search(r"--timeout=(\d+)s", check).group(1))
    start = int(re.search(r"--start-period=(\d+)s", check).group(1))
    assert timeout >= 10 and start >= 180, "a slow moment or a migrating start is not an outage"


def _thread_counter(label: str):
    with stats.measure(label) as counters:
        conn = sqlite3.connect(":memory:", factory=stats.Connection)
        with conn.block():
            conn.execute(
                "WITH RECURSIVE r(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM r WHERE i < 20000)"
                " SELECT i FROM r"
            ).fetchall()
        conn.close()
    return counters


# Validates: SEL-804
def test_a_block_counts_its_statements_rows_and_steps():
    counters = _thread_counter("unit")
    assert (counters.blocks, counters.statements, counters.rows) == (1, 1, 20000)
    assert counters.vm_kops > 0 and counters.wall_ms > 0 and counters.cpu_ms > 0


# Validates: SEL-804
def test_blocks_run_in_a_worker_thread_count_for_the_run_that_started_them():
    async def run():
        with stats.measure("threaded") as counters:
            await asyncio.to_thread(lambda: _block_in_thread())
        return counters

    def _block_in_thread():
        conn = sqlite3.connect(":memory:", factory=stats.Connection)
        with conn.block():
            conn.execute("SELECT 1").fetchone()
        conn.close()

    stats.take_minute()
    counters = asyncio.run(run())
    assert (counters.blocks, counters.rows) == (1, 1)
    minute = stats.take_minute()
    assert minute["threaded"].blocks == 1
    assert "threaded:blocks=1" in stats.format_minute(minute)


# Validates: SEL-804
def test_a_real_file_read_is_counted_from_the_thread_io(tmp_path):
    """file_kib comes from /proc/thread-self/io: the bytes SQLite asked the OS for."""
    path = tmp_path / "big.db"
    setup = sqlite3.connect(path)
    setup.execute("CREATE TABLE t (x TEXT)")
    setup.executemany("INSERT INTO t VALUES (?)", [("x" * 1000,)] * 2000)
    setup.commit()
    setup.close()
    with stats.measure("file") as counters:
        conn = sqlite3.connect(path, factory=stats.Connection)
        with conn.block():
            conn.execute("SELECT count(*) FROM t WHERE x = 'y'").fetchone()
        conn.close()
    if not Path("/proc/thread-self/io").exists():
        pytest.skip("no /proc/thread-self/io on this platform")
    assert counters.file_kib >= 1500, counters


# Validates: SEL-805
def test_a_slow_statement_is_logged_with_its_plan_once(monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(stats, "SLOW_STATEMENT_MS", 0.001)
    monkeypatch.setattr(stats, "slow_log", stats._SlowLog())
    conn = sqlite3.connect(tmp_path / "s.db", factory=stats.Connection)
    conn.execute("CREATE TABLE t (x INTEGER)")
    caplog.set_level(logging.WARNING, logger="selko.db.stats")
    for _ in range(3):
        with conn.block():
            conn.execute("SELECT count(*) FROM t WHERE x = ?", (7,)).fetchone()
    lines = [r.getMessage() for r in caplog.records if "slow_statement" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "plan='SCAN t'" in lines[0]
    assert "x = ?" in lines[0] and "7" not in lines[0].split("sql=")[1], "parameters are never logged"
    assert stats.slow_log.take_suppressed() == 2


# Validates: SEL-805
def test_slow_statements_are_capped_per_minute(monkeypatch):
    limiter = stats._SlowLog()
    allowed = [limiter.allow(f"SELECT {n}", 100.0) for n in range(stats.SLOW_PER_MINUTE + 3)]
    assert allowed.count(True) == stats.SLOW_PER_MINUTE
    assert limiter.allow("SELECT 99", 161.0), "a new minute allows again"


# Validates: SEL-662
def test_the_io_line_reports_totals_and_the_change_since_the_last(tmp_path):
    from selko.services.memory_monitor import format_io_stats, sample_io_stats

    io = tmp_path / "io"
    io.write_text("rchar: 5000\nwchar: 1\nsyscr: 10\nsyscw: 1\nread_bytes: 4096\nwrite_bytes: 8192\n")
    first = sample_io_stats(str(io))
    io.write_text("rchar: 15240\nwchar: 1\nsyscr: 30\nsyscw: 1\nread_bytes: 106496\nwrite_bytes: 8192\n")
    second = sample_io_stats(str(io))
    assert format_io_stats(first, None) == "io: read_bytes=4096 write_bytes=8192 rchar=5000"
    assert format_io_stats(second, first) == (
        "io: read_bytes=106496 write_bytes=8192 rchar=15240"
        " read_kib_delta=100 write_kib_delta=0 rchar_kib_delta=10 syscr_delta=20"
    )
    assert format_io_stats(sample_io_stats(str(tmp_path / "absent")), first) == "io: unavailable"


# Validates: SEL-662
def test_the_monitor_logs_io_and_database_lines_each_interval(caplog):
    from selko.services.memory_monitor import run_memory_monitor

    caplog.set_level(logging.INFO, logger="selko.services.memory_monitor")

    async def one_interval():
        task = asyncio.create_task(run_memory_monitor(3600))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(one_interval())
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("memory: rss_mb=") for m in messages)
    assert any(m.startswith("io: ") for m in messages)
    assert any(m.startswith("db_minute: db_blocks=") for m in messages)


# Validates: SEL-806
def test_startup_logs_each_phase_and_the_first_healthy_answer(tmp_path, caplog, monkeypatch):
    from selko.api.app import create_app
    from selko.services import startup_timing

    monkeypatch.setenv("SELKO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(startup_timing, "_first_health_logged", False)
    caplog.set_level(logging.INFO, logger="selko.services.startup_timing")
    with TestClient(create_app()) as client:
        client.get("/health")
        client.get("/health")
    messages = [r.getMessage() for r in caplog.records]
    ready = next(m for m in messages if m.startswith("startup_phases "))
    for phase in ("imports_s=", "settings_s=", "key_vault_s=", "migrations_s=", "database_s=", "ready_s="):
        assert phase in ready, ready
    assert sum(m.startswith("startup_first_health_ok_s=") for m in messages) == 1


# Validates: SEL-806
def test_process_age_is_read_from_proc():
    from selko.services import startup_timing

    if not Path("/proc/self/stat").exists():
        pytest.skip("no /proc on this platform")
    age = startup_timing._process_age_seconds()
    assert age is not None and 0 <= age < 24 * 3600
    with patch.object(startup_timing, "_AGE_AT_IMPORT", 5.0):
        assert startup_timing.since_process_start() >= 5.0


# Validates: SEL-803
@pytest.mark.parametrize("path", ["/health", "/health/ingestion"])
def test_health_reads_the_database_off_the_event_loop(monkeypatch, tmp_path, path):
    """A health read that waits on a busy disk must not stop every other request.

    On a starved disk (2026-11-29 reproduction) /health's reads ran on the
    event loop, so one slow page froze the whole process for minutes: the
    memory line came 3.5 minutes late and nothing was served meanwhile.
    """
    on_loop: list[str] = []
    original = stats.Connection.execute

    def watching(self, sql, parameters=()):
        try:
            asyncio.get_running_loop()
            on_loop.append(sql.split()[0])
        except RuntimeError:
            pass
        return original(self, sql, parameters)

    monkeypatch.setenv("SELKO_DATA_DIR", str(tmp_path))
    with TestClient(create_app()) as client:
        monkeypatch.setattr(stats.Connection, "execute", watching)
        assert client.get(path).status_code == 200
    assert on_loop == [], f"{path} ran {len(on_loop)} statements on the event loop"
