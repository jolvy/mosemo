import logging
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.public import AccountDirectory, AccountNotFoundError
from mosemo.labeling.application.ports import (
    ActivityEmbedder,
    LabelSuggester,
    ModelCallLimiter,
)
from mosemo.labeling.domain.confirmations import ActivityLabelConfirmation
from mosemo.labeling.domain.embeddings import ActivityEmbeddingError
from mosemo.labeling.domain.proposals import (
    ActivityLabelProposal,
    ActivityLabelProposalStatus,
    ProposalClaimResult,
    ProposalCompletion,
    SuggestionBasis,
)
from mosemo.labeling.domain.suggestions import (
    ConfirmedExample,
    LabelCandidate,
    PrecedingActivity,
    RepeatedSelection,
    SimilarSearch,
    SuggestionInput,
    SuggestionRateLimitedError,
    SuggestionResult,
    choose_examples,
    repeated_selection,
)
from mosemo.labeling.domain.thresholds import (
    MAX_REVIEWED_SUGGESTIONS,
    SuggestionThreshold,
)
from mosemo.labeling.infrastructure.confirmations import ConfirmationRepository
from mosemo.labeling.infrastructure.embeddings import (
    GEMINI_EMBEDDING_MODEL,
    ActivityEmbedding,
    ActivityEmbeddingStore,
    SimilarConfirmationQuery,
)
from mosemo.labeling.infrastructure.proposals import ProposalRepository
from mosemo.labeling.infrastructure.thresholds import (
    ReviewedSuggestionQuery,
    ThresholdRepository,
)
from mosemo.labels.public import LabelCatalog
from mosemo.observation.public import (
    ActivityTimelineBusyError,
    ActivityTimelineKind,
    BrowserWebContext,
    CapturedString,
    CapturedWindow,
    DetailedActivityContext,
    ObservationTimeline,
    ObservedSegment,
)
from mosemo.platform.database.transactions import (
    read_snapshot,
    reset_session,
    unit_of_work,
)
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase
from mosemo.shared.domain.timezones import Timezone

# The latest confirmations read for recent examples (R4).
MAX_EXAMPLES = 8
SAME_ACTIVITY_LIMIT = 50
SAME_APP_OR_SITE_LIMIT = 200
PRECEDING_SCAN_LIMIT = 16
MAX_PRECEDING_ACTIVITIES = 4
SCAN_PAGE_SIZE = 100
MAX_SCAN_CANDIDATES_PER_BATCH = 500
logger = logging.getLogger(__name__)
_context_adapter = TypeAdapter(DetailedActivityContext)


def _web_host(detailed: DetailedActivityContext) -> str | None:
    if not isinstance(detailed.web, BrowserWebContext) or not isinstance(
        detailed.web.url, CapturedString
    ):
        return None
    try:
        host = urlsplit(detailed.web.url.value).hostname
    except ValueError:
        return None
    return host[:256] if host else None


def summarize_context(context: dict[str, object]) -> str:
    """The suggester's view of a detailed context; a URL keeps only its host."""
    detailed = _context_adapter.validate_python(context)
    parts: list[str] = []
    if isinstance(detailed.app.bundle_id, CapturedString):
        parts.append(f"app_bundle_id: {detailed.app.bundle_id.value[:256]}")
    if isinstance(detailed.app.name, CapturedString):
        parts.append(f"app_name: {detailed.app.name.value[:256]}")
    if isinstance(detailed.window, CapturedWindow):
        parts.append(f"window_title: {detailed.window.title.value[:256]}")
    if isinstance(detailed.web, BrowserWebContext) and isinstance(
        detailed.web.tab_title, CapturedString
    ):
        parts.append(f"tab_title: {detailed.web.tab_title.value[:256]}")
    host = _web_host(detailed)
    if host:
        parts.append(f"web_host: {host}")
    return "\n".join(parts)


