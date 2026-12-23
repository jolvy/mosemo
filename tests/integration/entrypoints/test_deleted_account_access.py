"""A deleted account's token reaches no API (#397 TC-1)."""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import Table, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.entrypoints.api.contexts import REDIS
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.entrypoints.api.routes import v1_api_router
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.infrastructure.tables import devices
from mosemo.labeling.infrastructure.tables import activity_label_confirmations
from mosemo.labels.domain.labels import Label
from mosemo.observation.domain.activities import ActivityRecord
from mosemo.observation.domain.focus_sessions import FocusSession
from mosemo.observation.infrastructure.tables import activity_records, focus_sessions
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session
from mosemo.platform.redis.client import create_redis_client
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.batches import batch_client, post_activity
from tests.support.clock import FakeClock
from tests.support.identity import (
    current_account_provider,
    delete_accounts,
    issue_access_token,
)

pytestmark = pytest.mark.asyncio

ACCEPTED_AT = datetime(2026, 10, 7, 1, tzinfo=UTC)
DAY = "2026-10-07"
DETAILED = {
    "kind": "detailed",
    "app": {
        "bundleId": {"status": "captured", "value": "com.example.app"},
        "name": {"status": "captured", "value": "편집기"},
    },
    "window": {"status": "absent"},
    "web": {"kind": "not_applicable"},
}

type Call = tuple[str, dict[str, Any]]


