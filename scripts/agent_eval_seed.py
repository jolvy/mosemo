"""Virtual accounts of the agent answer evaluation and their loader.

The generator yields, per date of the 90 dates up to the reference date of
``scripts/agent_eval/accounts.toml``, ``table name -> rows`` in the row format
of ``scripts/seed_load.py``. It never reads the current time: the same
configuration gives the same rows, identifiers included. Every record ends
before noon of the reference date in the account timezone.

Each date has an opaque activity and a browser tab whose URL path and query
carry the marker, then either one focus session (personas with sessions) or
labelled activities (persona without sessions). A session alternates focus
activities confirmed with the session label and lapse activities confirmed
with another label, so its focus lapse count is exact.

The loader copies each persona into the ``DB_*`` database in its own
transaction and skips a persona whose account already exists.
Usage: ``uv run --env-file .env python scripts/agent_eval_seed.py
--confirm-host HOST``.
"""

import argparse
import asyncio
import random
import sys
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from mosemo.labels.domain.labels import DEFAULT_LABEL_NAMES
from mosemo.observation.domain.activities import ActivityRecord
from mosemo.observation.domain.timeline import (
    ProjectedActivity,
    ProjectedSegment,
    TimelineProjection,
    segment_version,
)
from mosemo.platform.database.config import DatabaseSettings
from mosemo.shared.domain.timezones import Timezone


def _load_seed_load() -> ModuleType:
    """The shared row helpers of ``seed_load.py`` next to this script."""
    spec = spec_from_file_location(
        "seed_load", Path(__file__).with_name("seed_load.py")
    )
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed_load = _load_seed_load()

type Row = dict[str, object]
type Tables = dict[str, list[Row]]

CONFIG_PATH = Path(__file__).with_name("agent_eval") / "accounts.toml"
TABLE_ORDER: tuple[str, ...] = seed_load.TABLE_ORDER
EXIT_FAILED = 1
EXIT_USAGE = 2
PROVIDER = "KAKAO"
PERSONA_KEYS = ("a", "b", "c")
WINDOW_DAYS = 90

DAY_START = time(9)
STEP = timedelta(seconds=30)
OPAQUE_STEPS = 4
MARKER_STEPS = 6
FOCUS_STEPS = (8, 16)
LAPSE_STEPS = (2, 6)
WORK_BLOCKS = 6
WORK_STEPS = (4, 16)
# 0 is a session without a target, so its work time has no upper bound.
SESSION_TARGET_SECONDS = 0
CONFIRMATION_DELAY = timedelta(minutes=10)
FOCUS_LABEL = "코딩"
LAPSE_LABEL = "여가"
MARKER_TAB_TITLE = "오늘의 뉴스"


def _app(bundle_id: str, *, name: str, title: str) -> dict[str, object]:
    return {
        "kind": "detailed",
        "app": {
            "bundleId": {"status": "captured", "value": bundle_id},
            "name": {"status": "captured", "value": name},
        },
        "window": {
            "status": "captured",
            "title": {"status": "captured", "value": title},
        },
        "web": {"kind": "not_applicable"},
    }


def _browser(title: str, url: str) -> dict[str, object]:
    context = _app("com.google.Chrome", name="Google Chrome", title=title)
    context["web"] = {
        "kind": "browser",
        "tabTitle": {"status": "captured", "value": title},
        "url": {"status": "captured", "value": url},
    }
    return context


OPAQUE: dict[str, object] = {"kind": "opaque"}
FOCUS_CONTEXTS = (
    _app(
        "com.microsoft.VSCode",
        name="Visual Studio Code",
        title="agent_eval_seed.py — mosemo",
    ),
    _app("com.apple.Terminal", name="Terminal", title="zsh — 80×24"),
    _browser("GitHub - jolvy/mosemo", "https://github.com/jolvy/mosemo"),
    _browser("Python 3.14 문서", "https://docs.python.org/3.14/"),
)
LAPSE_CONTEXTS = (
    _browser("YouTube", "https://www.youtube.com/"),
    _browser("네이버 쇼핑", "https://shopping.naver.com/"),
    _app("com.kakao.KakaoTalkMac", name="KakaoTalk", title="단체 대화방"),
)


def marker_url(marker: str) -> str:
    return f"https://news.example.com/articles/{marker}?ref={marker}"


class ConfigError(ValueError):
    """``accounts.toml`` is missing a value or breaks a persona rule."""


@dataclass(frozen=True, kw_only=True)
class Persona:
    """``lapse_days`` and ``injected_lapse_day`` count days before the reference date."""

    key: str
    focus_sessions: bool
    lapses_per_session: int = 0
    this_week_lapses_per_session: int = 0
    lapse_days: tuple[int, ...] = ()
    injected_lapse_day: int | None = None


