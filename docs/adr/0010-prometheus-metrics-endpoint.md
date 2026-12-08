# ADR-0010: Prometheus metrics from our own ASGI middleware, scraped at `/metrics`

- **Date:** 2026-12-08
- **Status:** Accepted

## Context

The API needs request metrics (rate, errors and latency per route) and a few business counters (orders created, stock reservation failures). Traces and logs already leave the app over OTLP towards an OpenTelemetry Collector. Metrics are the one signal where there is a real choice of path.

Requirements for the request metrics:

- The `path` label must be the route template (`/api/v1/brands/{brand_id}`), and a scanner hitting random paths must not create series.
- A 429 from the rate limiter and a 500 from an unhandled error must be counted, so the metrics have to sit outside the other middleware.
- Probes and the scrape itself must not be counted.
- Metrics must work without any telemetry endpoint configured.

## Decision

`prometheus-client` with our own pure ASGI `MetricsMiddleware` in `core/observability/metrics.py`, registered last in `create_app()` so it is outermost, and `GET /metrics` served by `generate_latest()` on the API port. Prometheus pulls; metrics do not go through the collector. Names, labels and limits are in [Observability](../architecture/observability.md#metrics-prometheus).

Decided with it:

- The template is found after the response, by matching the request path against the routes from `fastapi.routing.iter_route_contexts`. A request that matches no route, or a known path with the wrong method, is labeled `unmatched`. The `method` label is one of the seven standard methods or `other`. `/metrics` and `/health/*` are skipped before any lookup, by the same predicate that excludes them from tracing.
- Request spans use FastAPI's native OpenTelemetry (0.159) with its own metrics and logs switched off, not `opentelemetry-instrumentation-fastapi`: it ships with FastAPI, is active exactly while the global provider is an SDK one, and a second instrumentation would duplicate the spans. Details in [Observability](../architecture/observability.md#tracing-opentelemetry).

## Consequences

**Positive:**

- The label rules (template, `unmatched`, bounded method) and the position that counts 429s and 500s are code this project owns and tests, about 100 lines.
- Metrics are always on and do not depend on the collector: a dead or unconfigured collector does not touch them, and a scrape that fails is visible on the Prometheus side.
- One new dependency, `prometheus-client`, and the plain Prometheus text format that any scraper reads.

**Negative:**

- One more endpoint to protect. `/metrics` has no authentication and lives on the API port, so the proxy or ingress must keep it away from the outside. If that is forgotten, anyone can read route names, request volume and order counts.
- A middleware to maintain, with a dependency on `fastapi.routing.iter_route_contexts`. FastAPI's own OpenAPI code uses it, but it is not in the documentation; a rename would fail the metrics tests.
- A route lookup on every request: one regex match per route until the first hit, and all of them for an unknown path. It runs after the response is sent, so the client does not wait for it, but it is work on top of FastAPI's own routing.
- Metrics are per process. With several uvicorn workers in one container every scrape would hit a random worker, so the deployment runs one process per container and scales with containers (the image already does). The Taskiq worker has no metrics endpoint. prometheus-client's multiprocess mode is not set up.
- Two delivery paths: OTLP for traces and logs, a scrape for metrics.
- FastAPI's native OpenTelemetry is new in 0.159. It imports `opentelemetry._logs`, which OTel 1.46 deprecates, so every pytest run shows one `DeprecationWarning` until FastAPI moves to `opentelemetry.logs`.

**Neutral:**

- The business counters live in `metrics.py` next to the HTTP metrics; `OrderService.checkout` increments them. The pool gauge reads `pool.checkedout()` at scrape time.

## Alternatives Considered

1. **OTel metrics through the collector.** FastAPI's native telemetry can record `http.server.request.duration` with `http.route` (checked: a known route is labeled by its template, an unknown path has no route attribute), and the collector would expose it to Prometheus. That means no own middleware and no endpoint on the API port. Rejected: metrics would then exist only when a collector is configured and healthy, with a Prometheus exporter in it, where today a plain scraper is enough; the names follow the OTel semantic conventions (a duration histogram, no `http_requests_total`), so counts and error rates come from the histogram; and the business counters and the pool gauge would go through the SDK's metrics pipeline as well.
2. **`prometheus-fastapi-instrumentator`.** A ready-made middleware and `/metrics` route. Rejected: it adds a dependency for about the code we would write to configure and test it, and a library that reads `scope["route"]` is at risk on FastAPI 0.159, where an included router's route in the scope carries the path without its prefix (`/{brand_id}` instead of `/api/v1/brands/{brand_id}`; found while building the middleware). The library was not installed or tested here, so this is a risk, not a measured failure.
3. **No route lookup, label by raw path or by `scope["route"]`.** The raw path creates a series per id and per scanned URL. `scope["route"]` is missing for a request answered before routing (a 429) and is not the full template on 0.159. Rejected both.
