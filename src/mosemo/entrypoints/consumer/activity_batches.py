"""Connect raw subscribed messages to activity batch processing."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.analytics import bootstrap as analytics_bootstrap
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.observation.bootstrap import (
    ActivityRegistrationRequested,
    ProcessActivityBatch,
    TerminalBatchError,
)
from mosemo.observation.public import ActivityTimelineBusyError
from mosemo.platform.clock import utc_now
from mosemo.platform.messaging.config import BatchDeliveryConfig
from mosemo.platform.messaging.publisher import DeliveryUnavailableError, KafkaPublisher
from mosemo.platform.messaging.runtime import consumer_broker
from mosemo.platform.messaging.subscriber import (
    MessageConsumer,
    MessageProcessor,
    RawMessage,
)
from mosemo.platform.providers import get_event_dispatcher
from mosemo.shared.application.events import EventDispatcher

logger = logging.getLogger(__name__)

# Failures another attempt of the same message can overcome; a batch whose
# processing fails for any other reason is skipped (ADR 0006). A DB data or
# integrity error that outlasts every attempt is skipped as well. Skipped
# batches other than business rule rejections go to the skipped topic first.
TRANSIENT_FAILURES = (
    ActivityTimelineBusyError,
    DBAPIError,
    PoolTimeoutError,
    OSError,
)
# Waits between the five attempts of a message (requirement FR-15).
RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)
OPERATION = "activity_batch_consume"
# SQLSTATE classes 22 (data exception) and 23 (integrity constraint violation):
# the DB rejected the batch itself, so another attempt fails the same way.
DATA_ERROR_CLASSES = ("22", "23")


class InvalidBatchMessageError(ValueError):
    """Safe diagnostic only; do not expose message contents."""


def decode_batch(
    key: bytes | None, value: bytes | None
) -> ActivityRegistrationRequested:
    try:
        message = ActivityRegistrationRequested.model_validate_json(value or b"")
        if key != str(message.account_id).encode("utf-8"):
            raise ValueError("account key mismatch")
    except ValueError:
        raise InvalidBatchMessageError("invalid_activity_batch_message") from None
    return message


class BatchProcessingExecutor:
    """Processes each decoded message in a fresh session.

    The observation use case opens and commits the message's transaction.
    """

    def __init__(
        self,
        sessions: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        *,
        process_batch: ProcessActivityBatch,
    ) -> None:
        self.sessions = sessions
        self._process_batch = process_batch

    async def execute(self, message: ActivityRegistrationRequested) -> None:
        batch = message.to_activity_batch()
        async with self.sessions() as db_session:
            await self._process_batch.execute(
                db_session, account_id=message.account_id, batch=batch
            )


def register_analytics_handlers(dispatcher: EventDispatcher) -> None:
    """Subscribe analytics with collaborators built for this process."""
    analytics_bootstrap.register_handlers(
        dispatcher,
        timeline=observation_bootstrap.create_observation_timeline(),
        accounts=identity_bootstrap.create_account_directory(),
        focus_sessions=observation_bootstrap.create_focus_session_log(),
        clock=utc_now,
    )


def _position(message: RawMessage) -> dict[str, object]:
    return {
        "operation": OPERATION,
        "topic": message.topic,
        "partition": message.partition,
        "offset": message.offset,
    }


def data_error_code(error: Exception) -> str | None:
    """The SQLSTATE of a DB error that rejects the batch, else `None`."""
    if not isinstance(error, DBAPIError):
        return None
    state = getattr(error.orig, "sqlstate", None)
    if isinstance(state, str) and state.startswith(DATA_ERROR_CLASSES):
        return state
    return None


def _cancelling() -> bool:
    # A revocation or shutdown cancellation can turn into another exception
    # while the session closes; that message must stay unacknowledged.
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _execute_with_retries(
    executor: BatchProcessingExecutor,
    message: RawMessage,
    *,
    retry_delays: Sequence[float],
) -> str | None:
    """Return the SQLSTATE of a DB data error that outlasts every attempt."""
    batch = decode_batch(message.key, message.value)
    attempts = len(retry_delays) + 1
    for attempt in range(1, attempts + 1):
        try:
            await executor.execute(batch)
        except TRANSIENT_FAILURES as error:
            if _cancelling():
                raise
            fields = {**_position(message), "error_code": type(error).__name__}
            if attempt == attempts:
                code = data_error_code(error)
                if code is not None:
                    return code
                # Ends the Consumer without ACK; this position resumes it.
                logger.error(
                    "activity batch failed",
                    extra={**fields, "outcome": "failed", "retryable": False},
                )
                raise
            logger.warning(
                "activity batch retrying",
                extra={
                    **fields,
                    "outcome": "retrying",
                    "retryable": True,
                    "attempt": attempt,
                },
            )
        else:
            return None
        await asyncio.sleep(retry_delays[attempt - 1])


async def _skip(
    message: RawMessage,
    keep_in: KafkaPublisher | None,
    *,
    error_code: str,
    level: int,
    error: BaseException | None = None,
) -> None:
    """ACK a skipped message after keeping it in the skipped topic (ADR 0006).

    `keep_in` is `None` for a batch another attempt rejects the same way.
    """
    if keep_in is not None:
        await _keep_skipped(keep_in, message, error_code=error_code)
    # The formatter keeps the type and last frame of `error`, never the message.
    logger.log(
        level,
        "activity batch skipped",
        exc_info=error,
        extra={
            **_position(message),
            "error_code": error_code,
            "outcome": "skipped",
            "retryable": False,
        },
    )


async def _keep_skipped(
    skipped_batches: KafkaPublisher, message: RawMessage, *, error_code: str
) -> None:
    try:
        await skipped_batches.publish(
            key=message.key,
            value=message.value or b"",
            headers={
                "skipped-topic": message.topic,
                "skipped-partition": str(message.partition),
                "skipped-offset": str(message.offset),
                "skipped-error-code": error_code,
            },
        )
    except DeliveryUnavailableError:
        # Ends the Consumer without ACK; this position resumes it.
        logger.error(
            "activity batch failed",
            extra={
                **_position(message),
                "error_code": DeliveryUnavailableError.__name__,
                "outcome": "failed",
                "retryable": False,
            },
        )
        raise


async def _skip_failure(
    message: RawMessage, skipped_batches: KafkaPublisher, *, error: Exception
) -> None:
    if isinstance(error, TerminalBatchError):
        # Another attempt rejects it the same way, so it is not kept.
        await _skip(message, None, error_code=str(error), level=logging.WARNING)
    elif isinstance(error, InvalidBatchMessageError):
        await _skip(
            message, skipped_batches, error_code=str(error), level=logging.WARNING
        )
    else:
        await _skip(
            message,
            skipped_batches,
            error_code=type(error).__name__,
            level=logging.ERROR,
            error=error,
        )


def activity_batch_handler(
    executor: BatchProcessingExecutor,
    skipped_batches: KafkaPublisher,
    *,
    retry_delays: Sequence[float] = RETRY_DELAYS,
) -> MessageProcessor:
    """Return normally to ACK a processed or skipped message; raise to stop."""

    async def process(message: RawMessage) -> None:
        try:
            data_error = await _execute_with_retries(
                executor, message, retry_delays=retry_delays
            )
        except TRANSIENT_FAILURES:
            raise
        except Exception as error:  # skip one message without stopping the Consumer
            if _cancelling():
                raise
            await _skip_failure(message, skipped_batches, error=error)
            return
        if data_error is not None:
            await _skip(
                message, skipped_batches, error_code=data_error, level=logging.ERROR
            )

    return process


async def run_consumer(
    config: BatchDeliveryConfig,
    sessions: async_sessionmaker[AsyncSession],
    *,
    stop: asyncio.Event,
) -> None:
    if not config.enabled:
        raise ValueError("Activity Consumer requires BATCH_ENABLED=true")
    identity_bootstrap.map_tables()
    labels_bootstrap.map_tables()
    observation_bootstrap.map_tables()
    analytics_bootstrap.map_tables()
    register_analytics_handlers(get_event_dispatcher())
    executor = BatchProcessingExecutor(
        sessions,
        process_batch=observation_bootstrap.create_process_activity_batch(
            devices=identity_bootstrap.create_device_directory(),
            dispatcher=get_event_dispatcher(),
            clock=utc_now,
        ),
    )
    broker = consumer_broker(config.bootstrap_servers)
    await MessageConsumer(
        broker,
        activity_batch_handler(
            executor, KafkaPublisher(broker, topic=config.skipped_topic)
        ),
    ).run(config.topic, stop, group_id=config.group_id)
