import json
import math
import time
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from .core import OFFLINE, cache, fail


class Point(BaseModel):
    lat: float = Field(ge=-85.05, le=85.05)
    lng: float = Field(ge=-180, le=180)


class Ping(Point):
    speed: float | None = Field(None, ge=0, le=120)
    heading: float | None = Field(None, ge=0, le=360)
    timestamp: float | None = None


def meters(a, b):
    lat, lng = map(math.radians, a)
    x, y = map(math.radians, b)
    d = math.sin((lat - x) / 2) ** 2 + math.cos(lat) * math.cos(x) * math.sin((lng - y) / 2) ** 2
    return 12742000 * math.asin(min(1, math.sqrt(d)))


# Atomically order GPS writes and append a bounded stream for each rider.
PING = """
local id=ARGV[1]
local prev=redis.call('GET','gps:'..id)
local pt=cjson.decode(ARGV[2])
if prev then
 local old=cjson.decode(prev)
 if old.timestamp >= pt.timestamp then return 0 end
 if type(pt.speed)=='number' and type(old.speed)=='number' then
  pt.speed=0.65*old.speed+0.35*pt.speed
 end
end
local data=cjson.encode(pt)
redis.call('SET','gps:'..id,data,'EX',ARGV[3])
redis.call('GEOADD','geo',pt.lng,pt.lat,id)
redis.call('ZADD','seen',pt.seen,id)
redis.call('XADD','move:'..id,'MAXLEN','~',64,'*','point',data)
redis.call('EXPIRE','move:'..id,180)
return 1
"""


def ping_command(client, rid, p):
    now = time.time()
    data = p.model_dump(exclude_none=True)
    data.setdefault("timestamp", now)
    if not now - OFFLINE < data["timestamp"] <= now + 5:
        fail(422, "STALE_PING", "Use a fresh Unix timestamp in seconds.")
    data["seen"] = now
    return client.eval(PING, 0, str(rid), json.dumps(data), OFFLINE)


async def latest(rid):
    raw = await cache.get("gps:" + str(rid))
    if raw:
        point = json.loads(raw)
        if time.time() - point["seen"] < OFFLINE:
            return point
    return None


router = APIRouter(tags=["Riders"])


def register_routes(auth):
    @router.post("/api/riders/{id}/location")
    async def update_location(id: UUID, body: Ping, user=Depends(auth)):
        user.require("rider", id)
        updated = await ping_command(cache, id, body)
        return {"id": id, "updated": bool(updated)}
