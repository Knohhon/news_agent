"""Explicit developer check of a model's ability to use a tool result."""

import asyncio
from secrets import token_hex

from news_assistant.application.runner import RequestRunner, RunContext, RunResult
from news_assistant.config import LLMSettings
from news_assistant.providers.gateway import (
    ModelGateway,
    ModelProvider,
    ModelProviderError,
    estimate_tokens,
)
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import Contract, ToolResult
from news_assistant.tools.executor import ToolExecutor
from news_assistant.tools.registry import ToolDefinition, ToolRegistry

_REQUEST = "Call get_code exactly once with {}. Then reply with only the returned code."


async def check_model(
    settings: LLMSettings, provider: ModelProvider, telemetry: Telemetry
) -> RunResult:
    code = token_hex(8)

    async def get_code(args: Contract) -> ToolResult:
        return ToolResult(ok=True, data=[{"code": code}])

    registry = ToolRegistry(
        (ToolDefinition("get_code", "Return a test code.", Contract, handler=get_code),)
    )
    gateway = ModelGateway(provider, telemetry)

    async def probe(context: RunContext) -> str:
        executor = ToolExecutor(registry, telemetry, run_id=context.run_id, max_calls=1)
        messages = [{"role": "user", "content": _REQUEST}]
        remaining = settings.max_tokens_per_run
        async with asyncio.timeout(settings.deadline_s):
            for number in (1, 2):
                tools = registry.available_schemas() if number == 1 else []
                size = estimate_tokens(messages) + estimate_tokens(tools)
                limit = min(
                    128, settings.max_output_tokens, min(settings.context_tokens, remaining) - size
                )
                if limit < 1:
                    raise ModelProviderError("Insufficient model budget.")
                generation = await gateway.complete(
                    context,
                    model=settings.model,
                    messages=messages.copy(),
                    tools=tools,
                    round_number=number,
                    max_output_tokens=limit,
                )
                reply = generation.reply
                used_input, used_output = reply.usage_or_estimate(size)
                remaining -= used_input + used_output
                within_budget = (
                    remaining >= 0
                    and used_output <= limit
                    and used_input + used_output <= settings.context_tokens
                )
                parent = context.tool_context(generation.operation_id, generation.span_id)
                if (
                    within_budget
                    and number == 2
                    and not reply.tool_calls
                    and reply.finish_reason == "stop"
                    and reply.content.strip() == code
                ):
                    return "tool_calling_verified"
                valid = within_budget and number == 1 and len(reply.tool_calls) == 1
                messages.append(reply.as_message())
                for call in reply.tool_calls:
                    result = await executor.execute(call, parent, allow_dispatch=valid)
                    messages.append(result.as_message())
                    valid = valid and result.result.ok
                if not valid:
                    break
        raise ModelProviderError("Tool calling check failed.")

    return await RequestRunner(telemetry).run(_REQUEST, probe)
