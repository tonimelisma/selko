# What an idle Selko reads from disk, and how much less it reads now (2026-11-29)

## The question

Production (image 2dee94749cd7, no user activity) read about 250 KB/s from a network disk that
serves about 20 random reads a second. The disk was busy half the time (I/O pressure "some"
50 %), Selko stopped answering for 10 minutes while another job used the disk, Docker called it
unhealthy for hours, and a release that migrated missed the server's 180 s window. The container
had a 400 MB limit with about 50 MB of file cache; `selko.db` was 300 MB.

## How it was measured

Production's data never left production. The measurements ran on a synthetic database of the
same shape (`scripts/idle-io/make_db.py`: 317 MB, two users, a Gmail and an Outlook mailbox with
40 folders, 21,000 acquired emails with bodies, LLM call logs, ingestion items, 150,000 finished
sync runs). `scripts/idle-io/run_idle.py` runs the real app with background processing on and
the mail providers replaced by fakes that answer "nothing changed" at once, so what is measured
is Selko's own cost. `scripts/idle-io/measure.py` starts it, waits for the first healthy
`/health`, and then samples `/proc/<pid>/io` each minute, times `GET /health` and the HEALTHCHECK
command every 30 s, and reads the sync durations from the log.

The process ran in cgroup v1 groups with a memory limit and `blkio.throttle.read_iops_device`
at 20 reads a second, on a cold page cache (`drop_caches`). The polls ran every 60 s
(`EMAIL_POLL_INTERVAL_SECONDS=60`), the cadence production showed.

The limit alone does not reproduce production: even at 130 MB the kernel kept the few tables the
idle process scanned cached, and `main` read only about 12 KB a minute from disk once warm.
Production's cache is shared with four other services. So the steady-state runs drop the
database and the health check's interpreter files (the Python installation, the venv, bash) from
the page cache every 15 s (`--evict-every 15`, `posix_fadvise(DONTNEED)`): the worst case, in
which nothing Selko reads stays cached between uses.

## Where the reads came from

