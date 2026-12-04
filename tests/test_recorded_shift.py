"""Causal prefix replay and acknowledged speech logs; no model/network/live DB."""

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from driver_demand.backend.recorded_shift import (
    RecordedShift, RecordedShiftError, RecordedShiftRuntime, RecordedSpeechLog,
)


BASE = datetime(2025, 12, 10, 12)
REAL = datetime(2026, 12, 4, 3, tzinfo=timezone.utc)
FIELDS = {
    "feed_snapshots": "shift_id,driver_id,ts,driver_zone,radius_m,order_ids,pickup_m".split(","),
    "smart_notifications": "shift_id,driver_id,order_id,sent_ts,driver_zone,price,pickup_m,wave".split(","),
    "orders": "order_id,created_ts,from_zone,to_zone,trip_distance_m,trip_duration_s,passenger_price,recommended_price".split(","),
    "zone_distances": "zone_a,zone_b,distance_km".split(","),
}


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat(sep=" ", timespec="milliseconds")


def write(folder, name, rows, extra=()):
    with (folder / (name + ".csv")).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS[name] + list(extra))
        writer.writerows(rows)


def rows(folder, name):
    with (folder / (name + ".csv")).open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))[1:]


@pytest.fixture
def folder(tmp_path):
    data = tmp_path / "final_shift"
    data.mkdir()
    write(data, "feed_snapshots", [
        ["shift-01", "007", at(0), "1", 15000, "001;2", "110;220"],
        ["shift-01", "007", at(10), "2", 15000, "", ""],
        ["shift-01", "007", at(20), "2", 15000, "3;001", "500;90"],
        ["shift-01", "007", at(600), "4", 15000, "4", "700"],
    ])
    write(data, "smart_notifications", [
        ["shift-01", "007", "3", at(4), "1", 450, 350, 1],
        ["shift-01", "007", "4", at(60), "3", 550, 750, 2],
    ])
    write(data, "orders", [
        ["001", at(-1), "1", "2", 2000, 300, 250, 300],
        ["2", at(5), "2", "3", 3000, 400, 350, 400],
        ["3", at(3), "1", "2", 4000, 500, 450, 500],
        ["4", at(59), "3", "4", 5000, 600, 550, 600],
        # Not observed by the chosen driver: even an old created_ts cannot expose it.
        ["5", at(-1000), "1", "4", 6000, 700, 650, 700],
    ])
    write(data, "zone_distances", [["1", "1", 0], ["1", "2", 3.25], ["2", "1", 3.5]])
    return data


class Clock:
    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds

    def wall(self):
        return REAL + timedelta(seconds=self.seconds)


def runtime(folder, clock=None, **options):
    clock = clock or Clock()
    rt = RecordedShiftRuntime(RecordedShift.from_folder(folder), clock=clock,
        wall_clock=clock.wall, run_id_factory=lambda: "test-run", **options)
    return rt, clock


def ids(items):
    return [item["order_id"] for item in items]


def test_idle_has_metadata_but_no_decision_inputs(folder):
    rt, _ = runtime(folder)
    value = rt.snapshot()
    assert value["status"] == "idle" and value["simulated_at"] is None
    assert value["feed"]["orders"] == value["notifications"] == value["known_orders"] == []
    assert value["driver_zone"] is None
    assert value["snapshot_id"] is None
    assert rt.metadata["source_start"] == at(0)
    assert rt.metadata["duration_seconds"] == 600
    assert rt.metadata["end_at"] == rt.metadata["last_event_at"] == at(600)
    assert not {"source_end", "feed_count", "earnings", "rides"} & rt.metadata.keys()
    with pytest.raises(RecordedShiftError):
        rt.validate_visible("001")
    with pytest.raises(RecordedShiftError):
        rt.asof(at(0))


