import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

LABEL_REVISION = "e5f6a7b8c9d0"
PROPOSAL_REVISION = "a7b8c9d0e1f2"
PREVIOUS_REVISION = "d4e6f7a8b9c0"
RECEIPT_REVISION = "c9d0e1f2a3b4"
IDENTITY_KEY_REVISION = "d0e1f2a3b4c5"
LABEL_KEY_REVISION = "e1f2a3b4c5d6"
OBSERVATION_KEY_REVISION = "f2a3b4c5d6e7"
LABELING_KEY_REVISION = "a3b4c5d6e7f8"
FOCUS_PAUSE_REVISION = "b4c5d6e7f8a9"
ANALYTICS_REVISION = "c5d6e7f8a9b0"
FK_INDEX_REVISION = "d6e7f8a9b0c1"
FK_INDEX_DOWN_REVISION = ANALYTICS_REVISION
ACCOUNT_DELETION_REVISION = "e7f8a9b0c1d2"
ACCOUNT_PURGE_REVISION = "f8a9b0c1d2e3"
AGENT_REVISION = "a9b0c1d2e3f4"
CONFIDENCE_REVISION = "b0c1d2e3f4a5"
CONFIRMATION_ACTIVITY_REVISION = "c1d2e3f4a5b6"
THRESHOLD_REVISION = "d2e3f4a5b6c7"
EMBEDDING_REVISION = "e3f4a5b6c7d8"
ANSWER_STOP_REVISION = "f4a5b6c7d8e9"
DROP_AUTH_CODES_REVISION = "a5b6c7d8e9f0"
SEGMENT_SORT_REVISION = "b6c7d8e9f0a1"
# Drift that already existed at c9d0e1f2a3b4; any other difference fails.
ALLOWED_METADATA_DRIFT = [
    ("modify_type", "activity_records", "timezone_id"),
    ("remove_constraint", "accounts_account_provider_check"),
]
LABEL_MIGRATION_PATH = (
    Path(__file__).parents[3]
    / "migrations/versions/2026-09-21_0000_e5f6a7b8c9d0_create_label_catalog.py"
)


def load_label_migration() -> Any:
    spec = importlib.util.spec_from_file_location(
        "create_label_catalog",
        LABEL_MIGRATION_PATH,
    )
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def alembic_config(database_url: str) -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    return config


async def schema_snapshot(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_schema)
    finally:
        await engine.dispose()


def _inspect_schema(connection: Any) -> dict[str, Any]:
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    if "devices" not in tables:
        return {"tables": tables}

    snapshot = {
        "tables": tables,
        "account_columns": {
            column["name"]: column for column in inspector.get_columns("accounts")
        },
        "device_columns": {
            column["name"]: column for column in inspector.get_columns("devices")
        },
        "device_pk": inspector.get_pk_constraint("devices"),
        "device_uniques": inspector.get_unique_constraints("devices"),
        "activity_fks": inspector.get_foreign_keys("activity_records"),
        "activity_columns": {
            column["name"]: column
            for column in inspector.get_columns("activity_records")
        },
        "activity_checks": inspector.get_check_constraints("activity_records"),
        "activity_uniques": inspector.get_unique_constraints("activity_records"),
        "activity_indexes": inspector.get_indexes("activity_records"),
        "timeline_columns": {
            column["name"]: column
            for column in inspector.get_columns("activity_timeline_segments")
        },
        "timeline_fks": inspector.get_foreign_keys("activity_timeline_segments"),
        "timeline_checks": inspector.get_check_constraints(
            "activity_timeline_segments"
        ),
    }
    if "labels" in tables:
        snapshot.update(
            {
                "label_columns": {
                    column["name"]: column for column in inspector.get_columns("labels")
                },
                "label_fks": inspector.get_foreign_keys("labels"),
                "label_uniques": inspector.get_unique_constraints("labels"),
            }
        )
    if "activity_label_confirmations" in tables:
        snapshot.update(
            {
                "confirmation_columns": {
                    column["name"]: column
                    for column in inspector.get_columns("activity_label_confirmations")
                },
                "confirmation_fks": inspector.get_foreign_keys(
                    "activity_label_confirmations"
                ),
                "confirmation_uniques": inspector.get_unique_constraints(
                    "activity_label_confirmations"
                ),
                "confirmation_indexes": inspector.get_indexes(
                    "activity_label_confirmations"
                ),
            }
        )
    if "activity_label_proposals" in tables:
        snapshot.update(
            {
                "proposal_columns": {
                    column["name"]: column
                    for column in inspector.get_columns("activity_label_proposals")
                },
                "proposal_checks": inspector.get_check_constraints(
                    "activity_label_proposals"
                ),
                "proposal_fks": inspector.get_foreign_keys("activity_label_proposals"),
                "proposal_uniques": inspector.get_unique_constraints(
                    "activity_label_proposals"
                ),
            }
        )
    return snapshot


def test_fresh_receipt_schema_has_no_source(integration_database_url: str) -> None:
    async def receipt_schema():
        engine = create_async_engine(integration_database_url)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(
                    lambda sync: (
                        inspect(sync).get_columns("activity_batch_receipts"),
                        inspect(sync).get_pk_constraint("activity_batch_receipts"),
                    )
                )
        finally:
            await engine.dispose()

    columns, primary_key = asyncio.run(receipt_schema())
    assert {column["name"] for column in columns} == {
        "account_id",
        "device_id",
        "batch_id",
        "fingerprint",
        "results",
        "processed_at",
    }
    assert primary_key["constrained_columns"] == ["account_id", "device_id", "batch_id"]


async def insert_account(database_url: str, account_id: UUID) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO accounts (account_id, provider, provider_subject) "
                    "VALUES (:account_id, 'KAKAO', :provider_subject)"
                ),
                {
                    "account_id": account_id,
                    "provider_subject": f"migration-{account_id}",
                },
            )
    finally:
        await engine.dispose()


async def delete_account(database_url: str, account_id: UUID) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM accounts WHERE account_id = :account_id"),
                {"account_id": account_id},
            )
    finally:
        await engine.dispose()


async def read_labels(database_url: str, account_id: UUID) -> list[tuple[Any, ...]]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT display_name, created_at, updated_at, archived_at "
                    "FROM labels WHERE account_id = :account_id "
                    "ORDER BY display_name"
                ),
                {"account_id": account_id},
            )
            return [tuple(row) for row in result.fetchall()]
    finally:
        await engine.dispose()


async def update_label(
    database_url: str,
    account_id: UUID,
    archived_at: datetime,
    updated_at: datetime,
) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "UPDATE labels SET archived_at = :archived_at, "
                    "updated_at = :updated_at "
                    "WHERE account_id = :account_id AND display_name = '코딩'"
                ),
                {
                    "account_id": account_id,
                    "archived_at": archived_at,
                    "updated_at": updated_at,
                },
            )
    finally:
        await engine.dispose()


async def rerun_label_backfill(database_url: str) -> None:
    engine = create_async_engine(database_url)
    migration = load_label_migration()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(migration.backfill_default_labels)
    finally:
        await engine.dispose()


