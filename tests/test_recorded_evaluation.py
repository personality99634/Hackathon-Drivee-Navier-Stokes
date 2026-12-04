import csv
from datetime import datetime, timedelta
import json

import pytest

from driver_demand.backend.recorded_shift import RecordedSpeechLog
from scripts.evaluate_recorded import evaluate, latency_points
from scripts.extract_recorded_shift import extract, FIELDS
from scripts.check_recorded_runtime import SourceOracle


def write(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def recording(tmp_path):
    path = tmp_path / "recording"
    path.mkdir()
    base = "2025-12-19 00:00:"
    write(path / "feed_snapshots.csv", FIELDS["feed_snapshots.csv"], [
        dict(shift_id="1", driver_id="9", ts=base+"00", driver_zone="1", radius_m="1000", order_ids="1;3", pickup_m="100;200"),
        dict(shift_id="1", driver_id="9", ts=base+"40", driver_zone="1", radius_m="1000", order_ids="", pickup_m="")])
    write(path / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [
        dict(shift_id="1", driver_id="9", order_id="2", sent_ts=base+"20", driver_zone="1", price="300", pickup_m="100", wave="1")])
    write(path / "orders.csv", FIELDS["orders.csv"], [dict(order_id=key, created_ts=base+"00", from_zone="1", to_zone="2",
          trip_distance_m="1000", trip_duration_s="300", passenger_price="300", recommended_price="320") for key in ["1", "2", "3"]])
    write(path / "zone_distances.csv", FIELDS["zone_distances.csv"], [dict(zone_a="1", zone_b="2", distance_km="1")])
    return path


def speech(second, *, speaker="assistant", order="", action="info", text="Короткая реплика", real_second=None):
    at = datetime(2025, 12, 19) + timedelta(seconds=second)
    real_at = datetime(2026, 12, 4, 10) + timedelta(seconds=second if real_second is None else real_second)
    return {"ts": at.isoformat(sep=" ", timespec="milliseconds"), "speaker": speaker, "order_id": order,
            "action": action, "bid": "", "text": text,
            "real_ts": real_at.isoformat(sep=" ", timespec="milliseconds")}


def test_metrics_without_groundtruth_never_invent_score(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, speaker="driver"), speech(2, order="1", action="announce", real_second=1.5)])
    result = evaluate(recording, log)
    assert result["legacy_announcement_metrics"]["classification"] is None
    assert result["classification"]["unique_recommended"] == 0
    assert result["score_components"]["recommendation_accuracy_40"] == 0
    assert result["known_component_sum"] is None
    assert result["official_total_score"] is None
    assert result["response_latency_seconds"]["median"] == .5
    assert result["score_components"]["response_latency"] == 20


def test_unique_announcements_expiry_and_label_metrics(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(15, order="1", action="announce"),
          speech(45, order="1", action="recommend"), speech(46, order="3", action="recommend"),
          speech(51, order="2", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id":"1","profitable":1}, {"order_id":"2","profitable":0}, {"order_id":"3","profitable":1}])
    result = evaluate(recording, log, ground_truth=labels, duration=60)
    legacy = result["legacy_announcement_metrics"]["classification"]
    assert legacy["unique_announced"] == 3
    assert legacy["precision"] == pytest.approx(2/3)
    assert legacy["recall"] == 1
    assert result["classification"]["unique_recommended"] == 0
    assert result["score_components"]["recommendation_accuracy_40"] == 0
    assert result["late_first_announcements"] == ["3", "2"]
    assert result["score_components"]["late_penalty"] == -2
    assert result["late_profitable_first_announcements"] == ["3"]


def test_notification_is_invisible_at_exact_ttl(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(50, order="2", action="announce")])
    assert evaluate(recording, log)["late_first_announcements"] == ["2"]


def test_multiple_order_ids_rejected_not_silently_counted(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(10, order="1;2", action="announce")])
    result = evaluate(recording, log)
    assert result["valid_rows"] == 0
    assert len(result["schema_errors"]) == 1


@pytest.mark.parametrize("delay,points", [(0,20),(1,20),(1.001,16),(1.5,16),(1.501,12),(2,12),(2.001,6),(3,6),(3.001,0),(None,None)])
def test_latency_boundaries(delay, points):
    assert latency_points(delay) == points


def test_verbosity_penalty_uses_all_actual_assistant_speech(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(10, text=" ".join(["слово"]*21))])
    result = evaluate(recording, log)
    assert result["mean_assistant_words"] == 21
    assert result["score_components"]["verbosity_penalty"] == -10


