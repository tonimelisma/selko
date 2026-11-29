"""What the database costs: per block, per labelled run, per minute, and slow statements.

Every ``Database.reading()`` and ``Database.write()`` block is measured where
it runs, on one thread, so the counters are that block's own:

- ``statements``, ``rows`` (rows fetched by the caller) and ``vm_kops``
  (thousands of SQLite virtual-machine steps, counted by a progress handler:
  it grows with the rows a statement *visits*, so a scan shows up even when it
  returns one count);
- ``file_kib``: bytes SQLite asked the OS for (``rchar`` of
  ``/proc/thread-self/io``), i.e. pages missing from SQLite's own cache, served
  by the kernel's file cache or the disk;
- ``disk_kib``: the part of that which came from the block device
  (``read_bytes``), the number that matters on a slow disk;
- ``wall_ms`` and ``cpu_ms`` (thread CPU time): wall far above CPU means the
  block waited, on the disk or on the write lock.

``measure(label)`` attributes the blocks inside it, including those that run
in ``asyncio.to_thread`` (the context variable travels with the call), to one
labelled run whose ``Counters`` the caller logs. Every block also adds to a
per-label table that ``take_minute()`` drains for the minute line next to the
memory line; blocks outside any ``measure`` are labelled ``other``.

A statement that runs longer than ``SLOW_STATEMENT_MS`` (from
``SELKO_SLOW_QUERY_MS``, default 200; 0 turns it off) is logged with its
``EXPLAIN QUERY PLAN`` once the block ends, at most once per statement text per
``SLOW_REPEAT_SECONDS`` and ``SLOW_PER_MINUTE`` times a minute. The SQL is the
code's own text with placeholders; parameters are never logged.

All of it costs two reads of ``/proc/thread-self/io`` per block and a Python
call per thousand VM steps, which is why it is on in production by default.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, fields
from typing import Any

logger = logging.getLogger(__name__)

PROGRESS_STEPS = 1000


def _slow_ms_setting() -> float:
    try:
        return max(float(os.environ.get("SELKO_SLOW_QUERY_MS", "200")), 0.0)
    except ValueError:
        return 200.0


SLOW_STATEMENT_MS = _slow_ms_setting()
SLOW_REPEAT_SECONDS = 600.0
SLOW_PER_MINUTE = 5
_THREAD_IO = "/proc/thread-self/io"


@dataclass
class Counters:
    blocks: int = 0
    statements: int = 0
    rows: int = 0
    vm_kops: int = 0
    file_kib: float = 0.0
    disk_kib: float = 0.0
    wall_ms: float = 0.0
    cpu_ms: float = 0.0

    def add(self, other: Counters) -> None:
        for f in fields(self):
            setattr(self, f.name, getattr(self, f.name) + getattr(other, f.name))

    def format(self) -> str:
        return (
            f"db_blocks={self.blocks} db_statements={self.statements} db_rows={self.rows}"
            f" db_vm_kops={self.vm_kops} db_file_kib={self.file_kib:.0f}"
            f" db_disk_kib={self.disk_kib:.0f} db_wall_ms={self.wall_ms:.0f}"
            f" db_cpu_ms={self.cpu_ms:.0f}"
        )


class _Run:
    __slots__ = ("label", "counters", "lock")

    def __init__(self, label: str) -> None:
        self.label = label
        self.counters = Counters()
        self.lock = threading.Lock()


_current: contextvars.ContextVar[_Run | None] = contextvars.ContextVar("selko_db_run", default=None)
_minute_lock = threading.Lock()
_minute: dict[str, Counters] = {}


@contextlib.contextmanager
def measure(label: str) -> Iterator[Counters]:
    """Attribute the database blocks run inside this context to ``label``.

    Yields the run's ``Counters``; read them after the block (they keep
    filling while it runs).
    """
    run = _Run(label)
    token = _current.set(run)
    try:
        yield run.counters
    finally:
        _current.reset(token)


def set_label(label: str) -> None:
    """Rename the current run (blocks already counted keep their minute label)."""
    run = _current.get()
    if run is not None:
        run.label = label


def current_label() -> str:
    run = _current.get()
    return run.label if run is not None else "other"


def take_minute() -> dict[str, Counters]:
    """The per-label counters since the last call, emptied."""
    global _minute
    with _minute_lock:
        taken, _minute = _minute, {}
    return taken


def format_minute(taken: dict[str, Counters], top: int = 6) -> str:
    """One line: totals, then the labels that read the most."""
    total = Counters()
    for c in taken.values():
        total.add(c)
    ranked = sorted(taken.items(), key=lambda kv: (kv[1].disk_kib, kv[1].file_kib, kv[1].vm_kops), reverse=True)
    parts = [
        f"{label}:blocks={c.blocks},vm_kops={c.vm_kops},file_kib={c.file_kib:.0f},"
        f"disk_kib={c.disk_kib:.0f},wall_ms={c.wall_ms:.0f}"
        for label, c in ranked[:top]
    ]
    return f"db_minute: {total.format()} top=[{' '.join(parts)}]"


def _thread_io() -> tuple[int, int]:
    """(rchar, read_bytes) of the calling thread; zeros where /proc is absent."""
    try:
        with open(_THREAD_IO, "rb") as f:
            text = f.read()
    except OSError:
        return 0, 0
    rchar = read_bytes = 0
    for line in text.split(b"\n"):
        if line.startswith(b"rchar:"):
            rchar = int(line[6:])
        elif line.startswith(b"read_bytes:"):
            read_bytes = int(line[11:])
    return rchar, read_bytes


class _SlowLog:
    """Rate limits for slow-statement lines."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_by_sql: dict[str, float] = {}
        self.window_start = 0.0
        self.in_window = 0
        self.suppressed = 0

    def allow(self, sql: str, now: float) -> bool:
        with self.lock:
            if now - self.window_start >= 60.0:
                self.window_start, self.in_window = now, 0
            last = self.last_by_sql.get(sql)
            if (last is not None and now - last < SLOW_REPEAT_SECONDS) or self.in_window >= SLOW_PER_MINUTE:
                self.suppressed += 1
                return False
            self.last_by_sql[sql] = now
            self.in_window += 1
            return True

    def take_suppressed(self) -> int:
        with self.lock:
            n, self.suppressed = self.suppressed, 0
            return n


