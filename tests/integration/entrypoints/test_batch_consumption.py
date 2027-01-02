import asyncio
import signal
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx2
import pytest
import pytest_asyncio
from faststream.kafka import KafkaBroker
from faststream.kafka.message import KafkaAckableMessage
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mosemo.entrypoints.consumer.activity_batches import activity_batch_handler
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.identity.infrastructure.tables import accounts
from mosemo.observation.domain.activities import ActivityBatchReceipt, ActivityRecord
from mosemo.observation.infrastructure.tables import (
    activity_batch_receipts,
    activity_records,
    activity_timeline_segments,
)
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)
from mosemo.observation.presentation.activities.schemas import ActivityBatchRequest
from mosemo.observation.presentation.messages import ActivityRegistrationRequested
from mosemo.platform.clock import utc_now
from mosemo.platform.database.persistence import account_lock_key
from mosemo.platform.messaging.kafka_compat import BatchPartition
from mosemo.platform.messaging.publisher import KafkaPublisher
from mosemo.platform.messaging.runtime import consumer_broker, kafka_publisher
from mosemo.platform.messaging.subscriber import MessageConsumer
from mosemo.platform.messaging.transfer import TransferResult, transfer_records
from tests.support.clock import FakeClock
from tests.support.e2e import (
    free_port,
    process_environment,
    service,
    sign_in_account,
    wait_until_serving,
)
from tests.support.identity import delete_accounts, sign_in_session
from tests.support.kafka import (
    GroupOffsets,
    KafkaTestAdmin,
    capture_records,
    stored_codecs,
)
from tests.support.observation import batch, batch_executor, record


async def eventually(check, *, timeout=20):
    async with asyncio.timeout(timeout):
        while not await check():
            await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def consumption_db(integration_database_url):
    engine = create_async_engine(integration_database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owners, devices = [], []
    async with sessions() as session:
        for partition in range(2):
            owner = uuid4()
            while KafkaTestAdmin.partition_for(str(owner).encode()) != partition:
                owner = uuid4()
            session.add(
                Account(
                    id=owner,
                    provider=AccountProvider.KAKAO,
                    provider_subject=str(owner),
                )
            )
            await session.flush()
            device = Device(account_id=owner, idempotency_key=uuid4())
            session.add(device)
            await session.flush()
            owners.append(owner)
            devices.append(device.id)
        await session.commit()
    try:
        yield sessions, owners, devices
    finally:
        async with sessions() as session:
            await session.execute(delete_accounts(*owners))
            await session.commit()
        await engine.dispose()


@asynccontextmanager
async def running(config, executor):
    broker = consumer_broker(config.bootstrap_servers)
    worker = MessageConsumer(
        broker,
        activity_batch_handler(
            executor, KafkaPublisher(broker, topic=config.skipped_topic)
        ),
    )
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(config.topic, stop, group_id=config.group_id))
    admin = KafkaTestAdmin(config.bootstrap_servers)
    try:
        await admin.__aenter__()

        async def started():
            if task.done():
                task.result()
            return broker.running

        await eventually(started)
        yield GroupOffsets(admin, config.group_id), stop, task
    finally:
        stop.set()
        try:
            await asyncio.wait_for(task, 35)
        finally:
            await admin.__aexit__()


async def publish(config, owners, devices, count):
    producer = KafkaBroker(config.bootstrap_servers, acks="all", logger=None)
    try:
        await producer.start()
        for partition, (owner, device) in enumerate(zip(owners, devices, strict=True)):
            for sequence in range(count):
                msg = ActivityRegistrationRequested.from_batch(
                    owner,
                    ActivityBatchRequest.model_validate(
                        batch(device, [record(sequence, sequence * 10)])
                    ),
                )
                metadata = await producer.publish(
                    topic=config.topic,
                    key=str(owner).encode(),
                    message=msg.model_dump_json(by_alias=True).encode(),
                )
                assert metadata.partition == partition
    finally:
        await producer.stop()


