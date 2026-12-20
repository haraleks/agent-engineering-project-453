"""Цикл модели поверх Runner из SDK, общий для расследования и исправления."""

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from agents import (
    Agent,
    FunctionTool,
    MaxTurnsExceeded,
    Model,
    ModelResponse,
    RunConfig,
    RunHooks,
    Runner,
)
from agents.exceptions import AgentsException
from agents.run_config import ToolErrorFormatterArgs
from agents.tool_context import ToolContext
from anthropic import APIError as AnthropicError
from openai import APIError as OpenAIError

from .contracts import Config, to_json
from .incidents import incident_key
from .journal import Journal
from .reports import ReportSchema, unproven, validate_report
from .tools import ToolBox, tools_hash


@dataclass(frozen=True)
class Stage:
    name: str
    instructions: str
    task: dict[str, Any]
    # Отчёт исправления опирается на исходники, прочитанные при расследовании.
    source_required: bool = True


class StageStop(Exception):
    """Остановка этапа с кодом из контракта."""


class Meter(RunHooks[Any]):
    """Считает обращения к модели, токены и вызовы инструментов одного этапа."""

    def __init__(self, config: Config, journal: Journal | None) -> None:
        self.config = config
        self.journal = journal
        self.turns = 0
        self.calls = 0
        self.tools_exhausted = False
        self.input_tokens: int | None = 0
        self.output_tokens: int | None = 0
        self.requested: dict[str, str] = {}

    async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
        if self.tools_exhausted:
            raise StageStop("TOOL_BUDGET")
        if self.turns >= self.config.max_model_calls:
            raise StageStop("MODEL_BUDGET")
        self.turns += 1

    async def on_llm_end(self, context: Any, agent: Any, response: ModelResponse) -> None:
        usage = response.usage
        # SDK заполняет отсутствующий учёт нулями, поэтому ноль запросов означает «неизвестно».
        known = usage.requests > 0
        if known and self.input_tokens is not None and self.output_tokens is not None:
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens
        else:
            self.input_tokens = self.output_tokens = None

        requested = {
            item.call_id: item.arguments for item in response.output if item.type == "function_call"
        }
        self.requested.update(requested)
        if self.journal:
            self.journal.write(
                "model",
                turn=self.turns,
                calls=len(requested),
                inputTokens=usage.input_tokens if known else None,
                outputTokens=usage.output_tokens if known else None,
            )
        has_text = any(
            getattr(part, "text", "")
            for item in response.output
            if item.type == "message"
            for part in item.content
        )
        if not requested and not has_text:
            raise StageStop("EMPTY_MODEL_REPLY")

    def spend_call(self) -> bool:
        if self.calls >= self.config.max_tool_calls:
            self.tools_exhausted = True
            return False
        self.calls += 1
        return True


def _run_tool(box: ToolBox, meter: Meter, name: str, raw_arguments: str) -> str:
    if not meter.spend_call():
        return to_json({"ok": False, "error": "TOOL_BUDGET"})
    try:
        arguments = json.loads(raw_arguments or "{}")
    except ValueError:
        arguments = raw_arguments
    return to_json(box.call(name, arguments))


def _sdk_tools(box: ToolBox, meter: Meter) -> list[FunctionTool]:
    # Вызовы одного ответа SDK начинает одновременно. Проверки должны видеть уже записанный файл.
    queue = asyncio.Lock()

    async def invoke(context: ToolContext[Any], raw_arguments: str) -> str:
        async with queue:
            work = asyncio.ensure_future(
                asyncio.to_thread(_run_tool, box, meter, context.tool_name, raw_arguments)
            )
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # Поток не прервать. Он сам завершит команду приложения, увидев этот флаг.
                box.stop.set()
                await asyncio.wait([work])
                raise

    return [
        FunctionTool(
            name=definition["name"],
            description=definition["description"],
            params_json_schema=definition["parameters"],
            on_invoke_tool=invoke,
        )
        for definition in box.definitions
    ]


def _rejection(code: str, box: ToolBox) -> dict[str, str]:
    message = {
        "rejected": code,
        "availableEvidence": list(box.known_evidence()),
        "instruction": "Исправь отчёт. Заполни все поля, в check каждой гипотезы опиши "
        "словами действие и ожидаемый результат. Ссылайся только на полученные id. "
        "Если оснований не хватает, сначала прочитай недостающие данные.",
    }
    return {"role": "user", "content": to_json(message)}


