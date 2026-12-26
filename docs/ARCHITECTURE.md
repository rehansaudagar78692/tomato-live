# System design

```mermaid
flowchart TD
  A[Customer and restaurant] --> F[FastAPI]
  B[Rider] --> F
  C[Payment provider] --> F
  F --> P[(PostgreSQL)]
  F --> G[(Redis GEO and heartbeats)]
  T[Celery Beat] --> Q[Redis broker]
  Q --> W[Celery worker]
  W --> P
  W --> G
  W --> S[Redis Streams]
  F --> S
  S --> E[SSE gateway]
  E --> A
```

FastAPI validates role and ownership. SQLAlchemy Core issues parameterized SQL through asyncpg. Alembic creates the schema. Each API or Celery process has a separate database pool. Redis database 0 holds application keys and database 1 carries Celery messages by default.

## Relationships

```mermaid
erDiagram
    USERS ||--o{ ORDERS : owns
    USERS ||--o{ OFFERS : receives
    ORDERS ||--o{ OFFERS : attempts
    ORDERS ||--o| PAYMENTS : settles
    ORDERS ||--o| JOBS : schedules
    ORDERS ||--|{ HISTORY : records
    ORDERS ||--o| DELAYS : classifies
    USERS ||--o{ IDEMPOTENCY_KEYS : retries
    USERS ||--o{ REFRESH_TOKENS : rotates
    USERS ||--o| LOCATIONS : snapshots
```

Users carry one role. Customer, restaurant and rider foreign keys reference that table. An order stores an immutable JSONB snapshot of line items. An accepted offer is the active assignment. Its slot remains reserved through pickup. A completed or cancelled offer keeps the audit record.

## Event path

A status write appends to history in the same transaction. Every 400 ms a worker claims unsent rows, publishes stream notifications and marks them sent. A crash between publishing and marking can duplicate a notification. Status replay reads history after the last sent sequence to remove duplicates.

GPS updates run an atomic Redis script. It rejects old samples, smooths speed, writes a point with a 60-second TTL, maintains the spatial index and freshness score, and appends to a bounded movement stream. Every 15 seconds a worker prunes stale members and batches location snapshots into PostgreSQL. Database writes on location ingestion do not scale with every individual ping.

The SSE handler blocks in XREAD between events. It holds no SQL connection during that wait. It reads the latest location and a consistent snapshot of the order when woken. Older GPS samples are coalesced. Status history is replayable. A silent connection receives a heartbeat comment every ten seconds.

## Dispatch policy

The worker receives periodic queue messages and claims due PostgreSQL jobs oldest-ready first. Six coroutines can claim distinct orders per batch. The initial radius is 3 km, expanding to 15 km. A 0.02-degree grid compares outstanding orders to locally available slots. A shortage or a wait over 30 seconds expands the radius early. The search still prefers the nearest eligible untried rider. Recently attempted riders move behind other candidates.

For a two-order route, enumerate at most 24 permutations, excluding drops before pickup. Choose the shortest remaining route and compare both predicted arrivals with solo journeys. Default limits are 1,800 metres of detour and 420 seconds of additional travel. The ETA uses Haversine distance times 1.25, speed bounded between 3 and 12 metres per second, and a minute per outstanding pickup. Missing current GPS yields a null estimate.