def recent_record(sequence, observed_at):
    return {
        **record(sequence, 0),
        "observedAt": observed_at.isoformat().replace("+00:00", "Z"),
    }


async def receipt_count(sessions, owner):
    async with sessions() as session:
        return await session.scalar(
            select(func.count())
            .select_from(ActivityBatchReceipt)
            .where(activity_batch_receipts.c.account_id == owner)
        )


@pytest.mark.asyncio
async def test_real_partitions_parallel_but_next_batch_waits_for_db_and_offset_and_shutdown_only_drains_inflight(
    integration_kafka, consumption_db, monkeypatch
):
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    entered = asyncio.Queue()
    release = {owner: asyncio.Event() for owner in owners}
    before_commit, allow_commit = asyncio.Event(), asyncio.Event()
    real_executor = batch_executor(sessions, clock=FakeClock(utc_now()))

    class Executor:
        async def execute(self, msg):
            await entered.put((msg.account_id, msg.records[0].sequence))
            await release[msg.account_id].wait()
            await real_executor.execute(msg)

    real_ack = KafkaAckableMessage.ack

    async def ack(message):
        raw = message.raw_message
        if raw.partition == 0 and raw.offset == 0:
            before_commit.set()
            await allow_commit.wait()
        await real_ack(message)

    monkeypatch.setattr(KafkaAckableMessage, "ack", ack)
    await publish(config, owners, devices, 3)
    async with running(config, Executor()) as (consumer, stop, task):
        assignments = await consumer.assignments()
        assert len(assignments) == 2
        assert set.union(*assignments) == {
            BatchPartition(config.topic, p) for p in range(2)
        }
        first = {await asyncio.wait_for(entered.get(), 10) for _ in range(2)}
        assert first == {(owner, 0) for owner in owners}
        release[owners[0]].set()
        await asyncio.wait_for(before_commit.wait(), 10)
        assert await receipt_count(sessions, owners[0]) == 1
        assert await receipt_count(sessions, owners[1]) == 0
        assert entered.empty()  # DB committed, but offset not yet confirmed.
        assert await consumer.committed(BatchPartition(config.topic, 0)) is None
        allow_commit.set()
        assert await asyncio.wait_for(entered.get(), 10) == (owners[0], 1)
        # Stop while partition 1's first batch is still in flight. Partition 0
        # may be in its second/third batch; none may start after stop is set.
        stop.set()
        release[owners[1]].set()
        await asyncio.wait_for(task, 10)
        assert await receipt_count(sessions, owners[1]) == 1
        assert await consumer.committed(BatchPartition(config.topic, 1)) == 1


@pytest.mark.asyncio
async def test_consumer_stores_accepted_batch_processed_over_24_hours_after_observation(
    integration_kafka, consumption_db
):
    # The acceptance window is checked once at HTTP acceptance, never here.
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    observed_at = datetime(2026, 9, 14, tzinfo=UTC)  # record(0, 0)
    executor = batch_executor(
        sessions, clock=FakeClock(observed_at + timedelta(days=30))
    )

    await publish(config, owners[:1], devices[:1], 1)
    async with running(config, executor) as (consumer, _, _):

        async def committed():
            return await consumer.committed(BatchPartition(config.topic, 0)) == 1

        await eventually(committed)
    assert await receipt_count(sessions, owners[0]) == 1
    async with sessions() as session:
        stored = await session.scalar(
            select(ActivityRecord).where(activity_records.c.device_id == devices[0])
        )
    assert stored is not None
    assert stored.observed_at == observed_at


