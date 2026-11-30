param(
    [string]$Python = 'python',
    [switch]$SkipVoiceModels,
    [switch]$SkipData,
    [switch]$BuildAndroid
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'

function Invoke-CheckedPython {
    param([string[]]$Arguments)
    & $venvPython @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Python command failed: $($Arguments -join ' ')" }
}

Push-Location $projectRoot
try {
    if (-not (Test-Path -LiteralPath $venvPython)) {
        & $Python -c "import sys; assert sys.version_info >= (3, 10), 'Python 3.10 or newer is required'; assert sys.maxsize > 2**32, '64-bit Python is required'"
        if ($LASTEXITCODE -ne 0) { throw 'Install 64-bit Python 3.10+ and retry.' }
        & $Python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $projectRoot '.tools') | Out-Null
    Invoke-CheckedPython -Arguments @('-m', 'pip', 'install', '--upgrade', 'pip')
    Invoke-CheckedPython -Arguments @('-m', 'pip', 'install', '-r', 'requirements.lock')
    Invoke-CheckedPython -Arguments @('-m', 'pip', 'install', '--no-deps', '-e', '.[dev]')
    if (-not $SkipData) { Invoke-CheckedPython -Arguments @('scripts/prepare_demo.py') }
    if (-not $SkipVoiceModels) {
        Invoke-CheckedPython -Arguments @('scripts/setup_semantic_model.py')
        Invoke-CheckedPython -Arguments @('scripts/setup_voice.py')
    }
    if ($BuildAndroid) {
        Invoke-CheckedPython -Arguments @('android/setup_tools.py')
        Invoke-CheckedPython -Arguments @('android/build.py')
    }
    Write-Host 'Ready. Open Server Panel.cmd, enable the server, and install downloads/driver-ai-demo.apk.'
    if ($SkipVoiceModels) { Write-Host 'Voice and semantic models were skipped; use the explicit assistant function buttons.' }
} finally {
    Pop-Location
}
