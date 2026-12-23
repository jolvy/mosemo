import asyncio
import hashlib
from datetime import UTC, datetime
from unittest.mock import Mock, create_autospec, sentinel
from uuid import uuid4

import pytest

from mosemo.identity.application.ports import OAuthClient
from mosemo.identity.application.sign_in import (
    AccountDeletionPendingError,
    ExchangeAuthorizationCode,
    InvalidAuthorizationCodeError,
    LogIn,
    OAuthAuthenticationError,
)
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.domain.events import AccountCreated
from mosemo.identity.domain.login_sessions import (
    RefreshToken,
    SessionStoreUnavailableError,
)
from mosemo.identity.domain.oauth import OAuthClientError
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.authorization_codes import AuthorizationCodeStore
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.platform.clock import utc_now
from mosemo.shared.application.events import EventDispatcher
from tests.support.clock import FakeClock
from tests.support.identity import token_service
from tests.support.use_cases import TransactionRecorder, record_transactions

NOW = datetime(2026, 9, 1, tzinfo=UTC)
CODE_VERIFIER = "A" * 43
CODE_CHALLENGE = create_code_challenge(CODE_VERIFIER)


@pytest.fixture
def transactions(monkeypatch: pytest.MonkeyPatch) -> TransactionRecorder:
    return record_transactions(
        monkeypatch,
        "mosemo.identity.application.sign_in",
        "unit_of_work",
        "read_snapshot",
    )


def make_login(identity_config: IdentityConfig, clock: FakeClock):
    oauth_client = create_autospec(OAuthClient, instance=True)
    account_repository = create_autospec(AccountRepository, instance=True)
    auth_code_repository = create_autospec(AuthorizationCodeStore, instance=True)
    get_oauth_client = Mock(return_value=oauth_client)
    use_case = LogIn(
        accounts=account_repository,
        auth_codes=auth_code_repository,
        dispatcher=EventDispatcher(),
        clock=clock,
    )
    return use_case, get_oauth_client, account_repository, auth_code_repository


def log_in(use_case: LogIn, get_oauth_client: Mock) -> str:
    return asyncio.run(
        use_case.execute(
            sentinel.db_session,
            oauth_clients=get_oauth_client,
            provider=AccountProvider.KAKAO,
            code="authorization-code",
            code_challenge=CODE_CHALLENGE,
        )
    )


def test_login_updates_existing_account_and_stores_code(
    identity_config: IdentityConfig,
    monkeypatch,
    transactions: TransactionRecorder,
) -> None:
    fake_clock = FakeClock(NOW)
    use_case, get_oauth_client, account_repository, auth_code_repository = make_login(
        identity_config, fake_clock
    )
    oauth_client = get_oauth_client.return_value
    existing_account = Account(
        id=uuid4(),
        provider=AccountProvider.KAKAO,
        provider_subject="123456789",
    )
    oauth_client.get_user_id.return_value = "123456789"
    account_repository.get_or_create.return_value = (existing_account, False)
    monkeypatch.setattr(
        "mosemo.identity.domain.authorization_codes.secrets.token_urlsafe",
        lambda length: "one-time-authorization-code",
    )

    before = fake_clock.now
    result = log_in(use_case, get_oauth_client)

    assert result == "one-time-authorization-code"
    get_oauth_client.assert_called_once_with(AccountProvider.KAKAO)
    account_repository.get_or_create.assert_awaited_once()
    _, candidate = account_repository.get_or_create.await_args.args
    assert (candidate.provider, candidate.provider_subject) == (
        AccountProvider.KAKAO,
        "123456789",
    )
    assert existing_account.last_authenticated_at >= before
    assert existing_account.events == []
    assert (transactions.entered, transactions.committed) == (1, 1)
    (stored_code,) = auth_code_repository.save.await_args.args
    assert stored_code.code_digest == hashlib.sha256(result.encode()).hexdigest()
    assert stored_code.code_digest != result
    assert stored_code.account_id == existing_account.id
    assert stored_code.code_challenge == CODE_CHALLENGE