def app_or_site(context: dict[str, object]) -> str | None:
    """The activity's app or site (R2): its `web_host`, else its
    `app_bundle_id`, as `summarize_context` writes them; `None` without both."""
    detailed = _context_adapter.validate_python(context)
    host = _web_host(detailed)
    if host:
        return host
    if isinstance(detailed.app.bundle_id, CapturedString):
        return detailed.app.bundle_id.value[:256]
    return None


def preceding_activity(context: dict[str, object]) -> PrecedingActivity:
    """The app name and window title of a detailed context; missing ones are `None`."""
    detailed = _context_adapter.validate_python(context)
    return PrecedingActivity(
        app=(
            detailed.app.name.value
            if isinstance(detailed.app.name, CapturedString)
            else None
        ),
        title=(
            detailed.window.title.value
            if isinstance(detailed.window, CapturedWindow)
            else None
        ),
    )


def _current_version(segment: ObservedSegment | None) -> str | None:
    if (
        segment is None
        or segment.kind is not ActivityTimelineKind.CLOSED_DETAILED_ACTIVITY
    ):
        return None
    return segment.version


def _needs_processing(
    confirmation: ActivityLabelConfirmation | None,
    proposal: ActivityLabelProposal | None,
    *,
    version: str,
    now: datetime,
) -> bool:
    if confirmation is not None and confirmation.applies_to(version):
        return False
    return proposal is None or proposal.needs_worker_attention(now)


class NoProposalWorkError(Exception):
    """No current proposal attempt can be claimed for this candidate."""


@dataclass(frozen=True)
class SuggesterAnswer:
    """The suggester's result for `request`, with its latency in milliseconds."""

    request: SuggestionInput
    result: SuggestionResult
    latency_ms: int


class SuggestionCall:
    """Asks the suggester within the shared model call limits, when it has any.

    Without a limiter the suggester is asked at once. Called outside any
    transaction.
    """

    def __init__(
        self, *, suggester: LabelSuggester, limiter: ModelCallLimiter | None
    ) -> None:
        self._suggester = suggester
        self._limiter = limiter

    async def ask(self, request: SuggestionInput) -> SuggesterAnswer:
        """The answer; its latency leaves out the wait for the limits.

        Raises `SuggestionRateLimitedError` when the limiter refuses the call.
        """
        limiter = self._limiter
        if limiter is None:
            return await self._suggest(request)
        reservation = await limiter.reserve()
        answer = await self._suggest(request)
        if answer.result.input_tokens is not None:
            await limiter.record(reservation, input_tokens=answer.result.input_tokens)
        return answer

    async def _suggest(self, request: SuggestionInput) -> SuggesterAnswer:
        model_started = perf_counter()
        result = await self._suggester.suggest(request)
        return SuggesterAnswer(
            request=request,
            result=result,
            latency_ms=round((perf_counter() - model_started) * 1000),
        )


@dataclass(frozen=True)
class ProposalClaim:
    account_id: UUID
    first_event_id: UUID
    proposal_id: UUID
    lease_token: UUID
    segment_version: str
    activity: str
    place: str | None
    started_at: datetime


def _is_valid_example(
    confirmation: ActivityLabelConfirmation,
    segment: ObservedSegment | None,
    *,
    active_label_ids: set[UUID],
) -> bool:
    """R3: applies to the current version, an active label or unclassified,
    and recorded with its activity context."""
    version = _current_version(segment)
    return (
        version is not None
        and confirmation.applies_to(version)
        and confirmation.activity is not None
        and (confirmation.label_id is None or confirmation.label_id in active_label_ids)
    )


def nearest_preceding_activities(
    segments: list[ObservedSegment],
) -> tuple[PrecedingActivity, ...]:
    """R10: the nearest closed detailed segments of `segments` (latest first),
    oldest first."""
    nearest = [
        segment
        for segment in segments
        if segment.kind is ActivityTimelineKind.CLOSED_DETAILED_ACTIVITY
    ][:MAX_PRECEDING_ACTIVITIES]
    return tuple(
        preceding_activity(segment.context)
        for segment in reversed(nearest)
        if segment.context is not None
    )


