# Deploying the API

Use one Python 3.12 image built from the Dockerfile and three long-running process types. Provide a private PostgreSQL 16 database and standalone Redis 7. Keep Redis eviction disabled for broker keys. Run only one scheduler. Configure HTTPS, disable response buffering on SSE routes and keep the proxy read timeout above the ten-second heartbeat interval.

| Process | Command |
|---|---|
| Release migration | `alembic upgrade head` |
| Web | `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}` |
| Worker | `celery -A app.worker:celery worker --concurrency=2 -l INFO` |
| Scheduler | `celery -A app.worker:celery beat -s /tmp/celerybeat -l INFO` |

Use the same environment variables for all processes. Set DATABASE_URL to the asyncpg PostgreSQL URL, REDIS_URL to the application Redis URL, CELERY_BROKER_URL to a separate Redis database or instance, JWT_SECRET_KEY to a random secret, and PAYMENT_WEBHOOK_SECRET to the provider key. Use the host's secret store. Specify CORS_ORIGINS as a comma-separated allowlist if needed. To enable model-directed support set OPENAI_API_KEY and OPENAI_MODEL. Only the question text is passed to the model. Users may put private data into their question.

For the assessment only, use ENABLE_EVAL_ENDPOINTS=true and PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test. Keep the standard expiry and heartbeat settings. Configure the public base URL to forward /api, /docs and /openapi.json without path rewriting. Restrict /metrics to internal monitoring. Check /health/live for liveness and /health/ready for access to PostgreSQL, Redis and a recent worker heartbeat.

### Provisioning trusted roles

Run these commands on a private terminal. Each prompts for a password. A restaurant needs its pickup coordinates. Riders must ping to enter the available pool.

```sh
docker compose exec api python -m scripts.seed admin operator
docker compose exec api python -m scripts.seed restaurant kitchen --lat 28.6139 --lng 77.209
docker compose exec api python -m scripts.seed rider driver --capacity 2
```

### Run without containers

Use an empty PostgreSQL database and Redis 6.2 or later. Create a virtual environment and install requirements-dev.txt. Generate .env once and replace the example URLs with the local connection strings. Run the release migration and start the three processes from the repository root in separate terminals. Use the solo worker pool on Windows if prefork is unavailable. Run `python -m pytest -q` with the API in evaluation mode.

The default application limit is 600 authenticated requests per actor and route per minute. The order and location endpoints allow 120 each and support allows 30. Override a policy with RATE_LIMIT_ followed by its upper-case handler name, for example RATE_LIMIT_UPDATE_LOCATION=180. Configure trusted forwarding proxies before relying on source IP for unauthenticated routes.