def test_multi_order_phrase_counts_words_once_not_once_per_order(recording, tmp_path):
    log = tmp_path / "log.csv"
    long_phrase = " ".join(["слово"] * 21)
    write(log, RecordedSpeechLog.COLUMNS, [
        speech(10, order="1", action="announce", text=long_phrase),
        speech(10, order="3", action="announce", text=long_phrase),
        speech(15, text="Готово"),
    ])
    result = evaluate(recording, log)
    assert result["log_rows"] == result["valid_rows"] == 3
    assert result["assistant_utterances"] == 2
    assert result["mean_assistant_words"] == 11
    assert result["score_components"]["verbosity_penalty"] == 0


def test_multi_order_driver_phrase_contributes_one_latency_sample(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [
        speech(1, speaker="driver", order="1", action="command", text="Сравни эти заказы"),
        speech(1, speaker="driver", order="3", action="command", text="Сравни эти заказы"),
        speech(2, order="1", text="Первый ближе второго"),
        speech(2, order="3", text="Первый ближе второго"),
        speech(5, speaker="driver", action="command", text="Где мы?"),
        speech(7, text="Район один"),
        speech(8, speaker="driver", order="1", action="command", text="Сравни ещё раз"),
        speech(8, speaker="driver", order="3", action="command", text="Сравни ещё раз"),
    ])
    result = evaluate(recording, log)
    assert result["driver_utterances"] == 3 and result["assistant_utterances"] == 2
    assert result["response_latency_seconds"]["samples"] == [1, 2]
    assert result["response_latency_seconds"]["median"] == 1.5
    assert result["response_latency_seconds"]["unanswered_driver_utterances"] == 1


def test_multi_order_phrase_retains_each_order_for_classification_and_lateness(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [
        speech(45, order="1", action="announce", text="Заказы один и три"),
        speech(45, order="3", action="announce", text="Заказы один и три"),
    ])
    write(labels, ["order_id", "profitable"], [
        {"order_id": "1", "profitable": 1}, {"order_id": "2", "profitable": 1},
        {"order_id": "3", "profitable": 0},
    ])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["assistant_utterances"] == 1
    legacy = result["legacy_announcement_metrics"]["classification"]
    assert legacy["unique_announced"] == 2
    assert legacy["precision"] == .5
    assert legacy["recall"] == .5
    assert result["classification"]["unique_recommended"] == 0
    assert result["late_first_announcements"] == ["1", "3"]
    assert result["score_components"]["late_penalty"] == -2
    assert result["late_profitable_first_announcements"] == ["1"]


def test_phrase_grouping_preserves_different_text_speaker_and_exact_real_time(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [
        speech(1, text="Да"), speech(1, text="Да", real_second=1.001),
        speech(1, text="Нет"), speech(1, speaker="driver", action="command", text="Да"),
    ])
    result = evaluate(recording, log)
    assert result["assistant_utterances"] == 3 and result["driver_utterances"] == 1


def test_extraction_strips_outcomes_preserves_original(recording, tmp_path, monkeypatch):
    monkeypatch.setattr('scripts.extract_recorded_shift.ROOT', tmp_path)
    # Turn the small fixture into an archive including forbidden outcomes.
    source = recording / "orders.csv"
    with source.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        row.update(status="done", final_price="999", cancel_ts="")
    write(source, FIELDS["orders.csv"]+["status","final_price","cancel_ts"], rows)
    before = source.read_bytes()
    write(recording / "shifts.csv", ["shift_id","driver_id","shift_start","shift_end"], [
        dict(shift_id="1",driver_id="9",shift_start="2025-12-19 00:00:00",shift_end="2025-12-19 00:20:00")])
    output = tmp_path / "example"
    result = extract(recording, output, duration=60)
    assert result["rows"]["orders"] == 3
    assert source.read_bytes() == before
    assert {path.name for path in output.iterdir()} == set(FIELDS)
    manifest_path = tmp_path / 'runs/recorded-extractions'
    assert len(list(manifest_path.glob('*/manifest.json'))) == 1
    assert json.loads(next(manifest_path.glob('*/manifest.json')).read_text(encoding='utf-8')) == result
    with (output / "orders.csv").open(encoding="utf-8") as stream:
        assert list(csv.DictReader(stream).fieldnames) == FIELDS["orders.csv"]
    with pytest.raises(ValueError, match="empty"):
        extract(recording, output, duration=60)


def test_unknown_labels_do_not_create_false_negative_score(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(10, order="1", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id":"2","profitable":1}])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["legacy_announcement_metrics"]["classification"]["missing_announced_labels"] == ["1"]
    assert result["legacy_announcement_metrics"]["precision_20x"] is None
    assert result["known_component_sum"] is None


def test_unobserved_order_cannot_receive_complete_score(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, speaker="driver"), speech(2, order="99", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id":"99","profitable":1}])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["future_or_unknown_first_announcements"] == ["99"]
    assert result["known_component_sum"] is None


def set_feed(recording, observations):
    rows = [dict(shift_id="1", driver_id="9", ts=(datetime(2025, 12, 19) + timedelta(seconds=second)).isoformat(sep=" ", timespec="milliseconds"),
                 driver_zone="1", radius_m="1000", order_ids=";".join(keys), pickup_m=";".join(["100"] * len(keys)))
            for second, keys in observations]
    write(recording / "feed_snapshots.csv", FIELDS["feed_snapshots.csv"], rows)


def test_default_evaluation_covers_long_recording_and_final_feed(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (1200, ["2"])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [])
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1200, order="2", action="announce"),
                                         speech(1200.001, order="3", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id":"1","profitable":1}, {"order_id":"2","profitable":1}])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["duration_seconds"] == 1200
    assert result["period_basis"] == "natural_recording" and result["period_end_inclusive"]
    assert result["classification"]["unique_observed"] == 1
    assert result["order_eligibility"]["excluded_order_ids"] == ["2"]
    assert result["outside_period_announcements"] == ["3"]
    assert result["late_first_announcements"] == []
    oracle = SourceOracle(recording, "1")
    assert oracle.duration_seconds == 1200
    assert oracle.feed(oracle.end) == [("2", 100.0)]


def test_default_evaluation_extends_through_last_notification_ttl(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (1200, [])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [
        dict(shift_id="1", driver_id="9", order_id="2", sent_ts="2025-12-19 00:30:00", driver_zone="1",
             price="300", pickup_m="100", wave="1")])
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1830, order="2", action="announce")])
    result = evaluate(recording, log)
    assert result["duration_seconds"] == 1830
    assert result["outside_period_announcements"] == []
    assert result["late_first_announcements"] == ["2"]
    oracle = SourceOracle(recording, "1")
    assert oracle.duration_seconds == 1830
    assert len(oracle.notices_at(oracle.end - timedelta(milliseconds=1))) == 1
    assert oracle.notices_at(oracle.end) == []


def test_single_snapshot_has_zero_duration_and_is_still_evaluated(recording, tmp_path):
    set_feed(recording, [(0, ["1"])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [])
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(0, order="1", action="announce")])
    result = evaluate(recording, log)
    assert result["duration_seconds"] == 0
    assert result["outside_period_announcements"] == []
    assert result["unavailable_first_announcements"] == []
    oracle = SourceOracle(recording, "1")
    assert oracle.duration_seconds == 0 and oracle.feed(oracle.end) == [("1", 100.0)]


def test_explicit_evaluation_window_remains_half_open(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (1800, ["2"])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [])
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1800, order="2", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id":"1","profitable":1}, {"order_id":"2","profitable":1}])
    result = evaluate(recording, log, ground_truth=labels, duration=1800)
    assert result["duration_seconds"] == 1800 and not result["period_end_inclusive"]
    assert result["period_basis"] == "explicit_duration_override"
    assert result["outside_period_announcements"] == ["2"]
    assert result["classification"]["unique_observed"] == 1


def test_test_fragment_extraction_accepts_more_than_ten_minutes(recording, tmp_path, monkeypatch):
    monkeypatch.setattr('scripts.extract_recorded_shift.ROOT', tmp_path)
    write(recording / "shifts.csv", ["shift_id", "driver_id", "shift_start", "shift_end"], [
        dict(shift_id="1", driver_id="9", shift_start="2025-12-19 00:00:00", shift_end="2025-12-19 03:00:00")])
    result = extract(recording, tmp_path / "long-example", duration=7200)
    assert result["duration_seconds"] == 7200
    assert result["end_exclusive"] == "2025-12-19 02:00:00"
    assert result["duration_basis"] == "test_fragment_extraction_window_not_runtime_limit"