class ConfirmedExampleSelector:
    """Reads and checks the confirmations behind one suggestion input.

    Runs inside the caller's snapshot and never opens a transaction.
    """

    def __init__(
        self, *, confirmations: ConfirmationRepository, timeline: ObservationTimeline
    ) -> None:
        self._confirmations = confirmations
        self._timeline = timeline
        self._similar = SimilarConfirmationQuery()

    async def select(
        self,
        db_session: AsyncSession,
        *,
        claim: ProposalClaim,
        labels: tuple[LabelCandidate, ...],
        search: SimilarSearch | None,
        now: datetime,
    ) -> SuggestionInput | RepeatedSelection:
        """The repeated selection to copy (R6), else the `v3` input for the
        claimed segment from the R4 ranges, with similar examples (R8) for an
        unseen app or site when `search` is given."""
        ranges = await self._read_ranges(db_session, claim=claim)
        has_similar_candidates = any(
            confirmation.activity is not None for confirmation in ranges[2]
        )
        segments = await self._timeline.find_by_first_events(
            db_session,
            account_id=claim.account_id,
            first_event_ids={
                confirmation.first_event_id
                for confirmations in ranges
                for confirmation in confirmations
            },
            now=now,
        )
        active_label_ids = {label.label_id for label in labels}
        same_activity, same_app_or_site, recent = (
            [
                confirmation
                for confirmation in confirmations
                if _is_valid_example(
                    confirmation,
                    segments.get(confirmation.first_event_id),
                    active_label_ids=active_label_ids,
                )
            ]
            for confirmations in ranges
        )
        copied = repeated_selection(same_activity)
        if copied is not None:
            return copied
        similar: list[ActivityLabelConfirmation] = []
        if search is not None and has_similar_candidates and not same_app_or_site:
            candidates, candidate_segments = await self._read_similar(
                db_session, claim=claim, search=search, now=now
            )
            segments |= candidate_segments
            similar = [
                confirmation
                for confirmation in candidates
                if _is_valid_example(
                    confirmation,
                    segments.get(confirmation.first_event_id),
                    active_label_ids=active_label_ids,
                )
            ]
        choice = choose_examples(
            activity=claim.activity,
            same_activity=same_activity,
            same_app_or_site=same_app_or_site,
            recent=recent,
            similar=similar,
        )
        return SuggestionInput(
            activity=claim.activity,
            labels=labels,
            same_activity_label_counts=choice.same_activity_label_counts,
            same_app_or_site_label_counts=choice.same_app_or_site_label_counts,
            related_examples=await self._examples(
                db_session, choice.related, segments=segments, now=now
            ),
            similar_examples=await self._examples(
                db_session, choice.similar, segments=segments, now=now
            ),
            recent_examples=await self._examples(
                db_session, choice.recent, segments=segments, now=now
            ),
            preceding_activities=await self._preceding(
                db_session,
                account_id=claim.account_id,
                started_at=claim.started_at,
                now=now,
            ),
            has_similar_candidates=has_similar_candidates,
        )

    async def _read_similar(
        self,
        db_session: AsyncSession,
        *,
        claim: ProposalClaim,
        search: SimilarSearch,
        now: datetime,
    ) -> tuple[list[ActivityLabelConfirmation], dict[UUID, ObservedSegment]]:
        """The most similar confirmations (R8), most similar first, and their
        segments."""
        first_event_ids = await self._similar.list_first_event_ids(
            db_session,
            claim.account_id,
            exclude_first_event_id=claim.first_event_id,
            activity=claim.activity,
            embedding=search.embedding,
        )
        confirmations = {
            confirmation.first_event_id: confirmation
            for confirmation in await self._confirmations.list_by_first_events(
                db_session,
                account_id=claim.account_id,
                first_event_ids=first_event_ids,
            )
        }
        segments = await self._timeline.find_by_first_events(
            db_session,
            account_id=claim.account_id,
            first_event_ids=set(first_event_ids),
            now=now,
        )
        return [
            confirmations[first_event_id]
            for first_event_id in first_event_ids
            if first_event_id in confirmations
        ], segments

    async def _read_ranges(
        self, db_session: AsyncSession, *, claim: ProposalClaim
    ) -> tuple[list[ActivityLabelConfirmation], ...]:
        """Same activity, same app or site and latest, most recent first (R4)."""
        same_activity = await self._confirmations.list_latest_same_activity(
            db_session,
            account_id=claim.account_id,
            exclude_first_event_id=claim.first_event_id,
            activity=claim.activity,
            limit=SAME_ACTIVITY_LIMIT,
        )
        same_app_or_site = (
            []
            if claim.place is None
            else await self._confirmations.list_latest_same_place(
                db_session,
                account_id=claim.account_id,
                exclude_first_event_id=claim.first_event_id,
                place=claim.place,
                limit=SAME_APP_OR_SITE_LIMIT,
            )
        )
        recent = await self._confirmations.list_latest(
            db_session,
            account_id=claim.account_id,
            exclude_first_event_id=claim.first_event_id,
            limit=MAX_EXAMPLES,
        )
        return same_activity, same_app_or_site, recent

    async def _examples(
        self,
        db_session: AsyncSession,
        confirmations: tuple[ActivityLabelConfirmation, ...],
        *,
        segments: dict[UUID, ObservedSegment],
        now: datetime,
    ) -> tuple[ConfirmedExample, ...]:
        examples: list[ConfirmedExample] = []
        for confirmation in confirmations:
            assert confirmation.activity is not None
            examples.append(
                ConfirmedExample(
                    confirmation_id=confirmation.id,
                    activity=confirmation.activity,
                    label_id=confirmation.label_id,
                    preceding_activities=await self._preceding(
                        db_session,
                        account_id=confirmation.account_id,
                        started_at=segments[confirmation.first_event_id].started_at,
                        now=now,
                    ),
                )
            )
        return tuple(examples)

    async def _preceding(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        started_at: datetime,
        now: datetime,
    ) -> tuple[PrecedingActivity, ...]:
        return nearest_preceding_activities(
            await self._timeline.list_preceding(
                db_session,
                account_id,
                before=started_at,
                limit=PRECEDING_SCAN_LIMIT,
                now=now,
            )
        )


