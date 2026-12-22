"""The shared model call limits over a real Redis (#536)."""

import asyncio
import logging
from datetime import timedelta
from time import perf_counter

import pytest
from redis.asyncio import Redis

from mosemo.labeling.domain.suggestions import SuggestionRateLimitedError
from mosemo.labeling.infrastructure import model_call_limits
from mosemo.labeling.infrastructure.model_call_limits import (
    KEY_PREFIX,
    ModelRateLimit,
    RedisModelCallLimiter,
)
from mosemo.platform.redis.client import create_redis_client

MODEL = "test-model"
KEY = KEY_PREFIX + MODEL
NO_WAIT = timedelta(0)


def limiter(
    client: Redis,
    *,
    requests: int = 100,
    input_tokens: int = 100_000,
    window: timedelta = timedelta(seconds=60),
    max_wait: timedelta = NO_WAIT,
) -> RedisModelCallLimiter:
    return RedisModelCallLimiter(
        client,
        model=MODEL,
        limit=ModelRateLimit(requests=requests, input_tokens=input_tokens),
        window=window,
        max_wait=max_wait,
    )


async def outcome(limiter: RedisModelCallLimiter) -> str | None:
    """The reservation, or `None` when the call was put off."""
    try:
        return await limiter.reserve()
    except SuggestionRateLimitedError:
        return None


@pytest.mark.asyncio
async def test_concurrent_reservations_from_two_processes_stay_within_the_request_limit(
    integration_redis: Redis, integration_redis_url: str
) -> None:
    """TC-1 (AC-1): two clients stand in for two processes."""
    other = create_redis_client(integration_redis_url)
    try:
        limiters = [
            limiter(integration_redis, requests=5),
            limiter(other, requests=5),
        ]

        results = await asyncio.gather(
            *(outcome(limiters[index % 2]) for index in range(20))
        )

        assert sum(result is not None for result in results) == 5
        assert await integration_redis.zcard(KEY) == 5
    finally:
        await other.aclose()


@pytest.mark.asyncio
async def test_two_reservations_fill_a_two_thousand_token_limit(
    integration_redis: Redis,
) -> None:
    """TC-2 (a): each reservation holds 1,000 tokens."""
    shared = limiter(integration_redis, input_tokens=2000)
    await shared.reserve()
    await shared.reserve()

    with pytest.raises(SuggestionRateLimitedError, match="wait exceeded"):
        await shared.reserve()


@pytest.mark.asyncio
async def test_recorded_tokens_replace_the_reservation(
    integration_redis: Redis,
) -> None:
    """TC-2 (b): 200 + 200 + 1,000 fits in 2,000."""
    shared = limiter(integration_redis, input_tokens=2000)
    await shared.record(await shared.reserve(), input_tokens=200)
    await shared.record(await shared.reserve(), input_tokens=200)

    assert await outcome(shared) is not None


@pytest.mark.asyncio
async def test_recorded_tokens_above_the_reservation_count_against_the_limit(
    integration_redis: Redis,
) -> None:
    """TC-2 (c): 1,500 + 1,000 does not fit in 2,000."""
    shared = limiter(integration_redis, input_tokens=2000)
    await shared.record(await shared.reserve(), input_tokens=1500)

    assert await outcome(shared) is None


@pytest.mark.asyncio
async def test_the_limit_key_expires_within_the_window(
    integration_redis: Redis,
) -> None:
    """TC-6 (AC-5): after a reservation and after a record."""
    shared = limiter(integration_redis, window=timedelta(seconds=30))

    reservation = await shared.reserve()
    after_reservation = await integration_redis.pttl(KEY)
    await shared.record(reservation, input_tokens=700)
    after_record = await integration_redis.pttl(KEY)

    assert 0 < after_reservation <= 30_000
    assert 0 < after_record <= 30_000
    assert await integration_redis.zrange(KEY, 0, -1) == [
        f"{reservation.split(':')[0]}:700".encode()
    ]


@pytest.mark.asyncio
async def test_a_full_window_is_waited_out_then_reserved(
    integration_redis: Redis,
) -> None:
    shared = limiter(
        integration_redis,
        requests=1,
        window=timedelta(seconds=1),
        max_wait=timedelta(seconds=3),
    )
    await shared.reserve()
    started = perf_counter()

    await shared.reserve()

    assert perf_counter() - started >= 0.8


@pytest.mark.asyncio
async def test_a_reservation_out_of_the_window_is_not_written_back(
    integration_redis: Redis,
) -> None:
    shared = limiter(integration_redis, window=timedelta(milliseconds=200))
    reservation = await shared.reserve()
    await asyncio.sleep(0.3)
    await integration_redis.pexpire(KEY, 10_000)

    await shared.record(reservation, input_tokens=700)

    assert await integration_redis.zcard(KEY) == 0


@pytest.mark.asyncio
async def test_an_unreachable_redis_puts_the_call_off_and_logs_only_the_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = create_redis_client("redis://:limit-secret@127.0.0.1:1/0")
    # Alembic's logging setup in the database fixture disables existing loggers.
    logger = model_call_limits.logger
    saved = (logger.disabled, logger.propagate)
    logger.disabled, logger.propagate = False, False
    logger.addHandler(caplog.handler)
    try:
        with (
            caplog.at_level(logging.WARNING, logger=logger.name),
            pytest.raises(SuggestionRateLimitedError, match="store unavailable"),
        ):
            await limiter(client).reserve()
        # A failed record is logged, not raised.
        await limiter(client).record("reservation:1000", input_tokens=10)
    finally:
        logger.removeHandler(caplog.handler)
        logger.disabled, logger.propagate = saved
        await client.aclose()

    messages = [record.getMessage() for record in caplog.records]
    assert not any("limit-secret" in message for message in messages)
    assert messages == [
        "model call limit reservation failed: ConnectionError",
        "model call limit record failed: ConnectionError",
    ]