def test_created_time_and_first_observation_are_both_required(folder):
    rt, clock = runtime(folder)
    value = rt.start()
    assert ids(value["feed"]["orders"]) == ["001"]
    assert ids(value["known_orders"]) == ["001"]
    assert value["feed"]["orders"][0]["observed_first_ts"] == at(0)
    clock.seconds = 3
    assert ids(rt.snapshot()["known_orders"]) == ["001"]  # 3 exists but has not appeared.
    clock.seconds = 4
    assert ids(rt.snapshot()["known_orders"]) == ["001", "3"]
    clock.seconds = 5
    assert ids(rt.snapshot()["known_orders"]) == ["001", "2", "3"]
    assert ids(rt.snapshot()["feed"]["orders"]) == ["001", "2"]
    assert "5" not in ids(rt.snapshot()["known_orders"])


def test_exact_last_snapshot_empty_feed_and_paired_pickups(folder):
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 5
    assert [(row["order_id"], row["pickup_m"]) for row in rt.snapshot()["feed"]["orders"]] == [("001", 110), ("2", 220)]
    clock.seconds = 10
    assert rt.snapshot()["feed"] == {"ts": at(10), "radius_m": 15000, "orders": []}
    clock.seconds = 20
    value = rt.snapshot()
    assert [(row["order_id"], row["pickup_m"]) for row in value["feed"]["orders"]] == [("3", 500), ("001", 90)]
    assert value["driver_zone"] == "2"


def test_notification_ttl_boundaries_and_preannouncement_revalidation(folder):
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 3.999
    assert not rt.snapshot()["notifications"]
    clock.seconds = 4
    notice = rt.snapshot()["notifications"][0]
    assert notice["remaining_seconds"] == 30 and notice["expires_at"] == at(34)
    assert notice["order"]["order_id"] == "3" and notice["price"] == 450
    assert rt.validate_visible("3", notification_id=notice["id"])["pickup_m"] == 350
    clock.seconds = 33.999
    assert rt.snapshot()["notifications"][0]["remaining_seconds"] == .001
    clock.seconds = 34
    assert not rt.snapshot()["notifications"]
    # Still in the feed, but its old notification cannot be announced now.
    assert rt.validate_visible("3")["order_id"] == "3"
    with pytest.raises(RecordedShiftError, match="истекло"):
        rt.validate_visible("3", notification_id=notice["id"])


def test_notification_clock_can_start_a_recording_before_first_feed(folder):
    feed = rows(folder, "feed_snapshots")
    write(folder, "feed_snapshots", feed[1:])
    rt, _ = runtime(folder)
    assert rt.metadata["source_start"] == at(4)
    value = rt.start()
    assert not value["feed"]["orders"] and value["driver_zone"] == "1"
    assert ids(value["notifications"]) == ["3"]


def test_finished_run_is_frozen_and_has_no_boundary_or_late_notifications(folder):
    notice_rows = rows(folder, "smart_notifications")
    notice_rows.append(["shift-01", "007", "4", at(599), "3", 550, 750, 3])
    write(folder, "smart_notifications", notice_rows)
    rt, clock = runtime(folder, duration_seconds=600)
    rt.start()
    clock.seconds = 599
    assert rt.snapshot()["notifications"][0]["remaining_seconds"] == 1
    clock.seconds = 600
    end = rt.snapshot()
    assert end["status"] == "finished" and end["elapsed_seconds"] == 600
    assert not end["notifications"] and ids(end["feed"]["orders"]) == ["3", "001"]
    clock.seconds = 100000
    assert rt.snapshot() == end and rt.start() == end
    with pytest.raises(RecordedShiftError):
        rt.validate_visible("001")
    with pytest.raises(RecordedShiftError):
        rt.record_action("accept", "001", utterance_id="too-late")


