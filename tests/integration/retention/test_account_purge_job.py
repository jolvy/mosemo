"""The deleted account purge job (#400 TC-3, TC-5, TC-7, TC-10, TC-12).

Each test runs on a database of its own module (the job takes every deleted
account) and truncates it afterwards.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent.bootstrap import create_agent_purger
from mosemo.analytics.bootstrap import create_analytics_purger
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.entrypoints.api.routes import v1_api_router
from mosemo.identity.application.accounts import AccountDirectory
from mosemo.identity.application.sign_in import ExchangeAuthorizationCode, LogIn
from mosemo.identity.bootstrap import (
    IdentityConfig,
    create_account_directory,
    create_device_directory,
)
from mosemo.identity.domain.accounts import AccountProvider
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.authorization_codes import (
    AuthorizationCodeStore,
)
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.labeling.bootstrap import create_labeling_purger
from mosemo.labels.bootstrap import create_label_purger
from mosemo.observation.bootstrap import create_observation_purger
from mosemo.platform.clock import utc_now
from mosemo.platform.providers import get_session
from mosemo.platform.scheduling import BatchJob, JobReport
from mosemo.retention.application.purge import (
    AccountDataEraser,
    PurgeDeletedAccounts,
)
from mosemo.retention.bootstrap import (
    create_account_data_eraser,
    create_account_purge_job,
)
from mosemo.retention.domain.purges import PurgeStep
from mosemo.retention.infrastructure.purges import AccountPurgeRepository
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.clock import FakeClock
from tests.support.identity import (
    current_account_provider,
    issue_access_token,
    login_session_store,
    sign_up_dispatcher,
    token_service,
)
from tests.support.purge import START
from tests.support.retention import (
    QUESTIONS,
    RECORDS,
    SeededAccount,
    account_rows,
    mark_deleted,
    no_rows,
    seed_account,
    total_rows,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 3, 19, tzinfo=UTC)
# Small enough that the records take several batches.
SMALL_BATCH = 2
CODE_VERIFIER = "A" * 43

type Factory = async_sessionmaker[AsyncSession]


class StopPurgeError(Exception):
    """The test double's stop."""


def eraser() -> AccountDataEraser:
    return create_account_data_eraser(
        observation=create_observation_purger(devices=create_device_directory()),
        labeling=create_labeling_purger(),
        agent=create_agent_purger(),
        analytics=create_analytics_purger(),
        labels=create_label_purger(),
    )


class InterruptingEraser(AccountDataEraser):
    """Raises on the `call`-th deletion call of `step` for `account_id`."""

    def __init__(self, *, step: PurgeStep, call: int, account_id: UUID) -> None:
        super().__init__(
            observation=create_observation_purger(devices=create_device_directory()),
            labeling=create_labeling_purger(),
            agent=create_agent_purger(),
            analytics=create_analytics_purger(),
            labels=create_label_purger(),
        )
        self.step = step
        self.call = call
        self.account_id = account_id
        self.calls = 0

    async def delete_batch(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        step: PurgeStep,
        batch_size: int,
    ) -> int:
        if step is self.step and account_id == self.account_id:
            self.calls += 1
            if self.calls >= self.call:
                raise StopPurgeError
        return await super().delete_batch(
            db_session, account_id, step=step, batch_size=batch_size
        )


class InterruptingDirectory(AccountDirectory):
    """Raises just before the finishing transaction deletes the identity rows."""

    def __init__(self) -> None:
        super().__init__(accounts=AccountQuery(), account_rows=AccountRepository())

    async def purge_account(self, db_session: AsyncSession, account_id: UUID) -> None:
        raise StopPurgeError


def purge_job(
    factory: Factory,
    *,
    purge_eraser: AccountDataEraser | None = None,
) -> BatchJob:
    return create_account_purge_job(
        factory,
        accounts=create_account_directory(),
        eraser=purge_eraser or eraser(),
        dispatcher=EventDispatcher(),
        clock=FakeClock(NOW),
    )


async def purge_row(factory: Factory, account_id: UUID) -> dict[str, object] | None:
    async with factory() as session:
        row = (
            (
                await session.execute(
                    text("SELECT * FROM account_purges WHERE account_id = :id"),
                    {"id": account_id},
                )
            )
            .mappings()
            .first()
        )
    return dict(row) if row is not None else None


async def seed_pair(factory: Factory) -> tuple[SeededAccount, SeededAccount]:
    """A deleted account A and an active account B with a row in every table."""
    deleted = await seed_account(factory)
    kept = await seed_account(factory)
    await mark_deleted(factory, deleted, minutes=0)
    return deleted, kept


