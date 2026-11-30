---
name: mvp-step
description: Implement the next News Assistant MVP step with tests, Ruff checks and a Russian change report. Use for incremental implementation in this repository.
---

Read `SYSTEM_DESIGN.md` sections relevant to the next step and inspect actual code.
The design describes targets; track implemented behavior in `docs/DEVELOPMENT.md`.
Keep the user-facing README about the product, without development instructions.

Choose a bounded, reviewable step toward M0–M6. Respect component boundaries and
implement configuration/contracts/audit before external agent operations, GUI or voice.
Add meaningful regression tests for new behavior; offline tests must not require keys
or live APIs. Never report a milestone complete based only on mocks.

Run `python scripts/check.py` using the project environment. It runs Ruff lint,
Ruff format check, then pytest. Fix failures caused by the step and rerun the checks.
If a dependency or environment prevents execution, state exactly what was not run.

After each step, report in Russian: current changes, verification results, remaining
limitations and the next step. Separate offline, native Windows and live API evidence.
Do not commit or publish automatically as part of this workflow.
