"""Run an isolated real 1x HTTP replay check; never fake speech ACKs.

This starts and stops only its own server on a previously free port. It does not
open the city DB, change CSV files, play audio, or claim that synthesized audio
was spoken. report.json is checkpointed throughout the real-time run.
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
import csv
from datetime import datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import socket
import statistics
import subprocess
import sys
import time
import traceback
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver_demand.backend.recorded_shift import RecordedShift, RecordedShiftRuntime, RecordedSpeechLog
from driver_demand.backend.recorded_storage import outside_recording


CSV_NAMES = ("feed_snapshots.csv", "smart_notifications.csv", "orders.csv", "zone_distances.csv")
FORBIDDEN = {"reaction_ts", "final_price", "cancel_ts", "archive_accept_ts", "archive_done_ts", "outcome"}


def sha(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(part)
    return value.hexdigest()


def hashes(paths):
    return {str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path): sha(path) for path in paths if path.is_file()}


def no_outcomes(value):
    if isinstance(value, dict):
        assert not FORBIDDEN.intersection(value), f"Outcome leaked: {FORBIDDEN.intersection(value)}"
        for item in value.values():
            no_outcomes(item)
    elif isinstance(value, list):
        for item in value:
            no_outcomes(item)


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


class SourceOracle:
    """Independent CSV projection to verify exact ordered feed / 30-second notices."""

    def __init__(self, folder, shift_id):
        feeds = [row for row in read_csv(folder / "feed_snapshots.csv") if row["shift_id"] == shift_id]
        self.feeds = sorted(feeds, key=lambda row: datetime.fromisoformat(row["ts"]))
        self.feed_times = [datetime.fromisoformat(row["ts"]) for row in self.feeds]
        self.notices = [row for row in read_csv(folder / "smart_notifications.csv") if row["shift_id"] == shift_id]
        referenced = {key for row in self.feeds for key in row["order_ids"].split(";") if key}
        referenced.update(row["order_id"] for row in self.notices)
        self.orders = {row["order_id"]: row for row in read_csv(folder / "orders.csv") if row["order_id"] in referenced}
        self.start = min(self.feed_times + [datetime.fromisoformat(row["sent_ts"]) for row in self.notices])
        self.end = max(self.feed_times + [datetime.fromisoformat(row["sent_ts"]) + timedelta(seconds=30)
                                          for row in self.notices])
        self.duration_seconds = (self.end - self.start).total_seconds()

    def feed(self, at):
        index = bisect_right(self.feed_times, at) - 1
        if index < 0:
            return []
        row = self.feeds[index]
        pairs = zip(row["order_ids"].split(";"), row["pickup_m"].split(";")) if row["order_ids"] else []
        return [(key, float(pickup)) for key, pickup in pairs if datetime.fromisoformat(self.orders[key]["created_ts"]) <= at]

    def notices_at(self, at):
        unique = {}
        for row in self.notices:
            age = (at - datetime.fromisoformat(row["sent_ts"])).total_seconds()
            if 0 <= age < 30 and datetime.fromisoformat(self.orders[row["order_id"]]["created_ts"]) <= at:
                unique[(datetime.fromisoformat(row["sent_ts"]), row["order_id"], int(row["wave"]))] = row
        return [(row["order_id"], float(row["price"]), float(row["pickup_m"]), int(row["wave"]))
                for _, row in sorted(unique.items())]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT / "runs/recorded-shift-demo")
    parser.add_argument("--output", type=Path, default=ROOT / "runs/recorded-runtime-check")
    parser.add_argument("--shift-id")
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--observe-seconds", type=float,
                        help="Optional real seconds for a smoke check; default: observe the complete recording at 1x")
    parser.add_argument("--allow-model-updates", action="store_true",
                        help="Report explicitly authorized concurrent model edits without failing the CSV/runtime checks")
    args = parser.parse_args(argv)
    assert args.port != 8000, "Never target the city port"
    if args.observe_seconds is not None and (not math.isfinite(args.observe_seconds) or args.observe_seconds <= 0):
        parser.error("--observe-seconds must be a positive finite number")
    source = args.folder.resolve()
    output = outside_recording(args.output, source, label='Отчёт проверки')
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / "report.json"
    report = {"status": "preparing", "mode": "real_1x_full_recording" if args.observe_seconds is None else "real_1x_smoke",
              "requested_observation_seconds": args.observe_seconds, "port": args.port,
              "source": str(source), "speech_playback_ack_count": 0, "speech_was_played": False,
              "poll_interval_seconds": .5, "started_at": datetime.now().isoformat(timespec="seconds")}
    def checkpoint():
        temporary = report_path.with_suffix(".json.writing")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, report_path)
    checkpoint()
    process = None
    key = secrets.token_urlsafe(36)
    pairing = "check-" + secrets.token_urlsafe(12)
    key_path = output / "server-admin.key"
    token = None
    latencies = []
    base = f"http://127.0.0.1:{args.port}"
    def request(path, body=None, admin=False, raw=False, timeout=10):
        headers = {"Content-Type": "application/json"}
        if admin:
            headers["X-Admin-Key"] = key
        elif token:
            headers["Authorization"] = "Bearer " + token
        begin = time.perf_counter()
        try:
            with urlopen(Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers=headers), timeout=timeout) as response:
                data = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            exc.msg = f"{exc.msg}: {detail}"
            raise
        latencies.append((time.perf_counter() - begin)*1000)
        return data if raw else json.loads(data)

    raw_folder = ROOT / "data/raw/drivee_case_data/data"
    checked_paths = list(dict.fromkeys([source / name for name in CSV_NAMES] + [raw_folder / name for name in CSV_NAMES]
        + list((ROOT / "artifacts/profitability-v1").glob("*/*.pt")) + list((ROOT / "artifacts/profitability-v1").glob("*/manifest.json"))))
    before = {}
    try:
        with socket.socket() as probe:
            probe.settimeout(.3)
            assert probe.connect_ex(("127.0.0.1", args.port)) != 0, "Port is occupied; no existing process changed"
        before = hashes(checked_paths)
        report["input_hashes_before"] = before
        recording = RecordedShift.from_folder(source, shift_id=args.shift_id)
        metadata = recording.metadata
        oracle = SourceOracle(source, metadata["shift_id"])
        report["source_notification_rows"] = len(oracle.notices)
        reference_time = [0.0]
        reference = RecordedShiftRuntime(recording, clock=lambda: reference_time[0])
        reference.start()
        duration = float(reference.metadata["duration_seconds"])
        assert duration == oracle.duration_seconds, "Runtime duration differs from the independent CSV end/TTL calculation"
        observation_seconds = duration if args.observe_seconds is None else min(args.observe_seconds, duration)
        report.update(recording_duration_seconds=duration, observation_limit_seconds=observation_seconds,
                      recording_end_at=oracle.end.isoformat(sep=" "))
        key_path.write_text(key, encoding="utf-8")
        command = [sys.executable, "-m", "driver_demand.recorded_server", "--folder", str(source),
            "--host", "127.0.0.1", "--port", str(args.port), "--pairing-code", pairing,
            "--admin-key-file", str(key_path), "--output", str(output / "server-output")]
        if args.shift_id:
            command += ["--shift-id", args.shift_id]
        with (output / "server.out.log").open("ab") as out, (output / "server.err.log").open("ab") as err:
            process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                env=dict(os.environ, PYTHONUTF8="1"), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        report["owned_process_pid"] = process.pid
        checkpoint()
        print("Waiting for real ASR / semantic / SAPI preparation", flush=True)
        warming = time.monotonic()
        while time.monotonic() - warming < 300:
            assert process.poll() is None, f"Owned server exited: {process.returncode}"
            try:
                health = request("/health", timeout=3)
                assert health["mode"] == "recorded_shift"
                if health.get("error"):
                    raise RuntimeError(health["error"])
                if health.get("ready"):
                    break
            except (URLError, TimeoutError):
                pass
            time.sleep(.5)
        else:
            raise RuntimeError("Real server preparation exceeded 300 seconds")
        report["warmup_seconds"] = round(time.monotonic()-warming, 3)
        connected = request("/demo/connect", {"pairing_code": pairing})
        token = connected["access_token"]
        assert connected["driver_id"] == metadata["driver_id"]
        assert connected["session"]["recorded_state"]["status"] == "idle"
        begin = time.monotonic()
        state = request("/recorded/admin/start", {}, admin=True)
        assert state["status"] == ("finished" if duration == 0 else "running") and state["elapsed_seconds"] < 1
        report.update(status="running", run_id=state["run_id"], recording=metadata, completed_polls=0,
                      source_feed_changes=0, notifications_observed=0, wav_downloads=0, max_clock_error_seconds=0)
        checkpoint()
        print(f"Started real {duration:g}-second recording {state['run_id']}; observing {observation_seconds:g} seconds", flush=True)
        samples, observed_notices, downloaded = [], set(), set()
        notice_timeline, expired_notices = {}, set()
        last_feed = None
        next_report = 60.0
        def verify_feed(feed):
            at = datetime.fromisoformat(feed["simulated_at"])
            seconds = (at-oracle.start).total_seconds()
            reference_time[0] = max(reference_time[0], seconds)
            expected = reference.asof(at)
            actual = [(row["order_id"], row["pickup_m"]) for row in feed["orders"]]
            assert actual == oracle.feed(at), "Feed differs from raw ordered CSV pairs"
            assert actual == [(row["order_id"], row["pickup_m"]) for row in expected["feed"]["orders"]]
            for row in feed["orders"]:
                assert datetime.fromisoformat(row["created_ts"]) <= at
                assert datetime.fromisoformat(row["observed_first_ts"]) <= at
                assert row["status"] == "open"
            no_outcomes(feed)
            return tuple(actual)
        while True:
            loop = time.monotonic()
            feed = request("/demo/orders")
            signature = verify_feed(feed)
            if signature != last_feed:
                report["source_feed_changes"] += 1
                last_feed = signature
            notices = request("/demo/recorded/notifications")
            at = datetime.fromisoformat(notices["simulated_at"])
            seconds = (at-oracle.start).total_seconds()
            actual = [(row["order_id"], row["price"], row["pickup_m"], row["wave"]) for row in notices["notifications"]]
            assert actual == oracle.notices_at(at), "Notification differs from causal CSV or TTL"
            no_outcomes(notices)
            observed_notices.update(row["id"] for row in notices["notifications"])
            for row in notices["notifications"]:
                assert datetime.fromisoformat(row["sent_ts"]) <= at < datetime.fromisoformat(row["expires_at"])
                item = notice_timeline.setdefault(row["id"], {"order_id": row["order_id"], "sent_ts": row["sent_ts"],
                    "expires_at": row["expires_at"], "first_observed_elapsed": seconds})
                item["last_observed_elapsed"] = seconds
            active = {row["id"] for row in notices["notifications"]}
            expired_notices.update(key for key, value in notice_timeline.items()
                                   if datetime.fromisoformat(value["expires_at"]) <= at and key not in active)
            sample_before = time.monotonic()-begin
            state = request("/demo/simulation")
            sample_after = time.monotonic()-begin
            elapsed = float(state["elapsed_seconds"])
            assert state["run_id"] == report["run_id"]
            assert 0 <= elapsed <= duration and state["speed"] == 1
            no_outcomes(state)
            state_at = datetime.fromisoformat(state["simulated_at"])
            for known in state["known_orders"]:
                assert datetime.fromisoformat(known["created_ts"]) <= state_at
                assert datetime.fromisoformat(known["observed_first_ts"]) <= state_at
            error = max(0, min(sample_before, duration)-elapsed, elapsed-min(sample_after, duration))
            assert error < .15, f"Clock diverged from real 1x time: {error}"
            report["max_clock_error_seconds"] = max(report["max_clock_error_seconds"], round(error, 4))
            samples.append({"real_seconds": round(sample_after, 3), "csv_elapsed_seconds": elapsed})
            if report["wav_downloads"] < 2 and state["status"] == "running":
                utterances = request("/demo/recorded/utterances")
                for item in utterances["utterances"]:
                    if item["audio_ready"] and item["utterance_id"] not in downloaded:
                        try:
                            audio = request("/demo/recorded/audio/"+item["utterance_id"], raw=True)
                        except HTTPError as exc:
                            if exc.code in (409, 425):
                                continue
                            raise
                        assert audio[:4] == b"RIFF" and audio[8:12] == b"WAVE" and len(audio) > 44
                        downloaded.add(item["utterance_id"])
                        report["wav_downloads"] += 1
                        break
            report["completed_polls"] += 1
            report["notifications_observed"] = len(observed_notices)
            report["elapsed_seconds"] = elapsed
            observation_done = state["status"] == "finished" or elapsed >= observation_seconds
            if elapsed >= next_report or observation_done:
                admin = request("/recorded/admin/state", admin=True)
                report["log_path"] = admin["log_path"]
                with Path(admin["log_path"]).open(encoding="utf-8", newline="") as stream:
                    assert list(csv.reader(stream)) == [list(RecordedSpeechLog.COLUMNS)], "Speech logged without actual playback"
                assert not admin["actions"], "Read-only polling changed counterfactual action ledger"
                report["log_data_rows"] = 0
                report["notification_timeline"] = notice_timeline
                report["notification_expirations_verified"] = len(expired_notices)
                checkpoint()
                print(f"Checked {elapsed:.1f}/{duration:g} s; polls={report['completed_polls']}; feed changes={report['source_feed_changes']}; notices={len(observed_notices)}; log rows=0", flush=True)
                next_report += 60
            if observation_done:
                if args.observe_seconds is None:
                    assert state["status"] == "finished" and elapsed == duration
                break
            assert time.monotonic()-begin < observation_seconds + 20, "Run did not finish in real time"
            time.sleep(max(0, .5-(time.monotonic()-loop)))
        full_recording_observed = state["status"] == "finished"
        if full_recording_observed:
            stable = request("/demo/simulation")
            time.sleep(1)
            later = request("/demo/simulation")
            for key in ("feed", "known_orders", "notifications", "simulated_at", "elapsed_seconds", "driver_zone"):
                assert stable[key] == later[key], "Finished replay still advanced"
        report.update(core_runtime_checks_passed=True, full_recording_observed=full_recording_observed,
            finished_state_frozen=True if full_recording_observed else None,
            wall_duration_seconds=round(time.monotonic()-begin, 3), clock_samples=samples[::120]+samples[-1:],
            request_count=len(latencies), http_latency_ms={"p50": round(statistics.median(latencies), 3),
                "p95": round(sorted(latencies)[int((len(latencies)-1)*.95)], 3), "max": round(max(latencies), 3)})
        checkpoint()
        after = hashes(checked_paths)
        changes = [path for path in before if before[path] != after.get(path)]
        report.update(input_hashes_after=after, inputs_unchanged=not changes,
                      source_csv_unchanged=not any(path.endswith(".csv") for path in changes),
                      changed_artifacts=changes)
        assert report["source_csv_unchanged"], "Source CSV changed"
        assert not changes or args.allow_model_updates, "Model artifact changed during check; see changed_artifacts"
        report["status"] = "passed" if not changes else "passed_with_authorized_model_updates"
    except Exception as exc:
        report.update(status="failed", error=str(exc), traceback=traceback.format_exc())
        print(report["traceback"], flush=True)
    finally:
        if process is not None and process.poll() is None:
            try:
                if request("/health", timeout=3).get("mode") == "recorded_shift":
                    request("/recorded/admin/shutdown", {}, admin=True, timeout=3)
                process.wait(timeout=20)
            except Exception:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
        report["owned_server_stopped"] = process is not None and process.poll() is not None
        if report["owned_server_stopped"]:
            key_path.unlink(missing_ok=True)
        report["finished_at"] = datetime.now().isoformat(timespec="seconds")
        checkpoint()
        print(str(report_path), flush=True)
    return 0 if report["status"].startswith("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
