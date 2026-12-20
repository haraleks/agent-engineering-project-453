"""Полный проход. Его вызывают и команда `incident-agent run`, и адаптер POST /check."""

import time
from typing import Any
from uuid import uuid4

from agents import Model

from .application import Application, is_test
from .contracts import Refusal, RunInput, digest, parse, parse_event
from .github import check_access, check_target, publish_issue
from .incidents import incident_key
from .investigate import investigate
from .journal import Journal
from .models import mode_of, model_source
from .repair import repair
from .state import State
from .tools import ToolBox, tools_hash
from .verify import TARGETS, verify
from .workspace import Workspace, check_source_ref, open_workspace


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


def _check_base(
    request: RunInput,
    workspace: Workspace,
    application: Application,
    journal: Journal,
    result: dict[str, Any],
) -> str | None:
    """Исходная версия обязана проходить свои тесты и содержать дефект из события."""
    application.install()
    checks = application.run_checks()
    result["baselineChecks"] = checks
    journal.write("baselineChecks", passed=checks["passed"])
    _check_protected(workspace)
    if not checks["passed"]:
        return "BASE_CHECKS_FAILED"

    baseline = verify(application, request.event["tags"]["route"], workspace.base_sha)
    result["baseline"] = baseline
    journal.write("baseline", **_verification_summary(baseline))
    if not baseline["controlsPassed"]:
        # Без работающих контрольных функций исправление нечем будет подтвердить.
        raise Refusal("BASE_CHECKS_FAILED", baseline["output"][-600:])
    return "ALREADY_FIXED" if baseline["passed"] else None


def _verification_summary(value: dict[str, Any]) -> dict[str, Any]:
    names = ("passed", "targetPassed", "controlsPassed", "release", "runId", "errors")
    return {name: value[name] for name in names}


def _repair(
    request: RunInput,
    key: str,
    workspace: Workspace,
    application: Application,
    model: Model,
    journal: Journal,
    result: dict[str, Any],
) -> str | None:
    """Модель готовит кандидата, обычный код его проверяет. None означает успех.

    Модель дорабатывает изменение по выводу run_checks и verify_app, пока не вернёт отчёт.
    После этого решение принимает только код ниже.
    """
    # Лимит обращений к модели общий на весь проход.
    left = request.config.max_model_calls - result["investigation"]["turns"]
    config = request.config.model_copy(update={"max_model_calls": left})
    stage = repair(
        workspace, application, request.event, result["investigation"], model, config, journal
    )
    # Флаг остановки принадлежал этапу модели.
    application.stop = None
    result["repair"] = stage
    result["changedFiles"] = workspace.changed_files()
    _check_protected(workspace)
    if stage["report"] is None:
        return stage["stop"]
    if not result["changedFiles"]:
        return "NO_CHANGE"
    tests = [path for path in result["changedFiles"] if is_test(path)]
    if not tests:
        return "REGRESSION_TEST_REQUIRED"

    application.format(list(result["changedFiles"]))
    candidate = workspace.changed_files()
    result["changedFiles"] = candidate
    regression = application.check_regression(tests)
    result["regression"] = regression
    journal.write("regression", **{k: v for k, v in regression.items() if k != "output"})
    _check_protected(workspace)
    if not regression["failedOnBase"]:
        return "REGRESSION_NOT_REPRODUCED"

    checks = application.check_candidate(regression)
    result["checks"] = checks
    journal.write("checks", passed=checks["passed"])
    _check_protected(workspace)
    if not checks["passed"]:
        return "CHECKS_FAILED"
    _check_candidate(workspace, candidate, "CHECKS_FAILED")

    commit = workspace.commit(f"Fix incident {key}")
    result["localCommitSha"] = commit["commit"]
    result["treeSha"] = commit["tree"]
    result["patch"] = commit["patch"]
    journal.write("commit", localCommitSha=commit["commit"], treeSha=commit["tree"])

    route = request.event["tags"]["route"]
    verification = verify(application, route, commit["commit"])
    result["verification"] = verification
    journal.write("verification", **_verification_summary(verification))
    _check_protected(workspace)
    _check_candidate(workspace, candidate, "VERIFICATION_FAILED")
    return None if verification["passed"] else "VERIFICATION_FAILED"


def _check_candidate(workspace: Workspace, candidate: dict[str, str], code: str) -> None:
    """Проверенный код и код в коммите обязаны совпадать, даже если тест пишет в src/."""
    current = workspace.changed_files()
    if current != candidate:
        paths = {path for path, _ in current.items() ^ candidate.items()}
        detail = f"запущенный код изменил файлы кандидата: {', '.join(sorted(paths))}"
        raise Refusal(code, detail[:600])


def _check_protected(workspace: Workspace) -> None:
    """write_file таких изменений не допускает, но их мог сделать запущенный тест модели."""
    changed = workspace.protected_changes()
    if changed:
        raise Refusal("PROTECTED_FILES_CHANGED", ", ".join(changed)[:600])


def _execute(
    request: RunInput, run_id: str, key: str, journal: Journal, result: dict[str, Any]
) -> str:
    """Заполняет `result` по мере работы и возвращает причину остановки."""
    # Все отказы, известные заранее, происходят до обращения к модели и записи в GitHub.
    check_source_ref(request.repository, request.event)
    if request.github:
        check_target(request.github)
        if not request.dry_run:
            check_access(request.github)
    if request.event["tags"]["route"] not in TARGETS:
        return "UNSUPPORTED_ROUTE"
    models = model_source(request.model, request.config)
    state = _open_state(request, key)

    with open_workspace(request.repository, request.event, run_id) as workspace:
        result["baseSha"] = workspace.base_sha
        journal.write("workspace", baseSha=workspace.base_sha)
        application = Application(workspace)
        if request.phase == "repair":
            failure = _check_base(request, workspace, application, journal, result)
            if failure:
                return failure

        box = ToolBox(workspace, request.event, request.config.output_bytes)
        stage = investigate(box, models(), request.config, journal)
        result["investigation"] = stage
        if stage["report"] is None:
            return stage["stop"]
        # Issue с вопросами нужна и при нехватке данных, но исправлять по такому отчёту нельзя.
        missing = "NEEDS_CONTEXT" if stage["report"].get("decision") == "needs_context" else None
        stop = _publish(request, key, state, journal, result, missing)
        if missing or request.phase == "investigate":
            return stop

        failure = _repair(request, key, workspace, application, models(), journal, result)
        if failure:
            return failure
        if state:
            publication = result.get("publication", {})
            state.save("VERIFIED_LOCAL", result["baseSha"], publication)
        return "DRY_RUN" if request.dry_run else "VERIFIED_LOCAL"


def _publish(
    request: RunInput,
    key: str,
    state: State | None,
    journal: Journal,
    result: dict[str, Any],
    missing: str | None,
) -> str:
    if request.dry_run:
        return missing or "DRY_RUN"
    stage = result["investigation"]
    stop = missing or "INVESTIGATED"
    # Issue уже создана прошлым запуском: недоступный сейчас GitHub не отменяет эту стадию.
    if state and not state.saved.get("publication"):
        state.save(stop, result["baseSha"], {})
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
    if request.phase == "ci":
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
        result["stop"] = _execute(request, run_id, key, journal, result)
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
