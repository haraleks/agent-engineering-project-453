"""Проверка итогового отчёта обычным кодом."""

import json
from collections.abc import Iterable
from typing import Any

from agents import AgentOutputSchemaBase
from agents.strict_schema import ensure_strict_json_schema
from pydantic import ValidationError

from .contracts import Report

MAX_TITLE_LENGTH = 200


class ReportSchema(AgentOutputSchemaBase):
    """Передаёт модели строгую схему, а принятие отчёта оставляет `validate_report`.

    Стандартная схема SDK прервала бы запуск исключением. Здесь битый ответ доходит
    до проверки, получает код отказа, и модель может исправить его в том же бюджете.
    """

    def is_plain_text(self) -> bool:
        return False

    def name(self) -> str:
        return "incident_report"

    def json_schema(self) -> dict[str, Any]:
        return ensure_strict_json_schema(Report.model_json_schema())

    def is_strict_json_schema(self) -> bool:
        return True

    def validate_json(self, json_str: str) -> Any:
        try:
            return json.loads(json_str)
        except ValueError:
            return None


def unproven(value: Any, evidence: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Что не так со ссылками отклонённого отчёта, для журнала."""
    try:
        report = Report.model_validate(value)
    except ValidationError:
        return {}
    known = {item["id"] for item in evidence}
    statements = [*report.facts, *report.hypotheses]
    unknown = {ref[:120] for item in statements for ref in item.refs if ref not in known}
    return {
        "unknownRefs": sorted(unknown)[:10],
        "withoutRefs": [item.claim[:200] for item in statements if not item.refs][:10],
    }


def validate_report(
    value: Any, evidence: Iterable[dict[str, Any]], key: str, source_required: bool = True
) -> tuple[dict[str, Any] | None, str | None]:
    """Возвращает принятый отчёт либо первый код отказа в порядке контракта."""
    try:
        report = Report.model_validate(value)
    except ValidationError:
        return None, "INVALID_REPORT"
    if (
        report.incidentKey != key
        or not report.title.strip()
        or len(report.title) > MAX_TITLE_LENGTH
        # Гипотеза без словесного способа проверки бесполезна: "", "1", "-".
        or not all(any(map(str.isalpha, item.check)) for item in report.hypotheses)
    ):
        return None, "INVALID_REPORT"

    kinds = {item["id"]: item["kind"] for item in evidence}
    for statement in [*report.facts, *report.hypotheses]:
        if (
            not statement.claim.strip()
            or not statement.refs
            or any(ref not in kinds for ref in statement.refs)
        ):
            return None, "UNKNOWN_EVIDENCE"
    if not any(kinds[ref] == "event" for fact in report.facts for ref in fact.refs):
        return None, "EVENT_EVIDENCE_REQUIRED"
    if source_required and "source" not in kinds.values():
        return None, "SOURCE_EVIDENCE_REQUIRED"
    return report.model_dump(exclude_none=True), None