def test_login_records_account_created_and_stores_code_for_new_account(
    identity_config: IdentityConfig,
    transactions: TransactionRecorder,
) -> None:
    fake_clock = FakeClock(NOW)
    use_case, get_oauth_client, account_repository, auth_code_repository = make_login(
        identity_config, fake_clock
    )
    oauth_client = get_oauth_client.return_value
    account_id = uuid4()
    oauth_client.get_user_id.return_value = "123456789"
    created = Account(
        id=account_id,
        provider=AccountProvider.KAKAO,
        provider_subject="123456789",
    )
    account_repository.get_or_create.return_value = (created, True)

    result = log_in(use_case, get_oauth_client)

    assert result
    account_repository.get_or_create.assert_awaited_once()
    # Default labels come from the AccountCreated handler, not from sign-in.
    assert created.events == [AccountCreated(account_id=account_id)]
    assert (transactions.entered, transactions.committed) == (1, 1)
    (stored_code,) = auth_code_repository.save.await_args.args
    assert stored_code.account_id == account_id


def test_login_fails_when_account_conflict_cannot_be_resolved(
    identity_config: IdentityConfig,
    transactions: TransactionRecorder,
) -> None:
    fake_clock = FakeClock(NOW)
    use_case, get_oauth_client, account_repository, auth_code_repository = make_login(
        identity_config, fake_clock
    )
    get_oauth_client.return_value.get_user_id.return_value = "123456789"
    account_repository.get_or_create.side_effect = RuntimeError(
        "account conflict could not be resolved"
    )

    with pytest.raises(RuntimeError, match="account conflict could not be resolved"):
        log_in(use_case, get_oauth_client)

    auth_code_repository.save.assert_not_awaited()
    assert transactions.committed == 0


