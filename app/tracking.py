import json
import time
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from prometheus_client import Gauge

from .auth import auth
from .core import OFFLINE, cache, engine, fail, one, query
from .dispatch import WITH_PICKUP
from .locations import latest
from .orders import lookup
from .routes import estimate

router = APIRouter(tags=["Live tracking"])
active = Gauge("tomato_sse_connections", "Active streams")
TERMINAL = {"CANCELLED", "DELIVERED"}


async def facts(c, oid):
    o = await one(c, WITH_PICKUP + "WHERE o.id=:id", id=oid)
    rid = o["rider_id"]
    pt = None
    route = []
    if rid and o["status"] not in TERMINAL:
        pt = await latest(rid)
        route = list(
            await query(
                c,
                WITH_PICKUP + "WHERE o.rider_id=:rid AND o.status IN ('READY','PICKED_UP')",
                rid=rid,
            )
        )
    data = {
        "order_id": str(oid),
        "status": o["status"],
        "rider_id": str(rid) if rid else None,
        "eta_minutes": estimate(o, pt, route),
        "tracking_stale": bool(rid and not pt and o["status"] not in TERMINAL),
    }
    if pt:
        data.update(lat=pt["lat"], lng=pt["lng"], timestamp=pt["seen"])
    return o, data


def event(kind, data, seq):
    return f"id: {seq}\nevent: {kind}\ndata: {json.dumps(data)}\n\n"


async def stream(oid, request, exp, last):
    active.inc()
    key = f"event:{oid}"
    cursor = {key: "0-0"}
    replaying = bool(last)
    first = True
    freshness_deadline = None
    last_point = None
    try:
        while time.time() < exp and not await request.is_disconnected():
            if not first:
                changes = await cache.xread(cursor, block=10000, count=64)
                for name, entries in changes:
                    cursor[name] = entries[-1][0]
                if not changes:
                    yield ": heartbeat\n\n"
                    if freshness_deadline is None or time.time() < freshness_deadline:
                        continue
            async with engine.connect() as c:
                # Status history and order state must come from the same snapshot.
                await query(c, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                rows = list(
                    await query(
                        c,
                        "SELECT seq,status,kind FROM history WHERE order_id=:oid AND seq>:seq ORDER BY seq",
                        oid=oid,
                        seq=last,
                    )
                )
                o, data = await facts(c, oid)
            if first and not last:
                last = rows[-1]["seq"] if rows else 0
            else:
                for row in rows:
                    last = row["seq"]
                    yield event(
                        row["kind"],
                        {
                            "order_id": str(oid),
                            "status": row["status"],
                            "rider_id": data["rider_id"],
                        },
                        last,
                    )
            if first:
                yield event("connected", data, last)
            if o["status"] in TERMINAL:
                if first and (not replaying or not rows):
                    yield event(o["status"].lower(), data, last)
                return
            if rid := data["rider_id"]:
                cursor.setdefault("move:" + rid, "0-0")
                freshness_deadline = data["timestamp"] + OFFLINE if "timestamp" in data else None
                if "lat" in data and data["timestamp"] != last_point:
                    last_point = data["timestamp"]
                    yield event("rider_location", data, last)
                yield event("eta_updated", data, last)
            first = False
    finally:
        active.dec()


@router.get(
    "/api/orders/{id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def track(
    id: UUID,
    request: Request,
    last_event_id: int = Header(default=0, ge=0, le=9223372036854775807),
    user=Depends(auth),
):
    """SSE with a current snapshot. Resume status history with Last-Event-ID."""
    if user.role not in ("customer", "admin"):
        fail(403, "FORBIDDEN", "Tracking is restricted to the customer and admin.")
    async with engine.connect() as c:
        await lookup(c, id, user)
    return StreamingResponse(
        stream(id, request, user.exp, last_event_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
