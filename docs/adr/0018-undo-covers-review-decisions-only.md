# 0018. Undo covers review decisions only

- Status: accepted
- Date: 2026-11-28

## Context and problem

Undo exists for review decisions: `POST /events/{id}/undo` reopens an applied change proposal or
returns a New event to Review, and queues worker-owned calendar compensation (SEL-236 to SEL-242).
An older product requirement asked for undo and redo of any action, including sender rules and
"ignore sender", through compensating transactions, and the schema carried an `action_history`
table for it (create/update/delete of events and sender rules, with before and after state). No
code ever read or wrote that table, and no current requirement asks for redo or for sender-rule
undo. A schema object with no writer is forbidden here: it reads as a capability that does not
exist.

## Decision drivers

- A schema object and the code that fills it land together.
- The undo that exists already has an owner per concern: proposals own the decision history,
  calendar work items own the compensation (ADR 0012).
- No measured need: nothing in the requirements, issues or product surface asks for redo.

## Considered options

### Complete undo/redo on `action_history`

- Good: one log of every user action; redo and sender-rule undo become possible.
- Bad: a second record of review decisions beside the proposals that already hold them, so two
  places know the same fact; every decision path, sender-rule route and ignore-sender would have
  to write it in the same transaction; a History UI for it.
- Failure modes: the log and the proposals disagree, and an undo replays a stale state over a
  newer one.

### Keep undo to review decisions and drop `action_history`

- Good: the schema states what the product does; nothing to keep in sync.
- Bad: redo and sender-rule undo stay unavailable (a deleted sender rule is re-created by hand).
- Failure modes: if production held rows nobody knew about, dropping them would lose data; the
  migration refuses instead (below).

## Decision

Keep undo to review decisions, owned by the proposals and calendar work, and drop
`action_history` in migration `0003_drop_action_history.sql`. The migration fails, rolled back,
if the table holds any row, so the drop can never destroy data; the runner's
`backups/pre-0003.db` copy is taken first in any case.

## Consequences

- Redo and sender-rule undo are not offered; asking for them is a new feature (a GitHub issue),
  designed on the proposal and sender-rule tables rather than a parallel log.
- The pinned CHECK domains (`backend/tests/schema_domains.py`) no longer list the table.

## Confirmation

- `backend/tests/test_sqlite_foundation.py`: the table is absent after every migration, and a row
  in it makes the migration fail and survive (SEL-694).
- `backend/tests/db/test_imported_fixture.py`: the imported database still migrates (SEL-629).

## Retirement proof

A requirement for redo or for undo of sender-rule changes, with the design of its storage.

## Reversal plan

A new migration re-creates the table from `0001_initial.sql`'s definition; it starts empty, as
it always was. Cost: one migration, plus the writers the new requirement needs.
