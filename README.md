# Mosemo

Project layout and module responsibilities: [ARCHITECTURE.md](ARCHITECTURE.md).

## Development

Install the project and development tools:

```sh
uv sync
uv run pre-commit install
```

Lint and automatically fix safe violations:

```sh
uv run ruff check --fix .
```

Format the code:

```sh
uv run ruff format .
```

Type-check the project:

```sh
uv run ty check
```

Verify all checks without changing files:

```sh
uv run ruff check .
uv run ruff format --check .
uv run ty check
```

### Environment variables per process

Each process reads and validates only the variables it uses when it starts.
`MOSEMO_ENV` is also the `environment` field of every process's logs.

| Process | Required | Optional |
| --- | --- | --- |
| API (`mosemo.entrypoints.api`) | `DB_*`, `MOSEMO_ENV`, `KAKAO_*`, `AUTH_JWT_SECRET_KEY`, `AUTH_MACOS_CALLBACK_URI`, `AGENT_MODEL`, `REDIS_URL` (login sessions and authorization codes) | `BATCH_*`, `AUTH_ACCESS_TOKEN_TTL_SECONDS` (default 900), `AUTH_REFRESH_TOKEN_TTL_SECONDS` (default 2592000), other `AUTH_*`, other `AGENT_*`, the `AGENT_MODEL` provider key (needed to answer questions), `OUTAGE_START` and `OUTAGE_END` (one server outage whose records are accepted after 24 hours: ISO 8601 with a time zone, both or neither, start not after end; any other value fails at startup; see the [recovery procedure](infra/deployment/README.md#서버-장애-뒤-기록-받기)) |
| Activity Consumer (`mosemo.entrypoints.consumer`) | `DB_*` | `BATCH_*` |
| Batch jobs (`mosemo.entrypoints.batch`) | `DB_*`; `serve` and `run label-proposals` also need `TYPESAFE_API_KEY` and `GOOGLE_API_KEY` (Gemini activity embeddings) | `ANALYTICS_REPROCESS_PER_RUN` (`serve` and `run analytics-daily-stats`); for `serve` and `run label-proposals`: `LABEL_PROVIDER` (label proposal engine: `jev` (default, TypeSafe Jev) or `gemini` (Gemini Decisions API `gemini-decision-2`); any other value fails at startup), `REDIS_URL` (required when `LABEL_PROVIDER=gemini`; every batch process shares the `gemini-decision-2` call limits through it; unused for `jev`), `GEMINI_DECISION_REQUESTS_PER_MINUTE` (default 150, at least 1), `GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE` (default 40000, at least 1000) |
| Migrations (`alembic`) | `DB_*` | — |

Run every pre-commit check manually:

```sh
uv run pre-commit run --all-files
```

## Local Redis

`docker-compose.yml` has a `redis` service on loopback port 6379
([ADR 0020](docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md)).
The API process always uses it through `REDIS_URL` and does not start
without it. Signing in stores a one-time authorization code there;
`POST /api/v1/auth/token` exchanges the code for a 15-minute access token and a
30-day refresh token that holds one login session there.
`POST /api/v1/auth/refresh` rotates the refresh token, and
`POST /api/v1/auth/logout` ends the login session. While Redis cannot be used,
these and every authenticated API answer 503 `AUTH_SESSION_UNAVAILABLE`.

The batch jobs process uses it through `REDIS_URL` only for
label proposals with `LABEL_PROVIDER=gemini`: every batch process shares the per-minute request and
input token limits of `gemini-decision-2` there. While Redis cannot be used,
label proposals call no model and keep their attempt count until a later run.

```sh
DB_PORT=5432 docker compose up -d --wait redis
```

## Local Kafka

Kafka uses `confluentinc/cp-kafka:7.8.0` in single-node KRaft mode (no
ZooKeeper). Docker Compose v2 is required. Copy `.env.example` to `.env` and
fill in the existing application/DB settings before starting the full stack.
To start Kafka alone without a populated `.env`:

```sh
DB_PORT=5432 docker compose up -d --wait kafka
DB_PORT=5432 docker compose run --rm kafka-init
```

The healthcheck queries broker metadata. `kafka-init` waits for that healthcheck,
creates the topic if absent, and prints its actual partition description.
The host listener is `localhost:9092`, published only on loopback; Compose
containers use `kafka:29092`. The controller uses `kafka:29093` inside Docker.
These PLAINTEXT listeners are for local development.

| Setting | Default | Purpose |
| --- | --- | --- |
| `BATCH_BOOTSTRAP_SERVERS` | `localhost:9092` | Application bootstrap addresses (comma-separated); use `kafka:29092` inside Compose |
| `BATCH_TOPIC` | `activities.registration-requested` | Topic shared by publisher and consumer |
| `BATCH_SKIPPED_TOPIC` | `activities.registration-requested.skipped` | Topic that keeps skipped batches; `kafka-init` creates it with 1 partition and 30-day retention. Must differ from `BATCH_TOPIC`; the same value fails settings validation |
| `BATCH_GROUP_ID` | `mosemo.activity-batches` | Stable consumer group; retain across restarts |
| `BATCH_TOPIC_PARTITIONS` | `2` | Topic creation only; consumed by `kafka-init`, not application config |

The initializer uses `--create --if-not-exists` and never alters an existing
topic, even if `BATCH_TOPIC_PARTITIONS` changes. Changing partition count requires
a separate, deliberate migration because account key assignment and ordering can
change. Inspect the broker's actual value with:

```sh
DB_PORT=5432 docker compose exec kafka kafka-topics --bootstrap-server kafka:29092 --describe --topic activities.registration-requested
```

Messages, metadata, and offsets persist in the Compose `kafka-data` volume.
Replication factor is 1 for the local broker and its internal topics. This does
not provide replicated durability. Broker retention and production deployment
remain infrastructure concerns. Environment settings change addresses and names;
the approved message contract remains the same in local and production environments.
Every publication (the API's, the Consumer's copy to `BATCH_SKIPPED_TOPIC` and
`replay-skipped`) is compressed with zstd on the producer side
(`compression_type="zstd"`, which needs `cramjam`); message keys, values and
headers are unchanged. Uncompressed messages published before are still read.
A build without `cramjam` cannot read compressed messages, so update the Consumer
before the publishers and do not roll it back to such a build while compressed
messages remain in either topic. `infra/deployment/deploy.sh` updates the API and
the Consumer together: until the old Consumer Pods are replaced they can stop on
a compressed message without committing it, and the new Pods process it later.

The API publishes through FastStream KafkaBroker with `acks=1` and producer
idempotence disabled. It returns 202
after Kafka confirms publication, with a five second publication deadline and
the existing ten second overall HTTP admission deadline. A 503 with
`Retry-After: 1` means retry the same batch ID and content; a timeout can still
leave a published message. The HTTP body limit remains 512 KiB.

The API starts and stops its FastStream broker through the FastAPI lifespan in every
environment. `BATCH_ENABLED=false` explicitly disables publication (503);
there is no in-memory fallback. The Kafka value contains `accountId`, `batchId`,
`deviceId`, and `records`; the key is the authenticated account UUID encoded as
UTF-8. FastStream metadata headers do not carry account identity; account validation
uses the key and value. The value is a single JSON object encoded as bytes.

Run the API and activity Consumer in separate terminals/processes with the same
DB, topic and group settings:

```sh
uv run --locked poe dev
uv run --locked poe batch-consumer
```

Label proposals run in a separate batch jobs process (ADR 0010). Run one
long-lived server, which runs `label-proposals` on start and then every five
minutes; run a job once for recovery or reprocessing:

```sh
uv run --locked poe batch-jobs serve
uv run --locked poe batch-jobs run label-proposals
```

`run` checks only the settings of the named job, so the other jobs need no model
key. `serve` registers the label proposal job and needs the model keys.

The Consumer uses a registered FastStream KafkaBroker subscriber with two native
manual-ACK workers; no application-owned Kafka consumer or polling loop is used.
`BatchRebalanceAdapter` in `platform/messaging/kafka_compat.py` translates revoked partitions
and awaits Consumer-owned cancellation and session cleanup. This compatibility
module also exports the Kafka publication error class propagated by FastStream;
no raw producer/consumer or FastStream private state is accessed.
It validates the message and matching account key, creates a fresh DB
session per attempt. BatchProcessingExecutor owns its transaction; the shared
ActivityBatchProcessor writes raw records, timeline and receipt within it.
Kafka processing also takes the account advisory lock at the start of its
transaction, and keeps the same topic, consumer group and account-key mapping
with sequential partition execution.
Each native worker waits for the registered handler, DB transaction and FastStream
message ACK before reading its next message. The two initial partitions run
concurrently; no unprocessed position is committed.
A stable group resumes valid committed offsets; otherwise it starts at the
earliest retained record. DB commit and offset commit are separate: receipt
idempotency protects a replay after a crash between them.

The direct `/api/v1/activities/batches/legacy` route uses LegacyBatchExecutor,
which owns a transaction and the account advisory lock (3-second timeout).
It returns success only after commit. Never use Kafka and legacy concurrently
for the same account; finish that account's work on the old path before switching.
Changing consumer groups, key mapping or partition count requires revisiting
account serialization. Deploy or roll back Processor and Executors together.

SIGINT/SIGTERM stops new batch execution and allows only in-flight batches up to
30 seconds for DB and offset commit, then cancels them and closes resources.
It does not drain the backlog. Reassignment cancels and cleans up old partition
executions before ownership transfers; unfinished offsets remain replayable.
The 30-second Consumer deadline is independent of Uvicorn's API shutdown.

Kafka startup failures terminate the single API worker or Consumer process with
an unsuccessful exit status. Startup task cancellation also propagates to that
process boundary; the application does not retry startup in the same process.
An external supervisor owns restarting the process. No supervisor deployment or
restart configuration is installed by this repository change. Use the single
worker API entrypoint `uv run --locked uvicorn mosemo.entrypoints.api.main:app --lifespan on`;
a development reloader is a separate parent process, outside this exit contract.
The Consumer's one broker both consumes and publishes skipped batches to
`BATCH_SKIPPED_TOPIC` with `acks=1`, so it does not use FastStream's
consumer-only option. A requested
Consumer SIGINT/SIGTERM during startup cancels startup and exits normally.
This process boundary does not guarantee FastStream's internal cleanup of
partially started resources. It does not change normal shutdown's 30-second
Consumer drain or the DB-commit-before-offset-ACK contract.

The Consumer classifies a failed message ([ADR 0006](docs/adr/0006-deliver-activity-batches-through-kafka.md)).
An invalid message or a terminal batch error is logged at WARNING, acknowledged
and skipped. A transient failure (account lock timeout, database error, pool
timeout or `OSError`) is retried in the process up to five attempts with 1, 2, 4
and 8 second waits; when every attempt fails it is logged at ERROR and surfaced
to the process boundary with a nonzero exit and a payload-free diagnostic,
without acknowledging the message. The exception is a final `DBAPIError` whose
SQLSTATE starts with 22 (data exception) or 23 (integrity constraint
violation): the database rejected the batch itself, so it is logged at ERROR
with the SQLSTATE as `error_code`, acknowledged and skipped. Any other exception is logged at ERROR with
its type and last frame, acknowledged and skipped. Before an invalid message,
an unclassified exception or a final SQLSTATE 22/23 error is logged and
acknowledged, the Consumer publishes the original key and value to
`BATCH_SKIPPED_TOPIC` (`activities.registration-requested.skipped`, retained
30 days) with `skipped-topic`, `skipped-partition`, `skipped-offset` and
`skipped-error-code` headers; a terminal batch error is not published because
another attempt rejects it the same way. If that publication fails, the
Consumer logs `activity batch failed` with `error_code="DeliveryUnavailableError"`
and exits without acknowledging the message, so a restart processes it again.
After the cause is fixed and deployed, an operator puts every batch kept in the
skipped topic back into `BATCH_TOPIC` with
`python -m mosemo.entrypoints.consumer replay-skipped`; the running Consumer
processes them again, and the command then deletes the replayed records from
the skipped topic. It does not rewind the Consumer group's offsets or connect
to the database. On success it logs `skipped batches replayed` with `replayed`
(records put back) and `unread` (records in the starting range that vanished
from the skipped topic before they could be read), at INFO when `unread` is 0
and at WARNING otherwise. On failure it logs `skipped batch replay failed` with
`error_code` set to the class name of the cause (for example `TimeoutError` or
`DeliveryUnavailableError`), deletes nothing and exits with 1.
Later batches of the same device are not held back; each log line carries the
`topic`, `partition` and `offset` to find the message in Kafka while the
original topic retains it.
The `/activities/batches/legacy` route continues to return 200 after direct DB
processing.

Stop Kafka while retaining data:

```sh
DB_PORT=5432 docker compose stop kafka
```

For a deliberate local Kafka reset, remove only its container and named volume
(the Compose project name prefixes the volume; find the exact name first):

```sh
DB_PORT=5432 docker compose rm -sf kafka kafka-init
docker volume ls --filter label=com.docker.compose.volume=kafka-data
docker volume rm <project>_kafka-data
```

### Real broker tests

```sh
uv sync --locked
uv run --locked pytest -q tests/unit/entrypoints/test_config.py tests/integration/platform/test_kafka.py tests/integration/entrypoints/test_batch_publication.py tests/integration/entrypoints/test_batch_consumption.py
```

Docker must be running. Testcontainers starts the same pinned Kafka image with
a random host port, waits for broker startup, and removes the container at session
end. The async `integration_kafka` fixture creates a unique topic and group per
test, checks both partition leaders, and deletes the group and topic on teardown.
Clients must stop before fixture teardown; the smoke test demonstrates this with
FastStream broker lifespans. No local development topic/group is reused and Docker failures
fail the tests rather than switching to an in-memory broker.
`KafkaTestAdmin` in `tests/support/kafka.py` owns topic/group preparation and
cleanup, leader readiness, offsets, assignments and key partition selection.
Its aiokafka Admin protocol calls never publish or consume messages. Tests and
the isolated client verifier publish and receive through FastStream. The local
initializer, healthcheck and manual Kafka CLI remain available.

The smoke test confirms ACKed byte/key delivery on both partitions and committed
group offsets. A second test reruns the actual initializer with partition count 3
and verifies that the existing topic still has 2. The Consumer tests additionally
verify partition sequencing and parallelism,
valid-offset resume and new-group earliest, two-member reassignment, shutdown,
and separate API/Consumer processes including a crash in the DB/offset gap.

The process test first publishes while no Consumer is running and checks that
202 leaves both receipts and raw records absent. It then starts a Consumer,
kills it after DB commit but before offset commit, and starts the production
Consumer entrypoint with the same group. The replay preserves the receipt,
raw record count and timeline segment IDs; a subsequent HTTP batch advances
the offset and SIGTERM exits cleanly.

The approved verification scope in [Plan #61](https://github.com/jolvy/mosemo/issues/61)
maps to the following tests. Execution results and the tested revision/diff are
recorded in [#66](https://github.com/jolvy/mosemo/issues/66), not inferred from this list.

| Scenario | Test location and boundary |
| --- | --- |
| TC-1 Message contract | `tests/unit/entrypoints/test_delivery.py`, `tests/integration/entrypoints/test_batch_consumer.py`, `tests/integration/entrypoints/test_batch_publication.py`: authenticated account key/value, schema and order |
| TC-2 HTTP acceptance | `tests/integration/entrypoints/test_batch_publication.py`, `tests/integration/entrypoints/test_batch_runtime.py`, `tests/integration/entrypoints/test_batch_admission_timeout.py`: real ACK, 503 and admission deadlines |
| TC-3 Atomic persistence | `tests/integration/observation/test_activity_batches.py`: PostgreSQL receipt, raw records and timeline commit/rollback |
| TC-4 Duplicate/conflict | `tests/integration/observation/test_activity_batches.py`: normalized retry and changed content preserve existing results |
| TC-5 Ordering/concurrency | `tests/integration/entrypoints/test_batch_consumption.py`: real partition assignment, DB/offset sequencing and parallel execution |
| TC-6 Separate processes | `tests/integration/entrypoints/test_batch_consumption.py`: HTTP API and Consumer OS processes with real Kafka/PostgreSQL |
| TC-7 Resume/shutdown | `tests/integration/entrypoints/test_batch_consumption.py`, `tests/integration/entrypoints/test_batch_consumer.py`: committed offsets, earliest and bounded in-flight drain |
| TC-8 Initial schema | `tests/integration/migrations/test_migrations.py::test_fresh_receipt_schema_has_no_source`: empty PostgreSQL migration and receipt columns |
| TC-9 Commit gap replay | `tests/integration/entrypoints/test_batch_consumption.py`: process kill between DB and offset commits, replay and subsequent progress |

Run all nine scopes and the existing business regressions with the repository
quality gate (Docker must be running):

```sh
bash .codex/skills/verification/scripts/validate.sh
```

DB feature regressions in `tests/support/batches.py` call `ProcessActivityBatch`,
the Consumer's use case, directly; `post_activity` first sends the record through
the `/activities/batches` accept route with an in-memory stand-in for Kafka. They
verify processing rules, not Kafka delivery. The real broker tests
above exercise the delivery path, including skipping a terminal batch while the
next batch of the same device is processed and surfacing a commit failure after
the retries without an ACK. Passing this gate does not establish production
readiness.
