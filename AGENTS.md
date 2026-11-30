# Repository Guidelines

## Project Structure & Module Organization

This repository currently contains `SYSTEM_DESIGN.md`, a specification for a native Windows news assistant, rather than an implemented application. Treat its architecture, dependencies, and acceptance targets as planned work.

Follow the proposed layout when bootstrapping:

- `src/news_assistant/`: Python package, with `ui/`, `application/`, `agent/`, `tools/`, `providers/`, `news/`, `memory/`, `voice/`, and `telemetry/` modules.
- `tests/unit/`, `tests/integration/`, `tests/e2e/`, and `tests/fixtures/`: automated checks and frozen provider responses.
- `configs/`: defaults and RSS feeds; `evals/`: datasets and evaluation runners.
- `scripts/`: Windows smoke checks and packaging scripts.

Keep UI rendering separate from API calls and SQL. Isolate provider differences behind adapters, and keep blocking work outside the Qt UI thread.

## Build, Test, and Development Commands

No executable setup or build scripts exist yet. After implementing the specified Python 3.12 environment, dependency lockfile, and package entry point, use:

- `uv sync --locked`: install locked dependencies.
- `uv run python -m news_assistant`: launch the application.
- `uv run pytest`: run automated tests.
- `uv run pytest tests/unit`: run focused unit checks.

Implement and document `scripts/smoke_windows.ps1` and `scripts/build_windows.ps1` for native Windows validation and PyInstaller packaging. Verify commands before presenting them as supported in README.

## Coding Style & Naming Conventions

Use four-space Python indentation, `snake_case` functions and modules, and `PascalCase` classes. Prefer typed contracts at tool and provider boundaries. No formatter or linter is configured; document any adopted tooling in `pyproject.toml`.

## Testing Guidelines

The planned stack is pytest, pytest-asyncio, pytest-qt, and respx. Name tests `test_*.py`. Use deterministic fixtures and mocked APIs for offline tests. Cover cancellation, budgets, invalid tool arguments, citation validation, persistence, and telemetry redaction. No numeric code-coverage threshold is established. Report mocked checks, native Windows checks, and live API checks separately.

## Commit & Pull Request Guidelines

Git history is unavailable, so no existing commit convention can be verified. Use concise imperative subjects, such as `Add RSS provider adapter`. PRs should explain the change, link relevant issues or design sections, list validation and limitations, and include screenshots for UI changes. Update documentation to distinguish implemented behavior from plans.

## Security & Configuration

Never commit API keys, personal databases, raw audio, or sensitive logs. Follow the design’s Windows Credential Manager/keyring approach and redact secrets before local logging or Langfuse export.
