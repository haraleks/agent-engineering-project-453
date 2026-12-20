"""Публикация проверенного дерева: ветка и PR в собственном репозитории приложения.

Модель этот код не вызывает. Из её отчёта сюда попадает только обезвреженный текст.
"""

import re
import time
from typing import Any

from . import github as api
from .contracts import GitHubTarget, Refusal
from .github import GitHubClient, is_public, plain

MAX_STATEMENTS = 12
MAX_STATEMENT_LENGTH = 1_500

SCOPES = {"/api/search": "search", "/api/cart": "cart", "/api/orders": "orders"}
RISKS = {
    "/api/search": "Затронут поиск товаров. Ошибка в изменении вернёт отказ или неверный список.",
    "/api/cart": "Затронута корзина. Ошибка в изменении исказит состав позиций или сумму.",
    "/api/orders": "Затронуто оформление заказов. Ошибка в изменении сохранит заказ с неверной "
    "суммой или скидкой.",
}
DATA_AFTER_REVERT = {
    "/api/search": "Поиск только читает каталог, отдельно восстанавливать данные не требуется.",
    "/api/cart": "Просмотр корзины только читает данные, отдельно восстанавливать их не требуется.",
    "/api/orders": "Заказы, оформленные после применения, останутся в базе со своими суммами. "
    "Их нужно найти по времени создания и решить, что с ними делать, отдельно.",
}


def branch_name(key: str) -> str:
    """Постоянная ветка инцидента: повторный запуск находит её и свой PR."""
    return f"incident-{key}"


def subject(route: str, key: str) -> str:
    """Заголовок коммита и PR. Формат проверяет commitlint в CI приложения."""
    return f"fix({SCOPES[route]}): устранить сбой {route}, инцидент {key}"


def commit_message(route: str, key: str, base_sha: str) -> str:
    return f"{subject(route, key)}\n\nIncident-Key: {key}\nIncident-Base: {base_sha}\n"


def check_publication(client: GitHubClient, github: GitHubTarget, key: str, base_sha: str) -> None:
    """Находит препятствия публикации до обращения к платной модели."""
    _base_tree(client, base_sha)
    _find_pull(client, github, branch_name(key))
    if not is_public(github):
        return
    # Права fine-grained токена узнать нельзя, можно только попробовать. Blob без ссылок
    # нигде не виден, а PR ветки с самой собой GitHub отклоняет с кодом 422.
    blob = {"content": "incident-agent", "encoding": "utf-8"}
    base = {"title": "permission check", "head": github.base, "base": github.base}
    for right, path, body in (("Contents", "/git/blobs", blob), ("Pull requests", "/pulls", base)):
        response = client.repeat("POST", path, {403, 404, 422}, json=body)
        if response.status_code in {403, 404}:
            detail = f"GITHUB_TOKEN: нужно право {right}: Read and write"
            raise Refusal("GITHUB_PERMISSION_REQUIRED", detail)


def publish_pull(
    client: GitHubClient,
    github: GitHubTarget,
    key: str,
    route: str,
    result: dict[str, Any],
    files: list[dict[str, str]],
) -> dict[str, Any]:
    """Переносит проверенное дерево в ветку и открывает или обновляет её PR."""
    branch = branch_name(key)
    # Закрытый человеком PR обнаруживается раньше, чем изменится ветка.
    pull = _find_pull(client, github, branch)
    commit_sha = _publish_commit(
        client, branch, key, route, result["baseSha"], result["treeSha"], files
    )
    body = _pull_body(key, route, result, commit_sha)
    pull = _ensure_pull(client, github, branch, pull, subject(route, key), body)
    return {
        "branch": branch,
        "commitSha": commit_sha,
        "treeSha": result["treeSha"],
        "baseSha": result["baseSha"],
        "localCommitSha": result["localCommitSha"],
        "prUrl": pull["html_url"],
        "prNumber": pull["number"],
    }


def _base_tree(client: GitHubClient, base_sha: str) -> str:
    response = client.repeat("GET", f"/git/commits/{base_sha}", {404, 422})
    if response.status_code != 200:
        raise Refusal("BASE_NOT_PUBLISHED", f"{base_sha} is not in the GitHub repository")
    return response.json()["tree"]["sha"]


