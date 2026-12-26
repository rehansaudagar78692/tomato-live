"""Celery wakes the durable dispatcher. PostgreSQL owns the work and deadlines."""

import asyncio
import json
import time

from celery import Celery

from .core import CACHE, OFFLINE, cache, engine, env, query
from .dispatch import dispatch_one, zones

celery = Celery("tomato", broker=env("CELERY_BROKER_URL") or CACHE)
celery.conf.update(
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_ignore_result=True,
    beat_schedule={
        n: {"task": "app.worker." + n, "schedule": seconds, "options": {"expires": seconds * 3}}
        for n, seconds in [("dispatch", 0.5), ("publish", 0.4), ("cleanup", 15)]
    },
)
runner = asyncio.Runner()


async def batch():
    await cache.set("worker", time.time(), ex=20)
    async with engine.connect() as c:
        if not (await query(c, "SELECT 1 FROM jobs WHERE due<=now() LIMIT 1")).first():
            return
        pressure = await zones(c)

    async def consume():
        for _ in range(20):
            if not await dispatch_one(pressure):
                break

    async with asyncio.TaskGroup() as group:
        for _ in range(6):
            group.create_task(consume())


async def flush():
    async with engine.begin() as c:
        rows = list(
            await query(
                c,
                "SELECT seq,order_id FROM history WHERE NOT sent ORDER BY seq LIMIT 500 FOR UPDATE SKIP LOCKED",
            )
        )
        if not rows:
            return
        pipe = cache.pipeline(transaction=False)
        for row in rows:
            key = "event:" + str(row["order_id"])
            pipe.xadd(key, {"seq": row["seq"]}, maxlen=64)
            pipe.expire(key, 86400)
        await pipe.execute()
        await query(
            c,
            "UPDATE history SET sent=true WHERE seq=ANY(CAST(:ids AS bigint[]))",
            ids=[r["seq"] for r in rows],
        )


async def prune():
    await cache.eval(
        """
    local ids=redis.call('ZRANGEBYSCORE','seen','-inf',ARGV[1],'LIMIT',0,1000)
    for _,id in ipairs(ids) do
      redis.call('ZREM','seen',id)
      redis.call('ZREM','geo',id)
    end
    return #ids
    """,
        0,
        time.time() - OFFLINE,
    )
    ids = await cache.zrangebyscore("seen", time.time() - OFFLINE, "+inf")
    async with engine.begin() as c:
        await query(c, "DELETE FROM refresh_tokens WHERE expires<=now()")
        for start in range(0, len(ids), 500):
            sub = ids[start : start + 500]
            data = await cache.mget(["gps:" + rid for rid in sub])
            records = [{"id": rid, "point": json.loads(p)} for rid, p in zip(sub, data) if p]
            await query(
                c,
                """INSERT INTO locations(rider_id,point)
              SELECT id,point FROM jsonb_to_recordset(CAST(:j AS jsonb)) AS x(id uuid,point jsonb)
              ON CONFLICT(rider_id) DO UPDATE SET point=excluded.point WHERE
              (locations.point->>'seen')::float8 < (excluded.point->>'seen')::float8""",
                j=json.dumps(records),
            )


@celery.task
def dispatch():
    runner.run(batch())


@celery.task
def publish():
    runner.run(flush())


@celery.task
def cleanup():
    runner.run(prune())
