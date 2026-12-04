"""Evaluate actual acknowledged speech, optionally against external order labels.

This computes the documented components, not an invented official total score.
It does not train a model and never feeds ground truth into the recording.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
from datetime import datetime, timedelta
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


def _order_eligibility(recording, start, end, *, ttl, end_inclusive):
    """Offline visibility accounting; never expose future lifetimes to runtime.

    A feed snapshot persists until its successor. Adjacent presences and
    separate reappearances contribute to the total visible time, without
    counting a second twice. All intervals are clipped to the evaluation
    window. A final snapshot at the window end has zero positive duration.
    """
    cutoff = end if end_inclusive else end - timedelta(microseconds=1)
    created = {key: datetime.fromisoformat(row["created_ts"])
               for key, row in recording._orders.items()}
    observed = {key for at, key in recording._seen if at <= cutoff and created[key] <= cutoff}
    visible_microseconds = dict.fromkeys(observed, 0)
    for index, feed in enumerate(recording._feeds):
        if feed.at > cutoff:
            break
        following = recording._feeds[index+1].at if index+1 < len(recording._feeds) else end
        until = min(following, end)
        for key, _ in feed.pairs:
            if key not in observed:
                continue
            since = max(start, feed.at, created[key])
            if until > since:
                # Integer accumulation keeps the strict 10-second boundary
                # stable across many short, millisecond-resolution snapshots.
                visible_microseconds[key] += (until - since) // timedelta(microseconds=1)
    notified = set()
    for notice in recording._notices:
        if notice.at > cutoff:
            break
        if notice.order_id not in observed:
            continue
        since = max(start, notice.at, created[notice.order_id])
        until = min(end, notice.at + timedelta(seconds=ttl))
        if until > since:
            notified.add(notice.order_id)
    excluded = {key for key in observed if visible_microseconds[key] < 10_000_000 and key not in notified}
    report = {
        "minimum_feed_seconds": 10,
        "observed_orders": len(observed), "eligible_orders": len(observed-excluded),
        "excluded_order_ids": sorted(excluded),
        "excluded_details": [{"order_id": key, "feed_visible_seconds": visible_microseconds[key] / 1_000_000,
                              "had_notification": False} for key in sorted(excluded)],
        "notification_order_ids": sorted(notified),
        "basis": "total visible feed seconds across all appearances within the evaluation window; "
                 "any active recorded notification in that window makes an order eligible",
        "boundary_rule": "snapshots persist until the next snapshot, clipped to the window; "
                         "a snapshot at the final instant adds zero seconds; no lifetime beyond the CSV is inferred",
        "scope": "offline order-based scoring only; speech counts and latency retain all utterances; "
                 "no future visibility is supplied to the running assistant",
    }
    return report, excluded


def evaluate(recording_folder, log_path, *, ground_truth=None, duration=None, ttl=30, timezone_name="Asia/Yakutsk"):
    recording = RecordedShift.from_folder(recording_folder)
    tick = [0.0]
    runtime = RecordedShiftRuntime(recording, duration_seconds=duration, notification_ttl_seconds=ttl,
                                    clock=lambda: tick[0])
    runtime.start()
    origin = datetime.fromisoformat(runtime.metadata["start_at"])
    actual_duration = runtime.metadata["duration_seconds"]
    end_inclusive = duration is None
    eligibility, excluded_orders = _order_eligibility(
        recording, origin, origin + timedelta(seconds=actual_duration), ttl=ttl, end_inclusive=end_inclusive)
    # This is offline evaluation. Advance once, then inspect each historical
    # instant with asof: a replay's monotonic clock must never be wound back
    # when separate scoring passes visit order rows in different sequences.
    tick[0] = float(actual_duration)
    end_state = runtime.snapshot()
    observed = {order["order_id"] for order in end_state["known_orders"]} - excluded_orders
    visibility_cache = {}

    def visibility_at(at):
        if at not in visibility_cache:
            state = runtime.asof(at)
            visible = {order["order_id"] for order in state["feed"]["orders"]}
            visible.update(notice["order_id"] for notice in state["notifications"])
            known = {order["order_id"] for order in state["known_orders"]}
            visibility_cache[at] = visible, known
        return visibility_cache[at]

    def inside_period(at):
        elapsed = (at - origin).total_seconds()
        return 0 <= elapsed <= actual_duration if end_inclusive else 0 <= elapsed < actual_duration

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
    assistant_rows = [row for row in parsed if row["speaker"] == "assistant"]
    # One spoken phrase can have a CSV row for every referenced order. Count
    # its words and response latency once; retain all rows for order scoring.
    # There is no utterance_id in the seven-column interchange format.
    utterances = {}
    for row in parsed:
        key = tuple(row[field] for field in ("ts", "speaker", "text", "real_ts"))
        utterances.setdefault(key, row)
    assistants = [row for row in utterances.values() if row["speaker"] == "assistant"]
    drivers = [row for row in utterances.values() if row["speaker"] == "driver"]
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
    for row in sorted(assistant_rows, key=lambda item: (item["csv_at"], item["real_at"])):
        if (row["action"] in {"announce", "recommend"} and row["order_id"]
                and row["order_id"] not in excluded_orders):
            first.setdefault(row["order_id"], row)
    late, unavailable, outside, unknown = [], [], [], []
    for key, row in sorted(first.items(), key=lambda item: item[1]["csv_at"]):
        if not inside_period(row["csv_at"]):
            outside.append(key)
            continue
        visible, known = visibility_at(row["csv_at"])
        if key not in visible:
            unavailable.append(key)
            if key in known:
                late.append(key)
            else:
                unknown.append(key)
    labels = _labels(ground_truth) if ground_truth else None
    recommended, invalid_recommendations, excluded_recommendations = {}, [], []
    for row in sorted(assistant_rows, key=lambda item: (item["csv_at"], item["real_at"], item["line"])):
        if row["action"] != "recommend":
            continue
        key = row["order_id"]
        detail = {"line": row["line"], "order_id": key, "ts": row["ts"], "real_ts": row["real_ts"]}
        if key in excluded_orders:
            excluded_recommendations.append({**detail, "reason": "feed_under_10_seconds_without_notification"})
            continue
        if not key:
            reason = "missing_order_id"
        elif not inside_period(row["csv_at"]):
            reason = "outside_period"
        else:
            visible, known = visibility_at(row["csv_at"])
            reason = None if key in visible else "not_visible" if key in known else "future_or_unknown"
        if reason is not None:
            invalid_recommendations.append({**detail, "reason": reason})
        else:
            # A premature/expired recommendation does not consume this ID:
            # a later, actually visible recommendation may still qualify.
            recommended.setdefault(key, row)
    recommended_ids = set(recommended)
    supplied_labels = labels if labels is not None else {}
    missing_observed = sorted(observed - supplied_labels.keys())
    missing_recommended = sorted(recommended_ids - supplied_labels.keys())
    labels_complete = not missing_observed
    positives = {key for key in observed if supplied_labels.get(key) is True}
    tp = sum(supplied_labels.get(key) is True for key in recommended_ids) if not missing_recommended else None
    fp = len(recommended_ids) - tp if tp is not None else None
    fn = len(positives - recommended_ids) if labels_complete else None
    precision = tp / len(recommended_ids) if recommended_ids and tp is not None else None
    recall = len(positives & recommended_ids) / len(positives) if labels_complete and positives else None
    f1 = None
    if not recommended_ids:
        # With no counted advice the score is zero regardless of label coverage.
        precision = recall = f1 = 0.0
    elif labels_complete:
        recall = recall if positives else 0.0
        f1 = 2 * tp / (len(recommended_ids) + len(positives)) if positives else 0.0
    accuracy_component = 40 * f1 if f1 is not None else None
    classification = {
        "precision": precision, "recall": recall, "f1": f1,
        "true_positive": tp, "false_positive": fp, "false_negative": fn,
        "unique_recommended": len(recommended_ids), "unique_observed": len(observed),
        "profitable_orders": len(positives) if labels_complete else None,
        "recommended_order_ids": sorted(recommended_ids),
        "recommended_labels_complete": not missing_recommended,
        "observed_labels_complete": labels_complete,
        "missing_recommended_labels": missing_recommended, "missing_observed_labels": missing_observed,
        "basis": "unique eligible recommend order IDs visible in the feed or an active notification at their CSV ts; announce is excluded",
        "invalid_denominator_rule": "invalid and ineligible recommendations are excluded from both TP/FP and the precision denominator; all eligible profitable orders remain in the recall denominator",
        "empty_set_rule": "no valid recommendations gives precision=recall=F1=score40=0 even without labels; no profitable orders also gives F1=0",
    }
    legacy_classification = None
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
        legacy_classification = {"precision": precision, "recall": recall,
            "true_positive": tp, "false_positive": fp, "false_negative": fn,
            "unique_announced": len(announced), "unique_observed": len(observed),
            "announced_labels_complete": complete, "observed_labels_complete": observed.issubset(labels),
            "missing_announced_labels": sorted(announced - labels.keys()),
            "basis": "unique eligible announce/recommend order IDs; recall restricted to eligible observed orders with supplied labels"}
        precision_component = 20 * precision if complete else None
    late_profitable = [key for key in late if labels is not None and labels.get(key) is True]
    late_unlabelled = [key for key in late if labels is None or key not in labels]
    late_penalty = None if late_unlabelled else -2 * len(late_profitable)
    components = {"recommendation_accuracy_40": accuracy_component, "response_latency": latency_points(median),
                  "late_penalty": late_penalty, "verbosity_penalty": verbosity_penalty}
    components_complete = (labels is not None and all(value is not None for value in components.values())
                           and not errors and not outside and not unknown and not invalid_recommendations)
    return {"recording": recording.metadata, "duration_seconds": actual_duration,
        "period_basis": "natural_recording" if end_inclusive else "explicit_duration_override",
        "period_end_inclusive": end_inclusive, "notification_ttl_seconds": ttl,
        "order_eligibility": eligibility,
        "log_rows": len(rows), "valid_rows": len(parsed), "schema_errors": errors,
        "assistant_utterances": len(assistants), "driver_utterances": len(drivers),
        "response_latency_seconds": {"median": median, "samples": responses, "unanswered_driver_utterances": unanswered,
                                     "rule": "next assistant real_ts after driver, regardless of action"},
        "mean_assistant_words": mean_words, "late_first_announcements": late,
        "late_profitable_first_announcements": late_profitable,
        "late_unlabelled_first_announcements": late_unlabelled,
        "unavailable_first_announcements": unavailable, "outside_period_announcements": outside,
        "future_or_unknown_first_announcements": unknown,
        "classification": classification, "score_components": components,
        "invalid_recommendations": invalid_recommendations,
        "excluded_recommendations": excluded_recommendations,
        "score_components_basis": "recommendation_accuracy_40 = 40 * F1 on valid unique recommend IDs; remaining components are partial diagnostics, not a complete 100-point total",
        "legacy_announcement_metrics": {
            "classification": legacy_classification, "precision_20x": precision_component,
            "basis": "legacy announce/recommend union, irrespective of visibility; excluded from recommendation_accuracy_40 and known_component_sum",
        },
        "known_component_sum": sum(components.values()) if components_complete else None,
        "official_total_score": None,
        "uncomputed_criteria": {
            "voice_commands_20": "Requires the expected actions and verified outcomes for the ten evaluation commands.",
        },
        "limitations": ["No ground truth is inferred from model predictions or hidden archive outcomes.",
                        "Accuracy40 requires labels for every eligible observed order, except the empty recommendation set which scores zero.",
                        "precision_20x is retained only inside legacy_announcement_metrics; no official 40+20+20+20 total is inferred.",
                        "Late-order penalties require external profitability labels; unknown late labels leave the penalty unknown.",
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
