# Security

> Status: partially implemented

Authentication and authorization (RBAC) are built. Rate limiting, dependency vulnerability scanning, a request body limit, trusted hosts and the basic security headers are built too. Not built: CORS, the HSTS and CSP headers, the audit trail and idempotency; their sections below are design only and are marked so.

## Authentication

Stateless short-lived access tokens plus rotating refresh tokens whose `jti` lives in Redis. The reasoning is in [ADR-0006](../adr/0006-stateless-access-rotating-refresh.md).

### Libraries

- **PyJWT** (pinned `>=2.15.1`; earlier versions have open 2026 advisories). Not `python-jose`: it is abandoned and has CVEs.
- **argon2-cffi** used directly. Not `passlib` (unmaintained). `pwdlib` would only wrap argon2-cffi here, because there are no legacy hashes to migrate.
- Hardening rule for JWT: the HMAC key is always the plain secret string (never a JWK, a PEM or `PyJWK`), `algorithms=["HS256"]` is passed explicitly on every decode, and `PyJWKClient` is not used. This keeps the code off the key-confusion paths behind most PyJWT advisories.

### Tokens

`src/ecommerce/core/security/tokens.py`: `issue_token(subject, token_type, ttl, **claims)` returns a `Token` (value, `jti`, `expires_in`); `decode_token(value, token_type)` raises `UnauthorizedError("Invalid or expired token")` for a bad signature, an expired token, missing claims or the wrong type. HS256, signed with `AUTH__SECRET_KEY` (required, at least 32 characters).

| Token | Lifetime | Claims |
|-------|----------|--------|
| Access | 15 minutes (`auth.access_ttl`) | `sub` (user id), `role`, `jti`, `type="access"`, `iat`, `exp` |
| Refresh | 30 days (`auth.refresh_ttl`) | `sub`, `jti`, `type="refresh"`, `iat`, `exp` |

There are no permissions in the token. The access token goes in `Authorization: Bearer`. The refresh token travels only in the `refresh_token` cookie: HttpOnly, `Secure` (setting `auth.cookie_secure`, default true), `SameSite=Strict`, `Path=/api/v1/auth`, `Max-Age` equal to the refresh lifetime.

### Refresh rotation

Each refresh token is stored in Redis as `auth:refresh:<jti>` -> user id with the refresh TTL. `POST /auth/refresh` consumes the key with `GETDEL` before it opens the database transaction, so of concurrent refreshes with the same token only one succeeds. A successful refresh issues a new pair and stores the new `jti`. `POST /auth/logout` deletes the key and clears the cookie; it succeeds without a valid cookie.

Redis errors map to 503 through the global handler: authentication fails closed when Redis is down.

### Accepted tradeoffs

- Logout revokes only the refresh token. The access token stays valid for up to 15 minutes.
- A ban (`is_active = false`) or a role change applies at the next refresh, not immediately. `GET /users/me` does not check `is_active`.
- If the database or Redis fails right after `GETDEL`, the old refresh token is already spent and the user logs in again.
- Refresh token reuse detection (revoking the whole token family when a spent token is replayed) is not built.
- Login and register are limited per client IP (5 per minute and 3 per hour by default), because each attempt costs one argon2 hash (about 64 MiB of memory, run in the default thread pool). The limit is by IP only: there is no per-email limit, so guessing one account's password from many addresses is not caught. If Redis is down these two endpoints return 503 rather than skip the limit.
- Responses are compressed. The responses that carry tokens (login, refresh) reflect no request input, so BREACH has no attacker-chosen text next to the secret to measure; that holds for zstd, brotli and gzip alike.

### CSRF and enumeration

Refresh and logout read a cookie, so CSRF applies. The cookie is `SameSite=Strict`, the app has no CORS middleware, and a cross-origin page cannot read the token response. A same-site sibling origin could at most trigger a rotation or a logout, which is a nuisance only.

Register answers 409 for a taken email, so it reveals that the email is registered. The dummy hash only equalizes login timing; it does not hide existence at registration.

