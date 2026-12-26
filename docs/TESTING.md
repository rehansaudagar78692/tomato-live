# Local test report

The application ran directly with Python 3.12, Uvicorn, PostgreSQL 16.2, Redis 6.2.14, Celery and Beat. The second run started with an empty database, used two Celery prefork processes and finished before the automated tests inserted their own data. The Docker image and hosted deployments were not run in the development environment.

| Measurement | Solo worker | Two worker processes |
|---|---:|---:|
| Paid, assigned and delivered orders | 300 | 300 |
| Riders and slots per rider | 100 × 2 | 100 × 2 |
| GPS pings | 2,400 | 2,400 |
| Ignored offers that expired and were reassigned | 5 | 5 |
| HTTP responses counted by the simulator | 12,042 | 14,880 |
| Failed HTTP requests | 0 | 0 |
| Duplicate assignments or capacity violations | 0 | 0 |
| READY to acceptance, median | 0.701 s | 0.898 s |
| READY to acceptance, p95 | 1.279 s | 1.369 s |
| READY to acceptance, p99 | 30.776 s | 31.049 s |
| HTTP duration, p95 | 21.083 ms | 26.400 ms |

The clean database audit found a peak of two simultaneous orders per rider. The first offer was created within 0.470 seconds for 95% of orders and within 0.542 seconds for all orders. Acceptance includes rider polling and the deliberate 30-second timeouts. Five GPS samples were observed over SSE. This small sample measures the age of the point at receipt, which may include time before assignment. It is insufficient to characterize general streaming latency.

[Two-process HTTP report](benchmark-prefork.json) · [Two-process SQL checks](audit-prefork.txt) · [First HTTP report](benchmark.json) · [First database checks](audit.txt)

The earlier audit includes a single completed delivery and seven cancellations from preliminary tests. Use the two-process audit to inspect just the 300 simulated orders.

## Reproduce

Run the commands in the README against an isolated database. The 120-second workload schedules orders across the first 59% of the time window to allow timeouts to be observed. It uses fast simulated pickup and delivery, approximately one-second offer polling, and one GPS update every five seconds. Sleeping clients complete their last one-second interval before exiting. The final consistency pass fetches each order. Request counts include verification and actor creation and exclude streaming requests. The HTTP throughput field is approximate.

From Bash at the project root, use the following command to inspect the database.

```sh
docker compose exec -T db psql -U tomato -d tomato -v ON_ERROR_STOP=1 < scripts/audit.sql
```

The automated suite passed 11 tests including duplicate concurrent creation, forged and repeated payments, competing acceptances, cancellation races, simulated stale GPS, expiry during a lock wait, reassignment, rate limiting, customer isolation, streaming movement, route compatibility, admin classification, login and token rotation. A mocked provider response tests the model tool allowlist and outage fallback. No paid model call was made.

The numbers describe local synthetic traffic. Public internet latency, a routing provider, long-running traffic, and service failovers require independent tests.
