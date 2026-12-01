"""Shared pickup validation and deterministic ordering for demo order feeds."""

from __future__ import annotations

import math


def usable_pickup(pickup):
    """Unknown or unusable routes must not produce prices or fabricated ETAs."""
    km, minutes = pickup
    if km is None or minutes is None:
        return None, None
    km, minutes = float(km), float(minutes)
    if not all(math.isfinite(value) and value >= 0 for value in (km, minutes)):
        return None, None
    return km, minutes


def pickup_order_key(row, pickup):
    """Use full precision; equal distances retain oldest-request / ID order."""
    km, _ = pickup
    return (
        km if km is not None else math.inf,
        row["created_ts"],
        row["order_id"],
    )
