from pathlib import Path
from types import SimpleNamespace

import pytest

from driver_demand import speech
from driver_demand.data import DataError


def test_windows_tts_uses_process_policy_and_keeps_spoken_text_out_of_command(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(speech.sys, "platform", "win32")
    monkeypatch.setattr(
        speech.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    spoken = "Район 37. Текст с кавычками ' и символами $() остаётся текстом."
    destination = tmp_path / "answer.wav"
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert command[:6] == [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
        ]
        assert Path(command[6]).name == "speak.ps1"
        assert command.count("-ExecutionPolicy") == 1
        assert all(spoken not in argument for argument in command)
        assert "shell" not in kwargs and kwargs["creationflags"] == 0x08000000
        text_path = Path(command[command.index("-TextPath") + 1])
        script_path = Path(command[command.index("-File") + 1])
        assert text_path.read_text(encoding="utf-8") == spoken
        script = script_path.read_text(encoding="utf-8-sig")
        assert "Set-ExecutionPolicy" not in script
        assert "[Console]::OutputEncoding" in script
        Path(command[command.index("-OutputPath") + 1]).write_bytes(b"RIFF")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(speech.subprocess, "run", run)
    assert speech.synthesize(spoken, destination) == destination
    assert len(commands) == 1 and destination.read_bytes() == b"RIFF"


def test_windows_tts_preserves_russian_subprocess_error(tmp_path, monkeypatch):
    monkeypatch.setattr(speech.sys, "platform", "win32")
    monkeypatch.setattr(
        speech.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    monkeypatch.setattr(
        speech.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stderr="Русский голос недоступен".encode("utf-8")
        ),
    )
    with pytest.raises(DataError, match="Русский голос недоступен"):
        speech.synthesize("Проверка", tmp_path / "answer.wav")
