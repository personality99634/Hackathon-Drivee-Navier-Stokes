param(
    [string]$Destination = '',
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
if (-not $Destination) {
    $Destination = Join-Path (Split-Path -Parent $projectRoot) 'Hackathon Drivee Navier-Stokes'
}
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Create the Python environment with scripts/Setup.ps1 first.' }
$arguments = @((Join-Path $PSScriptRoot 'export_github.py'), '--destination', $Destination)
if ($DryRun) { $arguments += '--dry-run' }
& $python @arguments
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
