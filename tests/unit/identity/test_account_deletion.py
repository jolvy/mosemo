import asyncio
from datetime import UTC, datetime
from unittest.mock import call, create_autospec, sentinel
from uuid import uuid4

import pytest

from mosemo.identity.application.accounts import (
    AccountNotFoundError,
    RequestAccountDeletion,
)
from mosemo.identity.domain.accounts import (
    Account,
    AccountAlreadyDeletedError,
    AccountBusyError,
    AccountProvider,
)
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.shared.application.events import EventDispatcher
from tests.support.clock import FakeClock
from tests.support.use_cases import TransactionRecorder, record_transactions

NOW = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)


def active_account() -> Account:
    return Account(provider=AccountProvider.KAKAO, provider_subject="subject")


def test_new_account_is_not_deleted() -> None:
    assert active_account().deleted_at is None


def test_request_deletion_records_the_request_time() -> None:
    account = active_account()

    account.request_deletion(NOW)

    assert account.deleted_at == NOW
    assert account.events == []


def test_request_deletion_of_a_deleted_account_keeps_the_first_time() -> None:
    account = active_account()
    account.request_deletion(NOW)

    with pytest.raises(AccountAlreadyDeletedError):
        account.request_deletion(datetime(2026, 12, 3, tzinfo=UTC))

    assert account.deleted_at == NOW


@pytest.fixture
def transactions(monkeypatch: pytest.MonkeyPatch) -> TransactionRecorder:
    return record_transactions(
        monkeypatch, "mosemo.identity.application.accounts", "unit_of_work"
    )


def use_case(repository: AccountRepository) -> RequestAccountDeletion:
    return RequestAccountDeletion(
        accounts=repository, dispatcher=EventDispatcher(), clock=FakeClock(NOW)
    )


def test_use_case_locks_then_loads_then_marks_the_account(
    transactions: TransactionRecorder,
) -> None:
    account = active_account()
    repository = create_autospec(AccountRepository, instance=True)
    repository.find.return_value = account

    asyncio.run(use_case(repository).execute(sentinel.db_session, account.id))

    assert repository.mock_calls == [
        call.lock_account(sentinel.db_session, account.id),
        call.find(sentinel.db_session, account.id),
    ]
    assert account.deleted_at == NOW
    assert transactions.committed == 1


def test_use_case_rejects_a_missing_account(transactions: TransactionRecorder) -> None:
    repository = create_autospec(AccountRepository, instance=True)
    repository.find.return_value = None

    with pytest.raises(AccountNotFoundError):
        asyncio.run(use_case(repository).execute(sentinel.db_session, uuid4()))

    assert transactions.committed == 0


def test_use_case_does_not_load_the_account_without_the_lock(
    transactions: TransactionRecorder,
) -> None:
    repository = create_autospec(AccountRepository, instance=True)
    repository.lock_account.side_effect = AccountBusyError

    with pytest.raises(AccountBusyError):
        asyncio.run(use_case(repository).execute(sentinel.db_session, uuid4()))

    repository.find.assert_not_awaited()
    assert transactions.committed == 0
