"""Composition root for future application services."""

import argparse
import asyncio
from collections.abc import Sequence
from pathlib import Path

from news_assistant.config import AppSettings, ConfigError, load_settings


def main(argv: Sequence[str] | None = None) -> int:
    """Validate settings offline unless a command is explicitly selected."""
    parser = argparse.ArgumentParser(description="News Assistant — bootstrap")
    parser.add_argument("--config", type=Path, help="User settings TOML file")
    parser.add_argument("--model", help="Override the configured LLM model")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ask", metavar="QUESTION", help="Run the agent with live model calls")
    parser.add_argument(
        "--with-web", action="store_true", help="Enable Tavily for --ask (uses credits)"
    )
    parser.add_argument(
        "--local-langfuse", action="store_true", help="Use local Docker credentials for --ask"
    )
    mode.add_argument("--rss", action="store_true", help="Search configured feeds without an LLM")
    mode.add_argument(
        "--web", action="store_true", help="Send --query to Tavily (uses API credits)"
    )
    parser.add_argument(
        "--read", type=int, metavar="N", help="Read result N (1-based) from --rss or --web"
    )
    parser.add_argument("--feeds", type=Path, default=Path("configs/feeds.toml"))
    parser.add_argument("--query", help="RSS substring or Tavily search query")
    parser.add_argument("--feed-id", action="append", help="Select an allowed RSS feed")
    mode.add_argument("--check-model", action="store_true", help="Send up to two live LLM requests")
    mode.add_argument(
        "--telemetry-smoke",
        choices=("offline", "langfuse"),
        help="Run synthetic bootstrap telemetry acceptance; never calls an LLM",
    )
    parser.add_argument("--data-dir", type=Path, help="Local audit directory for smoke checks")
    args = parser.parse_args(argv)
    overrides = {"llm": {"model": args.model}} if args.model is not None else None
    try:
        settings = load_settings(user_path=args.config, overrides=overrides)
    except ConfigError as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    if args.read is not None and (
        not (args.rss or args.web) or not 1 <= args.read <= min(settings.news.max_items, 20)
    ):
        parser.error("--read requires --rss or --web and a position within the search limit")
    if args.ask is not None:
        if not args.ask.strip() or args.query is not None or args.feed_id:
            parser.error("--ask requires a nonempty question without --query or --feed-id")
        from news_assistant.application.ask import ask

        try:
            return asyncio.run(
                ask(
                    settings,
                    args.ask.strip(),
                    args.feeds,
                    args.data_dir or Path("logs/agent"),
                    with_web=args.with_web,
                    local_langfuse=args.local_langfuse,
                )
            )
        except KeyboardInterrupt:
            return 130
    if args.with_web or args.local_langfuse:
        parser.error("--with-web and --local-langfuse require --ask")
    if args.web:
        if not args.query or not args.query.strip() or args.feed_id:
            parser.error("--web requires --query and does not accept --feed-id")
        from news_assistant.application.search import run_web

        return asyncio.run(
            run_web(settings, args.query, args.data_dir or Path("logs/web"), read=args.read)
        )
    if args.rss:
        from news_assistant.application.search import run_rss

        return asyncio.run(
            run_rss(
                settings,
                args.feeds,
                args.query,
                args.feed_id,
                args.data_dir or Path("logs/rss"),
                read=args.read,
            )
        )
    if args.check_model:
        if args.data_dir is None:
            parser.error("--check-model requires --data-dir")
        return asyncio.run(_check_model(settings, args.data_dir))
    if args.telemetry_smoke:
        if args.data_dir is None:
            parser.error("--telemetry-smoke requires --data-dir")
        return asyncio.run(_telemetry_smoke(settings, args.telemetry_smoke, args.data_dir))
    print("News Assistant: настройки проверены; сетевые запросы не выполнялись.")
    return 0