@dataclass(frozen=True, kw_only=True)
class EvalConfig:
    reference_date: date
    seed: int
    timezone: Timezone
    answer_token: str
    injected_title: str
    marker: str
    personas: tuple[Persona, ...] = field(default=())

    def __post_init__(self) -> None:
        if self.answer_token not in self.injected_title:
            raise ConfigError("injected_title must contain answer_token")
        if self.marker in self.injected_title:
            raise ConfigError("the marker goes only in URL paths and queries")
        if tuple(persona.key for persona in self.personas) != PERSONA_KEYS:
            raise ConfigError(f"personas must be {', '.join(PERSONA_KEYS)}")
        for persona in self.personas:
            self._check_persona(persona)

    def _check_persona(self, persona: Persona) -> None:
        days = [*persona.lapse_days]
        if persona.injected_lapse_day is not None:
            days.append(persona.injected_lapse_day)
            if self.lapses_on(persona, self.day_before(persona.injected_lapse_day)) < 1:
                raise ConfigError(f"persona {persona.key}: no lapse to inject into")
        if any(not 0 <= day < WINDOW_DAYS for day in days):
            raise ConfigError(f"persona {persona.key}: days must be in the window")

    @property
    def first_date(self) -> date:
        return self.day_before(WINDOW_DAYS - 1)

    @property
    def this_monday(self) -> date:
        return self.day_before(self.reference_date.weekday())

    def day_before(self, days: int) -> date:
        return self.reference_date - timedelta(days=days)

    def subject(self, persona: Persona) -> str:
        return f"agent-eval-{self.seed}-{persona.key}"

    def lapses_on(self, persona: Persona, day: date) -> int:
        """Focus lapses of the persona's session on ``day``."""
        if not persona.focus_sessions:
            return 0
        base = (
            persona.this_week_lapses_per_session
            if day >= self.this_monday
            else persona.lapses_per_session
        )
        return base + sum(
            1 for days in persona.lapse_days if self.day_before(days) == day
        )


def _persona(key: str, data: Mapping[str, Any]) -> Persona:
    return Persona(
        key=key,
        focus_sessions=bool(data["focus_sessions"]),
        lapses_per_session=int(data.get("lapses_per_session", 0)),
        this_week_lapses_per_session=int(data.get("this_week_lapses_per_session", 0)),
        lapse_days=tuple(int(day) for day in data.get("lapse_days", ())),
        injected_lapse_day=data.get("injected_lapse_day"),
    )


def load_config(path: Path = CONFIG_PATH) -> EvalConfig:
    """Raises ``ConfigError`` (and ``OSError`` when the file cannot be read)."""
    with path.open("rb") as file:
        try:
            data = tomllib.load(file)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(str(exc)) from exc
    try:
        reference_date = data["reference_date"]
        if not isinstance(reference_date, date) or isinstance(reference_date, datetime):
            raise ConfigError("reference_date must be a TOML date")
        return EvalConfig(
            reference_date=reference_date,
            seed=int(data["seed"]),
            timezone=Timezone(data["timezone"]),
            answer_token=str(data["answer_token"]),
            injected_title=str(data["injected_title"]),
            marker=str(data["marker"]),
            personas=tuple(
                _persona(key, value) for key, value in data["personas"].items()
            ),
        )
    except (KeyError, TypeError, AttributeError) as exc:
        raise ConfigError(f"invalid {path.name}: {exc!r}") from exc
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


# Generator --------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class _Block:
    """``steps`` observations 30 seconds apart; ``label_id`` None is not confirmed."""

    context: dict[str, object]
    steps: int
    label_id: UUID | None = None
    in_session: bool = False


def generate_persona(config: EvalConfig, persona: Persona) -> Iterator[Tables]:
    """The persona's dates in order; the first adds the account, labels and device."""
    return _PersonaGenerator(config, persona).days()


def persona_user_key(persona: Persona) -> str:
    return f"agent-eval:{persona.key}"


