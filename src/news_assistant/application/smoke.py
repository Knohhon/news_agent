"""Frozen bootstrap workflow, explicitly not a production LLM or agent loop."""

from dataclasses import replace

from pydantic import JsonValue

from news_assistant.application.runner import RequestRunner, RunContext, RunResult
from news_assistant.providers.gateway import ModelGateway, ModelReply
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import Contract, ToolResult
from news_assistant.tools.executor import ToolCall, ToolExecutor
from news_assistant.tools.registry import DEFAULT_TOOLS, ToolRegistry


class _ScriptedProvider:
    def __init__(self) -> None:
        self.replies = iter(
            (
                ModelReply(
                    tool_calls=[
                        ToolCall(
                            id="fixture-1", name="read_article", arguments='{"source_id":"src_1"}'
                        ),
                        ToolCall(
                            id="fixture-2", name="read_article", arguments='{"url":"blocked"}'
                        ),
                        ToolCall(
                            id="fixture-3", name="read_article", arguments='{"source_id":"src_2"}'
                        ),
                    ],
                    finish_reason="tool_calls",
                    input_tokens=10,
                    output_tokens=5,
                ),
                ModelReply(content="Bootstrap smoke completed.", input_tokens=20, output_tokens=8),
            )
        )

    async def complete(self, *, model, messages, tools) -> ModelReply:
        return next(self.replies)


async def run_smoke(telemetry: Telemetry) -> RunResult:
    async def read_fixture(args: Contract) -> ToolResult:
        return ToolResult(ok=True, data=[{"title": "Frozen bootstrap news", "source_id": "src_1"}])

    registry = ToolRegistry(
        tuple(
            replace(definition, handler=read_fixture)
            if definition.name == "read_article"
            else definition
            for definition in DEFAULT_TOOLS
        )
    )

    async def workflow(context: RunContext) -> str:
        executor = ToolExecutor(registry, telemetry, run_id=context.run_id)
        gateway = ModelGateway(_ScriptedProvider(), telemetry)
        messages: list[dict[str, JsonValue]] = [
            {"role": "user", "content": "Synthetic bootstrap request."}
        ]
        # Three attempts: success, rejected arguments, success. No network or API keys.
        generation = await gateway.complete(
            context,
            model="mock-bootstrap",
            messages=messages,
            tools=registry.available_schemas(),
            round_number=1,
        )
        tool_context = context.tool_context(generation.operation_id, generation.span_id)
        messages.append(
            {
                "role": "assistant",
                "content": generation.reply.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments},
                    }
                    for call in generation.reply.tool_calls
                ],
            }
        )
        for call in generation.reply.tool_calls:
            execution = await executor.execute(call, tool_context)
            messages.append(execution.as_message())
        final = await gateway.complete(
            context,
            model="mock-bootstrap",
            messages=messages,
            tools=registry.available_schemas(),
            round_number=2,
        )
        return final.reply.content

    return await RequestRunner(telemetry).run("Synthetic bootstrap request.", workflow)
