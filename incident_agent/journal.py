"""Журнал фактически выполненных действий одного запуска."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .contracts import to_json
from .workspace import var_dir


def write_atomically(path: Path, value: Any) -> None:
    """Прерванная запись не должна оставить половину файла на месте прежнего."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        temporary.write_text(text, encoding="utf-8", errors="backslashreplace")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Journal:
    """Строка пишется сразу после действия, поэтому журнал переживает падение процесса."""

    def __init__(self, run_id: str) -> None:
        self.directory = var_dir() / "runs" / run_id
        self.directory.mkdir(parents=True)

    def write(self, action: str, **details: Any) -> None:
        entry = {"time": datetime.now(UTC).isoformat(), "action": action, **details}
        path = self.directory / "journal.jsonl"
        with path.open("a", encoding="utf-8", errors="backslashreplace") as file:
            file.write(to_json(entry) + "\n")

    def tool(self, entry: dict[str, Any]) -> None:
        """Содержимое файлов остаётся в result.json, здесь только сам факт и его исход."""
        result = entry["result"]
        args = entry["args"]
        if isinstance(args, dict) and isinstance(args.get("content"), str):
            args = {**args, "content": f"{len(args['content'])} символов"}
        data = result.get("data")
        # Исход проверок: ok говорит только о том, что инструмент отработал.
        outcome = {"passed": data["passed"]} if isinstance(data, dict) and "passed" in data else {}
        self.write(
            "tool",
            name=entry["name"],
            args=args,
            ok=result["ok"],
            error=result.get("error"),
            evidence=[item["id"] for item in result.get("evidence", [])],
            **outcome,
        )

    def finish(self, result: dict[str, Any]) -> None:
        self.write("finish", stop=result.get("stop"), error=result.get("error"))
        write_atomically(self.directory / "result.json", result)
