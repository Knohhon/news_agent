.DEFAULT_GOAL := m0-offline

PYTHON := uv run --locked --extra dev python
LANGFUSE := $(PYTHON) scripts/langfuse.py

.PHONY: m0-offline m0 langfuse-up langfuse-status langfuse-down

m0-offline:
	uv sync --locked --extra dev
	$(PYTHON) -m news_assistant
	$(PYTHON) scripts/check.py
	$(PYTHON) -m news_assistant --telemetry-smoke offline --data-dir logs/offline-smoke

# Start Docker services only after all offline checks have passed, even with -j.
m0: m0-offline
	$(MAKE) langfuse-up
	$(LANGFUSE) smoke

langfuse-up:
	$(LANGFUSE) init
	$(LANGFUSE) up

langfuse-status:
	$(LANGFUSE) status

langfuse-down:
	$(LANGFUSE) down

.PHONY: rss
rss:
	$(PYTHON) -m news_assistant --rss

.PHONY: article
article:
	$(PYTHON) -m news_assistant --rss --read 1

.PHONY: m1-e2e
m1-e2e:
	$(PYTHON) -m pytest tests/e2e/test_ask.py
