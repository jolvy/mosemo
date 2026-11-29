"""`python -m mosemo.entrypoints.consumer replay-skipped` through its boundary."""

import json
import os
import sys
from unittest.mock import AsyncMock

import pytest

from mosemo.entrypoints.consumer.__main__ import main
from mosemo.entrypoints.consumer.config import get_consumer_config
from mosemo.platform.database.config import get_database_settings
from mosemo.platform.messaging.transfer import RecordTransferError

TRANSFER = "mosemo.entrypoints.consumer.replay.transfer_records"
SECRET = "private-batch-contents"


@pytest.fixture(autouse=True)
def replay_environment(monkeypatch: pytest.MonkeyPatch):
    for name in list(os.environ):
        if name.startswith(("DB_", "BATCH_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("BATCH_BOOTSTRAP_SERVERS", "kafka.test:9092")
    monkeypatch.setenv("BATCH_TOPIC", "test.batches")
    monkeypatch.setenv("BATCH_SKIPPED_TOPIC", "test.batches.skipped")
    monkeypatch.setattr(
        sys, "argv", ["python -m mosemo.entrypoints.consumer", "replay-skipped"]
    )
    for getter in (get_database_settings, get_consumer_config):
        getter.cache_clear()
    yield
    for getter in (get_database_settings, get_consumer_config):
        getter.cache_clear()


def replay(monkeypatch: pytest.MonkeyPatch, transfer: AsyncMock) -> int | str | None:
    monkeypatch.setattr(TRANSFER, transfer)
    with pytest.raises(SystemExit) as exit_info:
        main()
    return exit_info.value.code


def log_lines(output: str) -> list[dict]:
    return [json.loads(line) for line in output.splitlines()]


def test_replay_moves_the_skipped_topic_without_database_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    transfer = AsyncMock(return_value=2)

    assert replay(monkeypatch, transfer) == 0

    transfer.assert_awaited_once_with(
        "kafka.test:9092", source="test.batches.skipped", target="test.batches"
    )
    output = capsys.readouterr()
    [log] = log_lines(output.out)
    assert log["level"] == "INFO"
    assert log["event"] == "skipped batches replayed"
    assert (log["operation"], log["outcome"], log["replayed"]) == (
        "skipped_batch_replay",
        "succeeded",
        2,
    )
    assert output.err == ""


def test_failed_transfer_exits_nonzero_without_message_contents(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    error = RecordTransferError("record_transfer_failed")
    error.__cause__ = ValueError(SECRET)
    transfer = AsyncMock(side_effect=error)

    code = replay(monkeypatch, transfer)

    assert code not in (0, None)
    output = capsys.readouterr()
    [log] = log_lines(output.out)
    assert log["level"] == "ERROR"
    assert log["event"] == "skipped batch replay failed"
    assert (log["operation"], log["outcome"]) == ("skipped_batch_replay", "failed")
    assert "replayed" not in log
    assert SECRET not in output.out + output.err


def test_replay_is_rejected_when_batch_delivery_is_disabled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("BATCH_ENABLED", "false")
    transfer = AsyncMock(return_value=0)

    assert replay(monkeypatch, transfer) == "Activity Consumer failed"

    transfer.assert_not_awaited()
    assert capsys.readouterr().out == ""