async def assert_purged(
    factory: Factory,
    deleted: SeededAccount,
    kept: SeededAccount,
    kept_before: dict[str, int],
) -> None:
    """TC-3's end state: no row of A anywhere, A's purge finished, B unchanged."""
    assert await account_rows(factory, deleted) == no_rows()
    assert await account_rows(factory, kept) == kept_before
    # Only B's rows remain, so nothing of A is left under another key.
    assert await total_rows(factory) == kept_before
    assert await purge_row(factory, deleted.account_id) == {
        "account_id": deleted.account_id,
        "requested_at": START,
        "started_at": NOW,
        "finished_at": NOW,
    }
    assert await purge_row(factory, kept.account_id) is None


@pytest_asyncio.fixture
async def api(
    factory: Factory, identity_config: IdentityConfig
) -> AsyncIterator[httpx2.AsyncClient]:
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
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


def bearer(identity_config: IdentityConfig, account_id: UUID) -> dict[str, str]:
    token = issue_access_token(identity_config, account_id, utc_now())
    return {"Authorization": f"Bearer {token}"}


async def test_job_deletes_every_row_of_the_deleted_account_only(
    factory: Factory,
) -> None:
    """TC-3."""
    deleted, kept = await seed_pair(factory)
    kept_before = await account_rows(factory, kept)
    assert all(kept_before.values()), kept_before
    assert await account_rows(factory, deleted) == kept_before

    report = await purge_job(factory).run()

    assert report == JobReport(fields={"accounts": 1, "purged": 1, "failed": 0})
    await assert_purged(factory, deleted, kept, kept_before)


async def test_batches_smaller_than_the_agent_rows_delete_them_all(
    factory: Factory,
) -> None:
    """AC-9013, TC-5: A's conversation has more chained questions than a
    batch; a run to the end leaves none of A's agent rows and all of B's."""
    deleted, kept = await seed_pair(factory)
    kept_before = await account_rows(factory, kept)
    assert kept_before["agent_questions"] == QUESTIONS > SMALL_BATCH
    purge = PurgeDeletedAccounts(
        accounts=create_account_directory(),
        eraser=eraser(),
        purges=AccountPurgeRepository(),
        dispatcher=EventDispatcher(),
        clock=FakeClock(NOW),
    )

    async with factory() as session:
        report = await purge.execute(session, batch_size=SMALL_BATCH)

    assert report.fields() == {"accounts": 1, "purged": 1, "failed": 0}
    left = await account_rows(factory, deleted)
    assert {table: left[table] for table in AGENT_TABLES} == dict.fromkeys(
        AGENT_TABLES, 0
    )
    await assert_purged(factory, deleted, kept, kept_before)


async def test_a_second_run_changes_nothing(factory: Factory) -> None:
    deleted, kept = await seed_pair(factory)
    kept_before = await account_rows(factory, kept)
    await purge_job(factory).run()

    report = await purge_job(factory).run()

    assert report == JobReport(fields={"accounts": 0, "purged": 0, "failed": 0})
    await assert_purged(factory, deleted, kept, kept_before)


AGENT_TABLES = ("agent_answer_records", "agent_questions", "agent_conversations")
INTERRUPTIONS = {
    "after segments": (PurgeStep.LABEL_CONFIRMATIONS, 1),
    "during records": (PurgeStep.ACTIVITY_RECORDS, 2),
    "during questions": (PurgeStep.AGENT_QUESTIONS, 2),
    "after receipts": (PurgeStep.DAILY_STATS, 1),
}


@pytest.mark.parametrize("stop", [*INTERRUPTIONS, "before finishing"])
async def test_an_interrupted_purge_is_redone_by_the_next_run(
    factory: Factory,
    api: httpx2.AsyncClient,
    identity_config: IdentityConfig,
    stop: str,
) -> None:
    """TC-5: stopped at `stop`, A stays unfinished and its token gets 401; the
    next run ends in TC-3's state."""
    deleted, kept = await seed_pair(factory)
    kept_before = await account_rows(factory, kept)
    if stop in INTERRUPTIONS:
        step, call = INTERRUPTIONS[stop]
        accounts = create_account_directory()
        purge_eraser = InterruptingEraser(
            step=step, call=call, account_id=deleted.account_id
        )
    else:
        accounts = InterruptingDirectory()
        purge_eraser = eraser()
    purge = PurgeDeletedAccounts(
        accounts=accounts,
        eraser=purge_eraser,
        purges=AccountPurgeRepository(),
        dispatcher=EventDispatcher(),
        clock=FakeClock(NOW),
    )

    async with factory() as session:
        report = await purge.execute(session, batch_size=SMALL_BATCH)

    assert report.failed
    assert report.fields() == {"accounts": 1, "purged": 0, "failed": 1}
    stored = await purge_row(factory, deleted.account_id)
    assert stored is not None
    assert stored["finished_at"] is None
    left = await account_rows(factory, deleted)
    assert left["accounts"] == 1
    if stop == "during records":
        # One batch was committed before the stop.
        assert left["activity_records"] == RECORDS - SMALL_BATCH
    if stop == "during questions":
        assert left["agent_questions"] == QUESTIONS - SMALL_BATCH
    me = await api.get(
        "/api/v1/accounts/me", headers=bearer(identity_config, deleted.account_id)
    )
    assert me.status_code == 401

    rerun = await purge_job(factory).run()

    assert rerun is not None
    assert not rerun.failed
    await assert_purged(factory, deleted, kept, kept_before)