def test_schema_migration_round_trip_and_label_backfill(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    assert ScriptDirectory.from_config(config).get_heads() == [SEGMENT_SORT_REVISION]
    # The assertions below describe the schema up to the batch receipts revision.
    command.downgrade(config, RECEIPT_REVISION)
    account_id = uuid4()
    asyncio.run(insert_account(integration_database_url, account_id))

    command.downgrade(config, PREVIOUS_REVISION)
    try:
        downgraded = asyncio.run(schema_snapshot(integration_database_url))
        assert {
            "devices",
            "activity_records",
            "activity_timeline_segments",
        } <= downgraded["tables"]
        assert "labels" not in downgraded["tables"]
        assert "activity_label_confirmations" not in downgraded["tables"]
        assert "activity_label_proposals" not in downgraded["tables"]
        assert "activity_batch_receipts" not in downgraded["tables"]

        command.upgrade(config, RECEIPT_REVISION)
        upgraded = asyncio.run(schema_snapshot(integration_database_url))

        assert {
            "devices",
            "activity_records",
            "activity_timeline_segments",
            "labels",
            "activity_label_confirmations",
            "activity_label_proposals",
            "activity_batch_receipts",
        } <= upgraded["tables"]
        assert set(upgraded["proposal_columns"]) == {
            "proposal_id",
            "account_id",
            "first_event_id",
            "segment_version",
            "status",
            "suggested_label_id",
            "attempt_count",
            "lease_token",
            "lease_expires_at",
            "next_attempt_at",
            "provider",
            "model",
            "prompt_version",
            "retrieved_example_ids",
            "latency_ms",
            "input_tokens",
            "output_tokens",
            "suggested_at",
            "created_at",
            "updated_at",
        }
        assert str(upgraded["proposal_columns"]["status"]["type"]) == "VARCHAR(16)"
        assert {check["name"] for check in upgraded["proposal_checks"]} == {
            "activity_label_proposals_attempt_count_check"
        }
        assert ["account_id", "first_event_id", "segment_version"] in [
            constraint["column_names"] for constraint in upgraded["proposal_uniques"]
        ]
        assert any(
            fk["constrained_columns"] == ["suggested_label_id"]
            and fk["referred_table"] == "labels"
            and fk["options"].get("ondelete") != "CASCADE"
            for fk in upgraded["proposal_fks"]
        )
        assert set(upgraded["label_columns"]) == {
            "label_id",
            "account_id",
            "display_name",
            "created_at",
            "updated_at",
            "archived_at",
        }
        assert "UUID" in str(upgraded["label_columns"]["label_id"]["type"])
        assert upgraded["label_columns"]["label_id"]["nullable"] is False
        assert upgraded["label_columns"]["updated_at"]["nullable"] is False
        assert ["account_id", "display_name"] in [
            constraint["column_names"] for constraint in upgraded["label_uniques"]
        ]
        assert len(upgraded["label_uniques"]) == 1
        assert any(
            foreign_key["constrained_columns"] == ["account_id"]
            and foreign_key["referred_table"] == "accounts"
            and foreign_key["options"].get("ondelete") == "CASCADE"
            for foreign_key in upgraded["label_fks"]
        )
        assert set(upgraded["confirmation_columns"]) == {
            "confirmation_id",
            "account_id",
            "first_event_id",
            "segment_version",
            "label_id",
            "confirmed_at",
            "updated_at",
        }
        assert upgraded["confirmation_columns"]["label_id"]["nullable"] is True
        assert ["account_id", "first_event_id"] in [
            constraint["column_names"]
            for constraint in upgraded["confirmation_uniques"]
        ]
        assert any(
            foreign_key["constrained_columns"] == ["account_id"]
            and foreign_key["referred_table"] == "accounts"
            and foreign_key["options"].get("ondelete") == "CASCADE"
            for foreign_key in upgraded["confirmation_fks"]
        )
        assert any(
            foreign_key["constrained_columns"] == ["first_event_id"]
            and foreign_key["referred_table"] == "activity_records"
            and foreign_key["options"].get("ondelete") == "CASCADE"
            for foreign_key in upgraded["confirmation_fks"]
        )
        assert any(
            foreign_key["constrained_columns"] == ["label_id"]
            and foreign_key["referred_table"] == "labels"
            for foreign_key in upgraded["confirmation_fks"]
        )
        labels_before_rerun = asyncio.run(
            read_labels(integration_database_url, account_id)
        )
        assert sorted(label[0] for label in labels_before_rerun) == sorted(
            ("코딩", "학습", "소통", "쇼핑", "여가")
        )
        assert all(label[1] is not None for label in labels_before_rerun)
        assert all(label[2] is not None for label in labels_before_rerun)
        assert all(label[3] is None for label in labels_before_rerun)
        archived_at = datetime(2030, 1, 1, tzinfo=UTC)
        updated_at = datetime(2031, 1, 1, tzinfo=UTC)
        asyncio.run(
            update_label(
                integration_database_url,
                account_id,
                archived_at=archived_at,
                updated_at=updated_at,
            )
        )
        asyncio.run(rerun_label_backfill(integration_database_url))
        labels_after_rerun = asyncio.run(
            read_labels(integration_database_url, account_id)
        )
        assert len(labels_after_rerun) == 5
        coding_label = next(label for label in labels_after_rerun if label[0] == "코딩")
        original_coding = next(
            label for label in labels_before_rerun if label[0] == "코딩"
        )
        assert coding_label[1] == original_coding[1]
        assert coding_label[2:] == (updated_at, archived_at)
        assert upgraded["account_columns"]["timezone"]["nullable"] is False
        assert str(upgraded["account_columns"]["timezone"]["type"]) == "VARCHAR(255)"
        assert "Asia/Seoul" in upgraded["account_columns"]["timezone"]["default"]
        assert str(upgraded["activity_columns"]["record_type"]["type"]) == "VARCHAR(32)"
        assert str(upgraded["activity_columns"]["timezone_id"]["type"]) == "TEXT"
        assert (
            str(upgraded["timeline_columns"]["segment_type"]["type"]) == "VARCHAR(32)"
        )
        assert "activity_records_record_type_check" in {
            constraint["name"] for constraint in upgraded["activity_checks"]
        }
        assert set(upgraded["timeline_columns"]) == {
            "segment_id",
            "account_id",
            "segment_type",
            "started_at",
            "ended_at",
            "first_event_id",
            "last_event_id",
            "last_observed_at",
            "context",
            "reason",
        }
        assert upgraded["timeline_columns"]["first_event_id"]["nullable"] is False
        assert upgraded["timeline_columns"]["last_event_id"]["nullable"] is True
        assert upgraded["timeline_columns"]["last_observed_at"]["nullable"] is True
        assert {
            "activity_timeline_segments_segment_type_check",
            "activity_timeline_segments_time_order_check",
            "activity_timeline_segments_kind_fields_check",
            "activity_timeline_segments_last_observed_order_check",
        } <= {constraint["name"] for constraint in upgraded["timeline_checks"]}
        assert any(
            fk["constrained_columns"] == ["account_id"]
            and fk["options"].get("ondelete") == "CASCADE"
            for fk in upgraded["timeline_fks"]
        )
        assert all(
            fk["options"].get("deferrable") is True
            and fk["options"].get("initially") == "DEFERRED"
            for fk in upgraded["timeline_fks"]
            if fk["constrained_columns"] in (["first_event_id"], ["last_event_id"])
        )
        assert "device_registrations" not in upgraded["tables"]
        assert set(upgraded["device_columns"]) == {
            "device_id",
            "account_id",
            "idempotency_key",
        }
        assert upgraded["device_columns"]["idempotency_key"]["nullable"] is False
        assert upgraded["device_pk"]["constrained_columns"] == ["device_id"]
        assert ["account_id", "idempotency_key"] in [
            constraint["column_names"] for constraint in upgraded["device_uniques"]
        ]
        assert any(
            foreign_key["constrained_columns"] == ["device_id"]
            and foreign_key["referred_table"] == "devices"
            and foreign_key["referred_columns"] == ["device_id"]
            and foreign_key["options"].get("ondelete") == "CASCADE"
            for foreign_key in upgraded["activity_fks"]
        )
        assert ["device_id", "sequence"] in [
            constraint["column_names"] for constraint in upgraded["activity_uniques"]
        ]
        assert ["device_id", "observed_at"] in [
            index["column_names"] for index in upgraded["activity_indexes"]
        ]
    finally:
        command.upgrade(config, RECEIPT_REVISION)
        asyncio.run(delete_account(integration_database_url, account_id))
        command.upgrade(config, "head")


def test_focus_session_migration_preserves_segments_without_session_foreign_key(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, PROPOSAL_REVISION)
    try:
        previous = asyncio.run(schema_snapshot(integration_database_url))
        assert "focus_sessions" not in previous["tables"]
        assert "focus_session_id" not in previous["activity_columns"]
    finally:
        command.upgrade(config, "head")
    upgraded = asyncio.run(schema_snapshot(integration_database_url))
    assert "focus_sessions" in upgraded["tables"]
    assert upgraded["activity_columns"]["focus_session_id"]["nullable"]
    assert any(
        fk["constrained_columns"] == ["focus_session_id"]
        and fk["referred_table"] == "focus_sessions"
        for fk in upgraded["activity_fks"]
    )

    async def segment_columns():
        engine = create_async_engine(integration_database_url)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(
                    lambda sync: {
                        column["name"]
                        for column in inspect(sync).get_columns(
                            "activity_timeline_segments"
                        )
                    }
                )
        finally:
            await engine.dispose()

    assert "focus_session_id" not in asyncio.run(segment_columns())


async def identity_key_columns(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_identity_keys)
    finally:
        await engine.dispose()


def _inspect_identity_keys(connection: Any) -> dict[str, Any]:
    inspector = inspect(connection)
    return {
        "account_pk": inspector.get_pk_constraint("accounts")["constrained_columns"],
        "device_pk": inspector.get_pk_constraint("devices")["constrained_columns"],
        "referred": sorted(
            (table, foreign_key["referred_table"], *foreign_key["referred_columns"])
            for table in inspector.get_table_names()
            for foreign_key in inspector.get_foreign_keys(table)
            if foreign_key["referred_table"] in {"accounts", "devices"}
        ),
    }


def test_identity_primary_key_migration_renames_columns_and_keeps_foreign_keys(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, RECEIPT_REVISION)
    try:
        before = asyncio.run(identity_key_columns(integration_database_url))
        # Later revisions add foreign keys of their own new tables.
        command.upgrade(config, IDENTITY_KEY_REVISION)
        after = asyncio.run(identity_key_columns(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert before["account_pk"] == ["account_id"]
    assert before["device_pk"] == ["device_id"]
    assert after["account_pk"] == ["id"]
    assert after["device_pk"] == ["id"]
    # Every foreign key still points at the renamed primary keys.
    assert [row[:2] for row in after["referred"]] == [
        row[:2] for row in before["referred"]
    ]
    assert {row[2] for row in before["referred"]} == {"account_id", "device_id"}
    assert {row[2] for row in after["referred"]} == {"id"}
    assert len([row for row in after["referred"] if row[1] == "accounts"]) == 8
    assert len([row for row in after["referred"] if row[1] == "devices"]) == 3


async def label_key_columns(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_label_keys)
    finally:
        await engine.dispose()


def _inspect_label_keys(connection: Any) -> dict[str, Any]:
    inspector = inspect(connection)
    return {
        "label_pk": inspector.get_pk_constraint("labels")["constrained_columns"],
        "referred": sorted(
            (table, foreign_key["referred_table"], *foreign_key["referred_columns"])
            for table in inspector.get_table_names()
            for foreign_key in inspector.get_foreign_keys(table)
            if foreign_key["referred_table"] == "labels"
        ),
    }


def test_label_primary_key_migration_renames_column_and_keeps_foreign_keys(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, IDENTITY_KEY_REVISION)
    try:
        before = asyncio.run(label_key_columns(integration_database_url))
    finally:
        command.upgrade(config, "head")
    after = asyncio.run(label_key_columns(integration_database_url))

    assert before["label_pk"] == ["label_id"]
    assert after["label_pk"] == ["id"]
    # Every foreign key still points at the renamed primary key.
    assert [row[:2] for row in after["referred"]] == [
        row[:2] for row in before["referred"]
    ]
    assert {row[2] for row in before["referred"]} == {"label_id"}
    assert {row[2] for row in after["referred"]} == {"id"}
    assert len(after["referred"]) == 3


async def observation_key_columns(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_observation_keys)
    finally:
        await engine.dispose()


def _inspect_observation_keys(connection: Any) -> dict[str, Any]:
    inspector = inspect(connection)
    tables = {"focus_sessions", "activity_timeline_segments"}
    return {
        "focus_session_pk": inspector.get_pk_constraint("focus_sessions")[
            "constrained_columns"
        ],
        "segment_pk": inspector.get_pk_constraint("activity_timeline_segments")[
            "constrained_columns"
        ],
        "referred": sorted(
            (table, foreign_key["referred_table"], *foreign_key["referred_columns"])
            for table in inspector.get_table_names()
            for foreign_key in inspector.get_foreign_keys(table)
            if foreign_key["referred_table"] in tables
        ),
    }


def test_observation_primary_key_migration_renames_columns_and_keeps_foreign_keys(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, LABEL_KEY_REVISION)
    try:
        before = asyncio.run(observation_key_columns(integration_database_url))
    finally:
        command.upgrade(config, "head")
    after = asyncio.run(observation_key_columns(integration_database_url))

    assert before["focus_session_pk"] == ["session_id"]
    assert before["segment_pk"] == ["segment_id"]
    assert after["focus_session_pk"] == ["id"]
    assert after["segment_pk"] == ["id"]
    # The one foreign key to a renamed primary key still points at it.
    assert before["referred"] == [("activity_records", "focus_sessions", "session_id")]
    # Head also has the pause table added later, which refers to the renamed key.
    assert after["referred"] == [
        ("activity_records", "focus_sessions", "id"),
        ("focus_session_pauses", "focus_sessions", "id"),
    ]


async def labeling_key_columns(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_labeling_keys)
    finally:
        await engine.dispose()


def _inspect_labeling_keys(connection: Any) -> dict[str, Any]:
    inspector = inspect(connection)
    tables = {"activity_label_confirmations", "activity_label_proposals"}
    return {
        "pks": {
            table: inspector.get_pk_constraint(table)["constrained_columns"]
            for table in sorted(tables)
        },
        "referred": [
            table
            for table in inspector.get_table_names()
            for foreign_key in inspector.get_foreign_keys(table)
            if foreign_key["referred_table"] in tables
        ],
    }


def test_labeling_primary_key_migration_renames_columns(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, OBSERVATION_KEY_REVISION)
    try:
        before = asyncio.run(labeling_key_columns(integration_database_url))
    finally:
        command.upgrade(config, "head")
    after = asyncio.run(labeling_key_columns(integration_database_url))

    assert before["pks"] == {
        "activity_label_confirmations": ["confirmation_id"],
        "activity_label_proposals": ["proposal_id"],
    }
    assert after["pks"] == {
        "activity_label_confirmations": ["id"],
        "activity_label_proposals": ["id"],
    }
    # No foreign key refers to either primary key.
    assert before["referred"] == after["referred"] == []


async def insert_completed_focus_session(database_url: str) -> UUID:
    account_id, device_id, label_id, session_id = uuid4(), uuid4(), uuid4(), uuid4()
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            for statement in (
                (
                    "INSERT INTO accounts (id, provider, provider_subject) "
                    "VALUES (:account_id, 'KAKAO', :subject)"
                ),
                (
                    "INSERT INTO devices (id, account_id, idempotency_key) "
                    "VALUES (:device_id, :account_id, :device_id)"
                ),
                (
                    "INSERT INTO labels (id, account_id, display_name) "
                    "VALUES (:label_id, :account_id, 'migration')"
                ),
                (
                    "INSERT INTO focus_sessions (id, account_id, device_id, "
                    "started_at, ended_at, target_seconds, work_seconds, label_id) "
                    "VALUES (:session_id, :account_id, :device_id, "
                    "'2026-11-01T00:00:00Z', '2026-11-01T00:20:00Z', 0, 1200, "
                    ":label_id)"
                ),
            ):
                await connection.execute(
                    text(statement),
                    {
                        "account_id": account_id,
                        "device_id": device_id,
                        "label_id": label_id,
                        "session_id": session_id,
                        "subject": f"migration-{account_id}",
                    },
                )
    finally:
        await engine.dispose()
    return account_id


async def focus_pause_schema(database_url: str, account_id: UUID) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            schema = await connection.run_sync(_inspect_focus_pauses)
            schema["reported"] = (
                await connection.execute(
                    text(
                        "SELECT pauses_reported FROM focus_sessions "
                        "WHERE account_id = :account_id"
                    ),
                    {"account_id": account_id},
                )
            ).scalar_one()
            return schema
    finally:
        await engine.dispose()


def _inspect_focus_pauses(connection: Any) -> dict[str, Any]:
    inspector = inspect(connection)
    if "focus_session_pauses" not in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("focus_sessions")}
        return {"table": False, "reported_column": "pauses_reported" in columns}
    return {
        "table": True,
        "pk": inspector.get_pk_constraint("focus_session_pauses")[
            "constrained_columns"
        ],
        "fks": [
            (fk["referred_table"], fk["options"].get("ondelete"))
            for fk in inspector.get_foreign_keys("focus_session_pauses")
        ],
        "checks": sorted(
            check["name"]
            for check in inspector.get_check_constraints("focus_session_pauses")
        ),
        "session_checks": {
            check["name"]: check["sqltext"]
            for check in inspector.get_check_constraints("focus_sessions")
        },
    }


def test_focus_pause_migration_marks_existing_sessions_without_pause_info(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, LABELING_KEY_REVISION)
    account_id = asyncio.run(insert_completed_focus_session(integration_database_url))
    try:
        command.upgrade(config, FOCUS_PAUSE_REVISION)
        upgraded = asyncio.run(focus_pause_schema(integration_database_url, account_id))
        command.downgrade(config, LABELING_KEY_REVISION)
        downgraded = asyncio.run(_no_pause_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")
        asyncio.run(delete_accounts_by_id(integration_database_url, account_id))

    assert upgraded["reported"] is False
    assert upgraded["pk"] == ["focus_session_id", "started_at"]
    assert upgraded["fks"] == [("focus_sessions", "CASCADE")]
    assert upgraded["checks"] == ["focus_session_pauses_time_order_check"]
    checks = upgraded["session_checks"]
    assert "pauses_reported" in checks["focus_sessions_pauses_after_completion_check"]
    assert "+ 2" in checks["focus_sessions_work_within_duration_check"]
    assert downgraded == {"table": False, "reported_column": False}


async def _no_pause_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_focus_pauses)
    finally:
        await engine.dispose()


ANALYTICS_TABLES = {
    "analytics_definitions",
    "analytics_daily_markers",
    "analytics_daily_stats",
}


async def analytics_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            tables = await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )
            sequence = await connection.scalar(
                text(
                    "SELECT data_type FROM information_schema.sequences"
                    " WHERE sequence_name = 'analytics_daily_marker_version_seq'"
                )
            )
            if "analytics_definitions" not in tables:
                return {"tables": tables & ANALYTICS_TABLES, "sequence": sequence}
            definition = (
                await connection.execute(
                    text("SELECT id, version FROM analytics_definitions")
                )
            ).all()
            index = await connection.scalar(
                text(
                    "SELECT indexdef FROM pg_indexes"
                    " WHERE indexname = 'analytics_daily_markers_claim_idx'"
                )
            )
            fks = await connection.run_sync(
                lambda sync: {
                    table: [
                        (fk["referred_table"], fk["options"].get("ondelete"))
                        for fk in inspect(sync).get_foreign_keys(table)
                    ]
                    for table in ("analytics_daily_markers", "analytics_daily_stats")
                }
            )
            return {
                "tables": tables & ANALYTICS_TABLES,
                "sequence": sequence,
                "definition": [tuple(row) for row in definition],
                "index": index,
                "fks": fks,
            }
    finally:
        await engine.dispose()


def test_analytics_migration_creates_tables_and_definition_row(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, FOCUS_PAUSE_REVISION)
        downgraded = asyncio.run(analytics_schema(integration_database_url))
        command.upgrade(config, ANALYTICS_REVISION)
        upgraded = asyncio.run(analytics_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded == {"tables": set(), "sequence": None}
    assert upgraded["tables"] == ANALYTICS_TABLES
    assert upgraded["sequence"] == "bigint"
    assert upgraded["definition"] == [(1, 1)]
    assert "(((kind)::text = 'definition'::text)), version" in upgraded["index"]
    assert "WHERE (attempts < 6)" in upgraded["index"]
    assert upgraded["fks"] == {
        "analytics_daily_markers": [("accounts", "CASCADE")],
        "analytics_daily_stats": [("accounts", "CASCADE")],
    }


async def delete_accounts_by_id(database_url: str, account_id: UUID) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM accounts WHERE id = :account_id"),
                {"account_id": account_id},
            )
    finally:
        await engine.dispose()


def _drift_key(operation: tuple[Any, ...]) -> tuple[str, ...]:
    if operation[0].startswith("modify_"):
        return (operation[0], operation[2], operation[3])
    return (operation[0], str(getattr(operation[1], "name", operation[1])))


async def metadata_drift(database_url: str) -> list[tuple[str, ...]]:
    # Same mapping functions as migrations/env.py.
    from mosemo.agent import bootstrap as agent_bootstrap
    from mosemo.agent.infrastructure import tables as agent_tables
    from mosemo.analytics import bootstrap as analytics_bootstrap
    from mosemo.analytics.infrastructure import tables as analytics_tables
    from mosemo.identity import bootstrap as identity_bootstrap
    from mosemo.identity.infrastructure import tables as identity_tables
    from mosemo.labeling import bootstrap as labeling_bootstrap
    from mosemo.labeling.infrastructure import tables as labeling_tables
    from mosemo.labels import bootstrap as labels_bootstrap
    from mosemo.labels.infrastructure import tables as labels_tables
    from mosemo.observation import bootstrap as observation_bootstrap
    from mosemo.observation.infrastructure import tables as observation_tables
    from mosemo.platform.database.persistence import ORM_METADATA
    from mosemo.retention import bootstrap as retention_bootstrap
    from mosemo.retention.infrastructure import tables as retention_tables

    identity_bootstrap.map_tables()
    labels_bootstrap.map_tables()
    observation_bootstrap.map_tables()
    labeling_bootstrap.map_tables()
    analytics_bootstrap.map_tables()
    agent_bootstrap.map_tables()
    retention_bootstrap.map_tables()
    assert {
        identity_tables.accounts,
        observation_tables.activity_records,
        labels_tables.labels,
        labeling_tables.activity_label_confirmations,
        labeling_tables.activity_label_proposals,
        identity_tables.devices,
        observation_tables.focus_sessions,
        analytics_tables.analytics_definitions,
        analytics_tables.analytics_daily_markers,
        analytics_tables.analytics_daily_stats,
        agent_tables.agent_conversations,
        agent_tables.agent_questions,
        agent_tables.agent_answer_records,
        retention_tables.account_purges,
    } <= set(ORM_METADATA.tables.values())

    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            diffs = await connection.run_sync(
                lambda sync: compare_metadata(
                    MigrationContext.configure(sync), ORM_METADATA
                )
            )
    finally:
        await engine.dispose()
    operations = [
        operation
        for diff in diffs
        for operation in (diff if isinstance(diff, list) else [diff])
    ]
    return sorted(_drift_key(operation) for operation in operations)


def test_head_schema_matches_shared_metadata_except_known_drift(
    integration_database_url: str,
) -> None:
    drift = asyncio.run(metadata_drift(integration_database_url))

    assert drift == ALLOWED_METADATA_DRIFT


# Foreign keys whose columns are not the leading columns of any valid,
# non-partial index (#343). Column order inside the leading columns is ignored.
UNINDEXED_FOREIGN_KEYS_QUERY = """
WITH fk AS (
  SELECT c.conname, c.conrelid, c.conkey
  FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
  WHERE c.contype = 'f' AND n.nspname = current_schema()
), idx AS (
  SELECT i.indrelid, (i.indkey::int2[])[0:i.indnkeyatts - 1] AS keys
  FROM pg_index i WHERE i.indisvalid AND i.indpred IS NULL
)
SELECT fk.conrelid::regclass::text AS child, fk.conname
FROM fk
WHERE NOT EXISTS (
  SELECT 1 FROM idx WHERE idx.indrelid = fk.conrelid
    AND (SELECT array_agg(k ORDER BY k) FROM unnest(idx.keys[1:cardinality(fk.conkey)]) k)
      = (SELECT array_agg(k ORDER BY k) FROM unnest(fk.conkey) k))
ORDER BY 1, 2
"""
FK_INDEXES = {
    ("activity_timeline_segments", "first_event_id"),
    ("activity_timeline_segments", "last_event_id"),
    ("activity_label_confirmations", "first_event_id"),
    ("activity_label_proposals", "first_event_id"),
    ("activity_label_confirmations", "label_id"),
    ("activity_label_proposals", "suggested_label_id"),
    ("focus_sessions", "device_id"),
    ("focus_sessions", "label_id"),
    ("activity_batch_receipts", "device_id"),
}
FK_INDEX_NAMES = {f"{table}_{column}_idx" for table, column in FK_INDEXES}
FK_INDEX_CONSTRAINTS = {
    (table, f"{table}_{column}_fkey") for table, column in FK_INDEXES
}


async def foreign_key_index_state(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            unindexed = (
                await connection.execute(text(UNINDEXED_FOREIGN_KEYS_QUERY))
            ).all()
            index_names = await connection.scalars(
                text(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
                )
            )
            return {
                "unindexed": [tuple(row) for row in unindexed],
                "index_names": set(index_names),
            }
    finally:
        await engine.dispose()


async def unindexed_foreign_keys_with_probe_table(
    database_url: str,
) -> list[tuple[str, str]]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.execute(
                    text(
                        "CREATE TABLE fk_index_probe ("
                        " id uuid PRIMARY KEY,"
                        " label_id uuid CONSTRAINT fk_index_probe_label_id_fkey"
                        " REFERENCES labels (id))"
                    )
                )
                rows = (
                    await connection.execute(text(UNINDEXED_FOREIGN_KEYS_QUERY))
                ).all()
            finally:
                await transaction.rollback()
            return [tuple(row) for row in rows]
    finally:
        await engine.dispose()


def test_every_foreign_key_has_an_index_led_by_its_columns(
    integration_database_url: str,
) -> None:
    state = asyncio.run(foreign_key_index_state(integration_database_url))

    assert state["unindexed"] == []
    assert FK_INDEX_NAMES <= state["index_names"]


def test_unindexed_foreign_key_query_reports_a_new_unindexed_foreign_key(
    integration_database_url: str,
) -> None:
    unindexed = asyncio.run(
        unindexed_foreign_keys_with_probe_table(integration_database_url)
    )

    assert unindexed == [("fk_index_probe", "fk_index_probe_label_id_fkey")]


def test_foreign_key_index_migration_downgrade_drops_the_nine_indexes(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, FK_INDEX_DOWN_REVISION)
        downgraded = asyncio.run(foreign_key_index_state(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert set(downgraded["unindexed"]) == FK_INDEX_CONSTRAINTS
    assert len(downgraded["unindexed"]) == len(FK_INDEX_CONSTRAINTS)
    assert FK_INDEX_NAMES.isdisjoint(downgraded["index_names"])


async def account_deletion_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            column = await connection.scalar(
                text(
                    "SELECT format('%s %s', data_type, is_nullable) "
                    "FROM information_schema.columns "
                    "WHERE table_name = 'accounts' AND column_name = 'deleted_at'"
                )
            )
            index = await connection.scalar(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE indexname = 'accounts_deleted_at_idx'"
                )
            )
            unique = await connection.scalar(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'accounts_provider_provider_subject_key'"
                )
            )
    finally:
        await engine.dispose()
    return {"column": column, "index": index, "unique": unique}


def test_account_deletion_migration_adds_column_and_partial_index(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, FK_INDEX_REVISION)
        downgraded = asyncio.run(account_deletion_schema(integration_database_url))
        command.upgrade(config, ACCOUNT_DELETION_REVISION)
        upgraded = asyncio.run(account_deletion_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded["column"] is None
    assert downgraded["index"] is None
    assert upgraded["column"] == "timestamp with time zone YES"
    assert upgraded["index"] == (
        "CREATE INDEX accounts_deleted_at_idx ON public.accounts "
        "USING btree (deleted_at) WHERE (deleted_at IS NOT NULL)"
    )
    assert upgraded["unique"] == downgraded["unique"]
    assert upgraded["unique"] == "UNIQUE (provider, provider_subject)"


async def account_purge_columns(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_name = 'account_purges' "
                        "ORDER BY ordinal_position"
                    )
                )
            ).all()
            constraints = (
                await connection.execute(
                    text(
                        "SELECT conname, contype::text FROM pg_constraint "
                        "WHERE conrelid = 'account_purges'::regclass "
                        "AND contype <> 'n'"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    return {
        "columns": [tuple(column) for column in columns],
        "constraints": [tuple(constraint) for constraint in constraints],
    }


def test_account_purge_migration_creates_the_purge_record_without_foreign_key(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, ACCOUNT_DELETION_REVISION)
        downgraded = asyncio.run(
            table_exists(integration_database_url, "account_purges")
        )
        command.upgrade(config, ACCOUNT_PURGE_REVISION)
        upgraded = asyncio.run(account_purge_columns(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded is False
    assert upgraded["columns"] == [
        ("account_id", "uuid", "NO"),
        ("requested_at", "timestamp with time zone", "NO"),
        ("started_at", "timestamp with time zone", "NO"),
        ("finished_at", "timestamp with time zone", "YES"),
    ]
    # Only the primary key: the row outlives the account row.
    assert upgraded["constraints"] == [("account_purges_pkey", "p")]


async def table_exists(database_url: str, table: str) -> bool:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return bool(
                await connection.scalar(
                    text("SELECT to_regclass(:table) IS NOT NULL"), {"table": table}
                )
            )
    finally:
        await engine.dispose()


AGENT_TABLES = ("agent_conversations", "agent_questions", "agent_answer_records")


async def agent_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT table_name, column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_name LIKE 'agent\\_%' "
                        "ORDER BY table_name, ordinal_position"
                    )
                )
            ).all()
            foreign_keys = (
                await connection.execute(
                    text(
                        "SELECT conrelid::regclass::text, confrelid::regclass::text, "
                        "pg_get_constraintdef(oid) LIKE '%ON DELETE CASCADE' "
                        "FROM pg_constraint WHERE contype = 'f' "
                        "AND conrelid::regclass::text LIKE 'agent\\_%' "
                        "ORDER BY 1, 2"
                    )
                )
            ).all()
            indexes = (
                await connection.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE tablename LIKE 'agent\\_%' AND indexname NOT LIKE '%_pkey'"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    tables: dict[str, list[tuple[str, str, str]]] = {}
    for table, column, data_type, nullable in columns:
        tables.setdefault(table, []).append((column, data_type, nullable))
    return {
        "tables": tables,
        "foreign_keys": [tuple(row) for row in foreign_keys],
        "indexes": {name: definition for name, definition in indexes},
    }


def test_agent_migration_creates_the_three_tables_and_drops_them(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, ACCOUNT_PURGE_REVISION)
        downgraded = [
            asyncio.run(table_exists(integration_database_url, table))
            for table in AGENT_TABLES
        ]
        command.upgrade(config, AGENT_REVISION)
        upgraded = asyncio.run(agent_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded == [False, False, False]
    assert upgraded["tables"] == {
        "agent_answer_records": [
            ("id", "uuid", "NO"),
            ("account_id", "uuid", "NO"),
            ("created_at", "timestamp with time zone", "NO"),
            ("outcome", "character varying", "NO"),
            ("model", "text", "YES"),
            ("prompt_version", "character varying", "YES"),
            ("input_tokens", "integer", "YES"),
            ("output_tokens", "integer", "YES"),
            ("cache_read_tokens", "integer", "YES"),
            ("duration_ms", "integer", "NO"),
            ("tool_calls", "integer", "NO"),
        ],
        "agent_conversations": [
            ("id", "uuid", "NO"),
            ("account_id", "uuid", "NO"),
            ("title", "text", "NO"),
            ("created_at", "timestamp with time zone", "NO"),
            ("last_asked_at", "timestamp with time zone", "YES"),
        ],
        "agent_questions": [
            ("account_id", "uuid", "NO"),
            ("id", "uuid", "NO"),
            ("conversation_id", "uuid", "NO"),
            ("previous_question_id", "uuid", "YES"),
            ("text", "text", "NO"),
            ("status", "character varying", "NO"),
            ("accepted_at", "timestamp with time zone", "NO"),
            ("answer_text", "text", "YES"),
            ("insufficient_evidence", "boolean", "YES"),
            ("evidence", "jsonb", "YES"),
            ("answered_at", "timestamp with time zone", "YES"),
        ],
    }
    # No foreign key on previous_question_id; every other one cascades.
    assert upgraded["foreign_keys"] == [
        ("agent_answer_records", "accounts", True),
        ("agent_conversations", "accounts", True),
        ("agent_questions", "accounts", True),
        ("agent_questions", "agent_conversations", True),
    ]
    assert upgraded["indexes"] == {
        "agent_conversations_account_id_last_asked_at_idx": (
            "CREATE INDEX agent_conversations_account_id_last_asked_at_idx "
            "ON public.agent_conversations USING btree (account_id, last_asked_at)"
        ),
        "agent_questions_pending_conversation_id_key": (
            "CREATE UNIQUE INDEX agent_questions_pending_conversation_id_key "
            "ON public.agent_questions USING btree (conversation_id) "
            "WHERE ((status)::text = 'pending'::text)"
        ),
        "agent_questions_conversation_id_accepted_at_idx": (
            "CREATE INDEX agent_questions_conversation_id_accepted_at_idx "
            "ON public.agent_questions USING btree (conversation_id, accepted_at)"
        ),
        "agent_answer_records_account_id_idx": (
            "CREATE INDEX agent_answer_records_account_id_idx "
            "ON public.agent_answer_records USING btree (account_id)"
        ),
    }


async def proposal_confidence_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            column = (
                await connection.execute(
                    text(
                        "SELECT data_type || ' ' || is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_name = 'activity_label_proposals' "
                        "AND column_name = 'confidence'"
                    )
                )
            ).scalar_one_or_none()
            check = (
                await connection.execute(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname = 'activity_label_proposals_confidence_check'"
                    )
                )
            ).scalar_one_or_none()
    finally:
        await engine.dispose()
    return {"column": column, "check": check}


def test_proposal_confidence_migration_adds_the_checked_column_and_drops_it(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, AGENT_REVISION)
        downgraded = asyncio.run(proposal_confidence_schema(integration_database_url))
        command.upgrade(config, CONFIDENCE_REVISION)
        upgraded = asyncio.run(proposal_confidence_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded == {"column": None, "check": None}
    assert upgraded["column"] == "double precision YES"
    assert upgraded["check"] == (
        "CHECK (((confidence IS NULL) OR "
        "((confidence >= (0)::double precision) "
        "AND (confidence <= (1)::double precision))))"
    )


async def confirmation_activity_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, data_type, character_maximum_length, "
                        "is_nullable FROM information_schema.columns "
                        "WHERE table_name = 'activity_label_confirmations' "
                        "AND column_name IN ('activity', 'place') "
                        "ORDER BY column_name"
                    )
                )
            ).all()
            index = (
                await connection.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes WHERE indexname = "
                        "'activity_label_confirmations_account_id_place_updated_at_idx'"
                    )
                )
            ).scalar_one_or_none()
    finally:
        await engine.dispose()
    return {"columns": [tuple(row) for row in columns], "index": index}


