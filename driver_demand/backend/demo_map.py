"""Small driver-facing map payload from the same immutable archive as replay."""

from __future__ import annotations

from copy import deepcopy
import sqlite3
from threading import Lock

from fastapi import HTTPException

from ..city_map import archive_for_demo, load_layout


class DriverMap:
    """Keep geometry per application; driver state is read fresh on every call."""

    def __init__(self, runtime):
        self.runtime = runtime
        self._layout = None
        self._lock = Lock()

    def geometry(self):
        with self._lock:
            if self._layout is None:
                try:
                    engine = getattr(self.runtime, "engine", None)
                    source = (
                        engine.source_path
                        if engine is not None
                        else archive_for_demo(self.runtime.store.path)
                    )
                    layout = load_layout(source)
                except (OSError, sqlite3.Error, ValueError) as exc:
                    # Paths and SQLite details are private to the server.
                    raise HTTPException(
                        503,
                        "Карта районов недоступна: проверьте таблицу расстояний архива.",
                    ) from exc
                self._layout = {
                    key: layout[key]
                    for key in (
                        "version",
                        "method",
                        "coordinate_system",
                        "georeferenced",
                        "north_known",
                        "distance_sha256",
                        "zones",
                        "quality",
                    )
                }
            # Never expose a mutable cache to callers. The distance matrix and
            # source_database are intentionally absent from this allowlist.
            return deepcopy(self._layout)

    def snapshot(self, driver):
        geometry = self.geometry()
        session = self.runtime.session(driver)
        return {
            **geometry,
            "driver_zone": session["zone"],
            "simulated_at": session["simulated_at"],
            "run_id": session.get("run_id"),
        }
