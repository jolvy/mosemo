from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.domain.accounts import Account, AccountBusyError
from mosemo.identity.infrastructure.tables import (
    accounts,
    devices,
    native_auth_codes,
)
from mosemo.platform.database.persistence import AccountLockTimeoutError, lock_account


class AccountRepository:
    async def get_or_create(
        self, db_session: AsyncSession, account: Account
    ) -> tuple[Account, bool]:
        """Insert the account unless its provider identity exists; return it and
        whether this call created it."""
        created = await db_session.scalar(
            insert(Account)
            .values(
                id=account.id,
                provider=account.provider,
                provider_subject=account.provider_subject,
            )
            .on_conflict_do_nothing(
                index_elements=[accounts.c.provider, accounts.c.provider_subject]
            )
            .returning(Account)
        )
        if created is not None:
            return created, True
        existing = await db_session.scalar(
            select(Account)
            .where(accounts.c.provider == account.provider)
            .where(accounts.c.provider_subject == account.provider_subject)
        )
        if existing is None:
            raise RuntimeError("account conflict could not be resolved")
        return existing, False

    async def find(self, db_session: AsyncSession, account_id: UUID) -> Account | None:
        return await db_session.get(Account, account_id, populate_existing=True)

    async def lock_account(self, db_session: AsyncSession, account_id: UUID) -> None:
        """Hold the account advisory lock (the one every source write of the
        account takes) until the transaction ends; raise `AccountBusyError` when
        it is not acquired within the lock timeout."""
        try:
            await lock_account(db_session, account_id)
        except AccountLockTimeoutError as exc:
            raise AccountBusyError from exc

    async def delete_with_devices(
        self, db_session: AsyncSession, account_id: UUID
    ) -> None:
        """Delete the account's devices, then its authorization codes, then the
        account row, without relying on the foreign key cascades."""
        await db_session.execute(
            delete(devices).where(devices.c.account_id == account_id)
        )
        await db_session.execute(
            delete(native_auth_codes).where(
                native_auth_codes.c.account_id == account_id
            )
        )
        await db_session.execute(delete(accounts).where(accounts.c.id == account_id))