def test_confirmation_activity_migration_adds_columns_and_index_and_drops_them(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, CONFIDENCE_REVISION)
        downgraded = asyncio.run(confirmation_activity_schema(integration_database_url))
        command.upgrade(config, CONFIRMATION_ACTIVITY_REVISION)
        upgraded = asyncio.run(confirmation_activity_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded == {"columns": [], "index": None}
    assert upgraded["columns"] == [
        ("activity", "text", None, "YES"),
        ("place", "character varying", 256, "YES"),
    ]
    assert upgraded["index"] == (
        "CREATE INDEX activity_label_confirmations_account_id_place_updated_at_idx "
        "ON public.activity_label_confirmations "
        "USING btree (account_id, place, updated_at DESC)"
    )


async def insert_ready_proposals(database_url: str) -> dict[str, UUID]:
    """One ready proposal with a label and one unclassified, in a new account."""
    ids = {
        "account_id": uuid4(),
        "device_id": uuid4(),
        "label_id": uuid4(),
        "labeled_event": uuid4(),
        "unclassified_event": uuid4(),
        "labeled": uuid4(),
        "unclassified": uuid4(),
    }
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            for statement in (
                (
                    "INSERT INTO accounts (id, provider, provider_subject) "
                    "VALUES (:account_id, 'KAKAO', :subject)"
                ),
                (
                    "INSERT INTO devices (id, account_id, idempotency_key) "
                    "VALUES (:device_id, :account_id, :device_id)"
                ),
                (
                    "INSERT INTO labels (id, account_id, display_name) "
                    "VALUES (:label_id, :account_id, 'migration')"
                ),
                (
                    "INSERT INTO activity_records (event_id, device_id, sequence, "
                    "record_type, observed_at, timezone_id, utc_offset_minutes, "
                    "payload) VALUES (:labeled_event, :device_id, 1, "
                    "'activity_observation', '2026-11-01T00:00:00Z', 'UTC', 0, '{}'), "
                    "(:unclassified_event, :device_id, 2, 'activity_observation', "
                    "'2026-11-01T00:01:00Z', 'UTC', 0, '{}')"
                ),
                (
                    "INSERT INTO activity_label_proposals (id, account_id, "
                    "first_event_id, segment_version, status, suggested_label_id, "
                    "attempt_count, suggested_at) VALUES "
                    "(:labeled, :account_id, :labeled_event, 'v', 'ready', "
                    ":label_id, 1, '2026-11-01T00:05:00Z'), "
                    "(:unclassified, :account_id, :unclassified_event, 'v', "
                    "'ready', NULL, 1, '2026-11-01T00:05:00Z')"
                ),
            ):
                await connection.execute(
                    text(statement), {**ids, "subject": f"migration-{uuid4()}"}
                )
    finally:
        await engine.dispose()
    return ids


async def proposal_personalization_values(
    database_url: str, ids: dict[str, UUID]
) -> dict[UUID, tuple[Any, ...]]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT id, strength, threshold, basis "
                        "FROM activity_label_proposals WHERE account_id = :account_id"
                    ),
                    ids,
                )
            ).all()
    finally:
        await engine.dispose()
    return {row.id: tuple(row)[1:] for row in rows}