class SuggestionInputs:
    """Builds the suggester input from the account's active labels and examples,
    and prepares the claimed activity context's embedding for similar examples.

    Never opens a transaction; the caller decides when each method runs.
    """

    def __init__(
        self,
        *,
        labels: LabelCatalog,
        examples: ConfirmedExampleSelector,
        embeddings: ActivityEmbeddingStore,
        embedder: ActivityEmbedder,
    ) -> None:
        self._labels = labels
        self._examples = examples
        self._embeddings = embeddings
        self._embedder = embedder

    async def build(
        self,
        db_session: AsyncSession,
        *,
        claim: ProposalClaim,
        search: SimilarSearch | None,
        now: datetime,
    ) -> SuggestionInput | RepeatedSelection:
        """The input; similar examples are searched only with a `search`."""
        labels = await self._labels.list_active(db_session, claim.account_id)
        return await self._examples.select(
            db_session,
            claim=claim,
            labels=tuple(
                LabelCandidate(label.id, label.display_name) for label in labels
            ),
            search=search,
            now=now,
        )

    async def find_embedding(
        self, db_session: AsyncSession, *, claim: ProposalClaim
    ) -> list[float] | None:
        """The stored embedding of the claimed activity context, in the
        caller's snapshot."""
        return await self._embeddings.find(
            db_session, claim.account_id, activity=claim.activity
        )

    async def embed(self, claim: ProposalClaim) -> list[float]:
        """Ask the embedder for the claimed activity context's embedding,
        outside any transaction. Raises `ActivityEmbeddingError`."""
        (vector,) = await self._embedder.embed([claim.activity])
        return vector

    async def save_embedding(
        self,
        db_session: AsyncSession,
        *,
        claim: ProposalClaim,
        embedding: list[float],
    ) -> None:
        """Store the claimed activity context's embedding in the caller's
        transaction; a stored one is kept."""
        await self._embeddings.add_all(
            db_session,
            [
                ActivityEmbedding(
                    account_id=claim.account_id,
                    activity=claim.activity,
                    embedding=embedding,
                    model=GEMINI_EMBEDDING_MODEL,
                )
            ],
        )