def _branch_tip(client: GitHubClient, branch: str) -> str | None:
    response = client.repeat("GET", f"/git/ref/heads/{branch}", {404})
    return None if response.status_code == 404 else response.json()["object"]["sha"]


def _publish_commit(
    client: GitHubClient,
    branch: str,
    key: str,
    route: str,
    base_sha: str,
    tree_sha: str,
    files: list[dict[str, str]],
) -> str:
    """Возвращает SHA коммита на вершине ветки. Его дерево равно проверенному."""
    tree = {"base_tree": _base_tree(client, base_sha), "tree": files}
    # Повтор создания дерева и коммита безопасен: без ссылки из ветки они никому не видны.
    published = client.repeat("POST", "/git/trees", json=tree).json()["sha"]
    if published != tree_sha:
        raise Refusal("TREE_MISMATCH", f"checked {tree_sha}, published {published}")

    tip = _branch_tip(client, branch)
    parents = [base_sha]
    if tip:
        current = client.repeat("GET", f"/git/commits/{tip}").json()
        message = current["message"]
        if f"Incident-Key: {key}" not in message:
            # Новое дерево стёрло бы чужую работу.
            raise Refusal("BRANCH_CONFLICT", f"{branch}: вершину {tip} создал не агент")
        if current["tree"]["sha"] == tree_sha:
            return tip
        # Вершина остаётся предком, поэтому ветка обновляется без force. Новая база
        # добавляется вторым родителем, чтобы её изменения не попали в diff PR.
        parents = [tip] if f"Incident-Base: {base_sha}" in message else [tip, base_sha]

    commit = {
        "message": commit_message(route, key, base_sha),
        "tree": tree_sha,
        "parents": parents,
    }
    commit_sha = client.repeat("POST", "/git/commits", json=commit).json()["sha"]
    _move_branch(client, branch, tip, commit_sha)
    return commit_sha


def _move_branch(client: GitHubClient, branch: str, tip: str | None, commit_sha: str) -> None:
    for delay in api.LOOKUP_DELAYS:
        time.sleep(delay)
        if tip is None:
            reference = {"ref": f"refs/heads/{branch}", "sha": commit_sha}
            response = client.request("POST", "/git/refs", {422}, json=reference)
        else:
            update = {"sha": commit_sha, "force": False}
            response = client.request("PATCH", f"/git/refs/heads/{branch}", {422}, json=update)
        if response is not None and response.status_code < 300:
            return
        # Ответ потерян или ветка уже существует: решает её состояние в GitHub.
        if _branch_tip(client, branch) == commit_sha:
            return
        if response is not None:
            raise Refusal("BRANCH_CONFLICT", f"{branch} изменилась во время публикации")
    raise Refusal("GITHUB_UNAVAILABLE", f"{branch}: обновление не подтверждено")


def _find_pull(client: GitHubClient, github: GitHubTarget, branch: str) -> dict[str, Any] | None:
    """Открытый PR ветки. После слитого PR нужен новый, после отклонённого решает человек."""
    owner = github.repository.split("/")[0]
    query = {
        "state": "all",
        "head": f"{owner}:{branch}",
        "base": github.base,
        "per_page": api.PAGE_SIZE,
    }
    pulls = client.repeat("GET", "/pulls", params=query).json()
    pulls = [pull for pull in pulls if pull["head"]["ref"] == branch]
    for pull in pulls:
        if pull["state"] == "open":
            return pull
    last = max(pulls, key=lambda pull: pull["number"], default=None)
    if last and not last.get("merged_at"):
        detail = f"{last['html_url']} закрыт без слияния, откройте его снова или удалите ветку"
        raise Refusal("PR_CLOSED", detail)
    return None