async def threshold_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT table_name, column_name, data_type, "
                        "character_maximum_length, is_nullable "
                        "FROM information_schema.columns WHERE "
                        "(table_name = 'activity_label_proposals' AND column_name "
                        "IN ('threshold', 'strength', 'basis')) "
                        "OR table_name = 'label_suggestion_thresholds' "
                        "ORDER BY table_name, column_name"
                    )
                )
            ).all()
            checks = (
                await connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname IN ("
                        "'activity_label_proposals_strength_check', "
                        "'label_suggestion_thresholds_value_check', "
                        "'label_suggestion_thresholds_account_id_fkey') "
                        "ORDER BY conname"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    return {
        "columns": [tuple(row) for row in columns],
        "checks": [tuple(row) for row in checks],
    }


def test_threshold_migration_marks_labeled_ready_proposals_strong_and_drops_back(
    integration_database_url: str,
) -> None:
    """AC-2015: ready rows with a label become strong; unclassified stays NULL."""
    config = alembic_config(integration_database_url)
    command.downgrade(config, CONFIRMATION_ACTIVITY_REVISION)
    try:
        downgraded = asyncio.run(threshold_schema(integration_database_url))
        ids = asyncio.run(insert_ready_proposals(integration_database_url))
        command.upgrade(config, THRESHOLD_REVISION)
        upgraded = asyncio.run(threshold_schema(integration_database_url))
        values = asyncio.run(
            proposal_personalization_values(integration_database_url, ids)
        )
        asyncio.run(delete_accounts_by_id(integration_database_url, ids["account_id"]))
    finally:
        command.upgrade(config, "head")

    assert downgraded == {"columns": [], "checks": []}
    assert values == {
        ids["labeled"]: ("strong", None, None),
        ids["unclassified"]: (None, None, None),
    }
    assert upgraded["columns"] == [
        ("activity_label_proposals", "basis", "character varying", 16, "YES"),
        ("activity_label_proposals", "strength", "character varying", 8, "YES"),
        ("activity_label_proposals", "threshold", "double precision", None, "YES"),
        ("label_suggestion_thresholds", "account_id", "uuid", None, "NO"),
        (
            "label_suggestion_thresholds",
            "created_at",
            "timestamp with time zone",
            None,
            "NO",
        ),
        (
            "label_suggestion_thresholds",
            "evaluated_at",
            "timestamp with time zone",
            None,
            "NO",
        ),
        (
            "label_suggestion_thresholds",
            "updated_at",
            "timestamp with time zone",
            None,
            "NO",
        ),
        ("label_suggestion_thresholds", "value", "double precision", None, "NO"),
    ]
    assert upgraded["checks"] == [
        (
            "activity_label_proposals_strength_check",
            "CHECK (((strength IS NULL) OR (suggested_label_id IS NOT NULL)))",
        ),
        (
            "label_suggestion_thresholds_account_id_fkey",
            "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE",
        ),
        (
            "label_suggestion_thresholds_value_check",
            (
                "CHECK (((value >= (0.50)::double precision) "
                "AND (value <= (0.99)::double precision)))"
            ),
        ),
    ]


async def embedding_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            extensions = (
                await connection.execute(
                    text(
                        "SELECT extname FROM pg_extension "
                        "WHERE extname IN ('vector', 'pg_trgm') ORDER BY extname"
                    )
                )
            ).scalars()
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, format_type(atttypid, atttypmod), "
                        "attnotnull FROM information_schema.columns "
                        "JOIN pg_attribute ON attrelid = "
                        "'public.label_activity_embeddings'::regclass "
                        "AND attname = column_name "
                        "WHERE table_name = 'label_activity_embeddings' "
                        "ORDER BY ordinal_position"
                    )
                )
                if await connection.scalar(
                    text("SELECT to_regclass('public.label_activity_embeddings')")
                )
                else None
            )
            indexes = (
                await connection.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE tablename = 'label_activity_embeddings' "
                        "ORDER BY indexname"
                    )
                )
            ).scalars()
            constraints = (
                await connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = to_regclass('public.label_activity_embeddings')"
                        " AND contype = 'f'"
                    )
                )
            ).all()
            return {
                "extensions": list(extensions),
                "columns": [] if columns is None else [tuple(row) for row in columns],
                "indexes": list(indexes),
                "foreign_keys": [tuple(row) for row in constraints],
            }
    finally:
        await engine.dispose()


