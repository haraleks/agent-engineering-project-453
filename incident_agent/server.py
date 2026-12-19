"""HTTP-адаптер автопроверки. Своей логики не содержит, вызывает рабочие функции агента."""

import json
import os
import sys
import traceback
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

from pydantic import Field

from .contracts import (
    Config,
    Contract,
    GitHubTarget,
    ModelConfig,
    Refusal,
    Repository,
    ScriptedCall,
    parse,
    parse_event,
)
from .github import publish_issue
from .incidents import ingest
from .investigate import investigate
from .journal import Journal
from .models import create_model, mode_of
from .tools import REPAIR_TOOLS, ToolBox
from .workflow import run
from .workspace import open_workspace

MAX_BODY_BYTES = 4 * 1024 * 1024


class StageInput(Contract):
    repository: Repository
    event: dict[str, Any]
    config: Config = Field(default_factory=Config)


class ToolsInput(StageInput):
    calls: list[ScriptedCall]


class InvestigateInput(StageInput):
    model: ModelConfig


class IngestFilters(Contract):
    run_id: str | None = None
    release: str | None = None


class IngestInput(Contract):
    events: str
    filters: IngestFilters | None = None


class EvidenceItem(Contract):
    id: str
    kind: str
    value: Any = None


class PublishInput(Contract):
    report: Any
    evidence: list[EvidenceItem]
    incident_key: str
    github: GitHubTarget


def _ingest(body: dict[str, Any]) -> dict[str, Any]:
    request = parse(IngestInput, body)
    filters = request.filters or IngestFilters()
    return ingest(request.events, filters.run_id, filters.release)


def _tools(body: dict[str, Any]) -> dict[str, Any]:
    request = parse(ToolsInput, body)
    parse_event(request.event)
    with open_workspace(request.repository, request.event) as workspace:
        output_bytes = request.config.output_bytes
        box = ToolBox(workspace, request.event, output_bytes, definitions=REPAIR_TOOLS)
        results = [box.call(call.name, call.arguments) for call in request.calls]
        changed = workspace.changed_files()
        return {"results": results, "changedFiles": changed, "baseSha": workspace.base_sha}


def _investigate(body: dict[str, Any]) -> dict[str, Any]:
    request = parse(InvestigateInput, body)
    parse_event(request.event)
    model = create_model(request.model, request.config)
    run_id = uuid4().hex
    with open_workspace(request.repository, request.event, run_id) as workspace:
        journal = Journal(run_id)
        box = ToolBox(workspace, request.event, request.config.output_bytes)
        result = investigate(box, model, request.config, journal)
    result["mode"] = mode_of(request.model)
    journal.finish(result)
    return result


def _publish_issue(body: dict[str, Any]) -> dict[str, Any]:
    request = parse(PublishInput, body)
    evidence = [item.model_dump() for item in request.evidence]
    return publish_issue(request.report, evidence, request.incident_key, request.github)


OPERATIONS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "ingest": _ingest,
    "tools": _tools,
    "investigate": _investigate,
    "publish_issue": _publish_issue,
    "run": lambda body: run(body.get("input")),
}


def check(body: Any) -> dict[str, Any]:
    """Исполняет операцию контракта. Отказ возвращается объектом с полем error."""
    operation = body.get("operation") if isinstance(body, dict) else None
    handler = OPERATIONS.get(operation) if isinstance(operation, str) else None
    if handler is None:
        return {"error": "UNKNOWN_OPERATION"}
    try:
        return handler(body)
    except Refusal as refusal:
        return refusal.as_error()
    except Exception as error:
        traceback.print_exc(file=sys.stderr)
        return {"error": "INTERNAL_ERROR", "detail": type(error).__name__}


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status: int, value: dict[str, Any]) -> None:
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._reply(200, {"status": "ok"})
        else:
            self._reply(404, {"error": "NOT_FOUND"})

    def do_POST(self) -> None:
        if self.path != "/check":
            self._reply(404, {"error": "NOT_FOUND"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self._reply(411, {"error": "LENGTH_REQUIRED"})
            return
        if length > MAX_BODY_BYTES:
            # Тело дочитывается без сохранения, иначе клиент увидит обрыв вместо ответа.
            while length > 0 and (chunk := self.rfile.read(min(length, 65_536))):
                length -= len(chunk)
            self._reply(200, {"error": "INPUT_LIMIT"})
            return
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError, RecursionError:
            self._reply(400, {"error": "INVALID_JSON"})
            return
        self._reply(200, check(body))


def serve() -> None:
    address = (os.environ.get("HOST") or "0.0.0.0", int(os.environ.get("PORT") or 8080))  # noqa: S104
    with ThreadingHTTPServer(address, Handler) as server:
        print(json.dumps({"listening": server.server_address}), file=sys.stderr, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return