@pytest.mark.asyncio
async def test_valid_offsets_resume_and_new_group_uses_earliest(
    integration_kafka, consumption_db
):
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    seen = []
    real = batch_executor(sessions, clock=FakeClock(utc_now()))

    class Executor:
        async def execute(self, msg):
            seen.append(msg.batch_id)
            await real.execute(msg)

    await publish(config, owners[:1], devices[:1], 1)
    async with running(config, Executor()) as (consumer, _, _):

        async def committed():
            return await consumer.committed(BatchPartition(config.topic, 0)) == 1

        await eventually(committed)
    assert len(seen) == 1
    async with running(config, Executor()) as (consumer, _, _):
        # FastStream resumes this stable group's committed position.
        assert await consumer.committed(BatchPartition(config.topic, 0)) == 1
        await publish(config, owners[:1], devices[:1], 1)

        async def committed_again():
            return await consumer.committed(BatchPartition(config.topic, 0)) == 2

        await eventually(committed_again)
    assert len(seen) == 2
    assert len(set(seen)) == 2
    fresh = config.model_copy(update={"group_id": config.group_id + ".fresh"})
    try:
        async with running(fresh, Executor()) as (consumer, _, _):

            async def replayed():
                return await consumer.committed(BatchPartition(config.topic, 0)) == 2

            await eventually(replayed)
        assert len(seen) == 4
        assert seen[2:] == seen[:2]
        assert await receipt_count(sessions, owners[0]) == 2
    finally:
        await integration_kafka.admin.delete_group(fresh.group_id)


@pytest.mark.asyncio
async def test_rebalance_between_group_members_cancels_old_session_before_replay(
    integration_kafka, consumption_db
):
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    entered, cancelled = asyncio.Event(), asyncio.Event()
    real = batch_executor(sessions, clock=FakeClock(utc_now()))
    seen = []

    class HeldExecutor:
        async def execute(self, msg):
            if not entered.is_set():
                try:
                    async with sessions() as session, session.begin():
                        await session.execute(
                            text("SELECT pg_advisory_xact_lock(650065)")
                        )
                        entered.set()
                        await asyncio.Event().wait()
                finally:
                    cancelled.set()
            seen.append(msg.batch_id)
            await real.execute(msg)

    await publish(config, owners, devices, 2)
    async with running(config, HeldExecutor()) as (one, _, _):
        await asyncio.wait_for(entered.wait(), 10)
        async with sessions() as session:
            assert not await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(650065)")
            )
        async with running(config, real) as (_two, _, _):
            await asyncio.wait_for(cancelled.wait(), 15)
            async with sessions() as session:
                assert await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(650065)")
                )
            assignments = await one.assignments()
            assert len(assignments) == 4  # two native FastStream workers per runtime
            assert sum(map(len, assignments)) == 2
            assert set.union(*assignments) == {
                BatchPartition(config.topic, p) for p in range(2)
            }

            async def complete():
                return all(
                    [
                        await one.committed(BatchPartition(config.topic, p)) == 2
                        for p in range(2)
                    ]
                )

            await eventually(complete)
            assert [await receipt_count(sessions, owner) for owner in owners] == [2, 2]
            async with sessions() as session:
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(ActivityRecord)
                        .where(activity_records.c.device_id.in_(devices))
                    )
                    == 4
                )


