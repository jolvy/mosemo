"""Refresh tokens and the login session use cases over a mocked session store."""

import asyncio
import hashlib
from unittest.mock import create_autospec, sentinel
from uuid import uuid4

import pytest

from mosemo.identity.application.tokens import (
    AuthenticateAccessToken,
    InvalidAccessTokenError,
    Logout,
    RefreshSession,
)
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.login_sessions import (
    InvalidRefreshTokenError,
    RefreshToken,
)
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore, Rotation
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.platform.clock import utc_now
from tests.support.clock import FakeClock
from tests.support.identity import token_service
from tests.support.use_cases import TransactionRecorder, record_transactions


@pytest.fixture
def transactions(monkeypatch: pytest.MonkeyPatch) -> TransactionRecorder:
    return record_transactions(
        monkeypatch, "mosemo.identity.application.tokens", "read_snapshot"
    )


def test_refresh_token_is_family_dot_secret_and_stores_only_digests() -> None:
    token = RefreshToken.issue()
    family, secret = token.value.split(".")

    assert len(family) == len(secret) == 43
    assert token.session_id == hashlib.sha256(family.encode()).hexdigest()
    assert token.digest == hashlib.sha256(token.value.encode()).hexdigest()
    assert RefreshToken.parse(token.value) == token
    assert token.value not in repr(token)


def test_rotated_refresh_token_keeps_the_session_and_changes_the_secret() -> None:
    token = RefreshToken.issue()

    rotated = token.rotated()

    assert rotated.session_id == token.session_id
    assert rotated.digest != token.digest


@pytest.mark.parametrize(
    "value",
    [
        "",
        "abc",
        "a" * 43,
        f"{'a' * 43}.{'b' * 42}",
        f"{'a' * 43}.{'b' * 43}.c",
        f"{'a' * 42}!.{'b' * 43}",
    ],
)
def test_malformed_refresh_token_is_invalid(value: str) -> None:
    with pytest.raises(InvalidRefreshTokenError):
        RefreshToken.parse(value)


def sessions_mock(account_id=None):
    sessions = create_autospec(LoginSessionStore, instance=True)
    sessions.find_account.return_value = account_id
    return sessions


def test_authenticate_accepts_a_token_whose_session_is_of_its_account(
    identity_config: IdentityConfig,
) -> None:
    account_id = uuid4()
    sessions = sessions_mock(account_id)
    tokens = token_service(identity_config)
    access_token = tokens.issue_access_token(
        account_id, session_id="sid", now=utc_now()
    )

    authenticated = asyncio.run(
        AuthenticateAccessToken(token_service=tokens, sessions=sessions).execute(
            access_token
        )
    )

    assert authenticated == account_id
    sessions.find_account.assert_awaited_once_with("sid")


@pytest.mark.parametrize("stored", [None, "other"])
def test_authenticate_rejects_a_missing_session_or_another_account(
    identity_config: IdentityConfig, stored: str | None
) -> None:
    account_id = uuid4()
    sessions = sessions_mock(None if stored is None else uuid4())
    tokens = token_service(identity_config)
    access_token = tokens.issue_access_token(
        account_id, session_id="sid", now=utc_now()
    )

    with pytest.raises(InvalidAccessTokenError):
        asyncio.run(
            AuthenticateAccessToken(token_service=tokens, sessions=sessions).execute(
                access_token
            )
        )


def test_logout_deletes_only_the_token_session(identity_config: IdentityConfig) -> None:
    account_id = uuid4()
    sessions = sessions_mock(account_id)
    tokens = token_service(identity_config)
    access_token = tokens.issue_access_token(
        account_id, session_id="sid", now=utc_now()
    )

    asyncio.run(Logout(token_service=tokens, sessions=sessions).execute(access_token))

    sessions.delete.assert_awaited_once_with("sid", account_id=account_id)


def make_refresh(identity_config: IdentityConfig, sessions, *, active: bool = True):
    accounts = create_autospec(AccountQuery, instance=True)
    accounts.exists.return_value = active
    use_case = RefreshSession(
        token_service=token_service(identity_config),
        sessions=sessions,
        accounts=accounts,
        clock=FakeClock(utc_now()),
    )
    return use_case, accounts


def test_refresh_rotates_the_token_and_issues_a_pair(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    account_id = uuid4()
    presented = RefreshToken.issue()
    sessions = sessions_mock(account_id)
    sessions.rotate.return_value = Rotation.ROTATED
    use_case, accounts = make_refresh(identity_config, sessions)

    pair = asyncio.run(use_case.execute(sentinel.db_session, presented.value))

    rotated = RefreshToken.parse(pair.refresh_token)
    assert rotated.session_id == presented.session_id
    assert rotated != presented
    accounts.exists.assert_awaited_once_with(sentinel.db_session, account_id)
    sessions.rotate.assert_awaited_once_with(
        presented.session_id,
        account_id=account_id,
        previous_digest=presented.digest,
        next_digest=rotated.digest,
    )
    claims = token_service(identity_config).decode_access_token(pair.access_token)
    assert (claims.account_id, claims.session_id) == (account_id, presented.session_id)
    assert transactions.entered == 1


@pytest.mark.parametrize("rotation", [Rotation.MISSING, Rotation.REUSED])
def test_refresh_rejects_a_missing_or_reused_token(
    identity_config: IdentityConfig,
    transactions: TransactionRecorder,
    rotation: Rotation,
) -> None:
    sessions = sessions_mock(uuid4())
    sessions.rotate.return_value = rotation
    use_case, _ = make_refresh(identity_config, sessions)

    with pytest.raises(InvalidRefreshTokenError):
        asyncio.run(use_case.execute(sentinel.db_session, RefreshToken.issue().value))


def test_refresh_rejects_an_unknown_session_without_reading_the_account(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    sessions = sessions_mock(None)
    use_case, accounts = make_refresh(identity_config, sessions)

    with pytest.raises(InvalidRefreshTokenError):
        asyncio.run(use_case.execute(sentinel.db_session, RefreshToken.issue().value))

    accounts.exists.assert_not_awaited()
    sessions.rotate.assert_not_awaited()


def test_refresh_of_a_deleted_account_deletes_the_session(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    account_id = uuid4()
    presented = RefreshToken.issue()
    sessions = sessions_mock(account_id)
    use_case, _ = make_refresh(identity_config, sessions, active=False)

    with pytest.raises(InvalidRefreshTokenError):
        asyncio.run(use_case.execute(sentinel.db_session, presented.value))

    sessions.delete.assert_awaited_once_with(
        presented.session_id, account_id=account_id
    )
    sessions.rotate.assert_not_awaited()


def test_refresh_rejects_a_malformed_token_without_the_store(
    identity_config: IdentityConfig, transactions: TransactionRecorder
) -> None:
    sessions = sessions_mock(uuid4())
    use_case, _ = make_refresh(identity_config, sessions)

    with pytest.raises(InvalidRefreshTokenError):
        asyncio.run(use_case.execute(sentinel.db_session, "not-a-refresh-token"))

    sessions.find_account.assert_not_awaited()
