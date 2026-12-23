"""One-time authorization codes in Redis, keyed by the code digest (ADR 0020)."""

import json
from datetime import timedelta
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.domain.login_sessions import SessionStoreUnavailableError

KEY_PREFIX = "mosemo:auth-code:"


def _key(code_digest: str) -> str:
    return KEY_PREFIX + code_digest


class AuthorizationCodeStore:
    """Codes that expire after `ttl`; every Redis failure, a write refused
    because memory is full included, raises `SessionStoreUnavailableError`."""

    def __init__(self, redis_client: Redis, *, ttl: timedelta) -> None:
        self._redis = redis_client
        self._ttl = ttl

    async def save(self, code: NativeAuthCode) -> None:
        value = json.dumps(
            {"account_id": str(code.account_id), "code_challenge": code.code_challenge}
        )
        try:
            await self._redis.set(_key(code.code_digest), value, px=self._ttl)
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc

    async def find(self, code_digest: str) -> NativeAuthCode | None:
        try:
            value = await self._redis.get(_key(code_digest))
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc
        if value is None:
            return None
        stored = json.loads(value)
        return NativeAuthCode(
            code_digest=code_digest,
            account_id=UUID(stored["account_id"]),
            code_challenge=stored["code_challenge"],
        )

    async def consume(self, code_digest: str) -> bool:
        """Delete the code; only the one caller that deleted it gets `True`."""
        try:
            return await self._redis.delete(_key(code_digest)) == 1
        except RedisError as exc:
            raise SessionStoreUnavailableError from exc
