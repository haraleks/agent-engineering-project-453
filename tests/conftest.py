import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from incident_agent import github

RELEASE = "6968c2cd34e4de101a3caa9693fa915942ee63bc"
KEY = "49f826090fbbb527d9218cc6"
CONFIG = {"maxTurns": 6, "maxToolCalls": 10, "maxModelCalls": 10}

EVENT = {
    "event_id": "e1",
    "timestamp": 1793000000,
    "release": RELEASE,
    "environment": "lab",
    "tags": {"route": "/api/search", "run_id": "first-run", "request_id": "r1"},
    "request": {"query_string": "query=%D0%9A", "headers": {"host": "private-host"}},
    "exception": {
        "values": [
            {
                "type": "Error",
                "value": "Missing required search parameter q",
                "stacktrace": {
                    "frames": [
                        {
                            "filename": "/app/src/server.ts",
                            "function": "handle",
                            "lineno": 40,
                            "in_app": True,
                        },
                        {
                            "filename": "/app/src/search.ts",
                            "function": "searchProducts",
                            "lineno": 7,
                            "in_app": True,
                        },
                    ]
                },
            }
        ]
    },
}

FILES = {
    "public/api.js": "export const searchUrl = (term) => `/api/search?query=${term}`;\n",
    "src/search.ts": 'const query = params.get("q");\nif (query === null) throw new Error();\n',
    "src/long.ts": "".join(f"line {number}\n" for number in range(1, 201)),
    "package.json": "{}\n",
    "secret.txt": "nope\n",
}


@pytest.fixture(autouse=True)
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_VAR_DIR", str(tmp_path / "var"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(github, "LOOKUP_DELAYS", (0.0, 0.0))


@pytest.fixture
def event():
    return copy.deepcopy(EVENT)


def call(name, arguments=None, identifier="call"):
    return {"id": identifier, "name": name, "arguments": arguments or {}}


READ_EVENT = call("read_event")
READ_SOURCE = call("read_file", {"path": "src/search.ts", "from": 1, "to": 2})


def make_report(**changes):
    return {
        "incidentKey": KEY,
        "title": "Поиск не передаёт параметр q",
        "facts": [{"claim": "Запрос завершился исключением.", "refs": ["event:e1"]}],
        "hypotheses": [],
        "questions": [],
        "action": "Согласовать имя параметра.",
        **changes,
    }


def reply(*calls, report=None, **tokens):
    return {"calls": list(calls), "report": report, "inputTokens": None, **tokens}


def scripted(*replies):
    return {"provider": "scripted", "replies": list(replies)}


GOOD_MODEL = scripted(reply(READ_EVENT, READ_SOURCE), reply(report=make_report()))


class FakeGitHub:
    """Хранит issue в памяти. `lose_response` выполняет запись, но отвечает 502."""

    def __init__(self):
        self.issues = []
        self.requests = []
        self.lose_response = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, value):
                payload = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _record(self, body=None):
                fake.requests.append(
                    {"method": self.command, "headers": dict(self.headers), "body": body}
                )

            def do_GET(self):
                self._record()
                query = parse_qs(urlsplit(self.path).query)
                size, page = int(query["per_page"][0]), int(query["page"][0])
                self._send(200, fake.issues[(page - 1) * size : page * size])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self._record(body)
                issue = fake.add(**body)
                if fake.lose_response:
                    fake.lose_response = False
                    self._send(502, {})
                else:
                    self._send(201, issue)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, title="", body="", **extra):
        number = len(self.issues) + 1
        url = f"https://github.com/student/incident-lab/issues/{number}"
        issue = {"number": number, "html_url": url, "title": title, "body": body, "state": "open"}
        self.issues.append({**issue, **extra})
        return self.issues[-1]

    def writes(self):
        return [request for request in self.requests if request["method"] == "POST"]

    def target(self):
        return {"repository": "student/incident-lab", "apiBase": self.url}


@pytest.fixture
def fake_github():
    fake = FakeGitHub()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()
