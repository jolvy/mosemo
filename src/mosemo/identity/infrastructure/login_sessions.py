"""Login sessions in Redis (ADR 0020).

A session hash per session ID holds the account ID and the digest of the
current refresh token; a set per account indexes its session IDs so an
account deletion request can delete them all. A session ID left in the set
after its session is gone does no harm.
"""

from datetime import timedelta
from enum import Enum
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from mosemo.identity.domain.login_sessions import SessionStoreUnavailableError

SESSION_KEY_PREFIX = "mosemo:login-session:"
ACCOUNT_KEY_PREFIX = "mosemo:account-login-sessions:"
_ACCOUNT_FIELD = "account_id"
_REFRESH_FIELD = "refresh_digest"

# Replaces the refresh digest only when the stored one is the presented one;
# a different stored digest means a reused token, so the session is deleted.
# A missing session is not recreated. The `#!lua` line makes Redis refuse the
# script when memory is full (see labeling's model call limits).
_ROTATE = """#!lua
local stored = redis.call('HGET', KEYS[1], ARGV[1])
if not stored then
  return 0
end
if stored ~= ARGV[2] then
  redis.call('DEL', KEYS[1])
  return -1
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
redis.call('PEXPIRE', KEYS[1], ARGV[4])
redis.call('PEXPIRE', KEYS[2], ARGV[4])
return 1
"""


class Rotation(Enum):
    ROTATED = 1
    MISSING = 0
    REUSED = -1


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def session_key(session_id: str) -> str:
    return SESSION_KEY_PREFIX + session_id


def account_key(account_id: UUID) -> str:
    return f"{ACCOUNT_KEY_PREFIX}{account_id}"


class LoginSessionStore:
    """Sessions and the account index expire `ttl` after their last creation
    or rotation. Every Redis failure, a write refused because memory is full
    included, raises `SessionStoreUnavailableError`."""

    def __init__(self, redis_client: Redis, *, ttl: timedelta) -> None:
        self._redis = redis_client
        self._ttl_ms = round(ttl.total_seconds() * 1000)
        self._rotate = redis_client.register_script(_ROTATE)

    async def create(
        self, session_id: str, *, account_id: UUID, refresh_digest: str
    ) -> None:
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.hset(
                    session_key(session_id),
                    mapping={
                        _ACCOUNT_FIELD: str(account_id),
                        _REFRESH_FIELD: refresh_digest,
                    },
                )
                pipe.pexpire(session_key(session_id), self._ttl_ms)
                pipe.sadd(account_key(account_id), session_id)
                pipe.pexpire(account_key(account_id), self._ttl_ms)
                await pipe.execute()
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc

    async def find_account(self, session_id: str) -> UUID | None:
        """The account of the session, or `None` when there is no session."""
        try:
            value = await self._redis.hget(session_key(session_id), _ACCOUNT_FIELD)
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc
        return None if value is None else UUID(_text(value))

    async def rotate(
        self,
        session_id: str,
        *,
        account_id: UUID,
        previous_digest: str,
        next_digest: str,
    ) -> Rotation:
        try:
            result = await self._rotate(
                keys=[session_key(session_id), account_key(account_id)],
                args=[_REFRESH_FIELD, previous_digest, next_digest, self._ttl_ms],
            )
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc
        return Rotation(int(result))

    async def delete(self, session_id: str, *, account_id: UUID) -> None:
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.delete(session_key(session_id))
                pipe.srem(account_key(account_id), session_id)
                await pipe.execute()
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc

    async def delete_account_sessions(self, account_id: UUID) -> None:
        """Delete every indexed session of the account and the index; a
        session created meanwhile may stay."""
        try:
            session_ids = await self._redis.smembers(account_key(account_id))
            await self._redis.delete(
                account_key(account_id),
                *(session_key(_text(session_id)) for session_id in session_ids),
            )
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc
