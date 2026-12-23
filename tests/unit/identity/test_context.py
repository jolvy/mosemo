import asyncio
from dataclasses import FrozenInstanceError
from uuid import uuid4

import pytest
from fastapi.security import HTTPAuthorizationCredentials

from mosemo.identity.bootstrap import IdentityConfig
from mosemo.platform.clock import utc_now
from mosemo.shared.presentation.current_account import CurrentAccount
from tests.support.identity import current_account_provider, issue_access_token


def test_authenticated_account_is_immutable() -> None:
    context = CurrentAccount(account_id=uuid4())

    with pytest.raises(FrozenInstanceError):
        context.__setattr__("account_id", uuid4())


def test_get_authenticated_account_decodes_account_id(
    identity_config: IdentityConfig,
) -> None:
    account_id = uuid4()
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=issue_access_token(identity_config, account_id, utc_now()),
    )

    context = asyncio.run(
        current_account_provider(identity_config)(credentials=credentials)
    )

    assert context == CurrentAccount(account_id=account_id)