def test_http_oracle_sorts_csv_dates_independently_of_iso_separator(recording):
    set_feed(recording, [(0, ["1"]), (1200, ["2"])])
    feed_path = recording / "feed_snapshots.csv"
    feed_path.write_text(feed_path.read_text(encoding="utf-8").replace("2025-12-19 00:00:00", "2025-12-19T00:00:00"),
                         encoding="utf-8")
    oracle = SourceOracle(recording, "1")
    assert oracle.duration_seconds == 1200
    assert oracle.feed(oracle.end) == [("2", 100.0)]


def test_short_feed_orders_excluded_but_exactly_ten_seconds_eligible(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (5, ["1", "3"]), (9.999, ["3"]), (15, []), (50, [])])
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, order="1", action="recommend"),
          speech(6, order="3", action="recommend"), speech(21, order="2", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id": key, "profitable": 1} for key in ["1", "2", "3"]])
    originals = {path: path.read_bytes() for path in [*recording.glob('*.csv'), log, labels]}
    result = evaluate(recording, log, ground_truth=labels)
    eligibility = result["order_eligibility"]
    assert eligibility["excluded_order_ids"] == ["1"]
    assert eligibility["excluded_details"] == [{"order_id": "1", "feed_visible_seconds": 9.999, "had_notification": False}]
    assert eligibility["eligible_orders"] == 2
    assert result["classification"]["unique_recommended"] == 1
    assert result["classification"]["unique_observed"] == 2
    assert result["classification"]["precision"] == 1
    assert result["classification"]["recall"] == .5
    assert result["score_components"]["recommendation_accuracy_40"] == pytest.approx(80/3)
    assert result["assistant_utterances"] == 3  # Order eligibility never hides actual speech.
    assert all(path.read_bytes() == value for path, value in originals.items())


def test_repeated_feed_appearances_sum_without_filling_absent_gap(recording, tmp_path):
    set_feed(recording, [(0, ["1", "3"]), (5, ["3"]), (10, ["1", "3"]), (15, [])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [])
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(7, order="1", action="recommend")])
    write(labels, ["order_id", "profitable"], [{"order_id": "1", "profitable": 1}, {"order_id": "3", "profitable": 0}])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["order_eligibility"]["excluded_order_ids"] == []  # 5 + 5 seconds qualifies.
    assert result["late_first_announcements"] == ["1"]  # The 5-second absent gap is still unavailable.
    assert result["score_components"]["late_penalty"] == -2


def test_any_active_notification_qualifies_even_with_less_than_ten_seconds_in_window(recording, tmp_path):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(21, order="2", action="announce")])
    result = evaluate(recording, log, duration=25)
    assert result["order_eligibility"]["notification_order_ids"] == ["2"]
    assert "2" not in result["order_eligibility"]["excluded_order_ids"]
    assert result["late_first_announcements"] == []
    assert result["score_components"]["late_penalty"] == 0


def test_future_feed_and_notification_cannot_qualify_short_order_in_capped_window(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (5, []), (20, ["1"]), (40, [])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [
        dict(shift_id="1", driver_id="9", order_id="1", sent_ts="2025-12-19 00:00:20", driver_zone="1",
             price="300", pickup_m="100", wave="1")])
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, order="1", action="announce")])
    result = evaluate(recording, log, duration=10)
    assert result["order_eligibility"]["excluded_order_ids"] == ["1"]
    assert result["order_eligibility"]["excluded_details"][0]["feed_visible_seconds"] == 5
    assert result["order_eligibility"]["notification_order_ids"] == []


def test_visibility_starts_only_after_created_time_and_observed_feed(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (11, [])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [])
    order_path = recording / "orders.csv"
    with order_path.open(encoding="utf-8", newline="") as stream:
        orders = list(csv.DictReader(stream))
    next(row for row in orders if row["order_id"] == "1")["created_ts"] = "2025-12-19 00:00:05"
    write(order_path, FIELDS["orders.csv"], orders)
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(6, order="1", action="announce")])
    result = evaluate(recording, log)
    assert result["order_eligibility"]["excluded_details"] == [
        {"order_id": "1", "feed_visible_seconds": 6, "had_notification": False}]


def test_short_order_filter_never_hides_unknown_announced_ids(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (5, [])])
    write(recording / "smart_notifications.csv", FIELDS["smart_notifications.csv"], [])
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, order="1", action="announce"),
                                         speech(2, order="99", action="recommend")])
    result = evaluate(recording, log)
    assert result["order_eligibility"]["excluded_order_ids"] == ["1"]
    assert result["future_or_unknown_first_announcements"] == ["99"]
    assert result["official_total_score"] is None


