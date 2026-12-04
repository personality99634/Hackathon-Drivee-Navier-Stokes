"""The map's nearby links, computed from CSV distances rather than drawn geometry."""

from __future__ import annotations

import math


def zone_key(value):
    value = str(value)
    return (0, int(value)) if value.isdigit() else (1, value)


def nearest_neighbors(origin, distances, count=4):
    if origin is None or str(origin) == '':
        return []
    origin = str(origin)
    candidates = []
    for (a, b), distance in distances.items():
        if str(a) != origin or str(b) == origin:
            continue
        km = float(distance)
        if math.isfinite(km) and km >= 0:
            candidates.append((str(b), km))
    return sorted(candidates, key=lambda pair: (pair[1], zone_key(pair[0])))[:max(0, count)]


def nearby_zones(origin, distances, count=4):
    """The origin itself plus its four outgoing nearest CSV links, when known."""
    if origin is None or str(origin) == '':
        return ()
    return (str(origin), *(zone for zone, _ in nearest_neighbors(origin, distances, count)))
