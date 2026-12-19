"""Командная строка: `incident-agent run` и `incident-agent serve`."""

import argparse
import json
import sys
from pathlib import Path

from .contracts import Refusal
from .server import serve
from .workflow import run

SUCCESS = frozenset({"ISSUE_OPENED", "INVESTIGATED", "DRY_RUN"})


def main() -> None:
    parser = argparse.ArgumentParser(prog="incident-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="HTTP-адаптер: GET /health и POST /check")
    run_parser = commands.add_parser("run", help="Один проход workflow по JSON-файлу")
    run_parser.add_argument("--input", required=True, help="Файл вида examples/run-input.json")
    run_parser.add_argument("--model", help="Заменяет model.id из файла")
    options = parser.parse_args()

    if options.command == "serve":
        serve()
        return

    try:
        value = json.loads(Path(options.input).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"не удалось прочитать {options.input}: {error}")
    if options.model and isinstance(value, dict) and isinstance(value.get("model"), dict):
        value["model"]["id"] = options.model
    try:
        result = run(value)
    except Refusal as refusal:
        result = refusal.as_error()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("stop") in SUCCESS else 1)
