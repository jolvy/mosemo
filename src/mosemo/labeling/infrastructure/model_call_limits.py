"""Model call limits shared through Redis by every batch process (ADR 0020)."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from mosemo.labeling.domain.suggestions import SuggestionRateLimitedError

# Input tokens held for a call until its answer tells the actual count.
RESERVED_INPUT_TOKENS = 1000
KEY_PREFIX = "mosemo:model-rate-limit:"
logger = logging.getLogger(__name__)

# A sliding window: drop entries older than the window, then add the call if
# both limits leave room. Returns 0 when reserved, else the milliseconds until
# the oldest entry leaves the window. Scores are Redis `TIME` milliseconds, so
# process clocks do not matter. Members are `{reservation ID}:{input tokens}`.
# The `#!lua` line makes Redis 7 refuse a script that may write when memory is
# full; without it the script is let through after its first write.
_RESERVE = """#!lua
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local window = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
local entries = redis.call('ZRANGE', KEYS[1], 0, -1, 'WITHSCORES')
local count = #entries / 2
local tokens = 0
for i = 1, #entries, 2 do
  tokens = tokens + tonumber(string.match(entries[i], ':(%d+)$'))
end
if count + 1 <= tonumber(ARGV[2])
    and tokens + tonumber(ARGV[4]) <= tonumber(ARGV[3]) then
  redis.call('ZADD', KEYS[1], now, ARGV[5])
  redis.call('PEXPIRE', KEYS[1], window)
  return 0
end
if count == 0 then
  return window
end
return math.max(tonumber(entries[2]) + window - now, 1)
"""

# Replaces a reservation's tokens with the actual count under the same score
# and keeps the key's expiry. A reservation already out of the window is not
# written back.
_RECORD = """#!lua
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not score then
  return 0
end
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local window = tonumber(ARGV[3])
local ttl = redis.call('PTTL', KEYS[1])
redis.call('ZREM', KEYS[1], ARGV[1])
if tonumber(score) <= now - window then
  return 0
end
redis.call('ZADD', KEYS[1], score, ARGV[2])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
else
  redis.call('PEXPIRE', KEYS[1], window)
end
return 1
"""


@dataclass(frozen=True)
class ModelRateLimit:
    """Calls and input tokens allowed per window (a minute in production)."""

    requests: int
    input_tokens: int


def _warn(operation: str, error: RedisError) -> None:
    # Only the type: a message can hold the server address.
    logger.warning(
        "model call limit %s failed: %s",
        operation,
        type(error).__name__,
        extra={"operation": "model_call_limit"},
    )


class RedisModelCallLimiter:
    """The `ModelCallLimiter` of one model, over a Redis sorted set.

    `window` and `max_wait` stay a minute in production; tests shorten them.
    """

    def __init__(
        self,
        redis_client: Redis,
        *,
        model: str,
        limit: ModelRateLimit,
        window: timedelta = timedelta(seconds=60),
        max_wait: timedelta = timedelta(seconds=60),
    ) -> None:
        self.model = model
        self.limit = limit
        self._key = KEY_PREFIX + model
        self._window_ms = round(window.total_seconds() * 1000)
        self._max_wait = max_wait.total_seconds()
        self._reserve = redis_client.register_script(_RESERVE)
        self._record = redis_client.register_script(_RECORD)

    async def reserve(self) -> str:
        member = f"{uuid4().hex}:{RESERVED_INPUT_TOKENS}"
        waited = 0.0
        while True:
            try:
                wait_ms = int(
                    await self._reserve(
                        keys=[self._key],
                        args=[
                            self._window_ms,
                            self.limit.requests,
                            self.limit.input_tokens,
                            RESERVED_INPUT_TOKENS,
                            member,
                        ],
                    )
                )
            except RedisError as error:
                _warn("reservation", error)
                raise SuggestionRateLimitedError(
                    "Model call limit store unavailable"
                ) from None
            if wait_ms == 0:
                return member
            wait = wait_ms / 1000
            if waited + wait > self._max_wait:
                raise SuggestionRateLimitedError("Model call limit wait exceeded")
            await asyncio.sleep(wait)
            waited += wait

    async def record(self, reservation: str, *, input_tokens: int) -> None:
        reservation_id, _ = reservation.split(":")
        try:
            await self._record(
                keys=[self._key],
                args=[reservation, f"{reservation_id}:{input_tokens}", self._window_ms],
            )
        except RedisError as error:
            _warn("record", error)
