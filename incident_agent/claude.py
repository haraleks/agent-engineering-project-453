"""Claude как модель OpenAI Agents SDK, через официальный SDK Anthropic."""

import json
from typing import Any

from agents import FunctionTool, Model, ModelResponse, Usage
from agents.exceptions import ModelBehaviorError
from anthropic import AsyncAnthropic
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from .contracts import to_json

MAX_OUTPUT_TOKENS = 16_000


class ClaudeModel(Model):
    """Переводит историю Runner в Messages API и обратно.

    Экземпляр живёт один запуск: он хранит исходные ответы Claude. Блоки thinking нужно
    возвращать без изменений, а в формате истории OpenAI для них нет места.
    """

    def __init__(self, model: str, timeout_seconds: float) -> None:
        self.model = model
        # Скрытые повторы клиента обошли бы лимит обращений к модели.
        self._client = AsyncAnthropic(max_retries=0, timeout=timeout_seconds)
        self._answers: dict[str, Any] = {}

    async def close(self) -> None:
        await self._client.close()

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[Any],
        model_settings: Any,
        tools: list[Any],
        output_schema: Any,
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "messages": self._messages(input),
            "tools": [_tool(tool) for tool in tools],
            # История только дописывается, поэтому её начало читается из кеша.
            "cache_control": {"type": "ephemeral"},
        }
        if system_instructions:
            request["system"] = system_instructions
        if output_schema is not None and not output_schema.is_plain_text():
            schema = {"type": "json_schema", "schema": output_schema.json_schema()}
            request["output_config"] = {"format": schema}
        answer = await self._client.messages.create(**request)

        # Отказ и обрезанный ответ нельзя принимать за отчёт или исполнять как вызов.
        if answer.stop_reason not in {"end_turn", "tool_use"}:
            raise ModelBehaviorError(f"stop_reason={answer.stop_reason}")
        usage = answer.usage
        return ModelResponse(
            output=self._output(answer),
            usage=Usage(
                requests=1,
                input_tokens=usage.input_tokens
                + (usage.cache_creation_input_tokens or 0)
                + (usage.cache_read_input_tokens or 0),
                output_tokens=usage.output_tokens,
            ),
            response_id=None,
        )

    def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def _output(self, answer: Any) -> list[Any]:
        calls = [block for block in answer.content if block.type == "tool_use"]
        if calls:
            for index, block in enumerate(calls):
                # Ответ целиком восстановит первый вызов, остальные уже входят в него.
                self._answers[block.id] = answer.content if index == 0 else None
            return [
                ResponseFunctionToolCall(
                    type="function_call",
                    call_id=block.id,
                    name=block.name,
                    arguments=to_json(block.input),
                )
                for block in calls
            ]
        text = "".join(block.text for block in answer.content if block.type == "text")
        if not text:
            return []
        self._answers[answer.id] = answer.content
        return [
            ResponseOutputMessage(
                id=answer.id,
                type="message",
                role="assistant",
                status="completed",
                content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
            )
        ]

    def _messages(self, history: str | list[Any]) -> list[dict[str, Any]]:
        if isinstance(history, str):
            return [{"role": "user", "content": history}]
        messages: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for item in history:
            if item.get("type") == "function_call_output":
                # Результаты одного ответа модели обязаны идти одним сообщением.
                if not results:
                    messages.append({"role": "user", "content": results})
                results.append(_tool_result(item))
                continue
            results = []
            if item.get("type") == "function_call":
                answer = self._answers[item["call_id"]]
                if answer is not None:
                    messages.append({"role": "assistant", "content": answer})
            elif item.get("role") == "assistant":
                messages.append({"role": "assistant", "content": self._answers[item["id"]]})
            else:
                messages.append({"role": "user", "content": item["content"]})
        return messages


def _tool(tool: FunctionTool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.params_json_schema,
        "strict": True,
    }


def _tool_result(item: dict[str, Any]) -> dict[str, Any]:
    output = item["output"]
    return {
        "type": "tool_result",
        "tool_use_id": item["call_id"],
        "content": output,
        "is_error": json.loads(output).get("ok") is False,
    }
