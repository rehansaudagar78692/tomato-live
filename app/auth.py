import asyncio
import hashlib
import os
import random
import secrets
import time
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import text

from .core import EVAL, cache, engine, env, fail, flag, one, query
from .locations import Point, ping_command, register_routes

KEY = os.environ["JWT_SECRET_KEY"]
if len(KEY) < 32:
    raise RuntimeError("Provide at least 32 random bytes for JWT_SECRET_KEY")
hasher = PasswordHasher()
bearer = HTTPBearer(auto_error=False)
router = APIRouter(prefix="/api", tags=["Identity"])


class Actor(BaseModel):
    id: UUID
    role: str
    exp: int

    def require(self, role, owner=None):
        if self.role != role or (owner is not None and owner != self.id):
            fail(403, "FORBIDDEN", "This action is restricted to the resource owner.")


def token(uid, role):
    now = int(time.time())
    return jwt.encode(
        {
            "sub": str(uid),
            "role": role,
            "iat": now,
            "exp": now + 60 * int(env("ACCESS_TOKEN_EXPIRE_MINUTES", "60")),
        },
        KEY,
        algorithm="HS256",
    )


async def limit(name, identity, maximum):
    if not flag("ENABLE_RATE_LIMITING"):
        return
    now = int(time.time())
    seconds = 60 - now % 60
    maximum = int(env("RATE_LIMIT_" + name.upper(), str(maximum)))
    count = await cache.eval(
        "local n=redis.call('INCR',KEYS[1]) if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end return n",
        1,
        f"limit:{name}:{identity}:{now // 60}",
        seconds,
    )
    if count > maximum:
        raise HTTPException(
            429,
            {"code": "RATE_LIMIT", "message": "Retry in the next window."},
            headers={"Retry-After": str(seconds)},
        )


def ip(request):
    return request.client.host if request.client else "unknown"


async def auth(request: Request, cred=Depends(bearer)) -> Actor:
    if not cred:
        fail(401, "UNAUTHORIZED", "A bearer token is required.")
    try:
        claims = jwt.decode(
            cred.credentials, KEY, algorithms=["HS256"], options={"require": ["sub", "role", "exp"]}
        )
        actor = Actor(id=claims["sub"], role=claims["role"], exp=claims["exp"])
    except (jwt.InvalidTokenError, ValueError):
        fail(401, "UNAUTHORIZED", "Invalid or expired token.")
    name = request.scope["route"].name
    await limit(
        name, actor.id, {"ask": 30, "create_order": 120, "update_location": 120}.get(name, 600)
    )
    return actor


register_routes(auth)


class Login(BaseModel):
    login: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=10, max_length=128)


class Refresh(BaseModel):
    refresh_token: str = Field(min_length=32, max_length=200)


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


async def issue(c, row):
    refresh = secrets.token_urlsafe(48)
    await query(
        c,
        "INSERT INTO refresh_tokens VALUES(:d,:u,now()+interval '7 days')",
        d=digest(refresh),
        u=row["id"],
    )
    return {
        "id": row["id"],
        "role": row["role"],
        "access_token": token(row["id"], row["role"]),
        "refresh_token": refresh,
        "token_type": "bearer",
    }


@router.post("/auth/register", status_code=201)
async def register(body: Login, request: Request):
    """Self-registration creates a customer only."""
    await limit("signup", ip(request), 10)
    hashed = await asyncio.to_thread(hasher.hash, body.password)
    async with engine.begin() as c:
        row = await one(
            c,
            "INSERT INTO users(role,login,password) VALUES('customer',:l,:p) ON CONFLICT DO NOTHING RETURNING *",
            l=body.login,
            p=hashed,
        )
        if not row:
            fail(409, "LOGIN_TAKEN", "Choose a different login.")
        return await issue(c, row)


@router.post("/auth/login")
async def login(body: Login, request: Request):
    await limit("login", ip(request), 20)
    async with engine.begin() as c:
        row = await one(c, "SELECT * FROM users WHERE login=:l", l=body.login)
        try:
            if not row or not await asyncio.to_thread(
                hasher.verify, row["password"], body.password
            ):
                raise VerificationError()
        except VerificationError:
            fail(401, "LOGIN_FAILED", "Invalid login or password.")
        return await issue(c, row)


@router.post("/auth/refresh")
async def refresh(body: Refresh, request: Request):
    await limit("refresh", ip(request), 60)
    async with engine.begin() as c:
        row = await one(
            c,
            "WITH t AS (DELETE FROM refresh_tokens WHERE digest=:d AND expires>now() RETURNING owner) SELECT * FROM users JOIN t ON users.id=t.owner",
            d=digest(body.refresh_token),
        )
        if not row:
            fail(401, "EXPIRED", "Refresh token invalid or already used.")
        return await issue(c, row)


@router.get("/auth/me")
async def me(user=Depends(auth)):
    return user


class Actors(BaseModel):
    riders: int = Field(ge=0, le=1000)
    restaurants: int = Field(ge=0, le=500)
    customers: int = Field(ge=0, le=2000)
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10)


if EVAL:

    @router.post("/eval/actors", tags=["Evaluation"])
    async def actors(body: Actors, request: Request):
        await limit("actors", ip(request), 60)
        response = {}
        rows = []
        pipe = cache.pipeline(transaction=False)
        for role in ("rider", "restaurant", "customer"):
            group = []
            for _ in range(getattr(body, role + "s")):
                uid = uuid4()
                point = Point(
                    lat=max(-85.05, min(85.05, body.near.lat + random.uniform(-0.006, 0.006))),
                    lng=(body.near.lng + random.uniform(-0.006, 0.006) + 180) % 360 - 180,
                )
                item = {"id": uid, "token": token(uid, role)}
                if role == "rider":
                    item["capacity"] = body.rider_capacity
                    ping_command(pipe, uid, point)
                rows.append(
                    {"id": uid, "role": role, "cap": item.get("capacity", 1), **point.model_dump()}
                )
                group.append(item)
            response[role + "s"] = group
        async with engine.begin() as c:
            if rows:
                await c.execute(
                    text(
                        "INSERT INTO users(id,role,lat,lng,capacity) VALUES(:id,:role,:lat,:lng,:cap)"
                    ),
                    rows,
                )
        await pipe.execute()
        return response
