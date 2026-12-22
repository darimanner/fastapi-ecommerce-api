# Rate Limiting

> Status: implemented
>
> Exists today: a global per-IP limit on `/api/` and stricter limits on login, registration and demo accounts, all in `core/rate_limit.py`. Not built: limits per user or per email, a per-route limit on anything else, and Redis Cluster support.

The choice of a custom limiter over a library is in [ADR-0009](../adr/0009-custom-sliding-window-rate-limiter.md).

## How it works

Two parts in one module, both counting through the same function, `hit(redis, key_prefix, rate, now)`:

- `RateLimitMiddleware` (ASGI, registered in `create_app()`) applies the `default` limit to every request whose path starts with `/api/`. `/health/*`, `/docs` and `/openapi.json` are not limited.
- `RateLimit("login")` and `RateLimit("registration")` are route dependencies on `POST /api/v1/auth/login` and `POST /api/v1/auth/register`. They apply a stricter limit on top of the global one. `RateLimit("demo_accounts")` does the same for `POST /api/v1/demo/accounts`, which exists only on the [live demo](deployment.md#live-demo).

The middleware is added before `request_context`, so it sits inside it and a 429 is logged with a request id. `MetricsMiddleware` is outermost, so a 429 is also counted in `http_requests_total`.

A request to a limited route is counted twice: once against the global budget, then against the route's own. The global check runs first, so a request rejected by a route limit has already used one unit of the global budget.

## Algorithm: sliding window counter

A fixed window lets a client send `limit` requests at the end of one window and `limit` more at the start of the next. A sliding log fixes that but stores every request. The sliding window counter keeps one integer per window and estimates the sliding count from two of them:

```
elapsed = now % window
weight  = 1 - elapsed / window
count   = current_window_count + previous_window_count * weight
```

If `count >= limit` the request is rejected and nothing is incremented. Otherwise the current window's counter is incremented and the request is allowed.

The estimate assumes the previous window's requests were spread evenly, so the count is approximate: it over-counts when that traffic came early in the previous window and under-counts when it came late.

Read, check and increment run as one Lua script (`register_script`), so concurrent requests cannot both pass the check at `limit - 1`. Rejected requests are not counted, so a client that keeps retrying does not extend its own lockout.

### Keys

```
rate_limit:{scope}:{client_ip}:{window_index}      window_index = int(now // window)
```

`scope` is `default`, `login`, `registration` or `demo_accounts`. The script reads the current and the previous index. The current key gets `EXPIRE 2 * window` on every increment, so an idle client's keys disappear after two windows. The keys have no hash tag, so the script touches two keys that may live in different slots: this targets a single Redis node, not Redis Cluster.

### Client IP

The key uses `scope["client"][0]`, or `unknown` when the server gives no client address. An IPv6 address is replaced by its `/64` network (`2001:db8:0:1::/64`), because one client usually controls a whole `/64` and a full-address key would hand it 2^64 budgets and inflate the key count. An IPv4-mapped IPv6 address (`::ffff:1.2.3.4`, as a dual-stack socket reports IPv4 clients) is keyed by the IPv4 address. IPv4 addresses are used as they are, and so is any value that does not parse as an IP address. The limiter never parses `X-Forwarded-For` itself, because the header is client-controlled. Behind a proxy, uvicorn rewrites the client address; see [Deployment](deployment.md#client-ip-behind-a-proxy).

## Response headers

A response to a limited request carries these headers, except when Redis is down and the global limit fails open (no headers), and except an unhandled 500, which is rendered outside the middleware:

| Header | Meaning |
|--------|---------|
| `X-RateLimit-Limit` | the limit that applies |
| `X-RateLimit-Remaining` | `max(0, floor(limit - count))`, with `count` taken after this request was counted |
| `X-RateLimit-Reset` | epoch second at which the current window ends |
| `Retry-After` | on 429 only: whole seconds to wait |

When a route limit ran (login, registration, demo accounts), its numbers are in the headers instead of the global ones.

`X-RateLimit-Reset` is the end of the current fixed window, which is when the counter's key rolls over. It is not the moment the budget is restored: with the sliding count, a client can regain capacity before `Reset`, or still be limited after it while the previous window weighs in.

`Retry-After` is the time until the sliding count drops below the limit, rounded to a whole second strictly past that instant (`max(1, floor(wait) + 1)`). At the instant the count equals the limit the request is still rejected, so a client that waits exactly `Retry-After` seconds is accepted. `wait` is `window - elapsed` when the current window alone is full, and `window * (1 - (limit - cur) / prev) - elapsed` when the previous window's weight is what has to shrink.

## 429 response

Problem+json like every other error, built from `RateLimitedError` (`core/exceptions/base.py`). The middleware builds the response itself; the dependencies raise the error and the global handler renders it.

```json
{
  "type": "too-many-requests",
  "title": "Too Many Requests",
  "status": 429,
  "detail": "Rate limit exceeded: 5 per 60 seconds",
  "instance": "/api/v1/auth/login",
  "request_id": "..."
}
```

A rejection is logged as the warning `rate_limit.exceeded` with `scope` set to `default`, `login`, `registration` or `demo_accounts`.

## Configuration

`Settings.rate_limit` (`config/settings.py`). A rate is the string `<N>/<second|minute|hour|day>` with `N >= 1`; anything else fails at startup. The settings are read on every request.

| Setting | Env | Default |
|---------|-----|---------|
| `enabled` | `RATE_LIMIT__ENABLED` | `true` |
| `default` | `RATE_LIMIT__DEFAULT` | `100/minute` |
| `login` | `RATE_LIMIT__LOGIN` | `5/minute` |
| `registration` | `RATE_LIMIT__REGISTRATION` | `3/hour` |
| `demo_accounts` | `RATE_LIMIT__DEMO_ACCOUNTS` | `10/hour` |

For example `RATE_LIMIT__LOGIN=10/minute`. With `RATE_LIMIT__ENABLED=false` neither the middleware nor the dependencies touch Redis and no headers are added.

## When Redis is down

The two parts behave differently, on purpose:

- **The global limit fails open.** The middleware catches `RedisError`, logs the warning `rate_limit.unavailable` (with `error`), and passes the request through with no `X-RateLimit-*` headers. A Redis outage should not take the whole API down.
- **Login, registration and demo accounts fail closed.** The dependency does not catch the error; the global `RedisError` handler returns 503. If an outage lifted the limit, it would also open the door to brute-forcing logins and to the argon2 cost of unlimited attempts (see [Security](security.md)).

The Redis client has a 1 second socket and connect timeout. While failing open, a hung (not refused) Redis adds up to that second to every `/api/` request.

## Limits of the design

- The global limit is keyed by IP only, not by user. Users behind one NAT share a budget, and a client with many addresses gets many budgets.
- IPv6 clients are keyed by `/64`. Hosts that share a `/64` share a budget, and a client with several `/64` networks gets one budget for each.
- Login is limited by IP only. There is no per-email limit, so guessing one account's password from many addresses is not caught by this limiter.
- Single Redis node only (see Keys).

## Tests

- `tests/core/test_rate_limit.py` runs `hit` against a real Redis (testcontainers): the limit, rejected hits not counted, the weight of the previous window, `Retry-After` in each branch, `Reset`, the key expiry, a fresh limit after an idle window and 30 concurrent hits letting exactly `limit` through.
- `tests/test_rate_limit.py` goes through HTTP with small rates and the clock (`rate_limit._now`) pinned mid-window: the global limit per IP and its problem+json, health endpoints not limited, clients limited independently, IPv6 clients keyed by `/64`, the login and registration limits, Redis down (public reads pass, registration returns 503) and the disabled limiter.
- `tests/conftest.py` sets `RATE_LIMIT__ENABLED=false` so other tests are not limited; rate limit tests switch it on with `monkeypatch`. The middleware resolves Redis through `app.dependency_overrides`, so tests can swap the client the same way they do for any dependency.
