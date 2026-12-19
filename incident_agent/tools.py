"""Инструменты модели. Один и тот же `call` обслуживает SDK и операцию `tools`."""

import hashlib
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .application import COMMAND_TIMEOUT_SECONDS, Application
from .contracts import Refusal, digest, to_json
from .workspace import WRITABLE_DIRECTORIES, Workspace, safe_parts

MAX_LINES = 80
MAX_FILE_BYTES = 128_000
READABLE_DIRECTORIES = frozenset({"src", "public", "tests"})
READABLE_FILES = frozenset({"README.md", "README", "Makefile", "package.json", "tsconfig.json"})
KEY_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
KEY_FILE_NAMES = frozenset({"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"})

READ_TOOLS: list[dict[str, Any]] = [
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
        "name": "list_files",
        "description": (
            "Возвращает отсортированный список путей приложения, доступных read_file. "
            "Список помогает выбрать файлы, но свидетельством не является."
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

REPAIR_TOOLS: list[dict[str, Any]] = [
    *READ_TOOLS,
    {
        "name": "write_file",
        "description": (
            "Записывает файл приложения целиком, прежнее содержимое заменяется. "
            "Доступны src/, public/ и новые файлы в tests/. "
            "Существующие тесты и src/telemetry.ts менять нельзя, отказ PATH_DENIED."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Путь от корня приложения"},
                "content": {"type": "string", "description": "Полное новое содержимое файла"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_checks",
        "description": (
            "Форматирует изменённые файлы, запускает все тесты приложения, а если они прошли, "
            "то и линтер с проверкой типов. Возвращает passed и конец вывода."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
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


class WriteFileArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    content: str


def readable_parts(path: str) -> tuple[str, ...] | None:
    """Части пути, который разрешено читать. Одно правило для списка файлов и для чтения."""
    parts = safe_parts(path)
    if parts is None:
        return None
    if path in READABLE_FILES:
        return parts
    if len(parts) < 2 or parts[0] not in READABLE_DIRECTORIES:
        return None
    name = parts[-1].casefold()
    # Скрытые файлы и ключи могут лежать и в src: .npmrc, .gitignore, server.pem.
    hidden = any(part.startswith(".") for part in parts)
    if hidden or name in KEY_FILE_NAMES or name.endswith(KEY_FILE_SUFFIXES):
        return None
    return parts


def tools_hash(definitions: list[dict[str, Any]] = REPAIR_TOOLS) -> str:
    return digest(definitions)


@dataclass
class ToolBox:
    workspace: Workspace
    event: dict[str, Any]
    output_bytes: int
    definitions: list[dict[str, Any]] = field(default_factory=lambda: READ_TOOLS)
    # Свидетельства прошлого этапа: на них можно ссылаться, но этот этап их не получал.
    inherited: dict[str, dict[str, Any]] = field(default_factory=dict)
    application: Application | None = None
    # Момент time.monotonic(), к которому обязан закончиться любой вызов.
    deadline: float | None = None
    stop: threading.Event = field(default_factory=threading.Event)
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    trace: list[dict[str, Any]] = field(default_factory=list)
    on_call: Callable[[dict[str, Any]], None] = lambda entry: None

    def known_evidence(self) -> dict[str, dict[str, Any]]:
        return {**self.inherited, **self.evidence}

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        """Исполняет вызов, записывает его в trace и запоминает свидетельства."""
        handler = {
            "read_event": self._read_event,
            "list_files": self._list_files,
            "read_file": self._read_file,
            "write_file": self._write_file,
            "run_checks": self._run_checks,
        }.get(name)
        allowed = any(definition["name"] == name for definition in self.definitions)
        try:
            if handler is None or not allowed:
                raise ToolError("TOOL_DENIED")
            if not isinstance(arguments, dict):
                raise ToolError("INVALID_ARGUMENTS")
            data, evidence = handler(arguments)
            result: dict[str, Any] = {"ok": True, "data": data}
            if evidence:
                result["evidence"] = [evidence]
        except (ToolError, Refusal) as error:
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

    def _list_files(self, arguments: dict[str, Any]) -> tuple[Any, None]:
        root = self.workspace.root
        candidates = [root / name for name in READABLE_FILES]
        for name in READABLE_DIRECTORIES:
            # os.walk не заходит в каталоги-ссылки, но сам начальный каталог проверить нужно.
            if not (root / name).is_symlink():
                for directory, _, files in os.walk(root / name):
                    candidates += [Path(directory, file) for file in files]
        paths = [
            candidate.relative_to(root).as_posix()
            for candidate in candidates
            if candidate.is_file() and not candidate.is_symlink()
        ]
        return sorted(path for path in paths if readable_parts(path)), None

    def _read_file(self, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        try:
            request = ReadFileArguments.model_validate(arguments)
        except ValidationError:
            raise ToolError("INVALID_ARGUMENTS") from None
        parts = readable_parts(request.path)
        target = self.workspace.resolve(parts) if parts else None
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

    def _write_file(self, arguments: dict[str, Any]) -> tuple[Any, None]:
        try:
            request = WriteFileArguments.model_validate(arguments)
            content = request.content.encode("utf-8")
        except ValidationError, UnicodeEncodeError:
            raise ToolError("INVALID_ARGUMENTS") from None
        parts = readable_parts(request.path)
        writable = parts and len(parts) > 1 and parts[0] in WRITABLE_DIRECTORIES
        if not writable or self.workspace.is_protected(request.path):
            raise ToolError("PATH_DENIED")
        if len(content) > MAX_FILE_BYTES:
            raise ToolError("FILE_LIMIT")
        try:
            self.workspace.write(request.path, content)
        except OSError, Refusal:
            # По пути есть ссылка, вместо файла указан каталог, или часть пути уже занята файлом.
            raise ToolError("PATH_DENIED") from None
        return {"written": request.path}, None

    def _run_checks(self, arguments: dict[str, Any]) -> tuple[Any, None]:
        if self.application is None:
            self.application = Application(self.workspace, self.stop)
        self.application.stop = self.stop
        self.application.install(self._time_left())
        self.application.format(list(self.workspace.changed_files()), self._time_left())
        return self.application.run_checks(self._time_left()), None

    def _time_left(self) -> float:
        """Команда не должна пережить этап, поэтому её лимит не больше остатка времени."""
        if self.deadline is None:
            return COMMAND_TIMEOUT_SECONDS
        return min(COMMAND_TIMEOUT_SECONDS, max(0.0, self.deadline - time.monotonic()))
