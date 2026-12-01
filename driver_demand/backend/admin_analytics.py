"""Read-only operator views of one frozen replay instant.

No customer identities, GPS positions or missing driver ratings are invented.
Archive shifts and recorded trip events are the evidence for waiting drivers.
"""

from __future__ import annotations

from datetime import timedelta
import math

from ..data import DataError, timestamp


# A reservation does not start a trip. Only its actual queue start enters this
# event stream. NPC events suppressed by an intervention never enter it.
EVENTS = """
WITH events AS (
 SELECT a.accept_ts at,'started' kind,a.driver_id,'archive' source,0 revenue
 FROM demo_replay_accepts a
 WHERE a.accept_ts>=:start AND a.accept_ts<=:at
 AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run
   AND c.order_id=a.order_id AND c.claimed_ts<=a.accept_ts)
 UNION ALL
 SELECT a.done_ts,'completed',a.driver_id,'archive',COALESCE(o.final_price,a.bid_price)
 FROM demo_replay_accepts a JOIN archive.orders o ON o.order_id=a.order_id
 WHERE a.done_ts>=:start AND a.done_ts<=:at
 AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run
   AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
 UNION ALL
 SELECT COALESCE(q.started_ts,c.claimed_ts),'started',c.driver_id,'app',0
 FROM demo_replay_claims c LEFT JOIN demo_replay_queue q
 ON q.run_id=c.run_id AND q.order_id=c.order_id
 JOIN archive.orders o ON o.order_id=c.order_id AND o.status<>'cancelled'
 WHERE c.run_id=:run AND (q.order_id IS NULL OR q.started_ts IS NOT NULL)
 AND COALESCE(q.started_ts,c.claimed_ts)>=:start AND COALESCE(q.started_ts,c.claimed_ts)<=:at
 UNION ALL
 SELECT c.done_ts,'completed',c.driver_id,'app',c.price
 FROM demo_replay_claims c JOIN archive.orders o ON o.order_id=c.order_id AND o.status<>'cancelled'
 WHERE c.run_id=:run AND c.done_ts>=:start AND c.done_ts<=:at
)
"""


def replay_period(db, run_id, at):
    row = db.execute(
        "SELECT * FROM demo_replay_run_periods WHERE run_id=?", (run_id,)
    ).fetchone()
    return {
        "run": run_id,
        "start": row["start_at"],
        "at": str(at),
        "start_known": bool(row["start_known"]),
    }


def completed_totals(db, period):
    return {
        (r["source"], r["driver_id"]): {
            "completed_in_run": r["rides"],
            "revenue_in_run": round(r["revenue"] or 0, 2),
        }
        for r in db.execute(
            EVENTS
            + "SELECT source,driver_id,COUNT(*) rides,SUM(revenue) revenue FROM events WHERE kind='completed' GROUP BY source,driver_id",
            period,
        )
    }


