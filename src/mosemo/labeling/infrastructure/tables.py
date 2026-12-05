from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Double,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from mosemo.labeling.domain.confirmations import ActivityLabelConfirmation
from mosemo.labeling.domain.proposals import (
    ActivityLabelProposal,
    ActivityLabelProposalStatus,
    SuggestionBasis,
    SuggestionStrength,
)
from mosemo.labeling.domain.thresholds import SuggestionThreshold
from mosemo.platform.database.persistence import ORM_METADATA, mapper_registry

activity_label_confirmations = Table(
    "activity_label_confirmations",
    ORM_METADATA,
    Column("id", Uuid, primary_key=True),
    Column(
        "account_id",
        Uuid,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "first_event_id",
        Uuid,
        ForeignKey("activity_records.event_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("segment_version", String(64), nullable=False),
    Column(
        "label_id",
        Uuid,
        ForeignKey("labels.id", ondelete="NO ACTION"),
        nullable=True,
    ),
    Column("confirmed_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("activity", Text, nullable=True),
    Column("place", String(256), nullable=True),
    UniqueConstraint("account_id", "first_event_id"),
    Index("activity_label_confirmations_account_id_idx", "account_id"),
    Index(
        "activity_label_confirmations_account_id_place_updated_at_idx",
        "account_id",
        "place",
        text("updated_at DESC"),
    ),
    Index("activity_label_confirmations_first_event_id_idx", "first_event_id"),
    Index("activity_label_confirmations_label_id_idx", "label_id"),
)

activity_label_proposals = Table(
    "activity_label_proposals",
    ORM_METADATA,
    Column("id", Uuid, primary_key=True),
    Column(
        "account_id",
        Uuid,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "first_event_id",
        Uuid,
        ForeignKey("activity_records.event_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("segment_version", String(64), nullable=False),
    Column(
        "status",
        Enum(
            ActivityLabelProposalStatus,
            values_callable=lambda members: [member.value for member in members],
            native_enum=False,
            create_constraint=False,
            validate_strings=True,
            length=16,
        ),
        nullable=False,
    ),
    Column(
        "suggested_label_id",
        Uuid,
        ForeignKey("labels.id", ondelete="NO ACTION"),
        nullable=True,
    ),
    Column("attempt_count", Integer, nullable=False),
    Column("lease_token", Uuid, nullable=True),
    Column("lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("next_attempt_at", DateTime(timezone=True), nullable=True),
    Column("provider", String(64), nullable=True),
    Column("model", Text, nullable=True),
    Column("prompt_version", String(32), nullable=True),
    Column("retrieved_example_ids", JSONB, nullable=True),
    Column("latency_ms", Integer, nullable=True),
    Column("input_tokens", Integer, nullable=True),
    Column("output_tokens", Integer, nullable=True),
    Column("confidence", Double, nullable=True),
    Column("threshold", Double, nullable=True),
    Column(
        "strength",
        Enum(
            SuggestionStrength,
            values_callable=lambda members: [member.value for member in members],
            native_enum=False,
            create_constraint=False,
            validate_strings=True,
            length=8,
        ),
        nullable=True,
    ),
    Column(
        "basis",
        Enum(
            SuggestionBasis,
            values_callable=lambda members: [member.value for member in members],
            native_enum=False,
            create_constraint=False,
            validate_strings=True,
            length=16,
        ),
        nullable=True,
    ),
    Column("suggested_at", DateTime(timezone=True), nullable=True),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    ),
    UniqueConstraint("account_id", "first_event_id", "segment_version"),
    CheckConstraint("attempt_count BETWEEN 0 AND 3", name="attempt_count"),
    CheckConstraint(
        "confidence IS NULL OR confidence BETWEEN 0 AND 1", name="confidence"
    ),
    CheckConstraint(
        "strength IS NULL OR suggested_label_id IS NOT NULL", name="strength"
    ),
    Index("activity_label_proposals_account_id_idx", "account_id"),
    Index("activity_label_proposals_first_event_id_idx", "first_event_id"),
    Index("activity_label_proposals_suggested_label_id_idx", "suggested_label_id"),
)

label_suggestion_thresholds = Table(
    "label_suggestion_thresholds",
    ORM_METADATA,
    Column(
        "account_id",
        Uuid,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("value", Double, nullable=False),
    Column("evaluated_at", DateTime(timezone=True), nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    ),
    CheckConstraint("value BETWEEN 0.50 AND 0.99", name="value"),
)


label_activity_embeddings = Table(
    "label_activity_embeddings",
    ORM_METADATA,
    Column("id", Uuid, primary_key=True),
    Column(
        "account_id",
        Uuid,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("activity", Text, nullable=False),
    Column("embedding", Vector(768), nullable=False),
    Column("model", String(64), nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    Index(
        "label_activity_embeddings_account_id_activity_md5_key",
        "account_id",
        func.md5(text("activity")),
        unique=True,
    ),
)


def map_tables() -> None:
    """Map the labeling entities to their tables once per process."""
    mapped = {mapper.class_ for mapper in mapper_registry.mappers}
    for entity, table in (
        (ActivityLabelConfirmation, activity_label_confirmations),
        (ActivityLabelProposal, activity_label_proposals),
        (SuggestionThreshold, label_suggestion_thresholds),
    ):
        if entity not in mapped:
            mapper_registry.map_imperatively(entity, table)
