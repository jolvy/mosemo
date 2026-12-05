"""Labeling assembly for the assembly roots: mapping, object graph, router, job."""

from datetime import timedelta

from fastapi import APIRouter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.identity.public import AccountDirectory
from mosemo.labeling.application.confirmations import (
    ConfirmSegmentLabel,
    ConfirmSegmentLabels,
    LabelConfirmationDirectory,
)
from mosemo.labeling.application.ports import LabelSuggester
from mosemo.labeling.application.proposals import (
    ConfirmedExampleSelector,
    ProposalAttempts,
    ProposeLabel,
    ScanLabelProposals,
    SuggestionInputs,
    SweepLabelProposals,
)
from mosemo.labeling.application.purge import LabelingPurger
from mosemo.labeling.application.states import GetSegmentLabelState
from mosemo.labeling.application.timeline import GetLabelTimeline
from mosemo.labeling.infrastructure.confirmations import ConfirmationRepository
from mosemo.labeling.infrastructure.embeddings import ActivityEmbeddingStore
from mosemo.labeling.infrastructure.proposals import ProposalRepository
from mosemo.labeling.infrastructure.suggestions import JevLabelSuggester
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
    "Labeling",
    "create_label_confirmation_directory",
    "create_label_proposal_job",
    "create_labeling_purger",
    "map_tables",
]

LABEL_PROPOSAL_JOB_NAME = "label-proposals"
LABEL_PROPOSAL_INTERVAL_MINUTES = 5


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

    def label_proposals(self, suggester: LabelSuggester) -> LabelProposals:
        """The batch proposal use cases over the same collaborators."""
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
            ),
            suggester=suggester,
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


def create_label_proposal_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    typesafe_api_key: str,
    labeling: Labeling,
) -> BatchJob:
    """The label proposal job: a full sweep on start and every five minutes."""
    # Constructed up front so a malformed key fails before the first run.
    proposals = labeling.label_proposals(JevLabelSuggester(typesafe_api_key))

    async def run() -> None:
        async with session_factory() as db_session:
            await proposals.sweep_label_proposals.execute(db_session)

    return BatchJob(
        LABEL_PROPOSAL_JOB_NAME,
        run,
        every(timedelta(minutes=LABEL_PROPOSAL_INTERVAL_MINUTES), run_on_start=True),
    )
