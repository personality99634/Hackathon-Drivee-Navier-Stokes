$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = 'python' }
& $python (Join-Path $projectRoot 'android\setup_tools.py')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
