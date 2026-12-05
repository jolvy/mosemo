import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.public import AccountDirectory
from mosemo.labeling.application.ports import ActivityEmbedder
from mosemo.labeling.domain.embeddings import ActivityEmbeddingError
from mosemo.labeling.infrastructure.embeddings import (
    GEMINI_EMBEDDING_MODEL,
    ActivityEmbedding,
    ActivityEmbeddingStore,
)
from mosemo.platform.database.transactions import read_snapshot, unit_of_work
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase

# The activity contexts embedded per run; the next run reads the rest.
MAX_EMBEDDINGS_PER_RUN = 100
logger = logging.getLogger(__name__)


def _warn(reason: str) -> None:
    logger.warning(
        "activity embedding fill failed: %s",
        reason,
        extra={"operation": "activity_embedding_fill"},
    )


class FillActivityEmbeddings(UseCase):
    """Embed the confirmed activity contexts that have no embedding yet."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        embeddings: ActivityEmbeddingStore,
        embedder: ActivityEmbedder,
        dispatcher: EventDispatcher,
    ) -> None:
        self._accounts = accounts
        self._embeddings = embeddings
        self._embedder = embedder
        self._dispatcher = dispatcher

    async def execute(self, db_session: AsyncSession) -> int:
        """Return the number of activity contexts embedded.

        Reads the latest missing ones, leaving out accounts asked to be
        deleted, embeds them in one call outside any transaction and stores
        them. A failure is logged and stores nothing; it never raises.
        """
        try:
            async with read_snapshot(db_session):
                deleted = await self._accounts.list_deleted_accounts(db_session)
                missing = await self._embeddings.list_missing(
                    db_session,
                    excluded_account_ids=[account.account_id for account in deleted],
                    limit=MAX_EMBEDDINGS_PER_RUN,
                )
            if not missing:
                return 0
            vectors = await self._embedder.embed([item.activity for item in missing])
            async with unit_of_work(db_session, self._dispatcher):
                await self._embeddings.add_all(
                    db_session,
                    [
                        ActivityEmbedding(
                            account_id=item.account_id,
                            activity=item.activity,
                            embedding=vector,
                            model=GEMINI_EMBEDDING_MODEL,
                        )
                        for item, vector in zip(missing, vectors, strict=True)
                    ],
                )
        except ActivityEmbeddingError as error:
            # The message is fixed and holds at most a status code.
            _warn(str(error))
            return 0
        except SQLAlchemyError as error:
            # Only the type: the message can hold SQL parameters.
            _warn(type(error).__name__)
            return 0
        return len(missing)
