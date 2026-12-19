import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from incident_agent.server import MAX_BODY_BYTES, Handler, check
from incident_agent.workflow import run
from incident_agent.workspace import var_dir

from .conftest import (
    CONFIG,
    EVENT,
    FILES,
    GOOD_MODEL,
    KEY,
    READ_EVENT,
    READ_SOURCE,
    make_report,
    reply,
    scripted,
)


def run_input(**changes):
    return {
        "repository": {"files": FILES},
        "event": EVENT,
        "model": GOOD_MODEL,
        "config": CONFIG,
        "phase": "investigate",
        **changes,
    }


def test_run_creates_one_issue_and_keeps_journal(fake_github, tmp_path):
    state_path = tmp_path / "state.json"
    value = run_input(github=fake_github.target(), statePath=str(state_path))
    first, second = run(value), run(value)

    assert first["stop"] == second["stop"] == "ISSUE_OPENED"
    assert first["mode"] == "mock"
    assert first["incidentKey"] == KEY
    assert first["publication"] == second["publication"]
    assert len(fake_github.issues) == 1

    state = json.loads(state_path.read_text())
    assert state["incidentKey"] == KEY
    assert state["stage"] == "ISSUE_OPENED"
    assert state["baseSha"] == first["baseSha"]
    assert state["publication"] == first["publication"]

    directory = var_dir() / "runs" / first["runId"]
    assert json.loads((directory / "result.json").read_text()) == first
    actions = [json.loads(line) for line in (directory / "journal.jsonl").open()]
    assert [entry["action"] for entry in actions] == [
        "start",
        "workspace",
        "model",
        "tool",
        "tool",
        "model",
        "report",
        "github",
        "github",
        "finish",
    ]


def test_run_without_github_and_dry_run(fake_github, tmp_path):
    assert run(run_input())["stop"] == "INVESTIGATED"
    state_path = tmp_path / "state.json"
    result = run(run_input(github=fake_github.target(), dryRun=True, statePath=str(state_path)))
    assert result["stop"] == "DRY_RUN"
    assert fake_github.requests == []
    assert not state_path.exists()


@pytest.mark.parametrize(
    ("model", "stop"),
    [
        (scripted(reply(READ_EVENT)), "TURN_BUDGET"),
        (scripted(reply()), "EMPTY_MODEL_REPLY"),
        (
            scripted(reply(READ_EVENT, READ_SOURCE), reply(report=make_report(title=""))),
            "TURN_BUDGET",
        ),
    ],
)
def test_failed_investigation_writes_nothing(fake_github, model, stop):
    result = run(run_input(model=model, github=fake_github.target()))
    assert result["stop"] == stop
    assert fake_github.requests == []


@pytest.mark.parametrize(
    ("changes", "stop"),
    [
        ({"repository": {"files": FILES, "ref": "a" * 40}}, "SOURCE_REF_MISMATCH"),
        ({"github": {"repository": "hexlet-components/incident-lab"}}, "GITHUB_TARGET_DENIED"),
        ({"github": {"repository": "student/incident-lab"}}, "GITHUB_TOKEN_REQUIRED"),
        ({"event": {**EVENT, "tags": {"route": "/api/other"}}}, "UNSUPPORTED_ROUTE"),
        ({"model": {"provider": "openai", "id": "any"}}, "MODEL_KEY_REQUIRED"),
    ],
)
def test_refusals_happen_before_model(changes, stop):
    result = run(run_input(**changes))
    assert result["stop"] == stop
    assert "error" not in result
    assert "investigation" not in result


def test_state_of_another_incident_is_not_overwritten(fake_github, tmp_path):
    state_path = tmp_path / "state.json"
    value = run_input(github=fake_github.target(), statePath=str(state_path))
    run(value)
    before = state_path.read_text()
    other = run({**value, "event": {**EVENT, "release": "c" * 40}})
    assert other["stop"] == "STATE_INPUT_MISMATCH"
    assert state_path.read_text() == before


def test_secrets_do_not_leak_to_files_or_issue(fake_github, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "bait-token")
    monkeypatch.setenv("OPENAI_API_KEY", "bait-key")
    run(run_input(github=fake_github.target(), statePath=str(tmp_path / "state.json")))
    written = [path.read_text() for path in tmp_path.rglob("*") if path.is_file()]
    assert len(written) >= 3
    assert "bait-" not in "".join(written)
    assert "bait-" not in str(fake_github.requests)


def test_check_operations(fake_github):
    stage = {"repository": {"files": FILES}, "event": EVENT, "config": CONFIG}
    tools = check({"operation": "tools", **stage, "calls": [READ_EVENT, READ_SOURCE]})
    assert [item["ok"] for item in tools["results"]] == [True, True]
    assert tools["changedFiles"] == {}
    assert len(tools["baseSha"]) == 40

    investigated = check({"operation": "investigate", **stage, "model": GOOD_MODEL})
    assert investigated["stop"] == "COMPLETE"
    # Идентификаторы из tools обязаны совпасть с тем, что получит модель.
    assert [item["id"] for item in investigated["evidence"]] == [
        item["evidence"][0]["id"] for item in tools["results"]
    ]

    published = check(
        {
            "operation": "publish_issue",
            "report": investigated["report"],
            "evidence": investigated["evidence"],
            "incidentKey": KEY,
            "github": fake_github.target(),
        }
    )
    assert published["issueNumber"] == 1

    result = check({"operation": "run", "input": run_input(github=fake_github.target())})
    assert result["publication"] == published


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ([], "UNKNOWN_OPERATION"),
        ({"operation": "nope"}, "UNKNOWN_OPERATION"),
        ({"operation": ["run"]}, "UNKNOWN_OPERATION"),
        ({"operation": "ingest", "events": ""}, "OPERATION_NOT_IMPLEMENTED"),
        ({"operation": "run"}, "INVALID_INPUT"),
        ({"operation": "run", "input": run_input(phase="repair")}, "PHASE_NOT_IMPLEMENTED"),
        ({"operation": "run", "input": run_input(event={"event_id": "e"})}, "INVALID_INPUT"),
    ],
)
def test_check_refusals(body, code):
    assert check(body)["error"] == code


def test_http_adapter():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        connection.request(method, path, body)
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    try:
        assert request("GET", "/health") == (200, {"status": "ok"})
        assert request("POST", "/check", "{") == (400, {"error": "INVALID_JSON"})
        assert request("POST", "/check", b"x" * (MAX_BODY_BYTES + 1)) == (
            200,
            {"error": "INPUT_LIMIT"},
        )
        status, body = request("POST", "/check", json.dumps({"operation": "nope"}))
        assert (status, body) == (200, {"error": "UNKNOWN_OPERATION"})
    finally:
        server.shutdown()
        server.server_close()
