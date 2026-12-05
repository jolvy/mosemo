"""Seed every table of an account and count its rows for the purge job tests (#400)."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.analytics.domain.definition import CURRENT_DEFINITION
from mosemo.analytics.domain.stored_stats import StoredDailyStats
from mosemo.analytics.infrastructure.daily_stats import DailyStatsRepository
from mosemo.analytics.infrastructure.markers import RecomputeMarkerRepository
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.infrastructure.tables import accounts
from mosemo.labeling.domain.proposals import ActivityLabelProposalStatus
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    activity_label_proposals,
    label_activity_embeddings,
    label_suggestion_thresholds,
)
from mosemo.labels.infrastructure.tables import labels
from mosemo.observation.domain.timeline import SegmentType
from mosemo.observation.infrastructure.tables import (
    activity_batch_receipts,
    activity_records,
    activity_timeline_segments,
    focus_session_pauses,
    focus_sessions,
)
from mosemo.retention.domain.purges import PurgeStep
from mosemo.shared.domain.timezones import Timezone
from tests.support.agent import add_answer_records, add_conversation, add_questions
from tests.support.daily_stats import daily_stats
from tests.support.purge import START, add_records, new_device

# The table each purge step deletes from.
TABLE_OF_STEP = {
    PurgeStep.TIMELINE_SEGMENTS: "activity_timeline_segments",
    PurgeStep.LABEL_CONFIRMATIONS: "activity_label_confirmations",
    PurgeStep.LABEL_PROPOSALS: "activity_label_proposals",
    PurgeStep.LABEL_SUGGESTION_THRESHOLDS: "label_suggestion_thresholds",
    PurgeStep.LABEL_ACTIVITY_EMBEDDINGS: "label_activity_embeddings",
    PurgeStep.ACTIVITY_RECORDS: "activity_records",
    PurgeStep.FOCUS_SESSIONS: "focus_sessions",
    PurgeStep.BATCH_RECEIPTS: "activity_batch_receipts",
    PurgeStep.AGENT_ANSWER_RECORDS: "agent_answer_records",
    PurgeStep.AGENT_QUESTIONS: "agent_questions",
    PurgeStep.AGENT_CONVERSATIONS: "agent_conversations",
    PurgeStep.DAILY_STATS: "analytics_daily_stats",
    PurgeStep.DAILY_MARKERS: "analytics_daily_markers",
    PurgeStep.LABELS: "labels",
}
# Deleted with their focus session by the FOCUS_SESSIONS step (FK CASCADE).
CASCADED_TABLES = ("focus_session_pauses",)
# The finishing transaction's identity rows.
FINISHING_TABLES = ("devices", "native_auth_codes", "accounts")
PURGED_TABLES = (*TABLE_OF_STEP.values(), *CASCADED_TABLES, *FINISHING_TABLES)

# Two and a half purge batches of size 2 (TC-5 stops between two of them).
RECORDS = 5
# More questions than a batch of size 2, chained by `previous_question_id`.
QUESTIONS = 5
FIRST_DAY = date(2026, 11, 1)


@dataclass(frozen=True)
class SeededAccount:
    account_id: UUID
    provider_subject: str
    device_ids: tuple[UUID, ...]
    session_ids: tuple[UUID, ...]


async def _seed_label(session: AsyncSession, account_id: UUID) -> UUID:
    label_id = uuid4()
    await session.execute(
        insert(labels).values(id=label_id, account_id=account_id, display_name="일")
    )
    return label_id


async def _seed_focus_session(
    session: AsyncSession, account_id: UUID, device_id: UUID, label_id: UUID
) -> UUID:
    session_id = uuid4()
    await session.execute(
        insert(focus_sessions).values(
            id=session_id,
            account_id=account_id,
            device_id=device_id,
            label_id=label_id,
            started_at=START,
            ended_at=START + timedelta(hours=1),
            target_seconds=0,
            work_seconds=3000,
        )
    )
    await session.execute(
        insert(focus_session_pauses).values(
            focus_session_id=session_id,
            started_at=START + timedelta(minutes=10),
            ended_at=START + timedelta(minutes=20),
        )
    )
    return session_id


async def _seed_labeling(
    session: AsyncSession, account_id: UUID, event_ids: list[UUID], label_id: UUID
) -> None:
    await session.execute(
        insert(activity_timeline_segments).values(
            account_id=account_id,
            segment_type=SegmentType.CAPTURE_GAP,
            started_at=START,
            ended_at=START + timedelta(minutes=1),
            first_event_id=event_ids[0],
            reason="test",
        )
    )
    await session.execute(
        insert(activity_label_confirmations).values(
            id=uuid4(),
            account_id=account_id,
            first_event_id=event_ids[0],
            segment_version="v1",
            label_id=label_id,
            confirmed_at=START,
            updated_at=START,
        )
    )
    await session.execute(
        insert(activity_label_proposals).values(
            id=uuid4(),
            account_id=account_id,
            first_event_id=event_ids[1],
            segment_version="v1",
            status=ActivityLabelProposalStatus.FAILED,
            suggested_label_id=label_id,
            attempt_count=3,
        )
    )
    await session.execute(
        insert(label_suggestion_thresholds).values(
            account_id=account_id, value=0.7, evaluated_at=START
        )
    )
    await session.execute(
        insert(label_activity_embeddings).values(
            id=uuid4(),
            account_id=account_id,
            activity="코드 작성",
            embedding=[0.0] * 768,
            model="test",
        )
    )


async def _seed_analytics(session: AsyncSession, account_id: UUID) -> None:
    await DailyStatsRepository().save_if_newer(
        session,
        StoredDailyStats(
            account_id=account_id,
            local_date=FIRST_DAY,
            source_version=1,
            definition_version=CURRENT_DEFINITION.version,
            timezone=Timezone.ASIA_SEOUL,
            computed_at=START,
            stats=daily_stats(),
        ),
    )
    await RecomputeMarkerRepository().upsert_source(
        session,
        account_id=account_id,
        local_date=FIRST_DAY + timedelta(days=1),
        eligible_at=START,
        now=START,
    )


async def _seed_agent(session: AsyncSession, account_id: UUID) -> None:
    conversation_id = await add_conversation(session, account_id)
    await add_questions(session, account_id, conversation_id, QUESTIONS)
    await add_conversation(session, account_id)
    await add_answer_records(session, account_id, RECORDS)


async def seed_account(
    factory: async_sessionmaker[AsyncSession],
) -> SeededAccount:
    """An account with a row in every table that reaches `accounts`, including a
    record in a focus session, and commit it."""
    subject = str(uuid4())
    async with factory() as session, session.begin():
        account = Account(provider=AccountProvider.KAKAO, provider_subject=subject)
        session.add(account)
        await session.flush()
        account_id = account.id
        session.add(
            NativeAuthCode(
                code_digest=uuid4().hex * 2,
                account_id=account_id,
                code_challenge="c" * 43,
                expires_at=START,
            )
        )
        device_id = await new_device(session, account_id)
        label_id = await _seed_label(session, account_id)
        session_id = await _seed_focus_session(session, account_id, device_id, label_id)
        event_ids = await add_records(session, device_id, RECORDS)
        await session.execute(
            update(activity_records)
            .where(activity_records.c.event_id == event_ids[-1])
            .values(focus_session_id=session_id)
        )
        await _seed_labeling(session, account_id, event_ids, label_id)
        await session.execute(
            insert(activity_batch_receipts).values(
                account_id=account_id,
                device_id=device_id,
                batch_id=uuid4(),
                fingerprint="test",
                results=[],
            )
        )
        await _seed_analytics(session, account_id)
        await _seed_agent(session, account_id)
    return SeededAccount(
        account_id=account_id,
        provider_subject=subject,
        device_ids=(device_id,),
        session_ids=(session_id,),
    )


async def mark_deleted(
    factory: async_sessionmaker[AsyncSession], seeded: SeededAccount, *, minutes: int
) -> None:
    """Mark the account deleted `minutes` after `START` (earlier purges first)."""
    async with factory() as session, session.begin():
        await session.execute(
            update(accounts)
            .where(accounts.c.id == seeded.account_id)
            .values(deleted_at=START + timedelta(minutes=minutes))
        )


_CONDITIONS = {
    "accounts": "id = :account_id",
    "devices": "account_id = :account_id",
    "activity_records": "device_id = ANY(:device_ids)",
    "focus_session_pauses": "focus_session_id = ANY(:session_ids)",
}


async def account_rows(
    factory: async_sessionmaker[AsyncSession], seeded: SeededAccount
) -> dict[str, int]:
    """The account's rows in every purged table, found by its remembered IDs."""
    params = {
        "account_id": seeded.account_id,
        "device_ids": list(seeded.device_ids),
        "session_ids": list(seeded.session_ids),
    }
    async with factory() as session:
        return {
            table: (
                await session.scalar(
                    text(
                        f"SELECT count(*) FROM {table} WHERE "
                        + _CONDITIONS.get(table, "account_id = :account_id")
                    ),
                    params,
                )
                or 0
            )
            for table in PURGED_TABLES
        }


async def total_rows(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with factory() as session:
        return {
            table: (
                await session.scalar(select(func.count()).select_from(text(table))) or 0
            )
            for table in PURGED_TABLES
        }


def no_rows() -> Mapping[str, int]:
    return dict.fromkeys(PURGED_TABLES, 0)
