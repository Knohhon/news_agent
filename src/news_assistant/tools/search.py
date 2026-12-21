"""Bind available search handlers to the same per-run source registry."""

from typing import Protocol

from news_assistant.news.sources import Publication, SourceRegistry
from news_assistant.providers.public_http import DownloadError
from news_assistant.providers.rss import RSSProvider
from news_assistant.tools.article import article_definition
from news_assistant.tools.contracts import Contract, SearchWebArgs, ToolError, ToolResult
from news_assistant.tools.registry import ToolDefinition, ToolRegistry
from news_assistant.tools.results import search_results
from news_assistant.tools.rss import rss_definition


class WebProvider(Protocol):
    async def search(self, args: SearchWebArgs) -> tuple[list[Publication], list[str]]: ...


def search_tools(
    sources: SourceRegistry, *, rss: RSSProvider | None = None, web: WebProvider | None = None
) -> ToolRegistry:
    definitions = []
    if rss is not None:
        definitions.append(rss_definition(rss, sources))
    if web is not None:

        async def search(args: Contract) -> ToolResult:
            assert isinstance(args, SearchWebArgs)
            try:
                items, warnings = await web.search(args)
            except DownloadError as exc:
                return ToolResult(
                    ok=False, error=ToolError(code=exc.code, message="Web search failed.")
                )
            return search_results(items, sources, args.limit, warnings)

        definitions.append(
            ToolDefinition(
                "search_web",
                "Search public news. Dates may be estimates.",
                SearchWebArgs,
                handler=search,
            )
        )
    if definitions:
        definitions.append(article_definition(sources))
    return ToolRegistry(tuple(definitions))
