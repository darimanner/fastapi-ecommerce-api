from dataclasses import dataclass
import ipaddress
import math
import time
from typing import Literal

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ecommerce.config.settings import Rate, settings
from ecommerce.core.exceptions.base import RateLimitedError
from ecommerce.core.exceptions.handlers import problem
from ecommerce.core.observability.logging import log
from ecommerce.core.redis import RedisClient, get_redis

# Module-level so HTTP tests can pin the clock inside a window.
_now = time.time

# Read, check and increment in one script so concurrent requests cannot overshoot the
# limit. Rejected hits are not counted.
_SLIDING_WINDOW = """
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local prev = tonumber(redis.call('GET', KEYS[2]) or '0')
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local weight = 1 - tonumber(ARGV[3]) / window
if cur + prev * weight >= limit then
    return {0, cur, prev}
end
cur = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], 2 * window)
return {1, cur, prev}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset: int  # epoch seconds at the end of the current window
    retry_after: int  # seconds; only meaningful when rejected


async def hit(redis: Redis, key_prefix: str, rate: Rate, now: float) -> RateLimitResult:
    """Count one request in a sliding window (previous window weighted by overlap)."""
    limit, window = rate
    index = int(now // window)
    elapsed = now % window
    allowed, cur, prev = await redis.register_script(_SLIDING_WINDOW)(
        keys=[f"{key_prefix}:{index}", f"{key_prefix}:{index - 1}"],
        args=[limit, window, elapsed],
    )
    count = cur + prev * (1 - elapsed / window)
    if cur < limit and prev:
        # Wait until enough of the previous window has slid out for the count to drop.
        wait = window * (1 - (limit - cur) / prev) - elapsed
    else:
        wait = window - elapsed
    return RateLimitResult(
        allowed=bool(allowed),
        limit=limit,
        remaining=max(0, math.floor(limit - count)),
        reset=int(now - elapsed + window),
        # `wait` is where count == limit, which is still rejected: go one past it.
        retry_after=max(1, math.floor(wait) + 1),
    )


def _client_ip(scope: Scope) -> str:
    # Behind a proxy uvicorn rewrites the client (--proxy-headers); never parse
    # X-Forwarded-For here, it is client-controlled.
    client = scope.get("client")
    host: str = client[0] if client else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        # A dual-stack socket reports IPv4 clients as ::ffff:a.b.c.d, which would all
        # collapse into one /64.
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        # A client controls its whole /64, so a full address would give it 2^64 budgets.
        return str(ipaddress.ip_network(f"{host}/64", strict=False))
    return host


def _exceeded(rate: Rate) -> RateLimitedError:
    return RateLimitedError(
        f"Rate limit exceeded: {rate.limit} per {rate.window} seconds"
    )


def _headers(result: RateLimitResult) -> dict[str, str]:
    headers = {
        "X-RateLimit-Limit": str(result.limit),
        "X-RateLimit-Remaining": str(result.remaining),
        "X-RateLimit-Reset": str(result.reset),
    }
    if not result.allowed:
        headers["Retry-After"] = str(result.retry_after)
    return headers


class RateLimit:
    """Route dependency with its own stricter limit, on top of the global one."""

    def __init__(self, scope: Literal["login", "registration", "demo_accounts"]) -> None:
        self.scope = scope

    async def __call__(self, request: Request, redis: RedisClient) -> None:
        if not settings.rate_limit.enabled:
            return
        rate: Rate = getattr(settings.rate_limit, self.scope)
        # Unlike the middleware, no fail-open: Redis errors become a 503, so an outage
        # cannot be used to brute-force logins.
        result = await hit(
            redis,
            f"rate_limit:{self.scope}:{_client_ip(request.scope)}",
            rate,
            _now(),
        )
        # The middleware puts this result in the headers instead of the global one.
        request.state.rate_limit = result
        if not result.allowed:
            log.warning("rate_limit.exceeded", scope=self.scope)
            raise _exceeded(rate)


class RateLimitMiddleware:
    """Per-IP limit on every /api/ request; a route's own limit replaces its headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            # Under a root_path (proxy prefix) scope["path"] still carries the prefix.
            or not scope["path"]
            .removeprefix(scope.get("root_path", ""))
            .startswith("/api/")
            or not settings.rate_limit.enabled
        ):
            await self.app(scope, receive, send)
            return
        rate = settings.rate_limit.default
        try:
            # Resolved by hand to honor dependency_overrides, which tests rely on.
            redis = scope["app"].dependency_overrides.get(get_redis, get_redis)()
            result = await hit(
                redis, f"rate_limit:default:{_client_ip(scope)}", rate, _now()
            )
        except RedisError as exc:
            # Fail open: a Redis outage must not take the whole API down.
            log.warning("rate_limit.unavailable", error=str(exc))
            await self.app(scope, receive, send)
            return

        if not result.allowed:
            log.warning("rate_limit.exceeded", scope="default")
            error = _exceeded(rate)
            response = problem(
                Request(scope), error.status_code, error.title, error.detail
            )
            response.headers.update(_headers(result))
            await response(scope, receive, send)
            return

        scope.setdefault("state", {})

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                final = scope["state"].get("rate_limit", result)
                MutableHeaders(scope=message).update(_headers(final))
            await send(message)

        await self.app(scope, receive, send_with_headers)
