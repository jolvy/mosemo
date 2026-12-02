"""The analytics jobs pass over deleted accounts (#398 TC-4, TC-11).

A deleted account's marker is dropped at the read or the save, without a
failure, a retry, a release, or a stored row; the definition marks leave the
account out. The other account's dates go on as usual.
"""

from datetime import timedelta

import pytest

from mosemo.analytics.application.daily_stats_batch import AFTER_SOURCE_READ
from mosemo.analytics.domain.markers import MarkerKind
from tests.support.analytics_batch import EDITOR, BatchWorld, background, definition
from tests.support.analytics_sources import SourceSeed

pytestmark = pytest.mark.asyncio


async def seeded(world: BatchWorld) -> SourceSeed:
    """An account with one closed activity on 11-03 and a marker for 11-03."""
    seed = await world.account()
    async with world.seeding(seed):
        seed.activity(540, 570, EDITOR)
    await world.mark_days(seed)
    return seed


async def test_daily_stats_drop_a_deleted_accounts_marker_at_the_read(
    world: BatchWorld,
) -> None:
    """TC-4: A's marker is gone without a stored row; B's date is saved."""
    deleted = await seeded(world)
    active = await seeded(world)
    await world.delete_account(deleted)

    report = await world.run()

    assert await world.stored(deleted.account_id) is None
    assert await world.marker_rows(deleted.account_id) == []
    stored = await world.stored(active.account_id)
    assert stored is not None
    assert stored.stats == await world.computed(active.account_id)
    assert await world.marker_rows(active.account_id) == []
    assert report.saved == 1
    assert report.released == 0
    assert report.failures.total() == 0
    assert report.quarantined_new == 0
    assert report.aborted is None
    assert not report.failed


async def test_daily_stats_drop_a_marker_whose_account_is_deleted_before_the_save(
    world: BatchWorld,
) -> None:
    """The account is deleted after the source read: the save finds no
    account, rolls back, and the marker is dropped in its own transaction."""
    seed = await seeded(world)

    async with background(world.run(world.refresh(wait=[AFTER_SOURCE_READ]))) as run:
        await world.gate.reached(AFTER_SOURCE_READ)
        await world.delete_account(seed)
        world.gate.release(AFTER_SOURCE_READ)
        report = await run

    assert await world.stored(seed.account_id) is None
    assert await world.marker_rows(seed.account_id) == []
    assert (report.saved, report.superseded, report.stale) == (0, 0, 0)
    assert report.released == 0
    assert report.failures.total() == 0
    assert report.aborted is None
    assert not report.failed


async def test_daily_stats_keep_a_marker_rewritten_after_the_claim(
    world: BatchWorld,
) -> None:
    """A source write after the claim gave the marker a new version: the drop
    keeps it, as the save's conditional delete would."""
    seed = await seeded(world)

    async with background(world.run(world.refresh(wait=[AFTER_SOURCE_READ]))) as run:
        await world.gate.reached(AFTER_SOURCE_READ)
        world.clock.advance(timedelta(minutes=1))
        newer = await world.write_source(seed)
        await world.delete_account(seed)
        world.gate.release(AFTER_SOURCE_READ)
        report = await run

    marker = await world.existing_marker(seed.account_id)
    assert (marker["version"], marker["attempts"]) == (newer, 0)
    assert await world.stored(seed.account_id) is None
    assert report.failures.total() == 0
    assert not report.failed


async def test_definition_marks_skip_a_deleted_account(world: BatchWorld) -> None:
    """TC-11: A (first by account id) and B have definition 1 rows and no
    marker; A is deleted. The definition 2 marks reach only B's date."""
    seeds = []
    for _ in range(2):
        seed = await world.account()
        async with world.seeding(seed):
            seed.activity(540, 570, EDITOR)
        await world.save_definition_row(seed, definition_version=1, source_version=1)
        seeds.append(seed)
    first, second = sorted(seeds, key=lambda seed: seed.account_id)
    await world.delete_account(first)
    await world.set_definition_row(2)

    report = await world.mark(definition=definition(2))

    assert (report.accounts, report.markers) == (1, 1)
    assert await world.marker_rows(first.account_id) == []
    marker = await world.marker(second.account_id)
    assert marker is not None
    assert marker["kind"] == MarkerKind.DEFINITION
