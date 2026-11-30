"""Composition root for future application services."""

import argparse
from collections.abc import Sequence
from pathlib import Path

from news_assistant.config import ConfigError, load_settings


def main(argv: Sequence[str] | None = None) -> int:
    """Validate settings without starting external services."""
    parser = argparse.ArgumentParser(description="News Assistant — bootstrap")
    parser.add_argument("--config", type=Path, help="User settings TOML file")
    parser.add_argument("--model", help="Override the configured LLM model")
    args = parser.parse_args(argv)
    overrides = {"llm": {"model": args.model}} if args.model is not None else None
    try:
        load_settings(user_path=args.config, overrides=overrides)
    except ConfigError as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    print("News Assistant: настройки проверены; агент и интерфейс ещё не реализованы.")
    return 0