async def _loop(
    stage: Stage, box: ToolBox, model: Model, config: Config, meter: Meter, errors: list[str]
) -> dict[str, Any]:
    key = incident_key(box.event)

    def unknown_tool(failure: ToolErrorFormatterArgs[Any]) -> str | None:
        if failure.kind != "tool_not_found":
            return None
        raw_arguments = meter.requested.get(failure.call_id, "{}")
        return _run_tool(box, meter, failure.tool_name, raw_arguments)

    agent = Agent(
        name=stage.name,
        instructions=stage.instructions,
        model=model,
        tools=_sdk_tools(box, meter),
        output_type=ReportSchema(),
    )
    run_config = RunConfig(
        tracing_disabled=True,
        tool_not_found_behavior="return_error_to_model",
        tool_error_formatter=unknown_tool,
    )
    task = {
        **stage.task,
        "eventId": box.event["event_id"],
        "incidentKey": key,
        "route": box.event["tags"]["route"],
    }
    history: list[Any] = [{"role": "user", "content": to_json(task)}]
    while True:
        if meter.turns >= config.max_turns:
            raise StageStop("TURN_BUDGET")
        result = await Runner.run(
            agent,
            history,
            max_turns=config.max_turns - meter.turns,
            hooks=meter,
            run_config=run_config,
        )
        evidence = box.known_evidence().values()
        report, code = validate_report(result.final_output, evidence, key, stage.source_required)
        if meter.journal:
            # Ссылки отчёта сверяются с evidence в записях tool выше по журналу.
            claims = [*report["facts"], *report["hypotheses"]] if report else []
            refs = sorted({ref for claim in claims for ref in claim["refs"]})
            # Без этого по журналу не понять, за что отклонён отчёт.
            problems = {} if report else unproven(result.final_output, evidence)
            accepted = report is not None
            meter.journal.write("report", accepted=accepted, error=code, refs=refs, **problems)
        if report is not None:
            return report
        errors.append(str(code))
        history = [*result.to_input_list(), _rejection(str(code), box)]


async def _run_stage(
    stage: Stage, box: ToolBox, model: Model, config: Config, journal: Journal | None
) -> dict[str, Any]:
    meter = Meter(config, journal)
    errors: list[str] = []
    report: dict[str, Any] | None = None
    detail: str | None = None
    box.deadline = time.monotonic() + config.timeout_ms / 1000
    try:
        async with asyncio.timeout(config.timeout_ms / 1000):
            report = await _loop(stage, box, model, config, meter, errors)
        stop = "COMPLETE"
    except StageStop as error:
        stop = str(error)
    except MaxTurnsExceeded:
        stop = "TOOL_BUDGET" if meter.tools_exhausted else "TURN_BUDGET"
    except TimeoutError:
        stop = "TIME_BUDGET"
    except (AnthropicError, OpenAIError, AgentsException) as error:
        # Текст ошибки провайдера может содержать часть ключа, сохраняем только тип и статус.
        stop = "MODEL_ERROR"
        status = getattr(error, "status_code", None)
        detail = f"{type(error).__name__} {status or ''}".strip()
        # Причина остановки Claude (refusal, max_tokens) секретов не содержит.
        reason = re.fullmatch(r"stop_reason=\w+", str(error))
        detail = f"{detail} {reason[0]}" if reason else detail
    finally:
        await model.close()

    result = {
        "stop": stop,
        "report": report,
        "validationErrors": errors,
        "evidence": list(box.evidence.values()),
        "trace": box.trace,
        "calls": meter.calls,
        "turns": meter.turns,
        "inputTokens": meter.input_tokens if meter.turns else 0,
        "outputTokens": meter.output_tokens if meter.turns else 0,
        "costUsd": None,
        "toolsHash": tools_hash(box.definitions),
    }
    if detail:
        result["detail"] = detail
    return result


def run_stage(
    stage: Stage, box: ToolBox, model: Model, config: Config, journal: Journal | None = None
) -> dict[str, Any]:
    if journal:
        box.on_call = journal.tool
    return asyncio.run(_run_stage(stage, box, model, config, journal))