def test_embedding_migration_adds_extensions_and_table_and_drops_only_the_table(
    integration_database_url: str,
) -> None:
    """AC-4: the extensions stay after the downgrade drops the table."""
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, THRESHOLD_REVISION)
        downgraded = asyncio.run(embedding_schema(integration_database_url))
        command.upgrade(config, EMBEDDING_REVISION)
        upgraded = asyncio.run(embedding_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert downgraded == {
        "extensions": ["pg_trgm", "vector"],
        "columns": [],
        "indexes": [],
        "foreign_keys": [],
    }
    assert upgraded == {
        "extensions": ["pg_trgm", "vector"],
        "columns": [
            ("id", "uuid", True),
            ("account_id", "uuid", True),
            ("activity", "text", True),
            ("embedding", "vector(768)", True),
            ("model", "character varying(64)", True),
            ("created_at", "timestamp with time zone", True),
        ],
        "indexes": [
            (
                "CREATE UNIQUE INDEX "
                "label_activity_embeddings_account_id_activity_md5_key "
                "ON public.label_activity_embeddings "
                "USING btree (account_id, md5(activity))"
            ),
            (
                "CREATE UNIQUE INDEX label_activity_embeddings_pkey "
                "ON public.label_activity_embeddings USING btree (id)"
            ),
        ],
        "foreign_keys": [
            (
                "label_activity_embeddings_account_id_fkey",
                "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE",
            )
        ],
    }


async def insert_agent_questions(database_url: str) -> dict[str, UUID]:
    """An answered and a pending question with an answered record, before #503."""
    ids = {
        "account_id": uuid4(),
        "conversation_id": uuid4(),
        "answered": uuid4(),
        "pending": uuid4(),
        "record": uuid4(),
    }
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            for statement in (
                (
                    "INSERT INTO accounts (id, provider, provider_subject) "
                    "VALUES (:account_id, 'KAKAO', :subject)"
                ),
                (
                    "INSERT INTO agent_conversations "
                    "(id, account_id, title, created_at, last_asked_at) VALUES "
                    "(:conversation_id, :account_id, 't', '2026-11-01T00:00:00Z', "
                    "'2026-11-01T00:00:00Z')"
                ),
                (
                    "INSERT INTO agent_questions (account_id, id, conversation_id, "
                    "text, status, accepted_at, answer_text, insufficient_evidence, "
                    "evidence, answered_at) VALUES "
                    "(:account_id, :answered, :conversation_id, 'q', 'answered', "
                    "'2026-11-01T00:00:00Z', 'a', false, '[]', '2026-11-01T00:00:05Z'), "
                    "(:account_id, :pending, :conversation_id, 'q', 'pending', "
                    "'2026-11-01T00:01:00Z', NULL, NULL, NULL, NULL)"
                ),
                (
                    "INSERT INTO agent_answer_records "
                    "(id, account_id, created_at, outcome, duration_ms, tool_calls) "
                    "VALUES (:record, :account_id, '2026-11-01T00:00:05Z', "
                    "'answered', 0, 0)"
                ),
            ):
                await connection.execute(
                    text(statement), {**ids, "subject": f"migration-{uuid4()}"}
                )
    finally:
        await engine.dispose()
    return ids


async def insert_stopped_record(database_url: str, account_id: UUID) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO agent_answer_records "
                    "(id, account_id, created_at, outcome, duration_ms, tool_calls) "
                    "VALUES (:id, :account_id, '2026-11-01T00:02:00Z', "
                    "'stopped', 0, 0)"
                ),
                {"id": uuid4(), "account_id": account_id},
            )
    finally:
        await engine.dispose()