def _ensure_pull(
    client: GitHubClient,
    github: GitHubTarget,
    branch: str,
    pull: dict[str, Any] | None,
    title: str,
    body: str,
) -> dict[str, Any]:
    text = {"title": title, "body": body}
    if pull is None:
        for delay in api.LOOKUP_DELAYS:
            time.sleep(delay)
            # Второй открытый PR той же ветки GitHub не создаёт, повтор запроса безопасен.
            new = {**text, "head": branch, "base": github.base}
            response = client.request("POST", "/pulls", {422}, json=new)
            if response is not None and response.status_code < 300:
                return response.json()
            pull = _find_pull(client, github, branch)
            if pull:
                break
            if response is not None:
                raise Refusal("GITHUB_ERROR", "POST /pulls: 422")
        else:
            raise Refusal("GITHUB_UNAVAILABLE", "PR creation is not confirmed, repeat the run")
    if (pull["title"], pull["body"]) != (title, body):
        client.repeat("PATCH", f"/pulls/{pull['number']}", json=text)
    return pull


def _safe(text: str) -> str:
    """В описании PR текст модели не должен закрывать чужие issue."""
    text = plain(text[:MAX_STATEMENT_LENGTH])
    return re.sub(r"(?i)(#|\bGH-|/(?:issues|pull)/)(?=\d)", "\\1\u200b", text)


def _bullets(items: list[str]) -> list[str]:
    return [f"- {_safe(item)}" for item in items[:MAX_STATEMENTS]] or ["- Нет"]


def _pull_body(key: str, route: str, result: dict[str, Any], commit_sha: str) -> str:
    investigation, repair = result["investigation"]["report"], result["repair"]["report"]
    baseline, verification = result["baseline"], result["verification"]
    regression = result["regression"]
    tests = ", ".join(f"`{path}`" for path in regression["tests"])
    total = verification["errors"] + verification["successes"]
    return "\n".join(
        [
            f"Closes #{result['publication']['issueNumber']}",
            "",
            f"Изменение подготовил агент по инциденту `{key}` ({route}). "
            "Перед слиянием его должен прочитать человек.",
            "",
            "## Причина",
            *_bullets([fact["claim"] for fact in investigation["facts"]]),
            "",
            "## Изменение поведения",
            _safe(repair["action"]),
            "",
            "Изменённые файлы:",
            *(f"- `{path}`" for path in result["changedFiles"]),
            "",
            "## Воспроизведение на исходной версии",
            f"- Новый тест ({tests}) на исходном коде упал: "
            f"неудачных тестов {regression['failedTests']}, ошибок запуска нет.",
            f"- Действие пользователя на запущенном приложении: ошибок {baseline['errors']} "
            f"из {total}, контрольные функции работают.",
            "",
            "## Результаты проверок",
            "- Новый тест на исправленном коде прошёл.",
            "- `make test` и `make lint` прошли.",
            f"- Действие пользователя на запущенном приложении: успешно "
            f"{verification['successes']} из {total}, контрольные функции работают.",
            "- Это локальные проверки. Результат CI смотрите в разделе Checks этого PR.",
            "",
            "| Что | SHA |",
            "| --- | --- |",
            f"| Исходная версия | `{result['baseSha']}` |",
            f"| Проверенное дерево | `{result['treeSha']}` |",
            f"| Проверенный локальный коммит | `{result['localCommitSha']}` |",
            f"| Опубликованный коммит | `{commit_sha}` |",
            "",
            "Локальный и опубликованный коммиты различаются метаданными, дерево у них одно.",
            "",
            "## Риски",
            f"- {RISKS[route]}",
            "- Открытые вопросы агента:",
            *(f"  {line}" for line in _bullets(repair["questions"])),
            "",
            "## Границы проверки",
            f"- Проверены {total} варианта действия пользователя для {route}, каталог, корзина "
            "и скидка WELCOME на чистой базе.",
            "- Не проверялись браузер, нагрузка, рабочие данные и другие маршруты.",
            "- Открытый PR не означает, что исправленный код развёрнут.",
            "",
            "## Как отменить изменение",
            "- До слияния закройте PR и удалите ветку.",
            "- После слияния нажмите Revert в этом PR, дождитесь CI и разверните прежнюю версию.",
            "- Возврат версии сам по себе не отменяет изменения данных. "
            f"{DATA_AFTER_REVERT[route]}",
            "",
        ]
    )
