"""How long each phase of the process's start takes, in one log line.

A release must answer ``/health`` within the server's window (180 s), so a slow
start has to say where its time went: interpreter and imports, settings, Key
Vault, migrations (with the backup before them), opening the database,
starting the workers, and the first ``/health`` answered 200.

Seconds are counted from the process's own start (``/proc/self/stat``), so
the imports before any Selko code runs are included.
"""

from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_phases: dict[str, float] = {}
_first_health_logged = False


def _process_age_seconds() -> float | None:
    """Seconds since this process started, from /proc; None elsewhere."""
    try:
        with open("/proc/self/stat", encoding="ascii") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        started_ticks = int(fields[19])  # field 22, starttime, counted after the comm field
        with open("/proc/uptime", encoding="ascii") as f:
            uptime = float(f.read().split()[0])
        return max(uptime - started_ticks / os.sysconf("SC_CLK_TCK"), 0.0)
    except (OSError, ValueError, IndexError):
        return None


_AGE_AT_IMPORT = _process_age_seconds()
_MONO_AT_IMPORT = time.monotonic()


def since_process_start() -> float:
    """Seconds since the process started (since this module loaded where /proc is absent)."""
    return (_AGE_AT_IMPORT or 0.0) + (time.monotonic() - _MONO_AT_IMPORT)


def record(phase: str, seconds: float) -> None:
    """Add ``seconds`` to ``phase`` (a phase may run more than once)."""
    with _lock:
        _phases[phase] = _phases.get(phase, 0.0) + seconds


class phase:
    """``with startup_timing.phase("migrations"):`` records the block's duration."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __enter__(self) -> phase:
        self.started = time.monotonic()
        return self

    def __exit__(self, *exc: object) -> None:
        record(self.name, time.monotonic() - self.started)


def mark_imported() -> None:
    """The application module finished importing: everything before is ``imports``."""
    with _lock:
        _phases.setdefault("imports", since_process_start())


def snapshot() -> dict[str, float]:
    with _lock:
        return dict(_phases)


def log_ready() -> None:
    """One line when the server is about to accept requests."""
    phases = snapshot()
    parts = " ".join(f"{name}_s={value:.2f}" for name, value in phases.items())
    logger.info("startup_phases %s ready_s=%.2f", parts, since_process_start())


def first_health_ok() -> None:
    """Log, once, how long after the process started /health first answered 200."""
    global _first_health_logged
    if _first_health_logged:
        return
    with _lock:
        if _first_health_logged:
            return
        _first_health_logged = True
    logger.info("startup_first_health_ok_s=%.2f", since_process_start())
