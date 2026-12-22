"""Labeling assembly for the assembly roots: mapping, object graph, router, job."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.identity.public import AccountDirectory
from mosemo.labeling.application.confirmations import (
    ConfirmSegmentLabel,
    ConfirmSegmentLabels,
    LabelConfirmationDirectory,
)
from mosemo.labeling.application.embeddings import FillActivityEmbeddings
from mosemo.labeling.application.ports import (
    ActivityEmbedder,
    LabelSuggester,
    ModelCallLimiter,
)
from mosemo.labeling.application.proposals import (
    ConfirmedExampleSelector,
    ProposalAttempts,
    ProposeLabel,
    ScanLabelProposals,
    SuggestionCall,
    SuggestionInputs,
    SweepLabelProposals,
)
from mosemo.labeling.application.purge import LabelingPurger
from mosemo.labeling.application.states import GetSegmentLabelState
from mosemo.labeling.application.timeline import GetLabelTimeline
from mosemo.labeling.infrastructure.confirmations import ConfirmationRepository
from mosemo.labeling.infrastructure.embeddings import (
    ActivityEmbeddingStore,
    GeminiActivityEmbedder,
)
from mosemo.labeling.infrastructure.model_call_limits import (
    ModelRateLimit,
    RedisModelCallLimiter,
)
from mosemo.labeling.infrastructure.proposals import ProposalRepository
from mosemo.labeling.infrastructure.suggestions import (
    GEMINI_MODEL,
    GeminiLabelSuggester,
    JevLabelSuggester,
)
from mosemo.labeling.infrastructure.tables import map_tables
from mosemo.labeling.infrastructure.thresholds import ThresholdRepository
from mosemo.labeling.presentation.error_docs import ERROR_DOCS
from mosemo.labeling.presentation.router import create_router
from mosemo.labels.public import LabelCatalog
from mosemo.observation.public import ObservationTimeline
from mosemo.platform.scheduling import BatchJob, every
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher

__all__ = [
    "ERROR_DOCS",
    "LABEL_PROPOSAL_JOB_NAME",
    "LabelProposals",
    "LabelProvider",
    "LabelSuggester",
    "Labeling",
    "ModelCallLimiter",
    "ModelRateLimit",
    "create_label_confirmation_directory",
    "create_label_proposal_job",
    "create_label_suggester",
    "create_labeling_purger",
    "create_model_call_limiter",
    "label_proposal_run",
    "map_tables",
]

LABEL_PROPOSAL_JOB_NAME = "label-proposals"
LABEL_PROPOSAL_INTERVAL_MINUTES = 5

type LabelProvider = Literal["jev", "gemini"]


def create_label_confirmation_directory() -> LabelConfirmationDirectory:
    return LabelConfirmationDirectory(confirmations=ConfirmationRepository())


def create_labeling_purger() -> LabelingPurger:
    return LabelingPurger(
        confirmations=ConfirmationRepository(),
        proposals=ProposalRepository(),
        thresholds=ThresholdRepository(),
        embeddings=ActivityEmbeddingStore(),
    )


class Labeling:
    """Stateless labeling objects built once when an assembly root starts."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        labels: LabelCatalog,
        timeline: ObservationTimeline,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._labels = labels
        self._timeline = timeline
        self._dispatcher = dispatcher
        self._clock = clock
        confirmations = ConfirmationRepository()
        self.confirm_segment_label = ConfirmSegmentLabel(
            accounts=accounts,
            labels=labels,
            timeline=timeline,
            dispatcher=dispatcher,
            clock=clock,
        )
        self.confirm_segment_labels = ConfirmSegmentLabels(
            accounts=accounts,
            labels=labels,
            timeline=timeline,
            dispatcher=dispatcher,
            clock=clock,
        )
        self.get_label_timeline = GetLabelTimeline(
            confirmations=confirmations,
            labels=labels,
            timeline=timeline,
            accounts=accounts,
            clock=clock,
        )
        self.get_segment_label_state = GetSegmentLabelState(
            accounts=accounts,
            confirmations=confirmations,
            proposals=ProposalRepository(),
            timeline=timeline,
            clock=clock,
        )

    def router(self) -> APIRouter:
        return create_router(
            confirm_segment_label=self.confirm_segment_label,
            confirm_segment_labels=self.confirm_segment_labels,
            get_label_timeline=self.get_label_timeline,
            get_segment_label_state=self.get_segment_label_state,
        )

    def fill_activity_embeddings(
        self, embedder: ActivityEmbedder
    ) -> FillActivityEmbeddings:
        """The batch use case that embeds confirmed activity contexts."""
        return FillActivityEmbeddings(
            accounts=self._accounts,
            embeddings=ActivityEmbeddingStore(),
            embedder=embedder,
            dispatcher=self._dispatcher,
        )

    def label_proposals(
        self,
        suggester: LabelSuggester,
        embedder: ActivityEmbedder,
        *,
        limiter: ModelCallLimiter | None = None,
    ) -> LabelProposals:
        """The batch proposal use cases over the same collaborators; the
        suggester is called within `limiter`'s limits when one is given."""
        confirmations = ConfirmationRepository()
        proposals = ProposalRepository()
        propose = ProposeLabel(
            attempts=ProposalAttempts(
                accounts=self._accounts,
                confirmations=confirmations,
                proposals=proposals,
                labels=self._labels,
                timeline=self._timeline,
            ),
            inputs=SuggestionInputs(
                labels=self._labels,
                examples=ConfirmedExampleSelector(
                    confirmations=confirmations, timeline=self._timeline
                ),
                embeddings=ActivityEmbeddingStore(),
                embedder=embedder,
            ),
            suggestion_call=SuggestionCall(suggester=suggester, limiter=limiter),
            dispatcher=self._dispatcher,
            clock=self._clock,
        )
        return LabelProposals(
            propose=propose,
            scan=ScanLabelProposals(
                propose=propose,
                confirmations=confirmations,
                proposals=proposals,
                timeline=self._timeline,
                clock=self._clock,
            ),
        )