With the new instrumentation (`selko.db.stats`; unthrottled, warm cache, `main`'s queries), the
`db_minute:` line named the readers. SQLite pulled 74 MB a minute from the OS while idle:

| Label | File reads a minute | What |
|---|---|---|
| `http:/health` | 52 MB (2 calls) | the work-state roll-up counted `dead_letter` ingestion items and attachments, and items being acquired: three full scans of `email_ingestion_items` and `attachments` |
| `sync.health_evaluation` | 37 MB (2 syncs) | the incident evaluation after every sync scanned both tables for dead letters again |
| startup | 10 MB once | the lease release at startup scanned three growing tables |
| `sync.gmail`, `sync.outlook` | 21 KiB, 69 KiB | the idle syncs themselves; Outlook made 84 write transactions for 40 empty folders |

`EXPLAIN QUERY PLAN` agreed: `SCAN email_ingestion_items`, `SCAN attachments`. No index held the
`dead_letter` status, and the partial claim indexes were not used for `= 'processing'`, because
SQLite uses a partial index only when the query repeats the index's own terms.

On a cold, throttled disk these scans did not merely cost bytes. `/health` ran them on the event
loop, so while one waited on the disk the whole process stopped: the memory monitor's one-minute
line came 3.5 and 4 minutes late, `/health` hit the 30 s client timeout, and syncs due every
minute ran once in six minutes. That is the outage production saw.

## What changed

- Migration 0005: partial indexes holding only the dead letters (normally empty). The
  `items_acquiring` count and the startup lease release repeat the claim index's IN list.
  `backend/tests/db/test_idle_query_plans.py` captures every statement those paths run and fails
  on a plan that scans a growing table.
- `/health` and `/health/ingestion` read in a worker thread, never on the event loop.
- Settings are built once per process. Two `GET /health` built them 5 times on `main`.
- `GET /health/live` reads nothing. The HEALTHCHECK asks it through bash's `/dev/tcp`, with no
  Python start, a 10 s timeout and a 180 s start period.
- An idle Outlook pass stores its empty folders' new delta links in one write, and none when
  Graph returned the same link.
- The copy before a migration: a full WAL checkpoint, then the file read front to back in 8 MiB
  chunks, paced to 16 MiB/s, each written chunk synced and dropped from the cache.
- A migration checks foreign keys only in the tables it created or rebuilt and those that
  reference one.
- `mmap_size = 0` explicitly; the measured page caches (writer 16 MB, four readers of 2 MB) are
  unchanged. Nothing runs VACUUM, ANALYZE or an integrity check on a timer, and nothing did before.

## Results

Steady state: 175 MB limit, 20 reads/s, database and interpreter evicted every 15 s, 6 minutes
after a 60 s settle.

| | `main` | this change |
|---|---|---|
| Disk reads, median per minute | 3.26 MB, from a process stalled most of the time | 0.17 MB |
| `GET /health`, median | 30 s (the client's timeout: it did not answer) | 0.50 s (max 1.0 s) |
| HEALTHCHECK | 15.3 s, 8 of 8 failed (Python start, 5 s budget in the image) | 0.13 s, 0 failures |
| Idle syncs completed | 1 Gmail, 1 Outlook in six minutes | 7 and 7 (Gmail median 203 ms, Outlook 300 ms) |
| First healthy `/health`, cold start, no migration | 225 s | 107 s |

An idle sync's line now says where its time went. For example:
`duration_ms=400 cpu_ms=6 ... db_blocks=4 db_disk_kib=28 db_wall_ms=399 db_cpu_ms=1`. Here all of
it was waiting on the disk for 28 KiB. In production, the gap between `duration_ms` and
`db_wall_ms` is provider time.

Unthrottled, on a warm cache (no limit, no eviction), idle reads through SQLite went from 74 MB
to 0.2 MB a minute and `/health` from 14 ms to 4 ms.

A start that migrates (0005), cold, 175 MB, 20 reads/s, no eviction:

| | `main` (VACUUM INTO, whole-database `foreign_key_check`) | this change |
|---|---|---|
| First healthy `/health` | not within 900 s (still in `VACUUM INTO` when stopped) | 235 s |
| Of which | | imports 93 s, copy 19 s (paced, 16 MiB/s), index build 112 s |

At this 175 MB limit the copy's pages do not stay cached for the index build; at production's
400 MB limit, with room for them, the copy and both indexes took 7.5 s (the table below). Two
things are still open:
- With the image freshly pulled, its files are usually in the cache already, and imports drop
  from 93 s.
- How much room production's host leaves the page cache is unknown.

So this release's start fits the 180 s window by its measured parts, but the margin depends on
production's cache. Its `startup_phases` line will say where the time went.

Each step on its own, cold, 20 reads/s (`main`'s steps first):

| Step | Time |
|---|---|
| Copy, SQLite backup API (4 KiB pages) | 123.7 s |
| Copy, 8 MiB sequential reads | 5.9 s |
| Whole-database `PRAGMA foreign_key_check` | over 11 minutes (stopped) |
| `CREATE INDEX` of 0005 on a cold cache | 124.7 s (99.6 s on `email_ingestion_items`) |
| Sequential copy dropping its written pages, then the same `CREATE INDEX` (400 MB limit) | 7.5 s in total (1.4 s for the indexes) |

## What it does not show

The fakes answer at once. Production's 16–18 s Outlook syncs include 40 Graph round trips, which
these runs leave out; the new sync line separates the two. The synthetic database's row counts
are plausible, not production's. Eviction every 15 s is harsher than production on average, and
kinder than a neighbour that holds the disk for minutes.

Most of a cold start is the interpreter importing its modules (`startup_phases imports_s=96.5`
of 104.7 s). #25 moved msal, requests, icalendar and dateutil to first use. The app and the
ingestion runtime now import 693 modules at startup instead of 940.

On a cold start (175 MB limit, 20 reads/s, no migration, two runs each), the first healthy
`/health` went from 106.6 s to 91.8 s, and imports from 94.8 s to 81.6 s.

In production, Key Vault's Azure SDK (`azure.identity`, `azure.keyvault.secrets`) still adds 314
modules, msal and requests among them: 1007 modules instead of 1097. Reading the two vaults over
REST would remove that, but it changes how production gets its secrets, and nothing outside
production can test it.

## In production

The release (c1510b8, 18:52 UTC) did not answer `/health` within the health job's 15 minutes, and
`https://api.selkoapp.com/health` answered 502 until a process started at 19:53:58 UTC (#27).
Since then it serves this build:
- every health invariant holds;
- `/health` takes 0.5–1.0 s from outside, and `/health/live` 0.27 s;
- the release's health job, re-run, passed.

The server's logs for the hour in between were not read from this repository's sessions, so
which step held the start is not established. The measured 235 s migrating start, against a 180 s
window, makes the migration the leading suspect. Index-only migrations no longer stop a
rollback (SEL-808).

