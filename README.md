# Tomato Live

A FastAPI backend for ordering food, verifying a payment, assigning a nearby rider and following a delivery over SSE. The API and background processes share a Python package. PostgreSQL owns orders, reservations and the durable queue. Redis GEO indexes fresh rider coordinates. Redis Streams wake up subscribers.

## Run on your laptop

Install Python 3.12 and Docker with Compose v2. Open a terminal in the extracted directory. On Windows, use PowerShell with Docker Desktop running Linux containers. Use `py -3.12` in place of `python` if needed.

```sh
python scripts/configure.py --eval
docker compose up --build -d --wait
docker compose ps
```

The first command runs once. It generates a private .env with random local credentials and enables the assessment hook. The migration container should exit successfully. The API waits for a worker heartbeat before reporting readiness.

- [Swagger UI](http://localhost:8000/docs) and [OpenAPI JSON](http://localhost:8000/openapi.json)
- [ReDoc](http://localhost:8000/redoc) and [Readiness](http://localhost:8000/health/ready)
- [Step-by-step API example](docs/API.md) and [Postman collection](docs/Tomato.postman_collection.json)

Use a separate evaluation instance. Anyone who can reach the enabled actor hook can mint test accounts. The evaluation signing key is public by design. For a private environment run the configuration script without `--eval` on a fresh checkout. Do not expose the evaluation instance to real customers.

### Test and simulate

Start with an empty evaluation database. Run one simulation at a time so the nearest riders all belong to the same run. The simulator pings every five seconds. Allow old riders to go offline for 60 seconds between simulations, or use a new Compose project with isolated volumes.

```sh
docker compose run --rm --build tests
docker compose exec api python scripts/simulator.py --orders 200 --customers 200 --riders 100 --duration 120 --output /tmp/run.json
docker compose cp api:/tmp/run.json ./report.json
```

For the scored workload, replace the simulator command with the following command.

```sh
docker compose exec api python scripts/simulator.py --orders 300 --customers 300 --restaurants 10 --riders 100 --duration 120 --output /tmp/run.json
```

Stop the services with `docker compose down`. The data volumes persist. For logs use `docker compose logs -f api worker beat`.

## Order lifecycle

| Current stage | Allowed action | Actor |
|---|---|---|
| PLACED | Confirm exact total with a signed webhook | Payment provider |
| PLACED and paid | ACCEPTED | Owning restaurant |
| ACCEPTED | READY, create queue job | Owning restaurant |
| READY | Accept the pending offer while fresh | Offered rider |
| READY and assigned | PICKED_UP | Assigned rider |
| PICKED_UP | DELIVERED, release slot | Assigned rider |
| PLACED | CANCELLED | Customer, restaurant or admin |
| ACCEPTED or READY | CANCELLED, close reservations and job | Restaurant or admin |

A payment changes payment_status to PAID. The restaurant still explicitly accepts. Assignment leaves the kitchen status at READY. There is no cancellation after pickup. Terminal orders retain historical rider IDs.

## Design and evidence

- [Architecture and data model](docs/ARCHITECTURE.md)
- [Transactions and failure cases](docs/CONCURRENCY.md)
- [Local test results and methodology](docs/TESTING.md)
- [Deployment and role provisioning](docs/DEPLOYMENT.md)
- [Interview walkthrough](docs/WALKTHROUGH.md)

### Decisions and limits

- Money uses integer paise. The mock checkout multiplies supplied unit prices by quantities. A real storefront needs an authoritative catalogue, refunds and reconciliation before accepting real payments.
- Geography uses Redis GEO alone. No PostGIS extension or external mapping account is required. Geographic coordinates follow Redis latitude limits. ETA is a distance estimate and has no traffic feed.
- With two slots, dispatch checks feasible pickup and drop sequences and limits detours. Larger capacities retain the same slot guarantees and estimate each delivery separately. The simulator accelerates deliveries and does not drive an actual road network.
- The optional model selects tools. Without OPENAI_API_KEY, local question rules invoke the same read-only functions. Answers are formatted from returned data. Ops delay statistics cover the latest support assessment per queried order.
- This is an assessment implementation. Protect metrics, set data retention rules, configure backups and add a proper monitoring and incident response setup before a public production rollout.

## Live demo

- App: https://tomato-live-production-2ea1b8af.up.railway.app
- API docs: https://tomato-live-production-2ea1b8af.up.railway.app/docs
