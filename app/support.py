"""The model chooses read-only tools. Only validated application data reaches the answer."""

from datetime import datetime, timezone
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from .auth import auth
from .core import engine, env, one, query
from .dispatch import zone, zones
from .orders import lookup
from .tracking import facts

router = APIRouter(prefix="/api", tags=["Support"])


class Question(BaseModel):
    order_id: UUID
    question: str = Field(min_length=1, max_length=500)


async def get_order_details(c, o, data):
    return "Your order is " + o["status"].lower().replace("_", " ") + "."


async def get_payment_status(c, o, data):
    return "Payment is confirmed." if o["paid"] else "Payment has not been confirmed."


async def get_dispatch_status(c, o, data):
    if o["status"] in ("DELIVERED", "CANCELLED"):
        return "This order is closed."
    return "A rider has been assigned." if o["rider_id"] else "No rider has been assigned yet."


async def get_rider_location(c, o, data):
    if "lat" in data:
        return f"Last reported position is {data['lat']:.5f}, {data['lng']:.5f}."
    return "No current rider position is available."


async def get_delivery_eta(c, o, data):
    eta = data["eta_minutes"]
    return (
        f"Estimated time remaining is {eta} minutes."
        if eta is not None
        else "There is no reliable arrival estimate yet."
    )


async def get_order_status_history(c, o, data):
    history = await query(
        c, "SELECT status FROM history WHERE order_id=:id ORDER BY seq", id=o["id"]
    )
    return "Recorded stages include " + ", ".join(dict.fromkeys(r["status"] for r in history)) + "."


async def cancellation_policy(c, o, data):
    return "You can cancel now." if o["status"] == "PLACED" else "Customer cancellation is closed."


async def classify_delay_reason(c, o, data):
    age = (datetime.now(timezone.utc) - o["updated_at"]).total_seconds()
    if o["status"] in ("DELIVERED", "CANCELLED"):
        return "NO_DELAY"
    if not o["paid"]:
        return "PAYMENT_PENDING"
    if data["tracking_stale"]:
        return "RIDER_OFFLINE"
    if o["status"] == "READY" and not o["rider_id"]:
        if await one(c, "SELECT 1 FROM offers WHERE order_id=:id AND state='EXPIRED'", id=o["id"]):
            return "OFFER_TIMEOUT"
        if age > 30:
            pressure = (await zones(c)).get(zone(o["plat"], o["plng"]), {})
            if pressure.get("demand", 0) > max(1, pressure.get("free_slots", 0)):
                return "HIGH_DEMAND"
            if await one(c, "SELECT 1 FROM jobs WHERE order_id=:id AND attempt>0", id=o["id"]):
                return "RIDER_UNAVAILABLE"
            return "UNKNOWN"
    if age > 900 and o["status"] == "ACCEPTED":
        return "RESTAURANT_PREPARATION_DELAY"
    if age > 1800 and o["status"] == "PICKED_UP":
        return "DELIVERY_DELAY"
    if (
        o["status"] == "READY"
        and o["assigned_at"]
        and (datetime.now(timezone.utc) - o["assigned_at"]).total_seconds() > 600
    ):
        return "RIDER_PICKUP_DELAY"
    if o["status"] == "PLACED" and age > 600:
        return "UNKNOWN"
    return "NO_DELAY"


TOOLS = {
    fn.__name__: fn
    for fn in (
        get_order_details,
        get_payment_status,
        get_dispatch_status,
        get_rider_location,
        get_delivery_eta,
        get_order_status_history,
        cancellation_policy,
        classify_delay_reason,
    )
}


async def select_tools(question):
    q = question.lower()
    names = [
        "get_order_details",
        "get_dispatch_status",
        "get_delivery_eta",
        "classify_delay_reason",
    ]
    for word, tool in [
        ("where", "get_rider_location"),
        ("pay", "get_payment_status"),
        ("cancel", "cancellation_policy"),
        ("history", "get_order_status_history"),
    ]:
        if word in q:
            names.append(tool)
    key = env("OPENAI_API_KEY")
    if key:
        try:
            async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
                res = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": "Bearer " + key},
                    json={
                        "model": env("OPENAI_MODEL", "gpt-4o-mini"),
                        "messages": [
                            {
                                "role": "system",
                                "content": "Choose read-only order tools that answer the question. Never supply IDs.",
                            },
                            {"role": "user", "content": question},
                        ],
                        "tool_choice": "required",
                        "tools": [
                            {
                                "type": "function",
                                "function": {
                                    "name": n,
                                    "parameters": {
                                        "type": "object",
                                        "properties": {},
                                        "additionalProperties": False,
                                    },
                                },
                            }
                            for n in TOOLS
                        ],
                    },
                )
                calls = res.raise_for_status().json()["choices"][0]["message"]["tool_calls"]
                selected = [x["function"]["name"] for x in calls if x["function"]["name"] in TOOLS]
                if selected:
                    return list(dict.fromkeys(names + selected)), "model"
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
            pass
    return names, "local"


@router.post("/support/ask")
async def ask(body: Question, user=Depends(auth)):
    user.require("customer")
    async with engine.connect() as c:
        await lookup(c, body.order_id, user)
    names, mode = await select_tools(body.question)
    async with engine.begin() as c:
        await lookup(c, body.order_id, user, lock=True)
        o, data = await facts(c, body.order_id)
        results = {name: await TOOLS[name](c, o, data) for name in names}
        reason = results.pop("classify_delay_reason")
        if reason in ("NO_DELAY", "UNKNOWN"):
            results["delay"] = "There is no confirmed reason for a delay."
        else:
            results["delay"] = (
                "Recorded delay indicator is " + reason.lower().replace("_", " ") + "."
            )
        await query(
            c,
            "INSERT INTO delays(order_id,reason) VALUES(:id,:r) ON CONFLICT(order_id) DO UPDATE SET reason=excluded.reason,recorded_at=now()",
            id=body.order_id,
            r=reason,
        )
    return {
        **data,
        "answer": " ".join(results.values()),
        "tools_used": names,
        "mode": mode,
        "delay_reason": reason,
    }


@router.get("/admin/delay-analytics")
async def delay_analytics(user=Depends(auth)):
    user.require("admin")
    async with engine.connect() as c:
        return [
            dict(r)
            for r in await query(
                c,
                """SELECT d.reason,count(*) orders,array_agg(d.order_id) affected,
        avg(greatest(0,extract(epoch from d.recorded_at-o.updated_at))) avg_stage_seconds FROM delays d
        JOIN orders o ON o.id=d.order_id GROUP BY d.reason""",
            )
        ]


@router.get("/admin/surge-zones")
async def surge_zones(user=Depends(auth)):
    user.require("admin")
    async with engine.connect() as c:
        return await zones(c)
