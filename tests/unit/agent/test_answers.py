"""Question settings and the beta usage policy (#429)."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.application.usage import AlwaysAllowUsagePolicy
from mosemo.agent.domain.answers import (
    DEFAULT_ANSWER_TIMEOUT,
    AnswerUsage,
    QuestionSettings,
)


def test_questions_are_taken_with_a_45_second_limit_by_default() -> None:
    settings = QuestionSettings()
    assert settings.questions_enabled
    assert settings.answer_timeout == DEFAULT_ANSWER_TIMEOUT == timedelta(seconds=45)


def test_an_acceptance_expires_after_twice_the_answer_limit() -> None:
    settings = QuestionSettings(answer_timeout=timedelta(seconds=10))
    assert settings.acceptance_expiry == timedelta(seconds=20)


@pytest.mark.asyncio
async def test_the_beta_policy_allows_every_question() -> None:
    """AC-9014."""
    policy = AlwaysAllowUsagePolicy()
    account_id = uuid4()
    session = AsyncSession()
    for _ in range(3):
        assert await policy.allows(session, account_id)
    await policy.record_usage(
        session,
        AnswerUsage(
            account_id=account_id,
            model="openai:fake-model",
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
        ),
    )
