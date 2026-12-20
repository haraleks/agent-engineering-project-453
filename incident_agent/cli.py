"""Командная строка: `incident-agent ingest`, `run` и `serve`."""

import argparse
import json
import sys
from pathlib import Path

from .contracts import Refusal
from .incidents import ingest
from .process import handle_termination
from .server import serve
from .workflow import run

SUCCESS = frozenset(
    {
        "ISSUE_OPENED",
        "INVESTIGATED",
        "NEEDS_CONTEXT",
        "ALREADY_FIXED",
        "VERIFIED_LOCAL",
        "DRY_RUN",
    }
)


def _print(value: object) -> None:
    sys.stdout.reconfigure(errors="backslashreplace")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _ingest(options: argparse.Namespace) -> None:
    """Печатает сводку: вместо полных событий только их id."""
    try:
        # Строку с битыми байтами отклонит ingest, остальной журнал при этом прочитается.
        events = Path(options.events).read_text(encoding="utf-8", errors="surrogateescape")
    except OSError as error:
        sys.exit(f"не удалось прочитать {options.events}: {error}")
    result = ingest(events, options.run_id, options.release)
    for incident in result["incidents"]:
        incident["events"] = [event["event_id"] for event in incident["events"]]
    _print(result)


def main() -> None:
    parser = argparse.ArgumentParser(prog="incident-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="HTTP-адаптер: GET /health и POST /check")
    ingest_parser = commands.add_parser("ingest", help="Инциденты из журнала событий JSONL")
    ingest_parser.add_argument("--events", required=True, help="Файл событий JSONL")
    ingest_parser.add_argument("--run-id", help="Только события этого запуска")
    ingest_parser.add_argument("--release", help="Только события этого релиза")
    run_parser = commands.add_parser("run", help="Один проход workflow по JSON-файлу")
    run_parser.add_argument("--input", required=True, help="Файл вида examples/run-input.json")
    run_parser.add_argument("--model", help="Заменяет model.id из файла")
    run_parser.add_argument(
        "--phase", choices=["investigate", "repair"], help="Заменяет phase из файла"
    )
    run_parser.add_argument(
        "--dry-run", action="store_true", help="Расследование и отчёт без записи в GitHub"
    )
    options = parser.parse_args()
    handle_termination()

    if options.command == "serve":
        serve()
        return
    if options.command == "ingest":
        _ingest(options)
        return

    try:
        value = json.loads(Path(options.input).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"не удалось прочитать {options.input}: {error}")
    if options.model and isinstance(value, dict) and isinstance(value.get("model"), dict):
        value["model"]["id"] = options.model
    if options.phase and isinstance(value, dict):
        value["phase"] = options.phase
    if options.dry_run and isinstance(value, dict):
        value["dryRun"] = True
    try:
        result = run(value)
    except Refusal as refusal:
        result = refusal.as_error()
    except KeyboardInterrupt:
        sys.exit("остановлено")
    _print(result)
    sys.exit(0 if result.get("stop") in SUCCESS else 1)