@pytest.mark.parametrize("last_at", [20, 7200.125])
@pytest.mark.parametrize("last_ids,last_pickups", [("3;001", "500;90"), ("", "")])
def test_natural_run_finishes_at_last_feed_including_its_exact_final_row(folder, last_at, last_ids, last_pickups):
    first = rows(folder, "feed_snapshots")[0]
    write(folder, "feed_snapshots", [first, ["shift-01", "007", at(last_at), "9", 6000, last_ids, last_pickups]])
    write(folder, "smart_notifications", [])
    rt, clock = runtime(folder)
    assert rt.metadata["duration_seconds"] == last_at
    assert rt.metadata["end_at"] == rt.metadata["last_event_at"] == at(last_at)
    rt.start()
    if last_at > 600:
        clock.seconds = 601
        assert rt.snapshot()["status"] == "running"
    clock.seconds = last_at - .001
    assert rt.snapshot()["status"] == "running"
    assert rt.snapshot()["feed"]["ts"] == at(0)
    clock.seconds = last_at
    end = rt.snapshot()
    assert end["status"] == "finished" and end["simulated_at"] == at(last_at)
    assert end["driver_zone"] == "9"
    assert end["feed"]["ts"] == at(last_at)
    assert ids(end["feed"]["orders"]) == (last_ids.split(";") if last_ids else [])
    assert rt.asof(at(last_at)) == end
    assert rt.asof(at(last_at - .001))["status"] == "running"
    clock.seconds = last_at + 100000
    assert rt.snapshot() == rt.start() == end
    with pytest.raises(RecordedShiftError):
        rt.asof(at(last_at + .001))


def test_natural_run_extends_past_last_feed_for_complete_notification_ttl(folder):
    write(folder, "smart_notifications", [["shift-01", "007", "4", at(599), "3", 550, 750, 3]])
    rt, clock = runtime(folder)
    assert rt.metadata["last_event_at"] == at(600)
    assert rt.metadata["duration_seconds"] == 629 and rt.metadata["end_at"] == at(629)
    rt.start()
    clock.seconds = 599
    assert rt.snapshot()["notifications"][0]["remaining_seconds"] == 30
    clock.seconds = 600
    assert rt.snapshot()["status"] == "running"
    assert ids(rt.snapshot()["feed"]["orders"]) == ["4"]
    clock.seconds = 628.999
    notice = rt.snapshot()["notifications"][0]
    assert notice["expires_at"] == at(629) and notice["remaining_seconds"] == .001
    clock.seconds = 629
    assert rt.snapshot()["status"] == "finished" and not rt.snapshot()["notifications"]


@pytest.mark.parametrize("ttl", [30, 45])
def test_notification_only_recording_starts_at_first_sent_and_finishes_after_last_ttl(folder, ttl):
    write(folder, "feed_snapshots", [])
    rt, clock = runtime(folder, notification_ttl_seconds=ttl)
    assert rt.metadata["start_at"] == at(4)
    assert rt.metadata["last_event_at"] == at(60)
    assert rt.metadata["duration_seconds"] == 56 + ttl
    assert rt.metadata["end_at"] == at(60 + ttl)
    assert ids(rt.start()["notifications"]) == ["3"]
    clock.seconds = 56
    assert ids(rt.snapshot()["notifications"]) == ["4"]
    clock.seconds = 56 + ttl - .001
    assert rt.snapshot()["notifications"][0]["remaining_seconds"] == .001
    clock.seconds = 56 + ttl
    end = rt.snapshot()
    assert end["status"] == "finished" and not end["notifications"]
    assert end["feed"]["ts"] is None and end["driver_zone"] == "3"


def test_single_instant_feed_finishes_immediately_with_its_recorded_orders(folder):
    write(folder, "feed_snapshots", rows(folder, "feed_snapshots")[:1])
    write(folder, "smart_notifications", [])
    rt, clock = runtime(folder)
    assert rt.metadata["duration_seconds"] == 0
    assert rt.metadata["start_at"] == rt.metadata["end_at"] == rt.metadata["last_event_at"] == at(0)
    assert rt.snapshot()["status"] == "idle" and rt.snapshot()["feed"]["orders"] == []
    end = rt.start()
    assert end["status"] == "finished" and end["remaining_seconds"] == 0
    assert ids(end["feed"]["orders"]) == ["001"]
    assert end["feed"]["ts"] == at(0) and rt.asof(at(0)) == end
    clock.seconds = 10000
    assert rt.snapshot() == end
    with pytest.raises(RecordedShiftError):
        rt.validate_visible("001")


