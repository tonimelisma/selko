# Lessons

Rules learned the hard way that are not obvious from the code, and problems still open. When a
rule moves into a test, an ADR or `CLAUDE.md`, or a problem is solved, its entry is deleted here.

## Rules learned

- **Never trust a signal that cannot fail.** Every serious defect came from a green signal that
  meant less than it looked: a `/health` probe satisfied by any server on the port, UI assertions
  behind `guard … else { return }`, an initializer parameter accepted and discarded. Ask: if this
  were broken now, would this check go red?
- **If an invariant matters enough to write down, it matters enough to assert;** otherwise delete
  the sentence. An assertion must name the thing the runtime actually uses, never a neighbouring
  name or a migration's text.
- **An increment is not done because its PR merged.** It is done when something that would fail if
  it were absent passes. Name each increment's state individually; "#306–#312 delivered R2–R5"
  sounded true and was false.
- **SQL never executed is not tested.** Two migrations once applied cleanly, passed a mocked suite
  and broke every UPDATE on first real call. Mock providers, never the database.
- **A route no test calls has not been tested.** `apply-change` returned 500 to every request for
  eight days while the service under it was well covered.
- **An `Exception` handler does not run inside CORS.** Starlette installs it in
  `ServerErrorMiddleware`, outside `CORSMiddleware`, so the catch-all handler `app.py` once relied
  on answered 500s the browser could not read and `/health` never counted. The 500 is now built in
  `record_response_outcome` (SEL-666); trust only a test that reads the header.
- **Call sites are part of the increment.** Code behind a flag or injected dependency shipped three
  times with no caller and a green suite; `test_reachability.py` now fails on unreachable modules.
- **A schema object and the code that fills it land together.** `action_history` sat with no
  writer until 0003 dropped it. `event_repair_audit`'s guarded drop stopped production's start (#22):
  the table held the audit trail of a real repair. Its rows now live in `retired_rows` (ADR 0019).
  Know what production holds before a migration ships that depends on it.
- **A dry run cannot catch a write-path defect.** A backfill's dry run was green and its first real
  insert failed on a column it never fetched. Rehearse writes against a copy.
- **Never swallow a data-access failure at debug level.** A broken select hidden that way meant no
  `provider_thread` hint was ever written.
- **Rows that leave the data layer must be JSON-safe there**; `json.dumps(default=str)` hides the
  leak ([Graph ledger](design/microsoft-graph.md)).
- **Roll stubs out instead of finishing them in place,** and fix a flaky test's isolation instead
  of marking it expected-to-fail.
- **Only an entry point may exit the process.** `load_config()` once called `sys.exit(1)`; an
  OAuth route reached it on a machine without `.env`, the `SystemExit` ended the test client's
  event loop thread silently, and the backend suite hung on macOS while CI (which copied
  `.env.example`) stayed green. Library code raises an exception (`ConfigError`).
- **Configuration is invisible in a diff.** Most production breaks were config, data shape or
  elapsed time, not logic ([research](research/2026-08-22-production-breakage-root-causes.md)).
- **Idle is a workload: measure it.** An idle Selko read 74 MB a minute through SQLite: every
  `/health` and every sync's incident evaluation counted dead letters no index held, scanning
  whole tables. On a warm disk nothing showed; on a 20-IOPS disk with a 50 MB cache it starved
  the host. A partial index helps only a query that restates its terms. The `db_minute:` and
  `io:` log lines and `backend/tests/db/test_idle_query_plans.py` keep it visible
  ([research](research/2026-11-29-idle-disk-reads.md)).
- **A migration must survive the rollback of its own release.** The server rolls back a release
  that misses its 180 s window, and the previous image refused any database with a migration it
  did not know. Migration 0005 (two indexes) was merged although its start measured 235 s on a
  production-shaped copy, and production was down about an hour after its release (#27).
  Index-only migrations are now marked additive in the ledger and an older build starts over them;
  any migrating start is measured under the disk's limits before merge, and one that does not fit
  the window does not merge.
- **A health check must be cheaper than the thing it checks.** Starting a Python interpreter
  every 30 s, with a 5 s timeout, on a busy disk made Docker call a serving process unhealthy for
  hours.

## Open problems

- No storage or schema-version surface on `/health`, and no restore test on record: #452.