class ProposalAttempts:
    """Claims and finishes proposal attempts inside the use case transaction.

    The caller holds the account timeline lock, so the segment version cannot
    change between the checks and the write. `release` is the exception: it
    takes only the proposal row lock, because a busy timeline lock would keep
    the count; the lease token decides whether the attempt is still its own.
    """

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        confirmations: ConfirmationRepository,
        proposals: ProposalRepository,
        labels: LabelCatalog,
        timeline: ObservationTimeline,
    ) -> None:
        self._accounts = accounts
        self._confirmations = confirmations
        self._proposals = proposals
        self._thresholds = ThresholdRepository()
        self._reviewed = ReviewedSuggestionQuery()
        self._labels = labels
        self._timeline = timeline

    async def claim(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        first_event_id: UUID,
        now: datetime,
    ) -> ProposalClaim | None:
        """Start an attempt on the current version, or `None` when there is no work.

        A deleted account has no work: nothing is written and the model is not
        called. A final attempt whose lease expired is recorded as failed even
        when it returns `None`, so the caller commits in both cases.
        """
        await self._timeline.lock(db_session, account_id)
        try:
            await self._accounts.ensure_active(db_session, account_id)
        except AccountNotFoundError:
            return None
        segment = await self._timeline.find_by_first_event(
            db_session, account_id=account_id, first_event_id=first_event_id, now=now
        )
        version = _current_version(segment)
        if segment is None or version is None:
            return None
        confirmation = await self._confirmations.find(
            db_session, account_id=account_id, first_event_id=first_event_id
        )
        if confirmation is not None and confirmation.applies_to(version):
            return None
        proposal = await self._proposals.find(
            db_session,
            account_id=account_id,
            first_event_id=first_event_id,
            segment_version=version,
        )
        if proposal is None:
            proposal = ActivityLabelProposal(
                account_id=account_id,
                first_event_id=first_event_id,
                segment_version=version,
                status=ActivityLabelProposalStatus.PROCESSING,
                attempt_count=0,
            )
            self._proposals.add(db_session, proposal)

        token = uuid4()
        if proposal.try_start_attempt(now=now, token=token) is not (
            ProposalClaimResult.CLAIMED
        ):
            return None
        assert segment.context is not None
        return ProposalClaim(
            account_id=account_id,
            first_event_id=first_event_id,
            proposal_id=proposal.id,
            lease_token=token,
            segment_version=version,
            activity=summarize_context(segment.context),
            place=app_or_site(segment.context),
            started_at=segment.started_at,
        )

    async def finish(
        self,
        db_session: AsyncSession,
        *,
        claim: ProposalClaim,
        outcome: SuggesterAnswer | RepeatedSelection | None,
        now: datetime,
    ) -> None:
        """Record the attempt's outcome if the claim still owns it.

        `outcome` is the suggester's answer, the repeated selection copied
        without it (R6), or `None` when the suggestion failed. A completion
        records the account threshold, evaluated first when due (R12).
        """
        account_id = claim.account_id
        await self._timeline.lock(db_session, account_id)
        proposal = await self._proposals.find_by_id(db_session, claim.proposal_id)
        if proposal is None or not proposal.owns_attempt(claim.lease_token):
            return
        segment = await self._timeline.find_by_first_event(
            db_session,
            account_id=account_id,
            first_event_id=claim.first_event_id,
            now=now,
        )
        confirmation = await self._confirmations.find(
            db_session, account_id=account_id, first_event_id=claim.first_event_id
        )
        if _current_version(segment) != claim.segment_version or (
            confirmation is not None and confirmation.applies_to(claim.segment_version)
        ):
            proposal.supersede_attempt(token=claim.lease_token)
        elif outcome is None or not await self._suggests_a_candidate(
            db_session, account_id=account_id, outcome=outcome
        ):
            proposal.fail_attempt(token=claim.lease_token, now=now)
        else:
            try:
                timezone = await self._accounts.get_timezone(db_session, account_id)
            except AccountNotFoundError:
                # A deleted account's rows are purged; nothing more is written.
                return
            threshold = await self._current_threshold(
                db_session, account_id=account_id, timezone=timezone, now=now
            )
            proposal.complete_attempt(
                token=claim.lease_token,
                completion=_completion(outcome, threshold=threshold),
                now=now,
            )

    async def release(self, db_session: AsyncSession, *, claim: ProposalClaim) -> None:
        """Give back the attempt if the claim still owns it, without counting it.

        Without the timeline lock: while the lease lives nobody else changes
        the row, and after it expires a newer claim holds another token, read
        under the row lock.
        """
        proposal = await self._proposals.find_by_id_for_update(
            db_session, claim.proposal_id
        )
        if proposal is not None:
            proposal.release_attempt(token=claim.lease_token)

    async def _current_threshold(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        timezone: Timezone,
        now: datetime,
    ) -> SuggestionThreshold:
        """The account's threshold, made on first use and evaluated when due."""
        threshold = await self._thresholds.get_or_create(
            db_session, SuggestionThreshold.start(account_id, now=now)
        )
        if threshold.is_due(now=now, timezone=timezone):
            threshold.evaluate(
                await self._reviewed.list_latest(
                    db_session, account_id, limit=MAX_REVIEWED_SUGGESTIONS
                ),
                now=now,
                timezone=timezone,
            )
        return threshold

    async def _suggests_a_candidate(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        outcome: SuggesterAnswer | RepeatedSelection,
    ) -> bool:
        """Unclassified, or a label that was offered and is still active."""
        if isinstance(outcome, RepeatedSelection):
            label_id = outcome.label_id
        else:
            label_id = outcome.result.label_id
            if label_id is not None and label_id not in {
                label.label_id for label in outcome.request.labels
            }:
                return False
        return label_id is None or await self._labels.is_active(
            db_session, account_id=account_id, label_id=label_id
        )