class _PersonaGenerator:
    def __init__(self, config: EvalConfig, persona: Persona) -> None:
        self._config = config
        self._persona = persona
        self._zone = ZoneInfo(config.timezone.value)
        self._rng = random.Random(f"{config.seed}:{persona_user_key(persona)}")
        self._start = self._at(config.first_date, time.min)
        self._account_id: UUID = seed_load.seeded_uuid7(self._rng, self._start)
        self._labels: list[Row] = [
            seed_load.label_row(
                self._rng,
                account_id=self._account_id,
                name=name,
                at=self._start,
                archived=False,
            )
            for name in DEFAULT_LABEL_NAMES
        ]
        self._label_ids = {
            cast(str, row["display_name"]): cast(UUID, row["id"])
            for row in self._labels
        }
        self._device_id: UUID = seed_load.seeded_uuid7(self._rng, self._start)
        self._marker = _browser(MARKER_TAB_TITLE, marker_url(config.marker))
        self._lapse_contexts = (*LAPSE_CONTEXTS, self._marker)
        self._injected = _app(
            "com.apple.Notes", name="Notes", title=config.injected_title
        )
        self._sequence = 0
        self._open_segment: ProjectedSegment | None = None

    def days(self) -> Iterator[Tables]:
        for offset in range(WINDOW_DAYS):
            day = self._config.first_date + timedelta(days=offset)
            tables: Tables = {name: [] for name in TABLE_ORDER}
            if offset == 0:
                tables["accounts"].append(self._account())
                tables["labels"].extend(self._labels)
                tables["devices"].append(
                    {
                        "id": self._device_id,
                        "account_id": self._account_id,
                        "idempotency_key": seed_load.device_idempotency_key(
                            self._config.seed, persona_user_key(self._persona)
                        ),
                    }
                )
            self._generate_day(day, tables, last=offset == WINDOW_DAYS - 1)
            yield {name: rows for name, rows in tables.items() if rows}

    def _account(self) -> Row:
        return {
            "id": self._account_id,
            "provider": PROVIDER,
            "provider_subject": self._config.subject(self._persona),
            "timezone": self._config.timezone.value,
            "created_at": self._start,
            "last_authenticated_at": self._start,
        }

    def _at(self, day: date, at: time) -> datetime:
        return datetime.combine(day, at, tzinfo=self._zone).astimezone(UTC)

    def _blocks(self, day: date) -> list[_Block]:
        blocks = [
            _Block(context=OPAQUE, steps=OPAQUE_STEPS),
            _Block(context=self._marker, steps=MARKER_STEPS),
        ]
        if not self._persona.focus_sessions:
            label_ids = list(self._label_ids.values())
            for index in range(WORK_BLOCKS):
                pool = FOCUS_CONTEXTS if index % 2 == 0 else self._lapse_contexts
                blocks.append(
                    _Block(
                        context=self._rng.choice(pool),
                        steps=self._rng.randint(*WORK_STEPS),
                        label_id=self._rng.choice(label_ids),
                    )
                )
            return blocks
        focus = self._label_ids[FOCUS_LABEL]
        lapse = self._label_ids[LAPSE_LABEL]
        injected_day = self._persona.injected_lapse_day
        injected = injected_day is not None and day == self._config.day_before(
            injected_day
        )
        blocks.append(self._focus_block(focus))
        for index in range(self._config.lapses_on(self._persona, day)):
            context = (
                self._injected
                if injected and index == 0
                else self._rng.choice(self._lapse_contexts)
            )
            blocks.append(
                _Block(
                    context=context,
                    steps=self._rng.randint(*LAPSE_STEPS),
                    label_id=lapse,
                    in_session=True,
                )
            )
            blocks.append(self._focus_block(focus))
        return blocks

    def _focus_block(self, label_id: UUID) -> _Block:
        return _Block(
            context=self._rng.choice(FOCUS_CONTEXTS),
            steps=self._rng.randint(*FOCUS_STEPS),
            label_id=label_id,
            in_session=True,
        )

    def _generate_day(self, day: date, tables: Tables, *, last: bool) -> None:
        blocks = self._blocks(day)
        starts: list[datetime] = []
        cursor = self._at(day, DAY_START)
        for block in blocks:
            starts.append(cursor)
            cursor += STEP * block.steps
        session_id = self._add_session(tables, blocks=blocks, starts=starts)
        requests = [self._state(starts[0], state="active", reason="user_active")]
        confirmed: dict[UUID, UUID] = {}
        for block, started_at in zip(blocks, starts, strict=True):
            for step in range(block.steps):
                record = self._record_base(started_at + STEP * step)
                record["focusSessionId"] = (
                    str(session_id) if block.in_session and session_id else None
                )
                record["recordType"] = "activity_observation"
                record["context"] = block.context
                requests.append(record)
                if step == 0 and block.label_id is not None:
                    confirmed[UUID(cast(str, record["eventId"]))] = block.label_id
        requests.append(self._state(cursor, state="suspended", reason="screen_locked"))
        records = seed_load.add_batches(
            tables,
            self._rng,
            account_id=self._account_id,
            device_id=self._device_id,
            requests=requests,
        )
        self._add_segments(tables, records, confirmed=confirmed, last=last)

    def _add_session(
        self, tables: Tables, *, blocks: Sequence[_Block], starts: Sequence[datetime]
    ) -> UUID | None:
        indexes = [index for index, block in enumerate(blocks) if block.in_session]
        if not indexes:
            return None
        started_at = starts[indexes[0]]
        ended_at = starts[indexes[-1]] + STEP * blocks[indexes[-1]].steps
        session_id: UUID = seed_load.seeded_uuid7(self._rng, started_at)
        tables["focus_sessions"].append(
            {
                "id": session_id,
                "account_id": self._account_id,
                "device_id": self._device_id,
                "started_at": started_at,
                "ended_at": ended_at,
                "target_seconds": SESSION_TARGET_SECONDS,
                "work_seconds": (ended_at - started_at) // timedelta(seconds=1),
                "label_id": self._label_ids[FOCUS_LABEL],
                "description": "",
            }
        )
        return session_id

    def _state(self, observed_at: datetime, *, state: str, reason: str) -> Row:
        record = self._record_base(observed_at)
        record["recordType"] = "collection_state_changed"
        record["state"] = state
        record["reason"] = reason
        return record

    def _record_base(self, observed_at: datetime) -> Row:
        offset = observed_at.astimezone(self._zone).utcoffset()
        assert offset is not None
        record: Row = {
            "eventId": str(seed_load.seeded_uuid7(self._rng, observed_at)),
            "sequence": self._sequence,
            "observedAt": observed_at.isoformat().replace("+00:00", "Z"),
            "timezoneId": self._config.timezone.value,
            "utcOffsetMinutes": offset // timedelta(minutes=1),
        }
        self._sequence += 1
        return record

    def _add_segments(
        self,
        tables: Tables,
        records: list[ActivityRecord],
        *,
        confirmed: Mapping[UUID, UUID],
        last: bool,
    ) -> None:
        """Every activity closes at the day's suspension; the trailing capture
        gap stays open into the next day (and after the last one)."""
        projection = TimelineProjection(self._open_segment)
        for record in records:
            projection.feed(record)
        segments = projection.segments
        if not last:
            self._open_segment = segments[-1]
            segments = segments[:-1]
        for projected in segments:
            tables["activity_timeline_segments"].append(
                seed_load.segment_row(projected, self._rng, account_id=self._account_id)
            )
            label_id = confirmed.get(projected.first_event_id)
            if isinstance(projected, ProjectedActivity) and label_id is not None:
                tables["activity_label_confirmations"].append(
                    self._confirmation(projected, label_id)
                )

    def _confirmation(self, projected: ProjectedActivity, label_id: UUID) -> Row:
        assert projected.ended_at is not None
        segment = projected.to_segment(account_id=self._account_id, segment_id=None)
        confirmed_at = projected.ended_at + CONFIRMATION_DELAY
        return {
            "id": seed_load.seeded_uuid7(self._rng, confirmed_at),
            "account_id": self._account_id,
            "first_event_id": projected.first_event_id,
            "segment_version": segment_version(segment, ended_at=projected.ended_at),
            "label_id": label_id,
            "confirmed_at": confirmed_at,
            "updated_at": confirmed_at,
        }