async def test_a_failing_account_waits_and_the_others_are_purged(
    factory: Factory,
) -> None:
    """TC-12: A (deleted first) raises in one purger; B is purged anyway."""
    first = await seed_account(factory)
    second = await seed_account(factory)
    await mark_deleted(factory, first, minutes=0)
    await mark_deleted(factory, second, minutes=1)
    first_before = await account_rows(factory, first)

    report = await purge_job(
        factory,
        purge_eraser=InterruptingEraser(
            step=PurgeStep.FOCUS_SESSIONS, call=1, account_id=first.account_id
        ),
    ).run()

    assert report == JobReport(
        fields={"accounts": 2, "purged": 1, "failed": 1}, failed=True
    )
    assert await account_rows(factory, second) == no_rows()
    second_purge = await purge_row(factory, second.account_id)
    assert second_purge is not None
    assert second_purge["finished_at"] == NOW
    first_purge = await purge_row(factory, first.account_id)
    assert first_purge is not None
    assert first_purge["finished_at"] is None
    # A's steps before focus sessions ran; the rest of its rows are still there.
    left = await account_rows(factory, first)
    assert left["activity_records"] == 0
    assert left["focus_sessions"] == first_before["focus_sessions"]
    assert left["accounts"] == 1


async def test_purge_without_the_device_foreign_key(factory: Factory) -> None:
    """TC-10: with `devices_account_id_fkey` gone, a deleted account whose
    record is in a focus session still ends in TC-3's state."""
    async with factory() as session, session.begin():
        await session.execute(
            text("ALTER TABLE devices DROP CONSTRAINT devices_account_id_fkey")
        )
    try:
        deleted, kept = await seed_pair(factory)
        kept_before = await account_rows(factory, kept)

        report = await purge_job(factory).run()

        assert report is not None
        assert not report.failed
        await assert_purged(factory, deleted, kept, kept_before)
    finally:
        async with factory() as session, session.begin():
            await session.execute(
                text(
                    "ALTER TABLE devices ADD CONSTRAINT devices_account_id_fkey "
                    "FOREIGN KEY (account_id) REFERENCES accounts (id) "
                    "ON DELETE CASCADE"
                )
            )


class FixedKakao:
    """The OAuth client of a Kakao user who signs in again."""

    def __init__(self, subject: str) -> None:
        self.subject = subject

    def create_authorization_url(self, *, state: str) -> str:
        raise NotImplementedError

    async def get_user_id(self, *, code: str) -> str:
        return self.subject


async def sign_in_again(
    factory: Factory, redis_client: Redis, identity_config: IdentityConfig, subject: str
) -> str:
    """Sign in with Kakao user `subject`, exchange the code, and return an
    access token of the signed-in account that the `api` provider accepts."""
    auth_codes = AuthorizationCodeStore(redis_client, ttl=timedelta(minutes=5))
    async with factory() as session:
        code = await LogIn(
            accounts=AccountRepository(),
            auth_codes=auth_codes,
            dispatcher=sign_up_dispatcher(),
            clock=utc_now,
        ).execute(
            session,
            oauth_clients=lambda _: FixedKakao(subject),
            provider=AccountProvider.KAKAO,
            code="kakao-code",
            code_challenge=create_code_challenge(CODE_VERIFIER),
        )
    async with factory() as session:
        tokens = await ExchangeAuthorizationCode(
            accounts=AccountQuery(),
            auth_codes=auth_codes,
            sessions=login_session_store(redis_client, identity_config),
            token_service=token_service(identity_config),
            clock=utc_now,
        ).execute(
            session,
            authorization_code=code,
            code_verifier=CODE_VERIFIER,
        )
    claims = token_service(identity_config).decode_access_token(tokens.access_token)
    return issue_access_token(identity_config, claims.account_id, utc_now())


async def test_signing_in_again_after_the_purge_creates_a_new_account(
    factory: Factory,
    api: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    """TC-7."""
    deleted, _ = await seed_pair(factory)
    old_headers = bearer(identity_config, deleted.account_id)
    report = await purge_job(factory).run()
    assert report is not None
    assert not report.failed

    token = await sign_in_again(
        factory, integration_redis, identity_config, deleted.provider_subject
    )
    me = await api.get(
        "/api/v1/accounts/me", headers={"Authorization": f"Bearer {token}"}
    )
    old = await api.get("/api/v1/accounts/me", headers=old_headers)

    assert me.status_code == 200
    assert me.json()["id"] != str(deleted.account_id)
    assert old.status_code == 401
