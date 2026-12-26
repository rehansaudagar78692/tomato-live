import time
from uuid import UUID

from fastapi import APIRouter, Depends

from .auth import auth
from .core import OFFLINE, TIMEOUT, cache, engine, env, fail, flag, one, query, record
from .locations import latest
from .orders import lookup, public
from .routes import compatible

router = APIRouter(prefix="/api/riders", tags=["Offers"])
WITH_PICKUP = (
    "SELECT o.*,u.lat AS plat,u.lng AS plng FROM orders o JOIN users u ON u.id=o.restaurant_id "
)


def zone(lat, lng):
    return f"{int(lat * 50)},{int(lng * 50)}"


async def zones(c):
    demand = await query(
        c,
        """SELECT trunc(u.lat*50) y,trunc(u.lng*50) x,count(*) n,
      max(extract(epoch from now()-o.ready_at)) age FROM jobs j JOIN orders o ON j.order_id=o.id
      JOIN users u ON u.id=o.restaurant_id GROUP BY 1,2""",
    )
    data = {
        f"{int(d['y'])},{int(d['x'])}": {
            "demand": d["n"],
            "free_slots": 0,
            "oldest_seconds": float(d["age"]),
        }
        for d in demand
    }
    ids = await cache.zrangebyscore("seen", time.time() - OFFLINE, "+inf")
    if ids:
        locations = await cache.geopos("geo", *ids)
        slots = await query(
            c,
            """SELECT u.id,u.capacity-count(f.id) n FROM users u LEFT JOIN offers f ON f.rider_id=u.id
        AND f.state IN ('ACCEPTED','PENDING') WHERE u.id=ANY(CAST(:ids AS uuid[])) GROUP BY u.id""",
            ids=ids,
        )
        free = {str(s["id"]): s["n"] for s in slots}
        for uid, pt in zip(ids, locations):
            if pt and (key := zone(pt[1], pt[0])) in data:
                data[key]["free_slots"] += free.get(uid, 0)
    for d in data.values():
        d["score"] = round(d["demand"] / max(d["free_slots"], 1), 2)
        d["expanded"] = flag("ENABLE_SURGE_DISPATCH") and (
            d["demand"] > d["free_slots"] or d["oldest_seconds"] > 30
        )
    return data


async def reserve(c, o, surge):
    radius = min(
        float(env("MAX_DISPATCH_RADIUS_KM", "15")),
        float(env("DISPATCH_RADIUS_KM", "3")) * (1 + min(o["attempt"], 5) + int(surge)),
    )
    near = await cache.geosearch(
        "geo",
        longitude=o["plng"],
        latitude=o["plat"],
        radius=radius,
        unit="km",
        sort="ASC",
        withdist=True,
        withcoord=True,
    )
    if not near:
        return False
    seen = await cache.zmscore("seen", [r[0] for r in near])
    valid = {r[0]: r[1:] for r, t in zip(near, seen) if t and t > time.time() - OFFLINE}
    if not valid:
        return False
    candidates = await query(
        c,
        """SELECT u.id,u.capacity,max(f.created_at) FILTER(WHERE f.order_id=:oid) last_try
      FROM users u LEFT JOIN offers f ON f.rider_id=u.id AND (f.state IN ('PENDING','ACCEPTED') OR f.order_id=:oid)
      WHERE u.id=ANY(CAST(:ids AS uuid[])) AND u.role='rider'
      GROUP BY u.id HAVING count(*) FILTER(WHERE f.state IN ('PENDING','ACCEPTED'))<u.capacity
      ORDER BY last_try NULLS FIRST,array_position(CAST(:ids AS uuid[]),u.id)""",
        ids=list(valid),
        oid=o["id"],
    )
    for rider in candidates:
        rid = rider["id"]
        distance, coord = valid[str(rid)]
        # Serialise slot selection. If busy, leave that rider to the other worker.
        if not await one(c, "SELECT id FROM users WHERE id=:r FOR UPDATE SKIP LOCKED", r=rid):
            continue
        busy = list(
            await query(
                c,
                """SELECT f.slot,o.id,o.status,o.lat,o.lng,u.lat AS plat,u.lng AS plng
          FROM offers f JOIN orders o ON o.id=f.order_id JOIN users u ON u.id=o.restaurant_id
          WHERE f.rider_id=:r AND f.state IN ('PENDING','ACCEPTED')""",
                r=rid,
            )
        )
        if len(busy) >= rider["capacity"]:
            continue
        if (
            busy
            and flag("ENABLE_BATCHING")
            and rider["capacity"] == 2
            and not compatible((coord[1], coord[0]), busy[0], o)
        ):
            continue
        slot = min(set(range(1, rider["capacity"] + 1)) - {x["slot"] for x in busy})
        if not await latest(rid):
            continue
        offer = await one(
            c,
            """INSERT INTO offers(order_id,rider_id,capacity,slot,distance_m,expires_at)
        VALUES(:oid,:rid,:cap,:slot,:m,clock_timestamp()+:timeout*interval '1 second')
        ON CONFLICT DO NOTHING RETURNING expires_at""",
            oid=o["id"],
            rid=rid,
            cap=rider["capacity"],
            slot=slot,
            m=distance * 1000,
            timeout=TIMEOUT,
        )
        if offer:
            await query(
                c,
                "UPDATE jobs SET due=:expires WHERE order_id=:oid",
                expires=offer["expires_at"],
                oid=o["id"],
            )
            return True
    return False


