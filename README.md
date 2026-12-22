<p align="center">
  <img src="docs/assets/banner.svg" width="100%" alt="fastapi-ecommerce-api: catalog, cart and a checkout that never oversells">
</p>

<p align="center">
  <a href="https://fastapi-ecommerce-api-nq6o.onrender.com/docs"><img src="https://img.shields.io/badge/demo-live-brightgreen" alt="Live demo"></a>
  <a href="https://github.com/darimanner/fastapi-ecommerce-api/actions/workflows/ci.yml"><img src="https://github.com/darimanner/fastapi-ecommerce-api/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white" alt="Python 3.14"></a>
  <a href="https://fastapi.tiangolo.com"><img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI"></a>
  <a href="https://www.postgresql.org"><img src="https://img.shields.io/badge/PostgreSQL-18-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL 18"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License: MIT"></a>
</p>

<p align="center">
  <a href="#live-demo">Live demo</a> ·
  <a href="#the-hard-parts">The hard parts</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/architecture.md">Docs</a> ·
  <a href="docs/adr/README.md">Decisions</a>
</p>

**A production-grade e-commerce REST API on FastAPI, SQLAlchemy 2 and PostgreSQL.** It is a reference implementation of the parts that are easy to get wrong in a real shop: transactional checkout, stock under concurrency, consistent errors and observability.

## Live demo

