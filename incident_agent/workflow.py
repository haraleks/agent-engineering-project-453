"""Полный проход. Его вызывают и команда `incident-agent run`, и адаптер POST /check."""

import time
from typing import Any
from uuid import uuid4

from .contracts import Refusal, RunInput, digest, parse, parse_event
from .github import check_access, check_target, publish_issue
from .incidents import incident_key
from .investigate import investigate
from .journal import Journal
from .models import check_model, create_model, mode_of
from .state import State
from .tools import ToolBox, tools_hash
from .workspace import check_source_ref, open_workspace

ROUTES = frozenset({"/api/search", "/api/cart", "/api/orders"})


def _open_state(request: RunInput, key: str) -> State | None:
    if not request.state_path or request.dry_run:
        return None
    repository = request.github.repository if request.github else request.repository.url or "files"
    identity = {
        "repository": repository.casefold(),
        "incidentKey": key,
        "release": request.event["release"],
    }
    return State(request.state_path, identity)


def _investigate_phase(
    request: RunInput, run_id: str, key: str, journal: Journal, result: dict[str, Any]
) -> str:
    """Заполняет `result` по мере работы и возвращает причину остановки."""
    # Все отказы, известные заранее, происходят до обращения к модели и записи в GitHub.
    check_source_ref(request.repository, request.event)
    if request.github:
        check_target(request.github)
        if not request.dry_run:
            check_access(request.github)
    if request.event["tags"]["route"] not in ROUTES:
        return "UNSUPPORTED_ROUTE"
    check_model(request.model)
    state = _open_state(request, key)

    with open_workspace(request.repository, request.event, run_id) as workspace:
        result["baseSha"] = workspace.base_sha
        journal.write("workspace", baseSha=workspace.base_sha)
        box = ToolBox(workspace, request.event, request.config.output_bytes)
        model = create_model(request.model, request.config)
        stage = investigate(box, model, request.config, journal)
    result["investigation"] = stage
    if stage["report"] is None:
        return stage["stop"]
    # Issue с вопросами нужна и при нехватке данных, но исправлять по такому отчёту нельзя.
    missing = "NEEDS_CONTEXT" if stage["report"].get("decision") == "needs_context" else None
    if request.dry_run:
        return missing or "DRY_RUN"

    stop = missing or "INVESTIGATED"
    publication: dict[str, Any] = {}
    # Issue уже создана прошлым запуском: недоступный сейчас GitHub не отменяет эту стадию.
    if state and not state.saved.get("publication"):
        state.save(stop, result["baseSha"], publication)
    if request.github:
        publication = publish_issue(
            stage["report"], stage["evidence"], key, request.github, journal
        )
        result["publication"] = publication
        stop = missing or "ISSUE_OPENED"
        if state:
            state.save(stop, result["baseSha"], publication)
    return stop


def run(value: Any) -> dict[str, Any]:
    started = time.monotonic()
    request = parse(RunInput, value)
    parse_event(request.event)
    if request.phase != "investigate":
        raise Refusal("PHASE_NOT_IMPLEMENTED", f"phase={request.phase}")

    run_id = uuid4().hex
    journal = Journal(run_id)
    key = incident_key(request.event)
    result: dict[str, Any] = {
        "runId": run_id,
        "mode": mode_of(request.model),
        "model": request.model.id or request.model.provider,
        "incidentKey": key,
        "configHash": digest(request.config.model_dump(by_alias=True)),
        "inputHash": digest(value),
        "toolsHash": tools_hash(),
    }
    journal.write(
        "start",
        mode=result["mode"],
        model=result["model"],
        incidentKey=key,
        event=request.event["event_id"],
    )
    try:
        result["stop"] = _investigate_phase(request, run_id, key, journal, result)
    except Refusal as refusal:
        result["stop"] = refusal.code
        if refusal.detail:
            result["detail"] = refusal.detail
    except Exception as error:
        # Итоговый статус нужен и при непредвиденном сбое. Текст ошибки остаётся в stderr.
        journal.finish({**result, "stop": "INTERNAL_ERROR", "detail": type(error).__name__})
        raise
    result["durationMs"] = round((time.monotonic() - started) * 1000)
    journal.finish(result)
    return result
