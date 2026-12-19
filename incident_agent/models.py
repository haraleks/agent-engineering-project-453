"""Настоящая и подставная модели за одним интерфейсом SDK."""

import os
from collections.abc import Callable
from typing import Any

from agents import Model, ModelResponse, OpenAIProvider, Usage
from openai import AsyncOpenAI
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from .claude import ClaudeModel
from .contracts import Config, ModelConfig, ModelReply, Refusal, to_json


class ScriptedModel(Model):
    """Отдаёт заданные ответы. Цикл, инструменты и проверка отчёта остаются настоящими."""

    def __init__(self, replies: list[ModelReply]) -> None:
        self._replies = replies
        self._turn = 0

    async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
        self._turn += 1
        position = min(self._turn, len(self._replies)) - 1
        reply = self._replies[position] if self._replies else ModelReply()
        output: list[Any] = []
        if reply.calls:
            # SDK считает вызов с прежним call_id повтором и не исполняет его заново.
            # Номера хода и вызова делают id уникальным, иначе зацикливание было бы мнимым.
            output = [
                ResponseFunctionToolCall(
                    type="function_call",
                    call_id=f"{call.id}-{self._turn}-{index}",
                    name=call.name,
                    arguments=to_json(call.arguments),
                )
                for index, call in enumerate(reply.calls)
            ]
        elif reply.report is not None:
            text = ResponseOutputText(
                type="output_text", text=to_json(reply.report), annotations=[]
            )
            output = [
                ResponseOutputMessage(
                    id=f"message-{self._turn}",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[text],
                )
            ]
        known = reply.input_tokens is not None and reply.output_tokens is not None
        usage = Usage(
            requests=1 if known else 0,
            input_tokens=reply.input_tokens or 0,
            output_tokens=reply.output_tokens or 0,
        )
        return ModelResponse(output=output, usage=usage, response_id=None)

    def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


def mode_of(model: ModelConfig) -> str:
    return "mock" if model.provider == "scripted" else "live"


def check_model(model: ModelConfig) -> None:
    if model.provider == "scripted":
        return
    if not model.id:
        raise Refusal("INVALID_INPUT", "model.id is required")
    key = KEYS[model.provider]
    if not os.environ.get(key):
        raise Refusal("MODEL_KEY_REQUIRED", f"set {key}")


def create_model(model: ModelConfig, config: Config) -> Model:
    check_model(model)
    if model.provider == "scripted":
        return ScriptedModel(model.replies)
    timeout = config.timeout_ms / 1000
    if model.provider == "anthropic":
        return ClaudeModel(str(model.id), timeout)
    # Скрытые повторы клиента обошли бы лимит обращений к модели.
    client = AsyncOpenAI(max_retries=0, timeout=timeout)
    return OpenAIProvider(openai_client=client, use_responses=True).get_model(model.id)


def model_source(model: ModelConfig, config: Config) -> Callable[[], Model]:
    """Модель для каждого этапа. Скриптовая одна на весь проход: её ответы идут по очереди."""
    check_model(model)
    if model.provider == "scripted":
        scripted = create_model(model, config)
        return lambda: scripted
    # HTTP-клиент привязан к циклу событий этапа и закрывается вместе с ним.
    return lambda: create_model(model, config)
