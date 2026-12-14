# Repository Guidelines

## Project Structure & Module Organization

This repository contains implemented M0 bootstrap code and `SYSTEM_DESIGN.md`, the target specification for a native Windows news assistant. Configuration, eight tool contracts, an asynchronous tool executor, local SQLite/JSONL audit, request/model instrumentation, a Langfuse SDK adapter, and offline checks are implemented. Live Langfuse verification against the local self-hosted Docker stack passed on Linux; M0 acceptance still requires native Windows verification. The agent loop, production news/LLM providers, desktop UI, and voice remain planned work. See `docs/DEVELOPMENT.md` for current status.

Follow the package layout as implementation continues; some modules and test directories are placeholders:

- `src/news_assistant/`: Python package, with `ui/`, `application/`, `agent/`, `tools/`, `providers/`, `news/`, `memory/`, `voice/`, and `telemetry/` modules.
- `tests/unit/`, `tests/integration/`, `tests/e2e/`, and `tests/fixtures/`: automated checks and frozen provider responses.
- `configs/`: defaults and RSS feeds; `evals/`: datasets and evaluation runners.
- `scripts/`: Windows smoke checks and packaging scripts.

Keep UI rendering separate from API calls and SQL. Isolate provider differences behind adapters, and keep blocking work outside the Qt UI thread.

## Build, Test, and Development Commands

Use Python 3.12. Current development commands from the repository root:

- `uv sync --locked --extra dev`: install locked package and development dependencies.
- `uv run --locked --extra dev python -m news_assistant`: validate configuration and exit.
- `uv run --locked --extra dev python scripts/check.py`: run Ruff and pytest.
- `uv run --locked --extra dev python -m pytest tests/unit`: run focused unit checks.

Dependencies are fixed in `uv.lock`; CI uses the same locked installation on Windows and Linux. For an already activated project environment, `python scripts/check.py` runs the same checks.

`scripts/smoke_windows.ps1` performs M0 checks with an offline or Langfuse profile; native execution is not yet confirmed. Extend it for desktop/voice as those features arrive. `scripts/build_windows.ps1` and PyInstaller packaging remain planned. Verify commands before presenting them as supported in README.

## Coding Style & Naming Conventions

Use four-space Python indentation, `snake_case` functions and modules, and `PascalCase` classes. Prefer typed contracts at tool and provider boundaries. Ruff is configured in `pyproject.toml` for Python 3.12, a 100-character line limit, and E/F/I/UP/B rules. Use `python -m ruff format .` to format code.

## Testing Guidelines

pytest is in use; async checks currently use `asyncio.run`. pytest-asyncio, pytest-qt, and respx remain planned additions for their respective integrations. Name tests `test_*.py`. Use deterministic fixtures and mocked APIs for offline tests. Cover cancellation, budgets, invalid tool arguments, citation validation, persistence, and telemetry redaction. No numeric code-coverage threshold is established. Report mocked checks, native Windows checks, and live API checks separately.

## Commit & Pull Request Guidelines

Use concise imperative subjects, such as `Add RSS provider adapter`. PRs should explain the change, link relevant issues or design sections, list validation and limitations, and include screenshots for UI changes. Update documentation to distinguish implemented behavior from plans.

## Security & Configuration

Langfuse is self-hosted in Docker Compose under `infra/langfuse/`, with a default application endpoint of `http://localhost:3000`. Use `scripts/langfuse.py init/up/smoke/status/down` for local lifecycle checks. Credentials are generated in ignored `infra/langfuse/.env`; never print or commit them. Keep database services private and host ports bound to loopback. `down` must preserve volumes.

Never commit API keys, personal databases, raw audio, or sensitive logs. Follow the design’s Windows Credential Manager/keyring approach and redact secrets before local logging or Langfuse export.
