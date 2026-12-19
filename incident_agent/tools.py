"""Инструменты чтения. Один и тот же `call` обслуживает SDK и операцию `tools`."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .contracts import digest, to_json
from .workspace import Workspace, safe_parts

MAX_LINES = 80
MAX_FILE_BYTES = 128_000
READABLE_DIRECTORIES = frozenset({"src", "public", "tests"})
READABLE_FILES = frozenset({"README.md", "README", "Makefile", "package.json", "tsconfig.json"})

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "read_event",
        "description": (
            "Возвращает событие ошибки целиком: исключение, стек, breadcrumbs, запрос. "
            "Свидетельство имеет id вида event:EVENT_ID."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_file",
        "description": (
            "Читает файл приложения, не более 80 строк за вызов, обе границы входят в диапазон. "
            "Доступны src/, public/, tests/, README.md, Makefile, package.json, tsconfig.json. "
            "Путь относительный: кадр стека /app/src/cart.ts это src/cart.ts. "
            "Свидетельство имеет id вида source:ПУТЬ:FROM-TO:ХЕШ."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Путь от корня приложения"},
                "from": {
                    "type": ["integer", "null"],
                    "description": "Первая строка, с единицы. null означает 1",
                },
                "to": {
                    "type": ["integer", "null"],
                    "description": "Последняя строка. null означает 80 строк от начала диапазона",
                },
            },
            "required": ["path", "from", "to"],
            "additionalProperties": False,
        },
    },
]


class ToolError(Exception):
    pass


class ReadFileArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    first: int | None = Field(None, alias="from", ge=1)
    last: int | None = Field(None, alias="to", ge=1)


def tools_hash() -> str:
    return digest(TOOL_DEFINITIONS)


@dataclass
class ToolBox:
    workspace: Workspace
    event: dict[str, Any]
    output_bytes: int
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    trace: list[dict[str, Any]] = field(default_factory=list)
    on_call: Callable[[dict[str, Any]], None] = lambda entry: None

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        """Исполняет вызов, записывает его в trace и запоминает свидетельства."""
        handler = {"read_event": self._read_event, "read_file": self._read_file}.get(name)
        try:
            if handler is None:
                raise ToolError("TOOL_DENIED")
            if not isinstance(arguments, dict):
                raise ToolError("INVALID_ARGUMENTS")
            data, evidence = handler(arguments)
            result: dict[str, Any] = {"ok": True, "data": data, "evidence": [evidence]}
        except ToolError as error:
            result = {"ok": False, "error": str(error)}
        if len(to_json(result).encode("utf-8", "surrogatepass")) > self.output_bytes:
            result = {
                "ok": False,
                "error": "OUTPUT_LIMIT: request a narrower range",
                "truncated": True,
            }
        for item in result.get("evidence", []):
            self.evidence.setdefault(item["id"], item)
        entry = {"name": name, "args": arguments, "result": result}
        self.trace.append(entry)
        self.on_call(entry)
        return result

    def _read_event(self, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        return self.event, {
            "id": f"event:{self.event['event_id']}",
            "kind": "event",
            "value": self.event,
        }

    def _read_file(self, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        try:
            request = ReadFileArguments.model_validate(arguments)
        except ValidationError:
            raise ToolError("INVALID_ARGUMENTS") from None
        parts = safe_parts(request.path)
        readable = parts is not None and (
            (len(parts) > 1 and parts[0] in READABLE_DIRECTORIES) or request.path in READABLE_FILES
        )
        target = self.workspace.resolve(parts) if parts and readable else None
        if target is None:
            raise ToolError("PATH_DENIED")

        first = request.first or 1
        last = request.last or first + MAX_LINES - 1
        if last < first:
            raise ToolError("INVALID_ARGUMENTS")
        if last - first >= MAX_LINES:
            raise ToolError("LINE_LIMIT")
        if not target.is_file():
            raise ToolError("FILE_NOT_FOUND")
        if target.stat().st_size > MAX_FILE_BYTES:
            raise ToolError("FILE_LIMIT")
        try:
            text = target.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("FILE_NOT_TEXT") from None

        lines = text.split("\n")[first - 1 : last]
        if not lines:
            # Пустой ответ нельзя цитировать как прочитанный код.
            raise ToolError("RANGE_OUT_OF_FILE")
        data = {"path": request.path, "from": first, "lines": lines}
        version = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12]
        identifier = f"source:{request.path}:{first}-{last}:{version}"
        return data, {"id": identifier, "kind": "source", "value": data}
