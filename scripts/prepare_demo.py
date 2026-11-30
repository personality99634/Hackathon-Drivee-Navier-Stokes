"""Restore the checked city archive and prepare a fresh demonstration database."""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.data_bundle import unpack_bundle, verify_bundle


def prepare(bundle: Path, data: Path, database: Path, *, verify_only=False):
    if verify_only:
        verify_bundle(bundle)
        print("Archive checksums verified.", flush=True)
        return
    unpack_bundle(bundle, data)
    if database.exists():
        with sqlite3.connect(
            f"{database.resolve().as_uri()}?mode=ro", uri=True
        ) as connection:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key='import_status'"
            ).fetchone()
        import json

        if not row or json.loads(row[0]) != "complete":
            raise RuntimeError(
                "The database is incomplete. Inspect it and use --db with a new path."
            )
        # All bundled CSV have just been verified. Only refresh the archive path
        # when the project folder was moved; keep orders and driver state intact.
        from driver_demand.backend.storage import Store

        store = Store(database)
        if store.metadata("source") != str(data.resolve()):
            store.set_metadata("source", str(data.resolve()))
        print(f"Existing city database is ready: {database}", flush=True)
    else:
        from driver_demand.backend.importer import import_city

        database.parent.mkdir(parents=True, exist_ok=True)
        import_city(data, database)
        print(f"City database prepared: {database}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=ROOT / "datasets/city-archive")
    parser.add_argument(
        "--data", type=Path, default=ROOT / "data/raw/drivee_case_data/data"
    )
    parser.add_argument("--db", type=Path, default=ROOT / "data/server/city-v1.sqlite3")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    try:
        prepare(args.bundle, args.data, args.db, verify_only=args.verify_only)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"Preparation failed: {error}\n")


if __name__ == "__main__":
    main()
