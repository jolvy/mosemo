import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.domain.accounts import Account
from mosemo.identity.domain.login_sessions import SessionStoreUnavailableError
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.platform.database.transactions import read_snapshot, unit_of_work
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase
from mosemo.shared.domain.timezones import Timezone

logger = logging.getLogger(__name__)


class AccountNotFoundError(Exception):
    """The account does not exist or is deleted although its access token is valid."""


class GetAccount(UseCase):
    def __init__(self, *, accounts: AccountRepository) -> None:
        self._accounts = accounts

    async def execute(self, db_session: AsyncSession, account_id: UUID) -> Account:
        async with read_snapshot(db_session):
            account = await self._accounts.find(db_session, account_id)
        if account is None or account.is_deleted:
            raise AccountNotFoundError
        return account


class ChangeAccountTimezone(UseCase):
    """Change the account timezone in one transaction: the account lock, the
    UPDATE, then the BEFORE_COMMIT handlers (analytics marks its past dates
    with the new timezone) before the commit (ADR 0016 「변경 표시」)."""

    def __init__(
        self, *, accounts: AccountRepository, dispatcher: EventDispatcher
    ) -> None:
        self._accounts = accounts
        self._dispatcher = dispatcher

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, timezone: Timezone
    ) -> None:
        async with unit_of_work(db_session, self._dispatcher):
            await self._accounts.lock_account(db_session, account_id)
            account = await self._accounts.find(db_session, account_id)
            if account is None:
                raise AccountNotFoundError
            account.change_timezone(timezone)


class RequestAccountDeletion(UseCase):
    """Mark the account deleted in one transaction under the account lock, so
    no source write of the account runs at the same time, then delete all of
    its login sessions.

    The deletion is settled once committed: a session store failure after it
    is only logged, and a refresh of a remaining session is refused by the
    account check.
    """

    def __init__(
        self,
        *,
        accounts: AccountRepository,
        sessions: LoginSessionStore,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._sessions = sessions
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(self, db_session: AsyncSession, account_id: UUID) -> None:
        async with unit_of_work(db_session, self._dispatcher):
            await self._accounts.lock_account(db_session, account_id)
            account = await self._accounts.find(db_session, account_id)
            if account is None:
                raise AccountNotFoundError
            account.request_deletion(self._clock())
        try:
            await self._sessions.delete_account_sessions(account_id)
        except SessionStoreUnavailableError:
            logger.warning(
                "login sessions of a deleted account were not deleted",
                extra={"operation": "account_deletion"},
            )


@dataclass(frozen=True, slots=True)
class DeletedAccount:
    account_id: UUID
    deleted_at: datetime


class AccountDirectory:
    """Account checks for other contexts inside their use case transaction.

    A deleted account reads as missing: every method raises
    `AccountNotFoundError` for it.
    """

    def __init__(
        self, *, accounts: AccountQuery, account_rows: AccountRepository
    ) -> None:
        self._accounts = accounts
        self._account_rows = account_rows

    async def ensure_active(self, db_session: AsyncSession, account_id: UUID) -> None:
        if not await self._accounts.exists(db_session, account_id):
            raise AccountNotFoundError

    async def get_timezone(
        self, db_session: AsyncSession, account_id: UUID
    ) -> Timezone:
        timezone = await self._accounts.find_timezone(db_session, account_id)
        if timezone is None:
            raise AccountNotFoundError
        return timezone

    async def read_timezone_for_share(
        self, db_session: AsyncSession, account_id: UUID
    ) -> Timezone:
        """The account timezone, holding a FOR SHARE row lock until the caller's
        transaction ends so the timezone cannot change under it."""
        timezone = await self._accounts.find_timezone_for_share(db_session, account_id)
        if timezone is None:
            raise AccountNotFoundError
        return timezone

    async def list_deleted_accounts(
        self, db_session: AsyncSession
    ) -> list[DeletedAccount]:
        """Accounts marked deleted, oldest `deleted_at` first."""
        rows = await self._accounts.list_deleted(db_session)
        return [
            DeletedAccount(account_id=account_id, deleted_at=deleted_at)
            for account_id, deleted_at in rows
        ]

    async def purge_account(self, db_session: AsyncSession, account_id: UUID) -> None:
        """Delete the account's devices and account row in the caller's
        transaction; the other contexts' rows must be gone first."""
        await self._account_rows.delete_with_devices(db_session, account_id)
