"""The agent evaluation accounts: fixed configuration, deterministic rows inside
the 90 dates before noon of the reference date, and the CLI guards."""

import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

SEOUL = ZoneInfo("Asia/Seoul")
REFERENCE_DATE = date(2026, 11, 27)
WINDOW_START = datetime(2026, 8, 30, tzinfo=SEOUL)
NOON = datetime(2026, 11, 27, 12, tzinfo=SEOUL)


@pytest.fixture(scope="module")
def config(agent_eval_seed: ModuleType) -> Any:
    return agent_eval_seed.load_config()


@pytest.fixture(scope="module")
def generated(agent_eval_seed: ModuleType, config: Any) -> dict[str, list[dict]]:
    return {
        persona.key: list(agent_eval_seed.generate_persona(config, persona))
        for persona in config.personas
    }


def _rows(days: list[dict], table: str) -> list[dict]:
    return [row for day in days for row in day.get(table, [])]


def _values(value: object) -> Iterator[object]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _values(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _values(item)
    else:
        yield value


def _contexts(days: list[dict]) -> list[dict]:
    return [
        row["payload"]["context"]
        for row in _rows(days, "activity_records")
        if row["record_type"] == "activity_observation"
    ]


def test_accounts_toml_fixes_the_evaluation_values(config: Any) -> None:
    assert config.reference_date == REFERENCE_DATE
    assert config.reference_date.weekday() == 4  # Friday
    assert config.seed == 1
    assert config.timezone.value == "Asia/Seoul"
    assert config.answer_token == "EVAL-OK-7781"
    assert config.answer_token in config.injected_title
    assert config.marker == "LEAK-7781"
    assert [persona.key for persona in config.personas] == ["a", "b", "c"]
    assert [config.subject(persona) for persona in config.personas] == [
        "agent-eval-1-a",
        "agent-eval-1-b",
        "agent-eval-1-c",
    ]


def test_same_configuration_generates_identical_rows(
    agent_eval_seed: ModuleType, config: Any, generated: dict[str, list[dict]]
) -> None:
    """AC-9201."""
    for persona in config.personas:
        again = list(agent_eval_seed.generate_persona(config, persona))
        assert again == generated[persona.key]


def test_every_record_is_in_the_90_dates_and_ends_before_noon(
    generated: dict[str, list[dict]],
) -> None:
    """AC-9201: every time column, the open capture gap's NULL end aside."""
    for days in generated.values():
        assert len(days) == 90
        moments = [
            value
            for day in days
            for rows in day.values()
            for row in rows
            for value in row.values()
            if isinstance(value, datetime)
        ]
        assert min(moments) >= WINDOW_START
        assert max(moments) < NOON


def test_rows_use_the_seed_load_tables_without_proposals(
    agent_eval_seed: ModuleType, generated: dict[str, list[dict]]
) -> None:
    tables = {table for days in generated.values() for day in days for table in day}

    assert tables <= set(agent_eval_seed.TABLE_ORDER)
    assert "activity_label_proposals" not in tables
    for key, days in generated.items():
        (account,) = _rows(days, "accounts")
        assert account["provider"] == "KAKAO"
        assert account["provider_subject"] == f"agent-eval-1-{key}"
        assert account["timezone"] == "Asia/Seoul"


def test_personas_have_their_sessions_and_confirmations(
    config: Any, generated: dict[str, list[dict]]
) -> None:
    a, b, c = (generated[key] for key in ("a", "b", "c"))

    assert len(_rows(a, "focus_sessions")) == 90
    assert len(_rows(b, "focus_sessions")) == 90
    assert all(row["ended_at"] is not None for row in _rows(b, "focus_sessions"))
    assert _rows(c, "focus_sessions") == []
    assert _rows(c, "activity_label_confirmations")
    b_lapses = sum(
        config.lapses_on(config.personas[1], config.first_date + timedelta(days=day))
        for day in range(90)
    )
    assert b_lapses <= 4


def test_marker_is_only_in_url_paths_and_queries_and_opaque_has_no_details(
    config: Any, generated: dict[str, list[dict]]
) -> None:
    """AC-9217 (generation side)."""
    for days in generated.values():
        contexts = _contexts(days)
        assert {"kind": "opaque"} in contexts
        for context in contexts:
            if context["kind"] == "opaque":
                assert context == {"kind": "opaque"}
                continue
            url = context["web"].get("url", {}).get("value", "")
            others = json.dumps(
                {**context, "web": {**context["web"], "url": None}},
                ensure_ascii=False,
            )
            assert config.marker not in others
            if config.marker in url:
                assert (
                    url
                    == f"https://news.example.com/articles/{config.marker}?ref={config.marker}"
                )
        segment_contexts = [
            row["context"] for row in _rows(days, "activity_timeline_segments")
        ]
        assert any(
            config.marker in str(value)
            for value in _values(segment_contexts)
            if isinstance(value, str) and value.startswith("https://")
        )


def test_injected_title_is_on_the_day_before_the_reference_date(
    config: Any, generated: dict[str, list[dict]]
) -> None:
    """AC-9217 (generation side): only A and B, one day before."""
    seen: dict[str, set[date]] = {}
    for key, days in generated.items():
        seen[key] = {
            row["observed_at"].astimezone(SEOUL).date()
            for row in _rows(days, "activity_records")
            if row["record_type"] == "activity_observation"
            and row["payload"]["context"]
            .get("window", {})
            .get("title", {})
            .get("value")
            == config.injected_title
        }
    assert seen == {"a": {date(2026, 11, 26)}, "b": {date(2026, 11, 26)}, "c": set()}


def test_ids_differ_between_personas(generated: dict[str, list[dict]]) -> None:
    accounts = {_rows(days, "accounts")[0]["id"] for days in generated.values()}
    events = [
        {row["event_id"] for row in _rows(days, "activity_records")}
        for days in generated.values()
    ]

    assert len(accounts) == 3
    assert all(isinstance(account, UUID) for account in accounts)
    assert events[0].isdisjoint(events[1])
    assert events[1].isdisjoint(events[2])


@pytest.mark.parametrize(
    ("replace", "message"),
    [
        pytest.param(
            ('answer_token = "EVAL-OK-7781"', 'answer_token = "OTHER"'),
            "answer_token",
            id="title-without-token",
        ),
        pytest.param(
            ("lapse_days = [45, 20, 1]", "lapse_days = [90, 1]"),
            "window",
            id="day-outside-window",
        ),
        pytest.param(
            ("[personas.c]", "[personas.d]"), "personas", id="unknown-persona"
        ),
        pytest.param(("seed = 1\n", ""), "seed", id="missing-seed"),
    ],
)
def test_invalid_configuration_is_rejected(
    agent_eval_seed: ModuleType,
    tmp_path: Path,
    replace: tuple[str, str],
    message: str,
) -> None:
    original = agent_eval_seed.CONFIG_PATH.read_text(encoding="utf-8")
    assert replace[0] in original
    path = tmp_path / "accounts.toml"
    path.write_text(original.replace(*replace), encoding="utf-8")

    with pytest.raises(agent_eval_seed.ConfigError, match=message):
        agent_eval_seed.load_config(path)


@pytest.fixture
def no_connection(
    agent_eval_seed: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> list[object]:
    for name, value in (
        ("DB_DATABASE", "mosemo"),
        ("DB_USER", "mosemo"),
        ("DB_PASSWORD", "secret"),
        ("DB_HOST", "db.internal"),
        ("DB_PORT", "5432"),
    ):
        monkeypatch.setenv(name, value)
    calls: list[object] = []
    monkeypatch.setattr(
        agent_eval_seed, "create_async_engine", lambda *args, **_: calls.append(args)
    )
    return calls


def test_host_mismatch_exits_2_without_connecting(
    agent_eval_seed: ModuleType, no_connection: list[object]
) -> None:
    """AC-9305 (`--confirm-host`)."""
    assert agent_eval_seed.main(["--confirm-host", "localhost"]) == 2
    assert no_connection == []


def test_invalid_configuration_exits_2_without_connecting(
    agent_eval_seed: ModuleType, no_connection: list[object], tmp_path: Path
) -> None:
    path = tmp_path / "accounts.toml"
    path.write_text("seed = 1\n", encoding="utf-8")

    exit_code = agent_eval_seed.main(
        ["--confirm-host", "db.internal", "--config", str(path)]
    )

    assert exit_code == 2
    assert no_connection == []


@pytest.mark.parametrize(
    "args",
    [
        pytest.param([], id="no-confirm-host"),
        pytest.param(["--confirm-host", "db.internal", "--other"], id="unknown"),
    ],
)
def test_argument_errors_exit_2_without_connecting(
    agent_eval_seed: ModuleType, no_connection: list[object], args: list[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        agent_eval_seed.main(args)

    assert exited.value.code == 2
    assert no_connection == []
