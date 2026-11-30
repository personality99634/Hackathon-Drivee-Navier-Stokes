# Stop only the background server launched for this workspace's demonstration.
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $projectRoot '.tools\demo-server.pid'
if (-not (Test-Path -LiteralPath $pidFile)) {
    Write-Output 'No background demo PID file. For a foreground server, press Ctrl+C in its terminal.'
    exit 0
}
$demoProcessId = [int](Get-Content -LiteralPath $pidFile -Raw).Trim()
$demoProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $demoProcessId"
if (-not $demoProcess) { Write-Output 'Background demo server is already stopped.'; exit 0 }
$expectedPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if ($demoProcess.ExecutablePath -ine $expectedPython -or $demoProcess.CommandLine -notmatch '\bdriver_demand\.demo_server\b') {
    throw 'The saved PID no longer belongs to this workspace demo server; nothing was stopped.'
}
$children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $demoProcessId" | Where-Object { $_.CommandLine -match '\bdriver_demand\.demo_server\b' })
foreach ($child in $children) { Stop-Process -Id $child.ProcessId -ErrorAction SilentlyContinue }
Stop-Process -Id $demoProcessId -ErrorAction SilentlyContinue
Write-Output 'Background demo server stopped. Restart with scripts/Start-Demo.ps1.'
