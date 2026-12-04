"""Nearby offers in the feed and near dropoff; wall-clock TTL and run dedup.

The runtime lock covers all methods. Merely displaying an offer never reserves
an order: a competing driver may still take it until the recipient responds.
Accepted offers use the replay engine's atomic, persistent one-item queue.
"""

from __future__ import annotations

import math
import secrets
from datetime import timedelta
from statistics import median
import time

from fastapi import HTTPException

from ..data import DataError, timestamp
from ..nearby import nearby_zones
from .smart_speech import smart_offer_speech


OFFER_SECONDS = 30.0


class SmartOffers:
    def __init__(self, runtime):
        self.runtime = runtime
        self.pending = {}
        self.estimates = {}
        self.estimate_at = None
        with runtime.store.connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS demo_smart_offers(
                id TEXT PRIMARY KEY,run_id TEXT NOT NULL,driver_id TEXT NOT NULL,
                current_order_id TEXT NOT NULL,order_id TEXT NOT NULL,status TEXT NOT NULL,
                UNIQUE(run_id,driver_id,current_order_id,order_id))"""
            )
            # A server restart cannot renew an already shown thirty-second
            # prompt. The audit row still prevents redisplaying the same offer.
            db.execute(
                "UPDATE demo_smart_offers SET status='expired' WHERE status='shown'"
            )

    @staticmethod
    def ttl(offer):
        return max(0.0, offer["deadline"] - time.monotonic())

    def dismiss(self, driver, status="expired"):
        offer = self.pending.pop(driver, None)
        if offer:
            with self.runtime.store.connect() as db:
                db.execute(
                    "UPDATE demo_smart_offers SET status=? WHERE id=?",
                    (status, offer["id"]),
                )

    def clear(self):
        for driver in list(self.pending):
            self.dismiss(driver, "reset")
        self.estimates.clear()

    def _estimate(self, driver, zone, *, at=None):
        rt = self.runtime
        at = str(timestamp(at) if at is not None else rt._at())
        if self.estimate_at != (rt.run_id, at):
            self.estimates.clear()
            self.estimate_at = (rt.run_id, at)
        if zone not in self.estimates:
            # Only previously completed archive trips are evidence. Never use
            # this candidate's future pickup/done values, or a suppressed NPC
            # completion. CSV lacks the historical driver's exact origin, so
            # this is a district pickup estimate, not an intra-district route.
            with rt.engine.connect() as db:
                rows = db.execute(
                    """SELECT a.pickup_m,a.pickup_s FROM demo_replay_accepts a
                    JOIN archive.orders o ON o.order_id=a.order_id
                    WHERE a.done_ts<=? AND o.from_zone=? AND a.pickup_m>=0
                    AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c
                      WHERE c.run_id=? AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
                    ORDER BY a.done_ts DESC,a.order_id LIMIT 200""",
                    (at, zone, rt.run_id),
                ).fetchall()
            km = median(r["pickup_m"] for r in rows) / 1000 if rows else 0.0
            seconds = [
                r["pickup_s"]
                for r in rows
                if r["pickup_s"] is not None and r["pickup_s"] >= 0
            ]
            self.estimates[zone] = (
                km,
                median(seconds) / 60 if seconds else None,
                len(rows),
            )
        km, minutes, count = self.estimates[zone]
        if minutes is None:
            minutes = km / rt.store.profile(driver).average_speed_kmh * 60
        return {
            "km": km,
            "minutes": minutes,
            "count": count,
            "source": "bids.csv" if count else "zone_distances.csv",
            "description": (
                "Медиана завершённых подач в этот район из bids.csv; точный GPS отсутствует"
                if count
                else "Нижняя оценка: точного пути внутри района в CSV нет"
            ),
        }

    def _origin(self, driver, current):
        if current:
            return current["to_zone"]
        state = self.runtime._state(driver)
        return state["zone"] if state and state["status"] == "available" else None

    def _nearby(self, zone):
        return nearby_zones(zone, self.runtime.assistant.distances) if zone is not None else ()

    def _pickup(self, driver, row, zone, *, at=None, current=None):
        if current is not None and row["from_zone"] == zone:
            return self._estimate(driver, zone, at=at)
        km, minutes = self.runtime.assistant.distance(
            zone, row["from_zone"], self.runtime.store.profile(driver)
        )
        return {"km": km, "minutes": minutes, "count": 0, "source": "zone_distances.csv",
                "description": "Оценка подачи по расстоянию между районами; точный GPS отсутствует"}

    def _card(self, driver, row, zone, *, at=None, include_quote=True):
        current = self.runtime.active_order(driver)
        estimate = self._pickup(driver, row, zone, at=at, current=current)
        card = self.runtime._card(
            driver,
            row,
            origin=zone,
            pickup=(estimate["km"], estimate["minutes"]),
            at=at,
            include_quote=include_quote,
        )
        card.update(
            pickup_estimate_source=estimate["source"],
            pickup_estimate_description=estimate["description"],
            pickup_estimate_count=estimate["count"],
        )
        if current and estimate["minutes"] is not None:
            card["estimated_dropoff_ts"] = str(
                self.runtime._due(current)
                + timedelta(seconds=estimate["minutes"] * 60 + row["trip_duration_s"])
            )
        return card

    def _candidate_rows(self, driver, current, at):
        """Read an archive-clock preview without moving the engine or claims.

        Both ordinary polling and skip previews use this exact availability
        filter. Future previews remain private to replay controls: forecasting
        and driver APIs still read only the current projection.
        """
        rt = self.runtime
        at = str(timestamp(at))
        zones = self._nearby(self._origin(driver, current))
        if not zones:
            return []
        placeholders = ",".join("?" for _ in zones)
        with rt.engine.connect() as db:
            ids = db.execute(
                f"""SELECT l.order_id FROM demo_replay_lifecycles l
                WHERE l.from_zone IN ({placeholders}) AND l.created_ts<=? AND l.close_ts>?
                  AND (l.accept_ts IS NULL OR l.accept_ts>?)
                  AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c
                    WHERE c.run_id=? AND c.order_id=l.order_id AND c.claimed_ts<=?)
                  AND NOT EXISTS(SELECT 1 FROM demo_smart_offers s
                    WHERE s.run_id=? AND s.driver_id=? AND s.current_order_id=? AND s.order_id=l.order_id)
                ORDER BY l.created_ts DESC,l.order_id LIMIT 10000""",
                (
                    *zones,
                    at,
                    at,
                    at,
                    rt.run_id,
                    at,
                    rt.run_id,
                    driver,
                    current["order_id"] if current else "",
                ),
            ).fetchall()
            return [
                row
                for item in ids
                if (row := rt.engine._order(db, item["order_id"], rt.run_id, at))
                is not None
            ]

    def _select_card(self, driver, current, at, *, preview=False):
        candidates = []
        origin = self._origin(driver, current)
        for row in self._candidate_rows(driver, current, at):
            card = self._card(
                driver, row, origin, at=at, include_quote=False
            )
            if card["pickup_km"] is not None:
                if preview:
                    return card
                candidates.append((row, card))
        if not candidates:
            return None
        row, _ = min(
            candidates,
            key=lambda item: (
                item[1]["pickup_km"],
                -item[1]["estimated_net_per_busy_hour"],
                item[1]["order_id"],
            ),
        )
        return self._card(driver, row, origin, at=at)

    def next_offer_at(self, driver, current):
        """Earliest eligible instant in the remaining [180s, 60s] window.

        New orders appear on creation; closures can uncover older cards under the
        bounded candidate query. Scan those exact CSV events and fractional
        boundaries rather than stepping through every second.
        """
        rt = self.runtime
        if not rt.store.profile(driver).notifications_enabled or self.queued(driver):
            return None
        now = rt._at()
        due = rt._due(current)
        start = max(now, due - timedelta(seconds=180))
        end = due - timedelta(seconds=60)
        previous = self.pending.get(driver)
        if previous and start == now:
            # A repeated skip must not renew or discard an already visible
            # valid prompt. validate() is deliberately deferred to real poll.
            row = rt.engine.order(previous["order_id"])
            if (
                previous["run_id"] == rt.run_id
                and self.ttl(previous) > 0
                and previous["current_order_id"] == current["order_id"]
                and row is not None
                and row["status"] == "open"
                and row["from_zone"] in self._nearby(current["to_zone"])
            ):
                return now
        if start > end:
            return None
        zones = self._nearby(current["to_zone"])
        zone_values = {f"zone_{i}": zone for i, zone in enumerate(zones)}
        placeholders = ",".join(":" + name for name in zone_values)
        with rt.engine.connect() as db:
            moments = db.execute(
                f"""SELECT l.created_ts at FROM demo_replay_lifecycles l
                WHERE l.from_zone IN ({placeholders}) AND l.created_ts>:start AND l.created_ts<=:end
                  AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c
                    WHERE c.run_id=:run AND c.order_id=l.order_id)
                  AND NOT EXISTS(SELECT 1 FROM demo_smart_offers s WHERE s.run_id=:run
                    AND s.driver_id=:driver AND s.current_order_id=:current AND s.order_id=l.order_id)
                UNION
                SELECT a.done_ts FROM demo_replay_accepts a
                JOIN archive.orders o ON o.order_id=a.order_id
                WHERE o.from_zone IN ({placeholders}) AND a.pickup_m>=0 AND a.done_ts>:start AND a.done_ts<=:end
                  AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run
                    AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
                UNION
                SELECT l.accept_ts FROM demo_replay_lifecycles l
                WHERE l.from_zone IN ({placeholders}) AND l.accept_ts>:start AND l.accept_ts<=:end
                UNION
                SELECT l.close_ts FROM demo_replay_lifecycles l
                WHERE l.from_zone IN ({placeholders}) AND l.close_ts>:start AND l.close_ts<=:end
                ORDER BY at""",
                {
                    **zone_values,
                    "start": str(start),
                    "end": str(end),
                    "run": rt.run_id,
                    "driver": driver,
                    "current": current["order_id"],
                },
            ).fetchall()
        for at in [start, *(timestamp(row["at"]) for row in moments)]:
            if self._select_card(driver, current, at, preview=True) is not None:
                return at
        return None

    def queued(self, driver):
        return next(
            (r for r in self.runtime.engine.claims(driver) if r["status"] == "queued"),
            None,
        )

    def _queued_card(self, driver):
        row = self.queued(driver)
        if row is None:
            return None
        current = self.runtime.active_order(driver)
        card = self.runtime._card(
            driver, row, origin=current["to_zone"] if current else row["from_zone"]
        )
        # Reservation time is not departure time. The UI must not present the
        # reserved trip as if its duration were already counting down.
        card["estimated_dropoff_ts"] = None
        card["queue_after_order_id"] = row["queue_after_order_id"]
        return card

    def validate(self, driver, offer_id):
        rt = self.runtime
        offer = self.pending.get(driver)
        if not offer or offer["id"] != offer_id:
            raise HTTPException(409, "Смарт-уведомление уже закрыто")
        active = rt.active_order(driver)
        origin = self._origin(driver, active)
        row = rt.engine.order(offer["order_id"])
        valid = (
            offer["run_id"] == rt.run_id
            and self.ttl(offer) > 0
            and rt.store.profile(driver).notifications_enabled
            and (active["order_id"] if active else "") == offer["current_order_id"]
            and origin is not None and origin == offer["origin_zone"]
            and row is not None
            and row["status"] == "open"
            and row["from_zone"] in self._nearby(origin)
            and self.queued(driver) is None
        )
        if not valid:
            self.dismiss(driver)
            raise HTTPException(
                409, "Смарт-уведомление истекло или заказ уже недоступен"
            )
        return offer

    def _payload(self, driver, offer):
        rt = self.runtime
        current = rt.active_order(driver)
        remaining = max(0.0, (rt._due(current) - rt._at()).total_seconds()) if current else 0.0
        return {
            "id": offer["id"],
            "run_id": offer["run_id"],
            "current_order_id": offer["current_order_id"] or None,
            "context_kind": "trip" if current else "feed",
            "origin_zone": offer["origin_zone"],
            "order": offer["order"],
            "remaining_seconds": remaining,
            "ttl_seconds": self.ttl(offer),
            "speech_text": offer["speech_text"],
            "pickup_minutes": offer["order"]["pickup_minutes"],
            "total_pickup_minutes": round(
                remaining / 60 + offer["order"]["pickup_minutes"], 2
            ),
            "pickup_estimate_source": offer["order"]["pickup_estimate_source"],
            "pickup_estimate_description": offer["order"][
                "pickup_estimate_description"
            ],
            "pickup_estimate_count": offer["order"]["pickup_estimate_count"],
        }

    def poll(self, driver):
        rt = self.runtime
        result = {
            "offer": None,
            "queued_order": self._queued_card(driver),
            "run_id": rt.run_id,
        }
        previous = self.pending.get(driver)
        if previous:
            try:
                self.validate(driver, previous["id"])
                result["offer"] = self._payload(driver, previous)
                return result
            except HTTPException:
                pass
        current = rt.active_order(driver)
        if (
            result["queued_order"] is not None
            or not rt.store.profile(driver).notifications_enabled
        ):
            return result
        at = rt._at()
        origin = self._origin(driver, current)
        remaining = (rt._due(current) - at).total_seconds() if current else None
        if origin is None or (current and not 60 <= remaining <= 180):
            return result
        card = self._select_card(driver, current, at)
        if card is None:
            return result
        # Preserve exact eligibility numbers privately; rounded UI values can
        # cross a driver's hourly or pickup threshold during voice validation.
        row = rt.engine.order(card["order_id"])
        estimate = self._pickup(driver, row, origin, at=at, current=current)
        voice_economics = {
            "hourly": card["offered_price"] / max(
                (estimate["minutes"] + card["trip_minutes"]) / 60, 1 / 60
            ),
            "pickup_km": estimate["km"],
        }
        speech = smart_offer_speech(
            card["from_zone"], card["to_zone"], card["offered_price"], estimate["km"] * 1000,
            profitable=card["profitable"], recommended_bid=card.get("ai_recommended_price"),
        )
        offer = {
            "id": secrets.token_urlsafe(18),
            "run_id": rt.run_id,
            "current_order_id": current["order_id"] if current else "",
            "origin_zone": origin,
            "order_id": card["order_id"],
            "order": card,
            "voice_economics": voice_economics,
            "speech_text": speech,
            "deadline": time.monotonic() + OFFER_SECONDS,
        }
        with rt.store.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO demo_smart_offers VALUES(?,?,?,?,?,'shown')",
                (offer["id"], rt.run_id, driver, offer["current_order_id"], card["order_id"]),
            ).rowcount
        if inserted:
            self.pending[driver] = offer
            result["offer"] = self._payload(driver, offer)
        return result

    def respond(self, driver, offer_id, request):
        rt = self.runtime
        offer = self.validate(driver, offer_id)
        action, price = request.action, request.price
        if action is None and request.text:
            from .smart_commands import parse_smart_reply

            parsed = parse_smart_reply(request.text)
            action, price = parsed["action"], parsed.get("price")
            if action == "clarify":
                raise HTTPException(422, parsed["message"])
        if action == "skip":
            self.dismiss(driver, "skipped")
            return {"status": "skipped", "offer_id": offer_id, "run_id": rt.run_id}
        if action not in {"accept", "bid"} or (
            action == "bid"
            and (price is None or not math.isfinite(price) or not 0 < price <= 100000)
        ):
            raise HTTPException(
                422,
                "Для своей ставки назовите положительную цену не больше 100000 рублей",
            )
        row = rt.engine.order(offer["order_id"])
        current = rt.active_order(driver)
        if current is None:
            accepted = rt.accept(driver, row["order_id"], price if action == "bid" else None)
            self.dismiss(driver, "accepted")
            return {**accepted, "offer_id": offer_id, "run_id": rt.run_id,
                    "queued_order": None, "trip_snapshot": rt.trip_snapshot(driver, synchronize=False)}
        estimate = self._pickup(driver, row, current["to_zone"], current=current)
        km, minutes = estimate["km"], estimate["minutes"]
        try:
            reserved = rt.engine.claim(
                row["order_id"],
                driver,
                price if action == "bid" else None,
                pickup_km=km,
                pickup_seconds=minutes * 60,
                after_order_id=current["order_id"],
            )
        except DataError as exc:
            self.dismiss(driver)
            raise HTTPException(409, str(exc)) from exc
        self.dismiss(driver, "queued")
        rt._sync(force=True)
        return {
            "status": "queued",
            "offer_id": offer_id,
            "run_id": rt.run_id,
            "order_id": row["order_id"],
            "accepted_price": reserved["offered_price"],
            "queued_order": self._queued_card(driver),
            "simulated_acceptance": True,
        }
