"""Distance and route planning shared by matching and customer ETA."""

import itertools
import math

from .core import env
from .locations import meters


def pickup(o):
    return (o["plat"], o["plng"])


def drop(o):
    return (o["lat"], o["lng"])


def plan(start, orders):
    """Shortest feasible stop sequence, plus time to each delivery."""
    stops = {}
    for i, o in enumerate(orders):
        if o["status"] != "PICKED_UP":
            stops[i, "P"] = pickup(o)
        stops[i, "D"] = drop(o)
    best = float("inf")
    arrivals = {}
    for seq in itertools.permutations(stops):
        pos = start
        length = 0.0
        pickups = 0
        eta = {}
        for i, kind in seq:
            if kind == "D" and (i, "P") in stops and (i, "P") not in eta:
                break
            length += meters(pos, stops[i, kind])
            pos = stops[i, kind]
            pickups += int(kind == "P")
            eta[i, kind] = (length, pickups)
        else:
            if length < best:
                best = length
                arrivals = {o["id"]: eta[i, "D"] for i, o in enumerate(orders)}
    return best, arrivals


def compatible(start, a, b):
    _, both = plan(start, [a, b])
    for o in [a, b]:
        direct, _ = plan(start, [o])
        distance, stops = both[o["id"]]
        extra = distance - direct
        delay = extra * 1.25 / 6 + 60 * (stops - int(o["status"] != "PICKED_UP"))
        if extra > float(env("MAX_DETOUR_M", "1800")) or delay > float(
            env("MAX_DELAY_SECONDS", "420")
        ):
            return False
    return True


def estimate(o, point, route):
    if o["status"] == "DELIVERED":
        return 0
    if o["status"] == "CANCELLED" or not point or not o["rider_id"]:
        return None
    start = (point["lat"], point["lng"])
    _, arrivals = plan(
        start, route if 1 <= len(route) <= 2 and any(x["id"] == o["id"] for x in route) else [o]
    )
    length, stops = arrivals[o["id"]]
    speed = max(3, min(12, point.get("speed") or 6))
    return max(1, math.ceil(length * float(env("ROAD_FACTOR", "1.25")) / speed / 60 + stops))
