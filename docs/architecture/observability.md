# Observability

> Status: implemented
>
> Exists: structured JSON logs with a request id and trace ids, masked secrets, Prometheus metrics at `/metrics`, OpenTelemetry traces and logs exported over OTLP/HTTP from the API and the Taskiq worker when `TELEMETRY__ENDPOINT` is set, the health endpoints, and a local stack under the compose profile `observability`: OpenTelemetry Collector, Tempo, Loki, Prometheus and Grafana, with provisioned datasources and one dashboard. Not covered: alert rules, span metrics, persistence and authentication of the stack, see [What the stack does not cover](#what-the-stack-does-not-cover).

Three pillars: **logs**, **metrics**, **traces**. Plus health checks.

| Signal | Where it goes today | When |
|--------|---------------------|------|
| Logs | stdout as JSON; OTLP logs to `{endpoint}/v1/logs` | stdout always, OTLP when the endpoint is set |
| Traces | OTLP to `{endpoint}/v1/traces` | when the endpoint is set |
| Metrics | Prometheus text at `GET /metrics`, pulled by a scraper | always |

The stack ([ADR-0011](../adr/0011-observability-stack-under-a-compose-profile.md)): the application exports traces and logs over OTLP to an OpenTelemetry Collector, which routes them to Tempo (traces) and Loki (logs); Prometheus scrapes `/metrics` directly (metrics do not go through the collector, see [ADR-0010](../adr/0010-prometheus-metrics-endpoint.md)); Grafana sits on top. How to run it: [The local stack](#the-local-stack).

## Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `TELEMETRY__ENDPOINT` | unset | OTLP/HTTP base URL of the collector, for example `http://localhost:4318`. Traces go to `{endpoint}/v1/traces`, logs to `{endpoint}/v1/logs`. Unset or empty turns trace and log export off. |
| `TELEMETRY__TRACE_SAMPLE_RATIO` | `1.0` | Share of new traces that are kept, from `0` to `1` (`1.0` keeps all); logs and metrics are never sampled, see [Sampling](#sampling). A number outside the range, or an empty value, stops the app at startup: leave the variable unset or give a number. |
| `LOGGER__LEVEL` | `INFO` | Minimum level of structlog events, for stdout and OTLP alike |
| `LOGGER__DEBUG` | `false` | Colored console output instead of JSON; also shows bound parameters in SQLAlchemy error messages (hidden otherwise) |
| `APP__NAME` | `fastapi-ecommerce-api` | The `service.name` of the API; the worker is `{name}-worker` |

With the endpoint unset nothing is installed: no providers, exporters, instrumentation or export threads, and the log chain has no export step. This was checked at the network level: with a receiver listening on port 4318 and the endpoint unset, two rounds of 33 requests produced no OTLP request; thread names were not inspected. A value that is not a valid URL fails at startup with the other settings errors. The app has no setting of its own for OTLP headers or TLS: the exporters read the standard `OTEL_EXPORTER_OTLP_HEADERS` and `OTEL_EXPORTER_OTLP_CERTIFICATE` variables (and their per-signal forms) from the environment, while `OTEL_EXPORTER_OTLP_ENDPOINT` and the timeout variables are ignored, see [Headers and TLS](#headers-and-tls). Metrics need no configuration.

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

`add_trace_context` adds `trace_id` (32 hex) and `span_id` (16 hex) to the event when a span is current, so the stdout JSON of a request carries the ids of its request span. Outside a span (for example at startup) it adds nothing. A request that [sampling](#sampling) dropped still has these ids, but Tempo has no spans for them.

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

The `fastapi dev` reload of `make run` starts a fresh process each time. Two reloads were checked (7 requests before the first, 5 after the second): every request had its full trace in Tempo and its `request.completed` record in Loki, the log had no "already instrumented" or provider warning, and the metrics counters restarted at 0 with the new process.

### The worker

The Taskiq worker (`core/tasks.py`) starts telemetry in `WORKER_STARTUP` with the service name `{app name}-worker` and stops it in `WORKER_SHUTDOWN`. It instruments SQLAlchemy but not Redis: the broker polls Redis every 2 seconds, so an idle worker would emit a root span for each poll. The sweep body runs in a span named `orders.expire_sweep` (`modules/orders/tasks.py`), so its queries hang under one parent; a worker has no request span otherwise.

Checked with a real `make worker` and `make scheduler` against the stack:

- The sweep trace is in Tempo under the service `fastapi-ecommerce-api-worker`, its children are only SQL spans, and the `orders.expired` log records carry the trace id of the sweep (2 of 2 sweeps).
- No Redis span appeared in 30 minutes of polling.
- The scheduler exports nothing, even with `TELEMETRY__ENDPOINT` set on it: Tempo knows only the API and the worker service.
- A SIGTERM to the taskiq main process 0.05 s after a sweep span ended, well inside the 5 s batch delay, stopped the process 0.8 s later, and the trace and the log record of that sweep were in Tempo and Loki: the shutdown flush works in a real worker.
- A group SIGINT did not hang in 7 of 7 runs: SIGINT sent by a script to the whole process group of `uv run taskiq worker` (five processes: `uv`, the taskiq main process, the multiprocessing resource tracker and two worker processes), the signal a real Ctrl+C delivers to a foreground group, exited with code 0 and every process gone after 0.3 to 1.1 s, with telemetry on or off. A real Ctrl+C in a terminal was not run.
- SIGTERM to the whole group hangs in most runs: 7 of 9 (2 of 3 with telemetry on, 5 of 6 with it off). Both workers exit, while `uv`, the taskiq main process and the resource tracker stay until they are killed. It also happens with `TELEMETRY__ENDPOINT` unset, so telemetry is not the cause. The cause, from a stack sample of a hung main process (taskiq 0.13.0): taskiq's handler for SIGINT and SIGTERM puts a shutdown action on a `multiprocessing.Queue`, whose `put` takes a lock that is not reentrant. `uv run` forwards SIGTERM to its child, so the main process receives it twice almost at once, and the second handler, running inside the first, waits for the lock the first holds. The same group SIGTERM with the venv's `taskiq` started directly, without `uv`, exited in 5 of 5 runs in 1.0 to 1.1 s. This is not fixed here. `make worker` puts `make` above `uv`, and a group SIGTERM to it hung in 4 of 5 runs (`make`, `uv` and two Python processes left). Running the venv's `taskiq` from the recipe (`uv sync`, then `exec .venv/bin/taskiq ...`) still hung in 2 of 9 runs, with `make` and the Python processes left: `make` forwards the SIGTERM to its child as well, which is a second signal again. That workaround was not kept. A real fix is in taskiq's handler (taskiq 0.13.0); no issue is open for it.
- For a deployment this would mean: in a container `taskiq worker` would be the main process without `uv` (the image has none), and `docker stop` would signal that process alone, the case that stopped in 0.4 s and 0.8 s in the local runs (SIGTERM to the main process alone). A worker container was not run here. Signal the `taskiq` process with SIGTERM, or send SIGINT to the group (run; SIGINT to the main process alone was not run), rather than sending SIGTERM to the process group of `uv run taskiq worker`.

### Sampling

`TELEMETRY__TRACE_SAMPLE_RATIO` sets the share of traces that are kept; the default `1.0` keeps all of them. This is head sampling in the app: the decision is made when a trace starts, by `ParentBasedTraceIdRatio` on the tracer provider, and a trace that is not kept is not exported.

- **The rule.** A request or task without a parent is kept when the lower 64 bits of its trace id are below `ratio * 2**64`: `0` keeps none and `1` keeps all (20000 root spans each: 0 and 20000 recorded). A request that arrives with a `traceparent` follows its caller: a sampled caller is kept even at ratio `0`, an unsampled one is dropped even at `1.0`, so anything in front of the API that always sets the sampled flag overrides the ratio.
- **API and worker.** Both read the same setting; there is no separate worker ratio. The worker's sweep span is a root span and follows the ratio: at ratio `0` a real worker produced no sweep trace in Tempo while its `orders.expired` log record arrived in Loki, and with the ratio unset the sweep traces came back. The scheduler exports nothing.
- **Logs and metrics are not sampled.** At ratio `0.1`, two runs of 500 requests each: all 500 `request.completed` records in Loki both times, and `/metrics` counted every request. At ratio `0`, 200 requests: 200 records in Loki, 200 counted in `/metrics`, 0 traces in Tempo.
- **Counts are not exact.** At ratio `0.1`, two runs of 500 requests gave 39 and 51 traces in Tempo (50 expected; the number is binomial, standard deviation about 6.7).
- **A log line can carry a trace id that Tempo does not have.** A request that is not kept still has a trace id and a span id (its span exists but does not record), so its log lines carry them, and the trace behind them is empty: looked up by id in Tempo, an unsampled request answered 200 with 0 spans and a sampled one returned 6 spans. The click on "View trace" in Grafana was not tried for such a line.
- **The standard sampler variables are ignored.** `OTEL_TRACES_SAMPLER` and `OTEL_TRACES_SAMPLER_ARG` do nothing, because the sampler is passed to the provider explicitly (a test sets `OTEL_TRACES_SAMPLER=always_off` and the span is still exported). Use the setting.
- **Errors and slow requests are sampled like the rest.** The decision comes before the outcome is known. Keeping every error and every slow trace is tail sampling: it needs the `tail_sampling` processor of the collector contrib distribution (the stack runs the core `otel/opentelemetry-collector` image) and is not set up here.

No ratio is recommended: the default keeps every trace, which suits a local stack. What the runs in [Limits](#limits-and-known-gaps) show for lower ratios, measured with the former 512-item queue (2048 lost nothing in the later runs): ratio `1.0` lost 1.25% of the request traces at a median of 289 requests/s and ratio `0.1` lost 0.15% of the traces it kept at a median of 329. For CPU, ratio `1.0` cost 0.515 ms per request more than telemetry off and ratio `0.1` was not separable from off; in the paired comparison ratio `1.0` used more CPU per request than ratio `0.1` in 8 of 8 rounds, by 0.21 to 1.05 ms.

### Dead collector and shutdown

Both exporters use a 2 second timeout (the SDK default is 10 s, and no `OTEL_EXPORTER_OTLP_*TIMEOUT` variable changes it: the explicit value wins) and both batch queues hold 2048 items, four export batches. A dead collector does not fail requests or startup: export runs on the batch threads, and what does not fit in a queue is dropped. On shutdown both providers flush their queues at the same time and the app gives up on them after 4 s (`SHUTDOWN_TIMEOUT` in `telemetry.py`; the abandoned drain runs on daemon threads and does not hold the process). Only a dead collector gets near the limit: a live one takes the queue in milliseconds. Time from the stop signal to the end of the shutdown with real exporters, one setup per row:

| Collector | Setup | Shutdown |
|-----------|-------|----------|
| closed port (connection refused) | 3000 spans and 3000 log records queued (the dead-collector test), 3 runs | 4.0 s each |
| blackhole (accepts, never answers) | the same 3000 spans and 3000 log records, 3 runs | 4.0 s each |

The whole process of that script lived 4.9 to 5.0 s, about 0.9 s of it startup. With the old queue of 512 a closed port took 1.1 to 2.3 s, because one batch was all there was to drain; the larger queue trades that for a flat 4 s with any dead collector, in exchange for no drops under load (see [Limits](#limits-and-known-gaps)).

Under traffic an export is usually in flight when shutdown begins, and the 4 s limit includes waiting for it. `docker stop` of the API image under load (20 connections, `docker stop` at second 5, the container on the compose network, the dead collector on the host):

| Collector | `docker stop` wall time | Runs |
|-----------|-------------------------|------|
| telemetry off | 0.62 to 0.80 s | 6 |
| closed port | 1.63 to 2.15 s | 6 |
| blackhole | 3.93 to 4.39 s | 6 |

The stop grace should stay above about 6 s (the longest stop measured was 4.39 s); the 10 s default of `docker stop` covers it. Local uvicorn exits with code 143 after a SIGTERM (the graceful shutdown completes, then uvicorn re-raises the signal); in the container, where uvicorn is PID 1, the exit code is 0. The SDK logs failed exports on stdout; those lines are not exported again.

A local uvicorn started with `uv run` and stopped with a group SIGTERM sometimes took 6.9 to 16 s instead of 4.2 s: 5 of 9 and 3 of 8 runs with a closed port, 1 of 24 with telemetry off. Those stops are not the drain. The log and a dump of the asyncio tasks 2.5 s into the stop showed uvicorn still waiting for in-flight requests, which were waiting for new PostgreSQL connections that had been opening for seconds. The same happens without the app: 15 concurrent `asyncpg.connect` calls to the compose database, 60 rounds, took over 1 s in 29 of 900 connects and up to 5 s with `ssl=disable` (0.37 s at most with SSL on, though a stalled connect was also caught inside the SSL negotiation in the app), a pattern of lost SYN packets at the published database port of Docker on macOS (OrbStack), not confirmed and not pursued further. It does not depend on telemetry and does not happen on the compose network, where the container runs above showed no outlier.

A stopped Tempo is a different case: the collector sits in between and retries. With Tempo stopped for 31 s while the API served requests, all 80 requests sent during the outage and shortly after it had their trace in Tempo afterwards, the collector logged `Exporting failed. Will retry the request after interval.` for traces only, and the API did not notice. A Loki outage, the retry limits and restarts are in [Outages and restarts](#outages-and-restarts). A collector that is stopped (not Tempo) loses what the app sends meanwhile: spans sent while it was down never arrived, spans after its restart did.

### Headers and TLS

The app passes only the endpoint and the 2 second timeout to the exporters, so everything else comes from the standard OpenTelemetry environment variables. Tested against a local receiver, one self-signed certificate, the API started with each variable:

| Variable | Effect |
|----------|--------|
| `OTEL_EXPORTER_OTLP_HEADERS` | works for traces and logs (`authorization=Bearer ...` arrived on both) |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` (and the `LOGS` form) | works for that signal and replaces the generic headers there instead of merging with them; only the traces form was run |
| `OTEL_EXPORTER_OTLP_CERTIFICATE` | works for both signals: with `TELEMETRY__ENDPOINT=https://...` and a self-signed certificate, export fails with `SSLCertVerificationError` until this points at the certificate |
| `OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE` (and the `LOGS` form) | works for that signal only: with only the traces one set, traces arrived and logs failed; only the traces form was run |
| `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE` and `OTEL_EXPORTER_OTLP_CLIENT_KEY` (mTLS) | work for both signals: against a receiver that required a client certificate, both signals failed without them (`CERTIFICATE_REQUIRED`, no request reached the receiver) and both arrived with them. The `TRACES_` forms of both: traces arrived, logs failed; the `LOGS` forms were not run |
| `OTEL_EXPORTER_OTLP_COMPRESSION` | `gzip` and `deflate` both work for both signals (the receiver decoded the bodies). `OTEL_EXPORTER_OTLP_TRACES_COMPRESSION=gzip` compressed traces only and the `LOGS` form logs only; `deflate` was run with the generic variable only |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | ignored: `TELEMETRY__ENDPOINT` wins, and without it nothing is installed |
| `OTEL_EXPORTER_OTLP_TIMEOUT` and the per-signal forms | ignored: the explicit 2 s wins |

The mTLS and compression rows were run with a scratch CA and a local TLS receiver that required a client certificate (Python 3.14.5, opentelemetry exporter 1.46.1). `gzip` was also run through the real collector: for three requests Loki and Tempo each had the record and the trace of every request. One gotcha: Python 3.13 and later verify server certificates in strict mode. In the first run the server certificate, made with plain `openssl req` and `openssl x509 -req` (which build made it was not recorded), was rejected with `SSLCertVerificationError ... Missing Authority Key Identifier`. The certificates that worked were made with an extension file: `subjectKeyIdentifier=hash`, `authorityKeyIdentifier=keyid`, `basicConstraints=critical,CA:FALSE` and a `keyUsage` on the server certificate, and a CA with a critical `basicConstraints` and a `keyUsage`. With both openssl builds installed on the test machine, plain commands were not enough: a later check with Python 3.14.5 rejected plain certificates from each of them. OpenSSL 4.1.1 adds the key identifiers to the certificate it signs, but its CA has no `keyUsage` (`CA cert does not include key usage extension`), and LibreSSL 3.3.6 (macOS `/usr/bin/openssl`) adds no extensions at all (`invalid CA certificate`). `openssl verify -x509_strict` from OpenSSL 4.1.1 rejected its own plain set for the same reason and accepted the working set; LibreSSL's accepted both, so it is no pre-check. The earlier self-signed test passed because a self-signed certificate is not checked for an Authority Key Identifier. The stack in this repository speaks plain HTTP on loopback and needs none of this.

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

The registry is per process. With `uvicorn --workers N` each scrape would hit a random worker and counters would jump between scrapes, so run one process per container and scale with containers (the image `CMD` does). Measured with `uvicorn --workers 2`: after 200 requests on fresh connections, ten scrapes of the same counter read 194, 194, 194, 6, 6, 6, 194, 194, 6, 194. Both processes still export traces and logs (each holds its own connection to the collector, and Tempo and Loki had 200 of 200 traces and records). The Taskiq worker has no metrics endpoint: an idle worker and a dead one look the same from metrics.

## Health Checks

Two endpoints, not in the OpenAPI schema, not counted in metrics and not traced:

- `GET /health/live`: the process answers. Always 200 with `{"status": "ok"}`. The image `HEALTHCHECK` probes it, and a Kubernetes liveness probe would use it.
- `GET /health/ready`: runs `SELECT 1` through a database session with a 2 second timeout. 200 with `{"status": "ok"}`, or 503 problem+json ("Database is unreachable").

Readiness checks the database only, on purpose. A Redis outage fails open: catalog reads keep working with `total: null`, and the global rate limit passes requests (the routes that need Redis, such as login and registration, answer 503, but they are a few routes). A readiness check on Redis would pull every pod out of the load balancer for a dependency the API can live without. There is no broker check either: the API never starts a broker.

- **Liveness fail**: Kubernetes restarts the pod
- **Readiness fail**: removes the pod from the load balancer but does not kill it (gives it time to recover)

## Limits and known gaps

- **Exceptions are exported as they are.** `mask_secrets` only masks event fields. Exception messages and stack traces reach OTLP unmasked in log records (`exc_info`) and as `exception` events on spans that SQLAlchemy, Redis and the sweep mark as failed. FastAPI's own server span does not record exceptions. SQLAlchemy hides bound parameters in error messages unless `LOGGER__DEBUG` is true, so keep debug off wherever the endpoint is set.
- **Probe and scrape logs are still exported.** `request.completed` for `/health/*` and `/metrics` is logged and exported; only the span and the metrics skip them. With Prometheus scraping every 15 s, an idle API shows one log line per scrape in the dashboard's Logs panel.
- **Queues can still drop with a slow or dead collector.** What does not fit in the 2048-item queues is dropped. The queue was 512, the size of one export batch, until a load run showed it was too small even for a live collector on the same machine: eight runs of 20000 `GET /api/v1/products?limit=20` over 50 connections (rate limit off, ratio `1.0`, 179.8 to 387.5 requests/s, median 289.4) had 1.25% of the request traces missing in Tempo (2196 of 175999 requests), while Loki had every `request.completed` record; with ratio `0.1`, 0.15% of the kept traces (26 of 17598). A request makes 8 spans here, and the loss is counted in spans received by Tempo (`tempo_distributor_spans_received_total`), because Tempo's trace search does not limit by time. With 512 the same load, from a slower client (101 and 194 requests/s, 20000 requests, ratio `1.0`), lost 0.28% and 0.33% of the spans and the SDK logged 6 to 11 `Queue is full` lines. With 2048, two runs (252 and 235 requests/s) lost none (160000 of 160000 spans each, no such lines). Two runs per queue size is a small sample, and the faster rate of the first measurement was not reproduced. See [Sampling](#sampling).
  - **Likely cause (read from the SDK source, not tested).** The queue holds 512 items (`MAX_QUEUE_SIZE` in `core/observability/telemetry.py`) and the export batch size is the SDK default, also 512. In the installed SDK (opentelemetry-sdk 1.46.1) a span is dropped when the queue is at its maximum, and the export thread is woken when the queue length reaches the batch size. With both at 512 the thread is woken only when the queue is already full, and under load the export thread also competes for the GIL with the busy event loop. A larger queue or a smaller batch size was not tried, so whether either removes the loss is not known. The `Queue full` lines below show that the app's queue dropped spans in these runs; whether the collector and Tempo lose any as well was not checked.
  - **The log line.** A `Queue full, dropping Span.` line in the app's output means some spans were dropped. It is not a count: the SDK logs it at most once per 20 s. The runs above had 5 to 7 such lines per run at ratio `1.0` and 3 to 5 at `0.1`; all 75 said `Span` and none said `Log`. The SDK's duplicate filter could hide a `Log` line in a 20 s window that already had a `Span` line, so the evidence that no log record was lost is the Loki count, not the missing lines.
  - **Why the sizes stay.** Shutdown drains the queue at one export attempt per batch. A smaller batch size (256) or a bigger queue (1024) would mean two attempts per signal, and with a dead collector each attempt takes up to 2 s: by that arithmetic (not measured) `docker stop` of a loaded API would go from 5.3 to 5.8 s to about 9 to 10 s, at the edge of the 10 s grace period. Making room in the queue without that cost would be a design change (shutting the two providers down in parallel, or a separate shutdown timeout); it is not made. A lower ratio reduces the loss but does not remove it.
- **The cost of telemetry under load is only partly established.** CPU time of the server process per request (user plus system, read with `psutil`), one fresh uvicorn process per run: 2000 warm-up requests, then 20000 `GET /api/v1/products?limit=20` over 50 keep-alive connections, rate limit off, the whole stack up for every run (telemetry off included), Apple M1 Pro (10 cores) under OrbStack, client on the same machine. Eight rounds, each configuration once per round in a rotating order. With telemetry on, the collector was live and logs were exported in all three:

  | Configuration | CPU ms per request, median (min to max) | Median difference to off |
  |---------------|------------------------------------------|--------------------------|
  | telemetry off | 2.451 (1.855 to 2.504) | |
  | on, ratio `1.0` | 2.966 (2.611 to 3.615) | +0.515 ms (+21.0%) |
  | on, ratio `0.1` | 2.565 (2.230 to 2.712) | +0.114 ms (+4.6%), not separable from off |
  | on, ratio `0` | 2.650 (2.477 to 3.007) | +0.199 ms (+8.1%), no reliable figure |

  - **Ratio `1.0` costs more than off, and the difference is separable from the noise.** Every `1.0` run (lowest 2.611) is above every off run (highest 2.504), and it was higher in 8 of 8 rounds, by 0.38 to 1.32 ms in the paired comparison.
  - **Ratio `0.1` is not separable from off.** It was higher in 6 of 8 rounds and lower in 2, paired differences -0.13 to +0.38 ms. Its cost is not shown to be above zero, and from these data it is not above about 0.4 ms per request (about 15% of off).
  - **Ratio `0` has no reliable figure.** It was higher than off in 8 of 8 rounds, but the ranges overlap, and its median is above that of `0.1` although it does less work (the same logs, no spans). `0.1` and `0` cannot be told apart. Read the gap as "log export and non-recording spans cost somewhere between 0 and about 0.7 ms per request here", not as a figure.
  - **Requests per second is not a measure of cost here.** It ranged from 154.5 to 387.5 across the 32 runs, and telemetry off, with the lowest CPU per request, had the lowest median (218.2, against 289.4, 328.8 and 281.8 for `1.0`, `0.1` and `0`). The server used a median of 0.5 (off) to 0.9 (ratio `1.0`) cores, so it was not CPU-bound; the likely bottleneck is the single-process Python load client, which was not measured.
  - **Caveats.** The machine was not quiet: the load average was 2.36 before the runs and 3.4 to 20.9 at the end of individual runs (the server and client are part of it). The client's CPU was not measured. The metrics middleware has no switch and is on in all configurations, so its cost is not separable.
- **`DeprecationWarning` from FastAPI.** FastAPI 0.159.1 imports `opentelemetry._logs`, which OTel 1.46 deprecates. It shows as one warning in the pytest run, is hidden by Python's default filters elsewhere, and becomes an import error only if OTel removes the module before FastAPI moves. The app's own code uses `opentelemetry.logs`.
- **Metrics:** per process, and `/metrics` is unauthenticated, see [Metrics](#metrics-prometheus).

## The local stack

The stack lives in [`compose.yaml`](../../compose.yaml) under the profile `observability`, with its configs in `observability/`. A plain `make up` or `docker compose up` still starts only PostgreSQL and Redis, see [Deployment](deployment.md#docker-compose). The reasons for the layout are in [ADR-0011](../adr/0011-observability-stack-under-a-compose-profile.md).

```bash
make up                                                 # PostgreSQL and Redis
make migrate
make obs-up                                             # the stack; returns when Prometheus and Grafana are healthy
TELEMETRY__ENDPOINT=http://localhost:4318 make run     # the API, on the host
TELEMETRY__ENDPOINT=http://localhost:4318 make worker  # optional: worker traces and logs
```

Instead of the variable, uncomment the `TELEMETRY__ENDPOINT` line in `.env` (it is in `.env.example`). The first `make obs-up` pulls the five images. Then open Grafana at http://127.0.0.1:3000 (the dashboard "E-commerce API" in the folder "E-commerce"; `http://localhost:3000` redirects there, because Grafana answers only to the host name `127.0.0.1`) and Prometheus at http://127.0.0.1:9090. These are the default ports: every host port has a variable (`GRAFANA_PORT`, `PROMETHEUS_PORT`, `OTLP_PORT`, `POSTGRES_PORT`, `REDIS_PORT`, and `APP_PORT` for the dev server), see [Ports](deployment.md#ports). `make obs-down` removes the five stack containers and keeps PostgreSQL and Redis; `make down` removes everything. `make host-metrics-up` adds two exporters on top of the stack, see [Host metrics](#host-metrics).

The API runs on the host, so Prometheus (in a container) scrapes it at `host.docker.internal:8000/metrics` (the port is `APP_PORT`). That works with the default dev server on `127.0.0.1` on OrbStack. On Linux (run on Docker Engine 29.1.3) `host-gateway` is the address of `docker0` (`172.17.0.1` there), so a dev server on loopback leaves the target `down` with `connection refused`. `make run BIND_HOST=172.17.0.1` fixes it, and a request from the Mac hosting the VM to the VM's own network address on that port was refused (reaching `172.17.0.1` through a static route was not checked); `BIND_HOST=0.0.0.0` also works but the dev server and `/metrics` then answered the same request. A firewall that denies incoming traffic needs a rule for the compose network's subnet. Docker Desktop for Mac is not installed on the test machine and was not run. Details, the commands and what was not checked: [Deployment](deployment.md#docker-compose).

If a port is already in use on the host, move it with its variable and run `make obs-up` again, for example `GRAFANA_PORT=3001 make obs-up`. On OrbStack a host process holding the port is silent: with one on `127.0.0.1:3000`, `make obs-up` exited 0 and Grafana was healthy, but the URL served the other process. On Docker Engine on Linux `make obs-up` exits 2 with "address already in use" (host process) or "port is already allocated" (another container) and leaves the stack half started; the rerun with a free port fixes it without `make obs-down`. The messages and the variables are in [Ports](deployment.md#ports).

### Services

| Service | Image | Role | Published |
|---------|-------|------|-----------|
| `otel-collector` | `otel/opentelemetry-collector:0.167.0` | receives OTLP/HTTP from the app and forwards traces to Tempo and logs to Loki | `127.0.0.1:4318` |
| `tempo` | `grafana/tempo:3.1.2` | trace storage, monolithic mode (`-target=all`, no Kafka), local disk | nothing |
| `loki` | `grafana/loki:3.7.11` | log storage, single binary, local disk, TSDB schema v13, no authentication | nothing |
| `prometheus` | `prom/prometheus:v3.17.0` | scrapes `/metrics` every 15 s (job `ecommerce-api`) | `127.0.0.1:9090` |
| `grafana` | `grafana/grafana:13.4.0` | datasources and the dashboard, provisioned from files | `127.0.0.1:3000` |

Every published port is bound to `127.0.0.1`, and the ports above are the defaults of their variables. The images are pinned to tags (a tag can be moved): Grafana 13.4 logs a deprecation warning for the anonymous Admin role (`auth.anonymous.org_role`), it still works in this version, and a later version may limit anonymous users to Viewer, so the stack stays on the pinned version.

```
app, worker --OTLP/HTTP :4318--> otel-collector --OTLP gRPC--------------------> tempo
                                       |
                                       +------OTLP/HTTP, Loki's native /otlp--> loki
prometheus --scrape host.docker.internal:$APP_PORT/metrics--> app
grafana --queries--> prometheus, tempo, loki
```

- **Collector** (`observability/otel-collector.yaml`): receiver `otlp` (HTTP only, port 4318), processors `memory_limiter` (256 MiB) and `queue_batch`, exporters `otlp_grpc` to `tempo:4317` and `otlp_http` to `http://loki:3100/otlp`. It has no metrics pipeline. The app sees one endpoint, so a backend can be swapped in the collector without an app change.
- **Loki** keeps `service_name` as the only index label. `trace_id`, `span_id`, `severity_text` and the event attributes (`request_id`, `path`, `status`, ...) are structured metadata, the log body is the event text (`request.completed`). Nothing else is indexed.
- **Tempo** publishes nothing, so only the collector and Grafana reach it. It runs without Kafka and without the metrics generator.
- **Prometheus** keeps its data on a 256 MiB tmpfs and has one scrape job for the app (two more find the exporters of the `host-metrics` profile). The container has `extra_hosts: host.docker.internal:host-gateway`, so the name also resolves on Linux. The target (`host.docker.internal:${APP_PORT:-8000}`) is not in `prometheus.yml`, which cannot read variables: it is inline `configs` content in `compose.yaml` that `file_sd_configs` points at, and the service has a label with the `APP_PORT` value so that `make obs-up` recreates Prometheus when the port changes.
- **Grafana** gets anonymous access with the Admin role, the login form off and sign-up off, on a port that is bound to loopback only, and it answers only to the host name `127.0.0.1` (`GF_SERVER_DOMAIN` with `GF_SERVER_ENFORCE_DOMAIN`; other names get a redirect, except `/api/health`, which answers 200 to any name). It is for local use, see [Security](security.md#local-observability-stack).
- Healthchecks exist for Prometheus and Grafana only: the other images have no shell. `make obs-up` therefore waits for those two, but it cannot see a collector, Tempo or Loki that exits right after the start; `docker compose --profile observability ps` shows it.

### Dashboard

`observability/grafana/dashboards/ecommerce-api.json`: uid `ecommerce-api`, title "E-commerce API", last 15 minutes, refresh 10 s. The `service` variable (multi-select, default All) lists the `service_name` values from Loki, which are the API and the worker; it filters the Logs and traces rows only, because the worker has no `/metrics`.

| Row | Panels |
|-----|--------|
| Traffic | requests per second by route, responses per second by status |
| Latency | p50, p95 and p99 of all requests, p95 by route |
| Errors | 5xx ratio over the selected range, rate limiter hits (429 per second) |
| Business | orders created per minute and in the range, stock reservation failures per minute |
| Resources | database connections checked out (sampled at scrape time, so usually 0 under light traffic) |
| Logs and traces | Loki logs of the selected services, a TraceQL table of traces slower than 200 ms (root span's service, at most 20 rows) |

Things to know when reading it:

- Prometheus never counts the first increment of a new label set (`rate` and `increase` need two samples), so the first 5xx or 429 of a route does not show in the 5xx ratio and 429 panels.
- Tempo search lags 10 to 40 s behind a trace that was just sent, so the slow traces table does too.
- With no traffic in the range the 5xx ratio shows "no traffic" and the quantile panels show gaps.
- The traces table holds at most 20 traces: with All selected and many slow API traces (a load test filled it), the worker's traces can be pushed out; select the worker to see them.
- `tests/test_dashboard.py` checks the metric names, label names and datasource uids of the dashboard; what the panels show was checked live against the running stack, with and without traffic.
- A flat zero can also mean that the app is not being scraped. With the target down, the 429 panel shows 0 (`or vector(0)`), "Orders created in range" shows 0 and the 5xx ratio says "no traffic"; no panel shows `up`. Check Prometheus under Status, Targets (http://127.0.0.1:9090/targets).
- The dashboard is provisioned from the JSON file and cannot be saved from the UI. A running Grafana picks up an edited dashboard JSON in about 10 s. After changing any other file under `observability/`, run `make obs-down && make obs-up`: that was measured for the dashboard provider file, which is read when Grafana starts; that the datasource provisioning and the collector, Tempo, Loki and Prometheus configs are also read only at start is reasoned, not run.

### Host metrics

> Status: implemented. Run on OrbStack only, where both exporters see the Linux VM; not run on a Linux host.

The profile `host-metrics` adds two exporters to the stack. It is not started by `make up` or `make obs-up`.

```bash
make host-metrics-up    # the stack and the two exporters; returns when all are healthy
make host-metrics-down  # removes only the two exporters, the stack keeps running
```

| Service | Image | Role | Published |
|---------|-------|------|-----------|
| `node-exporter` | `quay.io/prometheus/node-exporter:v1.13.1` | CPU, load, memory, filesystems and disk I/O of the host; `pid: host` and `/` mounted read-only at `/host` with `--path.rootfs=/host` | nothing |
| `cadvisor` | `ghcr.io/google/cadvisor:v0.61.1` | CPU, memory and network of every Docker container; mounts `/`, `/var/run`, `/sys` and `/var/lib/docker` read-only, collects every 15 s instead of every second, Docker containers only, no container labels as metric labels | nothing |

Prometheus scrapes both over the compose network (jobs `node-exporter` on port 9100 and `cadvisor` on 8080). The jobs use DNS discovery on the service names, so while the profile is off the names do not resolve: there are no targets and no permanently red rows. After `make host-metrics-down` the Targets page lists only `ecommerce-api`, and Prometheus logged no DNS error. The dashboard `host.json` (uid `host`, title "Host", folder "E-commerce") has a Host row (CPU usage, load average against the core count, memory used and total, disk usage by device, disk throughput) and a Containers row (CPU, memory, network received and sent, per container name). `tests/test_dashboard.py` checks its series and label names against the list of series that were queried on the running exporters; all 14 queries returned data on the running stack and the dashboard was opened in Grafana.

Things to know:

- **Linux hosts only in practice.** On Docker Desktop and OrbStack the exporters see the Linux VM that runs Docker, not the Mac: its cores, memory and disks. That is how it was run here.
- **No host-wide network panel.** node-exporter runs on the compose network, so `node_network_*` describes its own interface: the query returned two interfaces, its `eth0` and `lo`. Upstream runs it with `network_mode: host` for host traffic, which would mean either a port on the host or a scrape through `host.docker.internal` (on OrbStack that name is the Mac, not the VM), so the profile does without. Network is charted per container from cAdvisor; a container on the host network, or one that shares another's network, reports nothing.
- **cAdvisor needs the containerd socket.** Since 0.61 its Docker support registers only when it reaches containerd, at `/run/containerd/containerd.sock` by default. With the containerd that dockerd runs itself (OrbStack, Docker Desktop) that socket does not exist: the log says `Registration of the docker container factory failed`, and every series has an empty `name`, so the container panels are empty. `CONTAINERD_SOCKET=/var/run/docker/containerd/containerd.sock` fixes it (set in the shell or `.env`; on OrbStack 9 named containers appeared). The default path, for a host with its own containerd service, was not run on a Linux host.
- **The mount of `/var/run` reaches the Docker API.** `:ro` limits writes to files, not what a client does through `docker.sock`. See [Security](security.md#local-observability-stack).
- **The filesystem panel is per device.** On OrbStack no mount point is `/` (22 mounts, 6 of them on `/dev/vdb1`), so mounts of one device are folded into one series and `tmpfs` is left out. That device list differs on a real Linux host, where the panel was not seen.
- **Prometheus must be restarted for the new jobs** (`docker compose restart prometheus`) when it was started before this profile existed: its config is a file that Prometheus reads at start.

### Outages and restarts

Run against the running stack with the API on the host (one process) and a steady stream of requests, counting afterwards what Loki and Tempo hold. Tempo counts were taken at least 40 s after the traffic stopped, because its search lags 10 to 40 s behind.

- **Loki stopped for 67 s** (`docker stop`, then `docker start`; `GET /api/v1/brands` every 100 ms, 1577 requests, none failed). Loki had 1577 of 1577 `request.completed` records afterwards, including every record written during the outage, and Tempo had 1577 of 1577 traces. The collector logged 45 lines `Exporting failed. Will retry the request after interval.` (one `HTTP Status Code 503` while Loki shut down, 44 `no such host` for the stopped container) with retry intervals growing from about 5 s to 37 s. It did not restart and used 36.9 to 42.1 MiB against its 256 MiB `memory_limiter`. The API logged no export failure: it talks only to the collector.
- **The retry limits are the exporter defaults.** `observability/otel-collector.yaml` sets no `retry_on_failure` or `sending_queue`, so the defaults of the exporter apply: retries for up to 5 minutes and an in-memory queue of 1000 batches. The outage above is well inside both. An outage longer than 5 minutes, or a restart of the collector, should lose data; that follows from the defaults and was not run. Records written during an outage can arrive up to one retry interval (up to about 45 s) after Loki is back; the arrival time was not measured.
- **Restarts** (`docker compose --profile observability restart <service>` under the same traffic, 537 to 766 requests each, none failed):
  - Tempo: ready 10.8 s after the command started. It did not exit on its own and was killed at the 10 s stop timeout (its log shows `failed to complete block` while it cut the WAL). 708 of 708 traces afterwards, including those sent while it was down, and 708 of 708 logs.
  - Loki: `/ready` answered `ready` 16.6 s after the command started (Loki reports not ready for about 15 s after a start). 766 of 766 logs and 766 of 766 traces.
  - Grafana: `/api/health` answered 200 after 3.5 s, the three datasources reported healthy at 3.6 to 3.7 s and the dashboard loaded. 537 of 537 logs and traces.
  - The collector process itself was not restarted and reconnected each time on its own: 7 error lines for the Tempo restart, 1 for Loki, 0 for Grafana. What its in-memory queue holds when the collector itself restarts was not tested.
- **Data from before a restart was still there.** After the Tempo restart a trace from before it (7 spans) and all 1577 traces of the Loki outage run were in Tempo; after the Loki restart all 1577 records of that run were in Loki. `docker compose restart` keeps the container's filesystem, where Tempo and Loki keep their data. Removing the containers drops it, see below. Prometheus was not restarted in these runs.

### What the stack does not cover

- **No persistence beyond a container's life.** There are no named volumes: Prometheus data is on a 256 MiB tmpfs, Tempo, Loki and Grafana keep theirs in the container's own filesystem. A restart of those containers keeps the data (checked for Tempo and Loki, see [Outages and restarts](#outages-and-restarts); Grafana's provisioned datasources and dashboard came back), but removing them drops it: `make obs-down`, `make down` and a recreate drop all of it (the PostgreSQL volume is separate and untouched). A restart of the Prometheus container empties its data. There are no retention settings.
- **No alert rules, no span metrics** (the Tempo metrics generator is off), no exemplars: metrics are not linked to traces.
- **No authentication:** Grafana is anonymous Admin, Loki and Tempo have no authentication, and the collector's OTLP port accepts anything. All of it is reachable from the local machine only.
- **Long outages.** Tempo stopped for 31 s and Loki for 67 s lost nothing, see [Dead collector and shutdown](#dead-collector-and-shutdown) and [Outages and restarts](#outages-and-restarts). The collector holds queued data in memory under its `memory_limiter`, so an outage longer than its retries (5 minutes by default) or a restart of the collector can drop data; that was not run.

## Correlation

An error response carries `request_id` in its body and the `X-Request-ID` header, the same id is on every log line of the request and on its request span as the `request_id` attribute, and the log lines carry the span's `trace_id`, so a log line leads to its trace and back. This works with any OTLP receiver. Metrics are not linked to traces (no exemplars).

In Grafana, with the stack above, it is one click each way, checked in the browser:

- **Log to trace:** the Loki datasource has a derived field on `trace_id`. `trace_id` is structured metadata and not part of the line, so the field matches the label by name. Expand a line in the Logs panel (or in Explore) and press "View trace" to open the trace in Tempo.
- **Trace to logs:** the Tempo datasource has trace-to-logs to Loki, with `service.name` mapped to the label `service_name` and a time range from one minute before the span starts to one minute after it ends. "Logs for this trace" opens the log lines of that trace (for a request answered by the rate limiter: its `request.completed` and `rate_limit.exceeded` lines).
- **From a request id to a trace:** the TraceQL query `{ span.request_id = "<X-Request-ID value>" }` on the Tempo datasource finds the request, and the same id is structured metadata on its log lines in Loki.
