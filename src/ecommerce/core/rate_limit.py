from dataclasses import dataclass
import math

from redis.asyncio import Redis

from ecommerce.config.settings import Rate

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
