"""Чтение журнала событий и постоянный ключ инцидента."""

import json
import re
from datetime import datetime
from typing import Any, NoReturn

from .contracts import Refusal, digest, parse_event


def _last_exception(event: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    """Исключение, файл и функция последнего кадра приложения, то есть места ошибки."""
    try:
        # Sentry кладёт связанные причины первыми, а само исключение последним.
        exception = ((event.get("exception") or {}).get("values") or [{}])[-1]
        frames = (exception.get("stacktrace") or {}).get("frames") or []
        own = [frame for frame in frames if frame.get("in_app")]
        place = own[-1] if own else {}
    except AttributeError, KeyError, TypeError:
        return {}, "", ""
    filename = str(place.get("filename") or "")
    _, separator, inside = filename.rpartition("/src/")
    return exception, (inside if separator else filename), str(place.get("function") or "")


def incident_key(event: dict[str, Any]) -> str:
    """Ключ не зависит от id, времени, релиза, метки запуска и номера строки."""
    exception, path, function = _last_exception(event)
    route = event["tags"]["route"]
    return digest([route, str(exception.get("type") or ""), path, function])[:24]


def _not_json(constant: str) -> NoReturn:
    raise ValueError(constant)


def _read_line(line: str) -> dict[str, Any]:
    try:
        line.encode("utf-8")
        # NaN и Infinity Python принимает, но в JSON их нет, и ответ с ними не разобрать.
        value = json.loads(line, parse_constant=_not_json)
    except ValueError, RecursionError:
        raise Refusal("INVALID_JSON") from None
    try:
        return parse_event(value)
    except Refusal as refusal:
        raise Refusal("INVALID_EVENT", refusal.detail) from None


def ingest(events: str, run_id: str | None = None, release: str | None = None) -> dict[str, Any]:
    """Группирует события JSONL по ключу. Повреждённая строка не мешает прочитать остальные."""
    incidents: dict[str, dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()
    # splitlines разрезал бы строку и по U+2028, который внутри JSON допустим.
    for number, line in enumerate(events.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            event = _read_line(line)
        except Refusal as refusal:
            rejected.append({"line": number, **refusal.as_error()})
            continue
        if run_id is not None and event["tags"].get("run_id") != run_id:
            continue
        if release is not None and event["release"] != release:
            continue
        if event["event_id"] in seen:
            continue
        seen.add(event["event_id"])
        key = incident_key(event)
        if key not in incidents:
            exception, _, _ = _last_exception(event)
            incidents[key] = {
                "key": key,
                "route": event["tags"]["route"],
                "type": str(exception.get("type") or ""),
                "message": str(exception.get("value") or ""),
                "events": [],
            }
        incidents[key]["events"].append(event)
    return {"incidents": list(incidents.values()), "rejected": rejected}


def _time(event: dict[str, Any]) -> float:
    """Sentry допускает и число секунд, и строку ISO 8601."""
    value = event.get("timestamp")
    try:
        if isinstance(value, str):
            return datetime.fromisoformat(value).timestamp()
        return float(value)
    except TypeError, ValueError:
        return 0.0


def run_input(
    events: str, repository: str, route: str, release: str | None = None, run_id: str | None = None
) -> dict[str, Any]:
    """Вход workflow для последнего подходящего события из журнала приложения."""
    found = [
        (incident["key"], event)
        for incident in ingest(events, run_id, release)["incidents"]
        if incident["route"] == route
        for event in incident["events"]
    ]
    if not found:
        raise Refusal("EVENT_NOT_FOUND", f"нет события {route} с такими RELEASE и RUN_ID")
    key, event = max(found, key=lambda item: _time(item[1]))
    release = event["release"]
    if not re.fullmatch(r"[0-9a-f]{40}", release):
        detail = f"release={release[:60]}, запустите приложение с RELEASE=$(git rev-parse HEAD)"
        raise Refusal("SOURCE_REF_MISMATCH", detail)
    return {
        "repository": {"url": f"https://github.com/{repository}", "ref": release},
        "event": event,
        "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
        "github": {"repository": repository, "base": "main"},
        "config": {},
        "phase": "repair",
        # Отдельный файл на инцидент и ревизию, иначе запуск откажет в STATE_INPUT_MISMATCH.
        "statePath": f"var/state-{key}-{release[:8]}.json",
    }
