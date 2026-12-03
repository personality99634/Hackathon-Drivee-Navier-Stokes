"""Extract a real test fragment, without outcomes or invented events.

The default 600-second extraction window limits only this test fragment, not
the runtime. Its actual replay ends at the final feed or notification expiry.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
import uuid

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from driver_demand.backend.recorded_shift import RecordedShift
from driver_demand.backend.recorded_storage import outside_recording


FIELDS = {
    "feed_snapshots.csv": ["shift_id", "driver_id", "ts", "driver_zone", "radius_m", "order_ids", "pickup_m"],
    "smart_notifications.csv": ["shift_id", "driver_id", "order_id", "sent_ts", "driver_zone", "price", "pickup_m", "wave"],
    "orders.csv": ["order_id", "created_ts", "from_zone", "to_zone", "trip_distance_m", "trip_duration_s", "passenger_price", "recommended_price"],
    "zone_distances.csv": ["zone_a", "zone_b", "distance_km"],
}


def extraction_manifest_path(output):
    output = Path(output).resolve()
    identity = hashlib.sha256(str(output).casefold().encode('utf-8')).hexdigest()[:12]
    folder = ROOT / 'runs/recorded-extractions' / (output.name + '-' + identity)
    if (folder / 'manifest.json').exists():
        folder = folder.with_name(folder.name + '-' + uuid.uuid4().hex[:8])
    return folder / 'manifest.json'


def extract(data, output, *, shift_id=None, after="2025-12-19 00:00:00", duration=600, require_notification=False,
            manifest_path=None):
    data, output = Path(data).resolve(), Path(output).resolve()
    if data == output or data in output.parents:
        raise ValueError("Output must be outside the raw archive")
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output folder must be empty; existing recordings are never overwritten")
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration < 1:
        raise ValueError("Test-fragment duration must be at least one finite second")
    manifest_path = Path(manifest_path).resolve() if manifest_path is not None else extraction_manifest_path(output)
    outside_recording(manifest_path, data, label='Манифест извлечения')
    outside_recording(manifest_path, output, label='Манифест извлечения')
    if manifest_path.exists():
        raise ValueError('Extraction manifest already exists; choose a different manifest path')
    shifts = pd.read_csv(data / "shifts.csv", dtype=str, usecols=["shift_id", "driver_id", "shift_start", "shift_end"])
    notices_all = pd.read_csv(data / "smart_notifications.csv", usecols=FIELDS["smart_notifications.csv"],
                              dtype=str, keep_default_na=False)
    if shift_id is None:
        eligible = shifts.loc[(shifts.shift_start >= after)
            & ((pd.to_datetime(shifts.shift_end) - pd.to_datetime(shifts.shift_start)).dt.total_seconds() >= duration + 60)]
        if require_notification:
            candidates = notices_all[["shift_id", "sent_ts"]].merge(eligible[["shift_id", "shift_start"]], on="shift_id")
            lag = (pd.to_datetime(candidates.sent_ts) - pd.to_datetime(candidates.shift_start)).dt.total_seconds()
            eligible = eligible.loc[eligible.shift_id.isin(candidates.loc[(lag >= 0) & (lag < duration), "shift_id"])]
        if eligible.empty:
            raise ValueError("No recording of the requested length after cutoff")
        selected = eligible.sort_values(["shift_start", "shift_id"]).iloc[0]
    else:
        selected_rows = shifts.loc[shifts.shift_id == str(shift_id)]
        if len(selected_rows) != 1:
            raise ValueError("shift_id must select exactly one archive shift")
        selected = selected_rows.iloc[0]
        if selected.shift_start < after:
            raise ValueError("Selected shift precedes the requested cutoff")
    shift_id = selected.shift_id
    feed_parts = []
    for frame in pd.read_csv(data / "feed_snapshots.csv", usecols=FIELDS["feed_snapshots.csv"],
                             dtype=str, keep_default_na=False, chunksize=200_000):
        part = frame.loc[frame.shift_id == shift_id]
        if not part.empty:
            feed_parts.append(part)
    if not feed_parts:
        raise ValueError("No feed snapshots for selected shift")
    feed = pd.concat(feed_parts, ignore_index=True).sort_values("ts")
    notices = notices_all.loc[notices_all.shift_id == shift_id].sort_values("sent_ts")
    start = min(pd.Timestamp(feed.ts.iloc[0]), pd.Timestamp(notices.sent_ts.iloc[0]) if len(notices) else pd.Timestamp.max)
    end = start + pd.Timedelta(seconds=duration)
    feed = feed.loc[(pd.to_datetime(feed.ts) >= start) & (pd.to_datetime(feed.ts) < end)]
    notices = notices.loc[(pd.to_datetime(notices.sent_ts) >= start) & (pd.to_datetime(notices.sent_ts) < end)]
    referenced = set(notices.order_id)
    for value in feed.order_ids:
        referenced.update(key for key in value.split(";") if key)
    order_parts = []
    for frame in pd.read_csv(data / "orders.csv", usecols=FIELDS["orders.csv"], dtype=str, keep_default_na=False, chunksize=200_000):
        part = frame.loc[frame.order_id.isin(referenced)]
        if not part.empty:
            order_parts.append(part)
    orders = pd.concat(order_parts, ignore_index=True) if order_parts else pd.DataFrame(columns=FIELDS["orders.csv"])
    if set(orders.order_id) != referenced:
        raise ValueError("Referenced orders are missing from the archive")
    distances = pd.read_csv(data / "zone_distances.csv", usecols=FIELDS["zone_distances.csv"], dtype=str, keep_default_na=False)
    output.mkdir(parents=True, exist_ok=True)
    for name, frame in [("feed_snapshots.csv", feed), ("smart_notifications.csv", notices), ("orders.csv", orders), ("zone_distances.csv", distances)]:
        frame[FIELDS[name]].to_csv(output / name, index=False)
    recording = RecordedShift.from_folder(output, shift_id=shift_id)
    manifest = {"kind": "development_example_not_final_shift", "selection": "earliest eligible shift, no outcome or profitability inspection",
                "require_notification": require_notification,
                "shift_id": shift_id, "driver_id": selected.driver_id, "start_at": str(start),
                "end_exclusive": str(end), "duration_seconds": duration,
                "duration_basis": "test_fragment_extraction_window_not_runtime_limit", "notification_ttl_seconds": 30,
                "rows": {"feed_snapshots": len(feed), "smart_notifications": len(notices), "orders": len(orders), "zone_distances": len(distances)},
                "excluded_columns": ["status", "final_price", "cancel_ts", "reaction_ts", "outcome", "done_ts"],
                "files": {name:{"sha256": hashlib.sha256((output / name).read_bytes()).hexdigest()} for name in FIELDS},
                "recording_metadata": recording.metadata, "csv_folder": str(output), "manifest_path": str(manifest_path)}
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with manifest_path.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--shift-id")
    parser.add_argument("--after", default="2025-12-19 00:00:00")
    parser.add_argument("--duration", type=int, default=600,
                        help="Length of the test fragment to extract (default 600 seconds); does not limit runtime playback")
    parser.add_argument("--require-notification", action="store_true")
    parser.add_argument("--manifest", type=Path, help="Optional metadata file outside both CSV folders; defaults to runs/recorded-extractions")
    args = parser.parse_args(argv)
    print(json.dumps(extract(args.data, args.output, shift_id=args.shift_id, after=args.after, duration=args.duration,
                            require_notification=args.require_notification, manifest_path=args.manifest), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