async def answer_stop_state(database_url: str, account_id: UUID) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_name = 'agent_questions' "
                        "AND column_name IN ('stopped', 'stop_requested_at') "
                        "ORDER BY column_name"
                    )
                )
            ).all()
            checks = (
                await connection.execute(
                    text(
                        "SELECT conname FROM pg_constraint WHERE conname IN ("
                        "'agent_questions_answer_check', "
                        "'agent_questions_stop_requested_check', "
                        "'agent_answer_records_outcome_check') ORDER BY conname"
                    )
                )
            ).scalars()
            stopped = (
                await connection.execute(
                    text(
                        "SELECT status, stopped FROM agent_questions "
                        "WHERE account_id = :account_id ORDER BY status"
                    )
                    if columns
                    else text(
                        "SELECT status, NULL FROM agent_questions "
                        "WHERE account_id = :account_id ORDER BY status"
                    ),
                    {"account_id": account_id},
                )
            ).all()
            outcomes = (
                await connection.execute(
                    text(
                        "SELECT outcome FROM agent_answer_records "
                        "WHERE account_id = :account_id ORDER BY outcome"
                    ),
                    {"account_id": account_id},
                )
            ).scalars()
            return {
                "columns": [tuple(row) for row in columns],
                "checks": list(checks),
                "stopped": [tuple(row) for row in stopped],
                "outcomes": list(outcomes),
            }
    finally:
        await engine.dispose()


