"""Measure an idle Selko: disk reads per minute, idle sync durations, /health timings.

    uv run python scripts/idle-io/measure.py <data dir> [--minutes 10] [--cgroup NAME]

Starts scripts/idle-io/run_idle.py over a copy-free data directory (the caller
makes it with make_db.py), optionally inside cgroup v1 memory and blkio groups
named NAME (created by the caller: a memory limit and a read-IOPS limit), lets
it settle for a minute, then samples /proc/<pid>/io once a minute and times
GET /health every 30 s, the way the image's health check calls it. Prints one
summary line per metric; the server's own log goes to <data dir>/idle.log.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def io(pid: int) -> dict[str, int]:
    out = {}
    for line in Path(f"/proc/{pid}/io").read_text().splitlines():
        k, _, v = line.partition(":")
        out[k] = int(v)
    return out


def _drop(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


def evict(data: Path, trees: list[str]) -> None:
    for name in ("selko.db", "selko.db-wal"):
        _drop(data / name)
    for tree in trees:
        root = Path(tree)
        for path in [root] if root.is_file() else root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                _drop(path)


def health(port: int) -> tuple[float, int]:
    start = time.monotonic()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=30) as r:
            status = r.status
    except Exception:
        status = 0
    return time.monotonic() - start, status


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("data_dir")
    p.add_argument("--minutes", type=int, default=10)
    p.add_argument("--cgroup")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--settle", type=int, default=60)
    p.add_argument("--evict-every", type=float, default=0,
                   help="drop selko.db and its WAL from the page cache every N seconds, as the host's other"
                        " services do to a small shared cache (posix_fadvise DONTNEED); 0 never")
    p.add_argument("--evict-tree", action="append", default=[],
                   help="also drop every file under this path from the page cache at each eviction (repeatable):"
                        " the interpreter a health check starts, say")
    p.add_argument("--start-timeout", type=int, default=300, help="seconds to wait for the first healthy /health")
    p.add_argument("--healthcheck", help="a shell command run like the image's HEALTHCHECK, timed every 30 s")
    args = p.parse_args()
    data = Path(args.data_dir).resolve()
    log = open(data / "idle.log", "w")
    env = dict(os.environ, SELKO_DATA_DIR=str(data), PORT=str(args.port))

    def into_cgroup() -> None:
        if args.cgroup:
            for ctl in ("memory", "blkio"):
                Path(f"/sys/fs/cgroup/{ctl}/{args.cgroup}/cgroup.procs").write_text(str(os.getpid()))

    t0 = time.monotonic()
    proc = subprocess.Popen([sys.executable, str(HERE / "run_idle.py")], env=env, stdout=log,
                            stderr=subprocess.STDOUT, preexec_fn=into_cgroup)
    first_ok = None
    while time.monotonic() - t0 < args.start_timeout:
        took, status = health(args.port)
        if status == 200:
            first_ok = time.monotonic() - t0
            break
        time.sleep(0.25)
    print(f"first_healthy_seconds={first_ok and round(first_ok, 2)}")
    time.sleep(args.settle)
    samples, timings, checks = [], [], []
    last = io(proc.pid)
    next_health = time.monotonic()
    end = time.monotonic() + args.minutes * 60
    next_io = time.monotonic() + 60
    next_evict = time.monotonic()
    while time.monotonic() < end:
        now = time.monotonic()
        if args.evict_every and now >= next_evict:
            evict(data, args.evict_tree)
            next_evict += args.evict_every
        if now >= next_health:
            timings.append(health(args.port)[0])
            if args.healthcheck:
                started = time.monotonic()
                ok = subprocess.run(["sh", "-c", args.healthcheck], preexec_fn=into_cgroup,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120).returncode == 0
                checks.append((time.monotonic() - started, ok))
            next_health += 30
        if now >= next_io:
            cur = io(proc.pid)
            samples.append({k: cur[k] - last[k] for k in cur})
            last = cur
            next_io += 60
        time.sleep(0.2)
    proc.terminate()
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        print("the server did not stop within 60 s of SIGTERM; killed", file=sys.stderr)
        proc.kill()
        proc.wait()
    log.close()
    text = (data / "idle.log").read_text()
    syncs = [(m.group(1), int(m.group(2))) for m in
             re.finditer(r"run_kind=incremental provider=(\w+) duration_ms=(\d+)", text)]
    if not samples:
        print(json.dumps({"samples": 0, "note": "no minute was sampled (the server never became healthy?)"}))
        return
    by: dict[str, list[int]] = {}
    for prov, ms in syncs:
        by.setdefault(prov, []).append(ms)
    summary = {
        "read_bytes_per_min": [s["read_bytes"] for s in samples],
        "read_bytes_per_min_median": statistics.median(s["read_bytes"] for s in samples),
        "rchar_per_min_median": statistics.median(s["rchar"] for s in samples),
        "syscr_per_min_median": statistics.median(s["syscr"] for s in samples),
        "write_bytes_per_min_median": statistics.median(s["write_bytes"] for s in samples),
        "health_seconds_median": round(statistics.median(timings), 4),
        "health_seconds_max": round(max(timings), 4),
        "healthcheck_seconds": sorted(round(c[0], 2) for c in checks),
        "healthcheck_failures": sum(1 for c in checks if not c[1]),
        "sync_ms": {k: {"n": len(v), "median": statistics.median(v), "max": max(v)} for k, v in by.items()},
    }
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
