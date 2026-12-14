param(
    [ValidateSet("offline", "langfuse")]
    [string]$Profile = "offline",
    [string]$Config,
    [string]$DataDir = (Join-Path ([System.IO.Path]::GetTempPath()) ("news-assistant-" + [guid]::NewGuid()))
)

# Bootstrap acceptance only. Desktop and voice checks belong to later milestones.
$ErrorActionPreference = "Stop"
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    & uv sync --locked --extra dev
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & uv run --locked --extra dev python scripts/check.py
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $smokeArgs = @("run", "--locked", "--extra", "dev", "python", "-m", "news_assistant",
                   "--telemetry-smoke", $Profile, "--data-dir", $DataDir)
    if ($Config) { $smokeArgs += @("--config", $Config) }
    & uv @smokeArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
