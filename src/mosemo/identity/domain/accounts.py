from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid7

from mosemo.identity.domain.events import AccountCreated, AccountTimezoneChanged
from mosemo.shared.domain.aggregates import AggregateRoot
from mosemo.shared.domain.timezones import Timezone


class AccountProvider(StrEnum):
    KAKAO = "KAKAO"


class AccountAlreadyDeletedError(Exception):
    """The account already has a deletion request."""


class AccountBusyError(Exception):
    """The account lock was not acquired within the lock timeout."""


@dataclass(eq=False, repr=False, kw_only=True)
class Account(AggregateRoot):
    id: UUID = field(default_factory=uuid7)
    provider: AccountProvider
    provider_subject: str
    timezone: Timezone = field(init=False)
    created_at: datetime = field(init=False)
    last_authenticated_at: datetime = field(init=False)
    deleted_at: datetime | None = field(default=None, init=False)

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def mark_created(self) -> None:
        """Record that this sign-in created the account; the state does not change."""
        self.events.append(AccountCreated(account_id=self.id))

    def authenticate(self, *, now: datetime) -> None:
        self.last_authenticated_at = now

    def change_timezone(self, timezone: Timezone) -> None:
        """Switch to `timezone`; the same timezone changes nothing."""
        if timezone is self.timezone:
            return
        previous = self.timezone
        self.timezone = timezone
        self.events.append(
            AccountTimezoneChanged(
                account_id=self.id, previous=previous, current=timezone
            )
        )

    def request_deletion(self, now: datetime) -> None:
        """Mark the account deleted as of `now`; a second request is rejected."""
        if self.deleted_at is not None:
            raise AccountAlreadyDeletedError
        self.deleted_at = now