@pytest.mark.parametrize("labels_by_id, expected_penalty, expected_unknown, expected_profitable", [
    (None, None, ["1", "3"], []),
    ({"1": 1}, None, ["3"], ["1"]),
    ({"1": 0, "3": 1}, -2, [], ["3"]),
    ({"1": 0, "3": 0}, 0, [], []),
])
def test_late_penalty_requires_labels_and_only_counts_profitable_orders(
        recording, tmp_path, labels_by_id, expected_penalty, expected_unknown, expected_profitable):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(45, order="1", action="announce"),
                                         speech(46, order="3", action="recommend")])
    labels = None
    if labels_by_id is not None:
        labels = tmp_path / "labels.csv"
        write(labels, ["order_id", "profitable"], [
            {"order_id": key, "profitable": value} for key, value in labels_by_id.items()])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["late_first_announcements"] == ["1", "3"]
    assert result["late_profitable_first_announcements"] == expected_profitable
    assert result["late_unlabelled_first_announcements"] == expected_unknown
    assert result["score_components"]["late_penalty"] == expected_penalty


def test_accuracy_uses_supplied_f1_formula_but_voice_score_remains_unknown(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, speaker="driver", action="command"),
                                         speech(2, order="1", action="recommend")])
    write(labels, ["order_id", "profitable"], [{"order_id": key, "profitable": 1} for key in ["1", "2", "3"]])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["legacy_announcement_metrics"]["precision_20x"] == 20
    assert result["score_components"]["recommendation_accuracy_40"] == 20
    assert "40 * F1" in result["score_components_basis"]
    assert "legacy" in result["legacy_announcement_metrics"]["basis"]
    assert set(result["uncomputed_criteria"]) == {"voice_commands_20"}
    assert result["official_total_score"] is None


def test_official_example_ten_profitable_eight_recommended_six_correct(recording, tmp_path):
    keys = [str(n) for n in range(1, 13)]
    set_feed(recording, [(0, keys), (40, [])])
    write(recording / "orders.csv", FIELDS["orders.csv"], [
        dict(order_id=key, created_ts="2025-12-19 00:00:00", from_zone="1", to_zone="2",
             trip_distance_m="1000", trip_duration_s="300", passenger_price="300", recommended_price="320")
        for key in keys])
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [
        *[speech(5, order=str(n), action="recommend") for n in [1, 2, 3, 4, 5, 6, 11, 12]],
        *[speech(6, order=str(n), action="announce") for n in [7, 8, 9, 10]],
        speech(7, order="1", action="recommend"),  # A repeat adds no ninth recommendation.
    ])
    write(labels, ["order_id", "profitable"], [
        {"order_id": key, "profitable": int(int(key) <= 10)} for key in keys])
    before = {path: path.read_bytes() for path in [*recording.glob('*.csv'), log, labels]}
    result = evaluate(recording, log, ground_truth=labels)
    metrics = result["classification"]
    assert metrics["profitable_orders"] == 10 and metrics["unique_recommended"] == 8
    assert (metrics["true_positive"], metrics["false_positive"], metrics["false_negative"]) == (6, 2, 4)
    assert metrics["precision"] == .75 and metrics["recall"] == .6
    assert metrics["f1"] == pytest.approx(2/3)
    assert result["score_components"]["recommendation_accuracy_40"] == pytest.approx(26.6666666667)
    assert result["legacy_announcement_metrics"]["classification"]["unique_announced"] == 12
    assert all(path.read_bytes() == value for path, value in before.items())


def test_only_visible_recommendations_count_and_invalid_first_does_not_block_retry(recording, tmp_path):
    set_feed(recording, [(0, ["1"]), (10, ["3"]), (20, ["1"]), (30, [])])
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    # Deliberately unsorted by CSV time. The legacy and recommendation passes
    # also revisit old times: state must be read asof, not by rewinding a clock.
    write(log, RecordedSpeechLog.COLUMNS, [
        speech(50, order="2", action="recommend"),  # TTL is exclusive.
        speech(25, order="1", action="recommend"),
        speech(5, order="1", action="recommend"),
        speech(15, order="3", action="recommend"),
        speech(5, order="3", action="recommend"),  # Future.
        speech(15, order="1", action="recommend"),  # Missing from this snapshot.
        speech(19, order="2", action="recommend"),  # Before notification.
        speech(21, order="2", action="recommend"),
    ])
    write(labels, ["order_id", "profitable"], [{"order_id": key, "profitable": 1} for key in ["1", "2", "3"]])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["classification"]["recommended_order_ids"] == ["1", "2", "3"]
    assert result["score_components"]["recommendation_accuracy_40"] == 40
    assert [(row["line"], row["order_id"], row["reason"]) for row in result["invalid_recommendations"]] == [
        (6, "3", "future_or_unknown"), (7, "1", "not_visible"),
        (8, "2", "future_or_unknown"), (2, "2", "not_visible")]
    assert result["known_component_sum"] is None  # Invalid advice is reported, not silently forgiven.