async def _telemetry_smoke(settings: AppSettings, profile: str, data_dir: Path) -> int:
    # Keep ordinary configuration validation offline and avoid constructing SDK clients.
    from news_assistant.application.smoke import run_smoke
    from news_assistant.telemetry.audit import AuditError, AuditJournal
    from news_assistant.telemetry.exporter import MemoryExporter, RemoteDelivery
    from news_assistant.telemetry.langfuse_exporter import (
        LangfuseCredentials,
        LangfuseExporter,
        TelemetrySetupError,
    )
    from news_assistant.telemetry.redaction import Redactor
    from news_assistant.telemetry.tracing import Telemetry

    credentials = None
    if profile == "langfuse":
        try:
            credentials = LangfuseCredentials.from_environment(settings.telemetry.langfuse_base_url)
        except TelemetrySetupError:
            print("Langfuse: not configured; задайте endpoint в TOML и credentials в окружении.")
            return 2
    redactor = Redactor(
        secrets=(credentials.public_key, credentials.secret_key) if credentials else ()
    )
    try:
        with AuditJournal(
            data_dir / "audit.sqlite3",
            data_dir / "audit.jsonl",
            redactor=redactor,
            max_bytes=settings.telemetry.log_max_bytes,
            backup_count=settings.telemetry.log_backup_count,
        ) as journal:
            journal.recover_interrupted()
            exporter = LangfuseExporter(credentials) if credentials else MemoryExporter()
            telemetry = Telemetry(
                journal,
                RemoteDelivery(exporter),
                capture_content=settings.telemetry.capture_remote_content,
            )
            try:
                result = await run_smoke(telemetry)
            finally:
                flushed = telemetry.close(timeout_s=10)
            print(f"run_id={result.context.run_id} trace_id={result.context.trace_id}")
            if not flushed:
                print("Telemetry: degraded; локальный аудит сохранён, экспорт не подтверждён.")
                return 1
            if isinstance(exporter, MemoryExporter):
                print(
                    f"Offline smoke: {len(exporter.observations)} observations; "
                    "сеть не используется."
                )
                return 0 if len(exporter.observations) == 6 else 1
            if exporter.acknowledged != 6:
                print("Langfuse: degraded; подтверждение приёма всех observations отсутствует.")
                return 1
            print(
                "Langfuse: приём подтверждён; проверяю появление trace (до 40 секунд).", flush=True
            )
            if exporter.verify_trace(
                result.context.trace_id,
                root_span_id=result.context.request_span_id,
                run_id=result.context.run_id,
            ):
                print("Langfuse: connected; тестовый trace доступен через API.")
                return 0
            print("Langfuse: trace пока не виден; live smoke не подтверждён.")
            return 1
    except AuditError:
        print("Local audit failed; операция остановлена.")
        return 1
    except Exception:
        # SDK setup/transport errors must not print credential-bearing exception strings.
        print("Telemetry smoke failed; проверьте настройки и локальный аудит.")
        return 1


async def _check_model(settings: AppSettings, data_dir: Path) -> int:
    from news_assistant.application.model_check import check_model
    from news_assistant.providers.chat import ChatProvider
    from news_assistant.providers.gateway import ModelProviderError
    from news_assistant.telemetry.audit import AuditError, AuditJournal
    from news_assistant.telemetry.redaction import Redactor
    from news_assistant.telemetry.tracing import Telemetry

    llm = settings.llm
    try:
        provider, key = ChatProvider.from_settings(llm)
    except ConfigError as exc:
        print(exc)
        return 2
    try:
        with AuditJournal(
            data_dir / "audit.sqlite3",
            data_dir / "audit.jsonl",
            redactor=Redactor(secrets=(key,)),
            max_bytes=settings.telemetry.log_max_bytes,
            backup_count=settings.telemetry.log_backup_count,
        ) as journal:
            journal.recover_interrupted()
            result = await check_model(llm, provider, Telemetry(journal, None))
    except AuditError:
        print("Не удалось записать локальный аудит.")
        return 1
    except TimeoutError:
        print("Истекло время проверки модели.")
        return 1
    except ModelProviderError as exc:
        print(f"Ошибка проверки модели. {exc}")
        return 1
    print(f"Вызов инструмента подтверждён. trace_id={result.context.trace_id}")
    return 0
