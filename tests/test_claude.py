"""Провайдер Anthropic на локальной заглушке Messages API."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from incident_agent.workflow import run

from .conftest import CONFIG, EVENT, FILES, make_report

THINKING = {"type": "thinking", "thinking": "", "signature": "signed-by-claude"}


def tool_use(identifier, name, arguments):
    return {"type": "tool_use", "id": identifier, "name": name, "input": arguments}


def text(report):
    return {"type": "text", "text": json.dumps(report)}


READ = (
    "tool_use",
    [
        THINKING,
        {"type": "text", "text": "Читаю данные."},
        tool_use("a", "read_event", {}),
        tool_use("b", "read_file", {"path": "src/search.ts", "from": None, "to": None}),
        tool_use("c", "read_file", {"path": "secret.txt", "from": None, "to": None}),
    ],
)
BAD_REPORT = ("end_turn", [THINKING, text(make_report(title=""))])
GOOD_REPORT = ("end_turn", [THINKING, text({**make_report(), "decision": None})])


class FakeClaude:
    def __init__(self):
        self.turns = []
        self.status = 200
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                fake.requests.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                number = len(fake.requests)
                if fake.status == 200:
                    stop_reason, content = fake.turns[min(number, len(fake.turns)) - 1]
                    answer = {
                        "id": f"msg_{number}",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-opus-5-5",
                        "content": content,
                        "stop_reason": stop_reason,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 20,
                            "cache_read_input_tokens": 70,
                            "output_tokens": 5,
                        },
                    }
                else:
                    error = {"type": "some_error", "message": "invalid key: bait-key"}
                    answer = {"type": "error", "error": error}
                payload = json.dumps(answer).encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{fake.server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bait-key")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


VALUE = {
    "repository": {"files": FILES},
    "event": EVENT,
    "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
    "config": CONFIG,
    "phase": "investigate",
}


def test_tool_loop_and_report(claude):
    claude.turns = [READ, GOOD_REPORT]
    result = run(VALUE)
    stage = result["investigation"]
    assert (result["mode"], result["model"]) == ("live", "claude-opus-5-5")
    assert result["stop"] == "INVESTIGATED"
    assert stage["report"] == make_report()
    assert (stage["turns"], stage["calls"]) == (2, 3)
    # Токены из кеша тоже вошли в запрос, терять их в учёте нельзя.
    assert (stage["inputTokens"], stage["outputTokens"]) == (200, 10)

    first, second = claude.requests
    assert {tool["name"] for tool in first["tools"]} == {"read_event", "list_files", "read_file"}
    assert all(tool["strict"] for tool in first["tools"])
    schema = first["output_config"]["format"]["schema"]
    assert set(schema["required"]) == set(schema["properties"])
    # Опущенные поля: на новых моделях они приводят к ошибке 400.
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & set(first)

    _, assistant, results = second["messages"]
    assert assistant == {"role": "assistant", "content": READ[1]}
    assert [item["tool_use_id"] for item in results["content"]] == ["a", "b", "c"]
    assert [item["is_error"] for item in results["content"]] == [False, False, True]


def test_history_is_only_appended_after_rejection(claude):
    claude.turns = [READ, BAD_REPORT, GOOD_REPORT]
    result = run(VALUE)
    assert result["stop"] == "INVESTIGATED"
    assert result["investigation"]["validationErrors"] == ["INVALID_REPORT"]
    second, third = claude.requests[1]["messages"], claude.requests[2]["messages"]
    assert third[: len(second)] == second
    assert third[-2] == {"role": "assistant", "content": BAD_REPORT[1]}
    assert "INVALID_REPORT" in third[-1]["content"]


def test_looping_claude_stops_by_budget(claude):
    claude.turns = [
        ("tool_use", [tool_use(f"call-{turn}", "read_event", {})]) for turn in range(10)
    ]
    result = run(VALUE)
    assert result["stop"] == "TURN_BUDGET"
    assert len(claude.requests) == CONFIG["maxTurns"]


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_incomplete_answer_is_not_a_report(claude, reason):
    claude.turns = [READ, (reason, GOOD_REPORT[1])]
    result = run(VALUE)
    assert result["stop"] == "MODEL_ERROR"
    assert result["investigation"]["report"] is None
    assert reason in result["investigation"]["detail"]


def test_empty_answer_stops(claude):
    claude.turns = [("end_turn", [THINKING])]
    assert run(VALUE)["stop"] == "EMPTY_MODEL_REPLY"


@pytest.mark.parametrize("status", [401, 529])
def test_api_error_is_not_retried_and_hides_key(claude, status):
    claude.status = status
    result = run(VALUE)
    assert result["stop"] == "MODEL_ERROR"
    assert str(status) in result["investigation"]["detail"]
    assert len(claude.requests) == 1
    assert "bait" not in json.dumps(result)


def test_key_is_required(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "another-provider")
    result = run(VALUE)
    assert (result["stop"], result["detail"]) == ("MODEL_KEY_REQUIRED", "set ANTHROPIC_API_KEY")