def _warn_embedding(reason: str) -> None:
    logger.warning(
        "target activity embedding failed: %s",
        reason,
        extra={"operation": "label_proposal_embedding"},
    )


def _completion(
    outcome: SuggesterAnswer | RepeatedSelection, *, threshold: SuggestionThreshold
) -> ProposalCompletion:
    if isinstance(outcome, RepeatedSelection):
        return ProposalCompletion(
            label_id=outcome.label_id,
            provider=None,
            model=None,
            prompt_version=None,
            retrieved_example_ids=tuple(
                str(confirmation_id) for confirmation_id in outcome.confirmation_ids
            ),
            latency_ms=0,
            input_tokens=None,
            output_tokens=None,
            confidence=None,
            threshold=threshold.value,
            strength=threshold.strength_of(label_id=outcome.label_id, confidence=None),
            basis=SuggestionBasis.COPY,
        )
    result = outcome.result
    return ProposalCompletion(
        label_id=result.label_id,
        provider=result.provider,
        model=result.model,
        prompt_version=result.prompt_version,
        retrieved_example_ids=tuple(
            str(example.confirmation_id) for example in outcome.request.examples
        ),
        latency_ms=outcome.latency_ms,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        confidence=result.confidence,
        threshold=threshold.value,
        strength=threshold.strength_of(
            label_id=result.label_id, confidence=result.confidence
        ),
        basis=outcome.request.basis,
    )