def test_natural_boundaries_ignore_order_creation_times_and_outcome_columns(folder):
    expected = runtime(folder)[0].metadata
    order_rows = rows(folder, "orders")
    for index, row in enumerate(order_rows):
        row[1] = at(-100000 if index % 2 else 100000)
    write(folder, "orders", [row + [at(200000), "completed"] for row in order_rows],
          extra=("completed_ts", "status"))
    notice_rows = rows(folder, "smart_notifications")
    write(folder, "smart_notifications", [row + [at(300000)] for row in notice_rows], extra=("reaction_ts",))
    assert runtime(folder)[0].metadata == expected


def test_start_is_idempotent_and_new_run_is_explicit(folder):
    clock = Clock()
    keys = iter(["first", "second"])
    rt = RecordedShiftRuntime(RecordedShift.from_folder(folder), clock=clock,
        wall_clock=clock.wall, run_id_factory=lambda: next(keys))
    assert rt.start()["run_id"] == "first"
    clock.seconds = 20
    assert rt.start()["elapsed_seconds"] == 20
    restarted = rt.start(new_run=True)
    assert restarted["run_id"] == "second" and restarted["elapsed_seconds"] == 0
    with pytest.raises(RecordedShiftError):
        rt.validate_visible("001", run_id="first")
    # No pause, seek or advance controls exist in this mode.
    assert all(not hasattr(rt, name) for name in ("pause", "seek", "advance", "speed"))


def test_monotonic_clock_never_rewinds_or_uses_wall_time_for_progress(folder):
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 25
    before = rt.snapshot()
    clock.seconds = 10
    assert rt.snapshot() == before
    rt._wall_clock = lambda: REAL + timedelta(days=500)
    assert rt.snapshot() == before


def test_asof_rejects_future_and_preserves_a_past_view(folder):
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 20
    past = rt.asof(at(5))
    assert past["simulated_at"] == at(5) and ids(past["feed"]["orders"]) == ["001", "2"]
    with pytest.raises(RecordedShiftError):
        rt.asof(at(20.001))
    with pytest.raises(RecordedShiftError):
        rt.asof(at(-1))
    assert rt.snapshot()["simulated_at"] == at(20)


def test_snapshot_identity_tracks_ordered_visible_feed_and_run(folder):
    clock = Clock()
    keys = iter(["first", "second"])
    rt = RecordedShiftRuntime(RecordedShift.from_folder(folder), clock=clock,
        wall_clock=clock.wall, run_id_factory=lambda: next(keys))
    first = rt.start()["snapshot_id"]
    clock.seconds = 4
    assert rt.snapshot()["snapshot_id"] == first  # A notice alone is not a new feed.
    clock.seconds = 5
    created = rt.snapshot()["snapshot_id"]
    assert created != first  # A formerly future-created entry is now visible.
    clock.seconds = 10
    empty = rt.snapshot()["snapshot_id"]
    assert empty != created
    clock.seconds = 19
    assert rt.snapshot()["snapshot_id"] == empty
    assert rt.asof(at(0))["snapshot_id"] == first
    assert rt.start(new_run=True)["snapshot_id"] != first


