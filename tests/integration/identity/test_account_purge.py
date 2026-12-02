from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.bootstrap import create_account_directory
from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.infrastructure.tables import accounts, devices, native_auth_codes
from mosemo.identity.public import DeletedAccount
from tests.support.purge import count_rows, new_account, new_device

DELETED_AT = datetime(2026, 11, 20, tzinfo=UTC)


async def mark_deleted(
    session: AsyncSession, account_id: UUID, deleted_at: datetime
) -> None:
    await session.execute(
        update(accounts)
        .where(accounts.c.id == account_id)
        .values(deleted_at=deleted_at)
    )


def add_auth_code(session: AsyncSession, account_id: UUID, digest: str) -> None:
    session.add(
        NativeAuthCode(
            code_digest=digest,
            account_id=account_id,
            code_challenge="c" * 43,
            expires_at=DELETED_AT,
        )
    )


@pytest.mark.asyncio
async def test_list_deleted_accounts_returns_only_deleted_oldest_first(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    later = await new_account(session)
    earlier = await new_account(session)
    active = await new_account(session)
    await mark_deleted(session, later, DELETED_AT + timedelta(hours=1))
    await mark_deleted(session, earlier, DELETED_AT)

    listed = await create_account_directory().list_deleted_accounts(session)

    ours = [item for item in listed if item.account_id in {later, earlier, active}]
    assert ours == [
        DeletedAccount(account_id=earlier, deleted_at=DELETED_AT),
        DeletedAccount(account_id=later, deleted_at=DELETED_AT + timedelta(hours=1)),
    ]
    deleted_ats = [item.deleted_at for item in listed]
    assert deleted_ats == sorted(deleted_ats)


@pytest.mark.asyncio
async def test_purge_account_deletes_its_devices_codes_and_row_only(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    for owner in (account_id, other_id):
        await new_device(session, owner)
        await new_device(session, owner)
        add_auth_code(session, owner, f"{owner.hex}{'0' * 32}")
    await mark_deleted(session, account_id, DELETED_AT)
    await session.flush()

    await create_account_directory().purge_account(session, account_id)

    assert await count_rows(session, devices, account_id=account_id) == 0
    assert await count_rows(session, native_auth_codes, account_id=account_id) == 0
    assert await count_rows(session, accounts, id=account_id) == 0
    assert await count_rows(session, devices, account_id=other_id) == 2
    assert await count_rows(session, native_auth_codes, account_id=other_id) == 1
    assert await count_rows(session, accounts, id=other_id) == 1
