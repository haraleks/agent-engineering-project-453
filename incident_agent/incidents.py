"""Постоянный ключ инцидента."""

from typing import Any

from .contracts import digest


def _application_place(exception: dict[str, Any]) -> tuple[str, str]:
    """Файл и функция последнего кадра приложения, то есть места, где брошена ошибка."""
    frames = (exception.get("stacktrace") or {}).get("frames") or []
    own = [frame for frame in frames if frame.get("in_app")]
    if not own:
        return "", ""
    filename = str(own[-1].get("filename") or "")
    _, separator, inside = filename.rpartition("/src/")
    return (inside if separator else filename), str(own[-1].get("function") or "")


def incident_key(event: dict[str, Any]) -> str:
    """Ключ не зависит от id, времени, релиза, метки запуска и номера строки."""
    try:
        # Sentry кладёт связанные причины первыми, а само исключение последним.
        exception = ((event.get("exception") or {}).get("values") or [{}])[-1]
        path, function = _application_place(exception)
    except AttributeError, KeyError, TypeError:
        exception, path, function = {}, "", ""
    route = event["tags"]["route"]
    return digest([route, str(exception.get("type") or ""), path, function])[:24]
