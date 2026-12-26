import os

from dotenv import load_dotenv
from fastapi import HTTPException
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

load_dotenv()
env = os.environ.get


def flag(key, default="true"):
    return env(key, default).lower() in ("true", "1", "yes")


DATABASE = (
    os.environ["DATABASE_URL"]
    .replace("postgresql://", "postgresql+asyncpg://", 1)
    .replace("postgres://", "postgresql+asyncpg://", 1)
)
CACHE = os.environ["REDIS_URL"]
engine = create_async_engine(
    DATABASE,
    pool_pre_ping=True,
    hide_parameters=True,
    pool_size=10,
    max_overflow=10,
    pool_timeout=5,
    connect_args={"command_timeout": 10},
)
cache = Redis.from_url(CACHE, decode_responses=True, socket_connect_timeout=2, socket_timeout=20)
OFFLINE = int(env("RIDER_OFFLINE_SECONDS", "60"))
TIMEOUT = int(env("OFFER_TIMEOUT_SECONDS", "30"))
EVAL = flag("ENABLE_EVAL_ENDPOINTS", "false")


async def query(c: AsyncConnection, sql: str, **params):
    return (await c.execute(text(sql), params)).mappings()


async def one(c, sql, **params):
    return (await query(c, sql, **params)).first()


def fail(status: int, code: str, message: str):
    raise HTTPException(status, {"code": code, "message": message})


async def record(c, oid, kind="order_status"):
    await query(
        c,
        "INSERT INTO history(order_id,kind,status) SELECT id,:kind,status FROM orders WHERE id=:oid",
        oid=oid,
        kind=kind,
    )
