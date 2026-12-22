# fastapi-ecommerce-api

[![CI](https://github.com/darimanner/fastapi-ecommerce-api/actions/workflows/ci.yml/badge.svg)](https://github.com/darimanner/fastapi-ecommerce-api/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A production-grade e-commerce REST API built with FastAPI, SQLAlchemy and PostgreSQL. It is a reference implementation: the focus is on the parts that are easy to get wrong in real shops, such as transactional checkout, stock that never oversells under concurrency, consistent error responses and observability.

## Features

v1 is complete:

- Catalog: category tree with cycle and depth checks, brands, products with variants (SKU, price, stock, options), a public listing with filters, keyset pages and totals from a Redis count cache
- Accounts: registration, login, refresh token rotation, `/users/me`, and role-based permissions on the admin write routes; the first admin is created with `make admin`
- Cart: one cart per customer with a soft stock check; lines show the current price and an `available` flag
- Checkout: `POST /api/v1/orders` turns the cart into an order and reserves stock in one transaction with a conditional update, so the last unit is sold once; orders are listed with keyset pages and are visible only to their owner
- Order status changes: a state machine (pending, paid, shipped, delivered, cancelled) where each change is one compare-and-set `UPDATE`, so racing changes have exactly one winner; a customer cancels their own pending order and the stock returns in the same transaction; admins list all orders and move them along the graph with `PATCH /api/v1/admin/orders/{id}`
- Reservation expiry: a Taskiq scheduler fires a sweep every minute that cancels pending orders past their `expires_at` and returns the stock, one transaction per order, safe against racing payments and cancels; run it with `make worker` and `make scheduler`
- Rate limiting: a sliding window counter in Redis, a global per-IP limit on `/api/` and stricter limits on login and registration; the global limit fails open and the auth limits fail closed when Redis is down
- Observability: JSON logs with a request id and trace ids and masked secrets, Prometheus metrics at `/metrics` (requests by route template, database pool, orders, stock reservation failures), and OpenTelemetry traces and logs over OTLP from the API and the worker when `TELEMETRY__ENDPOINT` is set; a local stack (collector, Tempo, Loki, Prometheus, Grafana) with one dashboard runs under the compose profile `observability`
- Compression: responses of 1000 bytes and more are compressed with zstd, brotli or gzip, whichever the client accepts first in that order

## Live demo

**[Open the demo](https://fastapi-ecommerce-api-nq6o.onrender.com/docs)** (Swagger UI). It runs on free hosting ([`render.yaml`](render.yaml)):

- `POST /api/v1/demo/accounts` with `{"role": "admin"}` or `{"role": "customer"}` returns a throwaway account with a random password. Log in at `POST /api/v1/auth/login` and authorize with the access token.
- All data is wiped and the catalog is seeded again at minute 10 of every hour, so break whatever you like. Other visitors can see what you enter: do not use real personal data.
- The service sleeps when idle, and the first request after that takes about a minute.
- The background worker does not run there, so unpaid orders are not cancelled after 15 minutes.

Setup: [Deployment](docs/architecture/deployment.md#live-demo).

## Stack

| Area | Tools |
| --- | --- |
| API | FastAPI, Pydantic v2; Typer (management CLI) |
| Database | PostgreSQL, SQLAlchemy 2 (async, asyncpg), Alembic |
| Background jobs and cache | Redis (count cache, refresh tokens, Taskiq broker); Taskiq (worker and scheduler) |
| Observability | structlog, prometheus-client, OpenTelemetry (OTLP/HTTP); collector, Tempo, Loki, Prometheus, Grafana (compose profile) |
| Tooling | uv, ruff, mypy (strict), pytest, testcontainers, Docker |

## Architecture

A modular monolith with a layered flow: router, service, repository, Unit of Work. See [docs/architecture.md](docs/architecture.md) and the [architecture decision records](docs/adr/README.md).

```mermaid
flowchart LR
    client(["Client"]) --> api
    subgraph api["API process"]
        mw["Middleware: rate limit, metrics"] --> router["Router"] --> service["Service"] --> uow["Unit of Work and repositories"]
    end
    uow --> pg[("PostgreSQL")]
    api -.-> |"rate limit, tokens, count cache"| redis[("Redis")]
    scheduler["Taskiq scheduler"] --> redis
    redis --> worker["Taskiq worker"]
    worker -- "expiry sweep" --> pg
    api -.-> |"OTLP"| obs["Collector, Tempo, Loki, Grafana"]
    worker -.-> |"OTLP"| obs
    prom["Prometheus"] -.-> |"scrapes /metrics"| api
```

## Requirements

- Python 3.14
- [uv](https://docs.astral.sh/uv/)
- Docker
- make

## Setup

```bash
make install
cp .env.example .env
make up
make migrate
make seed
make admin email=admin@example.com
make run
```

Then open http://127.0.0.1:8000/docs (Swagger UI): the catalog is public, so `GET /api/v1/products` works right away. To use the write routes, log in with the admin you created at `POST /api/v1/auth/login` and authorize with the access token.

`make install` sets up the git hooks, so run it inside a git repository. `make seed` creates a demo catalog (4 brands, 6 categories, 24 products with 60 variants) and no users; run it once on an empty database. `make admin` creates the first admin (write routes need an admin token); it asks for the password, or reads `ADMIN_PASSWORD`.

## Make targets

| Target | What it runs |
| --- | --- |
| `make install` | `uv sync` and `pre-commit install`: dependencies and git hooks |
| `make up` | `docker compose up -d --wait`: starts PostgreSQL and Redis and waits until they are healthy |
| `make obs-up` | `docker compose --profile observability up -d --wait`: starts the observability stack and waits until Prometheus and Grafana are healthy |
| `make obs-down` | removes the five stack containers and their data; PostgreSQL and Redis keep running |
| `make pgbouncer-up` | optional: starts PgBouncer next to PostgreSQL on port 6432; the app uses it through `DATABASE__URL`, see [Database](docs/architecture/database.md#behind-pgbouncer-optional) |
| `make pgbouncer-down` | removes only PgBouncer |
| `make down` | `docker compose --profile "*" down`: removes every container, the stack included; the PostgreSQL data volume stays |
| `make migrate` | `alembic upgrade head`: applies all migrations |
| `make revision m="..."` | `alembic revision --autogenerate`: new migration from model changes |
| `make admin email=...` | `python -m ecommerce.cli create-admin`: creates a user with the admin role |
| `make seed` | `python -m ecommerce.cli seed`: creates a demo catalog, no users; once, on an empty database |
| `make run` | `fastapi dev`: dev server with reload on http://127.0.0.1:8000 |
| `make worker` | `taskiq worker`: runs the background tasks (the expiry sweep); needs Redis |
| `make scheduler` | `taskiq scheduler`: fires the sweep every minute; run exactly one |
| `make test` | `pytest --cov`: tests on throwaway PostgreSQL and Redis containers, fails below 85% coverage |
| `make check` | `pre-commit run --all-files`: ruff, mypy, lock check, file hygiene |
| `make audit` | `pip-audit` over the locked runtime dependencies |

## Run

```bash
make run
```

Health checks are served at http://127.0.0.1:8000/health/live and http://127.0.0.1:8000/health/ready (pings the database). Prometheus metrics are at http://127.0.0.1:8000/metrics; it is unauthenticated, so block it at the proxy in a deployment. Set `TELEMETRY__ENDPOINT` (an OTLP/HTTP base URL such as `http://localhost:4318`) to export traces and logs, see [Observability](docs/architecture/observability.md).

## Observability

```bash
make up && make migrate
make obs-up                                         # collector, Tempo, Loki, Prometheus, Grafana
TELEMETRY__ENDPOINT=http://localhost:4318 make run
```

Grafana at http://127.0.0.1:3000 (no login; `http://localhost:3000` redirects there) has the dashboard "E-commerce API": traffic, latency, errors, orders, resources, logs and slow traces. From a log line you open its trace, and from a trace its log lines. Prometheus is at http://127.0.0.1:9090. These are the default ports; when one is busy, set `GRAFANA_PORT`, `PROMETHEUS_PORT`, `OTLP_PORT`, `POSTGRES_PORT` or `REDIS_PORT` (and `APP_PORT` for the dev server, also on the make command line), see [Ports](docs/architecture/deployment.md#ports). `TELEMETRY__TRACE_SAMPLE_RATIO` (default `1.0`) keeps that share of traces; logs and metrics are not sampled, see [Sampling](docs/architecture/observability.md#sampling). `make up` alone still starts only PostgreSQL and Redis, and `make obs-down` removes only the stack. `make host-metrics-up` adds node-exporter and cAdvisor and a second dashboard, "Host" (CPU, memory, disk and load, and CPU, memory and network per container); on Docker Desktop and OrbStack it shows the Linux VM, and `make host-metrics-down` removes only the two exporters, see [Host metrics](docs/architecture/observability.md#host-metrics).

The stack is for local development: all ports are bound to `127.0.0.1`, there are no volumes (data is dropped when the containers are removed), and Grafana is anonymous Admin. On Linux (run on Docker Engine 29.1.3) the dev server on loopback is not reachable from the Prometheus container: use `make run BIND_HOST=172.17.0.1` (the `docker0` address, the safer option in the test: a request from the Mac hosting the VM to the VM's network address on that port was refused; reaching `172.17.0.1` through a static route was not checked) or `BIND_HOST=0.0.0.0`, which exposes the dev server and `/metrics` to the local network. Docker Desktop for Mac was not run. Details and the firewall rule: [Deployment](docs/architecture/deployment.md#docker-compose).

## Checks

The tests start PostgreSQL and Redis in containers, so Docker must be running. They build the schema with the migrations and fail if the models have changes no migration covers.

```bash
make check   # pre-commit hooks: ruff, mypy, lock check
make test
make audit   # known vulnerabilities in the locked runtime dependencies
```

CI runs all three on every pull request, and `make test` fails below 85% coverage.

## Migrations

Import new model modules in `migrations/env.py`, then:

```bash
make revision m="add items"
make migrate
```

New revision files are formatted with ruff automatically.

## Docker image

```bash
docker build -t fastapi-ecommerce-api .
docker run --rm -e DATABASE__URL=... -e REDIS__URL=... -e AUTH__SECRET_KEY=... fastapi-ecommerce-api alembic upgrade head
docker run -p 8000:8000 -e DATABASE__URL=... -e REDIS__URL=... -e AUTH__SECRET_KEY=... fastapi-ecommerce-api
```

Settings are loaded in full, also by `alembic upgrade head`, and `.dockerignore` excludes `.env`, so all three variables must be passed.

The image runs as a non-root user and does not migrate on startup (only the demo entry point does): run migrations as a separate deploy step.

Create the first admin in a container:

```bash
docker run --rm -it -e DATABASE__URL=... -e REDIS__URL=... -e AUTH__SECRET_KEY=... fastapi-ecommerce-api python -m ecommerce.cli create-admin admin@example.com
```

`-it` is needed for the password prompt. Alternatively pass `-e ADMIN_PASSWORD` without a value: Docker takes it from your environment, so the password is not typed in the command.

## Template updates

Generated from [fastapi-service-template](https://github.com/darimanner/fastapi-service-template). Pull template changes with:

```bash
uvx copier update
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
