from abc import ABC, abstractmethod
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answers import AnswerUsage


class UsagePolicy(ABC):
    """Whether an account may ask, and what its answers used.

    Both run inside the question use case's transactions; the assembly root
    picks the implementation.
    """

    @abstractmethod
    async def allows(self, db_session: AsyncSession, account_id: UUID) -> bool:
        """Before a question: whether the account may ask it."""

    @abstractmethod
    async def record_usage(self, db_session: AsyncSession, usage: AnswerUsage) -> None:
        """After making an answer, in its finish: for a saved answer and for
        a question the account stopped, also one stopped before any text and
        so not saved. Never for a question no answer was made for or an
        answer dropped because its acceptance expired."""


class AlwaysAllowUsagePolicy(UsagePolicy):
    """The beta policy: every question is allowed and usage is not kept."""

    async def allows(self, db_session: AsyncSession, account_id: UUID) -> bool:
        return True

    async def record_usage(self, db_session: AsyncSession, usage: AnswerUsage) -> None:
        return None
