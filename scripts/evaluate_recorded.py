"""Evaluate actual acknowledged speech, optionally against external order labels.

This computes the documented components, not an invented official total score.
It does not train a model and never feeds ground truth into the recording.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
from datetime import datetime
import json
from pathlib import Path
import re
import statistics
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from driver_demand.backend.recorded_shift import RecordedShift, RecordedShiftRuntime, RecordedSpeechLog
from driver_demand.backend.recorded_storage import outside_recording


def latency_points(seconds):
    if seconds is None:
        return None
    if seconds < 0:
        raise ValueError("Latency cannot be negative")
    return 20 if seconds <= 1 else 16 if seconds <= 1.5 else 12 if seconds <= 2 else 6 if seconds <= 3 else 0


def _real_time(value, timezone_name):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=ZoneInfo(timezone_name)) if parsed.tzinfo is None else parsed


def _labels(path):
    result = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"order_id", "profitable"}.issubset(reader.fieldnames or []):
            raise ValueError("Ground truth requires order_id,profitable; labels must be supplied externally")
        for row in reader:
            key, value = row["order_id"].strip(), row["profitable"].strip().lower()
            if not key or value not in {"0", "1", "true", "false"}:
                raise ValueError("Invalid ground-truth label")
            label = value in {"1", "true"}
            if key in result and result[key] != label:
                raise ValueError("Conflicting ground-truth labels")
            result[key] = label
    return result


def evaluate(recording_folder, log_path, *, ground_truth=None, duration=None, ttl=30, timezone_name="Asia/Yakutsk"):
    recording = RecordedShift.from_folder(recording_folder)
    tick = [0.0]
    runtime = RecordedShiftRuntime(recording, duration_seconds=duration, notification_ttl_seconds=ttl,
                                    clock=lambda: tick[0])
    runtime.start()
    origin = datetime.fromisoformat(runtime.metadata["start_at"])
    actual_duration = runtime.metadata["duration_seconds"]
    end_inclusive = duration is None
    with Path(log_path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != RecordedSpeechLog.COLUMNS:
            raise ValueError("Log must contain exactly ts,speaker,order_id,action,bid,text,real_ts")
        rows = list(reader)
    errors, parsed = [], []
    for index, row in enumerate(rows, 2):
        try:
            if row["speaker"] not in {"driver", "assistant"}:
                raise ValueError("unknown speaker")
            csv_at = datetime.fromisoformat(row["ts"])
            if csv_at.tzinfo is not None:
                raise ValueError("CSV time must be local and timezone-free")
            real_at = _real_time(row["real_ts"], timezone_name)
            if not row["text"].strip():
                raise ValueError("empty spoken text")
            if row["order_id"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", row["order_id"]):
                raise ValueError("order_id must identify one order, not a list")
            parsed.append({**row, "csv_at": csv_at, "real_at": real_at, "line": index})
        except (ValueError, KeyError) as exc:
            errors.append({"line": index, "error": str(exc)})
    assistants = [row for row in parsed if row["speaker"] == "assistant"]
    drivers = [row for row in parsed if row["speaker"] == "driver"]
    assistant_times = sorted(row["real_at"] for row in assistants)
    responses, unanswered = [], 0
    for row in drivers:
        index = bisect_left(assistant_times, row["real_at"])
        if index < len(assistant_times):
            responses.append((assistant_times[index] - row["real_at"]).total_seconds())
        else:
            unanswered += 1
    median = statistics.median(responses) if responses else None
    words = [len(re.findall(r"\w+(?:[-.,]\w+)*", row["text"], flags=re.UNICODE)) for row in assistants]
    mean_words = statistics.mean(words) if words else None
    verbosity_penalty = -10 if mean_words is not None and mean_words > 20 else -5 if mean_words is not None and mean_words > 12 else 0
    first = {}
    for row in sorted(assistants, key=lambda item: (item["csv_at"], item["real_at"])):
        if row["action"] in {"announce", "recommend"} and row["order_id"]:
            first.setdefault(row["order_id"], row)
    late, unavailable, outside, unknown = [], [], [], []
    for key, row in sorted(first.items(), key=lambda item: item[1]["csv_at"]):
        elapsed = (row["csv_at"] - origin).total_seconds()
        inside_period = 0 <= elapsed <= actual_duration if end_inclusive else 0 <= elapsed < actual_duration
        if not inside_period:
            outside.append(key)
            continue
        tick[0] = elapsed
        state = runtime.snapshot()
        visible = {order["order_id"] for order in state["feed"]["orders"]}
        visible.update(notice["order_id"] for notice in state["notifications"])
        known = {order["order_id"] for order in state["known_orders"]}
        if key not in visible:
            unavailable.append(key)
            if key in known:
                late.append(key)
            else:
                unknown.append(key)
    tick[0] = float(actual_duration)
    observed = {order["order_id"] for order in runtime.snapshot()["known_orders"]}
    labels = _labels(ground_truth) if ground_truth else None
    classification = None
    precision_component = None
    if labels is not None:
        announced = set(first)
        labelled_announced = announced & labels.keys()
        labelled_observed = observed & labels.keys()
        positives = {key for key in labelled_observed if labels[key]}
        tp = sum(labels[key] for key in labelled_announced)
        fp = len(labelled_announced) - tp
        fn = len(positives - announced)
        precision = tp / len(labelled_announced) if labelled_announced else 0.0
        recall = len(positives & announced) / len(positives) if positives else None
        complete = announced.issubset(labels)
        classification = {"precision": precision, "recall": recall,
            "true_positive": tp, "false_positive": fp, "false_negative": fn,
            "unique_announced": len(announced), "unique_observed": len(observed),
            "announced_labels_complete": complete, "observed_labels_complete": observed.issubset(labels),
            "missing_announced_labels": sorted(announced - labels.keys()),
            "basis": "unique announce/recommend order IDs; recall restricted to observed orders with supplied labels"}
        precision_component = 20 * precision if complete else None
    components = {"precision_20x": precision_component, "response_latency": latency_points(median),
                  "late_penalty": -2 * len(late), "verbosity_penalty": verbosity_penalty}
    components_complete = (labels is not None and all(value is not None for value in components.values())
                           and not errors and not outside and not unknown)
    return {"recording": recording.metadata, "duration_seconds": actual_duration,
        "period_basis": "natural_recording" if end_inclusive else "explicit_duration_override",
        "period_end_inclusive": end_inclusive, "notification_ttl_seconds": ttl,
        "log_rows": len(rows), "valid_rows": len(parsed), "schema_errors": errors,
        "assistant_utterances": len(assistants), "driver_utterances": len(drivers),
        "response_latency_seconds": {"median": median, "samples": responses, "unanswered_driver_utterances": unanswered,
                                     "rule": "next assistant real_ts after driver, regardless of action"},
        "mean_assistant_words": mean_words, "late_first_announcements": late,
        "unavailable_first_announcements": unavailable, "outside_period_announcements": outside,
        "future_or_unknown_first_announcements": unknown,
        "classification": classification, "score_components": components,
        "known_component_sum": sum(components.values()) if components_complete else None,
        "official_total_score": None,
        "limitations": ["No ground truth is inferred from model predictions or hidden archive outcomes.",
                        "Only the stated scoring components are calculated; no complete official total formula was supplied.",
                        "CSV must contain actual speech acknowledgements; this evaluator cannot verify microphone or playback authenticity."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recording", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--ground-truth", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration", type=float,
                        help="Optional half-open evaluation window in seconds; default: complete recording through its natural end")
    parser.add_argument("--ttl", type=int, default=30)
    args = parser.parse_args(argv)
    args.output = outside_recording(args.output, args.recording, label='Отчёт оценки')
    result = evaluate(args.recording, args.log, ground_truth=args.ground_truth, duration=args.duration, ttl=args.ttl)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
