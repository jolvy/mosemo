"""Put the batches kept in the skipped topic back into the batch topic (ADR 0006)."""

import logging

from mosemo.platform.messaging.config import BatchDeliveryConfig
from mosemo.platform.messaging.transfer import RecordTransferError, transfer_records

logger = logging.getLogger(__name__)

OPERATION = "skipped_batch_replay"


async def replay_skipped_batches(config: BatchDeliveryConfig) -> int:
    """Return the process exit code; log neither keys, values nor accounts."""
    if not config.enabled:
        raise ValueError("Activity Consumer requires BATCH_ENABLED=true")
    try:
        result = await transfer_records(
            config.bootstrap_servers, source=config.skipped_topic, target=config.topic
        )
    except RecordTransferError as error:
        # The skipped topic keeps every record; the next run replays them all.
        logger.error(
            "skipped batch replay failed",
            extra={
                "operation": OPERATION,
                "outcome": "failed",
                "error_code": str(error),
            },
        )
        return 1
    # Unread records vanished from the skipped topic before they could move.
    logger.log(
        logging.WARNING if result.unread else logging.INFO,
        "skipped batches replayed",
        extra={
            "operation": OPERATION,
            "outcome": "succeeded",
            "replayed": result.moved,
            "unread": result.unread,
        },
    )
    return 0
