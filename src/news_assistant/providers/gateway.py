"""Instrumented model provider boundary."""

import json
from dataclasses import dataclass
from typing import Protocol

from pydantic import Field, JsonValue

from news_assistant.application.runner import RunContext
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import Contract
from news_assistant.tools.executor import ToolCall


def estimate_tokens(value: object) -> int:
    # Provider-independent admission estimate until a model tokenizer is available.
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


class ModelProviderError(RuntimeError):
    """Safe provider diagnostic without HTTP bodies or credentials."""


class ModelReply(Contract):
    content: str = Field(default="", max_length=65_536)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=16)
    finish_reason: str = Field(default="stop", max_length=100)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)

    def usage_or_estimate(self, input_size: int) -> tuple[int, int]:
        output = self.output_tokens or estimate_tokens(
            self.model_dump(mode="json", include={"content", "tool_calls"})
        )
        return self.input_tokens or input_size, output

    def as_message(self) -> dict[str, JsonValue]:
        return {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.tool_calls
            ],
        }


class ModelProvider(Protocol):
    async def complete(
        self,
        *,
        model: str,
        max_output_tokens: int = 2048,
        messages: list[dict[str, JsonValue]],
        tools: list[dict[str, JsonValue]],
    ) -> ModelReply: ...


@dataclass(frozen=True)
class ModelExecution:
    reply: ModelReply
    operation_id: str
    span_id: str


class ModelGateway:
    def __init__(self, provider: ModelProvider, telemetry: Telemetry):
        self.provider = provider
        self.telemetry = telemetry

    async def complete(
        self,
        context: RunContext,
        *,
        model: str,
        max_output_tokens: int = 2048,
        messages: list[dict[str, JsonValue]],
        tools: list[dict[str, JsonValue]],
        round_number: int,
        attempt: int = 1,
    ) -> ModelExecution:
        if round_number < 1 or attempt < 1 or max_output_tokens < 1:
            raise ValueError("Round, attempt and output limit must be positive.")
        with self.telemetry.operation(
            "llm",
            session_id=context.session_id,
            run_id=context.run_id,
            trace_id=context.trace_id,
            parent_span_id=context.request_span_id,
            details={
                "model": model,
                "round": round_number,
                "attempt": attempt,
                # Tool responses are serialized JSON. Keep only the correlation ID in audit.
                "input": [
                    {"role": "tool", "tool_call_id": message.get("tool_call_id")}
                    if message.get("role") == "tool"
                    else message
                    for message in messages
                ],
            },
        ) as operation:
            reply = await self.provider.complete(
                model=model, messages=messages, tools=tools, max_output_tokens=max_output_tokens
            )
            if not isinstance(reply, ModelReply):
                raise TypeError("Provider returned an invalid completion.")
            # Validate again: adapters can mutate an already constructed model instance.
            reply = ModelReply.model_validate(reply.model_dump(mode="python"))
            operation.details.update(
                {
                    "finish_reason": reply.finish_reason,
                    "usage": {"input": reply.input_tokens, "output": reply.output_tokens},
                    "output": reply.model_dump(mode="json"),
                }
            )
            return ModelExecution(reply, operation.operation_id, operation.span_id)
