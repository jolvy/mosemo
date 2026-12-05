from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from mosemo.shared.domain.aggregates import AggregateRoot


class PurgeStep(StrEnum):
    """The tables of an account's data in the order they are deleted, so no
    row is deleted while another row still references it. The identity rows
    (devices, authorization codes, the account) go last, in the finishing
    transaction."""

    TIMELINE_SEGMENTS = "timeline_segments"
    LABEL_CONFIRMATIONS = "label_confirmations"
    LABEL_PROPOSALS = "label_proposals"
    LABEL_SUGGESTION_THRESHOLDS = "label_suggestion_thresholds"
    LABEL_ACTIVITY_EMBEDDINGS = "label_activity_embeddings"
    ACTIVITY_RECORDS = "activity_records"
    FOCUS_SESSIONS = "focus_sessions"
    BATCH_RECEIPTS = "batch_receipts"
    AGENT_ANSWER_RECORDS = "agent_answer_records"
    AGENT_QUESTIONS = "agent_questions"
    AGENT_CONVERSATIONS = "agent_conversations"
    DAILY_STATS = "daily_stats"
    DAILY_MARKERS = "daily_markers"
    LABELS = "labels"


@dataclass(eq=False, repr=False, kw_only=True)
class AccountPurge(AggregateRoot):
    """The purge of one deleted account's data; it outlives the account row.

    `requested_at` is the account's `deleted_at`, `started_at` the first run that
    took the account, and `finished_at` is set once every row is gone.
    """

    account_id: UUID
    requested_at: datetime
    started_at: datetime
    finished_at: datetime | None = None

    def finish(self, now: datetime) -> None:
        self.finished_at = now
