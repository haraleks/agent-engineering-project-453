"""Типы входных данных из docs/contracts.md."""

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel


class Refusal(Exception):
    """Ожидаемый отказ с кодом из контракта."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code = code
        self.detail = detail

    def as_error(self) -> dict[str, Any]:
        result = {"error": self.code}
        if self.detail:
            result["detail"] = self.detail
        return result


class Contract(BaseModel):
    """Поля в JSON записаны в camelCase, лишние поля не мешают разбору."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class Repository(Contract):
    url: str | None = None
    # Для files это любая метка ревизии, SHA для клонирования проверяет open_workspace.
    ref: str | None = None
    files: dict[str, str] | None = None


class Config(Contract):
    max_turns: int = Field(25, ge=1)
    max_tool_calls: int = Field(50, ge=0)
    max_model_calls: int = Field(40, ge=1)
    timeout_ms: int = Field(600_000, ge=1)
    output_bytes: int = Field(26_000, ge=1)
    system: str | None = None


class ScriptedCall(Contract):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelReply(Contract):
    calls: list[ScriptedCall] = Field(default_factory=list)
    report: Any = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class ModelConfig(Contract):
    provider: Literal["anthropic", "openai", "scripted"]
    id: str | None = None
    replies: list[ModelReply] = Field(default_factory=list)


class GitHubTarget(Contract):
    repository: str
    base: str = "main"
    api_base: str | None = None
    ci_timeout_ms: int = Field(300_000, ge=0)


class EventTags(Contract):
    route: str


class EventCore(Contract):
    """Поля события, без которых расследование невозможно. Само событие хранится целиком."""

    event_id: str = Field(alias="event_id", pattern=r"^[\w.:-]{1,128}$")
    release: str = Field(min_length=1)
    tags: EventTags


class RunInput(Contract):
    repository: Repository
    event: dict[str, Any]
    # Обязательна для всех фаз, кроме ci.
    model: ModelConfig | None = None
    config: Config = Field(default_factory=Config)
    github: GitHubTarget | None = None
    dry_run: bool = False
    phase: Literal["investigate", "repair", "ci"] = "repair"
    state_path: str | None = None


# Описания этих классов ушли бы модели вместе со схемой, поэтому пояснения оставлены здесь.
# Строгие типы нужны, чтобы строка в refs не превратилась в список.
class Claim(BaseModel):
    model_config = ConfigDict(strict=True)

    claim: str
    refs: list[str]


class Hypothesis(Claim):
    # Без пояснения модель однажды вернула в этом поле "1".
    check: str = Field(
        description="Действие и ожидаемый результат, которые подтвердят или опровергнут гипотезу"
    )


class Report(BaseModel):
    model_config = ConfigDict(strict=True)

    incidentKey: str
    title: str
    facts: list[Claim]
    hypotheses: list[Hypothesis]
    questions: list[str]
    action: str
    decision: Literal["repair", "needs_context"] | None = None


def parse[T: BaseModel](model: type[T], value: Any) -> T:
    """Разбирает вход и называет только путь к ошибке, само значение в ответ не попадает."""
    try:
        return model.model_validate(value)
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        path = ".".join(str(part) for part in first["loc"])
        raise Refusal("INVALID_INPUT", f"{path}: {first['msg']}") from None


def parse_event(value: Any) -> dict[str, Any]:
    parse(EventCore, value)
    return value


def to_json(value: Any) -> str:
    """Тот же вид JSON, что у JSON.stringify, иначе хеши разойдутся с контрактом."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(to_json(value).encode("utf-8", "surrogatepass")).hexdigest()
