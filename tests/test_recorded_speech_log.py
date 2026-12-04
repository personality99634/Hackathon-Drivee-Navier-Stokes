"""The public speech CSV contract, including atomic multi-order utterances."""
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json

import pytest

from driver_demand.backend import recorded_shift
from driver_demand.backend.recorded_shift import RecordedShiftError, RecordedSpeechLog


CSV_TS = "2025-12-22 08:01:12"
REAL_TS = datetime(2026, 12, 4, 1, 1, 12, 340000, tzinfo=timezone.utc)


def make_log(path):
    return RecordedSpeechLog(path, csv_now=lambda: CSV_TS, real_now=lambda: REAL_TS)


def record(log, **changes):
    return log.append(**{
        "csv_ts": CSV_TS, "speaker": "assistant", "action": "info",
        "text": "Сравниваю заказы 001 и 2.", "real_ts": REAL_TS,
        "utterance_id": "phrase-1", **changes,
    })


def read(log):
    with log.path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_one_phrase_yields_distinct_order_rows_with_exact_shared_fields(tmp_path):
    log = make_log(tmp_path / "log.csv")
    assert record(log, order_ids=iter(["001", "2", "001", "0002"]))
    rows = read(log)
    assert [row["order_id"] for row in rows] == ["001", "2", "0002"]
    assert all(tuple(row) == RecordedSpeechLog.COLUMNS for row in rows)
    assert all(row["ts"] == CSV_TS and row["real_ts"] == "2026-12-04 10:01:12.340" for row in rows)
    assert all(row["text"] == rows[0]["text"] and row["bid"] == "" for row in rows)
    journal = [json.loads(line) for line in log._journal.read_text(encoding="utf-8").splitlines()]
    assert len(journal) == 1 and journal[0]["rows"] == rows


def test_whole_batch_is_idempotent_across_retry_reorder_and_reopen(tmp_path):
    log = make_log(tmp_path / "log.csv")
    assert record(log, order_ids=["001", "2"])
    assert not record(log, order_ids=["2", "001", "2"])
    restored = make_log(log.path)
    assert not record(restored, order_ids=["001", "2"])
    assert len(read(restored)) == 2
    for changed in ({"order_ids": ["001"]}, {"order_ids": ["001", "3"]},
                    {"order_ids": ["001", "2"], "text": "Другая фраза."}):
        with pytest.raises(RecordedShiftError, match="другой реплики"):
            record(restored, **changed)
    assert len(read(restored)) == 2


def test_concurrent_batch_retries_commit_one_complete_utterance(tmp_path):
    log = make_log(tmp_path / "log.csv")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda index: record(log, order_ids=["001", "2"] if index % 2 else ["2", "001"]), range(20)))
    assert results.count(True) == 1 and results.count(False) == 19
    assert {row["order_id"] for row in read(log)} == {"001", "2"}
    assert len(log._journal.read_text(encoding="utf-8").splitlines()) == 1


def test_legacy_single_row_journal_recovers_and_accepts_new_batch(tmp_path):
    log = make_log(tmp_path / "log.csv")
    record(log, order_id="001")
    original = read(log)[0]
    log._journal.write_text(json.dumps({"utterance_id": "phrase-1", "row": original}, ensure_ascii=False)+"\n", encoding="utf-8")
    log.path.write_text(",".join(log.COLUMNS)+"\n", encoding="utf-8")
    restored = make_log(log.path)
    assert read(restored) == [original]
    assert not record(restored, order_id="001")
    assert record(restored, order_ids=["002", "3"], utterance_id="phrase-2")
    assert [row["order_id"] for row in read(make_log(log.path))] == ["001", "002", "3"]


def test_multi_order_csv_published_atomically(tmp_path, monkeypatch):
    log = make_log(tmp_path / "log.csv")
    record(log, order_id="old", utterance_id="old")
    old = log.path.read_bytes()
    original_replace = recorded_shift.os.replace
    observations = []

    def replace(source, target):
        observations.append(log.path.read_bytes())
        with source.open(encoding="utf-8", newline="") as stream:
            assert [row["order_id"] for row in csv.DictReader(stream)] == ["old", "001", "2"]
        original_replace(source, target)

    monkeypatch.setattr(recorded_shift.os, "replace", replace)
    assert record(log, order_ids=["001", "2"])
    assert observations == [old]
    assert [row["order_id"] for row in read(log)] == ["old", "001", "2"]


@pytest.mark.parametrize("reopen", [False, True])
def test_committed_batch_recovers_after_csv_publish_failure(tmp_path, monkeypatch, reopen):
    log = make_log(tmp_path / "log.csv")
    original_replace = recorded_shift.os.replace

    def fail(source, target):
        raise OSError("simulated interrupted publication")

    monkeypatch.setattr(recorded_shift.os, "replace", fail)
    with pytest.raises(OSError):
        record(log, order_ids=["001", "2"])
    assert read(log) == []
    committed = json.loads(log._journal.read_text(encoding="utf-8"))
    assert len(committed["rows"]) == 2
    monkeypatch.setattr(recorded_shift.os, "replace", original_replace)
    if reopen:
        log = make_log(log.path)
    assert not record(log, order_ids=["001", "2"])
    assert [row["order_id"] for row in read(log)] == ["001", "2"]
    assert len(log._journal.read_text(encoding="utf-8").splitlines()) == 1


def test_empty_references_create_one_non_order_row_and_single_id_compatible(tmp_path):
    log = make_log(tmp_path / "log.csv")
    assert record(log, order_ids=[])
    assert not record(log)
    assert record(log, order_id="0001", utterance_id="next")
    assert [row["order_id"] for row in read(log)] == ["", "0001"]


@pytest.mark.parametrize("speaker,action", [
    ("assistant", "announce"), ("assistant", "recommend"), ("assistant", "info"), ("driver", "command"),
])
def test_role_actions_from_contract_are_allowed(tmp_path, speaker, action):
    log = make_log(tmp_path / "log.csv")
    assert record(log, speaker=speaker, action=action)


@pytest.mark.parametrize("changes", [
    {"speaker": "driver", "action": "recommend"}, {"speaker": "assistant", "action": "command"},
    {"action": "offer"}, {"action": "internal"}, {"action": "predict"},
    {"order_ids": "001"}, {"order_ids": {"001": True}}, {"order_ids": 42},
    {"order_ids": ["001", 2]}, {"order_ids": [""]}, {"order_ids": ["001"], "order_id": "002"},
])
def test_invalid_action_or_reference_batch_never_commits_partial_rows(tmp_path, changes):
    log = make_log(tmp_path / "log.csv")
    with pytest.raises(RecordedShiftError):
        record(log, **changes)
    assert read(log) == []
    assert not log._journal.exists()
