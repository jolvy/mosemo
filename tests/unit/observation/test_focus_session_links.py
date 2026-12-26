from datetime import UTC, datetime, timedelta
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.observation.application.focus_sessions import FocusSessionLinks
from mosemo.observation.domain.activities import ActivityRecord, RecordType
from mosemo.observation.domain.focus_sessions import (
    FocusSession,
    FocusSessionInvalidTimeError,
)
from mosemo.observation.infrastructure.focus_sessions import FocusSessionRepository
from mosemo.shared.domain.timezones import Timezone

STARTED_AT = datetime(2026, 12, 1, tzinfo=UTC)


def linked(focus: FocusSession, *, minutes: int) -> ActivityRecord:
    return ActivityRecord(
        event_id=uuid4(),
        device_id=focus.device_id,
        focus_session_id=focus.id,
        sequence=minutes + 1,
        record_type=RecordType.ACTIVITY_OBSERVATION,
        observed_at=STARTED_AT + timedelta(minutes=minutes),
        timezone_id=Timezone.ASIA_SEOUL,
        utc_offset_minutes=540,
        payload={},
    )


@pytest.mark.asyncio
async def test_validate_loads_a_shared_session_once_and_checks_every_record() -> None:
    focus = FocusSession(
        id=uuid4(),
        account_id=uuid4(),
        device_id=uuid4(),
        started_at=STARTED_AT,
        target_seconds=1800,
    )
    repository = create_autospec(FocusSessionRepository, instance=True)
    repository.find_owned.return_value = focus
    links = FocusSessionLinks(focus_sessions=repository)
    db_session = create_autospec(AsyncSession, instance=True)
    valid = [linked(focus, minutes=0), linked(focus, minutes=1)]

    await links.validate(db_session, account_id=focus.account_id, records=valid)

    repository.find_owned.assert_awaited_once()
    with pytest.raises(FocusSessionInvalidTimeError):
        await links.validate(
            db_session,
            account_id=focus.account_id,
            records=[*valid, linked(focus, minutes=-1)],
        )
