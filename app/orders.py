import hashlib
import hmac
import json
import os
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, ValidationError

from .auth import auth, digest, ip, limit
from .core import engine, fail, one, query, record
from .locations import Point

router = APIRouter(prefix="/api", tags=["Orders"])
SECRET = os.environ["PAYMENT_WEBHOOK_SECRET"].encode()
if not SECRET:
    raise RuntimeError("Set PAYMENT_WEBHOOK_SECRET")


class Item(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    quantity: int = Field(ge=1, le=100, strict=True)
    unit_price: int = Field(gt=0, le=10000000, strict=True)


class Create(BaseModel):
    restaurant_id: UUID
    items: list[Item] = Field(min_length=1, max_length=100)
    delivery_location: Point
    delivery_address: str = Field(default="", max_length=500)


class Change(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Order(BaseModel):
    id: UUID
    status: str
    total: int
    customer_id: UUID
    restaurant_id: UUID
    rider_id: UUID | None
    payment_status: str
    delivery_location: Point
    delivery_address: str
    items: list[Item]
    created_at: str
    updated_at: str
    ready_at: str | None
    assigned_at: str | None


def public(o):
    data = jsonable_encoder(dict(o))
    data["payment_status"] = "PAID" if data.pop("paid") else "PENDING"
    data["delivery_location"] = {"lat": data.pop("lat"), "lng": data.pop("lng")}
    data["delivery_address"] = data.pop("address")
    return data


async def lookup(c, oid, user=None, lock=False):
    row = await one(
        c, "SELECT * FROM orders WHERE id=:oid" + (" FOR UPDATE" if lock else ""), oid=oid
    )
    if not row:
        fail(404, "ORDER_NOT_FOUND", "Order not found.")
    if user and user.role != "admin" and row.get(user.role + "_id") != user.id:
        fail(403, "FORBIDDEN", "You cannot access this order.")
    return row


@router.post("/orders", response_model=Order, status_code=201)
async def create_order(
    body: Create,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=160),
    user=Depends(auth),
):
    """Create a PLACED order. Prices and webhook amounts use integer paise."""
    user.require("customer")
    if not key.strip():
        fail(422, "EMPTY_KEY", "Use a nonempty Idempotency-Key.")
    payload = body.model_dump(mode="json")
    fingerprint = digest(json.dumps(payload, sort_keys=True))
    args = {"u": user.id, "k": key}
    async with engine.begin() as c:
        new = await one(
            c,
            "INSERT INTO idempotency_keys(owner,key,digest) VALUES(:u,:k,:d) ON CONFLICT DO NOTHING RETURNING key",
            **args,
            d=fingerprint,
        )
        if not new:
            old = await one(c, "SELECT * FROM idempotency_keys WHERE owner=:u AND key=:k", **args)
            if old["digest"] != fingerprint:
                fail(409, "KEY_REUSED", "This key was used with different order details.")
            return old["response"]
        if not await one(
            c, "SELECT id FROM users WHERE role='restaurant' AND id=:r", r=body.restaurant_id
        ):
            fail(404, "RESTAURANT_NOT_FOUND", "Restaurant not found.")
        total = sum(i.quantity * i.unit_price for i in body.items)
        o = await one(
            c,
            """INSERT INTO orders(customer_id,restaurant_id,lat,lng,address,items,total)
        VALUES(:u,:r,:lat,:lng,:a,CAST(:i AS jsonb),:t) RETURNING *""",
            u=user.id,
            r=body.restaurant_id,
            a=body.delivery_address,
            i=json.dumps(payload["items"]),
            t=total,
            **body.delivery_location.model_dump(),
        )
        await record(c, o["id"])
        response = public(o)
        await query(
            c,
            "UPDATE idempotency_keys SET response=CAST(:j AS jsonb) WHERE owner=:u AND key=:k",
            j=json.dumps(response),
            **args,
        )
        return response


@router.get("/orders/{id}", response_model=Order)
async def get_order(id: UUID, user=Depends(auth)):
    async with engine.connect() as c:
        return public(await lookup(c, id, user))


@router.get("/orders", response_model=list[Order])
async def orders(user=Depends(auth)):
    async with engine.connect() as c:
        rows = await query(
            c,
            """SELECT * FROM orders WHERE :role='admin' OR
        (CASE :role WHEN 'customer' THEN customer_id WHEN 'rider' THEN rider_id ELSE restaurant_id END)=:u
        ORDER BY created_at DESC LIMIT 100""",
            role=user.role,
            u=user.id,
        )
        return [public(o) for o in rows]


STEPS = {
    "ACCEPTED": ("PLACED", "restaurant"),
    "READY": ("ACCEPTED", "restaurant"),
    "PICKED_UP": ("READY", "rider"),
    "DELIVERED": ("PICKED_UP", "rider"),
}


@router.post("/orders/{id}/status", response_model=Order)
async def transition(id: UUID, body: Change, user=Depends(auth)):
    """Restaurant accepts a paid order, then marks READY. Assigned rider picks up and delivers."""
    new = body.status
    async with engine.begin() as c:
        o = await lookup(c, id, user, True)
        if new == "CANCELLED":
            legal = o["status"] in {
                "customer": ["PLACED"],
                "restaurant": ["PLACED", "ACCEPTED", "READY"],
                "admin": ["PLACED", "ACCEPTED", "READY"],
            }.get(user.role, [])
        else:
            prev, role = STEPS[new]
            user.require(role, o[role + "_id"])
            if not o["paid"]:
                fail(409, "PAYMENT_REQUIRED", "Await a successful payment before acceptance.")
            legal = prev == o["status"]
        if not legal:
            fail(409, "INVALID_ORDER_TRANSITION", f"Cannot change {o['status']} to {new}.")
        if new in ("CANCELLED", "DELIVERED"):
            await query(
                c,
                "UPDATE offers SET state=:s WHERE order_id=:id AND state IN ('PENDING','ACCEPTED')",
                id=id,
                s="COMPLETED" if new == "DELIVERED" else new,
            )
            await query(c, "DELETE FROM jobs WHERE order_id=:id", id=id)
        updated = await one(
            c,
            """UPDATE orders SET status=:s,updated_at=clock_timestamp(),
        ready_at=CASE WHEN :s='READY' THEN clock_timestamp() ELSE ready_at END WHERE id=:id RETURNING *""",
            s=new,
            id=id,
        )
        if new == "READY":
            await query(c, "INSERT INTO jobs(order_id) VALUES(:id)", id=id)
        await record(c, id, new.lower() if new in ("DELIVERED", "CANCELLED") else "order_status")
        return public(updated)


@router.post("/orders/{id}/cancel", response_model=Order)
async def cancel(id: UUID, user=Depends(auth)):
    return await transition(id, Change(status="CANCELLED"), user)


class PaymentData(BaseModel):
    order_id: UUID
    amount: int = Field(gt=0, strict=True, le=100000000000)


class Payment(BaseModel):
    id: str = Field(min_length=1, max_length=160)
    type: Literal["payment.succeeded"]
    data: PaymentData


@router.post(
    "/payments/webhook",
    tags=["Payments"],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "example": {
                        "id": "evt_1",
                        "type": "payment.succeeded",
                        "data": {"order_id": "3582f558-518e-44f7-a375-2caae42a6bfc", "amount": 500},
                    }
                }
            },
        }
    },
)
async def webhook(request: Request, x_signature: str = Header()):
    """Sign timestamp + '.' + exact body with HMAC-SHA256. Send t=seconds,v1=hex in X-Signature."""
    await limit("webhook", ip(request), 3000)
    raw = await request.body()
    try:
        fields = [part.strip().split("=", 1) for part in x_signature.split(",")]
        d = dict(fields)
        t = d["t"]
        if (
            len(fields) != 2
            or not t.isascii()
            or not t.isdigit()
            or abs(time.time() - int(t)) > 300
        ):
            raise ValueError
        expected = hmac.new(SECRET, t.encode() + b"." + raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, d["v1"]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        fail(401, "BAD_SIGNATURE", "Invalid or stale payment signature.")
    try:
        event = Payment.model_validate_json(raw)
    except ValidationError:
        fail(
            422,
            "INVALID_EVENT",
            "Expected a payment.succeeded event with a valid ID, order and amount.",
        )
    oid = event.data.order_id
    async with engine.begin() as c:
        o = await lookup(c, oid, lock=True)
        if o["paid"] or o["status"] != "PLACED":
            fail(409, "PAYMENT_CONFLICT", "Order is already paid or closed.")
        if o["total"] != event.data.amount:
            fail(422, "WRONG_AMOUNT", "Amount must match the order total.")
        if not await one(
            c,
            "INSERT INTO payments(event_id,order_id,amount) VALUES(:e,:o,:a) ON CONFLICT DO NOTHING RETURNING event_id",
            e=event.id,
            o=oid,
            a=event.data.amount,
        ):
            fail(409, "DUPLICATE_EVENT", "This event has already been processed.")
        await query(c, "UPDATE orders SET paid=true WHERE id=:id", id=oid)
        await record(c, oid, "payment_succeeded")
    return {"order_id": oid, "payment_status": "PAID"}