class LabelProposals:
    """Stateless label proposal use cases for the batch job."""

    def __init__(self, *, propose: ProposeLabel, scan: ScanLabelProposals) -> None:
        self.propose_label = propose
        self.scan_label_proposals = scan
        self.sweep_label_proposals = SweepLabelProposals(scan=scan)


type SessionStep = Callable[[AsyncSession], Awaitable[object]]


def label_proposal_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    fill: SessionStep,
    sweep: SessionStep,
) -> Callable[[], Awaitable[None]]:
    """The proposal job's run: fill missing embeddings once, then sweep."""

    async def run() -> None:
        async with session_factory() as db_session:
            await fill(db_session)
        async with session_factory() as db_session:
            await sweep(db_session)

    return run


def create_label_suggester(
    label_provider: LabelProvider, *, typesafe_api_key: str, google_api_key: str
) -> LabelSuggester:
    """The label suggester `label_provider` picks; a malformed key fails here."""
    if label_provider == "gemini":
        return GeminiLabelSuggester(google_api_key)
    return JevLabelSuggester(typesafe_api_key)


def create_model_call_limiter(
    redis_client: Redis, limit: ModelRateLimit
) -> ModelCallLimiter:
    """The shared call limits of the Gemini label suggester's model."""
    return RedisModelCallLimiter(redis_client, model=GEMINI_MODEL, limit=limit)


def create_label_proposal_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    suggester: LabelSuggester,
    google_api_key: str,
    labeling: Labeling,
    limiter: ModelCallLimiter | None,
) -> BatchJob:
    """The label proposal job: a full sweep on start and every five minutes,
    each after filling missing activity embeddings. The suggester is called
    within `limiter`'s limits when one is given."""
    # Constructed up front so a malformed key fails before the first run.
    embedder = GeminiActivityEmbedder(google_api_key)
    proposals = labeling.label_proposals(suggester, embedder, limiter=limiter)
    run = label_proposal_run(
        session_factory,
        fill=labeling.fill_activity_embeddings(embedder).execute,
        sweep=proposals.sweep_label_proposals.execute,
    )
    return BatchJob(
        LABEL_PROPOSAL_JOB_NAME,
        run,
        every(timedelta(minutes=LABEL_PROPOSAL_INTERVAL_MINUTES), run_on_start=True),
    )