def test_answer_stop_migration_fills_answered_rows_and_drops_stopped_records(
    integration_database_url: str,
) -> None:
    """TC-16: answered rows become not stopped; the downgrade deletes stopped
    records and the two columns."""
    config = alembic_config(integration_database_url)
    command.downgrade(config, EMBEDDING_REVISION)
    try:
        ids = asyncio.run(insert_agent_questions(integration_database_url))
        account_id = ids["account_id"]
        command.upgrade(config, ANSWER_STOP_REVISION)
        asyncio.run(insert_stopped_record(integration_database_url, account_id))
        upgraded = asyncio.run(answer_stop_state(integration_database_url, account_id))
        command.downgrade(config, EMBEDDING_REVISION)
        downgraded = asyncio.run(
            answer_stop_state(integration_database_url, account_id)
        )
        asyncio.run(delete_accounts_by_id(integration_database_url, account_id))
    finally:
        command.upgrade(config, "head")

    assert upgraded == {
        "columns": [
            ("stop_requested_at", "timestamp with time zone", "YES"),
            ("stopped", "boolean", "YES"),
        ],
        "checks": [
            "agent_answer_records_outcome_check",
            "agent_questions_answer_check",
            "agent_questions_stop_requested_check",
        ],
        "stopped": [("answered", False), ("pending", None)],
        "outcomes": ["answered", "stopped"],
    }
    assert downgraded == {
        "columns": [],
        "checks": [
            "agent_answer_records_outcome_check",
            "agent_questions_answer_check",
        ],
        "stopped": [("answered", None), ("pending", None)],
        "outcomes": ["answered"],
    }


