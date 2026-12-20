import copy

import pytest

from incident_agent import github

from .fake_github import FakeGitHub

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


@pytest.fixture
def fake_github(tmp_path_factory):
    fake = FakeGitHub(tmp_path_factory.mktemp("github") / "app.git")
    yield fake
    fake.close()
