"""Живой провайдер на локальной заглушке Responses API: формат запроса и учёт обращений."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from incident_agent.workflow import run

from .conftest import CONFIG, EVENT, FILES, make_report


def message(report):
    text = {"type": "output_text", "text": json.dumps(report), "annotations": []}
    return {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [text],
    }


def function_call(identifier, name, arguments):
    return {
        "id": f"fc_{identifier}",
        "type": "function_call",
        "call_id": identifier,
        "name": name,
        "arguments": json.dumps(arguments),
        "status": "completed",
    }


TURNS = [
    [
        function_call("a", "read_event", {}),
        function_call("b", "read_file", {"path": "src/search.ts", "from": None, "to": None}),
    ],
    [message({**make_report(), "decision": None})],
]


@pytest.fixture
def openai_api(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        status = 200

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            output = TURNS[min(len(seen), len(TURNS) - 1)]
            seen.append(body)
            answer = {
                "id": f"resp_{len(seen)}",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": body["model"],
                "output": output,
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 10,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 110,
                },
            }
            if Handler.status != 200:
                answer = {"error": {"message": "Incorrect API key provided: bait-key"}}
            payload = json.dumps(answer).encode()
            self.send_response(Handler.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "bait-key")
    yield seen, Handler
    server.shutdown()
    server.server_close()


VALUE = {
    "repository": {"files": FILES},
    "event": EVENT,
    "model": {"provider": "openai", "id": "test-model"},
    "config": CONFIG,
    "phase": "investigate",
}


def test_live_provider_passes_strict_schema_and_tools(openai_api):
    seen, _ = openai_api
    result = run(VALUE)
    assert (result["mode"], result["stop"]) == ("live", "INVESTIGATED")
    assert result["investigation"]["report"] == make_report()
    assert result["investigation"]["inputTokens"] == 200

    names = {tool["name"] for tool in seen[0]["tools"]}
    assert names == {"read_event", "list_files", "read_file"}
    assert all(tool["strict"] for tool in seen[0]["tools"])
    output_format = seen[0]["text"]["format"]
    assert output_format["strict"] is True
    schema = output_format["schema"]
    assert set(schema["required"]) == set(schema["properties"])
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize("status", [401, 500])
def test_provider_error_is_not_retried_and_hides_key(openai_api, status):
    seen, handler = openai_api
    handler.status = status
    result = run(VALUE)
    assert result["stop"] == "MODEL_ERROR"
    assert str(status) in result["investigation"]["detail"]
    assert len(seen) == 1
    assert "bait" not in json.dumps(result)
