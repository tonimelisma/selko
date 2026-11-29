from selko.services.event_identity import (
    build_hints,
    canonical_ical_uid,
    canonical_join_url,
    canonical_management_url,
    canonical_provider_thread,
)
from selko.services.events import CandidateWindow, _identity_key, _identity_match


# Validates: SEL-139
def test_ical_uid_is_authoritative_and_content_free():
    hint = canonical_ical_uid("  Meeting-42@Example.COM ", "2026-09-13T10:00:00Z")
    assert hint is not None
    assert hint.kind == "ical_uid"
    assert hint.strength == "authoritative"
    assert len(hint.value_hash) == 64
    assert "Meeting-42" not in str(hint.as_payload())


# Validates: SEL-140
def test_provider_thread_is_namespaced_by_provider():
    assert canonical_provider_thread("gmail", "thread-1") != canonical_provider_thread(
        "outlook", "thread-1"
    )


# Validates: SEL-140
def test_join_url_removes_tracking_and_fragment_but_preserves_identity():
    first = canonical_join_url("HTTPS://Meet.Example/room/?utm_source=x&room=abc#details")
    second = canonical_join_url("https://meet.example/room?room=abc")
    assert first == second


# Validates: SEL-140
def test_management_url_preserves_opaque_query_identity():
    first = canonical_management_url("https://portal.example/manage?token=a")
    second = canonical_management_url("https://portal.example/manage?token=b")
    assert first != second


# Validates: SEL-140
def test_single_supporting_signal_is_not_promoted_to_authoritative():
    hints = build_hints(
        provider="gmail",
        thread_id="thread-1",
        event_values=("https://meet.example/room",),
    )
    assert {hint.kind for hint in hints} == {"provider_thread", "join_url"}
    assert all(hint.strength == "supporting" for hint in hints)


# Validates: SEL-149
def test_permanent_room_supporting_hint_cannot_merge_distinct_slots():
    hint = canonical_join_url("https://meet.example/permanent-room")
    assert hint is not None
    candidate = {
        "id": "event-a",
        "updated_at": "2026-08-12T10:00:00+00:00",
        "title": "Earlier meeting",
        "start_datetime": "2026-09-13T10:00:00+00:00",
        "end_datetime": "2026-09-13T11:00:00+00:00",
    }
    window = CandidateWindow("2026-09-13T00:00:00Z", "2026-09-14T00:00:00Z", "empty")
    result = _identity_match(
        {_identity_key(hint): [{"event_id": "event-a"}]},
        {"event-a": candidate},
        [hint],
        {
            "start_datetime": "2026-09-14T10:00:00+00:00",
            "end_datetime": "2026-09-14T11:00:00+00:00",
        },
        window,
    )
    assert result is None


# Validates: SEL-148
def test_authoritative_stale_sequence_is_audited_noop():
    hint = canonical_ical_uid("uid@example", "2026-09-13T10:00:00Z")
    assert hint is not None
    hint = type(hint)(**{**hint.__dict__, "sequence": 1, "dtstamp": "2026-09-12T10:00:00Z"})
    event = {
        "id": "event-a",
        "updated_at": "2026-08-12T10:00:00+00:00",
        "title": "Current meeting",
        "start_datetime": "2026-09-13T10:00:00+00:00",
        "end_datetime": "2026-09-13T11:00:00+00:00",
    }
    result = _identity_match(
        {_identity_key(hint): [{"event_id": "event-a", "sequence": 2, "dtstamp": "2026-09-12T10:00:00Z"}]},
        {"event-a": event},
        [hint],
        event,
        CandidateWindow("2026-09-13T00:00:00Z", "2026-09-14T00:00:00Z", "empty"),
    )
    assert result is not None
    assert result.stale_authoritative is True


# Validates: SEL-062, SEL-063, SEL-139
def test_a_mixed_case_uid_hashes_the_same_from_an_invite_and_from_the_calendar():
    """Outlook's UIDs are upper-case hex; Google Calendar and other clients may
    return the same UID in another case. Both capture paths and the mirror must
    produce one hash, or the UID rung and the "already on the calendar" skip
    never match."""
    from selko.services.event_identity import hints_from_calendar_event
    from selko.services.ics_parser import parse_calendar_components
    from selko.services.outlook import _outlook_calendar_component

    uid = "040000008200E00074C5B7101A82E0080000000080F1A2B3C4D5E6F7"
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
        f"UID: {uid} \r\nDTSTART:20300101T100000Z\r\nDTEND:20300101T110000Z\r\n"
        "SUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()
    from_ics = parse_calendar_components([ics])[0]["uid_hash"]
    from_outlook = _outlook_calendar_component({"meetingMessageType": "meetingRequest", "iCalUId": uid})["uid_hash"]
    mirrored = [h for h in hints_from_calendar_event({"iCalUID": uid.lower()}) if h.kind == "ical_uid"][0]

    assert from_ics == from_outlook == mirrored.value_hash
