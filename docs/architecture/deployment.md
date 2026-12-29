# Deployment

> Status: local, CI and the live demo's blueprint implemented; other remote environments and releases are design only
>
> Exists today: a multi-stage uv `Dockerfile` (non-root user, no migrations on startup), `compose.yaml` with PostgreSQL and Redis and, under the profile `observability`, a local observability stack, `make up`, `make down`, `make obs-up`, `make obs-down`, `make migrate`, `make run`, `make worker`, `make scheduler` (the production process layout is documented, not yet a manifest), and GitHub Actions CI in `.github/workflows/ci.yml` (`uv sync --locked`, `make audit`, `make check`, `make test`, a validation of the compose profile, docker build).
>
> Design only, not built (each is marked in its section): the `staging` and `production` environments and the `SERVICE__STAGE` setting, Kubernetes manifests and the migration Job, blue-green and rolling updates, a CI job that pushes the image, the `gitleaks` and `commitizen` pre-commit hooks, tag-push releases with a CHANGELOG, a production manifest for the observability stack, and read replicas.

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

Run exactly one scheduler replica (a Deployment with `replicas: 1`): every instance publishes every task. The sweep survives a duplicate (the status CAS makes the second expiry a no-op), but it is wasted work, and a future non-idempotent task would run twice. If the scheduler is down, nothing is lost: the next run after it restarts picks up the overdue orders. The image `HEALTHCHECK` probes the API's `/health/live`, so a worker or scheduler container must override or disable it. Stop the worker with SIGTERM to the `taskiq` process, which is what `docker stop` does when the command above is the container's main process (the image has no `uv`); a worker container was not run here. SIGTERM to the whole process group of `uv run taskiq worker` hung in 7 of 9 runs because of how taskiq 0.13.0 and `uv` handle the signal, whether telemetry was on or off, while SIGINT to the group (what Ctrl+C sends) did not hang in 7 of 7 runs: see [The worker](observability.md#the-worker). Locally, `make worker` and `make scheduler`; see [Caching & Background Tasks](caching-and-tasks.md#running-it).

## Client IP behind a proxy

The [rate limiter](rate-limiting.md) keys on the client address that uvicorn puts in the ASGI scope. Behind a load balancer or ingress that address is the proxy's, so every client would share one limit. uvicorn rewrites it from `X-Forwarded-For` when `--proxy-headers` is on (its default), but only for requests that come from an address in `FORWARDED_ALLOW_IPS` (default `127.0.0.1,::1`). Set `FORWARDED_ALLOW_IPS` to the proxy's address or network. `*` trusts every peer: use it only when nothing but the proxy can reach the container, because otherwise a client can send its own `X-Forwarded-For` and pick its own rate limit key. The application does not read the header itself.

## Allowed hosts and body size

Two settings for a deployment that is reachable from outside. `HTTP__ALLOWED_HOSTS` is a JSON list of accepted `Host` values (the default `["*"]` accepts any); include `localhost` for the image `HEALTHCHECK` and the name the metrics scraper uses, see [Security](security.md#trusted-hosts). `HTTP__MAX_BODY_SIZE` is the largest request body in bytes (1 MiB by default); a proxy limit in front of the app should be at least that.

## Response compression

The app compresses text responses of 1000 bytes and more with `starlette-compress` (`CompressMiddleware` in `create_app()`): zstd, then brotli, then gzip, the first one the client's `Accept-Encoding` allows, and no compression when it allows none. On the seeded catalog, a 5 KB product page compresses to the same size in about half the time with zstd level 4 as with gzip level 6 (15 us against 29 us), and the 37 KB `/openapi.json` in a sixth of the time at 18% larger output. Compress in one place: if the reverse proxy does it, remove the middleware instead of compressing twice.

## Docker Compose

[`compose.yaml`](../../compose.yaml) runs the dependencies for local development, and, under the profiles `observability`, `host-metrics` and `pgbouncer`, a local observability stack, two host exporters and a connection pooler. The default start is unchanged: `make up` and `docker compose up` start PostgreSQL and Redis and nothing else.

| Service | Profile | Purpose | Published on the host (default) | Variable |
|---------|---------|---------|---------------------------------|----------|
| `postgres` | default | database | `127.0.0.1:5432` | `POSTGRES_PORT` |
| `redis` | default | cache, broker, rate limiter | `127.0.0.1:6379` | `REDIS_PORT` |
| `pgbouncer` | `pgbouncer` | transaction pooling in front of `postgres`, see [Database](database.md#behind-pgbouncer-optional) | `127.0.0.1:6432` (5432 inside) | `PGBOUNCER_PORT` |
| `otel-collector` | `observability` | receives OTLP/HTTP traces and logs from the app, forwards them to Tempo and Loki | `127.0.0.1:4318` | `OTLP_PORT` |
| `tempo` | `observability` | traces | nothing | none |
| `loki` | `observability` | logs | nothing | none |
| `prometheus` | `observability` | metrics, scrapes `/metrics` of the app | `127.0.0.1:9090` | `PROMETHEUS_PORT` |
| `grafana` | `observability` | dashboard with log and trace correlation | `127.0.0.1:3000` | `GRAFANA_PORT` |
| `node-exporter` | `host-metrics` | CPU, memory, disk and load of the host | nothing | none |
| `cadvisor` | `host-metrics` | CPU, memory and network per container | nothing | `CONTAINERD_SOCKET` (not a port) |

Every published port is bound to `127.0.0.1`, and `tests/test_compose.py` fails when one is not or when it has no variable. What each service does and how they are wired: [Observability](observability.md#the-local-stack).

| Command | What it does |
|---------|--------------|
| `make up` | `docker compose up -d --wait`: PostgreSQL and Redis |
| `make obs-up` | `docker compose --profile observability up -d --wait`: the stack, and PostgreSQL and Redis if they are not running; returns when Prometheus and Grafana are healthy |
| `make obs-down` | `docker compose rm --stop --force --volumes` on the five stack services: removes them and their data, PostgreSQL and Redis keep running |
| `make host-metrics-up` | `docker compose --profile observability --profile host-metrics up -d --wait`: the stack plus the two exporters (Linux hosts; on Docker Desktop and OrbStack they see the VM), see [Host metrics](observability.md#host-metrics) |
| `make host-metrics-down` | `docker compose rm --stop --force --volumes` on the two exporters: the stack keeps running |
| `make pgbouncer-up` | `docker compose --profile pgbouncer up -d --wait pgbouncer`: PgBouncer, and PostgreSQL if it is not running; the app then needs `DATABASE__URL` on port 6432 and `DATABASE__MIGRATION_URL` on 5432 |
| `make pgbouncer-down` | `docker compose rm --stop --force --volumes pgbouncer`: PostgreSQL and Redis keep running |
| `make down` | `docker compose --profile "*" down`: removes every container of the project, profile services included; the PostgreSQL volume stays |

A plain `docker compose down` does not do this: it ignores services of profiles that are not active, so with the stack up it removed PostgreSQL and Redis and left the five stack containers running (Compose 5.5.0). That is why `make down` names every profile. Only Prometheus and Grafana have healthchecks (the other images have no shell), so `make obs-up` cannot see a collector, Tempo or Loki that exits right after the start; `docker compose --profile observability ps` shows it.

Locally, the app runs **outside compose** for hot reload: `make run`. To send telemetry to the stack, start it with `TELEMETRY__ENDPOINT=http://localhost:4318 make run` (or set the line in `.env`; it is commented in `.env.example`). Grafana is then at http://127.0.0.1:3000 (`http://localhost:3000` redirects there) and Prometheus at http://127.0.0.1:9090; these are the default ports, see [Ports](#ports).

Prometheus runs in a container and scrapes the app at `host.docker.internal:8000/metrics` (the port is `APP_PORT`); the service has `extra_hosts: host.docker.internal:host-gateway` so that the name resolves on Linux too.

- **OrbStack** (where this was run): `host.docker.internal` is forwarded to the host loopback, so a dev server bound to `127.0.0.1` (the `make run` default) is reached and the target is `up`.
- **Linux**, run on Docker Engine 29.1.3 (Compose 2.40.3, iptables firewall backend) in an Ubuntu 26.04 arm64 VM under OrbStack, with the real dev server from `make run`: `host-gateway` resolves `host.docker.internal` to the address of the default bridge `docker0` (`172.17.0.1` there), not to loopback and not to the gateway of the compose network (`172.18.0.1` there). Prometheus therefore reaches the host at the `docker0` address, and `BIND_HOST` (default `127.0.0.1`) decides whether the dev server listens there:
  - `127.0.0.1`, the default: target `down`, `dial tcp 172.17.0.1:<port>: connect: connection refused`.
  - `make run BIND_HOST=172.17.0.1`: target `up`. A request from the Mac that hosts the VM to the VM's own network address on that port was refused, so the dev server is not listening on the network address; reaching `172.17.0.1` itself from another machine through a static route is not checked (see below). On the machine itself `curl 127.0.0.1:<port>` no longer works: use `172.17.0.1`. `docker0` had no containers and showed `DOWN`, and the bind worked anyway. **This was the safer option in the test.**
  - `make run BIND_HOST=0.0.0.0`: target `up`, but the dev server and `/metrics` also answered a request from the Mac that hosts the VM, to the VM's network address, so this exposes them to the network.
  - `make run BIND_HOST=172.18.0.1`, the gateway of the compose network: target stays `down` (connection refused), because `host-gateway` points at `docker0`.

  Read the `docker0` address from `docker network inspect bridge` (the `Gateway` of the default bridge) or from `ip -4 -br addr` (the `docker0` line) instead of assuming `172.17.0.1`: another daemon configuration can change it.

  A host firewall can block the scrape. With ufw enabled and its default of denying incoming traffic, the target went `down` with `context deadline exceeded` (a timeout, not a refusal) even with `0.0.0.0`. `sudo ufw allow from 172.18.0.0/16 to any port 8000 proto tcp` is that rule for the default `APP_PORT`: the run used port 23800 and no `sudo`, and verified it with the dev server on `0.0.0.0` only (the rule with a `172.17.0.1` bind was not run). It brought the target back. The source is the compose network's subnet (`172.18.0.0/16` in this run; `docker network inspect fastapi-ecommerce-api_default` shows yours). With that rule and `0.0.0.0`, a request from the Mac that hosts the VM, to the VM's network address, still failed.

  Not checked: firewalld (the Fedora and RHEL default), Docker's nftables firewall backend, whether a host with a static route to `172.17.0.0/16` through the dev machine could reach a `172.17.0.1` bind, and a kernel or distribution other than the VM's (its kernel is OrbStack's).
- **Docker Desktop for Mac**: not run. It is not installed on the test machine.

The stack keeps no data across a removal: there are no named volumes, Prometheus data is on a 256 MiB tmpfs, and `make obs-down` drops the rest. The PostgreSQL volume is separate and untouched. The Grafana setup is local only (anonymous Admin), see [Security](security.md#local-observability-stack).

### Ports

A variable changes only the host side of its port (`127.0.0.1:${GRAFANA_PORT:-3000}:3000`); the container side and the loopback binding stay. `PGBOUNCER_PORT` is the one default that is not the container's port (6432 on the host, 5432 inside), so that it sits next to PostgreSQL's 5432. A seventh variable, `APP_PORT` (default 8000), is the port of the dev server on the host, which Prometheus scrapes. Set them in the shell or in `.env`: Docker Compose reads both, but `make` does not read `.env`, so `APP_PORT` has to reach make on its own, on the command line (`make run APP_PORT=8001`) or from the shell (`export APP_PORT=8001`, which compose and make both read). If compose and make get different values, Prometheus scrapes the wrong port and the target shows `down`. `DATABASE__URL` and `REDIS__URL` do not follow `POSTGRES_PORT` and `REDIS_PORT`, and `TELEMETRY__ENDPOINT` does not follow `OTLP_PORT`: change them by hand to the same port. An endpoint on the wrong port does not fail requests; the export fails, as with a dead collector (see [Dead collector and shutdown](observability.md#dead-collector-and-shutdown)).

Changing `APP_PORT` while the stack is up and running `make obs-up` recreates Prometheus: the scrape target is inline `configs` content, which Compose does not hash, so the service carries the value as a label to make `up` notice. The first `make obs-up` after upgrading to this version should recreate Prometheus once, because the label is new; that is expected from how the hash works and was not run on a stack started before the label. Inline `configs.content` needs Docker Compose 2.23.1 or newer (the Compose file reference for `configs` says it was introduced in that version); it was not run on an older version (the runs used Compose 5.5.0 and 2.40.3). `GRAFANA_PORT` also sets Grafana's root URL, so `http://localhost:GRAFANA_PORT` redirects to `http://127.0.0.1:GRAFANA_PORT`.

When a port is busy, what you see depends on the Docker host:

- **OrbStack** (Compose 5.5.0), a host process holds the port: nothing fails. With a process on `127.0.0.1:3000`, `make obs-up` exited 0 with every container healthy and the URL was answered by the other process (a Python `http.server` returned 404). With a process on `0.0.0.0:3000` the container's more specific `127.0.0.1` bind won. Another container holding the port fails with `Bind for 127.0.0.1:3000 failed: port is already allocated`, and the stack is left half started.
- **Docker Engine on Linux** (29.1.3, Compose 2.40.3): `make obs-up` exits 2 and leaves the stack half started (the service with the busy port is `Created`, the others run). The message is `failed to bind host port 127.0.0.1:<port>/tcp: address already in use` when a host process holds the port and `Bind for 0.0.0.0:<port> failed: port is already allocated` when another container does (the holder container in that run published `0.0.0.0:<port>`; on OrbStack, with a holder on `127.0.0.1`, the message named `127.0.0.1`).

The fix is the same: set the variable to a free port and run `make obs-up` again, for example `GRAFANA_PORT=3001 make obs-up`. On Linux this worked without `make obs-down` first. Only the Grafana port was run busy on Linux; the other published ports use the same mapping and were not run busy.

## Environments

| stage | how it is deployed |
|-------|--------------------|
| `local` | `make up` + `make run` |
| `demo` | `render.yaml`: one container on Render, see [Live demo](#live-demo) |
| `staging` | k8s, secrets from vault, production-like environment |
| `production` | k8s, blue-green / rolling update |

*Design only, not built.* That applies to `staging` and `production`. The `SERVICE__STAGE` setting that was meant to tell the environments apart is not in the code. Debug logging is switched by `LOGGER__DEBUG`.

## Live demo

[`render.yaml`](../../render.yaml) describes the free public demo at https://fastapi-ecommerce-api-nq6o.onrender.com/docs: the API on a Render web service, Redis on Render Key Value, PostgreSQL on Neon (Render's own free PostgreSQL is deleted after 30 days). Why it works this way is in [ADR-0014](../adr/0014-self-resetting-public-demo.md); what it exposes is in [Security](security.md#public-demo).

| Setting | Env | Default |
|---------|-----|---------|
| `enabled` | `DEMO__ENABLED` | `false` |
| `reset_minute` | `DEMO__RESET_MINUTE` | `10` (minute of every hour) |

To set it up:

1. Create a Neon project in Frankfurt with PostgreSQL 18 and copy the **direct** (not pooled) connection string. Rewrite it for asyncpg: `postgresql://USER:PASSWORD@HOST/DB?sslmode=require&...` becomes `postgresql+asyncpg://USER:PASSWORD@HOST/DB?ssl=require`, with no other query parameters.
2. Give Render's GitHub App access to the repository (GitHub, Settings, Applications, Render, Repository access). Without it a public repository still deploys once, but later pushes to `main` trigger neither a deploy nor a Blueprint sync. Then create a Blueprint in Render from the repository and paste that URL as `DATABASE__URL`. The other variables come from the file.
3. Open `/docs` on the service's URL and create an account with `POST /api/v1/demo/accounts`.
4. Check the client address: `X-RateLimit-Remaining` must not be shared between two different networks, and sending a made-up `X-Forwarded-For` must not reset it. `FORWARDED_ALLOW_IPS` in the file trusts private networks and Cloudflare's published ranges, which is an assumption about Render's proxies, not something its documentation states.

The container runs `python -m ecommerce.demo`, which migrates and then starts uvicorn. This is the one exception to the rule below: the free plan has no pre-deploy step and only one instance. The free plan has no background workers either, so the expiry sweep does not run and an unpaid order keeps its stock until the next reset.

## Migrations in CI/CD

Migrations are **not run at app startup** (except on the [live demo](#live-demo)). They are a separate pipeline step:

```bash
alembic upgrade head    # before deploying the new version
```

Otherwise, during a rolling update several pods would try to migrate at the same time, causing a conflict. In k8s this is usually implemented as a **Job** (a one-off task) before scaling the deployment. *Design only: there is no Kubernetes manifest, so no Job; locally `make migrate` is the step.*

For backwards-incompatible migrations, use two stages:

1. Deploy version N+1, which supports both schemas
2. Apply the migration
3. Deploy version N+2, which works only on the new schema

This allows zero downtime even when the structure changes.

## CI: GitHub Actions

See [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml): on every pull request and push to `main` it runs `uv sync --locked`, `make audit` (`pip-audit` over the locked runtime dependencies), `make check` (ruff, mypy, lock check), `make test` (testcontainers PostgreSQL, 85% coverage gate), `docker compose --profile observability config --quiet` (checks that the compose file is valid with the profile switched on; no image is pulled and the stack is not started) and `docker build`.

*Design only, not built:* a separate job that builds and pushes the Docker image on a push to `main` or on a tag. Today CI only runs `docker build` to check that the image builds.

## Pre-commit

`.pre-commit-config.yaml` runs file hygiene (YAML and TOML syntax, end of file, trailing whitespace), `ruff` check and format, the `uv lock` check and `mypy`; `make check` runs the same hooks in CI.

*Design only, not built:*

- `gitleaks`: scans for leaked secrets (GitHub secret scanning and push protection cover this on the server side)
- `commitizen` or `conventional-commits-lint`: for formalized commit messages

## Releases

*Design only, not built.* There are no tags, no release workflow and no CHANGELOG, and none is planned for v1.

- **Semver** via tags (`v1.2.3`)
- **CHANGELOG.md** via `git-cliff` (generated from conventional commits)
- On a tag push, the workflow builds a Docker image with the version tag, pushes it to the registry, and optionally creates a GitHub Release

## Metrics and telemetry

See [Observability](observability.md). What the deployment has to do:

- **Export:** set `TELEMETRY__ENDPOINT` (the OTLP/HTTP base URL, for example `http://otel-collector:4318`) on the API and on the worker; the app posts to `{endpoint}/v1/traces` and `{endpoint}/v1/logs`. Unset or empty means no export: no providers, no threads. The scheduler does not export. The app has no settings for credentials or TLS, but the exporters read the standard variables: put credentials in `OTEL_EXPORTER_OTLP_HEADERS` (for example `authorization=Bearer ...`) and a private CA in `OTEL_EXPORTER_OTLP_CERTIFICATE`; `TELEMETRY__ENDPOINT` accepts `https://`. `OTEL_EXPORTER_OTLP_ENDPOINT` and the timeout variables are ignored, see [Headers and TLS](observability.md#headers-and-tls). Keep `LOGGER__DEBUG` off where the endpoint is set: it shows bound SQL parameters in error messages, and error text is exported as it is.
- **Block `/metrics` at the proxy.** The endpoint is unauthenticated and lives on the API port next to the public routes. The reverse proxy or ingress must not route `/metrics` from outside; the scraper reaches the pod directly or through an internal service.
- **One uvicorn process per container.** Metrics are per process, so `uvicorn --workers N` would give every scrape a random worker's numbers. Scale with replicas (the image `CMD` starts one process). The worker has no `/metrics`.
- **Stop grace: keep the 10 s default of `docker stop`, not below 8 s.** On shutdown the API and the worker flush pending telemetry. With a dead collector a stopped API container under load took 5.29 to 5.78 s (6 runs), and a local process without load 4.2 to 4.3 s, so a grace period shorter than about 6 s can cut the last batch of logs and traces. The 8 s is margin over the measured worst case, not a tested limit; the numbers are in [Dead collector and shutdown](observability.md#dead-collector-and-shutdown).
- **Logs on stdout:** structlog writes JSON to stdout for the cluster log aggregator, with or without the OTLP export.

The collector, Tempo, Loki, Prometheus and Grafana that receive all of this run locally under the compose profile `observability` (see [Docker Compose](#docker-compose)). This repository has no production manifest for them.

## Secrets

See [Security -> Secrets Management](security.md#secrets-management).

## Scaling

Guidance for a deployment that does not exist yet; nothing here is automated.

- The app is stateless: scale horizontally by adding pods
- Sticky sessions are not needed (stateless JWT)
- DB: vertical scale + read replicas (*design only*: the app has one engine and one URL, with no read/write routing)
- DB connections: each process holds its own pool, so many processes can exhaust `max_connections`. Lower `DATABASE__POOL_SIZE` first; past that, PgBouncer in transaction mode caps them (the optional `pgbouncer` profile, measured in [ADR-0013](../adr/0013-pgbouncer-optional-profile.md); no deployment of it exists beyond the local compose file)
- Background workers: a separate deployment, scaled by queue depth; the scheduler is a separate deployment pinned to one replica