@pytest.mark.asyncio
async def test_separate_api_consumer_processes_crash_after_db_commit_replay_without_duplicates(
    integration_kafka,
    integration_database_url,
    consumption_db,
    identity_config,
    integration_redis_url,
    integration_redis,
    tmp_path,
):
    import os
    import socket
    import sys
    from urllib.parse import urlsplit

    import httpx2

    delivery = integration_kafka.config
    sessions, owners, devices = consumption_db
    parsed = urlsplit(integration_database_url)
    env = os.environ.copy()
    env.update(
        MOSEMO_ENV="test",
        DB_DATABASE=parsed.path.lstrip("/"),
        DB_USER=parsed.username,
        DB_PASSWORD=parsed.password,
        DB_HOST=parsed.hostname,
        DB_PORT=str(parsed.port),
        BATCH_ENABLED="true",
        BATCH_BOOTSTRAP_SERVERS=delivery.bootstrap_servers,
        BATCH_TOPIC=delivery.topic,
        BATCH_GROUP_ID=delivery.group_id,
        AUTH_JWT_SECRET_KEY=identity_config.jwt_secret_key,
        AUTH_JWT_ISSUER=identity_config.jwt_issuer,
        AUTH_JWT_AUDIENCE=identity_config.jwt_audience,
        AUTH_MACOS_CALLBACK_URI=identity_config.macos_callback_uri,
        KAKAO_REST_API_KEY="test",
        KAKAO_CLIENT_SECRET="test",
        KAKAO_REDIRECT_URI="http://localhost/test",
        AGENT_MODEL="openai:fake-model",
        REDIS_URL=integration_redis_url,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    processes = []
    admin = KafkaTestAdmin(delivery.bootstrap_servers)
    observer = GroupOffsets(admin, delivery.group_id)
    async with httpx2.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", timeout=3
    ) as client:
        with (tmp_path / "process.log").open("w") as output:
            try:
                await admin.__aenter__()
                api = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "mosemo.entrypoints.api.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--no-access-log",
                    env=env,
                    stdout=output,
                    stderr=output,
                )
                processes.append(api)

                async def api_ready():
                    assert api.returncode is None
                    try:
                        return (await client.get("/openapi.json")).status_code == 200
                    except httpx2.TransportError:
                        return False

                await eventually(api_ready)
                access_token, _ = await sign_in_session(
                    integration_redis, identity_config, owners[0], utc_now()
                )
                headers = {"Authorization": f"Bearer {access_token}"}
                # The API runs in another process, out of reach of the
                # acceptance_clock fixture, so these records are observed now.
                observed_from = utc_now() - timedelta(minutes=1)
                body = batch(devices[0], [recent_record(0, observed_from)])
                response = await client.post(
                    "/api/v1/activities/batches", json=body, headers=headers
                )
                assert response.status_code == 202
                assert response.json() == {
                    "batchId": body["batchId"],
                    "status": "accepted",
                }
                # No Consumer exists yet: HTTP acceptance depends only on Kafka.
                assert await receipt_count(sessions, owners[0]) == 0
                async with sessions() as session:
                    assert (
                        await session.scalar(
                            select(func.count())
                            .select_from(ActivityRecord)
                            .where(activity_records.c.device_id == devices[0])
                        )
                        == 0
                    )
                crash = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "tests.support.processes.batch_consumer",
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=output,
                )
                processes.append(crash)
                assert crash.stdout is not None
                # The Consumer also logs to stdout (a Kafka rebalance warning
                # can come first), so skip lines until the barrier marker.
                while (
                    line := await asyncio.wait_for(crash.stdout.readline(), 20)
                ) != b"DB_COMMITTED_BEFORE_OFFSET\n":
                    assert line, "Consumer exited before the DB commit barrier"
                tp = BatchPartition(delivery.topic, 0)
                assert await observer.committed(tp) is None
                assert await receipt_count(sessions, owners[0]) == 1
                async with sessions() as session:
                    receipt_query = select(
                        activity_batch_receipts.c.fingerprint,
                        activity_batch_receipts.c.results,
                        activity_batch_receipts.c.processed_at,
                    ).where(
                        activity_batch_receipts.c.account_id == owners[0],
                        activity_batch_receipts.c.device_id == devices[0],
                        activity_batch_receipts.c.batch_id == body["batchId"],
                    )
                    receipt_before = (await session.execute(receipt_query)).one()
                    before = list(
                        (
                            await session.scalars(
                                select(activity_timeline_segments.c.id).where(
                                    activity_timeline_segments.c.account_id == owners[0]
                                )
                            )
                        ).all()
                    )
                assert before
                crash.kill()
                await asyncio.wait_for(crash.wait(), 5)
                replay = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "mosemo.entrypoints.consumer",
                    env=env,
                    stdout=output,
                    stderr=output,
                )
                processes.append(replay)

                async def replayed():
                    assert replay.returncode is None
                    return await observer.committed(tp) == 1

                await eventually(replayed)
                assert await receipt_count(sessions, owners[0]) == 1
                async with sessions() as session:
                    assert (
                        await session.execute(receipt_query)
                    ).one() == receipt_before
                    after = list(
                        (
                            await session.scalars(
                                select(activity_timeline_segments.c.id).where(
                                    activity_timeline_segments.c.account_id == owners[0]
                                )
                            )
                        ).all()
                    )
                    assert (
                        await session.scalar(
                            select(func.count())
                            .select_from(ActivityRecord)
                            .where(activity_records.c.device_id == devices[0])
                        )
                        == 1
                    )
                assert after == before
                response = await client.post(
                    "/api/v1/activities/batches",
                    json=batch(
                        devices[0],
                        [recent_record(1, observed_from + timedelta(seconds=10))],
                    ),
                    headers=headers,
                )
                assert response.status_code == 202

                async def followed():
                    return await observer.committed(tp) == 2

                await eventually(followed)
                assert await receipt_count(sessions, owners[0]) == 2
                replay.terminate()
                assert await asyncio.wait_for(replay.wait(), 35) == 0
            finally:
                for process in reversed(processes):
                    if process.returncode is None:
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), 35)
                        except TimeoutError:
                            process.kill()
                            await process.wait()
                await admin.__aexit__()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["account", "schema"])