class ProposeLabel(UseCase):
    """Process one candidate segment, whether a DB poller or a queue found it."""

    def __init__(
        self,
        *,
        attempts: ProposalAttempts,
        inputs: SuggestionInputs,
        suggestion_call: SuggestionCall,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._attempts = attempts
        self._inputs = inputs
        self._suggestion_call = suggestion_call
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, first_event_id: UUID
    ) -> bool:
        """Claim, copy a repeated selection or ask the suggester outside any
        transaction, then save the outcome.

        Returns whether an attempt was made. Raises observation's
        `ActivityTimelineBusyError` when the timeline lock is not acquired, and
        `SuggestionRateLimitedError` after giving back an attempt the suggester
        refused with HTTP 429 or the model call limits did not let through.
        """
        try:
            claim = await self._claim(
                db_session, account_id=account_id, first_event_id=first_event_id
            )
        except NoProposalWorkError:
            return False

        try:
            outcome = await self._outcome(db_session, claim=claim)
        except SuggestionRateLimitedError:
            reset_session(db_session)
            async with unit_of_work(db_session, self._dispatcher):
                await self._attempts.release(db_session, claim=claim)
            raise
        except Exception:
            logger.exception("label proposal generation failed")
            outcome = None
        now = self._clock()
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            await self._attempts.finish(
                db_session, claim=claim, outcome=outcome, now=now
            )
        return True

    async def _outcome(
        self, db_session: AsyncSession, *, claim: ProposalClaim
    ) -> SuggesterAnswer | RepeatedSelection:
        """The copied selection or the suggester's answer.

        For an unseen app or site with candidates, the input is built again
        with similar examples (R8) after the target embedding is ready.
        """
        reset_session(db_session)
        async with read_snapshot(db_session):
            built = await self._inputs.build(
                db_session, claim=claim, search=None, now=self._clock()
            )
            searches = (
                isinstance(built, SuggestionInput)
                and not built.seen_app_or_site
                and built.has_similar_candidates
            )
            stored = (
                await self._inputs.find_embedding(db_session, claim=claim)
                if searches
                else None
            )
        if searches:
            embedding = (
                stored
                if stored is not None
                else await self._new_embedding(db_session, claim=claim)
            )
            reset_session(db_session)
            async with read_snapshot(db_session):
                built = await self._inputs.build(
                    db_session,
                    claim=claim,
                    search=SimilarSearch(embedding),
                    now=self._clock(),
                )
        if isinstance(built, RepeatedSelection):
            return built
        return await self._suggestion_call.ask(built)

    async def _new_embedding(
        self, db_session: AsyncSession, *, claim: ProposalClaim
    ) -> list[float] | None:
        """Embed the claimed activity context outside any transaction and store
        it; `None` when the embedder fails. A failed store keeps the vector."""
        try:
            embedding = await self._inputs.embed(claim)
        except ActivityEmbeddingError as error:
            # The message is fixed and holds at most a status code.
            _warn_embedding(str(error))
            return None
        try:
            reset_session(db_session)
            async with unit_of_work(db_session, self._dispatcher):
                await self._inputs.save_embedding(
                    db_session, claim=claim, embedding=embedding
                )
        except SQLAlchemyError as error:
            # Only the type: the message can hold SQL parameters.
            _warn_embedding(type(error).__name__)
        return embedding

    async def _claim(
        self, db_session: AsyncSession, *, account_id: UUID, first_event_id: UUID
    ) -> ProposalClaim:
        now = self._clock()
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            claim = await self._attempts.claim(
                db_session,
                account_id=account_id,
                first_event_id=first_event_id,
                now=now,
            )
        # Raised after the commit so an expired final lease is still recorded.
        if claim is None:
            raise NoProposalWorkError
        return claim


@dataclass(frozen=True)
class ProposalScanBatch:
    """`last_segment_id` is the cursor for the next batch; `None` restarts it."""

    processed: int
    scanned: int
    sweep_complete: bool
    last_segment_id: UUID | None = None


@dataclass(frozen=True)
class _ScannedSegment:
    segment_id: UUID
    account_id: UUID
    first_event_id: UUID
    needs_processing: bool


