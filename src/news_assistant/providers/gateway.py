"""Instrumented provider boundary; production HTTP adapters belong to M1."""

from dataclasses import dataclass
from typing import Protocol

from pydantic import Field, JsonValue

from news_assistant.application.runner import RunContext
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import Contract
from news_assistant.tools.executor import ToolCall


class ModelReply(Contract):
    content: str = Field(default="", max_length=65_536)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=16)
    finish_reason: str = Field(default="stop", max_length=100)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class ModelProvider(Protocol):
    async def complete(
        self,
        *,
        model: str,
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
        messages: list[dict[str, JsonValue]],
        tools: list[dict[str, JsonValue]],
        round_number: int,
        attempt: int = 1,
    ) -> ModelExecution:
        if round_number < 1 or attempt < 1:
            raise ValueError("Round and attempt must be positive.")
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
                "input": messages,
            },
        ) as operation:
            reply = await self.provider.complete(model=model, messages=messages, tools=tools)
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
