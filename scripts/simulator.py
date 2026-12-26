"""An HTTP-only client for an isolated evaluation deployment."""

import argparse
import asyncio
import json
import math
import random
import time
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx
from sign_webhook import signed


def percentiles(samples):
    ordered = sorted(samples)
    if not ordered:
        return {}
    return {
        f"p{p}": round(ordered[math.ceil(p * len(ordered) / 100) - 1], 3) for p in (50, 95, 99)
    } | {"mean": round(sum(samples) / len(samples), 3)}


async def run(args):
    base = {"lat": 28.6139, "lng": 77.209}
    counts = Counter()
    customers = {}
    owners = {}
    ready_times = {}
    delivered = set()
    api_times = []
    assignment = []
    offer_times = []
    latencies = []
    ignored = {}
    errors = []
    sem = asyncio.Semaphore(32)

    def headers(a):
        return {"Authorization": "Bearer " + a["token"]}

    async with httpx.AsyncClient(
        base_url=args.url + "/api/",
        timeout=15,
        trust_env=False,
        limits=httpx.Limits(max_connections=60, max_keepalive_connections=48),
    ) as client:

        async def call(path, actor=None, method="POST", **kw):
            async with sem:
                start = time.monotonic()
                if actor:
                    kw.setdefault("headers", {}).update(headers(actor))
                res = await client.request(method, path, **kw)
                api_times.append(1000 * (time.monotonic() - start))
                if res.is_error:
                    errors.append([res.status_code, path, res.text[:150]])
                    return None
                return res.json()

        people = await call(
            "eval/actors",
            json={
                "riders": args.riders,
                "restaurants": args.restaurants,
                "customers": args.customers,
                "near": base,
                "rider_capacity": 2,
            },
        )
        if not people:
            raise RuntimeError(errors)
        start = time.monotonic()
        end = start + args.duration

        async def watch(oid, customer):
            async with client.stream(
                "GET", f"orders/{oid}/track", headers=headers(customer)
            ) as stream:
                stream.raise_for_status()
                async for line in stream.aiter_lines():
                    if line.startswith("event:"):
                        kind = line[7:]
                    if line.startswith("data:") and kind == "rider_location":
                        pt = json.loads(line[6:])
                        if pt["timestamp"] > ready_times.get(oid, time.time()):
                            latencies.append(1000 * (time.time() - pt["timestamp"]))
                            return

        watchers = []

        async def place(i):
            await asyncio.sleep(
                max(0, start + i * args.duration * 0.59 / args.orders - time.monotonic())
            )
            cu = people["customers"][i % args.customers]
            r = random.choice(people["restaurants"])
            point = {k: v + random.uniform(-0.005, 0.005) for k, v in base.items()}
            body = {
                "restaurant_id": r["id"],
                "items": [{"name": "Lunch", "quantity": 1, "unit_price": 12900}],
                "delivery_location": point,
            }
            o = await call("orders", cu, json=body, headers={"Idempotency-Key": uuid.uuid4().hex})
            if not o:
                return
            oid = o["id"]
            customers[oid] = cu
            counts["created"] += 1
            if not await call("payments/webhook", **signed(oid, o["total"])):
                return
            counts["paid"] += 1
            for s in ["ACCEPTED", "READY"]:
                if not await call(f"orders/{oid}/status", r, json={"status": s}):
                    return
            ready_times[oid] = time.time()
            if i < 5:
                watchers.append(asyncio.create_task(watch(oid, cu)))

        async def drive(r):
            path = "riders/" + r["id"]
            lat, lng = [v + random.uniform(-0.005, 0.005) for v in base.values()]
            active = {}
            next_ping = 0.0
            seen = set()
            await asyncio.sleep(random.random())
            while time.monotonic() < end:
                now = time.monotonic()
                if now >= next_ping:
                    next_ping = now + 5
                    target = next(iter(active.values()))[2] if active else base
                    lat += max(-0.00045, min(0.00045, target["lat"] - lat)) + random.uniform(
                        -0.0001, 0.0001
                    )
                    lng += max(-0.00045, min(0.00045, target["lng"] - lng)) + random.uniform(
                        -0.0001, 0.0001
                    )
                    await call(path + "/location", r, json={"lat": lat, "lng": lng, "speed": 6})
                    counts["pings"] += 1
                for oid, (due, stage, target) in list(active.items()):
                    if now < due:
                        continue
                    if await call(f"orders/{oid}/status", r, json={"status": stage}):
                        if stage == "PICKED_UP":
                            active[oid] = (now + 6 / args.speed, "DELIVERED", target)
                        else:
                            delivered.add(oid)
                            del active[oid]
                if len(active) < r["capacity"] and len(delivered) < args.orders:
                    offers = await call(path + "/offers", r, method="GET")
                    for f in (offers or {}).get("offers", []):
                        fid, oid = f["offer_id"], f["order_id"]
                        if fid in seen:
                            continue
                        seen.add(fid)
                        if oid not in customers:
                            continue
                        if oid in ready_times:
                            offer_times.append(time.time() - ready_times[oid])
                        if (
                            random.random() < args.ignore
                            and oid not in ignored
                            and time.monotonic() < end - 45
                        ):
                            ignored[oid] = fid
                            continue
                        order = await call(path + "/offers/" + fid + "/accept", r)
                        if not order:
                            continue
                        if oid in owners:
                            counts["duplicates"] += 1
                        owners[oid] = r["id"]
                        assignment.append(
                            (
                                datetime.fromisoformat(order["assigned_at"])
                                - datetime.fromisoformat(order["ready_at"])
                            ).total_seconds()
                        )
                        active[oid] = (
                            now + 3 / args.speed,
                            "PICKED_UP",
                            order["delivery_location"],
                        )
                        if len(active) > r["capacity"]:
                            counts["over_capacity"] += 1
                await asyncio.sleep(min(1, max(0.05, next_ping - time.monotonic())))

        await asyncio.gather(
            *(drive(r) for r in people["riders"]), *(place(i) for i in range(args.orders))
        )
        elapsed = time.monotonic() - start
        for task in watchers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)

        async def verify(oid, cu):
            o = await call("orders/" + oid, cu, method="GET")
            if o and o["rider_id"] != owners.get(oid):
                counts["mismatch"] += 1
            if o and o["status"] == "DELIVERED":
                counts["verified"] += 1

        await asyncio.gather(*(verify(oid, cu) for oid, cu in customers.items()))
    report = {
        "riders": args.riders,
        "requested": args.orders,
        "elapsed_seconds": round(elapsed, 2),
        "created": counts["created"],
        "paid": counts["paid"],
        "ready": len(ready_times),
        "assigned": len(owners),
        "delivered": counts["verified"],
        "awaiting_assignment": len(ready_times) - len(owners),
        "ignored_for_expiry": len(ignored),
        "reassigned_after_ignore": len(ignored.keys() & owners.keys()),
        "location_pings": counts["pings"],
        "duplicates": counts["duplicates"],
        "over_capacity": counts["over_capacity"],
        "assignment_mismatches": counts["mismatch"],
        "failed_requests": len(errors),
        "http_requests": len(api_times),
        "requests_per_second": round(len(api_times) / elapsed, 2),
        "error_rate": len(errors) / len(api_times),
        "api_ms": percentiles(api_times),
        "offer_observed_seconds": percentiles(offer_times),
        "ready_to_accept_seconds": percentiles(assignment),
        "sse_samples": len(latencies),
        "gps_age_at_sse_ms": percentiles(latencies),
        "errors": errors[:5],
    }
    print(json.dumps(report, indent=2))
    Path(args.output).write_text(json.dumps(report, indent=2) + "\n")
    if errors or counts["duplicates"] or counts["over_capacity"] or counts["mismatch"]:
        raise SystemExit(1)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for k, n in [
        ("riders", 100),
        ("restaurants", 10),
        ("customers", 200),
        ("duration", 120),
        ("orders", 200),
    ]:
        p.add_argument("--" + k, type=int, default=n)
    p.add_argument("--speed", type=float, default=1)
    p.add_argument("--ignore", type=float, default=0.025)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--output", default="report.json")
    asyncio.run(run(p.parse_args()))
