"""Результат CI опубликованного коммита. Локальные проверки его не заменяют."""

import time
from typing import Any

from .contracts import Refusal
from .github import PAGE_SIZE, GitHubClient
from .journal import Journal

# Проверка заголовка PR (lint) в публичных репозиториях запускается не всегда,
# поэтому учитывается, только если появилась.
REQUIRED_CHECK = "check"
POLL_SECONDS = 10.0
PASSED = frozenset({"success", "neutral", "skipped"})
STOPS = {"success": "PR_OPENED", "failure": "CI_FAILED", "pending": "CI_PENDING"}


def _read(client: GitHubClient, commit_sha: str, fallback_url: str) -> dict[str, Any]:
    path = f"/commits/{commit_sha}/check-runs"
    detail = None
    try:
        response = client.request("GET", path, params={"per_page": PAGE_SIZE})
        if response is None:
            detail = "GitHub не ответил"
    except Refusal as refusal:
        # PR уже открыт, и недоступный CI этого не отменяет.
        response, detail = None, refusal.detail
    runs = response.json()["check_runs"] if response is not None else []

    checks = [
        {
            "name": run["name"],
            "status": run["status"],
            "conclusion": run.get("conclusion"),
            "url": run.get("html_url") or run.get("details_url"),
        }
        for run in runs
    ]
    failed = [run for run in checks if run["status"] == "completed" and not _passed(run)]
    waiting = [run for run in checks if run["status"] != "completed"]
    required = [run for run in checks if run["name"] == REQUIRED_CHECK]
    if failed:
        status, shown = "failure", failed
    elif waiting or not required:
        status, shown = "pending", waiting
    else:
        status, shown = "success", required
    url = next((run["url"] for run in shown if run["url"]), fallback_url)
    result = {"ciStatus": status, "ciUrl": url, "ciChecks": checks}
    return {**result, "ciDetail": detail} if detail else result


def _passed(run: dict[str, Any]) -> bool:
    return run["conclusion"] in PASSED


def wait_for_ci(
    client: GitHubClient, publication: dict[str, Any], timeout_ms: int, journal: Journal
) -> dict[str, Any]:
    """Ждёт итога CI до истечения времени. Незавершённая проверка получает статус pending."""
    deadline = time.monotonic() + timeout_ms / 1000
    commit_sha = publication["commitSha"]
    while True:
        result = _read(client, commit_sha, f"{publication['prUrl']}/checks")
        left = deadline - time.monotonic()
        if result["ciStatus"] != "pending" or left <= 0:
            journal.write(
                "ci", commitSha=commit_sha, status=result["ciStatus"], url=result["ciUrl"]
            )
            return result
        time.sleep(min(POLL_SECONDS, left))
