"""The OAuth scopes Selko asks for, pinned as literals.

Comparing a request against the constant it was built from cannot fail; these
compare against the values the privacy policy and the Google review promise.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from selko.config import Config
from selko.db import runtime
from selko.services import integrations, outlook

GMAIL = {"https://www.googleapis.com/auth/gmail.readonly"}
CALENDAR = {"https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/calendar.events"}


# Validates: SEL-461
def test_the_google_scope_sets_are_these_literals():
    assert set(integrations.GMAIL_SCOPES) == GMAIL
    assert set(integrations.CALENDAR_SCOPES) == CALENDAR


# Validates: SEL-730
def test_a_google_connect_requests_exactly_read_only_gmail_and_calendar(db, factory):
    runtime.use_database(db)
    try:
        config = Config(environment="development", google_client_id="id", google_client_secret="secret")
        result = integrations.initiate_oauth_flow(
            config=config, provider="google", user_id=factory.user(),
            redirect_uri="http://localhost:8000/integrations/google/callback",
        )
    finally:
        runtime.use_database(None)

    requested = set(parse_qs(urlsplit(result["auth_url"]).query)["scope"][0].split())
    assert requested == GMAIL | CALENDAR


# Validates: SEL-731
def test_an_outlook_connect_requests_mail_read_user_read_and_calendar():
    app = MagicMock()
    app.get_authorization_request_url.return_value = "https://login.example.test/authorize"
    with patch.object(outlook, "_msal_app", return_value=app):
        outlook.build_auth_url(Config(environment="development"), "state", "http://localhost/cb")

    assert app.get_authorization_request_url.call_args.kwargs["scopes"] == [
        "Mail.Read", "User.Read", "Calendars.ReadWrite",
    ]
    # A refresh asks only for what the stored grant holds.
    assert outlook.refresh_scopes(["Mail.Read", "User.Read"]) == ["Mail.Read", "User.Read"]
    assert outlook.refresh_scopes(["Mail.Read", "User.Read", "Calendars.ReadWrite"]) == [
        "Mail.Read", "User.Read", "Calendars.ReadWrite",
    ]
