"""Opt-in acceptance time for the activity batch routes.

Both HTTP acceptance paths reject records observed more than 24 hours before
the server's acceptance time or after it. Tests that send records at fixed past
times request `acceptance_clock` and set its `now` before each request; tests
that do not request it keep the real clock. Only the acceptance clock changes:
the legacy projection clock keeps its own value.

`focus_session_clock` does the same for the focus session start and completion
time range.
"""

from datetime import UTC, datetime

import pytest

from mosemo.observation.application.acceptance import AcceptanceClock
from mosemo.observation.domain.activities import OutagePeriod
from mosemo.platform.clock import utc_now
from tests.support.clock import FakeClock

# Accepts the shared fixed test records, observed on 2026-09-14 from 00:00Z on.
FIXED_ACCEPTED_AT = datetime(2026, 9, 14, 23, tzinfo=UTC)


def pin_acceptance_clock(
    monkeypatch: pytest.MonkeyPatch,
    *use_cases: object,
    clock: FakeClock,
    outage: OutagePeriod | None = None,
) -> FakeClock:
    """Make already built acceptance use cases read `clock` and `outage` for
    this test.
    """
    for use_case in use_cases:
        monkeypatch.setattr(
            use_case,
            "_acceptance_clock",
            AcceptanceClock(clock=clock, outage=outage),
        )
    return clock


@pytest.fixture
def acceptance_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """The acceptance clock of the API's import-time `OBSERVATION_ACCEPTANCE`
    batch use cases, without an outage period.

    Starts at the real current time; set `now` (or `advance`) before a request
    to accept that request's records at another time.
    """
    from mosemo.entrypoints.api.contexts import OBSERVATION_ACCEPTANCE

    return pin_acceptance_clock(
        monkeypatch,
        OBSERVATION_ACCEPTANCE.accept_activity_batch,
        OBSERVATION_ACCEPTANCE.process_legacy_activity_batch,
        clock=FakeClock(utc_now()),
    )


@pytest.fixture
def focus_session_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """The server time of the API's import-time focus session start and
    completion use cases, which accept times up to this clock's `now`.

    Starts at the real current time; set `now` (or `advance`) before a request.
    """
    from mosemo.entrypoints.api.contexts import OBSERVATION, OBSERVATION_ACCEPTANCE

    clock = pin_acceptance_clock(
        monkeypatch,
        OBSERVATION_ACCEPTANCE.start_focus_session,
        clock=FakeClock(utc_now()),
    )
    monkeypatch.setattr(OBSERVATION.complete_focus_session, "_clock", clock)
    return clock