def test_login_converts_client_error(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    fake_clock = FakeClock(NOW)
    use_case, get_oauth_client, account_repository, _ = make_login(
        identity_config, fake_clock
    )
    get_oauth_client.return_value.get_user_id.side_effect = OAuthClientError()

    with pytest.raises(OAuthAuthenticationError):
        log_in(use_case, get_oauth_client)

    account_repository.get_or_create.assert_not_awaited()
    assert transactions.entered == 0


def test_login_stores_the_code_after_the_account_commits(
    identity_config: IdentityConfig,
    transactions: TransactionRecorder,
) -> None:
    use_case, get_oauth_client, account_repository, auth_code_repository = make_login(
        identity_config, FakeClock(NOW)
    )
    get_oauth_client.return_value.get_user_id.return_value = "123456789"
    account = Account(provider=AccountProvider.KAKAO, provider_subject="123456789")
    account_repository.get_or_create.return_value = (account, False)
    committed_at_save = []
    auth_code_repository.save.side_effect = lambda _code: committed_at_save.append(
        transactions.committed
    )

    log_in(use_case, get_oauth_client)

    assert committed_at_save == [1]


def test_login_reports_an_unavailable_code_store_after_the_commit(
    identity_config: IdentityConfig,
    transactions: TransactionRecorder,
) -> None:
    use_case, get_oauth_client, account_repository, auth_code_repository = make_login(
        identity_config, FakeClock(NOW)
    )
    get_oauth_client.return_value.get_user_id.return_value = "123456789"
    account = Account(provider=AccountProvider.KAKAO, provider_subject="123456789")
    account_repository.get_or_create.return_value = (account, False)
    auth_code_repository.save.side_effect = SessionStoreUnavailableError

    with pytest.raises(SessionStoreUnavailableError):
        log_in(use_case, get_oauth_client)

    assert transactions.committed == 1


def make_exchange(identity_config: IdentityConfig, *, active: bool = True):
    auth_codes = create_autospec(AuthorizationCodeStore, instance=True)
    auth_codes.consume.return_value = True
    sessions = create_autospec(LoginSessionStore, instance=True)
    accounts = create_autospec(AccountQuery, instance=True)
    accounts.exists.return_value = active
    use_case = ExchangeAuthorizationCode(
        accounts=accounts,
        auth_codes=auth_codes,
        sessions=sessions,
        token_service=token_service(identity_config),
        # Tokens issued now, so they decode.
        clock=FakeClock(utc_now()),
    )
    return use_case, auth_codes, sessions, accounts


def exchange(use_case: ExchangeAuthorizationCode, *, verifier: str = CODE_VERIFIER):
    return asyncio.run(
        use_case.execute(
            sentinel.db_session,
            authorization_code="one-time-code",
            code_verifier=verifier,
        )
    )


def stored_code(account_id) -> NativeAuthCode:
    return NativeAuthCode(
        code_digest=hashlib.sha256(b"one-time-code").hexdigest(),
        account_id=account_id,
        code_challenge=CODE_CHALLENGE,
    )


def test_exchange_consumes_the_code_and_creates_a_login_session(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    use_case, auth_codes, sessions, accounts = make_exchange(identity_config)
    account_id = uuid4()
    auth_codes.find.return_value = stored_code(account_id)

    pair = exchange(use_case)

    digest = hashlib.sha256(b"one-time-code").hexdigest()
    auth_codes.find.assert_awaited_once_with(digest)
    accounts.exists.assert_awaited_once_with(sentinel.db_session, account_id)
    auth_codes.consume.assert_awaited_once_with(digest)
    refresh = RefreshToken.parse(pair.refresh_token)
    sessions.create.assert_awaited_once_with(
        refresh.session_id, account_id=account_id, refresh_digest=refresh.digest
    )
    claims = token_service(identity_config).decode_access_token(pair.access_token)
    assert (claims.account_id, claims.session_id) == (account_id, refresh.session_id)
    assert transactions.entered == 1


def test_exchange_rejects_a_deleted_account_and_keeps_the_code(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    use_case, auth_codes, sessions, _ = make_exchange(identity_config, active=False)
    auth_codes.find.return_value = stored_code(uuid4())

    with pytest.raises(AccountDeletionPendingError):
        exchange(use_case)

    auth_codes.consume.assert_not_awaited()
    sessions.create.assert_not_awaited()


def test_exchange_rejects_a_wrong_verifier_and_keeps_the_code(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    use_case, auth_codes, sessions, accounts = make_exchange(identity_config)
    auth_codes.find.return_value = stored_code(uuid4())

    with pytest.raises(InvalidAuthorizationCodeError):
        exchange(use_case, verifier="B" * 43)

    accounts.exists.assert_not_awaited()
    auth_codes.consume.assert_not_awaited()
    sessions.create.assert_not_awaited()


@pytest.mark.parametrize("verifier", ["short", "!" * 43])
def test_exchange_rejects_a_malformed_verifier_without_the_store(
    identity_config: IdentityConfig, verifier: str
) -> None:
    use_case, auth_codes, _, _ = make_exchange(identity_config)

    with pytest.raises(InvalidAuthorizationCodeError):
        exchange(use_case, verifier=verifier)

    auth_codes.find.assert_not_awaited()


def test_exchange_rejects_an_unknown_or_expired_code(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    use_case, auth_codes, sessions, _ = make_exchange(identity_config)
    auth_codes.find.return_value = None

    with pytest.raises(InvalidAuthorizationCodeError):
        exchange(use_case)

    sessions.create.assert_not_awaited()


def test_exchange_lost_to_a_concurrent_exchange_creates_no_session(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    use_case, auth_codes, sessions, _ = make_exchange(identity_config)
    auth_codes.find.return_value = stored_code(uuid4())
    auth_codes.consume.return_value = False

    with pytest.raises(InvalidAuthorizationCodeError):
        exchange(use_case)

    sessions.create.assert_not_awaited()


def test_exchange_reports_a_session_that_cannot_be_created_after_consuming(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    use_case, auth_codes, sessions, _ = make_exchange(identity_config)
    auth_codes.find.return_value = stored_code(uuid4())
    sessions.create.side_effect = SessionStoreUnavailableError

    with pytest.raises(SessionStoreUnavailableError):
        exchange(use_case)

    auth_codes.consume.assert_awaited_once()
