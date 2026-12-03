"""Reproducible local ASR comparison; synthetic speech, never a live driver.

Creates Russian SAPI fixtures, mixes competing speech at fixed SNR levels and
compares full-utterance models. This measures decoder accuracy/time, not Android
microphone quality, endpoint delay or network latency. No model is trained.
Optional --noise-wav replaces synthetic babble with a supplied PCM16 recording.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import wave

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver_demand.backend.smart_commands import parse_smart_reply
from driver_demand.backend.voice import VoskRecognizerFactory
from driver_demand.backend.voice_recognition import CommandTranscriber
from driver_demand.speech import synthesize
from scripts.check_voice import wav_to_pcm


# Expected action/amount is separate from ASR wording; a wrong amount fails.
SMART = [
    ("accept", "бери", "accept", None),
    ("bid_200", "ставь двести", "bid", 200),
    ("bid_250", "бери за двести пятьдесят", "bid", 250),
    ("skip", "пропускай", "skip", None),
    ("negative_accept", "не бери", "clarify", None),
    ("negative_bid", "не ставь двести", "clarify", None),
    ("changed_mind", "я передумал", "clarify", None),
    ("no_need", "не надо брать", "clarify", None),
    ("other", "где выгодный район", "clarify", None),
    ("ambiguous", "бери нет пропускай", "clarify", None),
    ("unrelated", "двери", "clarify", None),
    ("bid_2000", "предложи две тысячи рублей", "bid", 2000),
    ("bid_350", "поставь триста пятьдесят", "bid", 350),
    ("bid_decimal", "ставь двести рублей пятьдесят копеек", "bid", 200.5),
    ("bid_1050", "предложи тысячу пятьдесят", "bid", 1050),
    ("negative_skip", "не пропускай", "clarify", None),
    ("correction", "ставь двести нет триста", "clarify", None),
    ("echo", "район двадцать шесть триста рублей до подачи примерно две минуты", "clarify", None),
]
FREE = [
    ("area", "Эй драйви где выгодный район поблизости"),
    ("break", "Эй драйви когда сделать перерыв"),
    ("first", "Эй драйви открой первый заказ"),
    ("next", "Эй драйви покажи следующий заказ"),
    ("back", "Эй драйви вернись в ленту заказов"),
    ("district", "Эй драйви покажи заказы в районе двадцать шесть"),
]
BACKGROUND = [
    "Сегодня в аудитории обсуждали расписание занятий и подготовку к экзаменам. После обеда будет лекция по математике.",
    "На следующей неделе состоится встреча студентов. Преподаватель попросил подготовить материалы и открыть тетради.",
    "В коридоре разговаривают люди. Кто-то рассказывает о поездке на выходных и планах на будущий месяц.",
    "Пожалуйста закройте окно, на улице холодно. Я принесу книгу из библиотеки после окончания семинара.",
]


def samples(path):
    return np.frombuffer(wav_to_pcm(path), dtype="<i2").astype(np.float32) / 32768


def audio_rms(values, label):
    """Reject inputs that cannot support a meaningful SNR measurement."""
    if not values.size or not np.all(np.isfinite(values)):
        raise ValueError(f"{label}: audio must be nonempty and finite")
    rms = float(np.sqrt(np.mean(values ** 2)))
    if not np.isfinite(rms) or rms <= 0:
        raise ValueError(f"{label}: audio is silent; SNR cannot be measured")
    return rms


def checked_samples(path, label):
    values = samples(path)
    audio_rms(values, label)
    return values


def pcm(values):
    return np.clip(values * 32767, -32768, 32767).astype("<i2").tobytes()


def write_wav(path, values):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(pcm(values))


def normalize(text):
    return re.findall(r"\w+", text.lower().replace("ё", "е"))


def edit_distance(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            current.append(min(current[-1] + 1, row[j] + 1, row[j - 1] + (x != y)))
        row = current
    return row[-1]


def build_corpus(folder, noise_path=None):
    clean = folder / "clean"
    clean.mkdir(parents=True, exist_ok=True)
    base = []
    for key, phrase, action, price in SMART:
        path = ROOT / "runs" / "smart-offer" / f"asr_{key}.wav"
        if not path.is_file():
            path = clean / f"{key}.wav"
            if not path.is_file():
                synthesize(phrase, path)
        base.append((key, phrase, "smart", action, price, checked_samples(path, f"Clean {key}")))
    for key, phrase in FREE:
        path = clean / f"free_{key}.wav"
        if not path.is_file():
            synthesize(phrase, path)
        base.append((key, phrase, "free", None, None, checked_samples(path, f"Clean free_{key}")))
    if noise_path:
        background = checked_samples(noise_path, "Noise recording")
        noise_label = f"supplied recording: {noise_path.name}"
        noise_source_sha256 = hashlib.sha256(noise_path.read_bytes()).hexdigest()
        noise_source_format = "source WAV file"
    else:
        tracks = []
        for i, phrase in enumerate(BACKGROUND):
            path = clean / f"background_{i}.wav"
            if not path.is_file():
                synthesize(phrase, path)
            source = checked_samples(path, f"Background {i}")
            # Fixed speed/pitch offsets imitate several concurrent synthetic voices.
            rate = (0.86, 0.96, 1.07, 1.16)[i]
            resampled = np.interp(np.arange(0, len(source), rate), np.arange(len(source)), source)
            tracks.append(np.roll(np.resize(resampled, 16000 * 20), i * 7139))
        background = sum(tracks).astype(np.float32)
        noise_label = "four overlapping Russian SAPI voices, deterministic synthetic babble"
    audio_rms(background, "Combined background")
    background = background / float(np.max(np.abs(background))) * .5
    if not noise_path:
        noise_source_sha256 = hashlib.sha256(pcm(background)).hexdigest()
        noise_source_format = "normalized synthetic PCM16 LE mono 16000 Hz"
    cases = []
    for index, (key, phrase, mode, action, price, original) in enumerate(base):
        speech = np.pad(original, (3200, 3200))
        activity = np.abs(speech) > .015 * max(float(np.max(np.abs(speech))), 1e-6)
        speech_rms = audio_rms(speech[activity], f"Active clean {mode}_{key}")
        noise = np.resize(np.roll(background, index * 1901), len(speech))
        noise_rms = audio_rms(noise[activity], f"Noise overlap {mode}_{key}")
        for snr in (None, 10, 5):
            mixed = speech.copy() if snr is None else speech + noise * (speech_rms / noise_rms) * 10 ** (-snr / 20)
            peak = max(float(np.max(np.abs(mixed))), .95)
            mixed *= .95 / peak
            case_id = f"{mode}_{key}_{'clean' if snr is None else str(snr)+'db'}"
            path = folder / f"{case_id}.wav"
            write_wav(path, mixed)
            cases.append(dict(id=case_id, reference=phrase, mode=mode, expected_action=action,
                              expected_price=price, snr_db=snr, wav=path.name,
                              sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    for i in range(3):
        path = folder / f"noise_only_{i}.wav"
        write_wav(path, np.resize(np.roll(background, i * 31901), 48000))
        cases.append(dict(id=path.stem, reference="", mode="smart", expected_action="clarify",
                          expected_price=None, snr_db="noise_only", wav=path.name,
                          sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    manifest = dict(noise=noise_label, noise_source_sha256=noise_source_sha256,
                    noise_source_format=noise_source_format, seed="fixed offsets", sample_rate=16000,
                    snr_definition="RMS over samples exceeding 1.5% of clean peak", cases=cases)
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT / "runs" / "voice-noise")
    parser.add_argument("--noise-wav", type=Path)
    parser.add_argument("--engines", nargs="+", choices=("vosk", "gigaam-v3", "gigaam-v4"),
                        default=["vosk", "gigaam-v3", "gigaam-v4"])
    args = parser.parse_args(argv)
    args.folder.mkdir(parents=True, exist_ok=True)
    manifest = build_corpus(args.folder, args.noise_wav)
    report = dict(checked_at=datetime.now(timezone.utc).isoformat(), noise=manifest["noise"],
                  noise_source_sha256=manifest["noise_source_sha256"],
                  noise_source_format=manifest["noise_source_format"],
                  limitations="Synthetic SAPI speech; not real driver/phone/auditorium recordings. Full-utterance decoder only; no endpoint/network delay. No training.",
                  results=[], summary={})
    for engine in args.engines:
        started = time.perf_counter()
        if engine == "vosk":
            factory = VoskRecognizerFactory()
            factory()
        else:
            model = CommandTranscriber(engine)
            model.load()
        cold = (time.perf_counter() - started) * 1000
        for case in manifest["cases"]:
            audio = wav_to_pcm(args.folder / case["wav"])
            started = time.perf_counter()
            if engine == "vosk":
                recognizer = factory.create_smart_reply() if case["mode"] == "smart" else factory()
                recognizer.AcceptWaveform(audio)
                text = json.loads(recognizer.FinalResult()).get("text", "")
            else:
                text = model.transcribe(audio)
            elapsed = (time.perf_counter() - started) * 1000
            result = dict(case, engine=engine, transcript=text, decode_ms=round(elapsed, 2))
            if case["mode"] == "smart":
                parsed = parse_smart_reply(text)
                result.update(action=parsed["action"], price=parsed.get("price"),
                              correct=parsed["action"] == case["expected_action"] and parsed.get("price") == case["expected_price"],
                              false_action=case["expected_action"] == "clarify" and parsed["action"] != "clarify")
            else:
                reference, hypothesis = normalize(case["reference"]), normalize(text)
                result.update(word_errors=edit_distance(reference, hypothesis), words=len(reference))
            report["results"].append(result)
        own = [r for r in report["results"] if r["engine"] == engine]
        summary = {"cold_load_ms": round(cold, 1), "decode_p50_ms": round(float(np.median([r["decode_ms"] for r in own]))),
                   "decode_p95_ms": round(float(np.percentile([r["decode_ms"] for r in own], 95))), "groups": {}}
        for label in (None, 10, 5, "noise_only"):
            group = [r for r in own if r["snr_db"] == label]
            smart = [r for r in group if r["mode"] == "smart"]
            free = [r for r in group if r["mode"] == "free"]
            summary["groups"][str(label)] = dict(smart_correct=sum(r["correct"] for r in smart), smart_total=len(smart),
                false_actions=sum(r["false_action"] for r in smart),
                free_word_errors=sum(r["word_errors"] for r in free), free_words=sum(r["words"] for r in free))
        report["summary"][engine] = summary
        (args.folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({engine: summary}, ensure_ascii=True), flush=True)
    print(str(args.folder / "report.json"), flush=True)


if __name__ == "__main__":
    main()
