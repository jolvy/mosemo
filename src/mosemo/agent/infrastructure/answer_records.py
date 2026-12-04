from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answer_records import AnswerRecord


class AnswerRecordRepository:
    """Adds answer records one at a time; they are never changed after."""

    async def add(self, db_session: AsyncSession, record: AnswerRecord) -> None:
        db_session.add(record)
        await db_session.flush()
