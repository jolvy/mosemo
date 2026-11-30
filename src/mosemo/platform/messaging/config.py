from typing import Self

from pydantic import BaseModel, Field, model_validator


class BatchDeliveryConfig(BaseModel):
    """Shared Kafka configuration for API publication and batch consumption."""

    enabled: bool = True
    topic: str = Field(default="activities.registration-requested", min_length=1)
    skipped_topic: str = Field(
        default="activities.registration-requested.skipped", min_length=1
    )
    bootstrap_servers: str = Field(default="localhost:9092", min_length=1)
    group_id: str = Field(default="mosemo.activity-batches", min_length=1)

    @model_validator(mode="after")
    def _reject_same_topics(self) -> Self:
        # The same topic would put skipped batches back where they are read.
        if self.topic == self.skipped_topic:
            raise ValueError("BATCH_SKIPPED_TOPIC must differ from BATCH_TOPIC")
        return self
