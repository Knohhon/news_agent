"""Manage this repository's local Docker Langfuse, without printing credentials."""

import argparse
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra" / "langfuse"
REQUIRED = {
    "POSTGRES_PASSWORD",
    "CLICKHOUSE_PASSWORD",
    "REDIS_AUTH",
    "S3_SECRET_KEY",
    "SALT",
    "ENCRYPTION_KEY",
    "NEXTAUTH_SECRET",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_ADMIN_EMAIL",
    "LANGFUSE_ADMIN_PASSWORD",
}


def initialize(path: Path) -> bool:
    """Never replace credentials belonging to an existing persistent deployment."""
    values = {key: secrets.token_hex(32) for key in sorted(REQUIRED)}
    values.update(
        LANGFUSE_PUBLIC_KEY=f"pk-lf-{uuid4()}",
        LANGFUSE_SECRET_KEY=f"sk-lf-{secrets.token_hex(32)}",
        LANGFUSE_ADMIN_EMAIL="admin@news-assistant.local",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
        stream.write("# Generated locally. Never commit or share this file.\n")
        for key, value in values.items():
            stream.write(f"{key}={value}\n")
    return True


def environment(path: Path) -> dict[str, str]:
    """Read our explicit generated file; do not evaluate dotenv/shell expressions."""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if (
            not separator
            or key not in REQUIRED
            or key in values
            or not re.fullmatch(r"[A-Za-z0-9@._+-]+", value)
        ):
            raise ValueError("Invalid local environment file; values must be unquoted literals.")
        values[key] = value
    if values.keys() != REQUIRED:
        raise ValueError("Incomplete local environment file.")
    return os.environ | values


def compose_args(*arguments: str) -> list[str]:
    return [
        "docker",
        "compose",
        "--project-directory",
        str(INFRA),
        "--env-file",
        str(INFRA / ".env"),
        "-f",
        str(INFRA / "compose.yaml"),
        *arguments,
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "up", "down", "status", "smoke"))
    args = parser.parse_args(argv)
    path = INFRA / ".env"
    try:
        if args.action == "init":
            created = initialize(path)
            print(
                "Local Langfuse credentials generated." if created else "Existing credentials kept."
            )
            print("Credentials: infra/langfuse/.env (not printed).")
            return 0
        env = environment(path)
        if args.action == "smoke":
            return subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "news_assistant",
                    "--config",
                    str(ROOT / "configs" / "defaults.toml"),
                    "--telemetry-smoke",
                    "langfuse",
                    "--data-dir",
                    str(ROOT / "logs" / "langfuse-smoke"),
                ],
                cwd=ROOT,
                env=env,
                check=False,
            ).returncode
        options = {
            "up": ("up", "-d", "--wait", "--wait-timeout", "300"),
            "down": ("down",),  # Keep named volumes and all stored traces.
            "status": ("ps",),
        }[args.action]
        return subprocess.run(compose_args(*options), cwd=ROOT, env=env, check=False).returncode
    except (OSError, ValueError):
        print("Cannot use local Langfuse setup. Run init and check Docker/infra configuration.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