### Password hashing: Argon2id

`src/ecommerce/core/security/passwords.py`: `hash_password` and `verify_password` are async and run argon2-cffi (argon2id, library defaults) in `asyncio.to_thread`, so hashing never blocks the event loop. The service hashes and verifies outside the database transaction to keep the connection free.

Login for an unknown email runs one verification against `DUMMY_HASH`, so the response time does not reveal whether the email exists. An inactive user is rejected only after the password check. Wrong email, wrong password and inactive user return the same `Invalid email or password`.

Argon2id is the current OWASP recommendation. Not bcrypt (old), not PBKDF2 (slow with no benefit), not sha256 (not suitable for passwords at all).

### Auth module

```
src/ecommerce/modules/auth/
├── router.py      # /auth/register, /auth/login, /auth/refresh, /auth/logout; GET /users/me
├── service.py     # AuthService: register, login, refresh, logout, get_user
├── models.py      # User, Role (customer, admin)
├── schemas.py     # RegisterRequest, LoginRequest, TokenResponse, UserRead
├── repository.py  # UserRepository (get_by_email)
├── permissions.py # Permission, ROLE_PERMISSIONS
└── deps.py        # Principal, get_current_user, CurrentUser, requires
```

`get_current_user` reads the Bearer token, decodes it as an access token and builds a `Principal(id, role)`. A missing header, an expired or foreign token, or a missing or unknown `role` claim all give 401 with `WWW-Authenticate: Bearer`. Emails are lowercased in the schema and in the database (`CHECK (email = lower(email))`); passwords are 8 to 128 characters on registration.

## Authorization

> Status: implemented

### RBAC via permissions

A user has a role, roles have permissions, and the permissions are resolved on the server from the `role` claim (the token carries no permissions). `Principal.permissions` looks the role up in `ROLE_PERMISSIONS`. A change of a user's role applies at the next refresh, because the role is a token claim that refresh re-reads from the database; a change to `ROLE_PERMISSIONS` applies immediately, because the lookup is server-side.

```python
# src/ecommerce/modules/auth/permissions.py
class Permission(StrEnum):
    BRANDS_WRITE = "brands:write"
    CART_MANAGE = "cart:manage"
    CATEGORIES_WRITE = "categories:write"
    ORDERS_OWN = "orders:own"
    ORDERS_WRITE = "orders:write"
    PRODUCTS_WRITE = "products:write"


ROLE_PERMISSIONS: Mapping[Role, frozenset[Permission]] = {
    Role.CUSTOMER: frozenset({Permission.CART_MANAGE, Permission.ORDERS_OWN}),
    Role.ADMIN: frozenset(Permission),
}


# src/ecommerce/modules/auth/deps.py
def requires(*permissions: Permission) -> Callable[[Principal], Awaitable[Principal]]:
    async def check(principal: CurrentUser) -> Principal:
        missing = [p.value for p in permissions if p not in principal.permissions]
        if missing:
            raise ForbiddenError(
                f"Missing permissions: {', '.join(missing)}", missing=missing
            )
        return principal

    return check


# modules/brands/router.py
admin_router = APIRouter(
    prefix="/admin/brands",
    tags=["admin"],
    dependencies=[Depends(requires(Permission.BRANDS_WRITE))],
)
```

The dependency sits on the router, so every write route of the module is covered, including the variant routes of the products `admin_router`. Public `router`s have no dependency. The cart router carries `cart:manage` (granted to `customer`) and every route acts on the caller's own cart: there is no cart id in any URL. The orders router carries `orders:own` (also granted to `customer`) and every route acts on the caller's own orders: another user's order id is a 404, never a 403, so ids do not reveal which orders exist. The orders `admin_router` carries `orders:write` (admin only): it lists all orders, reads any order and changes any order's status, see [Database](database.md). A customer can only cancel their own pending order, through the `orders:own` router.

