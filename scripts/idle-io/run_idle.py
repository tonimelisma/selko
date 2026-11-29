"""Run the real app idle over a data directory, with fake mail providers.

    SELKO_DATA_DIR=<dir> uv run python scripts/idle-io/run_idle.py

The app, its workers, its database and its health checks are the real ones;
only the provider calls are replaced, each answering "nothing changed" after
FAKE_PROVIDER_LATENCY seconds (default 0). So an idle sync costs what Selko
itself does, and nothing reaches Google or Microsoft.
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("ENVIRONMENT", "production")
os.environ.setdefault("ENABLE_BACKGROUND_PROCESSING", "true")
os.environ.setdefault("SELKO_JWT_SECRET", "idle-io-measurement-secret-0123456789abcdef")
os.environ.setdefault("SELKO_KEYVAULT_AUTH", "off")
os.environ.setdefault("LLM_FALLBACK_PROVIDER", "none")
os.environ.setdefault("ALLOWED_ORIGINS", "http://localhost:8000")

LATENCY = float(os.environ.get("FAKE_PROVIDER_LATENCY", "0"))


def _wait() -> None:
    if LATENCY:
        time.sleep(LATENCY)


def install_fakes() -> None:
    import selko.workers.email_ingestion as w

    def gmail_credentials(*_a, **_k):
        return object()

    def history(_service, cursor, *_a, **_k):
        _wait()
        return [], cursor

    def labels(_service):
        _wait()
        return [{"id": "INBOX", "name": "INBOX", "type": "system"}]

    def token(*_a, **_k):
        return "fake-token"

    def changes(_token, cursor, *_a, **_k):
        _wait()
        return [], cursor or "https://graph.example.test/delta?token=fresh"

    def folder_messages(*_a, **_k):
        _wait()
        return []

    fakes = {
        "get_gmail_credentials": gmail_credentials,
        "get_credentials": gmail_credentials,
        "build_service": lambda _c: object(),
        "list_labels": labels,
        "fetch_history_message_ids": history,
        "get_messages_metadata_batch": lambda _s, ids, **_k: {},
        "get_user_profile": lambda _s: {"historyId": "1"},
        "list_message_ids": lambda *_a, **_k: [],
        "get_access_token": token,
        "fetch_message_changes": changes,
        "fetch_folder_messages": folder_messages,
        "resolve_well_known_folder_ids": lambda *_a, **_k: {},
        "fetch_mail_folders": lambda *_a, **_k: [],
        "normalize_mail_folders": lambda folders: folders,
        "upsert_discovered_folders": lambda *_a, **_k: None,
    }
    for name, fake in fakes.items():
        if not hasattr(w, name):
            raise SystemExit(f"the worker no longer imports {name}; update the fakes")
        setattr(w, name, fake)


if __name__ == "__main__":
    import uvicorn

    install_fakes()
    uvicorn.run("selko.api.app:app", host="127.0.0.1", port=int(os.environ.get("PORT", "8000")), workers=1)
