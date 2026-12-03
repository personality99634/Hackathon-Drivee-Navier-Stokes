"""Keep generated recording artifacts outside the supplied CSV directory."""
from pathlib import Path

from .recorded_shift import RecordedShiftError


def outside_recording(path, source, *, label="Результаты"):
    target, source = Path(path).expanduser().resolve(), Path(source).expanduser().resolve()
    if target == source or source in target.parents:
        raise RecordedShiftError(f"{label} нельзя сохранять в папку входных CSV: {source}. Выберите отдельную папку runs.")
    return target


def recorded_output(source, output):
    target = outside_recording(output, source, label="Журналы прогона")
    outside_recording(target / "audio-cache", source, label="Кеш озвучки")
    return target
