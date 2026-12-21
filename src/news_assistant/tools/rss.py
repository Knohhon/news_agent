"""Bind RSS to a fresh source registry for every run."""

import asyncio
from datetime import UTC, datetime

from news_assistant.news.sources import SourceRegistry
from news_assistant.providers.public_http import DownloadError
from news_assistant.providers.rss import RSSProvider
from news_assistant.tools.contracts import Contract, ErrorCode, SearchRSSArgs, ToolError, ToolResult
from news_assistant.tools.registry import ToolDefinition, ToolRegistry
from news_assistant.tools.results import search_results


def rss_definition(provider: RSSProvider, sources: SourceRegistry) -> ToolDefinition:
    async def search(args: Contract) -> ToolResult:
        assert isinstance(args, SearchRSSArgs)
        ids = list(provider.feeds) if args.feed_ids is None else list(dict.fromkeys(args.feed_ids))
        if not ids or any(i not in provider.feeds for i in ids):
            return ToolResult(
                ok=False,
                error=ToolError(
                    code=ErrorCode.INVALID_ARGUMENTS, message="Unknown or empty feed selection."
                ),
            )
        warnings = []
        matches = []
        failures = []
        query = (args.query or "").strip().casefold()
        # Leave time for assembling partial results before the executor's 15 s timeout.
        cutoff = asyncio.get_running_loop().time() + 13
        for index, feed_id in enumerate(ids):
            try:
                async with asyncio.timeout_at(cutoff):
                    items = await provider.read(feed_id)
            except TimeoutError:
                if len(failures) == index:
                    return ToolResult(
                        ok=False,
                        error=ToolError(code=ErrorCode.TIMEOUT, message="RSS time limit reached."),
                    )
                warnings.append("RSS time limit reached. Some feeds were skipped.")
                break
            except DownloadError as exc:
                failures.append(exc.code)
                warnings.append(f"{feed_id}: {exc.code.value}")
                continue
            for item in items:
                if item.published_at and not args.since <= item.published_at < args.until:
                    continue
                if query in f"{item.title} {item.snippet}".casefold():
                    matches.append(item)
        if len(failures) == len(ids):
            return ToolResult(
                ok=False, error=ToolError(code=failures[0], message="No feeds available.")
            )
        matches.sort(key=lambda i: i.published_at or datetime.min.replace(tzinfo=UTC), reverse=True)
        return search_results(matches, sources, args.limit, warnings)

    description = "Search RSS by UTC window and optional substring. Feed IDs: " + ", ".join(
        provider.feeds
    )
    return ToolDefinition("search_rss", description, SearchRSSArgs, handler=search)


def rss_tools(provider: RSSProvider, sources: SourceRegistry) -> ToolRegistry:
    return ToolRegistry((rss_definition(provider, sources),))
