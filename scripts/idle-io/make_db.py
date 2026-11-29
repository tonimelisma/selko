"""Build a synthetic database shaped like production's, for idle I/O measurements.

    uv run python scripts/idle-io/make_db.py <data dir> [--emails 28000]

Every row is made up: placeholder addresses, filler bodies, no real content.
The shape follows what production reported on 2026-11-29 (a ~300 MB selko.db):
two users, a Gmail and an Outlook mailbox (40 Outlook folders), tens of
thousands of acquired and extracted emails with their bodies, LLM call logs,
ingestion items, a long tail of finished sync runs, events and sources.
Every integration is idle: cursors set, last success recent, nothing pending.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from selko.db.migrate import _register_trigger_functions, migrate

WORDS = ("meeting ticket flight hotel booking confirmed reservation dinner school "
         "concert parents evening dentist appointment invoice train platform seat").split()


def ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def filler(rng: random.Random, size: int) -> str:
    words = []
    total = 0
    while total < size:
        w = rng.choice(WORDS)
        words.append(w)
        total += len(w) + 1
    return " ".join(words)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir")
    parser.add_argument("--emails", type=int, default=21000)
    parser.add_argument("--sync-runs", type=int, default=150000)
    args = parser.parse_args()
    rng = random.Random(7)
    data = Path(args.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    (data / "attachments").mkdir(exist_ok=True)
    path = data / "selko.db"
    if path.exists():
        raise SystemExit(f"{path} exists")
    migrate(path)
    c = sqlite3.connect(path, isolation_level=None)
    _register_trigger_functions(c)
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("BEGIN")
    now = datetime.now(timezone.utc)
    nid = lambda: str(uuid.UUID(int=rng.getrandbits(128), version=4))  # noqa: E731

    users = [nid(), nid()]
    for i, u in enumerate(users):
        c.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,NULL)",
                  (u, f"user{i}@example.test", "$2b$12$" + "x" * 53, ts(now), ts(now), ts(now), ts(now)))
        c.execute("INSERT INTO users (id, email) VALUES (?,?)", (u, f"user{i}@example.test"))
    gmail, outlook = nid(), nid()
    c.execute("INSERT INTO integrations (id, user_id, provider, access_token, refresh_token, sync_cursor, scopes)"
              " VALUES (?,?,?,?,?,?,?)", (gmail, users[0], "gmail", "enc:x", "enc:y", "123456", "[]"))
    c.execute("INSERT INTO integrations (id, user_id, provider, access_token, refresh_token, sync_cursor, scopes)"
              " VALUES (?,?,?,?,?,?,?)", (outlook, users[1], "outlook", "enc:x", "enc:y", None, '["Mail.Read"]'))
    recent = ts(now - timedelta(minutes=10))
    c.execute("UPDATE email_sync_state SET last_success_at = ?, last_reconciled_at = ?, folders_refreshed_at = ?,"
              " next_poll_at = ?", (recent, recent, recent, ts(now)))

    folders = {gmail: [], outlook: []}
    for integ, user, provider, n in ((gmail, users[0], "gmail", 25), (outlook, users[1], "outlook", 40)):
        for k in range(n):
            fid = nid()
            folders[integ].append(fid)
            c.execute(
                "INSERT INTO email_folders (id, user_id, integration_id, provider, provider_folder_id, name,"
                " full_path, folder_kind, sync_cursor) VALUES (?,?,?,?,?,?,?,?,?)",
                (fid, user, integ, provider, f"{provider}-folder-{k}", f"Folder {k}", f"Inbox/Folder {k}",
                 "label" if provider == "gmail" else "folder",
                 f"https://graph.example.test/delta?token={k}" if provider == "outlook" else None))

    email_ids = []
    for n in range(args.emails):
        integ = gmail if n % 2 == 0 else outlook
        user = users[0] if integ == gmail else users[1]
        eid = nid()
        email_ids.append((eid, user, integ))
        created = now - timedelta(days=200 * (args.emails - n) / args.emails)
        body = filler(rng, int(rng.lognormvariate(8.3, 0.9)))  # median ~4 KB, mean ~6 KB
        outcome = rng.choice(["no_event"] * 8 + ["event_created", "event_matched"])
        c.execute(
            "INSERT INTO emails (id, user_id, integration_id, provider_message_id, thread_id, subject, from_email,"
            " from_name, to_emails, date_sent, snippet, provider_labels, has_attachments, content_hash, created_at,"
            " processing_status, processed_at, attempts, body_text, email_provider, provider_folder_ids,"
            " processing_outcome, processing_explanation, processing_result, email_folder_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, user, integ, f"msg-{n}", f"thr-{n // 3}", filler(rng, 50), f"sender{n % 300}@example.test",
             "Sender", '["user@example.test"]', ts(created), filler(rng, 150), '["INBOX"]', int(n % 6 == 0),
             uuid.uuid4().hex, ts(created), "processed", ts(created), 1, body,
             "gmail" if integ == gmail else "outlook", "[]", outcome, filler(rng, 200),
             json.dumps({"events": [], "intent": "none"}), rng.choice(folders[integ])))
        c.execute(
            "INSERT INTO email_ingestion_items (id, integration_id, user_id, provider, provider_message_id,"
            " provider_folder_ids, acquisition_status, attempts, email_id, completed_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (nid(), integ, user, "gmail" if integ == gmail else "outlook", f"msg-{n}", '["INBOX"]',
             "completed", 1, eid, ts(created), ts(created), ts(created)))
        if n % 6 == 0:
            for a in range(2):
                c.execute(
                    "INSERT INTO attachments (id, user_id, email_id, provider_attachment_id, filename, mime_type,"
                    " size_bytes, storage_path, content_hash, created_at, ingestion_status) VALUES"
                    " (?,?,?,?,?,?,?,?,?,?,?)",
                    (nid(), user, eid, f"att-{n}-{a}", "file.pdf", "application/pdf", 50000,
                     f"{user}/x/file.pdf", uuid.uuid4().hex, ts(created), "stored"))
        if n % 3 == 0:
            c.execute(
                "INSERT INTO llm_call_log (id, user_id, operation_type, model, email_id, prompt_text, response_text,"
                " prompt_tokens, completion_tokens, total_tokens, started_at, completed_at, latency_ms, provider,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (nid(), user, "extract_events", "claude-haiku-5-5", eid, filler(rng, 6000), filler(rng, 800),
                 2000, 300, 2300, ts(created), ts(created), 1800, "anthropic", ts(created)))
        if outcome == "event_created":
            ev = nid()
            c.execute("INSERT INTO events (id, user_id, title, start_datetime, end_datetime, review_status,"
                      " description) VALUES (?,?,?,?,?,?,?)",
                      (ev, user, filler(rng, 30), ts(created + timedelta(days=7)),
                       ts(created + timedelta(days=7, hours=2)), rng.choice(["active", "rejected", "pending_review"]),
                       filler(rng, 300)))
            c.execute("INSERT INTO event_sources (id, event_id, email_id, extracted_data) VALUES (?,?,?,?)",
                      (nid(), ev, eid, json.dumps({"title": "x", "notes": filler(rng, 400)})))
    for n in range(args.sync_runs):
        integ = gmail if n % 2 == 0 else outlook
        started = now - timedelta(minutes=(args.sync_runs - n))
        c.execute(
            "INSERT INTO email_sync_runs (id, integration_id, user_id, provider, run_kind, status, started_at,"
            " completed_at) VALUES (?,?,?,?,?,?,?,?)",
            (nid(), integ, users[0] if integ == gmail else users[1], "gmail" if integ == gmail else "outlook",
             "incremental", "completed", ts(started), ts(started + timedelta(seconds=5))))
    c.execute("COMMIT")
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    print(f"{path}: {path.stat().st_size / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
