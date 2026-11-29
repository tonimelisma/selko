# 0019. Retired tables keep their rows in `retired_rows`

- Status: accepted
- Date: 2026-11-29

## Context and problem

`event_repair_audit` has had no writer since the duplicate/cancellation repair tooling was removed.
Migration `0004_drop_event_repair_audit.sql` dropped it, refusing rows, and production refused to
start on it (#22): the table holds rows there. They are the audit trail of a repair that was
applied in production (the cutover migration that renamed `mark_source_resolved` to
`resolve_proposal` notes the row "is an audit record of a real operation"): ids, action, reason,
actor and content-free pre-change hashes. Nothing reads them, but they are the only record of what
that repair changed. The drop was withdrawn (#23). Requirements: SEL-696, SEL-697.

## Decision drivers

- The live schema states what the product does: no table without a writer (ADR 0018's rule).
- Evidence of a production mutation is never destroyed by a schema cleanup.
- Account deletion still removes everything of the account.
- Production must migrate with the rows present, without an operator step.

## Considered options

### Drop the table with its rows

- Good: simplest; the schema is clean.
- Bad: destroys the only record of an applied production repair.
- Failure modes: a later question about that repair has no answer.

### Keep the table

- Good: no migration.
- Bad: a dormant table with a CHECK domain over a dead vocabulary, pinned and documented as if live.
- Failure modes: someone writes to it, or narrows it, believing it is in use.

### Rename it to a retired name, rows kept

- Good: one statement; rows untouched.
- Bad: every retired table stays its own schema object, with its own CHECK domains and pins.
- Failure modes: the schema accumulates `retired_*` tables nobody can tell apart from live ones.

### Export to a file, then drop

- Good: the schema is clean.
- Bad: migrations are SQL inside one transaction; a file write is outside it, so the drop can commit
  while the export is lost (or the reverse). The runner's `pre-NNNN.db` backup is pruned after two
  more migrations.
- Failure modes: evidence silently gone after the next two migrations.

### Move the rows into one archive table, `retired_rows`, then drop (chosen)

- Good: the drop and the move are one transaction; the rows survive unchanged as JSON; one archive
  serves every future retirement; no dead CHECK domain stays live.
- Bad: one generic table; rows are no longer queryable by column without `json_extract`.
- Failure modes: an archive row of a deleted account would outlive it; prevented by the `user_id`
  foreign key with `ON DELETE CASCADE`.

## Decision

Migration `0004_retire_event_repair_audit.sql` creates `retired_rows (source_table, user_id,
row_json, retired_at)`, copies every `event_repair_audit` row into it as a JSON object of all its
columns, and drops the table, in one transaction.

It reuses number 0004, which is provably safe: production never recorded the withdrawn 0004 (its
failure rolled back, and the build after it, which has no 0004, starts on production, which the
runner refuses for an unknown recorded migration). A database that did apply the withdrawn 0004 (a
development database that ran release 769ac0cf, where it could only drop an empty table) is
returned by the runner to the state before it (`selko.db.migrate.WITHDRAWN`: the empty table
re-created exactly as `0001_initial.sql` defines it, the ledger row removed), and the replacement
then applies as anywhere else.

## Consequences

- A table leaves the schema by moving its rows to `retired_rows`, never by dropping rows; an empty
  table may simply be dropped.
- Nothing in the code reads `retired_rows`; it is evidence, read by hand on the server.
- A migration number may be reused only with a `WITHDRAWN` entry whose undo is exact.

## Confirmation

`backend/tests/test_sqlite_foundation.py`: the withdrawn drop fails on a table with rows; the
retirement keeps a row byte for byte (as JSON) and passes `foreign_key_check`; an empty table
retires; a database that applied the withdrawn 0004 migrates to the replacement; deleting the
account deletes its archived rows (SEL-696, SEL-697). `backend/tests/db/test_imported_fixture.py`
(SEL-629) applies it to the imported database.

## Retirement proof

The archived rows are shown to be of no further use (the repair they record is beyond any question)
and are deleted with the maintainer's agreement; then `retired_rows` may go when empty.

## Reversal plan

A migration re-creates `event_repair_audit` from `0001_initial.sql` and inserts the rows back with
`json_extract` from `retired_rows`. Cost: one migration; no data is lost either way.