async def native_auth_codes_schema(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, data_type, is_nullable, "
                        "character_maximum_length, column_default "
                        "FROM information_schema.columns "
                        "WHERE table_name = 'native_auth_codes' "
                        "ORDER BY ordinal_position"
                    )
                )
            ).all()
            constraints = (
                await connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = to_regclass('native_auth_codes') "
                        "AND contype <> 'n' ORDER BY conname"
                    )
                )
            ).all()
            indexes = (
                await connection.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE tablename = 'native_auth_codes' ORDER BY indexname"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    return {
        "columns": [tuple(column) for column in columns],
        "constraints": [tuple(constraint) for constraint in constraints],
        "indexes": [index for (index,) in indexes],
    }


def test_auth_code_drop_migration_drops_the_table_and_downgrade_recreates_it(
    integration_database_url: str,
) -> None:
    """AC-8: the table is gone at head; the downgrade recreates it unchanged."""
    config = alembic_config(integration_database_url)
    try:
        command.downgrade(config, ANSWER_STOP_REVISION)
        before = asyncio.run(native_auth_codes_schema(integration_database_url))
        command.upgrade(config, DROP_AUTH_CODES_REVISION)
        dropped = asyncio.run(native_auth_codes_schema(integration_database_url))
        command.downgrade(config, ANSWER_STOP_REVISION)
        recreated = asyncio.run(native_auth_codes_schema(integration_database_url))
    finally:
        command.upgrade(config, "head")

    assert dropped == {"columns": [], "constraints": [], "indexes": []}
    assert recreated == before
    assert [name for name, *_ in before["columns"]] == [
        "code_digest",
        "account_id",
        "code_challenge",
        "expires_at",
        "created_at",
    ]
    assert [name for name, _ in before["constraints"]] == [
        "native_auth_codes_account_id_fkey",
        "native_auth_codes_pkey",
    ]


async def insert_segments_without_sort_values(database_url: str) -> dict[str, Any]:
    """Two devices observing at the same time, as the previous revision stored it.

    Event ids run against the device order, so only the devices and sequences
    give the segment order.
    """
    account_id = uuid4()
    low, high = sorted((uuid4(), uuid4()))
    later_event, middle_event, earlier_event = sorted((uuid4(), uuid4(), uuid4()))
    records = [
        (earlier_event, low, 7),
        (middle_event, low, 8),
        (later_event, high, 3),
    ]
    at = datetime(2026, 9, 14, tzinfo=UTC)
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO accounts (id, provider, provider_subject) "
                    "VALUES (:id, 'KAKAO', :subject)"
                ),
                {"id": account_id, "subject": f"migration-{account_id}"},
            )
            for device_id in (low, high):
                await connection.execute(
                    text(
                        "INSERT INTO devices (id, account_id, idempotency_key) "
                        "VALUES (:id, :account_id, :id)"
                    ),
                    {"id": device_id, "account_id": account_id},
                )
            for event_id, device_id, sequence in records:
                values = {
                    "event_id": event_id,
                    "device_id": device_id,
                    "sequence": sequence,
                    "account_id": account_id,
                    "segment_id": uuid4(),
                    "at": at,
                }
                await connection.execute(
                    text(
                        "INSERT INTO activity_records (event_id, device_id, sequence, "
                        "record_type, observed_at, timezone_id, utc_offset_minutes, "
                        "payload) VALUES (:event_id, :device_id, :sequence, "
                        "'collection_state_changed', :at, 'Asia/Seoul', 540, '{}')"
                    ),
                    values,
                )
                await connection.execute(
                    text(
                        "INSERT INTO activity_timeline_segments (id, account_id, "
                        "segment_type, started_at, ended_at, first_event_id, reason) "
                        "VALUES (:segment_id, :account_id, 'capture_gap', :at, :at, "
                        ":event_id, 'user_paused')"
                    ),
                    values,
                )
    finally:
        await engine.dispose()
    return {"account_id": account_id, "records": records}


async def segment_sort_state(database_url: str, account_id: UUID) -> dict[str, Any]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_name = 'activity_timeline_segments' "
                        "AND column_name IN ('first_device_id', 'first_sequence') "
                        "ORDER BY column_name"
                    )
                )
            ).all()
            segment_count = await connection.scalar(
                text(
                    "SELECT count(*) FROM activity_timeline_segments "
                    "WHERE account_id = :account_id"
                ),
                {"account_id": account_id},
            )
            ordered: list[tuple[Any, ...]] = []
            if columns:
                rows = await connection.execute(
                    text(
                        "SELECT first_event_id, first_device_id, first_sequence "
                        "FROM activity_timeline_segments "
                        "WHERE account_id = :account_id ORDER BY started_at, "
                        "first_device_id, first_sequence, first_event_id"
                    ),
                    {"account_id": account_id},
                )
                ordered = [tuple(row) for row in rows]
    finally:
        await engine.dispose()
    return {
        "columns": [tuple(column) for column in columns],
        "segments": segment_count,
        "ordered": ordered,
    }


def test_segment_sort_migration_fills_existing_rows_and_drops_the_columns(
    integration_database_url: str,
) -> None:
    config = alembic_config(integration_database_url)
    command.downgrade(config, DROP_AUTH_CODES_REVISION)
    try:
        inserted = asyncio.run(
            insert_segments_without_sort_values(integration_database_url)
        )
        account_id = inserted["account_id"]
        command.upgrade(config, SEGMENT_SORT_REVISION)
        upgraded = asyncio.run(segment_sort_state(integration_database_url, account_id))
        command.downgrade(config, DROP_AUTH_CODES_REVISION)
        downgraded = asyncio.run(
            segment_sort_state(integration_database_url, account_id)
        )
        command.upgrade(config, SEGMENT_SORT_REVISION)
        upgraded_again = asyncio.run(
            segment_sort_state(integration_database_url, account_id)
        )
        asyncio.run(delete_accounts_by_id(integration_database_url, account_id))
    finally:
        command.upgrade(config, "head")

    assert upgraded == {
        "columns": [
            ("first_device_id", "uuid", "NO"),
            ("first_sequence", "bigint", "NO"),
        ],
        "segments": 3,
        "ordered": inserted["records"],
    }
    assert downgraded == {"columns": [], "segments": 3, "ordered": []}
    assert upgraded_again == upgraded
