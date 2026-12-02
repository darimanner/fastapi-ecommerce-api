import asyncio

from redis.asyncio import Redis

from ecommerce.config.settings import Rate
from ecommerce.core.rate_limit import hit

PREFIX = "rate_limit:login:1.2.3.4"
WINDOW = 60
# Window index 1000 starts here; tests add an offset to land inside a window.
START = WINDOW * 1000


async def test_allows_up_to_limit_then_rejects_without_counting(redis: Redis) -> None:
    rate = Rate(3, WINDOW)
    now = START + 10

    results = [await hit(redis, PREFIX, rate, now) for _ in range(4)]

    assert [r.allowed for r in results] == [True, True, True, False]
    assert [r.remaining for r in results] == [2, 1, 0, 0]
    # The window ends in 50s, but the previous window still weighs 100% at that instant.
    assert results[3].retry_after == WINDOW - 10 + 1
    assert results[3].limit == 3
    assert await redis.get(f"{PREFIX}:1000") == b"3"


async def test_concurrent_hits_never_overshoot_the_limit(redis: Redis) -> None:
    rate = Rate(10, WINDOW)
    now = START + 10

    results = await asyncio.gather(*(hit(redis, PREFIX, rate, now) for _ in range(30)))

    assert sum(r.allowed for r in results) == 10
    assert await redis.get(f"{PREFIX}:1000") == b"10"


async def test_previous_window_counts_by_remaining_weight(redis: Redis) -> None:
    rate = Rate(10, WINDOW)
    for _ in range(10):
        assert (await hit(redis, PREFIX, rate, START)).allowed

    # Half of the previous window still overlaps: it weighs 10 * 0.5 = 5.
    now = START + WINDOW + 30
    results = [await hit(redis, PREFIX, rate, now) for _ in range(6)]

    assert [r.allowed for r in results] == [True] * 5 + [False]
    assert results[5].retry_after >= 1


async def test_retry_after_when_current_window_is_full(redis: Redis) -> None:
    rate = Rate(3, WINDOW)
    now = START + 10
    for _ in range(3):
        await hit(redis, PREFIX, rate, now)
    rejected = await hit(redis, PREFIX, rate, now)

    retried = await hit(redis, PREFIX, rate, now + rejected.retry_after)

    assert not rejected.allowed
    assert retried.allowed


async def test_retry_after_when_previous_window_weighs_in(redis: Redis) -> None:
    rate = Rate(10, WINDOW)
    for _ in range(10):
        await hit(redis, PREFIX, rate, START)
    now = START + WINDOW + 20
    results = [await hit(redis, PREFIX, rate, now) for _ in range(5)]
    rejected = results[-1]

    retried = await hit(redis, PREFIX, rate, now + rejected.retry_after)

    assert [r.allowed for r in results] == [True] * 4 + [False]
    # Count reaches the limit exactly after 4s, which is still rejected.
    assert rejected.retry_after == 5
    assert retried.allowed


async def test_retry_after_with_fractional_now(redis: Redis) -> None:
    rate = Rate(3, WINDOW)
    now = START + 10.5
    for _ in range(3):
        await hit(redis, PREFIX, rate, now)
    rejected = await hit(redis, PREFIX, rate, now)

    retried = await hit(redis, PREFIX, rate, now + rejected.retry_after)

    assert not rejected.allowed
    assert retried.allowed


async def test_reset_is_end_of_current_window_and_key_expires(redis: Redis) -> None:
    result = await hit(redis, PREFIX, Rate(3, WINDOW), START + 10)

    assert result.reset == START + WINDOW
    ttl = await redis.ttl(f"{PREFIX}:1000")
    assert 0 < ttl <= 2 * WINDOW


async def test_limit_is_fresh_after_an_idle_window(redis: Redis) -> None:
    rate = Rate(2, WINDOW)
    for _ in range(3):
        await hit(redis, PREFIX, rate, START)

    result = await hit(redis, PREFIX, rate, START + 2 * WINDOW)

    assert result.allowed
    assert result.remaining == 1
