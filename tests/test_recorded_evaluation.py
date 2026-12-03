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
    assert result["classification"] is None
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
    assert result["classification"]["unique_announced"] == 3
    assert result["classification"]["precision"] == pytest.approx(2/3)
    assert result["classification"]["recall"] == 1
    assert result["late_first_announcements"] == ["3", "2"]
    assert result["score_components"]["late_penalty"] == -4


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
    assert result["classification"]["missing_announced_labels"] == ["1"]
    assert result["score_components"]["precision_20x"] is None
    assert result["known_component_sum"] is None


def test_unobserved_order_cannot_receive_complete_score(recording, tmp_path):
    log, labels = tmp_path / "log.csv", tmp_path / "labels.csv"
    write(log, RecordedSpeechLog.COLUMNS, [speech(1, speaker="driver"), speech(2, order="99", action="announce")])
    write(labels, ["order_id", "profitable"], [{"order_id":"99","profitable":1}])
    result = evaluate(recording, log, ground_truth=labels)
    assert result["future_or_unknown_first_announcements"] == ["99"]
    assert result["known_component_sum"] is None


def set_feed(recording, observations):
    rows = [dict(shift_id="1", driver_id="9", ts=(datetime(2025, 12, 19) + timedelta(seconds=second)).isoformat(sep=" "),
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
    assert result["classification"]["unique_observed"] == 2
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
