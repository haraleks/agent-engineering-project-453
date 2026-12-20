"""Командная строка: `incident-agent ingest`, `input`, `run` и `serve`."""

import argparse
import json
import sys
from pathlib import Path

from .contracts import GitHubTarget, Refusal
from .github import check_target
from .incidents import ingest, run_input
from .journal import write_atomically
from .process import handle_termination
from .server import serve
from .verify import TARGETS
from .workflow import run

SUCCESS = frozenset(
    {
        "ISSUE_OPENED",
        "INVESTIGATED",
        "NEEDS_CONTEXT",
        "ALREADY_FIXED",
        "VERIFIED_LOCAL",
        "DRY_RUN",
        "PR_OPENED",
    }
)
# CI ещё выполняется: это не отказ, но и не готовый результат.
PENDING_EXIT_CODE = 2


def _print(value: object) -> None:
    sys.stdout.reconfigure(errors="backslashreplace")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _read_events(path: str) -> str:
    try:
        # Строку с битыми байтами отклонит ingest, остальной журнал при этом прочитается.
        return Path(path).read_text(encoding="utf-8", errors="surrogateescape")
    except OSError as error:
        sys.exit(f"не удалось прочитать {path}: {error}")


def _ingest(options: argparse.Namespace) -> None:
    """Печатает сводку: вместо полных событий только их id."""
    result = ingest(_read_events(options.events), options.run_id, options.release)
    for incident in result["incidents"]:
        incident["events"] = [event["event_id"] for event in incident["events"]]
    _print(result)


def _input(options: argparse.Namespace) -> None:
    events = _read_events(options.events)
    try:
        check_target(GitHubTarget(repository=options.repository))
        value = run_input(
            events, options.repository, options.route, options.release, options.run_id
        )
    except Refusal as refusal:
        sys.exit(str(refusal))
    write_atomically(Path(options.output), value)
    _print(
        {
            "input": options.output,
            "event": value["event"]["event_id"],
            "release": value["event"]["release"],
            "statePath": value["statePath"],
        }
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="incident-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="HTTP-адаптер: GET /health и POST /check")
    ingest_parser = commands.add_parser("ingest", help="Инциденты из журнала событий JSONL")
    input_parser = commands.add_parser("input", help="Вход для run из последнего события маршрута")
    for events_parser in (ingest_parser, input_parser):
        events_parser.add_argument("--events", required=True, help="Файл событий JSONL")
        events_parser.add_argument("--run-id", help="Только события этого запуска")
        events_parser.add_argument("--release", help="Только события этого релиза")
    input_parser.add_argument("--repository", required=True, help="Своя копия: OWNER/incident-lab")
    input_parser.add_argument("--route", required=True, choices=sorted(TARGETS))
    input_parser.add_argument("--output", required=True, help="Куда записать вход")
    run_parser = commands.add_parser("run", help="Один проход workflow по JSON-файлу")
    run_parser.add_argument("--input", required=True, help="Файл вида examples/run-input.json")
    run_parser.add_argument("--model", help="Заменяет model.id из файла")
    run_parser.add_argument(
        "--phase", choices=["investigate", "repair", "ci"], help="Заменяет phase из файла"
    )
    run_parser.add_argument("--dry-run", action="store_true", help="Проход без записи в GitHub")
    options = parser.parse_args()
    handle_termination()

    if options.command == "serve":
        serve()
        return
    if options.command in {"ingest", "input"}:
        (_ingest if options.command == "ingest" else _input)(options)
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
    if result.get("stop") == "CI_PENDING":
        sys.exit(PENDING_EXIT_CODE)
    sys.exit(0 if result.get("stop") in SUCCESS else 1)
