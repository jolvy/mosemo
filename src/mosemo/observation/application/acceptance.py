"""The server time and outage period that acceptance checks read."""

from mosemo.observation.domain.activities import AcceptanceWindow, OutagePeriod
from mosemo.shared.application.clock import Clock


class AcceptanceClock:
    """Reads the acceptance window that applies at the moment of the call."""

    def __init__(self, *, clock: Clock, outage: OutagePeriod | None) -> None:
        self._clock = clock
        self._outage = outage

    def __call__(self) -> AcceptanceWindow:
        return AcceptanceWindow(accepted_at=self._clock(), outage=self._outage)
