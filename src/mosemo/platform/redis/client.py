from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

# A Redis failure must not hold a run for long: redis-py's defaults wait 5
# seconds per command and retry, so a failure is reported after 2 seconds.
TIMEOUT_SECONDS = 2.0


def create_redis_client(url: str) -> Redis:
    """A client for `url` with short timeouts and no retries.

    Creating it does not connect; the first command does.
    """
    return Redis.from_url(
        url,
        socket_timeout=TIMEOUT_SECONDS,
        socket_connect_timeout=TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),
    )
