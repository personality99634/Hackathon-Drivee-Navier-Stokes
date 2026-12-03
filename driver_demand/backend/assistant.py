from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from ..data import DataError, SLOT, identifier, timestamp
from .city_model import CityForecaster
from .pricing import PriceAdvisor
from .storage import Store
from .embedding import EmbeddingUnavailable
from .intent_router import default_router, INTENTS


def russian_count(value, forms):
    number = abs(int(value))
    return forms[2] if 11 <= number % 100 <= 14 else forms[0] if number % 10 == 1 else forms[1] if 2 <= number % 10 <= 4 else forms[2]


def spoken_clock(value):
    value = timestamp(value)
    period = "ночи" if value.hour < 6 else "утра" if value.hour < 12 else "дня" if value.hour < 18 else "вечера"
    hour = value.hour % 12 or 12
    clock = f"{hour}:{value.minute:02d}" if value.minute else str(hour)
    return f"{clock} {period}"


def spoken_work_time(minutes):
    minutes = max(0, int(minutes))
    hours, remainder = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} {russian_count(hours, ('час', 'часа', 'часов'))}")
    if remainder or not parts:
        parts.append(f"{remainder} {russian_count(remainder, ('минуту', 'минуты', 'минут'))}")
    return " ".join(parts)


class DriverAssistant:
    def __init__(
        self, store: Store, models, timezone="Asia/Yakutsk", intent_router=None
    ):
        self.store = store
        self.timezone = ZoneInfo(timezone)
        self.intent_router = (
            intent_router if intent_router is not None else default_router()
        )
        self.city = CityForecaster(store, models)
        self.pricing = PriceAdvisor(store, models)
        self.distances = {
            (r["zone_a"], r["zone_b"]): r["km"]
            for r in store.rows("SELECT * FROM distances")
        }

    def now(self):
        return pd.Timestamp(datetime.now(self.timezone).replace(tzinfo=None))

    def context(self, driver, at):
        at = timestamp(at)
        profile = self.store.profile(driver)
        state = self.store.state(driver, at)
        if not state and not profile.home_zone:
            raise DataError(
                "Передайте состояние водителя с районом или задайте home_zone в профиле"
            )
        zone = state["zone"] if state else profile.home_zone
        if zone not in self.city.zones or zone == "other":
            raise DataError(
                "Нужен отдельный район, известный модели; other недостаточно для маршрутизации"
            )
        facts = self.store.rows(
            "SELECT COUNT(*) AS rides,COALESCE(SUM(fare),0) AS revenue FROM trips WHERE driver_id=? AND done_ts>=? AND done_ts<=?",
            (driver, str(at.normalize()), str(at)),
        )[0]
        return profile, state, zone, facts

    def distance(self, origin, destination, profile):
        if origin == destination:
            return 0.0, 0.0
        direct = self.distances.get((origin, destination))
        if direct is None:
            return None, None
        road = direct * profile.road_distance_factor
        return road, road / profile.average_speed_kmh * 60

    def market_rates(self, forecast, profile, at, driver=None):
        counts = forecast["counts"]
        rates = np.zeros_like(counts)
        efficiency = 1.0
        if driver is not None:
            past = self.store.rows(
                """SELECT (julianday(t.done_ts)-julianday(t.started_ts))*86400/o.trip_duration_s AS duration_ratio
                                     FROM trips t JOIN orders o ON o.order_id=t.order_id WHERE t.driver_id=? AND t.done_ts<?
                                     AND o.trip_duration_s>0 ORDER BY t.done_ts DESC LIMIT 100""",
                (driver, str(at)),
            )
            ratios = [
                r["duration_ratio"]
                for r in past
                if r["duration_ratio"] and r["duration_ratio"] > 0
            ]
            if len(ratios) >= 5:
                efficiency = float(np.clip(np.median(ratios), 0.75, 2))
        available = self.store.rows(
            """SELECT s.zone,COUNT(*) AS n FROM driver_states s WHERE s.at=(SELECT MAX(t.at) FROM driver_states t WHERE t.driver_id=s.driver_id AND t.at<=?)
                                     AND s.status='available' AND s.at>=? GROUP BY s.zone""",
            (str(at), str(timestamp(at) - pd.Timedelta(minutes=10))),
        )
        live = {r["zone"]: r["n"] for r in available}
        accepted = self.store.rows(
            "SELECT payload FROM recommendations WHERE decision='accepted' AND kind='waiting_zone' AND created_ts>=? AND created_ts<=? AND end_ts> ?",
            (str(timestamp(at) - pd.Timedelta(minutes=15)), str(at), str(at)),
        )
        pressure = Counter(
            json.loads(r["payload"]).get("recommended_zone") for r in accepted
        )
        for z, zone in enumerate(forecast["zones"]):
            info = self.city.artifact["economics"][zone]
            competition = np.array(
                [
                    max(info["competition_by_hour"][slot.hour], live.get(zone, 0), 1)
                    + pressure[zone]
                    for slot in forecast["slots"]
                ]
            )
            arrivals = counts[:, z] * 4 / competition
            # Renewal approximation: a ride consumes travel time in addition to expected waiting.
            rides_per_hour = 1 / (
                np.maximum(info["trip_minutes"] * efficiency, 1) / 60
                + 1 / np.maximum(arrivals, 1e-6)
            )
            rates[:, z] = rides_per_hour * info["fare"]
        return rates

    def zone_ranking(
        self,
        driver,
        at,
        *,
        origin=None,
        available_from=None,
        max_travel_minutes=60,
        log=True,
    ):
        at = timestamp(at)
        profile, state, current, facts = self.context(driver, at)
        origin = identifier(origin) if origin is not None else current
        if origin not in self.city.zones or origin == "other":
            raise DataError("Неизвестный район высадки")
        ready = timestamp(available_from) if available_from is not None else at
        if ready < at or ready > at + pd.Timedelta(hours=20):
            raise DataError("Время высадки должно быть в ближайшие 20 часов")
        forecast = self.city.forecast(at, 96)
        rates = self.market_rates(forecast, profile, at, driver)
        rows = []
        for z, zone in enumerate(forecast["zones"]):
            if zone == "other":
                continue
            if (
                profile.preferred_zones
                and zone not in profile.preferred_zones
                and zone != origin
            ):
                continue
            km, travel = self.distance(origin, zone, profile)
            if km is None or travel >= 60 or travel > max_travel_minutes:
                continue
            arrival = ready + pd.Timedelta(minutes=travel)
            ix = int(max(0, math.ceil((arrival - forecast["slots"][0]) / SLOT)))
            if ix >= len(rates):
                continue
            rate = float(rates[ix : min(ix + 4, len(rates)), z].mean())
            potential = rate * (60 - travel) / 60
            rows.append(
                {
                    "zone": zone,
                    "estimated_net_next_hour": round(potential, 2),
                    "estimated_net_per_working_hour": round(rate, 2),
                    "estimated_revenue_next_hour": round(potential, 2),
                    "estimated_revenue_per_working_hour": round(rate, 2),
                    "travel_minutes": round(travel, 1),
                    "travel_km": round(km, 2),
                    "expected_city_orders_next_hour": round(
                        float(
                            forecast["counts"][ix : min(ix + 4, len(rates)), z].sum()
                        ),
                        2,
                    ),
                }
            )
        rows.sort(
            key=lambda r: (
                -r["estimated_net_next_hour"],
                r["travel_minutes"],
                r["zone"],
            )
        )
        if not rows:
            raise DataError("Нет районов с известным расстоянием в пределах часа")
        staying = next((r for r in rows if r["zone"] == origin), None)
        result = {
            "action": "waiting_zone" if available_from is None else "after_dropoff",
            "as_of": str(at),
            "available_from": str(ready),
            "from_zone": origin,
            "recommended_zone": rows[0]["zone"],
            "alternatives": rows[:5],
            "search_limits": {"max_travel_minutes": max_travel_minutes},
            "stay_scenario": staying,
            "income_basis": "gross_revenue",
            "completed_rides_today": facts["rides"],
            "fresh_city_history": forecast["fresh_city_history"],
            "warnings": forecast["warnings"],
            "assumptions": [
                "Выручка рассчитана по прогнозу заказов, исторической конкуренции и времени поездок",
                "Время переезда оценено по расстояниям между центрами районов; пробки и точный маршрут не учтены",
            ],
            "speech_text": f"Район {rows[0]['zone']}, {round(rows[0]['estimated_revenue_next_hour'])} рублей в час",
        }
        if log:
            result["recommendation_id"] = self.store.log_recommendation(
                driver,
                at,
                ready + pd.Timedelta(hours=1),
                result["action"],
                result,
                rows[0]["estimated_net_next_hour"],
                staying["estimated_net_next_hour"] if staying else None,
            )
        return result

    def shift_plan(self, driver, at):
        at = timestamp(at)
        profile, state, origin, facts = self.context(driver, at)
        forecast = self.city.forecast(at, 96)
        rates = self.market_rates(forecast, profile, at, driver)
        working = max(4, int(round(profile.planned_shift_hours * 4)))
        before_break = max(4, int(profile.break_after_hours * 4))
        break_slots = math.ceil(profile.break_minutes / 15)
        blocks = []
        active = 0
        while active < working:
            n = min(before_break, working - active)
            blocks.extend([True] * n)
            active += n
            if active < working:
                blocks.extend([False] * break_slots)
        mask = np.asarray(blocks, dtype=bool)
        length = len(mask)
        plans = []
        for z, zone in enumerate(forecast["zones"]):
            if zone == "other" or (
                profile.preferred_zones and zone not in profile.preferred_zones
            ):
                continue
            km, travel = self.distance(origin, zone, profile)
            if km is None:
                continue
            for offset in range(0, len(rates) - length + 1):
                start = forecast["slots"][offset]
                if (start - at).total_seconds() / 60 < travel:
                    continue
                net = float(rates[offset : offset + length, z][mask].sum() / 4)
                plans.append((net, offset, z))
        if not plans:
            raise DataError("Не удалось разместить смену в ближайшие 24 часа")
        plans.sort(reverse=True)
        net, offset, z = plans[0]
        start = forecast["slots"][offset]
        end = start + length * SLOT
        breaks = []
        i = 0
        while i < length:
            if mask[i]:
                i += 1
                continue
            j = i
            while j < length and not mask[j]:
                j += 1
            breaks.append(
                {"start": str(start + i * SLOT), "end": str(start + j * SLOT)}
            )
            i = j
        break_text = "без перерывов" if not breaks else "с одним перерывом" if len(breaks) == 1 else f"с {len(breaks)} перерывами"
        finish_text = spoken_clock(end) + (" следующего дня" if end.date() != start.date() else "")
        result = {
            "action": "shift_plan",
            "as_of": str(at),
            "suggested_start": str(start),
            "suggested_finish": str(end),
            "starting_zone": forecast["zones"][z],
            "active_hours": working / 4,
            "breaks": breaks,
            "estimated_net": round(net, 2),
            "estimated_net_per_active_hour": round(net / (working / 4), 2),
            "estimated_revenue": round(net, 2),
            "estimated_revenue_per_active_hour": round(net / (working / 4), 2),
            "meets_income_goal": net / (working / 4) >= profile.minimum_net_per_hour,
            "income_basis": "gross_revenue",
            "warnings": forecast["warnings"],
            "assumptions": [
                "Сценарий работы в одном районе; последовательность будущих поездок и перемещений пока неизвестна",
                "План на следующие 24 часа; его следует пересчитывать по мере поступления заказов",
            ],
            "speech_text": f"С {spoken_clock(start)} до {finish_text} {break_text}",
        }
        result["recommendation_id"] = self.store.log_recommendation(
            driver, at, end, "shift_plan", result
        )
        return result

    def break_advice(self, driver, at):
        at = timestamp(at)
        profile, state, zone, facts = self.context(driver, at)
        activity = self.store.activity(driver, at)
        ranking = self.zone_ranking(driver, at, log=False)
        staying = ranking["stay_scenario"]
        rate = staying["estimated_net_per_working_hour"] if staying else None
        due = activity["continuous_active_minutes"] >= profile.break_after_hours * 60
        maximum = activity["active_minutes"] >= profile.max_shift_hours * 60
        daily = (
            self.daily_report(driver, str(at.date()), at)
            if at > at.normalize()
            else None
        )
        goal_met = bool(
            profile.daily_net_goal
            and daily
            and daily["gross_revenue"] >= profile.daily_net_goal
        )
        poor = rate is not None and rate < profile.minimum_net_per_hour
        decision = (
            "finish_shift"
            if maximum or goal_met
            else (
                "take_break"
                if due
                else (
                    "consider_break"
                    if poor and activity["active_minutes"] >= 120
                    else "continue"
                )
            )
        )
        timing = (
            "after_dropoff"
            if state and state["status"] == "on_trip" and decision != "continue"
            else "now"
        )
        reason = (
            "Достигнута заданная максимальная длительность смены"
            if maximum
            else (
                "Достигнута ваша цель дохода на день"
                if goal_met
                else (
                    "Достигнут заданный предел работы без перерыва"
                    if due
                    else (
                        "Ожидаемый доход в текущем районе ниже вашего порога"
                        if poor
                        else "Заданный порог перерыва ещё не достигнут"
                    )
                )
            )
        )
        if decision == "finish_shift":
            speech = "Пора закончить смену: цель по выручке достигнута" if goal_met else f"Пора закончить смену: вы работаете уже {spoken_work_time(activity['active_minutes'])}"
        elif decision == "take_break":
            speech = f"Да, вы работаете уже {spoken_work_time(activity['continuous_active_minutes'])}"
        elif decision == "consider_break":
            speech = "Да, сейчас в районе низкая выручка"
        else:
            speech = "Нет, сейчас можно продолжать"
        if timing == "after_dropoff":
            speech += ". После завершения поездки"
        result = {
            "action": "break",
            "decision": decision,
            "timing": timing,
            "reason": reason,
            "activity": activity,
            "current_zone_estimated_net_per_hour": rate,
            "current_zone_estimated_revenue_per_hour": rate,
            "break_minutes": profile.break_minutes,
            "income_basis": "gross_revenue",
            "speech_text": speech,
        }
        result["recommendation_id"] = self.store.log_recommendation(
            driver,
            at,
            at + pd.Timedelta(minutes=profile.break_minutes),
            "break",
            result,
        )
        return result

    def order_quote(self, driver, order_id, at):
        at = timestamp(at)
        profile, state, origin, _ = self.context(driver, at)
        if state and state["status"] == "on_trip":
            raise DataError(
                "Водитель в поездке. Для планирования после неё используйте after_dropoff"
            )
        rows = self.store.rows(
            "SELECT * FROM orders WHERE order_id=? AND historical=0 AND status='open' AND created_ts<=? AND expires_ts>?",
            (str(order_id), str(at), str(at)),
        )
        if not rows:
            raise DataError("Заказ отсутствует, истёк или уже недоступен")
        order = rows[0]
        km, minutes = self.distance(origin, order["from_zone"], profile)
        if km is None:
            raise DataError("Неизвестно расстояние до района подачи")
        quote = self.pricing.quote(order, profile, km, minutes, at)
        quote.update(
            order_id=str(order_id),
            pickup_km=round(km, 2),
            pickup_minutes=round(minutes, 2),
            within_pickup_limit=km <= profile.max_pickup_km,
            speech_text=(
                f"Ставка {round(quote['recommended_price'])} рублей"
                if quote["recommended_price"]
                else "Подходящей ставки нет"
            ),
        )
        return quote

    def profitable_orders(self, driver, at, limit=20, only_order=None):
        at = timestamp(at)
        profile, state, origin, facts = self.context(driver, at)
        if state and state["status"] == "on_trip":
            return {
                "action": "orders",
                "orders": [],
                "income_basis": "gross_revenue",
                "speech_text": "Вы в поездке",
            }
        sql = "SELECT * FROM orders WHERE historical=0 AND status='open' AND created_ts<=? AND expires_ts>?"
        args = [str(at), str(at)]
        if only_order:
            sql += " AND order_id=?"
            args.append(str(only_order))
        replay = getattr(self, "replay_runtime", None) is not None
        if replay:
            sql += " ORDER BY CASE WHEN from_zone=? THEN 0 ELSE 1 END,created_ts DESC LIMIT 250"
            args.append(str(origin))
        else:
            sql += " ORDER BY created_ts DESC LIMIT 250"
        rows = []
        for order in self.store.rows(sql, args):
            km, minutes = self.distance(origin, order["from_zone"], profile)
            if km is None or km > profile.max_pickup_km:
                continue
            duration = minutes + order["trip_duration_s"] / 60
            net = order["passenger_price"]
            hourly = net / max(duration / 60, 1 / 60)
            rows.append(
                {
                    "order_id": order["order_id"],
                    "from_zone": order["from_zone"],
                    "to_zone": order["to_zone"],
                    "offered_price": order["passenger_price"],
                    "estimated_net": round(net, 2),
                    "estimated_net_per_busy_hour": round(hourly, 2),
                    "estimated_revenue": round(net, 2),
                    "estimated_revenue_per_busy_hour": round(hourly, 2),
                    "estimated_busy_minutes": round(duration, 2),
                    "pickup_km": round(km, 2),
                    "profitable": bool(
                        net > 0 and hourly >= profile.minimum_net_per_hour
                    ),
                    "expires_ts": order["expires_ts"],
                }
            )
        if replay:
            rows.sort(
                key=lambda r: (
                    r["from_zone"] != str(origin),
                    not r["profitable"],
                    -r["estimated_net_per_busy_hour"],
                )
            )
        else:
            rows.sort(
                key=lambda r: (not r["profitable"], -r["estimated_net_per_busy_hour"])
            )
        return {
            "action": "orders",
            "orders": rows[:limit],
            "income_basis": "gross_revenue",
            "definition": "Выручка за время подачи и поездки; ожидание следующего заказа не включено",
            "speech_text": f"Выгодных заказов: {sum(r['profitable'] for r in rows[:limit])}",
        }

    def daily_report(self, driver, date, as_of=None):
        at = timestamp(as_of) if as_of is not None else self.now()
        start = timestamp(date).normalize()
        end = min(start + pd.Timedelta(days=1), at)
        if end <= start:
            raise DataError("Дата отчёта ещё не наступила")
        trips = self.store.rows(
            "SELECT * FROM trips WHERE driver_id=? AND done_ts>=? AND done_ts<?",
            (driver, str(start), str(end)),
        )
        revenue = sum(t["fare"] for t in trips)
        recommendations = self.store.rows(
            "SELECT * FROM recommendations WHERE driver_id=? AND created_ts>=? AND created_ts<? ORDER BY created_ts,id",
            (driver, str(start), str(end)),
        )
        eligible = [
            r
            for r in recommendations
            if r["kind"] in ("waiting_zone", "after_dropoff")
            and r["modeled_net"] is not None
            and r["baseline_net"] is not None
            and json.loads(r["payload"]).get("income_basis") == "gross_revenue"
            and timestamp(r["end_ts"]) <= end
        ]
        # Use only disjoint windows. Repeated refreshes cannot inflate opportunity estimates.
        opportunities = []
        last_end = start
        for row in eligible:
            if timestamp(row["created_ts"]) < last_end:
                continue
            opportunities.append(max(0, row["modeled_net"] - row["baseline_net"]))
            last_end = timestamp(row["end_ts"])
        result = {
            "action": "daily_report",
            "date": str(start.date()),
            "completed_rides": len(trips),
            "gross_revenue": round(revenue, 2),
            "income_basis": "gross_revenue",
            "recommendations_delivered": len(recommendations),
            "recommendations_marked_accepted": sum(
                r["decision"] == "accepted" for r in recommendations
            ),
            "modeled_extra_opportunity_vs_staying": (
                round(sum(opportunities), 2) if opportunities else None
            ),
            "non_overlapping_scenarios": len(opportunities),
            "actual_causal_uplift": None,
            "comparison_status": (
                "model_scenarios_only"
                if opportunities
                else "insufficient_logged_scenarios"
            ),
            "limitations": [
                "Фактический доход без помощника для того же дня неизвестен; причинная прибавка не измерена",
                "Расчётная возможность сравнивает предложенный переезд с ожиданием в текущем районе на момент рекомендации",
                "Принятая рекомендация — ответ клиента, а не доказательство выполненного действия; для оценки эффекта нужен эксперимент",
            ],
            "speech_text": f"Вы сделали {len(trips)} {russian_count(len(trips), ('заказ', 'заказа', 'заказов'))}, заработали {round(revenue)} рублей",
        }
        return result

    def answer(self, driver, query):
        runtime = getattr(self, "replay_runtime", None)
        if runtime is not None:
            return runtime.answer(driver, query, lambda: self._answer(driver, query))
        return self._answer(driver, query)

    def _answer(self, driver, query):
        at = timestamp(query.as_of) if query.as_of else self.now()
        action = query.action
        text = query.text.lower().replace("ё", "е")
        routing = None
        if action == "auto":
            try:
                routing = self.intent_router.route(query.text)
            except EmbeddingUnavailable:
                return self.clarification(
                    driver,
                    at,
                    {"status": "unavailable", "candidates": []},
                    "Выберите функцию кнопкой",
                )
            if routing["status"] != "matched":
                prompt = (
                    "Уточните, какая помощь нужна: "
                    + " или ".join(c["label"] for c in routing["candidates"][:2])
                    + "?"
                    if routing["status"] == "ambiguous"
                    else "Уточните запрос"
                )
                return self.clarification(driver, at, routing, prompt)
            action = routing["action"]
        travel_limit = query.max_travel_minutes
        if travel_limit is None:
            travel_limit = (
                15
                if any(w in text for w in ("поблизости", "рядом", "недалеко"))
                else 60
            )
        if action == "shift_plan":
            result = self.shift_plan(driver, at)
        elif action == "break":
            result = self.break_advice(driver, at)
        elif action == "orders":
            result = self.profitable_orders(driver, at)
        elif action == "bid":
            if not query.order_id:
                return self.clarification(
                    driver,
                    at,
                    {
                        **(routing or {}),
                        "status": "missing_context",
                        "action": action,
                        "required_fields": ["order_id"],
                    },
                    "Выберите заказ",
                )
            result = self.order_quote(driver, query.order_id, at)
        elif action == "daily_report":
            result = self.daily_report(driver, query.date or str(at.date()), at)
        elif action == "after_dropoff":
            zone, ready = query.dropoff_zone, query.dropoff_ts
            if not zone or not ready:
                active = self.store.rows(
                    """SELECT o.to_zone,o.trip_duration_s,b.accept_ts,b.pickup_s FROM orders o
                    JOIN order_assignments a USING(order_id) JOIN bids b ON b.order_id=o.order_id AND b.driver_id=a.driver_id
                    WHERE a.driver_id=? AND o.status='accepted' AND b.accept_ts<=? AND b.accept_ts IS NOT NULL
                    ORDER BY b.accept_ts DESC LIMIT 1""",
                    (driver, str(at)),
                )
                if active and not zone and not ready:
                    row = active[0]
                    zone = row["to_zone"]
                    ready = max(
                        at,
                        timestamp(row["accept_ts"])
                        + pd.Timedelta(
                            seconds=(row["pickup_s"] or 0) + row["trip_duration_s"]
                        ),
                    )
                else:
                    return self.clarification(
                        driver,
                        at,
                        {
                            **(routing or {}),
                            "status": "missing_context",
                            "action": action,
                            "required_fields": ["dropoff_zone", "dropoff_ts"],
                        },
                        "Выберите заказ для совета после высадки",
                    )
            result = self.zone_ranking(
                driver,
                at,
                origin=zone,
                available_from=ready,
                max_travel_minutes=travel_limit,
            )
        else:
            result = self.zone_ranking(driver, at, max_travel_minutes=travel_limit)
        result.setdefault("action", action)
        result["driver_id"] = driver
        result["timezone"] = str(self.timezone)
        if routing is not None:
            result["routing"] = routing
        return result

    def clarification(self, driver, at, routing, prompt):
        if routing.get("status") == "missing_context" and not routing.get("candidates"):
            action = routing["action"]
            routing = {
                **routing,
                "candidates": [
                    {"action": action, "label": INTENTS[action][0], "score": None}
                ],
            }
        return {
            "action": "clarify",
            "as_of": str(at),
            "driver_id": driver,
            "timezone": str(self.timezone),
            "routing": routing,
            "speech_text": prompt,
        }

    def process_notifications(self, at=None, max_jobs=20):
        runtime = getattr(self, "replay_runtime", None)
        if runtime is not None:
            return runtime.process_notifications()
        at = timestamp(at) if at is not None else self.now()
        handled = 0
        for job in self.store.rows(
            "SELECT order_id FROM jobs WHERE state='pending' ORDER BY created_ts LIMIT ?",
            (max_jobs,),
        ):
            with self.store.connect() as db:
                claimed = db.execute(
                    "UPDATE jobs SET state='processing',attempts=attempts+1 WHERE order_id=? AND state='pending'",
                    (job["order_id"],),
                ).rowcount
            if not claimed:
                continue
            try:
                drivers = self.store.rows(
                    """SELECT s.driver_id FROM driver_states s JOIN drivers d ON d.driver_id=s.driver_id
                                          WHERE s.at=(SELECT MAX(t.at) FROM driver_states t WHERE t.driver_id=s.driver_id AND t.at<=?)
                                          AND s.status='available' AND s.at>=?""",
                    (str(at), str(at - pd.Timedelta(minutes=10))),
                )
                for row in drivers:
                    driver = row["driver_id"]
                    profile = self.store.profile(driver)
                    if not profile.notifications_enabled:
                        continue
                    activity = self.store.activity(driver, at)
                    if (
                        activity["continuous_active_minutes"]
                        >= profile.break_after_hours * 60
                        or activity["active_minutes"] >= profile.max_shift_hours * 60
                    ):
                        continue
                    count = self.store.rows(
                        "SELECT COUNT(*) AS n FROM notifications WHERE driver_id=? AND created_ts>=? AND created_ts<=?",
                        (driver, str(at - pd.Timedelta(minutes=5)), str(at)),
                    )[0]["n"]
                    if count >= 10:
                        continue
                    try:
                        offers = self.profitable_orders(
                            driver, at, limit=1, only_order=job["order_id"]
                        )["orders"]
                    except DataError:
                        continue
                    if offers and offers[0]["profitable"]:
                        payload = {
                            **offers[0],
                            "type": "profitable_order",
                            "income_basis": "gross_revenue",
                            "speech_text": f"Район {offers[0]['from_zone']}, {round(offers[0]['offered_price'])} рублей",
                        }
                        with self.store.connect() as db:
                            db.execute(
                                "INSERT OR IGNORE INTO notifications(driver_id,order_id,created_ts,expires_ts,payload) VALUES(?,?,?,?,?)",
                                (
                                    driver,
                                    job["order_id"],
                                    str(at),
                                    offers[0]["expires_ts"],
                                    json.dumps(
                                        payload, ensure_ascii=False, allow_nan=False
                                    ),
                                ),
                            )
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET state='done',error=NULL WHERE order_id=?",
                        (job["order_id"],),
                    )
                handled += 1
            except Exception as exc:
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET state=CASE WHEN attempts<3 THEN 'pending' ELSE 'failed' END,error=? WHERE order_id=?",
                        (str(exc), job["order_id"]),
                    )
        return handled

    def notifications(self, driver, at, after_id=0):
        runtime = getattr(self, "replay_runtime", None)
        if runtime is not None:
            return runtime.notifications(driver, at, after_id)
        if not self.store.profile(driver).notifications_enabled:
            return []
        rows = self.store.rows(
            """SELECT n.* FROM notifications n JOIN orders o ON o.order_id=n.order_id WHERE n.driver_id=?
                                AND n.id>? AND n.expires_ts>? AND o.status='open' ORDER BY n.id LIMIT 100""",
            (driver, after_id, str(timestamp(at))),
        )
        return [
            {
                "id": r["id"],
                "created_ts": r["created_ts"],
                "acknowledged": r["acknowledged_ts"] is not None,
                **json.loads(r["payload"]),
            }
            for r in rows
        ]