class ScanLabelProposals(UseCase):
    """One bounded batch of the sweep over closed segments, by segment ID."""

    def __init__(
        self,
        *,
        propose: ProposeLabel,
        confirmations: ConfirmationRepository,
        proposals: ProposalRepository,
        timeline: ObservationTimeline,
        clock: Clock,
    ) -> None:
        self._propose = propose
        self._confirmations = confirmations
        self._proposals = proposals
        self._timeline = timeline
        self._clock = clock

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        after_segment_id: UUID | None = None,
        max_processed: int = 100,
        max_scanned: int = MAX_SCAN_CANDIDATES_PER_BATCH,
    ) -> ProposalScanBatch:
        """Scan segments after the cursor and propose labels for those that need it.

        A candidate whose timeline lock is busy is skipped until the next sweep.
        """
        processed = 0
        scanned = 0
        last_segment_id = after_segment_id
        while processed < max_processed and scanned < max_scanned:
            page = await self._find_page(
                db_session,
                after_segment_id=last_segment_id,
                limit=min(SCAN_PAGE_SIZE, max_scanned - scanned),
            )
            if not page:
                return ProposalScanBatch(processed, scanned, sweep_complete=True)
            for segment in page:
                scanned += 1
                last_segment_id = segment.segment_id
                if segment.needs_processing and await self._process(
                    db_session, segment
                ):
                    processed += 1
                    if processed == max_processed:
                        break
        return ProposalScanBatch(
            processed, scanned, sweep_complete=False, last_segment_id=last_segment_id
        )

    async def _process(
        self, db_session: AsyncSession, segment: _ScannedSegment
    ) -> bool:
        try:
            return await self._propose.execute(
                db_session,
                account_id=segment.account_id,
                first_event_id=segment.first_event_id,
            )
        except ActivityTimelineBusyError:
            return False

    async def _find_page(
        self,
        db_session: AsyncSession,
        *,
        after_segment_id: UUID | None,
        limit: int,
    ) -> list[_ScannedSegment]:
        now = self._clock()
        reset_session(db_session)
        async with read_snapshot(db_session):
            segments = await self._timeline.list_closed_page(
                db_session, after_segment_id=after_segment_id, now=now, limit=limit
            )
            versioned = [(segment, _current_version(segment)) for segment in segments]
            current = [
                (segment, version)
                for segment, version in versioned
                if version is not None
            ]
            confirmations: dict[tuple[UUID, UUID], ActivityLabelConfirmation] = {}
            proposals: dict[tuple[UUID, UUID, str], ActivityLabelProposal] = {}
            if current:
                confirmations = {
                    (confirmation.account_id, confirmation.first_event_id): (
                        confirmation
                    )
                    for confirmation in await self._confirmations.list_by_keys(
                        db_session,
                        [
                            (segment.account_id, segment.first_event_id)
                            for segment, _ in current
                        ],
                    )
                }
                proposals = {
                    (
                        proposal.account_id,
                        proposal.first_event_id,
                        proposal.segment_version,
                    ): proposal
                    for proposal in await self._proposals.list_by_keys(
                        db_session,
                        [
                            (segment.account_id, segment.first_event_id, version)
                            for segment, version in current
                        ],
                    )
                }
        return [
            _ScannedSegment(
                segment.id,
                segment.account_id,
                segment.first_event_id,
                needs_processing=version is not None
                and _needs_processing(
                    confirmations.get((segment.account_id, segment.first_event_id)),
                    proposals.get(
                        (segment.account_id, segment.first_event_id, version)
                    ),
                    version=version,
                    now=now,
                ),
            )
            for segment, version in versioned
        ]


class SweepLabelProposals(UseCase):
    """Scan every closed segment from the start, batch by batch."""

    def __init__(self, *, scan: ScanLabelProposals) -> None:
        self._scan = scan

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        max_scanned: int = MAX_SCAN_CANDIDATES_PER_BATCH,
    ) -> int:
        """Return the number of proposal attempts made in finished batches.

        The segment cursor only moves forward, so the sweep completes unless new
        closed segments keep arriving faster than they are processed. A
        suggester answer of HTTP 429 stops the run; the next run goes on.
        """
        processed = 0
        cursor: UUID | None = None
        while True:
            try:
                batch = await self._scan.execute(
                    db_session, after_segment_id=cursor, max_scanned=max_scanned
                )
            except SuggestionRateLimitedError as error:
                logger.warning(
                    "label proposal sweep stopped: %s",
                    error,
                    extra={"operation": "label_proposal_sweep"},
                )
                return processed
            processed += batch.processed
            if batch.sweep_complete:
                return processed
            cursor = batch.last_segment_id
