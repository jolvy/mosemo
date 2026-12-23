import asyncio
import logging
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
from mosemo.identity.domain.login_sessions import SessionStoreUnavailableError
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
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


def use_case(
    repository: AccountRepository, sessions: LoginSessionStore | None = None
) -> RequestAccountDeletion:
    return RequestAccountDeletion(
        accounts=repository,
        sessions=sessions or create_autospec(LoginSessionStore, instance=True),
        dispatcher=EventDispatcher(),
        clock=FakeClock(NOW),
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


def test_use_case_deletes_the_login_sessions_after_the_commit(
    transactions: TransactionRecorder,
) -> None:
    account = active_account()
    repository = create_autospec(AccountRepository, instance=True)
    repository.find.return_value = account
    sessions = create_autospec(LoginSessionStore, instance=True)
    committed_at_delete = []
    sessions.delete_account_sessions.side_effect = lambda _account_id: (
        committed_at_delete.append(transactions.committed)
    )

    asyncio.run(use_case(repository, sessions).execute(sentinel.db_session, account.id))

    sessions.delete_account_sessions.assert_awaited_once_with(account.id)
    assert committed_at_delete == [1]


def test_use_case_settles_the_deletion_when_the_sessions_cannot_be_deleted(
    transactions: TransactionRecorder,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alembic's fileConfig disables loggers imported before the migration tests run.
    logger_name = "mosemo.identity.application.accounts"
    monkeypatch.setattr(logging.getLogger(logger_name), "disabled", False)
    caplog.set_level(logging.WARNING, logger=logger_name)
    account = active_account()
    repository = create_autospec(AccountRepository, instance=True)
    repository.find.return_value = account
    sessions = create_autospec(LoginSessionStore, instance=True)
    sessions.delete_account_sessions.side_effect = SessionStoreUnavailableError

    asyncio.run(use_case(repository, sessions).execute(sentinel.db_session, account.id))

    assert account.deleted_at == NOW
    assert transactions.committed == 1
    assert [record.levelname for record in caplog.records] == ["WARNING"]


def test_use_case_keeps_the_sessions_when_the_deletion_fails(
    transactions: TransactionRecorder,
) -> None:
    repository = create_autospec(AccountRepository, instance=True)
    repository.find.return_value = None
    sessions = create_autospec(LoginSessionStore, instance=True)

    with pytest.raises(AccountNotFoundError):
        asyncio.run(
            use_case(repository, sessions).execute(sentinel.db_session, uuid4())
        )

    sessions.delete_account_sessions.assert_not_awaited()
