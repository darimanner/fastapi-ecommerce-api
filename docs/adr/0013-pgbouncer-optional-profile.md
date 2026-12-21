# ADR-0013: PgBouncer as an optional compose profile

- **Date:** 2026-12-21
- **Status:** Accepted

## Context

Every API process holds its own SQLAlchemy pool (5 connections, 10 more on overflow). Without a pooler the sum over all API processes, the worker and the scheduler must stay below PostgreSQL's `max_connections` (100). Whether a pooler is worth having here was measured, not assumed.

Setup: the repo's image on the compose network (no published-port hop to PostgreSQL), `GET /api/v1/products?limit=20` over the 35 demo products, 20000 requests per run at 50 and 200 concurrent clients, telemetry and rate limit off, PgBouncer 1.26.2 in transaction mode with `default_pool_size=20`, on OrbStack with 8 CPUs shared by the load generator, the API, PostgreSQL and PgBouncer. The load script was a scratch file and is not in the repo. Two runs per cell for 4 workers, one or two for 24, so the numbers are indicative.

| API workers | Path | Requests/s at 50 / 200 clients | PostgreSQL connections | Failures |
|---|---|---|---|---|
| 4 | direct | 450, 403 / 329, 338 | 20 to 23 | 0 |
| 4 | PgBouncer | 433, 348 / 304, 320 | 19 to 20 | 0 |
| 24 | direct | 302 / 288, 312 | 59 at 50 clients, 83 to 89 at 200 | 30 times `FATAL: sorry, too many clients already`, returned as HTTP 500 at the time |
| 24 | PgBouncer | 359 / 294 | 16 to 20 | 0 |

- With 4 workers a pooler saves nothing: queries are short, so each worker only ever holds its own 5 connections (20 in total), and PgBouncer's pool is the same size. It cost about 7 to 9% of the throughput in the paired runs; later runs were noisier.
- With 24 workers the direct path used 59 to 89 of the 100 connections and ran out under load; through PgBouncer it stayed at 16 to 20.
- asyncpg prepares statements per connection. PgBouncer keeps them working in transaction mode only with `max_prepared_statements` above 0 (default 200 since 1.24). With 0, 1652 of 3000 requests failed (`InvalidSQLStatementNameError`, `DuplicatePreparedStatementError`).
- The Python pool, three variants through PgBouncer with 4 workers (requests/s at 50 / 200 clients): the current `QueuePool` 346, 346 / 267, 297; `NullPool` 242, 269 / 254, 224; `QueuePool` without `pool_pre_ping` 347, 422 / 275, 283.

## Decision

An optional compose profile, `pgbouncer`: `edoburu/pgbouncer:v1.26.2-p0` in transaction mode, `default_pool_size=20`, `max_client_conn=1000`, `max_prepared_statements=200`, published on `127.0.0.1:6432` (`PGBOUNCER_PORT`). `make pgbouncer-up` starts it, `make pgbouncer-down` removes it. Nothing uses it by default.

- The app goes through it by pointing `DATABASE__URL` at port 6432. Migrations keep PostgreSQL itself with the new `DATABASE__MIGRATION_URL` (unset: they use `DATABASE__URL`).
- The Python pool stays as it is. `NullPool` is the recipe in SQLAlchemy's docs, but it is for PgBouncer without protocol-level prepared statements; here it opens a connection per request and lost about 25% of the throughput at 50 clients. `pool_pre_ping` stays: dropping it changed nothing measurable, and it is what notices a restarted PgBouncer.
- What changes is what the pool's size means. `pool_size + max_overflow` of every process now counts against PgBouncer's `max_client_conn`, and PostgreSQL's `max_connections` is bounded by PgBouncer's `default_pool_size`. Lowering `DATABASE__POOL_SIZE` is the cheaper first step when only the number of processes is the problem.
- `tests/test_pgbouncer.py` runs the shipped service in a container: one statement, run in two transactions, the second on another server connection, still works; with `max_prepared_statements=0` the same round trip fails.

## Consequences

**Positive:**
- With many API processes the connection count is capped by one setting instead of growing with the number of processes.
- The working configuration, and the reason for each setting, is kept as code with a test, not as prose.

**Negative:**
- No official image exists. The community one is pinned by tag, and `v1.26.2-p0` was 4 days old when pinned, inside the 7 day rule used for dependencies. It is the build of 1.26.2, which fixes 9 CVEs (several allow an unauthenticated crash or hang) that `v1.26.1-p0` still has. Dependabot's `docker-compose` ecosystem watches the tag, with the same 7 day cooldown (Docker Hub gives it the publication date), but it only proposes tags with the same suffix, so a `-p1` rebuild of the same version has to be spotted by hand.
- Session-level features do not work in transaction mode (session advisory locks, `LISTEN`, `SET`). The only lock in `src` is `pg_advisory_xact_lock`, which is transaction-level.
- A single-threaded PgBouncer is a new ceiling at high request rates; it was not loaded that far.
- PostgreSQL running out of connections is answered with 503 (it was a 500 when this was measured). PgBouncer's own limits (`max_client_conn`, `query_wait_timeout`) and the pool's `pool_timeout` are not mapped and still give 500.
- Not run at production scale or on a Linux host.

**Neutral:**
- Through PgBouncer the credentials of the dev database are in the container's environment, as for PostgreSQL itself.

## Alternatives Considered

1. **Only document it, no profile.** Rejected: the settings that matter (transaction mode, prepared statements, `max_client_conn`) were each found by a failure, and a test keeps them from drifting.
2. **`NullPool` in the app, as SQLAlchemy's docs suggest.** Rejected on the numbers above.
3. **No prepared statements on the app side (`prepared_statement_cache_size=0`).** Not measured. It would remove the dependency on `max_prepared_statements`, at the cost of parsing every statement on every call; PgBouncer does the tracking itself since 1.21.
4. **Smaller pools in the app instead of a pooler.** The first thing to try, not a replacement: it does not share connections between processes.
5. **Session pooling mode.** Rejected: a client keeps its server connection until it disconnects, so with long-lived pools there is nothing to share.
6. **Another pooler (pgcat, Odyssey, Supavisor) or an image built from the PgBouncer source.** Not evaluated.