**[Open the demo](https://fastapi-ecommerce-api-nq6o.onrender.com/docs)** (Swagger UI) and be an admin in a minute:

1. Call `POST /api/v1/demo/accounts` with `{"role": "admin"}` or `{"role": "customer"}`. You get a throwaway account with a random password.
2. Log in with it at `POST /api/v1/auth/login` and paste the `access_token` under **Authorize**.
3. Create products as an admin, or fill a cart and check out as a customer.

> [!NOTE]
> Break whatever you like: at minute 10 of every hour all data is wiped and the catalog is seeded again. Other visitors can see what you enter, so do not use real personal data.
>
> It runs on free hosting: the service sleeps when idle, and the first request after that takes about a minute. There is no background worker, so unpaid orders are not cancelled after 15 minutes. [How it is deployed](docs/architecture/deployment.md#live-demo).

## The hard parts

| Problem | What happens here | ADR |
| --- | --- | --- |
| Two buyers, one last unit | A conditional `UPDATE` inside the checkout transaction: the unit is sold once, and a failed checkout reserves nothing | [0007](docs/adr/0007-stock-reservation-conditional-update.md) |
| Payment, cancel and expiry race for one order | Every status change is a compare-and-set, so exactly one wins and the stock returns once | [0008](docs/adr/0008-reservation-expiry-periodic-sweep.md) |
| Totals and deep pages get slow | Keyset pagination without `count(*)`; the listing's total comes from a versioned Redis cache | [0003](docs/adr/0003-pagination-without-count.md) |
| Stolen refresh tokens | Access tokens live 15 minutes, and a refresh token works once: it is consumed atomically | [0006](docs/adr/0006-stateless-access-rotating-refresh.md) |
| Concurrent moves in the category tree | Cycle and depth checks under a lock, so two valid moves cannot make a loop together | [0004](docs/adr/0004-category-tree-adjacency-list.md) |
| Bursts and brute force | A sliding window limiter in Redis; when Redis is down, reads keep working and logins are refused | [0009](docs/adr/0009-custom-sliding-window-rate-limiter.md) |

The order races are covered by [tests](tests/modules/test_orders_concurrency.py) that run real transactions on separate PostgreSQL connections, not mocks.

## Observability

One command starts a local stack (OpenTelemetry Collector, Tempo, Loki, Prometheus, Grafana) with a ready dashboard. A log line links to its trace, and a trace to its log lines.

![Grafana dashboard: requests and responses per second, latency percentiles and p95 by route](docs/assets/dashboard.png)

```bash
make obs-up                                         # Grafana on http://127.0.0.1:3000
TELEMETRY__ENDPOINT=http://localhost:4318 make run
```

On Linux, Prometheus reaches the dev server only with `make run BIND_HOST=172.17.0.1`. That and busy ports are covered in [Deployment](docs/architecture/deployment.md#docker-compose); metrics, sampling and host metrics in [Observability](docs/architecture/observability.md).

## Features

- **Catalog**: category tree, brands, products with variants (SKU, price, stock, options), filters on the public listing
- **Accounts**: registration, login, token rotation, role-based permissions on the admin routes
- **Cart and checkout**: a soft stock check in the cart, stock reserved at checkout, unpaid orders cancelled after 15 minutes
- **Order lifecycle**: pending, paid, shipped, delivered, cancelled; customers cancel their own pending orders, admins move orders along
- **Errors**: RFC 7807 `problem+json`, with database constraint errors mapped to 409 and 422
- **HTTP**: zstd, brotli or gzip compression, a body size limit, trusted hosts, security headers
- **Operations**: JSON logs with request and trace ids and masked secrets, Prometheus metrics, health checks

## Architecture

A modular monolith: one folder per domain, and the same flow in each, from router to service to repository, with the transaction in a Unit of Work.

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

| Area | Tools |
| --- | --- |
| API | FastAPI, Pydantic v2; Typer (management CLI) |
| Database | PostgreSQL, SQLAlchemy 2 (async, asyncpg), Alembic; PgBouncer (optional) |
| Background jobs and cache | Redis, Taskiq (worker and scheduler) |
| Observability | structlog, prometheus-client, OpenTelemetry; Collector, Tempo, Loki, Prometheus, Grafana |
| Tooling | uv, ruff, mypy (strict), pytest, testcontainers, Docker |

The [architecture docs](docs/architecture.md) explain each part, and the [decision records](docs/adr/README.md) say what was rejected and why.

## Quick start

You need Python 3.14, [uv](https://docs.astral.sh/uv/), Docker and make.

```bash
make install                        # dependencies and git hooks
cp .env.example .env
make up                             # PostgreSQL and Redis
make migrate
make seed                           # 24 demo products; once, on an empty database
make admin email=admin@example.com  # asks for a password
make run
```

Open http://127.0.0.1:8000/docs. The catalog is public; for the write routes, log in at `POST /api/v1/auth/login` and authorize with the access token. Unpaid orders expire only while `make worker` and `make scheduler` are running.

<details>
<summary><b>All make targets</b></summary>

| Target | What it runs |
| --- | --- |
| `make install` | `uv sync` and `pre-commit install`: dependencies and git hooks |
| `make up` | starts PostgreSQL and Redis and waits until they are healthy |
| `make down` | removes every container, the optional ones included; the PostgreSQL data volume stays |
| `make migrate` | `alembic upgrade head`: applies all migrations |
| `make revision m="..."` | `alembic revision --autogenerate`: new migration from model changes |
| `make seed` | creates a demo catalog, no users; once, on an empty database |
| `make admin email=...` | creates a user with the admin role; asks for the password, or reads `ADMIN_PASSWORD` |
| `make run` | `fastapi dev`: dev server with reload on http://127.0.0.1:8000 |
| `make worker` | `taskiq worker`: runs the background tasks (the expiry sweep); needs Redis |
| `make scheduler` | `taskiq scheduler`: fires the sweep every minute; run exactly one |
| `make obs-up`, `make obs-down` | starts or removes the observability stack; PostgreSQL and Redis keep running |
| `make host-metrics-up`, `make host-metrics-down` | the stack plus node-exporter, cAdvisor and a "Host" dashboard; `down` removes only the two exporters |
| `make pgbouncer-up`, `make pgbouncer-down` | starts or removes the optional [PgBouncer](docs/architecture/database.md#behind-pgbouncer-optional) on port 6432 |
| `make test` | tests on throwaway PostgreSQL and Redis containers, fails below 85% coverage |
| `make check` | pre-commit: ruff, mypy, lock check, file hygiene |
| `make audit` | `pip-audit` over the locked runtime dependencies |

</details>

<details>
<summary><b>Docker image</b></summary>

```bash
docker build -t fastapi-ecommerce-api .
docker run --rm -e DATABASE__URL=... -e REDIS__URL=... -e AUTH__SECRET_KEY=... fastapi-ecommerce-api alembic upgrade head
docker run -p 8000:8000 -e DATABASE__URL=... -e REDIS__URL=... -e AUTH__SECRET_KEY=... fastapi-ecommerce-api
```

All three variables are required, also for `alembic upgrade head`: settings are loaded in full, and `.dockerignore` excludes `.env`. The image runs as a non-root user and does not migrate on startup (only the demo entry point does), so run migrations as a separate deploy step.

Create the first admin with `python -m ecommerce.cli create-admin admin@example.com` in the same image. Add `-it` for the password prompt, or pass `-e ADMIN_PASSWORD` without a value to take it from your environment.

`/metrics` is unauthenticated: block it at the proxy. More in [Deployment](docs/architecture/deployment.md).

</details>

## Quality

```bash
make check   # ruff, mypy --strict, lock check
make test    # pytest on real PostgreSQL and Redis; Docker must be running
make audit   # known vulnerabilities in the locked runtime dependencies
```

CI runs all three on every pull request. The tests build the schema with the migrations and fail if a model change has no migration.

## Coding agents

The repo is ready for AI coding agents: [agents-setup](https://github.com/darimanner/agents-setup) turns one shared config ([`AGENTS.md`](AGENTS.md) and [`.agents/`](.agents)) into the native setup of Claude Code, Codex, OpenCode, GitHub Copilot and others.

```bash
npx agents-setup install --agent claude-code   # or codex, opencode, copilot; needs Node.js 24
npx agents-setup approve                       # review what can run on your machine
```

You get the project's conventions, a rule for migrations, the [Context7](https://context7.com) docs server, a hook that formats edited Python files with ruff, and a block on reading `.env` files and keys (partial in some agents, `install` says which). The generated files stay out of git.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md); report vulnerabilities as described in [SECURITY.md](SECURITY.md). The project was generated from [fastapi-service-template](https://github.com/darimanner/fastapi-service-template), and `uvx copier update` pulls template changes.

## License

[MIT](LICENSE)