- 401: no token, or an expired, malformed or foreign one (`WWW-Authenticate: Bearer`).
- 403: a valid token whose role lacks a permission; the problem body lists the missing ones in `missing`.

The first admin is created with `make admin email=...` (`python -m ecommerce.cli create-admin EMAIL`, a Typer app). The password comes from `ADMIN_PASSWORD` or a hidden prompt asked twice (again on a mismatch) and is never echoed. There is no `--password` option: a command-line argument would land in shell history and the process list. Tracebacks are plain Python ones, so they never print local variables. Exit code 0: created; 2: invalid input or usage; 1: not created (for example a duplicate email; other failures, such as an unreachable database, print a traceback).

For complex rules the alternative is **policy-based** authorization: a separate class such as `BrandPolicy.can_delete(user, brand)` with conditions like "owner or admin".

## Security Headers

> Status: partially implemented

Built: a middleware (`src/ecommerce/core/security/headers.py`, outermost in the stack) adds these to every response, error responses and rejected hosts included:

```
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: no-referrer
```

Not built, the design:

```
Strict-Transport-Security: max-age=31536000; includeSubDomains
Content-Security-Policy: default-src 'none'; frame-ancestors 'none'
Permissions-Policy: ...
```

HSTS belongs to the proxy that terminates TLS, so the app does not send it. CSP `default-src 'none'` suits a pure API (no HTML), but the Swagger UI loads its script and styles from a CDN and needs exceptions of its own, so no CSP is set.

### Trusted hosts

Built: Starlette's `TrustedHostMiddleware` rejects a request whose `Host` header is not in `HTTP__ALLOWED_HOSTS` with a plain-text `400` (the second error that is not problem+json). The value is a JSON list, the port is ignored, and the default `["*"]` accepts any host. Set it for any deployment that is reachable from outside, and list every name the service is also called by inside the platform: `localhost` for the image `HEALTHCHECK` and the host the metrics scraper uses (`host.docker.internal` in the local stack), or those probes get `400`.

## CORS

> Status: planned

Standard FastAPI middleware configured from `cors_origins` in the application settings (`config/settings.py`). **Do not use `*`** in production: use an explicit list of origins. Credentials are allowed only with an explicit list.

## Secrets Management

| Environment | Where |
|-------------|-------|
| Local | `.env` (not committed), `.env.example` in the repo |
| Production | NOT files. Env vars from AWS Secrets Manager / Parameter Store / HashiCorp Vault / SOPS |

