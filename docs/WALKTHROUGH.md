# Walkthrough in five minutes

**What happens when food is ready?** Show app/orders.py. The owner must be the restaurant, payment must be confirmed and the previous state must be ACCEPTED. The transaction stores READY, a history row and a due job. No rider search runs on the request thread.

**Why a queue?** Show app/worker.py. A periodic Celery task claims work from a durable SQL queue. The database records which order requires attention and when. A missing task only costs time up to a later successful tick. Adding dispatch workers increases throughput without making customer requests wait.

**How do two workers avoid the same job?** Show dispatch_one in app/dispatch.py. A worker locks the order with FOR UPDATE SKIP LOCKED. Contenders claim other work. The partial unique index is a second safeguard.

**Why reserve capacity before acceptance?** Each offer promises a slot. The paired capacity foreign key, bounded slot number and unique live slot index ensure the rider can accept every open offer without exceeding capacity. The cost is temporary under-utilization while the system waits for the rider.

**What if acceptance arrives after 30 seconds?** The database decides after locking the order. An expired attempt receives 409 even if the expiry task has not run. The worker closes the old offer and tries the nearest untried rider.

**How does location ingestion scale?** At 100 riders and five-second intervals, the steady rate is 20 pings per second. Each ping makes one atomic Redis script call for the write. A sorted set and a TTL prevent stale matches. A periodic bulk snapshot limits PostgreSQL traffic. The rate limiter adds another Redis round trip.

**How does live tracking survive multiple web replicas?** Each subscriber reads the same Redis Streams independently. A durable sequence makes status replay possible after reconnect. Movement uses the freshest point. No database connection is held while waiting for the next event.

**Why could the ETA be wrong?** The estimate uses straight-line distance, a road multiplier, pickup allowance and smoothed speed. Real roads, traffic and restaurant queues are unknown. A stale GPS reading yields no ETA.

**What if a payment is repeated?** Verify the exact bytes before parsing. A transaction checks the expected amount, locks the order and inserts the unique provider ID. Replays cannot change the order twice. The customer creation key is separate and scoped to the customer.

**How is support grounded?** The server checks the authenticated owner before tool selection. The optional model supplies only tool names. Server code chooses the order, executes the functions and formats factual statements. Delays use observed timers, offers, rider freshness and outstanding demand. Unknown causes remain unknown.

**What changes at much higher traffic?** Measure peak active riders and concurrent SSE connections independently of daily orders. Partition searches geographically, cache short-lived supply summaries per zone, cap candidate batches, keep enough database connections for the worker pool, partition history by time and benchmark reconnect storms. A million daily orders average about 11.6 orders per second. Peak traffic and retry bursts determine the required headroom.