def test_history_context_is_half_open_and_includes_empty_snapshots(folder):
    rt, clock = runtime(folder)
    with pytest.raises(RecordedShiftError):
        rt.history_context(at(0))
    rt.start()
    assert rt.history_context(at(0)) == {
        "feed_count_30s": 0, "feed_orders_mean_30s": 0.0, "notification_count_30s": 0}
    clock.seconds = 100
    assert rt.history_context(at(30)) == {
        "feed_count_30s": 3, "feed_orders_mean_30s": 4 / 3, "notification_count_30s": 1}
    assert rt.history_context(at(30.001)) == {
        "feed_count_30s": 2, "feed_orders_mean_30s": 1.0, "notification_count_30s": 1}
    assert rt.history_context(at(20)) == {
        "feed_count_30s": 2, "feed_orders_mean_30s": 1.0, "notification_count_30s": 1}
    assert rt.history_context(at(4))["notification_count_30s"] == 0
    assert rt.history_context(at(34))["notification_count_30s"] == 1
    assert rt.history_context(at(34.001))["notification_count_30s"] == 0
    assert rt.history_context(at(60))["notification_count_30s"] == 0
    assert rt.history_context(at(60.001))["notification_count_30s"] == 1
    assert rt.history_context(at(100))["feed_orders_mean_30s"] == 0.0
    for instant in (at(-.001), at(100.001)):
        with pytest.raises(RecordedShiftError):
            rt.history_context(instant)


def test_large_monotonic_float_roundoff_never_rejects_its_own_published_time(folder):
    clock = Clock()
    clock.seconds = 1000000.1
    rt, _ = runtime(folder, clock)
    rt.start()
    start_real = clock.wall()
    clock.seconds += .002
    assert clock.seconds - 1000000.1 < .002
    instant = rt.snapshot()["simulated_at"]
    assert instant == at(.002)
    assert rt.asof(instant)["simulated_at"] == instant
    assert rt.history_context(instant)["feed_count_30s"] == 1
    assert rt.csv_time_at(start_real + timedelta(milliseconds=2)) == instant
    for read in (rt.asof, rt.history_context):
        with pytest.raises(RecordedShiftError):
            read(at(.003))


def test_real_speech_timestamp_maps_to_the_instant_not_its_later_ack(folder):
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 15
    assert rt.csv_time_at(REAL + timedelta(seconds=12.345)) == at(12.345)
    with pytest.raises(RecordedShiftError):
        rt.csv_time_at(REAL + timedelta(seconds=15.001))
    with pytest.raises(RecordedShiftError):
        rt.csv_time_at(REAL - timedelta(milliseconds=1))


def test_static_distances_remain_directional_and_never_invent_missing_pairs(folder):
    rt, _ = runtime(folder)
    assert rt.distance("1", "2") == 3.25 and rt.distance("2", "1") == 3.5
    assert rt.distance("1", "1") == 0 and rt.distance("3", "4") is None


def test_driver_actions_only_append_idempotent_counterfactual_ledger(folder):
    hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in folder.glob("*.csv")}
    rt, clock = runtime(folder)
    before = rt.start()
    entry = rt.record_action("bid", "001", 200, utterance_id="spoken-1", run_id=rt.run_id)
    assert entry["counterfactual"] and entry["bid"] == 200 and entry["order_id"] == "001"
    assert rt.snapshot() == before
    assert rt.record_action("bid", "001", 200, utterance_id="spoken-1") == entry
    assert len(rt.actions()) == 1
    with pytest.raises(RecordedShiftError):
        rt.record_action("bid", "001", 300, utterance_id="spoken-1")
    clock.seconds = 10  # Empty feed, order 001 is known but not currently visible.
    with pytest.raises(RecordedShiftError):
        rt.record_action("accept", "001", utterance_id="spoken-2")
    assert rt.record_action("bid", "001", 200, utterance_id="spoken-1") == entry
    assert hashes == {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in folder.glob("*.csv")}


def test_concurrent_action_retries_are_exactly_once_and_return_defensive_copies(folder):
    rt, _ = runtime(folder)
    rt.start()
    with ThreadPoolExecutor(max_workers=8) as pool:
        outputs = list(pool.map(lambda _: rt.record_action("accept", "001", utterance_id="same"), range(20)))
    assert len(rt.actions()) == 1 and all(row == outputs[0] for row in outputs)
    outputs[0]["order_id"] = "foreign"
    rt.actions()[0]["order_id"] = "foreign"
    view = rt.snapshot()
    view["feed"]["orders"][0]["passenger_price"] = -1
    assert rt.actions()[0]["order_id"] == "001"
    assert rt.snapshot()["feed"]["orders"][0]["passenger_price"] == 250


