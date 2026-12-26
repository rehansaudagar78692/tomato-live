import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Histogram, generate_latest
from starlette.exceptions import HTTPException

from . import auth, dispatch, locations, orders, support, tracking
from .core import OFFLINE, cache, engine, env, one


@asynccontextmanager
async def lifespan(app):
    yield
    await cache.aclose()
    await engine.dispose()


app = FastAPI(
    title="Tomato Live",
    version="1.0.0",
    lifespan=lifespan,
    description="Order totals are integer paise. Authenticate with a bearer token. Use the SSE endpoint for delivery updates.",
    responses={
        401: {"description": "Missing or invalid credentials"},
        403: {"description": "Access denied"},
        409: {"description": "Invalid transition, duplicate request or closed offer"},
        422: {
            "description": "Invalid request",
            "content": {
                "application/json": {
                    "example": {
                        "error": {
                            "code": "VALIDATION_ERROR",
                            "message": "Check the request fields.",
                            "details": [{"field": ["body", "items"], "message": "Field required"}],
                            "request_id": "54cd928f-ca09-4058-a89c-ccb66950d704",
                        }
                    }
                }
            },
        },
        429: {"description": "Rate limited. Wait for Retry-After."},
    },
)
for module in (auth, locations, orders, dispatch, tracking, support):
    app.include_router(module.router)
if env("CORS_ORIGINS"):
    app.add_middleware(
        CORSMiddleware,
        allow_origins=os.environ["CORS_ORIGINS"].split(","),
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )


def error(request, status, code, message, details=None, headers=None):
    return JSONResponse(
        {
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
                "request_id": request.state.rid,
            }
        },
        status_code=status,
        headers=headers,
    )


@app.exception_handler(HTTPException)
async def http_error(request, e):
    d = e.detail if isinstance(e.detail, dict) else {"code": "HTTP_ERROR", "message": str(e.detail)}
    return error(request, e.status_code, **d, headers=e.headers)


@app.exception_handler(RequestValidationError)
async def invalid(request, e):
    return error(
        request,
        422,
        "VALIDATION_ERROR",
        "Check the request fields.",
        [{"field": v["loc"], "message": v["msg"]} for v in e.errors()],
    )


latency = Histogram("tomato_response_seconds", "Time to response headers", ["route"])


@app.middleware("http")
async def trace(request: Request, call_next):
    request.state.rid = str(uuid.uuid4())
    t = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        logging.exception("Request failed %s", request.state.rid)
        response = error(request, 500, "INTERNAL_ERROR", "Request could not be completed.")
    name = getattr(request.scope.get("route"), "name", "unknown")
    latency.labels(name).observe(time.monotonic() - t)
    response.headers["X-Request-ID"] = request.state.rid
    logging.getLogger("uvicorn.error").info(
        json.dumps({"request_id": request.state.rid, "route": name, "status": response.status_code})
    )
    return response


@app.get("/", include_in_schema=False)
async def home():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/health/live")
async def live():
    return {"status": "live"}


@app.get("/health")
@app.get("/health/ready")
async def ready():
    try:
        async with engine.connect() as c:
            await one(c, "SELECT 1 FROM jobs LIMIT 1")
        worker = bool(await cache.get("worker"))
    except Exception:
        return JSONResponse({"status": "unavailable"}, 503)
    return JSONResponse({"database": True, "redis": True, "worker": worker}, 200 if worker else 503)


@app.get("/metrics", include_in_schema=False)
async def metrics():
    async with engine.connect() as c:
        row = await one(
            c,
            """SELECT (SELECT count(*) FROM jobs) AS backlog,
        (SELECT count(*) FROM offers WHERE state='EXPIRED') AS expired,
        (SELECT coalesce(avg(extract(epoch from assigned_at-ready_at)),0) FROM orders WHERE ready_at>now()-interval '1 hour') AS assignment_seconds""",
        )
    values = {
        **row,
        "online": await cache.zcount("seen", time.time() - OFFLINE, "+inf"),
        "worker": int(bool(await cache.get("worker"))),
    }
    return Response(
        generate_latest() + "".join(f"tomato_{k} {v}\n" for k, v in values.items()).encode(),
        media_type=CONTENT_TYPE_LATEST,
    )