async def test_registered_faststream_handler_skips_invalid_message_without_processing(
    integration_kafka, consumption_db, invalid
):
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    executor = batch_executor(sessions, clock=FakeClock(utc_now()))
    msg = ActivityRegistrationRequested.from_batch(
        owners[0],
        ActivityBatchRequest.model_validate(batch(devices[0], [record(0, 0)])),
    )
    following = ActivityRegistrationRequested.from_batch(
        owners[0],
        ActivityBatchRequest.model_validate(batch(devices[0], [record(1, 10)])),
    )
    key = str(uuid4()).encode()
    value = (
        msg.model_dump_json(by_alias=True).encode()
        if invalid == "account"
        else b'{"private": "invalid"}'
    )
    producer = KafkaBroker(config.bootstrap_servers, acks="all", logger=None)
    try:
        await producer.start()
        metadata = await producer.publish(value, topic=config.topic, key=key)
        processed = await producer.publish(
            following.model_dump_json(by_alias=True).encode(),
            topic=config.topic,
            key=str(owners[0]).encode(),
        )
    finally:
        await producer.stop()
    # A fresh topic: each partition's committed offset is its message count.
    expected = {
        BatchPartition(config.topic, partition): count
        for partition, count in Counter(
            [metadata.partition, processed.partition]
        ).items()
    }
    async with running(config, executor) as (consumer, _, task):

        async def committed():
            return all(
                [
                    await consumer.committed(partition) == offset
                    for partition, offset in expected.items()
                ]
            )

        await eventually(committed)
        assert not task.done()
    async with sessions() as session:
        batch_ids = (
            await session.scalars(
                select(activity_batch_receipts.c.batch_id).where(
                    activity_batch_receipts.c.account_id == owners[0]
                )
            )
        ).all()
    assert batch_ids == [following.batch_id]
    skipped = config.model_copy(
        update={
            "topic": config.skipped_topic,
            "group_id": f"{config.group_id}.skipped",
        }
    )
    try:
        async with capture_records(skipped) as records:
            kept = await asyncio.wait_for(records.get(), 20)
    finally:
        await integration_kafka.admin.delete_group(skipped.group_id)
    assert (kept.key, kept.value) == (key, value)
    assert {
        name: header for name, header in kept.headers if name.startswith("skipped-")
    } == {
        "skipped-topic": config.topic.encode(),
        "skipped-partition": str(metadata.partition).encode(),
        "skipped-offset": str(metadata.offset).encode(),
        "skipped-error-code": b"invalid_activity_batch_message",
    }
    assert await integration_kafka.admin.end_offsets(config.skipped_topic) == {
        BatchPartition(config.skipped_topic, 0): 1
    }