def test_counterfactual_completion_binds_prior_accept_even_after_order_leaves_feed(folder):
    rt, clock = runtime(folder)
    rt.start()
    rt.record_action("accept", "001", utterance_id="accepted")
    clock.seconds = 10
    before = rt.snapshot()
    assert before["feed"]["orders"] == []
    completion = rt.record_action("complete", "001", utterance_id="completed")
    assert completion["order_id"] == "001" and completion["action"] == "complete"
    assert rt.record_action("complete", "001", utterance_id="completed") == completion
    assert rt.snapshot() == before and len(rt.actions()) == 2
    for order in ("001", "3", None):
        with pytest.raises(RecordedShiftError):
            rt.record_action("complete", order, utterance_id="different")


@pytest.mark.parametrize("duration", [None, 600])
def test_valid_future_prefix_changes_cannot_change_snapshots_or_decisions(folder, tmp_path, duration):
    other = tmp_path / "alternative"
    shutil.copytree(folder, other)
    changed = rows(other, "feed_snapshots")
    changed[-1] = ["shift-01", "007", at(700), "99", 99999, "5;4", "0;1000"]
    write(other, "feed_snapshots", changed)
    changed = rows(other, "smart_notifications")
    changed[-1] = ["shift-01", "007", "5", at(80), "99", 99999, 99999, 99]
    write(other, "smart_notifications", changed)
    changed = rows(other, "orders")
    changed[3] = ["4", at(69), "99", "99", 99999, 99999, 99999, 99999]
    changed[4] = ["5", at(79), "99", "99", 99999, 99999, 99999, 99999]
    write(other, "orders", changed)
    first, a = runtime(folder, duration_seconds=duration)
    second, b = runtime(other, duration_seconds=duration)

    def causal(value):
        # Whole-file schedule metadata can differ; it is not model input.
        return {key: item for key, item in value.items()
                if key not in {"duration_seconds", "end_at", "last_event_at", "remaining_seconds"}}

    assert causal(first.metadata) == causal(second.metadata)
    assert causal(first.start()) == causal(second.start())
    for now in (3, 4, 5, 10, 20, 33.999, 34, 50):
        a.seconds = b.seconds = now
        assert causal(first.snapshot()) == causal(second.snapshot())
        assert first.history_context(at(now)) == second.history_context(at(now))
        for key in ("001", "2", "3", "4", "5"):
            outcomes = []
            for rt in (first, second):
                try:
                    outcomes.append(rt.validate_visible(key))
                except RecordedShiftError as exc:
                    outcomes.append(type(exc))
            assert outcomes[0] == outcomes[1]


def test_outcome_columns_are_not_parsed_or_exposed(folder):
    order_rows = rows(folder, "orders")
    write(folder, "orders", [row + ["cancel", "NaN", "not-a-date"] for row in order_rows],
          extra=("status", "final_price", "cancel_ts"))
    notice_rows = rows(folder, "smart_notifications")
    write(folder, "smart_notifications", [row + ["not-a-date", "accept"] for row in notice_rows],
          extra=("reaction_ts", "status"))
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 5
    serialized = json.dumps(rt.snapshot())
    assert "cancel_ts" not in serialized and "reaction_ts" not in serialized and "final_price" not in serialized
    assert rt.validate_visible("001")["passenger_price"] == 250


def test_multiple_shifts_require_selection_and_unrelated_orders_are_not_loaded(folder):
    feed = rows(folder, "feed_snapshots")
    feed.append(["other-shift", "999", "bad-unselected-time", "8", "bad", "unknown", "bad"])
    write(folder, "feed_snapshots", feed)
    with pytest.raises(RecordedShiftError, match="несколько смен"):
        RecordedShift.from_folder(folder)
    recording = RecordedShift.from_folder(folder, shift_id="shift-01")
    assert recording.metadata["driver_id"] == "007"
    assert set(recording._orders) == {"001", "2", "3", "4"}
    with pytest.raises(RecordedShiftError, match="нет событий"):
        RecordedShift.from_folder(folder, shift_id="absent")


