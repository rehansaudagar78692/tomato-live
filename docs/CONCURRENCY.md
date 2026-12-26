# Why a rider cannot be overbooked

The database allocates one numbered slot to every pending or accepted offer. A foreign key ties the copied capacity to the actual rider. A check bounds the slot between 1 and that capacity. Two partial unique indexes enforce the following invariants.

1. Only one PENDING or ACCEPTED row can exist for an order.
2. Only one PENDING or ACCEPTED row can exist for a rider and slot.

An offer reserves capacity immediately. Acceptance changes the existing row in place. Expiry, rejection, cancellation and delivery remove it from the live indexes. No separate counter needs repair after a retry.

```mermaid
sequenceDiagram
    participant API
    participant PG as PostgreSQL
    participant W as Worker
    participant R as Rider
    API->>PG: Commit READY, history and job
    W->>PG: Claim due order with SKIP LOCKED
    W->>W: Rank fresh candidates from Redis
    W->>PG: Lock rider, recheck slots, insert offer
    W->>PG: Schedule job for offer deadline
    R->>API: Accept offer
    API->>PG: Lock order and check database clock
    alt Pending and on time
        API->>PG: Accept slot, assign order, remove job
        API-->>R: 200
    else Expired or closed
        API-->>R: 409
        W->>PG: Expire and reoffer if still due
    end
```

All competing mutations lock the order first. A dispatcher skips locked work and locks prospective riders with SKIP LOCKED. The driver that won the race sees pending capacity immediately. No network lock determines correctness. Redis freshness controls eligibility only.

## Timing and failures

- Every READY write and its jobs row commit together. A broker interruption leaves the work visible on the next tick. Beat publishes wake-ups and never owns order state.
- Offer acceptance uses clock_timestamp() after the order lock. The same instant is recorded and compared to expires_at. A request waiting across the boundary fails. The expiry worker may run late without extending the acceptance window.
- A rejected offer advances the job immediately. An unfilled job backs off for one to five seconds. If the database connection closes before commit PostgreSQL rolls back. After commit an additional task finds the updated deadline or no job.
- Duplicate creation serializes on the customer and idempotency key. Compare request digests, then return the stored response or 409. Webhook event ID and payment order ID each have a uniqueness constraint.
- A delayed cache or network can temporarily postpone new offers. Existing reservations remain in PostgreSQL. If Redis loses its data riders must ping again. SSE clients reconnect with their history sequence.
