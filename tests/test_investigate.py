import asyncio
import json

import pytest

from incident_agent.contracts import Config, ModelConfig, Repository, parse
from incident_agent.incidents import incident_key
from incident_agent.investigate import investigate
from incident_agent.models import ScriptedModel, create_model
from incident_agent.tools import ToolBox
from incident_agent.workspace import open_workspace

from .conftest import (
    CONFIG,
    FILES,
    GOOD_MODEL,
    KEY,
    READ_EVENT,
    READ_SOURCE,
    call,
    make_report,
    reply,
    scripted,
)


def run_stage(event, model, **config):
    settings = parse(Config, {**CONFIG, **config})
    with open_workspace(Repository(files=FILES), event) as workspace:
        box = ToolBox(workspace, event, settings.output_bytes)
        if isinstance(model, dict):
            model = create_model(parse(ModelConfig, model), settings)
        return investigate(box, model, settings)


def test_accepts_grounded_report(event):
    result = run_stage(event, GOOD_MODEL)
    assert result["stop"] == "COMPLETE"
    assert result["report"] == make_report()
    assert result["validationErrors"] == []
    assert [entry["name"] for entry in result["trace"]] == ["read_event", "read_file"]
    assert [item["kind"] for item in result["evidence"]] == ["event", "source"]
    assert (result["turns"], result["calls"]) == (2, 2)
    assert result["inputTokens"] is None
    assert result["costUsd"] is None


def test_known_tokens_are_summed(event):
    result = run_stage(
        event,
        scripted(
            reply(READ_EVENT, READ_SOURCE, inputTokens=10, outputTokens=2),
            reply(report=make_report(), inputTokens=20, outputTokens=3),
        ),
    )
    assert (result["inputTokens"], result["outputTokens"]) == (30, 5)


BROKEN = make_report(
    title="", facts=[{"claim": "", "refs": ["source:invented"]}], incidentKey="other"
)


@pytest.mark.parametrize(
    ("report", "code"),
    [
        (BROKEN, "INVALID_REPORT"),
        ("not an object", "INVALID_REPORT"),
        ({"title": "only"}, "INVALID_REPORT"),
        (make_report(incidentKey="other"), "INVALID_REPORT"),
        (make_report(title="   "), "INVALID_REPORT"),
        (make_report(title="x" * 201), "INVALID_REPORT"),
        (make_report(decision="ignore"), "INVALID_REPORT"),
        (make_report(facts=[{"claim": "a", "refs": "event:e1"}]), "INVALID_REPORT"),
        *(
            (
                make_report(hypotheses=[{"claim": "a", "refs": ["event:e1"], "check": check}]),
                "INVALID_REPORT",
            )
            for check in ("", "1", " - ")
        ),
        (make_report(facts=[{"claim": " ", "refs": ["event:e1"]}]), "UNKNOWN_EVIDENCE"),
        (make_report(facts=[{"claim": "a", "refs": []}]), "UNKNOWN_EVIDENCE"),
        (make_report(facts=[{"claim": "a", "refs": ["event:e2"]}]), "UNKNOWN_EVIDENCE"),
        (
            make_report(hypotheses=[{"claim": "a", "refs": ["source:x"], "check": "b"}]),
            "UNKNOWN_EVIDENCE",
        ),
        (make_report(facts=[]), "EVENT_EVIDENCE_REQUIRED"),
    ],
)
def test_rejected_report_is_returned_to_model(event, report, code):
    result = run_stage(
        event,
        scripted(reply(READ_EVENT, READ_SOURCE), reply(report=report), reply(report=make_report())),
    )
    assert result["validationErrors"] == [code]
    assert result["stop"] == "COMPLETE"
    assert result["report"] == make_report()


def test_source_must_be_read(event):
    result = run_stage(
        event,
        scripted(
            reply(READ_EVENT),
            reply(report=make_report()),
            reply(READ_SOURCE),
            reply(report=make_report()),
        ),
    )
    assert result["validationErrors"] == ["SOURCE_EVIDENCE_REQUIRED"]
    assert result["stop"] == "COMPLETE"


def test_event_reference_without_reading_is_unknown(event):
    result = run_stage(event, scripted(reply(report=make_report())), maxTurns=2)
    assert result["validationErrors"] == ["UNKNOWN_EVIDENCE", "UNKNOWN_EVIDENCE"]
    assert (result["stop"], result["report"]) == ("TURN_BUDGET", None)


@pytest.mark.parametrize(
    ("limits", "stop", "calls"),
    [
        ({"maxTurns": 3}, "TURN_BUDGET", 3),
        ({"maxToolCalls": 2}, "TOOL_BUDGET", 2),
        ({"maxToolCalls": 0}, "TOOL_BUDGET", 0),
        ({"maxModelCalls": 4}, "MODEL_BUDGET", 4),
    ],
)
def test_looping_model_stops(event, limits, stop, calls):
    result = run_stage(event, scripted(reply(READ_EVENT)), **limits)
    assert result["stop"] == stop
    assert result["report"] is None
    # Инструмент исполнялся на каждом ходу, а не один раз с повтором прежнего ответа.
    assert len(result["trace"]) == result["calls"] == calls


def test_tool_budget_cuts_one_large_batch(event):
    result = run_stage(event, scripted(reply(*[READ_EVENT] * 5)), maxToolCalls=2)
    assert result["stop"] == "TOOL_BUDGET"
    assert len(result["trace"]) == 2


def test_report_is_accepted_at_exact_budget(event):
    result = run_stage(event, GOOD_MODEL, maxTurns=2, maxToolCalls=2, maxModelCalls=2)
    assert result["stop"] == "COMPLETE"


def test_slow_model_stops_by_time(event):
    class SlowModel(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            await asyncio.sleep(30)

    result = run_stage(event, SlowModel([]), timeoutMs=50)
    assert result["stop"] == "TIME_BUDGET"


def test_empty_reply_stops(event):
    result = run_stage(event, scripted(reply()))
    assert (result["stop"], result["turns"]) == ("EMPTY_MODEL_REPLY", 1)


def test_unavailable_tool_is_refused_and_traced(event):
    write = call("write_file", {"path": "src/search.ts", "content": "x"})
    result = run_stage(
        event, scripted(reply(write), reply(READ_EVENT, READ_SOURCE), reply(report=make_report()))
    )
    assert result["trace"][0] == {
        "name": "write_file",
        "args": write["arguments"],
        "result": {"ok": False, "error": "TOOL_DENIED"},
    }
    assert result["calls"] == 3
    assert result["stop"] == "COMPLETE"


def test_output_limit_leaves_no_evidence(event):
    result = run_stage(event, scripted(reply(READ_EVENT)), outputBytes=100, maxTurns=1)
    assert result["evidence"] == []
    assert result["trace"][0]["result"]["truncated"] is True


def test_model_input_has_task_but_no_secrets(event, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "bait-token")
    monkeypatch.setenv("OPENAI_API_KEY", "bait-key")
    seen = []

    class SpyModel(ScriptedModel):
        async def get_response(self, system_instructions, input, *args, **kwargs):
            seen.append(json.dumps([system_instructions, input], ensure_ascii=False, default=str))
            return await super().get_response()

    model = SpyModel(parse(ModelConfig, GOOD_MODEL).replies)
    assert run_stage(event, model)["stop"] == "COMPLETE"
    assert KEY in seen[0]
    assert incident_key(event) == KEY
    # Событие приходит модели только через инструмент.
    assert "Missing required search parameter q" not in seen[0]
    assert "Missing required search parameter q" in seen[1]
    assert "bait" not in "".join(seen)
