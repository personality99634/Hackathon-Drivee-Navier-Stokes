param(
    [int]$Port = 8000,
    [string]$PairingCode = '',
    [string]$Database = ''
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python environment is missing. Follow the installation section in README.md.'
}
$arguments = @('-m', 'driver_demand.demo_server', '--host', '0.0.0.0', '--port', [string]$Port)
if ($PairingCode) { $arguments += @('--pairing-code', $PairingCode) }
if ($Database) { $arguments += @('--db', $Database) }
$env:PYTHONUTF8 = '1'
Push-Location $projectRoot
try { & $python @arguments } finally { Pop-Location }
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
