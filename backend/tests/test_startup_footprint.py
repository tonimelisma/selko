"""What the server loads at startup is what every deployment pays for in memory.

The heavy client libraries load on first use instead: the Google stack
(~20 MiB), PyMuPDF (~27 MiB) and the LLM SDKs (anthropic ~18, openai ~22,
google-genai ~40 MiB). An Outlook-only deployment that has not yet seen a PDF
never pays for most of them. Measured in the image on 2026-11-26.

Startup time is the other cost: every module is a few random reads, and on a
cold disk serving 20 random reads a second the 932 modules of 2026-11-29 took
93-96 s of a 105 s start (#25). msal (with requests and urllib3, ~70 modules)
and icalendar (with dateutil, ~90) load on the first Outlook sign-in or token
refresh and the first ICS attachment, after the server answers /health.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

DEFERRED = (
    "google.oauth2.credentials",
    "google.auth.transport.requests",
    "googleapiclient.discovery",
    "google_auth_oauthlib.flow",
    "fitz",
    "pymupdf",
    "anthropic",
    "openai",
    "google.genai",
    "msal",
    "requests",
    "icalendar",
    "dateutil",
)


# Validates: SEL-631
@pytest.mark.parametrize("modules", [
    "selko.api.app",
    # What the lifespan imports in production (background processing on).
    "selko.api.app, selko.workers.ingestion_runtime",
])
def test_starting_the_app_loads_none_of_the_heavy_clients(modules):
    script = (
        f"import json, sys, {modules}\n"
        f"print(json.dumps([m for m in {DEFERRED!r} if m in sys.modules]))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True,
        # Key Vault off, as for the whole suite: with a credential (the
        # Azure CLI on PATH, as on CI's runners; a certificate in production) the
        # Azure SDK loads at startup by design, msal and requests with it.
        # This guard measures what Selko's own modules import.
        env={"SELKO_JWT_SECRET": "k" * 64, "LLM_FALLBACK_PROVIDER": "none",
             "SELKO_KEYVAULT_AUTH": "off", "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    loaded = json.loads(result.stdout.strip().splitlines()[-1])
    assert loaded == [], f"imported at startup: {loaded}"


# Validates: SEL-631
def test_the_deferred_google_names_still_work():
    """The names tests patch stay in place, and calling them imports the real thing."""
    from selko.services import calendars, integrations

    assert callable(calendars.build)
    assert callable(integrations.Flow.from_client_config)
    from google_auth_oauthlib.flow import Flow

    flow = integrations.Flow.from_client_config(
        {"web": {"client_id": "x", "client_secret": "y", "auth_uri": "https://a.test/auth",
                 "token_uri": "https://a.test/token", "redirect_uris": ["https://a.test/cb"]}},
        scopes=["openid"], redirect_uri="https://a.test/cb",
    )
    assert isinstance(flow, Flow)