slow_log = _SlowLog()
_SPACE = re.compile(r"\s+")


def _one_line(sql: str, limit: int = 600) -> str:
    text = _SPACE.sub(" ", sql).strip()
    return text if len(text) <= limit else text[:limit] + "..."


class Cursor(sqlite3.Cursor):
    """Counts the rows the caller fetches into its connection's open block."""

    def fetchone(self):  # noqa: D102
        row = super().fetchone()
        if row is not None:
            self.connection._rows += 1  # type: ignore[attr-defined]
        return row

    def fetchall(self):  # noqa: D102
        rows = super().fetchall()
        self.connection._rows += len(rows)  # type: ignore[attr-defined]
        return rows

    def fetchmany(self, size: int | None = None):  # noqa: D102
        rows = super().fetchmany(self.arraysize if size is None else size)
        self.connection._rows += len(rows)  # type: ignore[attr-defined]
        return rows

    def __next__(self):  # noqa: D105
        row = super().__next__()
        self.connection._rows += 1  # type: ignore[attr-defined]
        return row


class Connection(sqlite3.Connection):
    """A connection that times each statement until the next one starts.

    The caller fetches a statement's rows before running the next (the
    ``Database.reading`` contract), so the time from one ``execute`` to the
    next, or to the end of the block, is that statement's whole cost.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rows = 0
        self._vm = 0
        self._statements = 0
        self._stmt: tuple[str, Any, float] | None = None
        self._slow: list[tuple[str, Any, float]] = []
        self.set_progress_handler(self._progress, PROGRESS_STEPS)

    def _progress(self) -> int:
        self._vm += 1
        return 0

    def _close_statement(self, now: float) -> None:
        if self._stmt is not None:
            sql, params, started = self._stmt
            self._stmt = None
            elapsed_ms = (now - started) * 1000
            if SLOW_STATEMENT_MS and elapsed_ms >= SLOW_STATEMENT_MS:
                self._slow.append((sql, params, elapsed_ms))

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:  # type: ignore[override]
        now = time.perf_counter()
        self._close_statement(now)
        self._statements += 1
        self._stmt = (sql, parameters, now)
        cursor = self.cursor(Cursor)
        cursor.execute(sql, parameters)
        return cursor

    def _explain(self, sql: str, params: Any) -> str:
        try:
            rows = sqlite3.Connection.execute(self, "EXPLAIN QUERY PLAN " + sql, params).fetchall()
        except sqlite3.Error as exc:
            return f"(no plan: {type(exc).__name__})"
        return " | ".join(str(r[3]) for r in rows) or "(empty plan)"

    @contextlib.contextmanager
    def block(self) -> Iterator[None]:
        """Measure one reading()/write() block on this connection."""
        self._rows = self._vm = self._statements = 0
        self._stmt = None
        self._slow = []
        rchar0, disk0 = _thread_io()
        cpu0 = time.thread_time()
        wall0 = time.perf_counter()
        try:
            yield
        finally:
            wall1 = time.perf_counter()
            self._close_statement(wall1)
            rchar1, disk1 = _thread_io()
            c = Counters(
                blocks=1,
                statements=self._statements,
                rows=self._rows,
                vm_kops=self._vm * PROGRESS_STEPS // 1000,
                file_kib=(rchar1 - rchar0) / 1024,
                disk_kib=(disk1 - disk0) / 1024,
                wall_ms=(wall1 - wall0) * 1000,
                cpu_ms=(time.thread_time() - cpu0) * 1000,
            )
            run = _current.get()
            label = run.label if run is not None else "other"
            if run is not None:
                with run.lock:
                    run.counters.add(c)
            with _minute_lock:
                _minute.setdefault(label, Counters()).add(c)
            slow, self._slow = self._slow, []
            for sql, params, elapsed_ms in slow:
                key = _one_line(sql)
                if not slow_log.allow(key, wall1):
                    continue
                if self.in_transaction:
                    plan = "(not explained inside an open transaction)"
                else:
                    plan = self._explain(sql, params)
                logger.warning(
                    "slow_statement ms=%.0f label=%s block_rows=%d block_vm_kops=%d"
                    " block_disk_kib=%.0f plan=%r sql=%r",
                    elapsed_ms, label, c.rows, c.vm_kops, c.disk_kib, plan, key,
                )
