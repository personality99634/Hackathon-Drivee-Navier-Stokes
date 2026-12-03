"""Train the order-quality classifier from a chronological, causal CSV archive.

The label is an explicitly documented proxy, not an official competition label.
Raw CSVs are read only. Large feed files are processed in bounded chunks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import time

import numpy as np
import pandas as pd
import torch
from torch import nn

from .backend.profitability import FEATURE_NAMES, ProfitabilityNetwork, feature_frame, encode_zones
from .data import DataError


CSV_TIMES = {
    "orders.csv": "created_ts", "bids.csv": "bid_ts", "shifts.csv": "shift_start",
    "feed_snapshots.csv": "ts", "smart_notifications.csv": "sent_ts",
    "zone_demand.csv": "slot_start", "zone_distances.csv": None,
}


def validate_training_source(root):
    root = Path(root).resolve()
    if any(part.lower() in {"final_shift", "final-shift"} for part in root.parts):
        raise DataError("final_shift предназначена только для проверки и не может участвовать в обучении")
    missing = [name for name in CSV_TIMES if not (root / name).is_file()]
    if missing:
        raise DataError("Для обучения нужен полный исторический архив: отсутствуют " + ", ".join(missing))
    return root


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def audit_archive(root, output):
    root, output = validate_training_source(root), Path(output)
    output.mkdir(parents=True, exist_ok=True)
    report = {"delimiter": ",", "encoding": "utf-8-sig", "files": {}}
    for name, time_column in CSV_TIMES.items():
        path = root / name
        started = time.perf_counter()
        header = pd.read_csv(path, nrows=0).columns.tolist()
        counts = {}
        rows = 0
        lower = upper = None
        nulls = {key: 0 for key in header}
        examples = None
        for frame in pd.read_csv(path, dtype=str, keep_default_na=False, chunksize=100_000):
            rows += len(frame)
            for key in header:
                nulls[key] += int((frame[key] == "").sum())
            if time_column:
                lo, hi = frame[time_column].min(), frame[time_column].max()
                lower = min(lower, lo) if lower is not None else lo
                upper = max(upper, hi) if upper is not None else hi
            if "status" in frame or "outcome" in frame:
                key = "status" if "status" in frame else "outcome"
                for value, count in frame[key].value_counts().items():
                    counts[value] = counts.get(value, 0) + int(count)
            if name == "feed_snapshots.csv" and examples is None:
                candidates = frame.loc[frame.order_ids.str.contains(r"[;|]", regex=True)]
                if not candidates.empty:
                    examples = candidates.iloc[0][["order_ids", "pickup_m"]].to_dict()
        item = {"rows": rows, "bytes": path.stat().st_size, "sha256": sha256(path),
                "columns": header, "first_ts": lower, "last_ts": upper,
                "empty_fields": nulls, "outcomes": counts,
                "scan_seconds": round(time.perf_counter() - started, 3)}
        if examples is not None:
            item["list_format_example"] = examples
        report["files"][name] = item
        (output / "audit.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Audited {name}: {rows:,} rows, {item['scan_seconds']}s", flush=True)
    return report


def _seconds(values):
    return pd.to_datetime(values).to_numpy(dtype="datetime64[s]").astype(np.int64)


def _window(events_driver, events_time, query_driver, query_time, values=None, seconds=30):
    """Strictly earlier events in [query-30 seconds, query); never same/future."""
    lo = int(min(events_time.min(), query_time.min())) - seconds - 1
    stride = int(max(events_time.max(), query_time.max()) - lo + seconds + 2)
    keys = events_driver.astype(np.int64) * stride + events_time - lo
    q = query_driver.astype(np.int64) * stride + query_time - lo
    sort = np.argsort(keys, kind="stable")
    keys = keys[sort]
    left = np.searchsorted(keys, q - seconds, side="left")
    right = np.searchsorted(keys, q, side="left")
    count = right - left
    if values is None:
        return count
    cumulative = np.concatenate(([0.0], np.cumsum(np.asarray(values)[sort], dtype=np.float64)))
    return count, cumulative[right] - cumulative[left], sort, right


def feed_context(root, observations, work):
    """Read all 15M+ rows, retaining compact typed columns rather than CSV strings."""
    cache = Path(work) / "feed-arrays.npz"
    source = Path(root) / "feed_snapshots.csv"
    signature = {"size": source.stat().st_size, "mtime_ns": source.stat().st_mtime_ns}
    meta = cache.with_suffix(".json")
    if cache.exists() and meta.exists() and json.loads(meta.read_text()) == signature:
        arrays = dict(np.load(cache))
    else:
        parts = {key: [] for key in ("driver", "time", "count", "zone")}
        for frame in pd.read_csv(source, usecols=["driver_id", "ts", "order_ids", "driver_zone"],
                                 dtype={"driver_id": np.int32, "order_ids": str, "driver_zone": str},
                                 keep_default_na=False, chunksize=200_000):
            parts["driver"].append(frame.driver_id.to_numpy(dtype=np.int32))
            parts["time"].append(_seconds(frame.ts))
            parts["count"].append(np.where(frame.order_ids == "", 0, frame.order_ids.str.count(";") + 1).astype(np.int16))
            parts["zone"].append(pd.to_numeric(frame.driver_zone, errors="coerce").fillna(0).to_numpy(dtype=np.int16))
        arrays = {key: np.concatenate(value) for key, value in parts.items()}
        np.savez(cache, **arrays)
        meta.write_text(json.dumps(signature), encoding="utf-8")
    query_driver = observations.driver_id.to_numpy(dtype=np.int64)
    query_time = _seconds(observations["at"])
    count, total, sort, right = _window(arrays["driver"], arrays["time"], query_driver,
                                      query_time, arrays["count"])
    observations["feed_count_30s"] = count
    observations["feed_orders_mean_30s"] = np.divide(total, count, out=np.zeros_like(total), where=count > 0)
    previous = sort[np.maximum(0, right - 1)]
    same_driver = ((right > 0) & (arrays["driver"][previous] == query_driver)
                   & (arrays["time"][previous] < query_time))
    previous_zone = np.where(same_driver, arrays["zone"][previous], 0).astype(str)
    missing = observations.driver_zone.isna() | (observations.driver_zone == "")
    observations.loc[missing, "driver_zone"] = previous_zone[missing]
    return observations


def prepare_observations(root, work):
    root, work = validate_training_source(root), Path(work)
    path = work / "observations.pkl"
    signatures = {name: {"bytes": (root / name).stat().st_size, "mtime_ns": (root / name).stat().st_mtime_ns}
                  for name in CSV_TIMES}
    previous = json.loads((work / "preparation.json").read_text(encoding="utf-8")) if (work / "preparation.json").exists() else {}
    if path.exists() and previous.get("schema_version") == 3 and previous.get("source_signatures") == signatures:
        return pd.read_pickle(path), previous
    orders = pd.read_csv(root / "orders.csv", dtype={"order_id": np.int64, "from_zone": str, "to_zone": str})
    bids = pd.read_csv(root / "bids.csv", dtype={"order_id": np.int64, "driver_id": np.int32, "shift_id": np.int32})
    notifications = pd.read_csv(root / "smart_notifications.csv", usecols=[
        "driver_id", "shift_id", "order_id", "sent_ts", "driver_zone", "pickup_m"],
        dtype={"order_id": np.int64, "driver_id": np.int32, "shift_id": np.int32, "driver_zone": str})
    # Completion/cancellation time is used only to decide when the target is knowable.
    completed = bids.loc[(bids.outcome == "done") & bids.done_ts.notna()].groupby("order_id").done_ts.min()
    orders["target_available_at"] = orders.order_id.map(completed)
    cancelled = orders.status == "cancel"
    orders.loc[cancelled, "target_available_at"] = orders.loc[cancelled, "cancel_ts"]
    labelled_orders = orders.target_available_at.notna()
    report = {"schema_version": 3, "source_signatures": signatures,
              "all_orders": len(orders), "orders_with_timestamped_target": int(labelled_orders.sum()),
              "completed_with_done_ts": int(((orders.status == "done") & labelled_orders).sum()),
              "excluded_unknown_target_time": int((~labelled_orders).sum()),
              "all_notification_rows": len(notifications), "all_bid_rows": len(bids)}
    observations = notifications.rename(columns={"sent_ts": "at"}).copy()
    observations["source"] = "notification"
    observations["pickup_s"] = np.nan
    bid_observations = bids[["driver_id", "shift_id", "order_id", "bid_ts", "pickup_m", "pickup_s"]].rename(columns={"bid_ts": "at"})
    bid_observations["source"] = "bid"
    bid_observations["driver_zone"] = None
    observations = pd.concat([observations, bid_observations], ignore_index=True)
    # Earliest genuine observation per driver/order; repeated bids do not overweight a target.
    observations = observations.sort_values(["at", "source"]).drop_duplicates(["driver_id", "order_id"])
    observations = observations.merge(orders, on="order_id", how="inner", validate="many_to_one")
    observations = observations.loc[observations.target_available_at.notna()
                                    & (observations["at"] >= observations.created_ts)
                                    & (observations["at"] < observations.target_available_at)].copy()
    bad_pickup = observations.pickup_m.isna() | (observations.pickup_m < 0)
    report["excluded_unknown_pickup"] = int(bad_pickup.sum())
    observations = observations.loc[~bad_pickup].copy()
    observations = observations.reset_index(drop=True)
    # Notification outcomes and reaction_ts are never loaded into the feature table.
    observations["notification_count_30s"] = _window(
        notifications.driver_id.to_numpy(), _seconds(notifications.sent_ts),
        observations.driver_id.to_numpy(), _seconds(observations["at"]))
    shifts = pd.read_csv(root / "shifts.csv", usecols=["shift_id", "driver_id", "shift_start"],
                         dtype={"shift_id": np.int32, "driver_id": np.int32})
    observations = observations.merge(shifts, on=["shift_id", "driver_id"], how="left", validate="many_to_one")
    elapsed = ((pd.to_datetime(observations["at"])
        - pd.to_datetime(observations.shift_start)).dt.total_seconds() / 60)
    report["future_shift_start_hidden"] = int((elapsed < 0).sum())
    observations["shift_elapsed_minutes"] = elapsed.where(elapsed >= 0)
    observations = feed_context(root, observations, work)
    report.update(training_observations=len(observations), unique_orders=int(observations.order_id.nunique()),
                  observation_sources=observations.source.value_counts().to_dict(),
                  feature_history="feed and notification rows strictly before each observation; 30 second window")
    observations.to_pickle(path)
    (work / "preparation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Prepared {len(observations):,} observations, {observations.order_id.nunique():,} orders", flush=True)
    return observations, report


def pickup_estimator(root, cutoff):
    bids = pd.read_csv(Path(root) / "bids.csv", usecols=["bid_ts", "pickup_m", "pickup_s"])
    valid = bids.loc[(bids.bid_ts < cutoff) & bids.pickup_m.notna() & bids.pickup_s.notna()
                     & (bids.pickup_m >= 0) & (bids.pickup_s > 0)]
    valid = valid.loc[(valid.pickup_m <= valid.pickup_m.quantile(.99))
                      & (valid.pickup_s <= valid.pickup_s.quantile(.99))]
    x = np.stack((np.ones(len(valid)), valid.pickup_m.to_numpy()), axis=1)
    coefficients = np.linalg.lstsq(x, valid.pickup_s.to_numpy(), rcond=None)[0]
    return {"pickup_intercept_s": float(max(0, coefficients[0])),
            "pickup_seconds_per_m": float(max(0.001, coefficients[1]))}


def label_rates(frame, estimator):
    pickup_m = frame.pickup_m.fillna(0).to_numpy()
    pickup_s = frame.pickup_s.to_numpy(dtype=float)
    pickup_s = np.where(np.isfinite(pickup_s), pickup_s,
                        estimator["pickup_intercept_s"] + pickup_m * estimator["pickup_seconds_per_m"])
    duration = np.maximum(60, pickup_s + frame.trip_duration_s.to_numpy())
    return frame.final_price.fillna(0).to_numpy() * 3600 / duration


def metrics(y, p, threshold):
    predicted = p >= threshold
    tp, fp, fn = int((predicted & (y == 1)).sum()), int((predicted & (y == 0)).sum()), int((~predicted & (y == 1)).sum())
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    probability = np.clip(p, 1e-7, 1 - 1e-7)
    curve_precision, curve_recall, _, curve_fpr = _precision_recall(y, p)
    average_precision = float(np.sum(np.diff(np.r_[0, curve_recall]) * curve_precision))
    roc_x, roc_y = np.r_[0, curve_fpr], np.r_[0, curve_recall]
    roc_auc = float(np.sum(np.diff(roc_x) * (roc_y[1:] + roc_y[:-1]) / 2)) if len(np.unique(y)) == 2 else None
    return {"rows": len(y), "positive_rate": float(y.mean()), "precision": precision, "recall": recall,
            "f1": 2 * precision * recall / max(1e-15, precision + recall), "true_positive": tp,
            "false_positive": fp, "false_negative": fn,
            "average_precision": average_precision, "roc_auc": roc_auc,
            "log_loss": float(-(y * np.log(probability) + (1 - y) * np.log(1 - probability)).mean()),
            "brier": float(np.square(y - p).mean()), "mean_probability": float(p.mean())}


@torch.inference_mode()
def predict_logits(model, x, zones):
    model.eval()
    return np.concatenate([model(torch.from_numpy(x[i:i+8192]), torch.from_numpy(zones[i:i+8192])).numpy()
                           for i in range(0, len(x), 8192)])


def _precision_recall(y, p):
    """Exact threshold curve with tie groups; no optional sklearn dependency."""
    order = np.argsort(-p, kind="stable")
    sorted_p, sorted_y = p[order], y[order]
    last = np.r_[np.flatnonzero(np.diff(sorted_p)), len(p) - 1]
    tp = np.cumsum(sorted_y)[last]
    fp = last + 1 - tp
    return tp / (last + 1), tp / max(1, y.sum()), sorted_p[last], fp / max(1, len(y) - y.sum())


def select_threshold(y, p, *, minimum_precision=None):
    precision, recall, thresholds, _ = _precision_recall(y, p)
    f1 = 2 * precision * recall / np.maximum(1e-15, precision + recall)
    eligible = np.ones(len(precision), dtype=bool) if minimum_precision is None else precision >= minimum_precision
    index = int(np.argmax(np.where(eligible, f1, -1))) if eligible.any() else int(np.argmax(f1))
    curve = [{"threshold": float(thresholds[i]), "precision": float(precision[i]), "recall": float(recall[i])}
             for i in np.unique(np.linspace(0, len(thresholds)-1, 101).astype(int))]
    return float(thresholds[index]), curve, bool(eligible.any())


def train_network(x, zones, y, training, validation, *, epochs, seed):
    torch.manual_seed(seed)
    torch.set_num_threads(2)
    # 57 numbered zones + other, plus the unknown index.
    model = ProfitabilityNetwork(58)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.002, weight_decay=0.0002)
    loss_fn = nn.BCEWithLogitsLoss()
    tx, tz, ty = torch.from_numpy(x[training]), torch.from_numpy(zones[training]), torch.from_numpy(y[training])
    best_loss, best, stale, history = float("inf"), None, 0, []
    for epoch in range(epochs):
        model.train()
        total_loss = 0
        for indices in torch.randperm(len(tx)).split(4096):
            optimizer.zero_grad(set_to_none=True)
            loss = loss_fn(model(tx[indices], tz[indices]), ty[indices])
            loss.backward()
            optimizer.step()
            total_loss += float(loss.item()) * len(indices)
        logits = predict_logits(model, x[validation], zones[validation]) if validation.any() else np.empty(0)
        valid_loss = float(np.mean(np.logaddexp(0, logits) - y[validation] * logits)) if len(logits) else total_loss / len(tx)
        history.append({"epoch": epoch + 1, "train_loss": total_loss / len(tx), "validation_loss": valid_loss})
        print(f"Epoch {epoch+1}: train={total_loss/len(tx):.4f}, validation={valid_loss:.4f}", flush=True)
        if valid_loss < best_loss - 1e-5:
            best_loss, best, stale = valid_loss, {key: value.detach().clone() for key,value in model.state_dict().items()}, 0
        else:
            stale += 1
            if stale >= 4 and validation.any(): break
    model.load_state_dict(best)
    return model, history


def train_artifact(root, work, output, frame, audit, preparation, *, production=False,
                   epochs=20, seed=42, calibration=None):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    boundary = "2025-12-22 00:00:00" if production else "2025-12-17 00:00:00"
    train_mask = ((frame.created_ts < boundary) & (frame.target_available_at < boundary)).to_numpy()
    validation = ((frame.created_ts >= "2025-12-17 00:00:00") & (frame.created_ts < "2025-12-19 00:00:00")
                  & (frame.target_available_at < "2025-12-19 00:00:00")).to_numpy() if not production else np.zeros(len(frame), dtype=bool)
    test = ((frame.created_ts >= "2025-12-19 00:00:00") & (frame.target_available_at < "2025-12-22 00:00:00")).to_numpy()
    estimator = pickup_estimator(root, boundary)
    rates = label_rates(frame, estimator)
    complete = (frame.status == "done").to_numpy()
    rate_threshold = float(np.quantile(rates[train_mask & complete], .65))
    y = (complete & (rates >= rate_threshold)).astype(np.float32)
    # Train history availability matching the four-file final_shift: absent history is supported.
    raw = feature_frame(frame, **estimator)
    # Missing history is a supported inference condition, not an unseen constant.
    # Apply independent, deterministic masking only to training features. Labels,
    # validation and test are unchanged, and no data from the future is inserted.
    rng = np.random.default_rng(seed)
    masked = frame.copy()
    training_indices = np.flatnonzero(train_mask)
    for columns in [("feed_count_30s", "feed_orders_mean_30s"),
                    ("notification_count_30s",), ("shift_elapsed_minutes",)]:
        selected = training_indices[rng.random(len(training_indices)) < .25]
        masked.loc[selected, list(columns)] = np.nan
    masked_raw = feature_frame(masked, **estimator)
    raw[train_mask] = masked_raw[train_mask]
    del masked, masked_raw
    mean, std = raw[train_mask].mean(axis=0), np.maximum(raw[train_mask].std(axis=0), 0.1)
    x = (raw - mean) / std
    zone_names = [str(i) for i in range(1, 58)] + ["other"]
    mapping = {zone:i for i,zone in enumerate(zone_names)}
    z = encode_zones(frame, mapping)
    model, history = train_network(x, z, y, train_mask, validation, epochs=epochs, seed=seed)
    temperature, decision_threshold = 1.0, 0.5
    report = {"production": production, "train_rows": int(train_mask.sum()), "history": history}
    if not production:
        v_logits = predict_logits(model, x[validation], z[validation])
        log_temperature = torch.tensor(0.0, requires_grad=True)
        optimizer = torch.optim.LBFGS([log_temperature], max_iter=60)
        vl, vy = torch.from_numpy(v_logits), torch.from_numpy(y[validation])
        def closure():
            optimizer.zero_grad()
            loss = nn.functional.binary_cross_entropy_with_logits(vl / log_temperature.exp().clamp(.05, 20), vy)
            loss.backward()
            return loss
        optimizer.step(closure)
        temperature = float(log_temperature.detach().exp().clamp(.05, 20))
        vp = 1 / (1 + np.exp(-np.clip(v_logits / temperature, -60, 60)))
        decision_threshold, curve, _ = select_threshold(y[validation], vp)
        high_precision_threshold, _, precision_goal = select_threshold(y[validation], vp, minimum_precision=.8)
        report["validation"] = metrics(y[validation], vp, decision_threshold)
        report["validation_pr_curve"] = curve
        report["precision_goal_on_validation"] = precision_goal
        test_logits = predict_logits(model, x[test], z[test])
        tp = 1 / (1 + np.exp(-np.clip(test_logits / temperature, -60, 60)))
        report["test"] = metrics(y[test], tp, decision_threshold)
        report["high_precision"] = {"threshold": high_precision_threshold,
                                    "validation": metrics(y[validation], vp, high_precision_threshold),
                                    "test": metrics(y[test], tp, high_precision_threshold)}
        _, report["test_pr_curve"], _ = select_threshold(y[test], tp)
        report["baselines"] = {"constant_train_prior": metrics(y[test], np.full(int(test.sum()), y[train_mask].mean()), decision_threshold),
                               "known_price_rate_rule": metrics(y[test], (frame.passenger_price.to_numpy()[test] * 3600 /
                                   np.maximum(60, frame.trip_duration_s.to_numpy()[test] + frame.pickup_m.fillna(0).to_numpy()[test] * estimator["pickup_seconds_per_m"]
                                   + estimator["pickup_intercept_s"]) >= rate_threshold).astype(float), .5)}
    else:
        if calibration:
            temperature = calibration["temperature"]
            decision_threshold = calibration["decision_threshold"]
        report["calibration_note"] = "Temperature/threshold transferred from chronological validation; full refit has no independent held-out score."
    estimator_times = pd.read_csv(Path(root) / "bids.csv", usecols=["bid_ts"])
    estimator_max_ts = estimator_times.loc[estimator_times.bid_ts < boundary, "bid_ts"].max()
    max_train_ts = max(frame.loc[train_mask | validation, "target_available_at"].max(), estimator_max_ts)
    manifest = {"schema_version": 1, "model_id": "profitability-v1-" + ("production" if production else "historical"),
                "feature_names": FEATURE_NAMES, "zones": zone_names,
                "feature_mean": mean.tolist(), "feature_std": std.tolist(),
                "temperature": temperature, "decision_threshold": decision_threshold,
                "threshold_policy": "maximum F1 on chronological validation, no test threshold tuning",
                "operating_thresholds": ({"balanced": decision_threshold, "high_precision": high_precision_threshold}
                                         if not production else (calibration or {}).get("operating_thresholds", {"balanced": decision_threshold})),
                "pickup_estimator": estimator, "max_train_ts": str(max_train_ts),
                "pickup_estimator_max_observation_ts": str(estimator_max_ts),
                "training_observation_cutoff_exclusive": boundary,
                "calibration_cutoff_exclusive": "2025-12-19 00:00:00" if not production else None,
                "target": {"definition": "completed order AND final_price/(known pickup time + trip duration)*3600 >= training completed-observation 65th percentile",
                           "official_label": False, "revenue_basis": "gross", "expenses_used": False,
                           "rate_threshold": rate_threshold, "quantile": .65,
                           "availability": "done_ts from completed bid or cancel_ts; missing availability excluded",
                           "bias": "Only observed orders with timestamped outcomes; gross rate is a context-based proxy, not guaranteed profit for this driver."},
                "calibration_provenance": "transferred_validation_temperature" if production else "validation_only_temperature_scaling",
                "all_archive_files": {name:{"sha256":item["sha256"],"rows":item["rows"]} for name,item in audit["files"].items()},
                "preparation": preparation, "seed": seed, "trained_epochs": len(history),
                "training_history_dropout": .25,
                "training_feature_exclusions": ["status", "final_price", "cancel_ts", "outcome", "done_ts", "accept_ts", "reaction_ts", "shift_end", "earnings", "future_zone_demand"]}
    torch.save({"state_dict": model.state_dict()}, output / "model.pt")
    manifest["model_sha256"] = sha256(output / "model.pt")
    manifest["parameters"] = sum(parameter.numel() for parameter in model.parameters())
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest, report


def recalibrate_operating_point(output, frame):
    """Change only the validation decision policy; weights and temperature stay fixed."""
    from .backend.profitability import ProfitabilityModel
    output = Path(output)
    historical = output / "historical"
    loaded = ProfitabilityModel(historical)
    manifest = loaded.manifest
    report = json.loads((historical / "metrics.json").read_text(encoding="utf-8"))
    validation = ((frame.created_ts >= "2025-12-17 00:00:00") & (frame.created_ts < "2025-12-19 00:00:00")
                  & (frame.target_available_at < "2025-12-19 00:00:00")).to_numpy()
    test = ((frame.created_ts >= "2025-12-19 00:00:00") & (frame.target_available_at < "2025-12-22 00:00:00")).to_numpy()
    rates = label_rates(frame, manifest["pickup_estimator"])
    y = ((frame.status == "done").to_numpy() & (rates >= manifest["target"]["rate_threshold"])).astype(np.float32)
    raw = feature_frame(frame, **manifest["pickup_estimator"])
    x = (raw - loaded.mean) / loaded.std
    z = encode_zones(frame, loaded.mapping)
    probabilities = {}
    for key, mask in [("validation", validation), ("test", test)]:
        value = predict_logits(loaded.model, x[mask], z[mask]) / manifest["temperature"]
        probabilities[key] = 1 / (1 + np.exp(-np.clip(value, -60, 60)))
    decision, curve, _ = select_threshold(y[validation], probabilities["validation"])
    strict, _, goal = select_threshold(y[validation], probabilities["validation"], minimum_precision=.8)
    report["high_precision"] = {"threshold": strict,
        "validation": metrics(y[validation], probabilities["validation"], strict),
        "test": metrics(y[test], probabilities["test"], strict)}
    report["validation"] = metrics(y[validation], probabilities["validation"], decision)
    report["test"] = metrics(y[test], probabilities["test"], decision)
    report["validation_pr_curve"] = curve
    report["precision_goal_on_validation"] = goal
    report["operating_point_change"] = (
        "Initial high-precision operating point had low recall. Product policy was changed to maximum validation F1; "
        "no weights, labels, features or test-derived threshold were changed. Both operating points are reported.")
    for mode in ["historical", "production"]:
        path = output / mode
        current = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        current["decision_threshold"] = decision
        current["threshold_policy"] = "maximum F1 on chronological validation, no test threshold tuning"
        current["operating_thresholds"] = {"balanced": decision, "high_precision": strict}
        (path / "manifest.json").write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    (historical / "metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--work", type=Path, default=Path("runs/recorded-shift-training"))
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("artifacts/profitability-v1"))
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--skip-audit", action="store_true")
    parser.add_argument("--recalibrate-only", action="store_true")
    args = parser.parse_args(argv)
    validate_training_source(args.data)
    audit = (json.loads((args.work / "audit.json").read_text(encoding="utf-8")) if args.skip_audit
             else audit_archive(args.data, args.work))
    if args.skip_audit:
        for name in CSV_TIMES:
            path = args.data / name
            previous = audit["files"][name]
            if path.stat().st_size != previous["bytes"] or sha256(path) != previous["sha256"]:
                raise DataError("Исторический архив изменился после аудита: " + name)
    if args.audit_only:
        return
    frame, preparation = prepare_observations(args.data, args.work)
    if args.recalibrate_only:
        report = recalibrate_operating_point(args.output, frame)
        print(json.dumps({"validation": report["validation"], "test": report["test"]}, ensure_ascii=False), flush=True)
        return
    historical, report = train_artifact(args.data, args.work, args.output / "historical", frame, audit, preparation,
                                        epochs=args.epochs)
    train_artifact(args.data, args.work, args.output / "production", frame, audit, preparation,
                   production=True, epochs=historical["trained_epochs"], calibration=historical)
    print(json.dumps({"historical_test": report["test"], "output": str(args.output)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
