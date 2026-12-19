import pytest

from incident_agent.incidents import incident_key

from .conftest import KEY


def test_key_matches_contract_example(event):
    assert incident_key(event) == KEY


def test_key_ignores_attempt_details(event):
    event.update(event_id="e2", timestamp="2026-12-16T10:00:00Z", release="b" * 40)
    event["tags"].update(run_id="second", request_id="r2")
    event["exception"]["values"][0]["value"] = "другой текст"
    event["exception"]["values"][0]["stacktrace"]["frames"][-1]["lineno"] = 99
    assert incident_key(event) == KEY


@pytest.mark.parametrize("field", ["route", "type", "filename", "function"])
def test_key_depends_on_place(event, field):
    exception = event["exception"]["values"][0]
    if field == "route":
        event["tags"]["route"] = "/api/cart"
    elif field == "type":
        exception["type"] = "TypeError"
    else:
        exception["stacktrace"]["frames"][-1][field] = "/app/src/other.ts"
    assert incident_key(event) != KEY


def test_key_skips_library_frames(event):
    frames = event["exception"]["values"][0]["stacktrace"]["frames"]
    frames.append({"filename": "/app/node_modules/x/src/y.js", "function": "y", "in_app": False})
    assert incident_key(event) == KEY


@pytest.mark.parametrize("exception", [None, {}, {"values": []}, {"values": ["text"]}])
def test_key_survives_damaged_exception(event, exception):
    event["exception"] = exception
    assert len(incident_key(event)) == 24