Never log secrets: the `mask_secrets` structlog processor replaces the value of any event key that contains `password`, `token`, `secret`, `authorization`, `api_key` or `cookie`, before the stdout line and before the OTLP export. It only looks at event keys: exception messages and stack traces are exported as they are (see [Observability](observability.md#limits-and-known-gaps)).

## Rate Limiting

> Status: implemented

See [Rate Limiting](rate-limiting.md). A global limit per client IP on `/api/` (100/minute by default), with stricter limits on login (5/minute) and registration (3/hour). Redis down: the global limit fails open, login and registration fail closed with 503.

## Public Demo

> Status: implemented

With `DEMO__ENABLED=true` anyone can call `POST /api/v1/demo/accounts` and get an **admin** account, and the app wipes every table each hour ([ADR-0014](../adr/0014-self-resetting-public-demo.md)). Never set it on a deployment with real data. It is off by default, and then neither the endpoint nor the reset exists.

- There is no shared password: each account gets a random one, shown once and stored only as an Argon2id hash. The reset deletes the account.
- An access token stays valid after the reset until it expires (15 minutes), because it is not checked against the database. An admin token can therefore still write to the fresh catalog in that time. Refresh tokens stop working at once: their user is gone.
- The endpoint has its own limit (10/hour per IP) and, like registration, fails closed when Redis is down.
- `/metrics` is not served in demo mode: the host has no proxy in front that could block it.
- Visitors see each other's data (an admin can list all orders), so the README asks them not to enter real personal data.

## Operational Endpoints

> Status: implemented

`/health/live`, `/health/ready` and `/metrics` are outside `/api/`: no authentication and no rate limit. `/metrics` shows route templates, request volume and order counts, so the reverse proxy or ingress must not route it from outside; the scraper reaches it inside the network. See [Deployment](deployment.md#metrics-and-telemetry).

## Local Observability Stack

> Status: implemented

The compose profile `observability` (see [Observability](observability.md#the-local-stack)) is for local development only. Grafana runs with anonymous access and the Admin role, with the login form and sign-up off: anyone who can reach it can read and change everything in it. Two settings decide who that is:

- Every published port of the stack (Grafana, Prometheus and the collector's OTLP port; 3000, 9090 and 4318 by default) is bound to `127.0.0.1`, whatever its port variable says, which `tests/test_compose.py` enforces. That keeps other machines out of the network path.
- A web page in the local browser could still reach Grafana through DNS rebinding (a name that resolves to `127.0.0.1`), because Grafana accepts any Host header by default. So Grafana answers only to its own host name (`GF_SERVER_DOMAIN=127.0.0.1` and `GF_SERVER_ENFORCE_DOMAIN=true`): a request with another Host header gets a 301 to `http://127.0.0.1:3000` (the port is `GRAFANA_PORT`), and so does `http://localhost:3000`, with one exception: `/api/health` is exempt and answers 200 to any Host. Checked on the running stack: a GET and a POST with a foreign Host header both got the 301 and nothing was created.

Checked in a real browser (Chromium): a page on `evil.localhost` fetched `/api/search` and `/api/datasources` from its own origin, through a proxy that forwarded to Grafana with the page's Host header and did not follow redirects. Both answered 301 to `127.0.0.1:3000`, the browser blocked the redirected response with a CORS error, and the page learned nothing from them. As a positive control, the same Grafana image with the compose settings but `GF_SERVER_ENFORCE_DOMAIN=false` answered both with 200 (the dashboard and its folder, and the datasource list), so the setup does show a leak when there is one. What does leak is `/api/health`: it answered 200 to the foreign Host, in the browser and with `curl`, so a rebinding page can read Grafana's version and commit. Of the three paths tried, nothing else was readable. `http://localhost:3000/` in the browser ended on `http://127.0.0.1:3000/`.

Prometheus (read-only: the lifecycle and admin APIs are off, `/-/reload` answers 403) and the collector accept any Host header. Tempo and Loki publish nothing and have no authentication, and the collector accepts any OTLP data. Do not publish these ports, and do not reuse this setup on a shared host or in a deployment.

The one setting that widens the exposure is on the Linux side. On Linux the dev server must listen on an address that Prometheus in a container can reach. `make run BIND_HOST=0.0.0.0` does it and makes the dev server and its unauthenticated `/metrics` reachable from the local network (a request from the Mac that hosts the VM, to the VM's network address, got an answer). `make run BIND_HOST=172.17.0.1`, the `docker0` address that `host-gateway` points at, works too, and it was the safer option in the test: a request from the Mac that hosts the VM to the VM's own network address on that port was refused, because the dev server does not listen there. Both were run on Docker Engine 29.1.3 in an Ubuntu VM; whether a host with a static route to `172.17.0.0/16` through the dev machine could reach the `docker0` bind was not checked, and neither were firewalld or Docker's nftables backend. With ufw denying incoming traffic, the rule that lets Prometheus in is limited to the compose network's subnet; with the dev server on `0.0.0.0` and that rule, the same request from the Mac still failed, see [Deployment](deployment.md#docker-compose). The stack is pinned to the image versions in `compose.yaml` (Grafana 13.4 logs a deprecation warning for the anonymous Admin role, and a later version may restrict it).

The profile `host-metrics` ([Host metrics](observability.md#host-metrics)) adds two containers with wide access to the host. Neither publishes a port, so only containers on the compose network (Prometheus, Grafana) reach them, and the test in `tests/test_compose.py` fails if a port appears or a mount is not read-only. But node-exporter mounts `/` and runs in the host's process namespace, and cAdvisor mounts `/`, `/var/run`, `/sys` and `/var/lib/docker`, all as upstream documents. Read-only limits writes to files, not what a client does through a socket: `/var/run` holds `docker.sock` and the containerd socket, and cAdvisor (root in its container) connects to them, which is the same access as root on the host. Both can read every file on the host, secrets included. Start the profile only on a machine where that is acceptable, never on a shared host.

The profile `pgbouncer` ([Database](database.md#behind-pgbouncer-optional)) is a connection pooler for local use. It is published on `127.0.0.1` only, authenticates clients with SCRAM and carries the dev database login (`app`/`app`, as PostgreSQL itself) in its environment. The image is built by a community maintainer, not by the PgBouncer project, so it is a third-party binary in front of the database: pinned by tag, not by digest (Dependabot proposes newer tags), and not scanned here. It has no TLS and no per-user setup, so it is not a production configuration.

## Input Validation

- Pydantic schemas on input are mandatory
- Lengths, formats and regexes go in `Field(...)` constraints
- ID parameters use `Annotated[int, Path(gt=0)]` or `Annotated[UUID, Path()]`
- SQL injection is not possible (SQLAlchemy parameterized queries)
- HTML in fields is escaped on the frontend; the backend stores it as-is, or sanitizes it with `bleach` if it ends up in HTML output
- A request body is limited to `HTTP__MAX_BODY_SIZE` bytes (1 MiB by default) by Starlette's `RequestBodyLimitMiddleware`, innermost in the stack, so the rate limiter still counts the request. A chunked body is counted as it arrives and gets a `413` problem+json. When `Content-Length` already says it is too large, Starlette answers itself with a plain `text/plain` `413`, the one error that is not problem+json.

## Sensitive Data in Models

`password_hash` never leaves the service:
- `UserRead` has no `password_hash`, and tests assert it is absent from responses
- The models use the default SQLAlchemy `__repr__` (`core/db/model.py` does not override it), which prints no column values
- Separate public and admin user read schemas are planned

## Dependency Vulnerabilities

> Status: implemented

CI runs `make audit`, which exports the locked runtime dependencies (`uv export --no-dev`) and checks them with `pip-audit` (version pinned in the `Makefile`) against the known-vulnerabilities databases; a finding fails the build. Dev tools are not audited by this step. `uv audit` would do the same without the export, but uv marks it experimental, so it is not used yet.

Dependabot opens the update PRs. `.github/dependabot.yml` sets weekly version updates for the `uv`, `github-actions` and `docker-compose` (the image tags in `compose.yaml`) ecosystems, minor and patch updates grouped per ecosystem, and a 7-day cooldown: a release younger than a week is not proposed, which is the main defense against a hijacked release. Security updates bypass the cooldown and are switched on in the repository settings, not in the file.

Two limits of the `docker-compose` ecosystem, seen in its first real run: it has no registry publication date for images on quay.io and ghcr.io (`node-exporter` and `cadvisor`), so for those two the cooldown does nothing and a fresh release can be proposed at once, to be checked by hand; and it only compares tags with the same suffix, so the PgBouncer tag `v1.26.2-p0` moves to `v1.26.3-p0` but a `-p1` rebuild is not proposed. The base images in the `Dockerfile` are not watched at all (no `docker` ecosystem entry).

Vulnerabilities in this project itself are reported privately, see [SECURITY.md](../../SECURITY.md).

## Audit Trail

> Status: planned

Via `AuditMixin` (`created_by`, `updated_by`), plus optionally a separate `audit_log` table with a JSON dump of changes to critical entities (Order, Payment, User permissions).

## Idempotency

> Status: planned

Critical POST endpoints (order placement, payment) support the `Idempotency-Key` header. Requests with the same key return the same result, and a second call does not repeat the operation. Implemented with middleware plus a Redis cache of responses.