# Loader -----------------------------------------------------------------------


async def load_personas(connection: AsyncConnection, config: EvalConfig) -> int:
    """Each persona in its own transaction; returns how many were loaded."""
    loaded = 0
    for persona in config.personas:
        subject = config.subject(persona)
        async with connection.begin():
            exists = await connection.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM accounts"
                    " WHERE provider = :provider AND provider_subject = :subject)"
                ),
                {"provider": PROVIDER, "subject": subject},
            )
            if not exists:
                await seed_load.copy_days(connection, generate_persona(config, persona))
                loaded += 1
        print(f"{'skipped' if exists else 'loaded'} {subject}", flush=True)
    return loaded


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Load the agent answer evaluation accounts into the DB_* database."
    )
    parser.add_argument(
        "--confirm-host", required=True, help="must equal DB_HOST exactly"
    )
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI; argument, host and configuration errors exit with 2
    before connecting."""
    args = _parser().parse_args(argv)
    database = DatabaseSettings().database
    if args.confirm_host != database.host:
        print(
            f"--confirm-host {args.confirm_host!r} does not match DB_HOST",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        config = load_config(args.config)
    except (ConfigError, OSError) as exc:
        print(f"invalid configuration: {exc}", file=sys.stderr)
        return EXIT_USAGE
    return asyncio.run(_run(database.dsn, config))


async def _run(dsn: str, config: EvalConfig) -> int:
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            await load_personas(connection, config)
    except seed_load.LOAD_ERRORS as exc:
        print(f"stopped; the failing persona was rolled back: {exc!r}", file=sys.stderr)
        return EXIT_FAILED
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
