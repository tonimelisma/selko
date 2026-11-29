GOVERNS: backend/selko/db/**

# Data layer

`backend/selko/db/` is the only code that reads or writes `selko.db`. Decisions:
[ADR 0001](../adr/0001-one-process-one-sqlite-file.md),
[ADR 0003](../adr/0003-one-writer-many-readers.md),
[ADR 0016](../adr/0016-ownership-by-user-id-in-the-data-layer.md). Tables and columns:
[database schema](database-schema.md). Requirements: [operations](../requirements/operations.md).

## Connections and transactions

- One writer connection behind a lock; every write is `db.write()`, a `BEGIN IMMEDIATE`
  transaction. Two writers never interleave, so claims are a plain
  `UPDATE … WHERE id = (SELECT … LIMIT 1) RETURNING *`. Leases and generations stay, because
  in-process tasks still overlap.
- Readers: a fixed pool of four `query_only` WAL connections (`Database.reading()`), 2 MB page
  cache each; the writer has a 16 MB cache. A 32 MB cache per thread-reader took the process from
  93 to 301 MiB under 40 concurrent requests; the pool stayed near 118 MiB with no slowdown.
- PRAGMAs: WAL, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`, `mmap_size=0`
  (reads go through the kernel's file cache, shared by every connection; a mapping would add file
  pages to RSS and turn a disk I/O error into SIGBUS). Blocking calls run in a thread
  (`Database.run`). A write invalidates every reader's page cache (WAL), so the readers' caches
  stay small and the kernel's file cache does the caching. Nothing runs VACUUM, ANALYZE or an
  integrity check on a timer.

## What the database costs (`selko.db.stats`)

Every connection is a `selko.db.stats.Connection`. Each `reading()`/`write()` block counts its
statements, fetched rows, SQLite VM steps (a progress handler every 1000 steps: it grows with the
rows a statement visits), the bytes SQLite read from the file (`rchar` of
`/proc/thread-self/io`: misses in SQLite's own cache) and from the disk (`read_bytes`), and wall
and thread CPU time. `stats.measure(label)` attributes the blocks inside it, including those run
through `asyncio.to_thread`, to a labelled run: each mail sync logs its counters on its
`ingestion_sync_run` line, HTTP requests count as `http:/<first path segment>`, the worker pool as
`pool`, each ingestion loop by its task name. The memory monitor logs the interval's totals and
the labels that read the most as `db_minute:`, next to `memory:` and `io:` (the process's
`/proc/self/io` and its change). A statement over SELKO_SLOW_QUERY_MS (200) is logged with its
`EXPLAIN QUERY PLAN` when its block ends, rate-limited, SQL text only.

The idle paths (the `/health` roll-up, the incident evaluation after each sync, the startup lease
release) must read through indexes: `backend/tests/db/test_idle_query_plans.py` captures every
statement they run and fails on a plan that scans a table that grows with mail. A partial index
serves a query only when the query restates the index's own terms, so those queries repeat the
claim index's IN list before their own `= 'processing'`.
- `tx.now` is one timestamp per transaction, strictly increasing across transactions. The
  `updated_at` fingerprint fences depend on values never repeating.
- Never hold a transaction across LLM or provider I/O.

## After-commit signals

Live hints (`tx.emit_live`) and work wake-ups (`tx.emit_work`) are buffered, de-duplicated per
transaction, published only after COMMIT and dropped on rollback. Triggers reach them through
functions registered only on the writer connection, so a write from any other connection fails
instead of bypassing the bus ([ADR 0008](../adr/0008-work-arrives-by-signal.md)).

## Ownership and invariants

- Every public function that touches a user-owned table takes `user_id` first; worker-wide
  functions are listed in `WORKER_SCOPED` with a reason (`backend/tests/db/test_ownership.py`).
- Deferred invariants (a pending proposal needs an active event, …) are a pre-commit check over
  the event ids the transaction touched; only `db/proposals.py` and `db/events.py` write those
  tables.
- Errors are typed (`selko.db.errors`: `NotFound`, `NotOwned`, `InvalidArgument`,
  `UniqueViolation`, `CheckViolation`, `ForeignKeyViolation`, `NotNullViolation`, `DbBusy`, the
  proposal-state errors). Services and routes catch those, never driver errors. Mapping the
  proposal-state errors and `DbBusy` to 409/503 is open (#453).

## Schema conventions

uuid → lowercase TEXT; timestamps → fixed-width UTC `YYYY-MM-DDTHH:MM:SS.ffffffZ` text (text order
is time order); JSON → TEXT with `CHECK (json_valid(...))`; arrays → JSON arrays; enums → TEXT with
a CHECK domain pinned in `backend/tests/schema_domains.py`; booleans → INTEGER 0/1; every table
`STRICT`; one codec (`selko.db.codec`). A schema object and the code that fills it land in the same
change.

## Startup and migrations

- Before any worker starts, every lease is released and `running` sync runs become `abandoned`:
  with one owner per data directory ([ADR 0002](../adr/0002-one-owner-per-data-directory.md)), any
  lease at startup belongs to a dead run. Generations are never reset.
- Migrations (`backend/selko/db/migrations/NNNN_name.sql`) apply at startup through
  `selko.db.migrate`: `PRAGMA user_version` plus a hash-checked ledger; a `backups/pre-NNNN.db`
  copy before pending migrations, keeping the two newest (about 300 MB each in production); each
  migration in its own transaction with foreign keys on. Before commit, `foreign_key_check` runs
  on the tables the migration created or rebuilt and those that reference one (`_foreign_key_scope`);
  every other write was checked as it ran. A whole-database check read every row of every table:
  minutes at 20 random reads a second, before the process could serve.
- A migration that only creates non-unique indexes is `additive` (`is_additive`, recorded in
  `schema_migrations.additive`). A build that finds applied migrations it does not know starts
  anyway when all of them are additive, with a warning; any other unknown migration refuses the
  start. An index changes no query's meaning, and the server rolls back a release that does not
  answer `/health` within 180 s, and a previous image that refuses the migrated database leaves
  nothing that can start. After the release of migration 0005 on 2026-11-29, whose migrating start
  measured 235 s on a production-shaped copy, production was down about an hour (#27).
- `backup_copy` takes the copy: a full `wal_checkpoint(TRUNCATE)` folds the WAL into the file, a
  read transaction held during the copy keeps any later checkpoint out of it, and the file is read
  in 8 MiB chunks paced to SELKO_BACKUP_MAX_MIB_PER_SECOND (16), each written chunk synced and
  dropped from the cache; owner-only, renamed into place when complete; refused if another
  connection holds the WAL. Large sequential reads are what a slow network disk serves well: the
  backup API's 4 KiB page reads took 124 s for 317 MB at 20 random reads a second, these 6 s, and
  the source pages they leave cached made the index build of migration 0005 take 1.4 s instead of
  125 s ([measurements](../research/2026-11-29-idle-disk-reads.md)). On
  failure the process exits and the previous image comes back; rolling back after a successful
  migration means restoring the copy, losing writes since the deploy.
  A withdrawn migration whose number was reused is listed in `selko.db.migrate.WITHDRAWN` with an
  exact undo; a database that applied it is returned to the state before it first (ADR 0019). A
  table leaves the schema by moving its rows to `retired_rows`.
- SQL that has never been executed has not been tested: every database test runs on a real
  migrated file, and a migration is done when a test exercised what it adds.
