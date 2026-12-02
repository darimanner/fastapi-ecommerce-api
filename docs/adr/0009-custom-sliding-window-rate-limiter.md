# ADR-0009: A custom sliding window rate limiter on Redis

- **Date:** 2026-12-02
- **Status:** Accepted

## Context

The API needs a per-client limit on every request, and stricter limits on login and registration, where each attempt costs an argon2 hash. The limit has to be shared by all API processes, so the counters live in Redis. It has to send correct `X-RateLimit-*` and `Retry-After` headers, answer with the same problem+json as every other error, and let tests swap Redis like any dependency.

## Decision

A single module, `core/rate_limit.py`: an ASGI middleware for the global limit and a `RateLimit(scope)` route dependency for login and registration. Both count through one Lua script that implements a sliding window counter: the current window's counter plus the previous window's counter weighted by how much of it still overlaps the sliding window. The script checks and increments atomically. Details are in [Rate Limiting](../architecture/rate-limiting.md).

Decided with it:

- Redis down: the global limit fails open (the request passes, `rate_limit.unavailable` is logged), login and registration fail closed (503 through the existing `RedisError` handler).
- The global limit is keyed by client IP only, taken from the ASGI scope; behind a proxy uvicorn's `--proxy-headers` provides it. The limiter never reads `X-Forwarded-For`.
- Login is limited by IP only. There is no per-email limit.

## Consequences

**Positive:**

- About 150 lines that this project owns, with the headers, the error body and the failure modes it wants. No new dependency.
- One Redis round trip per limit, and no race at the limit because the check and the increment are one script.
- Memory is two integers per client and scope, which expire after two windows.
- A client cannot get a double burst at a window boundary, as with a fixed window.

**Negative:**

- The count is an estimate: it assumes the previous window's requests were evenly spread.
- Rejected requests are not counted. A client that keeps hammering does not extend its lockout, but it also costs a Redis call each time.
- A request rejected by a route limit has already used one unit of the global budget, because the global check runs first.
- Failing open means a Redis outage removes the global limit. If Redis hangs rather than refuses, every request waits up to the client's 1 second socket timeout before it passes.
- IP-only keys: clients behind one NAT share a budget, and a client with many addresses gets many. Without a per-email login limit, distributed guessing against one account is not caught. Both are accepted for now; a per-email limit would need a policy for locking out a victim by guessing their address.
- The keys have no hash tag, so the script reads keys in different slots. It works on one Redis node and would fail on Redis Cluster.

**Neutral:**

- Tests cover `hit` against a real Redis and the limits through HTTP. The middleware resolves Redis through `app.dependency_overrides` so tests can replace the client.
- Rate strings (`100/minute`) are parsed into `Rate(limit, window)` when settings load, so a typo fails at startup.

## Alternatives Considered

1. **`slowapi`** - the usual choice for FastAPI, but it is decorator-based and needs a `request` parameter in every endpoint, and its headers and error body would need adapting to the project's problem+json. Rejected: it would not remove much code, and it would not give control over the failure modes.
2. **`fastapi-limiter`** - Redis-backed with a dependency API, but it was close to unmaintained when this was decided, and the fail-open versus fail-closed split and the header values are not ours to control. Rejected.
3. **Another algorithm.** A *fixed window* is one counter and the simplest, but allows twice the limit across a boundary. A *sliding log* (a sorted set per client) is exact, but stores every request and costs more memory and time per check. The sliding window counter keeps the memory of the first and removes most of the burst problem. Rejected both.
