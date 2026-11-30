"""Second development phrase set; initial held-out results are preserved separately."""

import hashlib
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from driver_demand.backend.intent_router import INTENTS, UNSUPPORTED, SemanticRouter


def main():
    directory = Path(__file__).resolve().parents[1] / "runs" / "voice_demo"
    rows = json.loads(
        (directory / "semantic_holdout_input.json").read_text(encoding="utf-8")
    )
    router = SemanticRouter()
    start = time.perf_counter()
    for row in rows:
        begun = time.perf_counter()
        row.update(router.route(row["text"]))
        row["correct"] = row["expected_action"] == row["action"]
        row["duration_ms"] = round((time.perf_counter() - begun) * 1000, 2)
    supported = [row for row in rows if row["expected_action"] is not None]
    unsupported = [row for row in rows if row["expected_action"] is None]
    report = {
        "description": "Repeated development check after manual catalogue revisions; initial held-out report preserved separately",
        "model": router.encoder.model_id,
        "revision": router.encoder.revision,
        "catalogue_sha256": hashlib.sha256(
            json.dumps(
                [INTENTS, UNSUPPORTED], ensure_ascii=False, sort_keys=True
            ).encode()
        ).hexdigest(),
        "router_source_sha256": hashlib.sha256(
            (
                Path(__file__).resolve().parents[1]
                / "driver_demand"
                / "backend"
                / "intent_router.py"
            ).read_bytes()
        ).hexdigest(),
        "training_performed": False,
        "elapsed_seconds": round(time.perf_counter() - start, 2),
        "supported_correct": sum(row["correct"] for row in supported),
        "supported_total": len(supported),
        "supported_clarified": sum(row["action"] is None for row in supported),
        "supported_wrong_action": sum(
            row["action"] is not None and not row["correct"] for row in supported
        ),
        "unsupported_rejected": sum(row["correct"] for row in unsupported),
        "unsupported_total": len(unsupported),
        "examples": rows,
    }
    destination = directory / "semantic_holdout.json"
    destination.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "examples"},
            ensure_ascii=False,
            indent=2,
        )
    )
    for row in rows:
        if not row["correct"]:
            print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
