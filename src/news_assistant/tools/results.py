"""Bound search output before sending it to the agent."""

import json

from news_assistant.news.sources import Publication, SourceRegistry
from news_assistant.tools.contracts import ToolResult


def search_results(
    matches: list[Publication], sources: SourceRegistry, limit: int, warnings: list[str]
) -> ToolResult:
    data = []
    seen = set()
    remaining_bytes = 60_000
    for item in matches:
        if item.url in seen:
            continue
        seen.add(item.url)
        row = item.model_dump(mode="json")
        remaining_bytes -= len(json.dumps(row, ensure_ascii=False).encode()) + 64
        if remaining_bytes < 0:
            warnings.append("Search output truncated.")
            break
        data.append({"source_id": sources.register(item), **row})
        if len(data) >= limit:
            break
    if any(row["date_confidence"] != "confirmed" for row in data):
        warnings.append("Some publication dates are estimated, updated or unknown.")
    return ToolResult(ok=True, data=data, warnings=warnings)