@pytest_asyncio.fixture
async def api(
    integration_database_url: str,
    integration_redis_url: str,
    identity_config: IdentityConfig,
    acceptance_clock: FakeClock,
    focus_session_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[
    tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI]
]:
    acceptance_clock.now = ACCEPTED_AT
    focus_session_clock.now = ACCEPTED_AT
    engine = create_async_engine(integration_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # Logout and account deletion use the process-wide client, not the
    # provider override below.
    redis_client = create_redis_client(integration_redis_url)
    monkeypatch.setattr(REDIS, "connection_pool", redis_client.connection_pool)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(v1_api_router)
    app.dependency_overrides[get_current_account] = current_account_provider(
        identity_config
    )

    async def session_override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    try:
        async with batch_client(app, factory) as client:
            yield client, factory, app
    finally:
        await redis_client.aclose()
        await engine.dispose()


def bearer_operations(app: FastAPI) -> set[tuple[str, str]]:
    """Every operation that the app's OpenAPI declares with Bearer auth."""
    return {
        (method.upper(), path)
        for path, item in app.openapi()["paths"].items()
        for method, operation in item.items()
        if {"HTTPBearer": []} in operation.get("security", [])
    }


async def row_counts(
    factory: async_sessionmaker[AsyncSession], account_id: UUID, device_id: UUID
) -> dict[str, int]:
    owned: list[tuple[Table, Any]] = [
        (devices, devices.c.account_id == account_id),
        (focus_sessions, focus_sessions.c.account_id == account_id),
        (
            activity_label_confirmations,
            activity_label_confirmations.c.account_id == account_id,
        ),
        (activity_records, activity_records.c.device_id == device_id),
    ]
    async with factory() as session:
        return {
            table.name: await session.scalar(
                select(func.count()).select_from(table).where(condition)
            )
            or 0
            for table, condition in owned
        }


async def test_every_bearer_route_rejects_a_deleted_accounts_token(
    api: tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI],
    identity_config: IdentityConfig,
) -> None:
    client, factory, app = api
    async with factory() as session:
        account = Account(provider=AccountProvider.KAKAO, provider_subject=str(uuid4()))
        session.add(account)
        await session.flush()
        label = Label(account_id=account.id, display_name="삭제 계정 라벨")
        session.add(label)
        await session.commit()
    headers = {
        "Authorization": "Bearer "
        + issue_access_token(identity_config, account.id, utc_now())
    }
    device_id: UUID | None = None
    try:
        idempotency_key = str(uuid4())
        registered = await client.post(
            "/api/v1/devices", headers={**headers, "Idempotency-Key": idempotency_key}
        )
        assert registered.status_code == 201
        device_id = UUID(registered.json()["id"])

        start = {
            "id": str(uuid4()),
            "deviceId": str(device_id),
            "startedAt": "2026-10-07T00:00:00.123456Z",
            "targetSeconds": 0,
        }
        assert (
            await client.post("/api/v1/focus-sessions", headers=headers, json=start)
        ).status_code == 201

        records = [
            {
                "eventId": str(uuid4()),
                "sequence": sequence,
                "recordType": "activity_observation",
                "observedAt": observed_at,
                "timezoneId": "Asia/Seoul",
                "utcOffsetMinutes": 540,
                "context": context,
            }
            for sequence, observed_at, context in [
                (1, "2026-10-07T00:01:00Z", DETAILED),
                (2, "2026-10-07T00:02:00Z", {"kind": "opaque"}),
            ]
        ]
        for record in records:
            stored = await post_activity(
                client, headers=headers, json={"deviceId": str(device_id), **record}
            )
            assert stored.status_code == 200
        legacy_batch = {
            "batchId": str(uuid4()),
            "deviceId": str(device_id),
            "records": records,
        }

        timeline = await client.get(
            f"/api/v1/activities/timeline?date={DAY}", headers=headers
        )
        segment_id = next(
            item["id"]
            for item in timeline.json()
            if item.get("context", {}).get("kind") == "detailed"
        )
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        confirmation = {
            "segmentVersion": state.json()["segmentVersion"],
            "selection": {"kind": "unclassified"},
        }
        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json=confirmation,
        )
        assert confirmed.status_code == 200

        completion = {
            "endedAt": "2026-10-07T00:20:00.123456Z",
            "workSeconds": 1100,
            "labelId": str(label.id),
            "description": "",
        }
        completed = await client.put(
            f"/api/v1/focus-sessions/{start['id']}/completion",
            headers=headers,
            json=completion,
        )
        assert completed.status_code == 200

        assert (
            await client.delete("/api/v1/accounts/me", headers=headers)
        ).status_code == 204
        before = await row_counts(factory, account.id, device_id)
        assert all(before.values()), before

        segment = "/api/v1/activities/segments/{segment_id}"
        session_path = "/focus-sessions/{focus_session_id}"
        conversation = "/api/v1/agent/conversations/{conversation_id}"
        calls: dict[tuple[str, str], Callable[[], Call]] = {
            ("GET", "/api/v1/accounts/me"): lambda: ("/api/v1/accounts/me", {}),
            ("DELETE", "/api/v1/accounts/me"): lambda: ("/api/v1/accounts/me", {}),
            ("POST", "/api/v1/devices"): lambda: (
                "/api/v1/devices",
                {"headers": {"Idempotency-Key": idempotency_key}},
            ),
            ("POST", "/api/v1/activities/batches"): lambda: (
                "/api/v1/activities/batches",
                {"json": legacy_batch},
            ),
            ("POST", "/api/v1/activities/batches/legacy"): lambda: (
                "/api/v1/activities/batches/legacy",
                {"json": legacy_batch},
            ),
            ("GET", "/api/v1/activities/timeline"): lambda: (
                f"/api/v1/activities/timeline?date={DAY}",
                {},
            ),
            ("GET", "/api/v1/activities/label-timeline"): lambda: (
                f"/api/v1/activities/label-timeline?date={DAY}",
                {},
            ),
            ("GET", f"{segment}/label-state"): lambda: (
                f"/api/v1/activities/segments/{segment_id}/label-state",
                {},
            ),
            ("PUT", f"{segment}/label-confirmation"): lambda: (
                f"/api/v1/activities/segments/{segment_id}/label-confirmation",
                {"json": confirmation},
            ),
            ("POST", "/api/v1/activities/label-confirmations"): lambda: (
                "/api/v1/activities/label-confirmations",
                {"json": {"items": [{"segmentId": segment_id, **confirmation}]}},
            ),
            ("GET", "/api/v1/labels"): lambda: ("/api/v1/labels", {}),
            ("POST", "/api/v1/auth/logout"): lambda: ("/api/v1/auth/logout", {}),
            ("GET", "/api/v1/focus-sessions"): lambda: (
                f"/api/v1/focus-sessions?date={DAY}",
                {},
            ),
            ("POST", "/api/v1/focus-sessions"): lambda: (
                "/api/v1/focus-sessions",
                {"json": start},
            ),
            ("PUT", f"/api/v1{session_path}/completion"): lambda: (
                f"/api/v1/focus-sessions/{start['id']}/completion",
                {"json": completion},
            ),
            ("GET", "/api/v1/analytics/daily-stats"): lambda: (
                f"/api/v1/analytics/daily-stats?date={DAY}",
                {},
            ),
            ("GET", f"/api/v1/analytics{session_path}"): lambda: (
                f"/api/v1/analytics/focus-sessions/{start['id']}",
                {},
            ),
            ("POST", "/api/v1/agent/questions"): lambda: (
                "/api/v1/agent/questions",
                {"json": {"id": str(uuid4()), "conversationId": None, "text": "집중?"}},
            ),
            ("POST", "/api/v1/agent/questions/stream"): lambda: (
                "/api/v1/agent/questions/stream",
                {"json": {"id": str(uuid4()), "conversationId": None, "text": "집중?"}},
            ),
            ("POST", "/api/v1/agent/questions/{question_id}/stop"): lambda: (
                f"/api/v1/agent/questions/{uuid4()}/stop",
                {},
            ),
            ("GET", "/api/v1/agent/conversations"): lambda: (
                "/api/v1/agent/conversations",
                {},
            ),
            ("GET", conversation): lambda: (
                f"/api/v1/agent/conversations/{uuid4()}",
                {},
            ),
            ("DELETE", conversation): lambda: (
                f"/api/v1/agent/conversations/{uuid4()}",
                {},
            ),
        }
        operations = bearer_operations(app)
        assert set(calls) == operations

        for method, path in sorted(operations):
            url, options = calls[(method, path)]()
            extra_headers = options.pop("headers", {})
            response = await client.request(
                method, url, **options, headers={**headers, **extra_headers}
            )
            assert (response.status_code, response.json()["error"]["status"]) == (
                401,
                "AUTH_INVALID_ACCESS_TOKEN",
            ), (method, path, response.text)

        assert await row_counts(factory, account.id, device_id) == before
    finally:
        async with factory() as session:
            if device_id is not None:
                await session.execute(
                    delete(ActivityRecord).where(
                        activity_records.c.device_id == device_id
                    )
                )
            await session.execute(
                delete(FocusSession).where(focus_sessions.c.account_id == account.id)
            )
            await session.execute(delete_accounts(account.id))
            await session.commit()
