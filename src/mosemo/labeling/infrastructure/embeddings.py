from collections.abc import Collection, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid7

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    label_activity_embeddings,
)


@dataclass(frozen=True, kw_only=True)
class AccountActivity:
    """An activity context of an account."""

    account_id: UUID
    activity: str


@dataclass(frozen=True, kw_only=True)
class ActivityEmbedding:
    """The embedding of an account's activity context and the model that made it."""

    account_id: UUID
    activity: str
    embedding: list[float]
    model: str


def _same_activity(account_id: object, activity: object) -> ColumnElement[bool]:
    """The embedding row of `account_id`'s `activity`, matched through the
    `(account_id, md5(activity))` unique index."""
    embeddings = label_activity_embeddings
    return (
        (embeddings.c.account_id == account_id)
        & (func.md5(embeddings.c.activity) == func.md5(activity))
        & (embeddings.c.activity == activity)
    )


class ActivityEmbeddingStore:
    """Stored embeddings, one per account and activity context, in the
    caller's transaction."""

    async def find(
        self, db_session: AsyncSession, account_id: UUID, *, activity: str
    ) -> list[float] | None:
        """The stored vector of the account's activity context, or None."""
        return await db_session.scalar(
            select(label_activity_embeddings.c.embedding).where(
                _same_activity(account_id, activity)
            )
        )

    async def add_all(
        self, db_session: AsyncSession, embeddings: Sequence[ActivityEmbedding]
    ) -> None:
        """Store the vectors as given; an activity context the account already
        has keeps its stored row."""
        if not embeddings:
            return
        table = label_activity_embeddings
        await db_session.execute(
            insert(table)
            .values(
                [
                    {
                        "id": uuid7(),
                        "account_id": embedding.account_id,
                        "activity": embedding.activity,
                        "embedding": embedding.embedding,
                        "model": embedding.model,
                    }
                    for embedding in embeddings
                ]
            )
            .on_conflict_do_nothing(
                index_elements=[table.c.account_id, func.md5(table.c.activity)]
            )
        )

    async def list_missing(
        self,
        db_session: AsyncSession,
        *,
        excluded_account_ids: Collection[UUID],
        limit: int,
    ) -> list[AccountActivity]:
        """Confirmed activity contexts without an embedding, leaving out the
        excluded accounts, by their latest confirmation's `updated_at`, latest
        first, up to `limit`."""
        confirmations = activity_label_confirmations
        latest = func.max(confirmations.c.updated_at)
        rows = await db_session.execute(
            select(confirmations.c.account_id, confirmations.c.activity)
            .where(
                confirmations.c.activity.is_not(None),
                confirmations.c.account_id.not_in(list(excluded_account_ids)),
                ~select(label_activity_embeddings.c.id)
                .where(
                    _same_activity(confirmations.c.account_id, confirmations.c.activity)
                )
                .exists(),
            )
            .group_by(confirmations.c.account_id, confirmations.c.activity)
            .order_by(
                latest.desc(), confirmations.c.account_id, confirmations.c.activity
            )
            .limit(limit)
        )
        return [
            AccountActivity(account_id=account_id, activity=activity)
            for account_id, activity in rows.all()
        ]

    async def delete_account_rows(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        """Delete up to `limit` of the account's embedding rows; return how
        many were deleted."""
        embeddings = label_activity_embeddings
        chosen = (
            select(embeddings.c.id)
            .where(embeddings.c.account_id == account_id)
            .limit(limit)
        )
        deleted = await db_session.scalars(
            delete(embeddings)
            .where(embeddings.c.id.in_(chosen))
            .returning(embeddings.c.id)
        )
        return len(deleted.all())
