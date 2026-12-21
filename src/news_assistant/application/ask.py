"""One developer CLI request with a model probe, local audit and Langfuse delivery."""

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from news_assistant.agent.loop import NewsAgent
from news_assistant.application.model_check import check_model
from news_assistant.config import AppSettings, ConfigError
from news_assistant.providers.chat import ChatProvider
from news_assistant.providers.gateway import ModelProviderError
from news_assistant.providers.rss import RSSProvider, load_feeds
from news_assistant.providers.tavily import TavilyProvider
from news_assistant.telemetry.audit import AuditError, AuditJournal
from news_assistant.telemetry.exporter import RemoteDelivery
from news_assistant.telemetry.langfuse_exporter import (
    LangfuseCredentials,
    LangfuseExporter,
    TelemetrySetupError,
)
from news_assistant.telemetry.redaction import Redactor
from news_assistant.telemetry.tracing import Telemetry
from news_assistant.tools.search import search_tools


def _credentials(endpoint: str, local: bool) -> LangfuseCredentials:
    if not local:
        return LangfuseCredentials.from_environment(endpoint)
    if endpoint.rstrip("/") != "http://localhost:3000":
        raise TelemetrySetupError("Local credentials require the default endpoint.")
    values = {}
    try:
        for line in Path("infra/langfuse/.env").read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name in {"LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"}:
                values[name] = value
    except (OSError, UnicodeError):
        raise TelemetrySetupError("Missing local Langfuse configuration.") from None
    return LangfuseCredentials.from_environment(endpoint, values)


async def ask(
    settings: AppSettings,
    question: str,
    feeds: Path,
    directory: Path,
    *,
    with_web: bool,
    local_langfuse: bool,
) -> int:
    llm, tracing = settings.llm, settings.telemetry
    web_key = os.environ.get("TAVILY_API_KEY", "") if with_web else ""
    try:
        # Check the window before incurring the model probe cost.
        datetime.now(UTC) - timedelta(hours=settings.news.period_hours)
        provider, key = ChatProvider.from_settings(llm)
        rss = RSSProvider(load_feeds(feeds))
    except OverflowError:
        print("Недопустимый период поиска.", file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        web = TavilyProvider(web_key) if with_web else None
    except ValueError:
        print("Для --with-web задайте TAVILY_API_KEY.", file=sys.stderr)
        return 2
    try:
        credentials = _credentials(tracing.langfuse_base_url, local_langfuse)
    except TelemetrySetupError:
        print(
            "Проверьте настройки Langfuse. Для локального стека используйте --local-langfuse.",
            file=sys.stderr,
        )
        return 2

    secrets = (key, web_key, credentials.public_key, credentials.secret_key)
    if any(secret and secret in question for secret in secrets):
        print("Запрос содержит ключ доступа.", file=sys.stderr)
        return 2
    try:
        with AuditJournal(
            directory / "audit.sqlite3",
            directory / "audit.jsonl",
            redactor=Redactor(secrets=secrets),
            max_bytes=tracing.log_max_bytes,
            backup_count=tracing.log_backup_count,
        ) as journal:
            journal.recover_interrupted()
            try:
                delivery = RemoteDelivery(LangfuseExporter(credentials))
            except Exception:
                # A failed exporter must not disable mandatory local audit.
                delivery = None
            telemetry = Telemetry(journal, delivery, capture_content=tracing.capture_remote_content)
            try:
                await check_model(llm, provider, telemetry)
                agent = NewsAgent(
                    llm,
                    provider,
                    lambda sources: search_tools(sources, rss=rss, web=web),
                    telemetry,
                    news=settings.news,
                )
                result = await agent.run(question)
            finally:
                flushed = telemetry.close(timeout_s=10)
                if delivery is None or not flushed:
                    print("Langfuse: degraded. Доставка не подтверждена.", file=sys.stderr)
    except AuditError:
        print("Сбой обязательного локального аудита.", file=sys.stderr)
        return 1
    except (TimeoutError, ModelProviderError):
        print("Модель не прошла проверку вызова инструментов.", file=sys.stderr)
        return 1
    print(
        f"run_id={result.context.run_id} trace_id={result.context.trace_id} status={result.status}",
        file=sys.stderr,
    )
    output = str(result.output)
    for secret in filter(None, secrets):
        output = output.replace(secret, "[REDACTED]")
    print(output)
    return 0 if result.status == "success" else 1