@pytest.mark.parametrize("kind", ["paired", "half_empty", "duplicate_id", "bad_number", "bad_time", "driver", "conflict_feed", "conflict_notice", "missing_order", "bad_header", "bad_wave", "duplicate_distance"])
def test_strict_validation_rejects_ambiguous_or_malformed_selected_data(folder, kind):
    if kind in {"paired", "half_empty", "duplicate_id", "bad_number", "bad_time", "driver", "conflict_feed"}:
        data = rows(folder, "feed_snapshots")
        if kind == "paired": data[0][-1] = "1"
        elif kind == "half_empty": data[0][-1] = ""
        elif kind == "duplicate_id": data[0][-2] = "001;001"
        elif kind == "bad_number": data[0][-1] = "NaN;2"
        elif kind == "bad_time": data[0][2] = "2025-99-99 00:00:00"
        elif kind == "driver": data[1][1] = "other"
        else: data.append(["shift-01", "007", at(0), "99", 15000, "", ""])
        write(folder, "feed_snapshots", data)
    elif kind in {"conflict_notice", "bad_wave"}:
        data = rows(folder, "smart_notifications")
        if kind == "conflict_notice": data.append(data[0][:-3] + [900, 350, 1])
        else: data[0][-1] = "1.5"
        write(folder, "smart_notifications", data)
    elif kind == "missing_order": write(folder, "orders", rows(folder, "orders")[1:])
    elif kind == "bad_header": (folder / "orders.csv").write_text("order_id,order_id\n1,2\n", encoding="utf-8")
    else: write(folder, "zone_distances", rows(folder, "zone_distances") + [["1", "2", 900]])
    with pytest.raises(RecordedShiftError):
        RecordedShift.from_folder(folder)


def test_identical_duplicate_events_are_deduplicated(folder):
    for name in FIELDS:
        data = rows(folder, name)
        write(folder, name, data + data[:1])
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 4
    assert len(rt.snapshot()["notifications"]) == 1
    assert ids(rt.snapshot()["feed"]["orders"]) == ["001"]
    clock.seconds = 5
    assert rt.history_context(at(5)) == {
        "feed_count_30s": 2, "feed_orders_mean_30s": 2.0, "notification_count_30s": 2}


def test_same_timestamp_radius_only_adjustment_uses_last_csv_value(folder):
    feed = rows(folder, "feed_snapshots")
    adjustment = list(feed[0])
    adjustment[4] = "6518"
    write(folder, "feed_snapshots", feed + [adjustment])
    rt, clock = runtime(folder)
    snapshot = rt.start()
    assert snapshot["feed"]["radius_m"] == 6518
    assert ids(snapshot["feed"]["orders"]) == ["001"]
    clock.seconds = 1
    assert rt.history_context(at(1))["feed_count_30s"] == 2


def speech_log(folder, tmp_path):
    rt, clock = runtime(folder)
    rt.start()
    log = RecordedSpeechLog(tmp_path / "output" / "log.csv",
                            csv_now=lambda: rt.snapshot()["simulated_at"], real_now=clock.wall)
    return rt, clock, log


def append(log, **changes):
    item = {"csv_ts": at(2.345), "speaker": "assistant", "order_id": "001", "action": "info",
            "bid": 200, "text": "Предлагаю 200 рублей, хорошо?", "real_ts": REAL + timedelta(seconds=2.345),
            "utterance_id": "audio-1", **changes}
    return log.append(**item)