def archive_throughput(db, start, end):
    """Count recorded city events over the full half-open archive interval.

    The deduplicated acceptance index is immutable with respect to replay
    claims and queue reservations. A completion needs both a recorded done_ts
    and a successful archive status. Neither the replay clock nor interventions
    contribute events or truncate the selected interval.
    """
    start, end = timestamp(start), timestamp(end)
    if end <= start:
        raise DataError("Конец периода графика должен быть позже начала")
    period = {"start": str(start), "end": str(end)}
    duration_ns = end.value - start.value
    seconds = duration_ns / 1_000_000_000
    target = max(1.0, seconds / 120)
    intervals = (
        1,
        5,
        10,
        30,
        60,
        120,
        300,
        600,
        900,
        1800,
        3600,
        7200,
        21600,
        43200,
        86400,
    )
    interval = next(
        (v for v in intervals if v >= target), math.ceil(target / 86400) * 86400
    )
    width_ns = interval * 1_000_000_000
    count = max(1, (duration_ns + width_ns - 1) // width_ns)

    # Replay timestamps can contain nanoseconds. Integer arithmetic avoids
    # both Python 3.10 ISO-parser limits and SQLite julianday boundary rounding.
    def bucket(value):
        offset_ns = timestamp(value).value - start.value
        return min(count - 1, max(0, offset_ns // width_ns))

    db.create_function("archive_bucket", 1, bucket)
    grouped = {
        (r["bucket"], r["kind"]): r["n"]
        for r in db.execute(
            """WITH events AS (
              SELECT a.accept_ts at,'started' kind
              FROM demo_replay_accepts a JOIN archive.orders o ON o.order_id=a.order_id
              WHERE a.accept_ts>=:start AND a.accept_ts<:end AND o.status<>'cancelled'
              UNION ALL
              SELECT a.done_ts,'completed'
              FROM demo_replay_accepts a JOIN archive.orders o ON o.order_id=a.order_id
              WHERE a.done_ts>=:start AND a.done_ts<:end AND o.status='completed'
            )
            SELECT archive_bucket(at) bucket,kind,COUNT(*) n
            FROM events GROUP BY bucket,kind""",
            period,
        )
    }
    cumulative = {"started": 0, "completed": 0}
    buckets = []
    for index in range(count):
        item = {
            "start_at": str(start + timedelta(seconds=index * interval)),
            "end_at": str(min(end, start + timedelta(seconds=(index + 1) * interval))),
        }
        for kind in cumulative:
            item[kind] = grouped.get((index, kind), 0)
            cumulative[kind] += item[kind]
            item["cumulative_" + kind] = cumulative[kind]
        buckets.append(item)
    carried = db.execute(
        """SELECT COUNT(*) FROM demo_replay_accepts a
        JOIN archive.orders o ON o.order_id=a.order_id
        WHERE a.accept_ts<:start AND o.status<>'cancelled'
          AND (o.status<>'completed' OR a.done_ts IS NULL OR a.done_ts>=:start)""",
        period,
    ).fetchone()[0]
    return {
        "start_at": period["start"],
        "end_at": period["end"],
        "start_known": True,
        "source": "csv_archive",
        "bounds": "[start,end)",
        "interval_seconds": interval,
        "mode": "histogram",
        "totals": cumulative,
        "carried_in": int(carried or 0),
        "buckets": buckets,
        "warnings": [],
    }


def open_orders(db, period):
    rows = db.execute(
        """SELECT o.*,a.driver_id archive_driver_id,a.accept_ts archive_accept_ts,
        a.done_ts archive_done_ts,a.bid_price archive_bid_price,a.pickup_m archive_pickup_m,
        a.pickup_s archive_pickup_s,l.close_ts,l.close_status
        FROM demo_replay_lifecycles l JOIN archive.orders o ON o.order_id=l.order_id
        LEFT JOIN demo_replay_accepts a ON a.order_id=l.order_id
        WHERE l.created_ts<=:at AND l.close_ts>:at AND (l.accept_ts IS NULL OR l.accept_ts>:at)
        AND o.status<>'cancelled'
        AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run
          AND c.order_id=l.order_id AND c.claimed_ts<=:at)
        ORDER BY l.created_ts DESC,l.order_id""",
        period,
    ).fetchall()
    now = timestamp(period["at"])
    result = []
    for found in rows:
        row = dict(found)
        row.update(
            archive_status=row["status"],
            archive_final_price=row["final_price"],
            status="open",
            final_price=None,
            offered_price=row["passenger_price"],
            source_kind="csv_timeline",
            source_order_id=row["order_id"],
            source_created_ts=row["created_ts"],
            historical=0,
            assigned_driver_id=None,
            lifecycle_complete=True,
            excluded_from_replay=False,
            cancel_ts=None,
            expires_ts=min(v for v in (row["close_ts"], row["archive_accept_ts"]) if v),
            waiting_seconds=max(
                0.0, (now.value - timestamp(row["created_ts"]).value) / 1_000_000_000
            ),
        )
        result.append(row)
    return result


def app_driver_record(client, runtime, period, totals):
    state = runtime._state(client["driver_id"])
    since = state["at"] if state and state["status"] == "available" else None
    return {
        **client,
        "source": "app",
        "zone_is_last_observation": False,
        "evidence_at": state["at"] if state else None,
        "waiting_since": since,
        "waiting_seconds": (
            max(
                0.0,
                (timestamp(period["at"]).value - timestamp(since).value)
                / 1_000_000_000,
            )
            if since
            else None
        ),
        "shift_start": None,
        "shift_end": None,
        "next_archive_event_at": None,
        "next_archive_event_kind": None,
        **totals.get(
            ("app", client["driver_id"]), {"completed_in_run": 0, "revenue_in_run": 0.0}
        ),
    }


def waiting_drivers(db, runtime, period, clients, totals):
    app_ids = {c["driver_id"] for c in clients}
    result = [
        app_driver_record(c, runtime, period, totals)
        for c in clients
        if c["status"] == "available" and not c["active_order_id"]
    ]
    rows = db.execute(
        """WITH shifts AS (
          SELECT s.*,ROW_NUMBER() OVER(PARTITION BY driver_id ORDER BY shift_start DESC,shift_id) rn
          FROM archive.shifts s WHERE shift_start<=:at AND shift_end>:at
        ), last_done AS (
          SELECT a.driver_id,a.done_ts,o.to_zone,a.order_id,
            ROW_NUMBER() OVER(PARTITION BY a.driver_id ORDER BY a.done_ts DESC,a.order_id) rn
          FROM demo_replay_accepts a JOIN archive.orders o ON o.order_id=a.order_id
          WHERE a.done_ts<=:at AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c
            WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
        ), stolen AS (
          SELECT a.driver_id,c.order_id,c.claimed_ts,
            ROW_NUMBER() OVER(PARTITION BY a.driver_id ORDER BY c.claimed_ts DESC,c.order_id) rn
          FROM demo_replay_accepts a JOIN demo_replay_claims c ON c.order_id=a.order_id
          WHERE c.run_id=:run AND c.claimed_ts<=:at AND c.driver_id<>a.driver_id
        )
        SELECT s.*,d.done_ts,d.to_zone,d.order_id last_completed_order_id,
          t.order_id suppressed_order_id,t.claimed_ts suppressed_at,
          (SELECT MIN(b.bid_ts) FROM demo_replay_bid_events b WHERE b.driver_id=s.driver_id AND b.bid_ts>:at
            AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=b.order_id AND c.claimed_ts<=b.bid_ts)) next_bid,
          (SELECT MIN(a.accept_ts) FROM demo_replay_accepts a WHERE a.driver_id=s.driver_id AND a.accept_ts>:at
            AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=a.accept_ts)) next_accept,
          (SELECT MIN(b.bid_ts) FROM demo_replay_bid_events b WHERE b.driver_id=s.driver_id AND b.bid_ts>t.claimed_ts
            AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=b.order_id AND c.claimed_ts<=b.bid_ts)) resume_at
        FROM shifts s LEFT JOIN last_done d ON d.driver_id=s.driver_id AND d.rn=1
        LEFT JOIN stolen t ON t.driver_id=s.driver_id AND t.rn=1
        WHERE s.rn=1 AND NOT EXISTS(
          SELECT 1 FROM demo_replay_accepts a LEFT JOIN demo_replay_lifecycles l ON l.order_id=a.order_id
          WHERE a.driver_id=s.driver_id AND a.accept_ts<=:at AND (l.close_ts IS NULL OR l.close_ts>:at)
          AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=:at)
        ) AND NOT EXISTS(
          SELECT 1 FROM demo_replay_claims c LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
          JOIN archive.orders o ON o.order_id=c.order_id AND o.status<>'cancelled'
          WHERE c.run_id=:run AND c.driver_id=s.driver_id AND c.claimed_ts<=:at AND (c.done_ts IS NULL OR c.done_ts>:at)
            AND (q.order_id IS NULL OR q.started_ts<=:at)
        ) ORDER BY s.driver_id""",
        period,
    ).fetchall()
    now = timestamp(period["at"])
    for row in rows:
        driver = row["driver_id"]
        if driver in app_ids:
            continue
        idle = bool(
            row["suppressed_order_id"]
            and (not row["resume_at"] or row["resume_at"] > period["at"])
        )
        since = max(v for v in (row["shift_start"], row["done_ts"]) if v)
        upcoming = [(row["shift_end"], "shift_end")]
        if row["next_bid"]:
            upcoming.append((row["next_bid"], "bid_submitted"))
        if row["next_accept"]:
            upcoming.append((row["next_accept"], "order_accepted"))
        next_at, next_kind = min(upcoming)
        result.append(
            {
                "driver_id": driver,
                "display_name": "Водитель " + driver,
                "source": "archive",
                "status": "idle" if idle else "available",
                "zone": row["to_zone"],
                "zone_is_last_observation": True,
                "evidence_at": row["done_ts"],
                "last_completed_at": row["done_ts"],
                "last_completed_order_id": row["last_completed_order_id"],
                "shift_start": row["shift_start"],
                "shift_end": row["shift_end"],
                "waiting_since": since,
                "waiting_seconds": max(
                    0.0, (now.value - timestamp(since).value) / 1_000_000_000
                ),
                "waiting_basis": "Архивная смена и последнее завершение поездки; точного GPS нет",
                "next_archive_event_at": next_at,
                "next_archive_event_kind": next_kind,
                "suppressed_order_id": row["suppressed_order_id"] if idle else None,
                "profile": None,
                **totals.get(
                    ("archive", driver), {"completed_in_run": 0, "revenue_in_run": 0.0}
                ),
            }
        )
    return sorted(result, key=lambda r: (r["source"] != "app", r["driver_id"]))


def archive_driver_detail(db, runtime, driver, period, waiting):
    """Bounded, explicitly marked event history; waiting list itself is complete."""
    limit = 100
    shifts = [
        dict(r)
        for r in db.execute(
            "SELECT shift_id,driver_id,shift_start,shift_end FROM archive.shifts WHERE driver_id=? AND shift_start<=? ORDER BY shift_start DESC LIMIT ?",
            (driver, period["at"], limit + 1),
        )
    ]
    bids = [
        dict(r)
        for r in db.execute(
            """SELECT b.*,o.from_zone,o.to_zone FROM demo_replay_bid_events b JOIN archive.orders o ON o.order_id=b.order_id
        WHERE b.driver_id=? AND b.bid_ts<=? AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c
          WHERE c.run_id=? AND c.order_id=b.order_id AND c.claimed_ts<=b.bid_ts)
        ORDER BY b.bid_ts DESC LIMIT ?""",
            (driver, period["at"], period["run"], limit + 1),
        )
    ]
    trips = [
        dict(r)
        for r in db.execute(
            """SELECT a.order_id,a.accept_ts,a.done_ts,COALESCE(o.final_price,a.bid_price) fare,o.from_zone,o.to_zone,
          o.trip_distance_m,o.trip_duration_s FROM demo_replay_accepts a JOIN archive.orders o ON o.order_id=a.order_id
        WHERE a.driver_id=? AND a.done_ts<=? AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c
          WHERE c.run_id=? AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
        ORDER BY a.done_ts DESC LIMIT ?""",
            (driver, period["at"], period["run"], limit + 1),
        )
    ]
    if not shifts and not bids and not trips:
        return None
    return {
        "driver": waiting
        or {"source": "archive", **runtime.engine.driver_state(driver)},
        "shifts": shifts[:limit],
        "bids": bids[:limit],
        "trips": trips[:limit],
        "history_limit": limit,
        "history_truncated": {
            "shifts": len(shifts) > limit,
            "bids": len(bids) > limit,
            "trips": len(trips) > limit,
        },
    }
