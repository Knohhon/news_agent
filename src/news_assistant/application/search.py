"""Local diagnostics for search tools, independent of the model service."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from news_assistant.application.runner import RequestRunner, RunContext
from news_assistant.config import AppSettings, ConfigError
from news_assistant.news.sources import SourceRegistry
from news_assistant.providers.rss import RSSProvider, load_feeds
from news_assistant.providers.tavily import TavilyProvider
from news_assistant.telemetry.audit import AuditError, AuditJournal
from news_assistant.telemetry.redaction import Redactor
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.contracts import ReadArticleArgs, SearchRSSArgs, SearchWebArgs, ToolResult
from news_assistant.tools.executor import ExecutionContext, ToolCall, ToolExecutor
from news_assistant.tools.registry import ToolRegistry
from news_assistant.tools.search import search_tools


async def run_rss(
    settings: AppSettings,
    path: Path,
    query: str | None,
    ids: list[str] | None,
    directory: Path,
    *,
    read: int | None = None,
) -> int:
    try:
        provider = RSSProvider(load_feeds(path))
        until = datetime.now(UTC)
        args = SearchRSSArgs(
            query=query,
            feed_ids=ids,
            until=until,
            since=until - timedelta(hours=settings.news.period_hours),
            limit=min(20, settings.news.max_items),
        )
    except (ConfigError, ValidationError, OverflowError):
        print("Проверьте список RSS, период и аргументы поиска.")
        return 2

    return await _execute(
        settings,
        directory,
        search_tools(SourceRegistry(), rss=provider),
        "search_rss",
        args,
        read=read,
    )


async def run_web(
    settings: AppSettings, query: str, directory: Path, *, read: int | None = None
) -> int:
    key = os.environ.get("TAVILY_API_KEY", "")
    try:
        provider = TavilyProvider(key)
    except ValueError:
        print("Задайте TAVILY_API_KEY в окружении.")
        return 2
    try:
        until = datetime.now(UTC)
        args = SearchWebArgs(
            query=query.strip(),
            until=until,
            since=until - timedelta(hours=settings.news.period_hours),
            limit=min(20, settings.news.max_items),
        )
    except (ValidationError, OverflowError):
        print("Проверьте период и текст поиска.")
        return 2
    return await _execute(
        settings,
        directory,
        search_tools(SourceRegistry(), web=provider),
        "search_web",
        args,
        secrets=(key,),
        read=read,
    )


async def _execute(
    settings: AppSettings,
    directory: Path,
    registry: ToolRegistry,
    name: str,
    args: SearchRSSArgs | SearchWebArgs,
    *,
    secrets: tuple[str, ...] = (),
    read: int | None = None,
) -> int:
    async def workflow(context: RunContext):
        executor = ToolExecutor(registry, telemetry, run_id=context.run_id)
        direct = ExecutionContext(
            session_id=context.session_id,
            run_id=context.run_id,
            trace_id=context.trace_id,
            parent_span_id=context.request_span_id,
            llm_call_id=None,
        )

        async def execute(call: ToolCall) -> ToolResult:
            execution = await executor.execute(call, direct)
            if execution.result.error:
                raise SearchFailure(f"{call.name}: {execution.result.error.code.value}")
            return execution.result

        result = await execute(
            ToolCall(id="search-cli", name=name, arguments=args.model_dump_json())
        )
        if read is not None:
            if read > len(result.data):
                raise SearchFailure("No result at the requested position.")
            article_args = ReadArticleArgs(source_id=result.data[read - 1]["source_id"])
            result = await execute(
                ToolCall(
                    id="read-cli", name="read_article", arguments=article_args.model_dump_json()
                )
            )
        return result.model_dump(mode="json")

    try:
        with AuditJournal(
            directory / "audit.sqlite3",
            directory / "audit.jsonl",
            redactor=Redactor(secrets=secrets),
            max_bytes=settings.telemetry.log_max_bytes,
            backup_count=settings.telemetry.log_backup_count,
        ) as journal:
            journal.recover_interrupted()
            telemetry = Telemetry(journal, None)
            run = await RequestRunner(telemetry).run(name, workflow)
    except AuditError:
        print("Не удалось записать локальный аудит.")
        return 1
    except SearchFailure as exc:
        print(f"Ошибка ({exc}).")
        return 1
    print(ToolResult.model_validate(run.output).model_dump_json(indent=2))
    return 0


class SearchFailure(Exception):
    """Only receives a fixed tool error code."""
