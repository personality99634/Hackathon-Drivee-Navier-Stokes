param([int]$Port = 8000, [ValidateSet('overview','map')][string]$Tab = 'overview',
      [ValidateSet('recorded','city')][string]$Scenario = 'recorded')
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Project Python environment is missing.'
}
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force -Path (Join-Path $projectRoot '.tools') | Out-Null
# The user-facing Tk window is intentionally visible; no console is opened.
Start-Process -FilePath $python -ArgumentList @('-m', 'driver_demand.server_panel', '--port', [string]$Port, '--tab', $Tab, '--scenario', $Scenario) -WorkingDirectory $projectRoot -WindowStyle Normal -RedirectStandardOutput (Join-Path $projectRoot '.tools\server-panel.out.log') -RedirectStandardError (Join-Path $projectRoot '.tools\server-panel.err.log')