async def dispatch_one(pressure):
    async with engine.begin() as c:
        # Always lock the order first, just like accept, reject and cancellation.
        o = await one(
            c,
            """SELECT o.*,j.attempt,u.lat AS plat,u.lng AS plng
          FROM jobs j JOIN orders o ON j.order_id=o.id JOIN users u ON u.id=o.restaurant_id
          WHERE j.due<=now() ORDER BY o.ready_at LIMIT 1 FOR UPDATE OF o SKIP LOCKED""",
        )
        if not o:
            return False
        oid = o["id"]
        if o["status"] != "READY" or o["rider_id"]:
            await query(c, "DELETE FROM jobs WHERE order_id=:oid", oid=oid)
            return True
        await query(
            c,
            "UPDATE offers SET state='EXPIRED' WHERE order_id=:oid AND state='PENDING' AND expires_at<=clock_timestamp()",
            oid=oid,
        )
        surge = pressure.get(zone(o["plat"], o["plng"]), {}).get("expanded", False)
        if not await reserve(c, o, surge):
            await query(
                c,
                """UPDATE jobs SET attempt=attempt+1,due=clock_timestamp()+least(5,attempt+1)*interval '1 second'
            WHERE order_id=:oid""",
                oid=oid,
            )
        return True


@router.get("/{id}/offers")
async def offers(id: UUID, user=Depends(auth)):
    user.require("rider", id)
    async with engine.connect() as c:
        return {
            "offers": [
                dict(r)
                for r in await query(
                    c,
                    """SELECT id AS offer_id,order_id,distance_m,expires_at FROM offers
         WHERE rider_id=:id AND state='PENDING' AND expires_at>clock_timestamp() ORDER BY expires_at""",
                    id=id,
                )
            ]
        }


async def decide(rid, fid, accepting):
    async with engine.begin() as c:
        f = await one(c, "SELECT order_id FROM offers WHERE id=:f AND rider_id=:r", f=fid, r=rid)
        if not f:
            fail(404, "OFFER_NOT_FOUND", "Offer not found.")
        oid = f["order_id"]
        o = await lookup(c, oid, lock=True)
        if accepting and not await latest(rid):
            fail(409, "RIDER_OFFLINE", "Send a new location first.")
        state = "ACCEPTED" if accepting else "REJECTED"
        changed = await one(
            c,
            """WITH decision AS MATERIALIZED (SELECT clock_timestamp() AS at)
          UPDATE offers SET state=:s,accepted_at=CASE WHEN :s='ACCEPTED' THEN decision.at END
          FROM decision WHERE id=:f AND state='PENDING' AND expires_at>decision.at RETURNING slot""",
            f=fid,
            s=state,
        )
        if not changed:
            fail(409, "OFFER_CLOSED", "The offer expired or is already closed.")
        if o["status"] != "READY" or o["rider_id"]:
            fail(409, "NOT_AVAILABLE", "Order is no longer available.")
        if not accepting:
            await query(c, "UPDATE jobs SET due=now() WHERE order_id=:oid", oid=oid)
            return {"status": "REJECTED"}
        updated = await one(
            c,
            "UPDATE orders SET rider_id=:r,assigned_at=clock_timestamp() WHERE id=:oid RETURNING *",
            oid=oid,
            r=rid,
        )
        await query(c, "DELETE FROM jobs WHERE order_id=:oid", oid=oid)
        await record(c, oid, "rider_assigned")
        return public(updated)


@router.post("/{id}/offers/{offerId}/accept")
async def accept(id: UUID, offerId: UUID, user=Depends(auth)):
    user.require("rider", id)
    return await decide(id, offerId, True)


@router.post("/{id}/offers/{offerId}/reject")
async def reject(id: UUID, offerId: UUID, user=Depends(auth)):
    user.require("rider", id)
    return await decide(id, offerId, False)