def test_invalid_advice_is_excluded_from_precision_but_unreached_positive_remains_in_recall(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(5, order="1", action="recommend"),
          speech(5, order="2", action="recommend"), speech(45, order="3", action="recommend"),
          speech(5, order="99", action="recommend"), speech(51, order="1", action="recommend"),
          speech(5, action="recommend")])
    write(labels, ["order_id", "profitable"], [
        {"order_id": "1", "profitable": 1}, {"order_id": "2", "profitable": 1},
        {"order_id": "3", "profitable": 0}])
    result = evaluate(recording, log, ground_truth=labels)
    metrics = result["classification"]
    assert metrics["unique_recommended"] == 1 and metrics["true_positive"] == 1
    assert metrics["false_positive"] == 0 and metrics["false_negative"] == 1
    assert metrics["precision"] == 1 and metrics["recall"] == .5
    assert result["score_components"]["recommendation_accuracy_40"] == pytest.approx(80/3)
    assert len(result["invalid_recommendations"]) == 5
    assert {row["reason"] for row in result["invalid_recommendations"]} == {
        "future_or_unknown", "not_visible", "outside_period", "missing_order_id"}


@pytest.mark.parametrize("labels_by_id", [None, {"1": 1}, {"1": 0, "2": 0}, {"2": 1, "3": 0}])
def test_accuracy_unknown_when_any_eligible_ground_truth_is_missing(recording, tmp_path, labels_by_id):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(5, order="1", action="recommend")])
    labels = None
    if labels_by_id is not None:
        labels = tmp_path / "labels.csv"
        write(labels, ["order_id", "profitable"], [
            {"order_id": key, "profitable": value} for key, value in labels_by_id.items()])
    result = evaluate(recording, log, ground_truth=labels)
    assert not result["classification"]["observed_labels_complete"]
    assert result["classification"]["f1"] is None
    assert result["score_components"]["recommendation_accuracy_40"] is None
    assert result["official_total_score"] is None


@pytest.mark.parametrize("action", ["announce", "info", "recommend"])
def test_no_valid_recommendations_scores_zero_without_ground_truth(recording, tmp_path, action):
    log = tmp_path / "log.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(45, order="1", action=action)])
    result = evaluate(recording, log)
    assert result["classification"]["unique_recommended"] == 0
    assert result["classification"]["precision"] == result["classification"]["recall"] == result["classification"]["f1"] == 0
    assert result["score_components"]["recommendation_accuracy_40"] == 0
    if action == "recommend":
        assert result["invalid_recommendations"][0]["reason"] == "not_visible"


def test_no_profitable_orders_scores_zero_and_counts_false_positives(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(5, order="1", action="recommend")])
    write(labels, ["order_id", "profitable"], [{"order_id": key, "profitable": 0} for key in ["1", "2", "3"]])
    result = evaluate(recording, log, ground_truth=labels)
    metrics = result["classification"]
    assert metrics["profitable_orders"] == metrics["true_positive"] == metrics["false_negative"] == 0
    assert metrics["false_positive"] == 1
    assert metrics["precision"] == metrics["recall"] == metrics["f1"] == 0
    assert result["score_components"]["recommendation_accuracy_40"] == 0


def test_multiorder_recommendation_counts_each_unique_order_and_speech_once(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [
        speech(10, order="1", action="recommend", text="Бери первый или третий"),
        speech(10, order="3", action="recommend", text="Бери первый или третий"),
        speech(21, order="2", action="announce"),
    ])
    write(labels, ["order_id", "profitable"], [
        {"order_id": "1", "profitable": 1}, {"order_id": "2", "profitable": 1},
        {"order_id": "3", "profitable": 0}])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["assistant_utterances"] == 2
    assert result["classification"]["recommended_order_ids"] == ["1", "3"]
    assert result["classification"]["precision"] == result["classification"]["recall"] == .5
    assert result["score_components"]["recommendation_accuracy_40"] == 20