@pytest.mark.asyncio
async def test_terminal_batch_is_skipped_and_next_batch_is_processed(
    integration_kafka, consumption_db
):
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    executor = batch_executor(sessions, clock=FakeClock(utc_now()))
    terminal = batch(devices[0], [{**record(0, 0), "focusSessionId": str(uuid4())}])
    following = batch(devices[0], [record(1, 10)])
    producer = KafkaBroker(config.bootstrap_servers, acks="all", logger=None)
    try:
        await producer.start()
        for body in (terminal, following):
            msg = ActivityRegistrationRequested.from_batch(
                owners[0], ActivityBatchRequest.model_validate(body)
            )
            metadata = await producer.publish(
                topic=config.topic,
                key=str(owners[0]).encode(),
                message=msg.model_dump_json(by_alias=True).encode(),
            )
            assert metadata.partition == 0
    finally:
        await producer.stop()
    async with running(config, executor) as (consumer, _, task):

        async def committed():
            return await consumer.committed(BatchPartition(config.topic, 0)) == 2

        await eventually(committed)
        assert not task.done()
    async with sessions() as session:
        batch_ids = (
            await session.scalars(
                select(activity_batch_receipts.c.batch_id).where(
                    activity_batch_receipts.c.account_id == owners[0]
                )
            )
        ).all()
    assert [str(batch_id) for batch_id in batch_ids] == [following["batchId"]]
    assert await integration_kafka.admin.end_offsets(config.skipped_topic) == {
        BatchPartition(config.skipped_topic, 0): 0
    }


async def owner_rows(sessions, owner, device):
    """Records, segments and receipts of `owner` (records by its device)."""
    async with sessions() as session:
        return [
            await session.scalar(
                select(func.count()).select_from(table).where(condition)
            )
            for table, condition in (
                (activity_records, activity_records.c.device_id == device),
                (
                    activity_timeline_segments,
                    activity_timeline_segments.c.account_id == owner,
                ),
                (
                    activity_batch_receipts,
                    activity_batch_receipts.c.account_id == owner,
                ),
            )
        ]


@pytest.mark.asyncio
async def test_batch_of_a_deleted_account_is_skipped_without_the_skipped_topic(
    integration_kafka, consumption_db
):
    """#398 TC-4: the device check rejects a deleted account's batch as a
    business rule; nothing is stored and the skipped topic stays empty."""
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    async with sessions() as session:
        await session.execute(
            update(accounts)
            .where(accounts.c.id == owners[0])
            .values(deleted_at=utc_now())
        )
        await session.commit()
    before = await owner_rows(sessions, owners[0], devices[0])
    await publish(config, owners, devices, 1)
    executor = batch_executor(sessions, clock=FakeClock(utc_now()))
    async with running(config, executor) as (consumer, _, task):

        async def committed():
            return [
                await consumer.committed(BatchPartition(config.topic, partition))
                for partition in range(2)
            ] == [1, 1]

        await eventually(committed)
        assert not task.done()
    assert await owner_rows(sessions, owners[0], devices[0]) == before
    assert await receipt_count(sessions, owners[1]) == 1
    assert await integration_kafka.admin.end_offsets(config.skipped_topic) == {
        BatchPartition(config.skipped_topic, 0): 0
    }


@pytest.mark.asyncio
async def test_kafka_waits_for_account_advisory_lock_then_commits(
    integration_kafka, consumption_db
):

    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    key = account_lock_key(owners[0])

    async def waiting():
        async with sessions() as observer:
            return await observer.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                    "AND classid::bigint = :high AND objid::bigint = :low "
                    "AND NOT granted)"
                ),
                {"high": (key >> 32) & 0xFFFFFFFF, "low": key & 0xFFFFFFFF},
            )

    # This is an independent lock holder, not concurrent legacy processing.
    async with sessions() as holder:
        transaction = await holder.begin()
        try:
            await TimelineSegmentRepository().lock_timeline(holder, owners[0])
            await publish(config, owners[:1], devices[:1], 1)
            async with running(
                config,
                batch_executor(sessions, clock=FakeClock(utc_now())),
            ) as (
                consumer,
                _,
                _,
            ):
                await eventually(waiting)
                assert await receipt_count(sessions, owners[0]) == 0
                # The Consumer gives up after the 3 s lock timeout; release now.
                await transaction.commit()

                async def committed():
                    return (
                        await consumer.committed(BatchPartition(config.topic, 0)) == 1
                    )

                await eventually(committed)
                assert await receipt_count(sessions, owners[0]) == 1
        finally:
            if transaction.is_active:
                await transaction.rollback()


