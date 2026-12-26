import asyncio
import json
import os
import random
import time
import uuid

import asyncpg
import httpx
import pytest
import pytest_asyncio

from scripts.sign_webhook import signed

pytestmark = pytest.mark.asyncio
BASE = os.getenv("TEST_URL", "http://127.0.0.1:8000")


def headers(actor):
    return {"Authorization": "Bearer " + actor["token"]}


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(trust_env=False, base_url=BASE + "/api/", timeout=12) as cl:
        yield cl


@pytest_asyncio.fixture
async def db():
    conn = await asyncpg.connect(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    yield conn
    await conn.close()


async def setup(cl, n=1, cap=1):
    near = {"lat": random.uniform(-60, 60), "lng": random.uniform(-150, 150)}
    a = (
        (
            await cl.post(
                "eval/actors",
                json={
                    "riders": n,
                    "restaurants": 1,
                    "customers": 2,
                    "near": near,
                    "rider_capacity": cap,
                },
            )
        )
        .raise_for_status()
        .json()
    )
    r = a["restaurants"][0]
    payload = {
        "restaurant_id": r["id"],
        "items": [{"name": "Dosa", "quantity": 2, "unit_price": 50}],
        "delivery_location": near,
    }
    return a["customers"], r, a["riders"], payload


async def create(cl, cu, body):
    res = await cl.post(
        "orders", json=body, headers={**headers(cu), "Idempotency-Key": str(uuid.uuid4())}
    )
    return res.raise_for_status().json()["id"]


async def status(cl, o, actor, s):
    return await cl.post(f"orders/{o}/status", json={"status": s}, headers=headers(actor))


async def ready(cl, cu, r, p):
    oid = await create(cl, cu, p)
    (await cl.post("payments/webhook", **signed(oid, 100))).raise_for_status()
    for s in ["ACCEPTED", "READY"]:
        (await status(cl, oid, r, s)).raise_for_status()
    return oid


async def inbox(cl, r):
    return (
        (await cl.get("riders/" + r["id"] + "/offers", headers=headers(r)))
        .raise_for_status()
        .json()["offers"]
    )


async def wait(cl, r, n=1):
    for _ in range(60):
        items = await inbox(cl, r)
        if len(items) >= n:
            return items
        await asyncio.sleep(0.15)
    raise AssertionError("No offers")


async def accept(cl, r, f):
    return await cl.post(f"riders/{r['id']}/offers/{f['offer_id']}/accept", headers=headers(r))


async def test_payment_idempotency_and_roles(client):
    cl = client
    cus, r, _, p = await setup(cl, 0)
    cu = cus[0]
    assert (await cl.post("orders", json=p, headers=headers(cu))).status_code == 422
    h = {**headers(cu), "Idempotency-Key": "same"}
    responses = await asyncio.gather(*(cl.post("orders", json=p, headers=h) for _ in range(15)))
    assert all(x.status_code == 201 for x in responses)
    assert len({x.json()["id"] for x in responses}) == 1
    oid = responses[0].json()["id"]
    assert (
        await cl.post("orders", json={**p, "delivery_address": "different"}, headers=h)
    ).status_code == 409
    assert (await cl.get("orders/" + oid, headers=headers(cus[1]))).status_code == 403
    assert (await status(cl, oid, r, "ACCEPTED")).status_code == 409
    assert (await status(cl, oid, cu, "READY")).status_code == 403
    payload = signed(oid, 100)
    forged = {**payload, "content": payload["content"] + b" "}
    for args, code in [
        (forged, 401),
        (signed(oid, 100, timestamp=int(time.time()) - 400), 401),
        (signed(oid, 99), 422),
    ]:
        assert (await cl.post("payments/webhook", **args)).status_code == code
    paid = await asyncio.gather(*(cl.post("payments/webhook", **payload) for i in range(8)))
    assert sorted(x.status_code for x in paid) == [200] + [409] * 7
    assert (await status(cl, oid, r, "READY")).status_code == 409
    assert (await status(cl, oid, cu, "CANCELLED")).status_code == 200


async def test_capacity_accept_race(client, db):
    cl = client
    cus, r, rs, p = await setup(cl, 1, 2)
    rider = rs[0]
    ids = await asyncio.gather(*(ready(cl, cus[0], r, p) for _ in range(6)))
    offers = await wait(cl, rider, 2)
    assert len(offers) == 2
    results = await asyncio.gather(*(accept(cl, rider, f) for f in offers for i in range(8)))
    assert sum(x.status_code == 200 for x in results) == 2
    assert all(x.status_code in [200, 409] for x in results)
    assert await db.fetchval("SELECT count(*) FROM orders WHERE rider_id=$1", rider["id"]) == 2
    for oid in ids:
        (await status(cl, oid, r, "CANCELLED")).raise_for_status()
    assert (
        await db.fetchval(
            "SELECT count(*) FROM offers WHERE rider_id=$1 AND state IN ('PENDING','ACCEPTED')",
            rider["id"],
        )
        == 0
    )


async def test_tracking_support_and_delivery(client):
    cl = client
    cus, r, rs, p = await setup(cl)
    rider = rs[0]
    oid = await ready(cl, cus[0], r, p)
    offer = (await wait(cl, rider))[0]
    (await accept(cl, rider, offer)).raise_for_status()
    path = f"orders/{oid}/track"
    assert (await cl.get(path, headers=headers(cus[1]))).status_code == 403
    async with cl.stream("GET", path, headers=headers(cus[0])) as stream:
        stream.raise_for_status()
        lines = stream.aiter_lines()
        assert "id:" in await anext(lines)
        assert "connected" in await anext(lines)
        initial = json.loads((await anext(lines))[6:])
        assert initial["eta_minutes"] > 0
        target = p["delivery_location"]
        (
            await cl.post(f"riders/{rider['id']}/location", headers=headers(rider), json=target)
        ).raise_for_status()
        async with asyncio.timeout(6):
            async for line in lines:
                if (
                    line.startswith("data:")
                    and abs(json.loads(line[6:]).get("lat", 999) - target["lat"]) < 1e-7
                ):
                    break
            else:
                pytest.fail("Missing movement event")
    for s in ["PICKED_UP", "DELIVERED"]:
        (await status(cl, oid, rider, s)).raise_for_status()
        q = {"order_id": oid, "question": "Where is my order and why is it late?"}
        res = (
            (await cl.post("support/ask", json=q, headers=headers(cus[0])))
            .raise_for_status()
            .json()
        )
        assert res["status"] == s and "get_rider_location" in res["tools_used"]
        assert (await cl.post("support/ask", json=q, headers=headers(cus[1]))).status_code == 403
    assert res["eta_minutes"] == 0


async def test_login_refresh(client):
    body = {"login": uuid.uuid4().hex, "password": uuid.uuid4().hex, "role": "admin"}
    assert (await client.post("auth/register", json=body)).json()["role"] == "customer"
    result = (await client.post("auth/login", json=body)).raise_for_status().json()
    args = {"refresh_token": result["refresh_token"]}
    assert (await client.post("auth/refresh", json=args)).status_code == 200
    assert (await client.post("auth/refresh", json=args)).status_code == 401
    assert (await client.get("auth/me", headers={"Authorization": "Bearer bad"})).status_code == 401


async def test_nearest_expiry_and_late_accept_race(client, db):
    cl = client
    customers, rest, rs, body = await setup(cl, 3)
    from redis.asyncio import Redis

    cache = Redis.from_url(os.environ["REDIS_URL"])
    try:
        center = await db.fetchrow("SELECT lat,lng FROM users WHERE id=$1", rest["id"])
        for i, rider in enumerate(rs):
            path = f"riders/{rider['id']}/location"
            coords = {"lat": center["lat"] + 0.001 * i, "lng": center["lng"]}
            stamp = time.time()
            for offset in [0, -1]:
                res = (
                    await cl.post(
                        path, headers=headers(rider), json={**coords, "timestamp": stamp + offset}
                    )
                ).raise_for_status()
                assert res.json()["updated"] == (offset == 0)
        # Simulate a stale rider still indexed by GEO before cleanup runs.
        await cache.zadd("seen", {rs[0]["id"]: time.time() - 61})
        await cache.delete("gps:" + rs[0]["id"])
        oid = await ready(cl, customers[0], rest, body)
        f = (await wait(cl, rs[1]))[0]
        assert not await inbox(cl, rs[0])
        assert (await accept(cl, rs[2], f)).status_code == 404
        seconds = await db.fetchval(
            "SELECT extract(epoch FROM expires_at-created_at) FROM offers WHERE id=$1",
            f["offer_id"],
        )
        assert 29.95 < float(seconds) < 30.05
        # Hold the order lock until after the deadline. The request must
        # use the clock after acquiring the lock, even if it began earlier.
        async with db.transaction():
            await db.fetchval("SELECT id FROM orders WHERE id=$1 FOR UPDATE", oid)
            await db.execute(
                "UPDATE offers SET expires_at=clock_timestamp()+interval '0.5 seconds' WHERE id=$1",
                f["offer_id"],
            )
            task = asyncio.create_task(accept(cl, rs[1], f))
            await asyncio.sleep(0.75)
        assert (await task).status_code == 409
        await db.execute("UPDATE jobs SET due=now() WHERE order_id=$1", oid)
        next_offer = (await wait(cl, rs[2]))[0]
        assert next_offer["order_id"] == oid
        assert (await accept(cl, rs[2], next_offer)).status_code == 200
        assert await db.fetchval("SELECT state FROM offers WHERE id=$1", f["offer_id"]) == "EXPIRED"
        (await status(cl, oid, rest, "CANCELLED")).raise_for_status()
    finally:
        await cache.aclose()


async def test_cancel_accept_race(client, db):
    customers, r, rs, p = await setup(client)
    oid = await ready(client, customers[0], r, p)
    offer = (await wait(client, rs[0]))[0]
    a, b = await asyncio.gather(accept(client, rs[0], offer), status(client, oid, r, "CANCELLED"))
    assert a.status_code in [200, 409] and b.status_code == 200
    assert not await db.fetchval(
        "SELECT 1 FROM offers WHERE order_id=$1 AND state IN ('PENDING','ACCEPTED')", oid
    )
    assert not await db.fetchval("SELECT 1 FROM jobs WHERE order_id=$1", oid)


async def test_rate_limit_and_admin(client):
    customers, r, rs, p = await setup(client)
    rider = rs[0]
    assert (await client.get("admin/surge-zones", headers=headers(rider))).status_code == 403
    path = "riders/" + rider["id"] + "/location"
    if time.time() % 60 > 55:
        await asyncio.sleep(5)
    results = await asyncio.gather(
        *(
            client.post(path, headers=headers(rider), json=p["delivery_location"])
            for _ in range(122)
        )
    )
    limited = [x for x in results if x.status_code == 429]
    assert len(limited) == 2 and "Retry-After" in limited[0].headers


async def test_health_and_docs(client):
    for path in ["/health/ready", "/docs", "/redoc", "/metrics", "/openapi.json"]:
        (await client.get(BASE + path)).raise_for_status()


async def test_ops_and_delay_classification(client, db):
    from app.auth import token

    customers, r, rs, p = await setup(client, 0)
    admin = await db.fetchval("INSERT INTO users(role) VALUES('admin') RETURNING id")
    h = headers({"token": token(admin, "admin")})
    oid = await create(client, customers[0], p)
    q = {"question": "Why is my order late?", "order_id": oid}
    ans = (
        (await client.post("support/ask", json=q, headers=headers(customers[0])))
        .raise_for_status()
        .json()
    )
    assert ans["delay_reason"] == "PAYMENT_PENDING"
    rows = (await client.get("admin/delay-analytics", headers=h)).raise_for_status().json()
    assert any(oid in group["affected"] for group in rows)
    (await client.post("payments/webhook", **signed(oid, 100))).raise_for_status()
    for s in ["ACCEPTED", "READY"]:
        (await status(client, oid, r, s)).raise_for_status()
    zones = (await client.get("admin/surge-zones", headers=h)).raise_for_status().json()
    assert any(z["expanded"] for z in zones.values())
    (await status(client, oid, r, "CANCELLED")).raise_for_status()
