"""The label proposal job's run fills missing embeddings, then sweeps (#481 AC-3)."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.bootstrap import label_proposal_run


@pytest.mark.asyncio
async def test_the_run_fills_once_before_the_sweep() -> None:
    calls: list[str] = []

    async def fill(db_session: AsyncSession) -> int:
        calls.append("fill")
        return 0

    async def sweep(db_session: AsyncSession) -> int:
        calls.append("sweep")
        return 0

    session_factory = MagicMock()
    run = label_proposal_run(session_factory, fill=fill, sweep=sweep)

    await run()

    assert calls == ["fill", "sweep"]
