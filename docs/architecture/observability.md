# Observability

> Status: partially implemented
>
> Exists today: structured JSON logs with a request id and trace ids, masked secrets, Prometheus metrics at `/metrics`, OpenTelemetry traces and logs exported over OTLP/HTTP from the API and the Taskiq worker when `TELEMETRY__ENDPOINT` is set, and the health endpoints. Planned for the next change: the OpenTelemetry Collector, Tempo, Loki, Prometheus and Grafana in `compose.yaml`, and the dashboard. Nothing in this repository runs a collector or a backend yet: the app exports to any OTLP/HTTP receiver you point it at.

Three pillars: **logs**, **metrics**, **traces**. Plus health checks.

| Signal | Where it goes today | When |
|--------|---------------------|------|
| Logs | stdout as JSON; OTLP logs to `{endpoint}/v1/logs` | stdout always, OTLP when the endpoint is set |
| Traces | OTLP to `{endpoint}/v1/traces` | when the endpoint is set |
| Metrics | Prometheus text at `GET /metrics`, pulled by a scraper | always |

The planned stack: the application exports traces and logs over OTLP to an OpenTelemetry Collector, which routes them to Tempo (traces) and Loki (logs); Prometheus scrapes `/metrics` directly (metrics do not go through the collector, see [ADR-0010](../adr/0010-prometheus-metrics-endpoint.md)); Grafana sits on top.

## Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `TELEMETRY__ENDPOINT` | unset | OTLP/HTTP base URL of the collector, for example `http://localhost:4318`. Traces go to `{endpoint}/v1/traces`, logs to `{endpoint}/v1/logs`. Unset or empty turns trace and log export off. |
| `LOGGER__LEVEL` | `INFO` | Minimum level of structlog events, for stdout and OTLP alike |
| `LOGGER__DEBUG` | `false` | Colored console output instead of JSON; also shows bound parameters in SQLAlchemy error messages (hidden otherwise) |
| `APP__NAME` | `fastapi-ecommerce-api` | The `service.name` of the API; the worker is `{name}-worker` |

With the endpoint unset nothing is installed: no providers, exporters, instrumentation or export threads, and the log chain has no export step. A value that is not a valid URL fails at startup with the other settings errors. There is no setting for OTLP headers or credentials. Metrics need no configuration.

## Logging: structlog

`setup_logging(level, *, debug, export_logs=False)` in `core/observability/logging.py` configures structlog. The processor chain, in order:

1. `merge_contextvars` (brings in `request_id`, `method`, `path`), the log level and an ISO UTC timestamp
2. `mask_secrets`
3. `emit_otel_log`, only when `export_logs` is on (`create_app()` and the worker pass `settings.telemetry.enabled`)
4. `add_trace_context`
5. a renderer: JSON, or a colored console when `LOGGER__DEBUG=true` (JSON also renders `exc_info` as text)

Standard library loggers (uvicorn, SQLAlchemy) go through the same chain, so they are masked, exported and rendered alike. The root logger stays at `WARNING` and uvicorn's access log is off; the request line is the `request.completed` event. Code imports the shared typed logger: `from ecommerce.core.observability.logging import log`. All logs are structured:

```python
log.info("order.created", order_id=order.id, user_id=user.id, total=str(order.total))
```

### Request ID middleware

`request_context` in `core/observability/middleware.py` takes `X-Request-ID` from the request only if it matches `[A-Za-z0-9._-]{1,64}` (otherwise it generates one), binds `request_id`, `method` and `path` into structlog contextvars, sets the same id as the `request_id` attribute of the current span (a no-op without one), returns it in the `X-Request-ID` response header and logs `request.completed` with status and duration. **Every log event** during request handling carries `request_id` without passing it explicitly, and the span carries the id the client sees.

### Secrets

