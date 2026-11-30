"""Run the same read-only quality checks locally, in Git hooks and CI."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    checks = (
        ("ruff", "check", "."),
        ("ruff", "format", "--check", "."),
        ("pytest",),
    )
    for check in checks:
        print(f"Checking: {' '.join(check)}", flush=True)
        result = subprocess.run([sys.executable, "-m", *check], cwd=ROOT, check=False)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
