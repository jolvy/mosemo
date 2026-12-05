import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid7

import httpx2
from pydantic import BaseModel, ValidationError
from sqlalchemy import ColumnElement, Float, delete, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.domain.embeddings import ActivityEmbeddingError
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    label_activity_embeddings,
)

GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
GEMINI_EMBEDDING_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_EMBEDDING_MODEL}"
)
EMBEDDING_DIMENSIONS = 768
EMBEDDING_TIMEOUT_SECONDS = 10
# R8: the latest confirmations read as candidates, the most similar read and
# the constant added to each rank in the score.
SIMILAR_CANDIDATE_LIMIT = 2000
SIMILAR_LIMIT = 20
RANK_CONSTANT = 60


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


class SimilarConfirmationQuery:
    """The confirmations most similar to an activity context (R8)."""

    async def list_first_event_ids(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        exclude_first_event_id: UUID,
        activity: str,
        embedding: Sequence[float] | None,
    ) -> list[UUID]:
        """The first event IDs of the `SIMILAR_LIMIT` most similar candidates,
        most similar first.

        Candidates are the latest confirmation of each activity context within
        the account's latest `SIMILAR_CANDIDATE_LIMIT` confirmations, leaving
        out `exclude_first_event_id`. Each gets `1/(RANK_CONSTANT + rank)` for
        its character overlap rank and, with an `embedding` and a stored
        embedding of its own, for its cosine distance rank. Ties go to the
        latest `updated_at`, then the larger confirmation ID.
        """
        confirmations = activity_label_confirmations
        latest = (
            select(
                confirmations.c.id,
                confirmations.c.first_event_id,
                confirmations.c.activity,
                confirmations.c.updated_at,
            )
            .where(
                confirmations.c.account_id == account_id,
                confirmations.c.first_event_id != exclude_first_event_id,
            )
            .order_by(confirmations.c.updated_at.desc(), confirmations.c.id.desc())
            .limit(SIMILAR_CANDIDATE_LIMIT)
            .subquery()
        )
        candidates = (
            select(latest)
            .where(latest.c.activity.is_not(None))
            .distinct(latest.c.activity)
            .order_by(latest.c.activity, latest.c.updated_at.desc(), latest.c.id.desc())
            .subquery()
        )
        newest = (candidates.c.updated_at.desc(), candidates.c.id.desc())
        text_rank = func.row_number().over(
            order_by=(
                func.similarity(candidates.c.activity, activity).desc(),
                *newest,
            )
        )
        score = literal(1.0, Float) / (RANK_CONSTANT + text_rank)
        ranked = select(
            candidates.c.id,
            candidates.c.first_event_id,
            candidates.c.updated_at,
            score.label("score"),
        )
        if embedding is not None:
            embeddings = label_activity_embeddings
            distance_rank = func.row_number().over(
                order_by=(
                    embeddings.c.embedding.cosine_distance(list(embedding)),
                    *newest,
                )
            )
            by_distance = (
                select(candidates.c.id, distance_rank.label("rank"))
                .join(embeddings, _same_activity(account_id, candidates.c.activity))
                .subquery()
            )
            ranked = ranked.add_columns(
                func.coalesce(
                    literal(1.0, Float) / (RANK_CONSTANT + by_distance.c.rank), 0.0
                ).label("distance_score")
            ).outerjoin(by_distance, by_distance.c.id == candidates.c.id)
        scored = ranked.subquery()
        total = scored.c.score
        if embedding is not None:
            total = total + scored.c.distance_score
        rows = await db_session.scalars(
            select(scored.c.first_event_id)
            .order_by(total.desc(), scored.c.updated_at.desc(), scored.c.id.desc())
            .limit(SIMILAR_LIMIT)
        )
        return list(rows.all())


class _Values(BaseModel):
    values: list[float]


class _Single(BaseModel):
    embedding: _Values


class _Batch(BaseModel):
    embeddings: list[_Values]


def _request(activity: str) -> dict[str, object]:
    return {
        "model": f"models/{GEMINI_EMBEDDING_MODEL}",
        "content": {"parts": [{"text": activity}]},
        "taskType": "SEMANTIC_SIMILARITY",
        "outputDimensionality": EMBEDDING_DIMENSIONS,
    }


class GeminiActivityEmbedder:
    """The `ActivityEmbedder` port backed by Gemini: one `embedContent` request
    for one activity context, one `batchEmbedContents` request for more."""

    def __init__(
        self, api_key: str, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        # An invalid header value would put the key into the HTTP library's error.
        if not (api_key and api_key == api_key.strip() and api_key.isascii()) or (
            not api_key.isprintable()
        ):
            raise ValueError(
                "GOOGLE_API_KEY must be printable ASCII without surrounding spaces"
            )
        self._api_key = api_key
        self._transport = transport

    async def embed(self, activities: Sequence[str]) -> list[list[float]]:
        if not activities:
            return []
        try:
            if len(activities) == 1:
                content = await self._post("embedContent", _request(activities[0]))
                vectors = [_Single.model_validate_json(content).embedding]
            else:
                content = await self._post(
                    "batchEmbedContents",
                    {"requests": [_request(activity) for activity in activities]},
                )
                vectors = _Batch.model_validate_json(content).embeddings
        except ValidationError:
            raise ActivityEmbeddingError("Gemini gave an unreadable answer") from None
        if len(vectors) != len(activities):
            raise ActivityEmbeddingError(
                "Gemini answered a different number of vectors"
            )
        if any(len(vector.values) != EMBEDDING_DIMENSIONS for vector in vectors):
            raise ActivityEmbeddingError("Gemini answered a vector of another size")
        return [vector.values for vector in vectors]

    async def _post(self, method: str, body: dict[str, object]) -> bytes:
        try:
            async with httpx2.AsyncClient(transport=self._transport) as client:
                async with asyncio.timeout(EMBEDDING_TIMEOUT_SECONDS):
                    response = await client.post(
                        f"{GEMINI_EMBEDDING_URL}:{method}",
                        json=body,
                        headers={"x-goog-api-key": self._api_key},
                        timeout=EMBEDDING_TIMEOUT_SECONDS,
                    )
        except TimeoutError, httpx2.TimeoutException:
            raise ActivityEmbeddingError("Gemini did not answer in time") from None
        except httpx2.HTTPError:
            raise ActivityEmbeddingError("Gemini could not be reached") from None
        if response.is_error:
            raise ActivityEmbeddingError(f"Gemini answered HTTP {response.status_code}")
        return response.content
