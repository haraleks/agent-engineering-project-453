import copy
import json
import sys

import pytest

from incident_agent.cli import main
from incident_agent.incidents import incident_key, ingest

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


def variant(event, event_id, run_id="first-run", **changes):
    result = {**copy.deepcopy(event), "event_id": event_id, **changes}
    result["tags"]["run_id"] = run_id
    return result


def jsonl(*events):
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events)


def ids(result):
    return [[event["event_id"] for event in item["events"]] for item in result["incidents"]]


def test_ingest_matches_contract_example(event):
    assert ingest(jsonl(event)) == {
        "incidents": [
            {
                "key": KEY,
                "route": "/api/search",
                "type": "Error",
                "message": "Missing required search parameter q",
                "events": [event],
            }
        ],
        "rejected": [],
    }


def test_ingest_groups_by_place_and_counts_event_once(event):
    other = variant(event, "e3")
    other["exception"]["values"][0]["stacktrace"]["frames"][-1]["function"] = "another"
    repeated = variant(event, "e2", run_id="second", release="b" * 40)
    result = ingest(jsonl(event, repeated, event, other, repeated))
    assert ids(result) == [["e1", "e2"], ["e3"]]
    assert result["incidents"][0]["key"] == KEY != result["incidents"][1]["key"]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({}, [["e1", "e2", "e3"]]),
        ({"run_id": "first-run"}, [["e1", "e3"]]),
        ({"release": "b" * 40}, [["e2", "e3"]]),
        ({"run_id": "first-run", "release": "b" * 40}, [["e3"]]),
        ({"run_id": "missing"}, []),
    ],
)
def test_ingest_filters(event, filters, expected):
    second = variant(event, "e2", run_id="second", release="b" * 40)
    third = variant(event, "e3", release="b" * 40)
    assert ids(ingest(jsonl(event, second, third), **filters)) == expected


def test_ingest_keeps_events_around_damaged_lines(event):
    lines = [
        jsonl(event),
        "",
        jsonl(event)[:40],
        "[]",
        '{"event_id": "x"}',
        jsonl(event).replace("1793000000", "NaN"),
        jsonl(event).replace("parameter q", "parameter \udcff"),
        "[" * 200_000,
        # U+2028 допустим внутри строки JSON и не разрывает событие.
        jsonl(variant(event, "e2", note="a\u2028b")) + "\r",
    ]
    result = ingest("\n".join(lines))
    assert ids(result) == [["e1", "e2"]]
    assert [(item["line"], item["error"]) for item in result["rejected"]] == [
        (3, "INVALID_JSON"),
        (4, "INVALID_EVENT"),
        (5, "INVALID_EVENT"),
        (6, "INVALID_JSON"),
        (7, "INVALID_JSON"),
        (8, "INVALID_JSON"),
    ]


def test_ingest_command_prints_summary(event, tmp_path, monkeypatch, capsys):
    path = tmp_path / "events.jsonl"
    second = jsonl(variant(event, "e2", run_id="second"))
    path.write_bytes(jsonl(event).encode() + b"\n\xff\n" + second.encode())
    arguments = ["ingest", "--events", str(path), "--run-id", "second"]
    monkeypatch.setattr(sys, "argv", ["incident-agent", *arguments])
    main()
    result = json.loads(capsys.readouterr().out)
    assert [(item["key"], item["events"]) for item in result["incidents"]] == [(KEY, ["e2"])]
    assert result["rejected"] == [{"line": 2, "error": "INVALID_JSON"}]
