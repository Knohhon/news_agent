"""Allowlisted tool definitions; handlers are added in the agent-core milestone."""

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from news_assistant.tools.contracts import (
    Contract,
    ErrorCode,
    GetDigestArgs,
    ReadArticleArgs,
    SaveFeedbackArgs,
    SearchArxivArgs,
    SearchGithubArgs,
    SearchMemoryArgs,
    SearchRSSArgs,
    SearchWebArgs,
    ToolError,
    ToolResult,
)


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    arguments: type[Contract]
    timeout_s: float = 15.0
    side_effect_policy: Literal["read_only", "propose_feedback"] = "read_only"

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.arguments.model_json_schema(),
            },
        }


DEFAULT_TOOLS = (
    ToolDefinition("search_rss", "Find publications in configured RSS feeds.", SearchRSSArgs),
    ToolDefinition("search_web", "Search public web sources.", SearchWebArgs),
    ToolDefinition("read_article", "Read an already registered source ID.", ReadArticleArgs),
    ToolDefinition("search_arxiv", "Find arXiv preprints.", SearchArxivArgs),
    ToolDefinition("search_github", "Find public repositories or releases.", SearchGithubArgs),
    ToolDefinition("search_memory", "Search the current user's local memory.", SearchMemoryArgs),
    ToolDefinition("get_digest", "Retrieve a saved digest.", GetDigestArgs),
    ToolDefinition(
        "save_feedback",
        "Propose a preference update for confirmation.",
        SaveFeedbackArgs,
        side_effect_policy="propose_feedback",
    ),
)


class ToolRegistry:
    def __init__(self, definitions: tuple[ToolDefinition, ...] = DEFAULT_TOOLS):
        self._definitions = {definition.name: definition for definition in definitions}
        if len(self._definitions) != len(definitions):
            raise ValueError("Duplicate tool names.")

    def schemas(self) -> list[dict[str, Any]]:
        return [definition.schema() for definition in self._definitions.values()]

    def parse_call(self, name: str, arguments_json: str) -> Contract | ToolResult:
        """Validate only; callers must audit attempts before calling this method."""
        definition = self._definitions.get(name)
        if definition is None:
            return self._error(ErrorCode.NOT_FOUND, "Unknown tool.")
        if len(arguments_json.encode("utf-8")) > 16_384:
            return self._error(ErrorCode.INVALID_ARGUMENTS, "Arguments exceed size limit.")
        try:
            return definition.arguments.model_validate_json(arguments_json)
        except ValidationError:
            return self._error(ErrorCode.INVALID_ARGUMENTS, "Invalid tool arguments.")

    @staticmethod
    def _error(code: ErrorCode, message: str) -> ToolResult:
        return ToolResult(ok=False, error=ToolError(code=code, message=message))