`mask_secrets` replaces the value of every top-level event key that contains `password`, `token`, `secret`, `authorization`, `api_key` or `cookie` (case-insensitive, substring match) with `***`. It runs before the export step, so the OTLP record and the stdout line are both masked. It only looks at event keys: it does not touch the event text, nested values or exception messages (see [Limits](#limits-and-known-gaps)).

### Trace ids in logs

`add_trace_context` adds `trace_id` (32 hex) and `span_id` (16 hex) to the event when a span is current, so the stdout JSON of a request carries the ids of its request span. Outside a span (for example at startup) it adds nothing.

### OTLP log export

`emit_otel_log` sends each event through the OpenTelemetry Logs API (`opentelemetry.logs`; the `_logs` paths are deprecated since OTel 1.46):

- body: the event text; severity: the structlog level (`warning` becomes WARN, an unknown level becomes INFO), severity text is the upper-cased level
- attributes: every other key except `level`, `timestamp`, `exc_info` and keys starting with `_`; strings, bools, ints and floats are kept, anything else (including `None`) is stringified
- `exc_info` (an exception, a stdlib tuple or `True`) becomes the record's exception: the SDK adds `exception.type`, `exception.message` and the stack trace as attributes
- the record takes the current span context itself, so its trace and span ids match the request span
- records from loggers named `opentelemetry*` are skipped: otherwise each failed export is logged, exported and fails again for as long as the collector is down. They still reach stdout.

Export starts when the app starts up (the lifespan), so events logged while the module is imported are stdout only.

## Tracing: OpenTelemetry

Request spans come from FastAPI's native OpenTelemetry support (FastAPI 0.159, the `telemetry=` argument of `FastAPI(...)` in `create_app()`), not from `opentelemetry-instrumentation-fastapi`. The native support ships with FastAPI and is inactive until the global tracer provider is a real SDK one, so telemetry-off needs no code, and adding the instrumentation package on top would produce each span twice. The app sets:

- `tracing` and `operation_spans` at their defaults
- `metrics: False`: HTTP metrics are Prometheus ([ADR-0010](../adr/0010-prometheus-metrics-endpoint.md))
- `logs: False`: the native log records carry exception messages and stack traces that would bypass `mask_secrets`; errors are logged by our own structlog events
- `auto_configure: False`: FastAPI can build exporters of its own when `FASTAPI_OTEL_AUTO_CONFIGURE=true`; the app builds its own, and the explicit `False` wins over that variable
- `exclude: skip_telemetry`: `/metrics` and `/health/*` get no span

What a request produces:

- a server span named `{METHOD} {route template}` (plain `{METHOD}` when no route matched), with `http.route` set to the template, never the raw path, and the `request_id` attribute
- FastAPI's internal spans `fastapi.dependencies`, `fastapi.endpoint` and `fastapi.serialization`
- one span per SQL statement from the SQLAlchemy instrumentation on `engine.sync_engine`, with the statement text but not the bound values
- one span per Redis command from the Redis instrumentation, with the command name and its arguments replaced by `?`

Instrumentation is suppressed for `/metrics` and `/health/*` (in `request_context`): without a request span, the probe's own queries would become root spans.

`setup_telemetry(service_name, span_processor, log_processor)` in `core/observability/telemetry.py` builds a tracer and a logger provider with a resource that holds only `service.name`, installs them as the global providers and instruments SQLAlchemy and Redis. `start_telemetry(service_name)` does the same with batch processors on OTLP/HTTP exporters and returns `None` when the endpoint is unset. The API calls it in the lifespan and shuts it down last, after the engine and Redis client are closed and even when that cleanup fails.

### The worker

The Taskiq worker (`core/tasks.py`) starts telemetry in `WORKER_STARTUP` with the service name `{app name}-worker` and stops it in `WORKER_SHUTDOWN`. It instruments SQLAlchemy but not Redis: the broker polls Redis every 2 seconds, so an idle worker would emit a root span for each poll. The sweep body runs in a span named `orders.expire_sweep` (`modules/orders/tasks.py`), so its queries hang under one parent; a worker has no request span otherwise.

### Dead collector and shutdown

Both exporters use a 2 second timeout (the SDK default is 10 s) and both batch queues hold 512 items. A dead collector does not fail requests or startup: export runs on the batch threads, and what does not fit in a queue is dropped. On shutdown each provider flushes its queue, traces first and then logs, and the exporter timeout caps each signal at 2 s. Measured with 3000 spans and 3000 log records queued, whole process, real exporters:

| Collector | Shutdown |
|-----------|----------|
| closed port (connection refused) | 1.1 s and 2.3 s in two runs |
| blackhole (accepts, never answers) | about 4 s, the worst case: 2 s per signal |

An orchestrator stop grace shorter than about 4 s can cut the final flush; the 10 s default of `docker stop` covers it. The SDK logs failed exports on stdout; those lines are not exported again.

## Metrics: Prometheus

`core/observability/metrics.py` defines the metrics with `prometheus-client`; `GET /metrics` serves them in the Prometheus text format. The route is not in the OpenAPI schema and not under `/api/`, so the rate limiter does not apply to it.

| Name | Type | Labels | Meaning |
|------|------|--------|---------|
| `http_requests_total` | Counter | `method`, `path`, `status` | requests handled |
| `http_request_duration_seconds` | Histogram | `method`, `path` | time until the app finished the response; default buckets, 5 ms to 10 s |
| `db_pool_checked_out` | Gauge | none | connections checked out of the SQLAlchemy pool, read at scrape time |
| `orders_created_total` | Counter | none | orders placed; incremented after the checkout transaction commits |
| `stock_reservation_failures_total` | Counter | none | checkouts rejected with 409 "Some items are unavailable"; one per rejected checkout, however many lines were short |

The default collectors of `prometheus-client` (`python_*`, and `process_*` where the OS supports it) are in the same output.

### Labels

`MetricsMiddleware` is a pure ASGI middleware registered last in `create_app()`, so it is the outermost one: it also counts the 429s of the rate limiter and the 500s of an unhandled error (status 500 when the app raises before a response starts).

- `path` is the route template (`/api/v1/brands/{brand_id}`), never the raw path, so ids do not create series. A request that matches no route, including a known path with the wrong method (a 405), is labeled `unmatched`: a scanner hitting random paths adds one series, not one per path.
- `method` is one of `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`, or `other`: the method comes from the client, and some server setups pass any token through.
- `status` is the response status code.
- `/metrics` and everything under `/health/` are never counted, whatever the method or the status (`skip_telemetry`, shared with the tracing exclude).

The template is resolved after the response, because a request answered before routing (a 429) has no `scope["route"]`. `app.routes` holds lazy router objects since FastAPI 0.159, so the middleware walks `fastapi.routing.iter_route_contexts` (which FastAPI's own OpenAPI code uses) and matches each route's compiled pattern against the path: one regex per route until the first hit, all of them for an unknown path. A rename of `iter_route_contexts` would fail the metrics tests.

### Business metrics

`ORDERS_CREATED` and `STOCK_RESERVATION_FAILURES` live in `metrics.py` and are incremented by `OrderService.checkout`. A rejected checkout counts a failure and no order; a successful one counts an order and no failure. There are no payment or cart abandonment metrics: there is no payments module.

### Exposure

`/metrics` has no authentication and is served on the API port. The scraper has to reach it, so protect it at the network: the reverse proxy or ingress must not route `/metrics` from outside, see [Deployment](deployment.md#metrics-and-telemetry). The output shows route templates, request counts and order counts.

### One process per container

The registry is per process. With `uvicorn --workers N` each scrape would hit a random worker and counters would jump between scrapes, so run one process per container and scale with containers (the image `CMD` does). The Taskiq worker has no metrics endpoint: an idle worker and a dead one look the same from metrics.

## Health Checks

Two endpoints, not in the OpenAPI schema, not counted in metrics and not traced:

- `GET /health/live`: the process answers. Always 200 with `{"status": "ok"}`. The image `HEALTHCHECK` probes it, and a Kubernetes liveness probe would use it.
- `GET /health/ready`: runs `SELECT 1` through a database session with a 2 second timeout. 200 with `{"status": "ok"}`, or 503 problem+json ("Database is unreachable").

Readiness checks the database only, on purpose. A Redis outage fails open: catalog reads keep working with `total: null`, and the global rate limit passes requests (the routes that need Redis, such as login and registration, answer 503, but they are a few routes). A readiness check on Redis would pull every pod out of the load balancer for a dependency the API can live without. There is no broker check either: the API never starts a broker.

- **Liveness fail**: Kubernetes restarts the pod
- **Readiness fail**: removes the pod from the load balancer but does not kill it (gives it time to recover)

## Limits and known gaps

- **Exceptions are exported as they are.** `mask_secrets` only masks event fields. Exception messages and stack traces reach OTLP unmasked in log records (`exc_info`) and as `exception` events on spans that SQLAlchemy, Redis and the sweep mark as failed. FastAPI's own server span does not record exceptions. SQLAlchemy hides bound parameters in error messages unless `LOGGER__DEBUG` is true, so keep debug off wherever the endpoint is set.
- **Probe logs are still exported.** `request.completed` for `/health/*` is logged and exported; only the span and the metrics skip probes.
- **Queues drop under pressure.** A slow or dead collector fills the 512-item queues and the rest is dropped.
- **`DeprecationWarning` from FastAPI.** FastAPI 0.159.1 imports `opentelemetry._logs`, which OTel 1.46 deprecates. It shows as one warning in the pytest run, is hidden by Python's default filters elsewhere, and becomes an import error only if OTel removes the module before FastAPI moves. The app's own code uses `opentelemetry.logs`.
- **Metrics:** per process, and `/metrics` is unauthenticated, see [Metrics](#metrics-prometheus).

## Planned: collector stack and dashboards

Not built yet, planned for the next change:

- `otel-collector`, `tempo`, `loki`, `prometheus` and `grafana` in `compose.yaml` under a compose profile, see [Deployment](deployment.md#docker-compose)
- Grafana data sources for Tempo, Loki and Prometheus, with the log to trace link on `trace_id`
- a dashboard for the metrics above, Loki query examples and alert rules, kept in `docs/observability/`

## Correlation

Works today with any OTLP receiver: an error response carries `request_id` in its body and the `X-Request-ID` header, the same id is on every log line of the request and on its request span as the `request_id` attribute, and the log lines carry the span's `trace_id`, so a log line leads to its trace and back. Metrics are not linked to traces (no exemplars). In Grafana, with Tempo, Loki and Prometheus behind it, this becomes one click from an error to its logs and trace; that part is planned.
