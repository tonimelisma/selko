# 0020. A session checks a deploy through the server's sign-in; no release job watches production

- Status: accepted
- Date: 2026-11-29

## Context and problem

[ADR 0014](0014-merge-to-main-releases-a-signed-image.md) gave the release workflow a `health` job:
it polled production's public `/health` from GitHub until it answered with the released commit,
ran the health invariants, and opened a `deploy-failure` issue on failure (SEL-809, retired).
The server follows `:main` on its own timer, so the job raced that timer: two of its four issues
(#29, #31) were healthy releases the server had simply not picked up yet, and widening the window
only made every release wait longer. What a deploy did is visible on the server itself (its
updater, its logs, its resources), which a public endpoint polled from GitHub cannot see.
Requirements: [SEL-687](../requirements/operations.md).

## Decision drivers

- A signal that cries wolf is ignored; a deploy check must see what the server saw.
- No production host facts in this public repository.
- No minutes-long CI job that waits on another system's timer.

## Considered options

### Sessions check a deploy through the server's own sign-in (chosen)

- Good: the session reads the updater's view, the logs and the health payloads directly; no race
  with the follow timer; nothing about the host lands in this repository.
- Bad: nothing checks a deploy unless a session does it.
- Failure modes: a release nobody checks hides a bad deploy until someone looks; the image lane
  still holds every image to production's health invariants before it ships.

### Keep the `health` job with a longer window

- Good: automatic.
- Bad: still races the follow timer, holds a runner for half an hour per release, and sees only
  the public endpoint.
- Failure modes: false `deploy-failure` issues (#29, #31).

## Decision

`image.yml` has only the `release` job: it signs the digest and moves `:main`. After a release, a
session signs in to the server as CLAUDE.md (Production) says and checks that production runs the
new build and is healthy. `scripts/check-health.sh` stays, run by the image lane against the
container it starts.

## Consequences

No `deploy-failure` issues are opened. The release run finishes in a minute or two. A session that
merged a release checks the deploy itself.

## Confirmation

`test_the_release_does_not_poll_production` in `backend/tests/test_gate_contract.py`.

## Retirement proof

A deploy check that reads the server's own view of the deploy, wired so it cannot race the
follow timer.

## Reversal plan

Restore the `health` job from git history; it needs nothing but the public URL.