@pytest.mark.asyncio
async def test_real_kafka_commit_failure_rolls_back_every_write_without_ack(
    integration_kafka,
    consumption_db,
):
    from sqlalchemy import event

    from mosemo.observation.domain.timeline import ActivityTimelineSegment

    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    await publish(config, owners[:1], devices[:1], 1)
    broker = KafkaBroker(config.bootstrap_servers, logger=None, graceful_timeout=0)
    worker = MessageConsumer(
        broker,
        activity_batch_handler(
            batch_executor(sessions, clock=FakeClock(utc_now())),
            KafkaPublisher(broker, topic=config.skipped_topic),
            retry_delays=(0, 0, 0, 0),
        ),
    )

    def fail_commit(session):
        raise OSError("injected Kafka DB commit failure")

    event.listen(sessions.class_.sync_session_class, "before_commit", fail_commit)
    try:
        with pytest.raises(OSError, match="injected Kafka DB commit failure"):
            await asyncio.wait_for(
                worker.run(config.topic, asyncio.Event(), group_id=config.group_id), 20
            )
        assert not broker.running
        assert await integration_kafka.admin.offsets(config.group_id) == {}
        async with sessions() as session:
            assert await receipt_count(sessions, owners[0]) == 0
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ActivityRecord)
                    .where(activity_records.c.device_id == devices[0])
                )
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ActivityTimelineSegment)
                    .where(activity_timeline_segments.c.account_id == owners[0])
                )
                == 0
            )
    finally:
        event.remove(sessions.class_.sync_session_class, "before_commit", fail_commit)


@pytest.mark.asyncio
async def test_kafka_outage_recovery_procedure_keeps_the_old_records(
    integration_kafka,
    integration_kafka_broker,
    integration_database_url,
    consumption_db,
    api_config,
    integration_redis_url,
    integration_redis,
    tmp_path,
):
    """The API without an outage period answers 503 while Kafka is down; the
    one restarted with it after Kafka is back accepts the same batch once.
    """
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    env = process_environment(
        integration_database_url, api_config, config, integration_redis_url
    )
    access_token = await sign_in_account(
        integration_redis_url, api_config.identity(), owners[0]
    )
    headers = {"Authorization": f"Bearer {access_token}"}
    observed_at = utc_now() - timedelta(days=3)
    body = batch(devices[0], [recent_record(0, observed_at)])
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    api_command = [
        "uvicorn",
        "mosemo.entrypoints.api.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--lifespan",
        "on",
    ]
    stopped = (0, -signal.SIGTERM)

    def post() -> httpx2.Response:
        return httpx2.post(
            f"{base_url}/api/v1/activities/batches",
            json=body,
            headers=headers,
            timeout=15,
        )

    container = integration_kafka_broker.get_wrapped_container()
    paused = False
    try:
        with service(
            "api-before", api_command, env, tmp_path, clean_exits=stopped
        ) as api:
            wait_until_serving(api, base_url, tmp_path / "api-before.log")
            container.pause()
            paused = True
            unavailable = post()
    finally:
        if paused:
            container.unpause()
    assert unavailable.status_code == 503, unavailable.text

    outage = {
        "OUTAGE_START": (observed_at - timedelta(days=1)).isoformat(),
        "OUTAGE_END": (observed_at + timedelta(days=1)).isoformat(),
    }
    with service(
        "api-after", api_command, env | outage, tmp_path, clean_exits=stopped
    ) as api:
        wait_until_serving(api, base_url, tmp_path / "api-after.log")
        accepted = post()
    assert accepted.status_code == 202, accepted.text

    async with KafkaTestAdmin(config.bootstrap_servers) as admin:
        offsets = GroupOffsets(admin, config.group_id)
        with service("consumer", ["mosemo.entrypoints.consumer"], env, tmp_path):

            async def committed():
                partition = BatchPartition(config.topic, 0)
                return await offsets.committed(partition) == 1

            await eventually(committed, timeout=30)
    assert await receipt_count(sessions, owners[0]) == 1
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ActivityRecord)
                .where(activity_records.c.device_id == devices[0])
            )
            == 1
        )


