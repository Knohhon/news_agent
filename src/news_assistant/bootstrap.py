"""Composition root for future application services."""

import argparse
import asyncio
from collections.abc import Sequence
from pathlib import Path

from news_assistant.config import AppSettings, ConfigError, load_settings


def main(argv: Sequence[str] | None = None) -> int:
    """Validate settings without starting external services."""
    parser = argparse.ArgumentParser(description="News Assistant — bootstrap")
    parser.add_argument("--config", type=Path, help="User settings TOML file")
    parser.add_argument("--model", help="Override the configured LLM model")
    parser.add_argument(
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
    if args.telemetry_smoke:
        if args.data_dir is None:
            parser.error("--telemetry-smoke requires --data-dir")
        return asyncio.run(_telemetry_smoke(settings, args.telemetry_smoke, args.data_dir))
    print("News Assistant: настройки проверены; агент и интерфейс ещё не реализованы.")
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