def test_logger_only_records_actual_ack_with_exact_seven_columns_and_milliseconds(folder, tmp_path):
    rt, clock, log = speech_log(folder, tmp_path)
    clock.seconds = 5
    rt.snapshot()  # A visible notification or queued speech does not log itself.
    with log.path.open(encoding="utf-8", newline="") as stream:
        assert list(csv.reader(stream)) == [list(log.COLUMNS)]
    assert append(log)
    with log.path.open(encoding="utf-8", newline="") as stream:
        result = list(csv.DictReader(stream))
    assert len(result) == 1 and tuple(result[0]) == log.COLUMNS
    assert result[0]["ts"] == "2025-12-10 12:00:02" and result[0]["real_ts"] == "2026-12-04 12:00:02.345"
    assert result[0]["order_id"] == "001" and result[0]["bid"] == "200"


def test_logger_timezone_is_configurable_and_validation_keeps_subsecond_precision(folder, tmp_path):
    rt, clock = runtime(folder)
    rt.start()
    clock.seconds = 5
    log = RecordedSpeechLog(tmp_path / "utc.csv", csv_now=lambda: rt.snapshot()["simulated_at"],
                            real_now=clock.wall, timezone_name="UTC")
    assert append(log)
    with log.path.open(encoding="utf-8", newline="") as stream:
        assert list(csv.DictReader(stream))[0]["real_ts"] == "2026-12-04 03:00:02.345"
    with pytest.raises(RecordedShiftError):
        append(log, utterance_id="future", csv_ts=at(5.001))
    with pytest.raises(RecordedShiftError):
        RecordedSpeechLog(tmp_path / "invalid.csv", csv_now=lambda: at(5), timezone_name="Unknown/Nowhere")


def test_logger_duplicate_delivery_and_reopen_are_idempotent(folder, tmp_path):
    rt, clock, log = speech_log(folder, tmp_path)
    clock.seconds = 5
    assert append(log) and not append(log)
    restored = RecordedSpeechLog(log.path, csv_now=lambda: rt.snapshot()["simulated_at"], real_now=clock.wall)
    assert not append(restored)
    with pytest.raises(RecordedShiftError, match="другой реплики"):
        append(restored, text="Другая реплика")
    with log.path.open(encoding="utf-8", newline="") as stream:
        assert len(list(csv.reader(stream))) == 2


def test_logger_recovers_csv_from_committed_ack_journal(folder, tmp_path):
    rt, clock, log = speech_log(folder, tmp_path)
    clock.seconds = 5
    append(log)
    # Simulate interruption after journal commit but before the corresponding CSV flush.
    log.path.write_text(",".join(log.COLUMNS) + "\n", encoding="utf-8")
    restored = RecordedSpeechLog(log.path, csv_now=lambda: rt.snapshot()["simulated_at"], real_now=clock.wall)
    assert not append(restored)
    with log.path.open(encoding="utf-8", newline="") as stream:
        assert len(list(csv.reader(stream))) == 2


@pytest.mark.parametrize("changes", [
    {"csv_ts": at(5.001)}, {"real_ts": REAL + timedelta(seconds=5.001)},
    {"real_ts": "2026-12-04 03:00:02.345"}, {"csv_ts": "2025-12-10 12:00:02.3459"},
    {"order_id": 1}, {"bid": float("inf")}, {"bid": 0}, {"bid": 200.001},
    {"speaker": "passenger"}, {"text": ""}, {"utterance_id": "../unsafe"},
])
def test_logger_rejects_future_or_invalid_speech_without_writing(folder, tmp_path, changes):
    _, clock, log = speech_log(folder, tmp_path)
    clock.seconds = 5
    before = log.path.read_bytes()
    with pytest.raises(RecordedShiftError):
        append(log, **changes)
    assert log.path.read_bytes() == before


def test_logger_concurrent_ack_retries_flush_exactly_one_row(folder, tmp_path):
    _, clock, log = speech_log(folder, tmp_path)
    clock.seconds = 5
    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(pool.map(lambda _: append(log, speaker="driver", action="command"), range(20)))
    assert sum(values) == 1
    with log.path.open(encoding="utf-8", newline="") as stream:
        assert len(list(csv.reader(stream))) == 2
