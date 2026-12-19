"""Публикация issue. Модель не имеет доступа ни к этому модулю, ни к токену."""

import os
import re
import time
from typing import Any

import httpx2

from .contracts import GitHubTarget, Refusal
from .journal import Journal
from .reports import validate_report

PUBLIC_API = "https://api.github.com"
TEMPLATE_REPOSITORY = "hexlet-components/incident-lab"
PAGE_SIZE = 100
MAX_PAGES = 50
LOOKUP_DELAYS = (0.0, 1.0, 2.0)
DECISIONS = {
    "repair": "данных достаточно для исправления",
    "needs_context": "данных не хватает, нужны ответы на вопросы",
}


def check_target(github: GitHubTarget) -> None:
    """Публикация разрешена только в собственную копию приложения."""
    repository = github.repository
    if (
        not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repository)
        or repository.split("/")[1] in {".", ".."}
        or repository.casefold() == TEMPLATE_REPOSITORY
    ):
        raise Refusal("GITHUB_TARGET_DENIED")


def _api_base(github: GitHubTarget) -> str:
    return (github.api_base or PUBLIC_API).rstrip("/")


def check_access(github: GitHubTarget) -> None:
    if _api_base(github) == PUBLIC_API and not os.environ.get("GITHUB_TOKEN"):
        raise Refusal("GITHUB_TOKEN_REQUIRED", "set GITHUB_TOKEN")


class IssueClient:
    def __init__(
        self,
        github: GitHubTarget,
        journal: Journal | None = None,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        check_target(github)
        check_access(github)
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "incident-agent"}
        # Адрес apiBase приходит во входных данных, поэтому настоящий токен туда не уходит.
        if _api_base(github) == PUBLIC_API:
            headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
        self._path = f"/repos/{github.repository}/issues"
        self._journal = journal
        self._http = httpx2.Client(
            base_url=_api_base(github), headers=headers, timeout=20, transport=transport
        )

    def __enter__(self) -> IssueClient:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def _request(self, method: str, **options: Any) -> httpx2.Response | None:
        """None означает, что исход запроса неизвестен: связь оборвалась или ответ 5xx."""
        try:
            response = self._http.request(method, self._path, **options)
        except httpx2.HTTPError:
            response = None
        status = response.status_code if response is not None else None
        if self._journal:
            self._journal.write("github", method=method, path=self._path, status=status)
        if response is None or response.status_code >= 500:
            return None
        if response.status_code >= 300:
            raise Refusal("GITHUB_ERROR", f"{method} {self._path}: {response.status_code}")
        return response

    def find(self, marker: str) -> dict[str, Any] | None:
        """Ищет issue с ключом инцидента, открытая предпочтительнее закрытой."""
        closed = None
        for page in range(1, MAX_PAGES + 1):
            query = {"state": "all", "per_page": PAGE_SIZE, "page": page}
            response = self._read(query)
            items = response.json()
            for item in items:
                if "pull_request" in item or marker not in (item.get("body") or ""):
                    continue
                if item.get("state") != "closed":
                    return item
                closed = closed or item
            if len(items) < PAGE_SIZE:
                return closed
        raise Refusal("GITHUB_ERROR", "too many issues to check for duplicates")

    def _read(self, query: dict[str, Any]) -> httpx2.Response:
        for delay in LOOKUP_DELAYS:
            time.sleep(delay)
            response = self._request("GET", params=query)
            if response is not None:
                return response
        raise Refusal("GITHUB_UNAVAILABLE", "cannot list issues")

    def ensure(self, marker: str, title: str, body: str) -> dict[str, Any]:
        """Возвращает прежнюю issue инцидента или создаёт одну новую."""
        existing = self.find(marker)
        if existing:
            return existing
        response = self._request("POST", json={"title": title, "body": body})
        if response is not None:
            return response.json()
        # Запись могла выполниться, а ответ потеряться. Второй POST создал бы дубль.
        for delay in LOOKUP_DELAYS:
            time.sleep(delay)
            existing = self.find(marker)
            if existing:
                return existing
        raise Refusal("GITHUB_UNAVAILABLE", "issue creation is not confirmed, repeat the run")


def _plain(text: str) -> str:
    """Текст модели не должен звать людей, подделывать метку ключа или ломать список."""
    text = " ".join(text.split()).replace("<!--", "&lt;!--")
    return re.sub(r"@(?=\w)", "@​", text)


def _reference(item: dict[str, Any], repository: str, release: str) -> str:
    value = item.get("value")
    lines = value.get("lines") if isinstance(value, dict) else None
    known = item["kind"] == "source" and lines and "path" in value and "from" in value
    if not known or not re.fullmatch(r"[0-9a-f]{40}", release):
        return f"`{item['id']}`"
    # Завершающий перевод строки файла даёт пустой элемент, такой строки на GitHub нет.
    count = len(lines) - 1 if len(lines) > 1 and lines[-1] == "" else len(lines)
    first, last = value["from"], value["from"] + count - 1
    anchor = f"#L{first}-L{last}"
    url = f"https://github.com/{repository}/blob/{release}/{value['path']}{anchor}"
    return f"[`{value['path']}:{first}-{last}`]({url}) (`{item['id']}`)"


def _marker(key: str) -> str:
    return f"<!-- incident-key:{key} -->"


def _issue_body(
    report: dict[str, Any], evidence: dict[str, dict[str, Any]], key: str, repository: str
) -> str:
    event = next(item["value"] for item in evidence.values() if item["kind"] == "event")
    release = str(event.get("release") or "")
    route = _plain(str((event.get("tags") or {}).get("route") or "")).replace("`", "")

    def bullets(statements: list[dict[str, Any]]) -> list[str]:
        lines = []
        for statement in statements:
            refs = [_reference(evidence[ref], repository, release) for ref in statement["refs"]]
            lines.append(f"- {_plain(statement['claim'])}")
            lines.append(f"  - Основания: {', '.join(refs)}")
            if "check" in statement:
                lines.append(f"  - Проверка: {_plain(statement['check'])}")
        return lines or ["- Нет"]

    questions = [f"- {_plain(question)}" for question in report["questions"]] or ["- Нет"]
    return "\n".join(
        [
            _marker(key),
            f"Ключ инцидента: `{key}`",
            "",
            f"- Событие: `event:{event.get('event_id')}`",
            f"- Маршрут: `{route}`",
            f"- Релиз: `{release}`",
            f"- Решение: {DECISIONS[report.get('decision') or 'repair']}",
            "",
            "## Факты",
            *bullets(report["facts"]),
            "",
            "## Гипотезы",
            *bullets(report["hypotheses"]),
            "",
            "## Вопросы",
            *questions,
            "",
            "## Следующий шаг",
            _plain(report["action"]),
            "",
        ]
    )


def publish_issue(
    report: Any,
    evidence: list[dict[str, Any]],
    key: str,
    github: GitHubTarget,
    journal: Journal | None = None,
    transport: httpx2.BaseTransport | None = None,
) -> dict[str, Any]:
    """Проверяет отчёт и только после этого обращается к GitHub."""
    check_target(github)
    if not re.fullmatch(r"[\w.:-]{1,128}", key):
        raise Refusal("INVALID_INPUT", "incidentKey")
    accepted, code = validate_report(report, evidence, key)
    if accepted is None:
        raise Refusal(str(code))
    body = _issue_body(accepted, {item["id"]: item for item in evidence}, key, github.repository)
    with IssueClient(github, journal, transport) as client:
        issue = client.ensure(_marker(key), _plain(accepted["title"]), body)
    return {"issueUrl": issue["html_url"], "issueNumber": issue["number"]}
