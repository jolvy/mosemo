"""`create_redis_client`: short timeouts and no retries, without connecting."""

from redis.backoff import NoBackoff

from mosemo.platform.redis.client import create_redis_client


def test_the_client_fails_fast_and_does_not_retry() -> None:
    client = create_redis_client("redis://:redis-secret@redis.internal:6380/2")

    kwargs = client.connection_pool.connection_kwargs
    assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("redis.internal", 6380, 2)
    assert kwargs["socket_timeout"] == 2.0
    assert kwargs["socket_connect_timeout"] == 2.0
    connection = client.connection_pool.make_connection()
    assert connection.retry.get_retries() == 0
    assert isinstance(connection.retry._backoff, NoBackoff)
