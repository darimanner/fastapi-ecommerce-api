# Deployment

> Status: partially implemented
>
> Exists today: a multi-stage uv `Dockerfile` (non-root user, no migrations on startup), `compose.yaml` with PostgreSQL and Redis, `make up`, `make down`, `make migrate`, `make run`, `make worker`, `make scheduler` (the production process layout is documented, not yet a manifest), and GitHub Actions CI in `.github/workflows/ci.yml` (`uv sync --locked`, `make check`, `make test`, docker build).

## Dockerfile

See [`Dockerfile`](../../Dockerfile). Principles:

- **Multi-stage**: dependencies are installed in a builder stage with uv; the final image has the virtualenv but not uv or build caches
- **Non-root user**: `USER app`, protection against container escape
- **Minimal base**: `python:3.14-slim`
- **Reproducible**: `uv sync --locked`, exact versions from the lock file
- **Health check** without curl: a `python -c` probe of `/health/live`
- **No migrations on startup**: see [Migrations in CI/CD](#migrations-in-cicd)

## Background worker and scheduler

The worker and the scheduler run the **same image** as the API with a different command, and need the same settings (database, Redis):

| Process | Command | Count |
|---------|---------|-------|
| API | `uvicorn ecommerce.main:app` (the image `CMD`) | many |
| Worker | `taskiq worker ecommerce.core.tasks:broker ecommerce.modules.orders.tasks` | one or more |
| Scheduler | `taskiq scheduler ecommerce.core.tasks:scheduler ecommerce.modules.orders.tasks` | exactly one |

Run exactly one scheduler replica (a Deployment with `replicas: 1`): every instance publishes every task. The sweep survives a duplicate (the status CAS makes the second expiry a no-op), but it is wasted work, and a future non-idempotent task would run twice. If the scheduler is down, nothing is lost: the next run after it restarts picks up the overdue orders. The image `HEALTHCHECK` probes the API's `/health/live`, so a worker or scheduler container must override or disable it. Locally, `make worker` and `make scheduler`; see [Caching & Background Tasks](caching-and-tasks.md#running-it).

## Client IP behind a proxy

The [rate limiter](rate-limiting.md) keys on the client address that uvicorn puts in the ASGI scope. Behind a load balancer or ingress that address is the proxy's, so every client would share one limit. uvicorn rewrites it from `X-Forwarded-For` when `--proxy-headers` is on (its default), but only for requests that come from an address in `FORWARDED_ALLOW_IPS` (default `127.0.0.1,::1`). Set `FORWARDED_ALLOW_IPS` to the proxy's address or network. `*` trusts every peer: use it only when nothing but the proxy can reach the container, because otherwise a client can send its own `X-Forwarded-For` and pick its own rate limit key. The application does not read the header itself.

## Docker Compose

[`compose.yaml`](../../compose.yaml) runs the dependencies for local development. Today it has PostgreSQL and Redis. The observability stack is planned for the next change and adds:

| Service | Purpose |
|---------|---------|
| `otel-collector` | receives OTLP traces and logs from the app |
| `tempo` | traces |
| `loki` | logs |
| `prometheus` | metrics, scrapes `/metrics` |
| `grafana` | dashboards with log and trace correlation |

The observability services will run under a compose profile (`docker compose --profile observability up`), so the default `make up` stays light. Until then the app can export to any OTLP/HTTP receiver, see [Metrics and telemetry](#metrics-and-telemetry).

Locally, the app runs **outside compose** for hot reload: `make run`. Compose brings up only the dependencies.

## Environments

| stage | how it is deployed |
|-------|--------------------|
| `local` | `make up` + `make run` |
| `dev` | container on a server, secrets from CI |
| `staging` | k8s, secrets from vault, production-like environment |
| `production` | k8s, blue-green / rolling update |

The `SERVICE__STAGE` env var is the single source of truth about the environment. `Settings.service.stage` is used in code for feature flags and conditional initialization (debug logging only in `local`/`dev`).

## Migrations in CI/CD

Migrations are **not run at app startup**. They are a separate pipeline step:

```bash
alembic upgrade head    # before deploying the new version
```

Otherwise, during a rolling update several pods would try to migrate at the same time, causing a conflict. In k8s this is usually implemented as a **Job** (a one-off task) before scaling the deployment.

For backwards-incompatible migrations, use two stages:

1. Deploy version N+1, which supports both schemas
2. Apply the migration
3. Deploy version N+2, which works only on the new schema

This allows zero downtime even when the structure changes.

## CI: GitHub Actions

See [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml): on every pull request and push to `main` it runs `uv sync --locked`, `make check` (ruff, mypy, lock check), `make test` (testcontainers PostgreSQL, 85% coverage gate) and `docker build`.

A separate job builds & pushes the Docker image on push to main / on a tag.

## Pre-commit

Locally, the same checks plus:

- `gitleaks`: scans for leaked secrets
- `commitizen` or `conventional-commits-lint`: for formalized commit messages

## Releases

- **Semver** via tags (`v1.2.3`)
- **CHANGELOG.md** via `git-cliff` (generated from conventional commits)
- On a tag push, the workflow builds a Docker image with the version tag, pushes it to the registry, and optionally creates a GitHub Release

## Metrics and telemetry

See [Observability](observability.md). What the deployment has to do:

- **Export:** set `TELEMETRY__ENDPOINT` (the OTLP/HTTP base URL, for example `http://otel-collector:4318`) on the API and on the worker; the app posts to `{endpoint}/v1/traces` and `{endpoint}/v1/logs`. Unset or empty means no export: no providers, no threads. The scheduler does not export. The settings have no OTLP headers, so the collector has to be reachable without credentials, for example inside the cluster network. Keep `LOGGER__DEBUG` off where the endpoint is set: it shows bound SQL parameters in error messages, and error text is exported as it is.
- **Block `/metrics` at the proxy.** The endpoint is unauthenticated and lives on the API port next to the public routes. The reverse proxy or ingress must not route `/metrics` from outside; the scraper reaches the pod directly or through an internal service.
- **One uvicorn process per container.** Metrics are per process, so `uvicorn --workers N` would give every scrape a random worker's numbers. Scale with replicas (the image `CMD` starts one process). The worker has no `/metrics`.
- **Stop grace of at least 5 s.** On shutdown the API and the worker flush pending telemetry. With a dead collector that takes up to about 4 s, so a shorter grace period cuts the last batch of logs and traces (the 10 s of `docker stop` is enough).
- **Logs on stdout:** structlog writes JSON to stdout for the cluster log aggregator, with or without the OTLP export.

Planned for the next change: the collector, Tempo, Loki, Prometheus and Grafana that receive all of this, and a scrape config for Prometheus. None of them exists in this repository yet.

## Secrets

See [Security -> Secrets Management](security.md#secrets-management).

## Scaling

- The app is stateless: scale horizontally by adding pods
- Sticky sessions are not needed (stateless JWT)
- DB: vertical scale + read replicas (via an `engine` with two URLs and read/write routing)
- Background workers: a separate deployment, scaled by queue depth; the scheduler is a separate deployment pinned to one replica
