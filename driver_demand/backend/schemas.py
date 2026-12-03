from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..data import identifier, timestamp


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DriverProfile(StrictModel):
    # Read old persisted profiles, but do not expose or apply obsolete expenses.
    commission_fraction: float = Field(default=0, ge=0, lt=1, exclude=True)
    cost_per_km: float = Field(default=0, ge=0, le=1000, exclude=True)
    minimum_net_per_hour: float = Field(default=350, ge=0, le=100000)
    max_pickup_km: float = Field(default=5, gt=0, le=100)
    average_speed_kmh: float = Field(default=25, gt=0, le=100)
    road_distance_factor: float = Field(default=1.3, ge=1, le=3)
    planned_shift_hours: float = Field(default=8, ge=1, le=12)
    max_shift_hours: float = Field(default=10, ge=1, le=16)
    break_after_hours: float = Field(default=4, ge=1, le=6)
    break_minutes: int = Field(default=30, ge=15, le=120)
    daily_net_goal: float | None = Field(default=None, gt=0)
    preferred_zones: list[str] = Field(default_factory=list, max_length=100)
    home_zone: str | None = None
    notifications_enabled: bool = True
    costs_confirmed: bool = Field(default=False, exclude=True)

    @field_validator("preferred_zones", mode="before")
    @classmethod
    def normalize_zones(cls, values):
        return [identifier(v) for v in values]

    @field_validator("home_zone", mode="before")
    @classmethod
    def normalize_home(cls, value):
        return identifier(value) if value is not None else None

    @model_validator(mode="after")
    def check_shift(self):
        if self.planned_shift_hours > self.max_shift_hours:
            raise ValueError("planned_shift_hours exceeds max_shift_hours")
        return self


class DriverState(StrictModel):
    event_id: str = Field(min_length=1, max_length=128)
    at: str
    zone: str
    status: Literal["available", "on_trip", "break", "offline"]
    order_id: str | None = None

    @field_validator("zone", mode="before")
    @classmethod
    def normalize_zone(cls, value):
        return identifier(value)

    @field_validator("at")
    @classmethod
    def normalize_at(cls, value):
        return str(timestamp(value))


class OrderInput(StrictModel):
    order_id: str
    created_ts: str
    from_zone: str
    to_zone: str
    trip_distance_m: float = Field(ge=0)
    trip_duration_s: float = Field(gt=0)
    passenger_price: float = Field(ge=0)
    recommended_price: float = Field(ge=0)
    passenger_id: str | None = Field(default=None, max_length=128)
    expires_ts: str

    @field_validator("order_id", "from_zone", "to_zone", mode="before")
    @classmethod
    def normalize_id(cls, value):
        return identifier(value)

    @field_validator("created_ts", "expires_ts")
    @classmethod
    def normalize_time(cls, value):
        return str(timestamp(value))

    @model_validator(mode="after")
    def check_expiry(self):
        if self.expires_ts <= self.created_ts:
            raise ValueError("expires_ts must follow created_ts")
        return self


class OrderStatus(StrictModel):
    event_id: str = Field(min_length=1, max_length=128)
    at: str
    status: Literal["accepted", "cancelled", "completed"]
    driver_id: str | None = None
    final_price: float | None = Field(default=None, ge=0)
    pickup_km: float | None = Field(default=None, ge=0)

    @field_validator("at")
    @classmethod
    def normalize_at(cls, value):
        return str(timestamp(value))

    @field_validator("driver_id", mode="before")
    @classmethod
    def normalize_driver(cls, value):
        return identifier(value) if value is not None else None

    @model_validator(mode="after")
    def require_driver(self):
        if self.status in ("accepted", "completed") and self.driver_id is None:
            raise ValueError("Для принятия и завершения нужен driver_id")
        return self


class BidInput(StrictModel):
    event_id: str = Field(min_length=1, max_length=128)
    order_id: str
    driver_id: str
    bid_ts: str
    bid_price: float = Field(gt=0)
    pickup_m: float = Field(ge=0)
    pickup_s: float = Field(ge=0)
    source: Literal["feed", "smartnotif"] = "feed"
    outcome: Literal["pending", "done", "decline", "outbid", "withdrawn", "cancel"] = (
        "pending"
    )
    accept_ts: str | None = None
    done_ts: str | None = None
    resolved_ts: str | None = None

    @field_validator("order_id", "driver_id", mode="before")
    @classmethod
    def normalize_id(cls, value):
        return identifier(value)

    @field_validator("bid_ts", "accept_ts", "done_ts", "resolved_ts")
    @classmethod
    def normalize_time(cls, value):
        return str(timestamp(value)) if value else None

    @model_validator(mode="after")
    def check_times(self):
        for value in (self.accept_ts, self.done_ts, self.resolved_ts):
            if value is not None and value < self.bid_ts:
                raise ValueError("Outcome time precedes bid_ts")
        if self.outcome != "pending" and self.resolved_ts is None:
            raise ValueError("A resolved bid needs resolved_ts")
        if self.done_ts and (not self.accept_ts or self.done_ts < self.accept_ts):
            raise ValueError("done_ts must follow accept_ts")
        if self.resolved_ts and any(
            v and v > self.resolved_ts for v in (self.accept_ts, self.done_ts)
        ):
            raise ValueError("resolved_ts precedes an outcome event")
        if self.outcome == "done" and (not self.accept_ts or not self.done_ts):
            raise ValueError("A completed ride needs accept_ts and done_ts")
        return self


class AssistantQuery(StrictModel):
    text: str = Field(default="Где ждать заказы?", min_length=1, max_length=1000)
    as_of: str | None = None
    action: Literal[
        "auto",
        "waiting_zone",
        "after_dropoff",
        "shift_plan",
        "break",
        "orders",
        "bid",
        "daily_report",
    ] = "auto"
    order_id: str | None = None
    dropoff_zone: str | None = None
    dropoff_ts: str | None = None
    date: str | None = None
    max_travel_minutes: float | None = Field(default=None, ge=0, le=60)
