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

## Data model

| Table | Main columns | Guarantees |
| --- | --- | --- |
| users | role, login, password hash, lat, lng, capacity | role and capacity checks |
| orders | customer_id, restaurant_id, rider_id, status, paid, total, items | unpaid orders cannot advance; pickup and delivery need a rider |
| offers | order_id, rider_id, slot, state, expires_at | one live offer per order; one live offer per rider slot; slot cannot exceed capacity |
| payments | event_id, order_id, amount | unique event and one payment per order |
| idempotency_keys | owner, key, digest, response | one result per owner and key |
| jobs | order_id, due, attempt | one dispatch job per order |
| history | seq, order_id, kind, status, sent | ordered status events |
| locations | rider_id, point | latest snapshot per rider |
| delays, refresh_tokens | reason; token digest and expiry | one delay reason per order |

## Trade-offs

| Choice | Why | Cost |
| --- | --- | --- |
| PostgreSQL row locks and partial unique indexes for assignment, instead of Redis locks | Assignment and capacity are enforced in the same transaction as the data | Dispatch throughput is bounded by the database |
| Dispatch jobs stored in PostgreSQL, woken by Celery Beat | A job commits together with the READY status and survives a lost queue message | Polling while idle and up to about half a second of added delay |
| Rider positions in Redis, snapshotted to PostgreSQL every 15 seconds | Frequent pings do not each write to the database | Recent positions are lost if Redis fails, until riders ping again |
| SSE instead of WebSocket | Tracking only flows from server to client | Browsers must use fetch to send the bearer token |
| Haversine distance with a road factor | No external routing service | ETA ignores roads and traffic |
| Support answers built from fixed sentences over tool results; a model only selects tools | Order status cannot be invented | Answers are less natural |

## Known limitations

- Item prices come from the order request; there is no restaurant menu.
- A delay reason is recorded only when a customer asks support about the order.
- The support feature has not been tested against a live model.
