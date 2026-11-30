"""Optional offline Windows speech. No external service or audio upload."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile

from .data import DataError


def synthesize(text: str, destination: str | Path):
    if sys.platform != "win32":
        raise DataError(
            "Встроенный WAV-адаптер работает в Windows; для другой ОС подключите свой TTS"
        )
    destination = Path(destination).resolve()
    if destination.suffix.lower() != ".wav":
        raise DataError("Голосовой файл должен иметь расширение .wav")
    if destination.exists():
        raise DataError(f"Файл уже существует: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    script = """
param([string]$TextPath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice = $synth.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'ru-*' } | Select-Object -First 1
    if ($null -eq $voice) { throw 'No Russian SAPI voice installed. Install a Russian Windows speech voice.' }
    $synth.SelectVoice($voice.VoiceInfo.Name)
    $synth.SetOutputToWaveFile($OutputPath)
    $synth.Speak([System.IO.File]::ReadAllText($TextPath, [System.Text.Encoding]::UTF8))
} finally { $synth.Dispose() }
"""
    with tempfile.TemporaryDirectory(prefix="driver-demand-tts-") as directory:
        folder = Path(directory)
        (folder / "text.txt").write_text(text, encoding="utf-8")
        (folder / "speak.ps1").write_text(script, encoding="utf-8-sig")
        try:
            # Apply only to this generated local script's child process. Do not
            # change the user's machine/user execution-policy configuration.
            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(folder / "speak.ps1"),
                    "-TextPath",
                    str(folder / "text.txt"),
                    "-OutputPath",
                    str(destination),
                ],
                capture_output=True,
                timeout=60,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DataError(f"Не удалось выполнить синтез речи: {exc}") from exc
        if result.returncode:
            raise DataError(
                "Не удалось создать речь. Проверьте русский голос SAPI в Windows. "
                + result.stderr.decode(errors="replace")
            )
    return destination