def batch_message(owner, device, sequences) -> bytes:
    """The published value of one batch, long enough for zstd to shrink it."""
    body = batch(device, [record(sequence, sequence * 10) for sequence in sequences])
    message = ActivityRegistrationRequested.from_batch(
        owner, ActivityBatchRequest.model_validate(body)
    )
    return message.model_dump_json(by_alias=True).encode()


async def consume_until(config, executor, partition, offset):
    async with running(config, executor) as (consumer, _, task):

        async def committed():
            return await consumer.committed(partition) == offset

        await eventually(committed)
        assert not task.done()


@pytest.mark.asyncio
async def test_compressed_batch_is_stored_after_being_skipped_and_replayed(
    integration_kafka, integration_kafka_broker, consumption_db
):
    """#568: the API's, the Consumer's and the replay's publications are zstd."""
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    main = BatchPartition(config.topic, 0)
    skipped = BatchPartition(config.skipped_topic, 0)
    key = str(owners[0]).encode()
    value = batch_message(owners[0], devices[0], range(5))
    async with kafka_publisher(
        config.bootstrap_servers, topic=config.topic
    ) as publisher:
        await publisher.publish(key=key, value=value)
    assert stored_codecs(integration_kafka_broker, main) == ["zstd"]

    failing = Mock(execute=AsyncMock(side_effect=RuntimeError("injected failure")))
    await consume_until(config, failing, main, 1)
    assert stored_codecs(integration_kafka_broker, skipped) == ["zstd"]

    assert await transfer_records(
        config.bootstrap_servers, source=config.skipped_topic, target=config.topic
    ) == TransferResult(moved=1, unread=0)
    assert stored_codecs(integration_kafka_broker, main) == ["zstd", "zstd"]

    executor = batch_executor(sessions, clock=FakeClock(utc_now()))
    await consume_until(config, executor, main, 2)
    assert await receipt_count(sessions, owners[0]) == 1
    assert (await owner_rows(sessions, owners[0], devices[0]))[0] == 5


@pytest.mark.asyncio
async def test_uncompressed_messages_published_before_are_stored_and_replayed(
    integration_kafka, integration_kafka_broker, consumption_db
):
    config = integration_kafka.config
    sessions, owners, devices = consumption_db
    main = BatchPartition(config.topic, 0)
    skipped = BatchPartition(config.skipped_topic, 0)
    # The publisher settings from before compression.
    producer = KafkaBroker(config.bootstrap_servers, acks=1, logger=None)
    try:
        await producer.start()
        for topic, sequences in (
            (config.topic, range(5)),
            (config.skipped_topic, range(5, 10)),
        ):
            await producer.publish(
                batch_message(owners[0], devices[0], sequences),
                topic=topic,
                key=str(owners[0]).encode(),
                no_confirm=False,
            )
    finally:
        await producer.stop()
    assert stored_codecs(integration_kafka_broker, main) == ["none"]
    assert stored_codecs(integration_kafka_broker, skipped) == ["none"]

    assert await transfer_records(
        config.bootstrap_servers, source=config.skipped_topic, target=config.topic
    ) == TransferResult(moved=1, unread=0)

    executor = batch_executor(sessions, clock=FakeClock(utc_now()))
    await consume_until(config, executor, main, 2)
    assert await receipt_count(sessions, owners[0]) == 2
    assert (await owner_rows(sessions, owners[0], devices[0]))[0] == 10
