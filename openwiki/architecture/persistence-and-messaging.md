---
type: architecture
title: 영속성·메시징·배치 실행
description: dataclass aggregate와 imperative mapping, 트랜잭션 헬퍼와 도메인 이벤트, Alembic 마이그레이션, Kafka 활동 배치 전달과 Consumer, APScheduler 배치 job의 현재 동작을 정리한다.
tags: [persistence, sqlalchemy, domain-events, kafka, batch-jobs, alembic]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-26T14:37:34.710Z
sources:
  - id: openwiki-source-b79fbbd921df689b4bbdc82f
    resource: repo://docker-compose.yml
  - id: openwiki-source-d1449bb9b8fd8b54431d973d
    resource: repo://docs/adr/0004-project-observation-timeline-on-write.md
  - id: openwiki-source-d518fe7f3f6959ce80a5ce9d
    resource: repo://docs/adr/0006-deliver-activity-batches-through-kafka.md
  - id: openwiki-source-b6d3db16ac14391f66e21084
    resource: repo://docs/adr/0007-store-batch-receipts-with-activity-transactions.md
  - id: openwiki-source-a8f4222bf516e7cad0ac1023
    resource: repo://docs/adr/0008-order-observations-and-transition-existing-timelines.md
  - id: openwiki-source-25b125fb2afb2eea7aaaf3a1
    resource: repo://docs/adr/0017-delete-account-data-in-a-retention-context.md
  - id: openwiki-source-1e21e3da9c491d01e53412e7
    resource: repo://docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md
  - id: openwiki-source-a41ded727f97fd17b9db4917
    resource: repo://migrations/env.py
  - id: openwiki-source-9f8f1a4a29c395f1cf125a86
    resource: repo://migrations/versions/2026-11-15_0001_c5d6e7f8a9b0_create_analytics_tables.py
  - id: openwiki-source-f103628f95450c6ee2f5f01c
    resource: repo://migrations/versions/2026-11-21_0000_d6e7f8a9b0c1_index_foreign_key_columns.py
  - id: openwiki-source-a4af0c0cc6f3999cc5122592
    resource: repo://migrations/versions/2026-12-04_0000_a9b0c1d2e3f4_create_agent_tables.py
  - id: openwiki-source-3c1c54605834065c6094a7ae
    resource: repo://migrations/versions/2026-12-05_0000_b0c1d2e3f4a5_add_label_proposal_confidence.py
  - id: openwiki-source-7c0e19d4717f654a057b59e6
    resource: repo://migrations/versions/2026-12-06_0000_c1d2e3f4a5b6_add_label_confirmation_activity.py
  - id: openwiki-source-8a4a00e14b2bafe80b1d8d93
    resource: repo://migrations/versions/2026-12-07_0000_d2e3f4a5b6c7_add_label_suggestion_thresholds.py
  - id: openwiki-source-5aba5963a81e1097c3352eb8
    resource: repo://migrations/versions/2026-12-08_0000_e3f4a5b6c7d8_add_label_activity_embeddings.py
  - id: openwiki-source-b804e9804a571fdaebd50c4e
    resource: repo://migrations/versions/2026-12-09_0000_f4a5b6c7d8e9_add_agent_answer_stop.py
  - id: openwiki-source-41b37a3a7fc5c266286c3c46
    resource: repo://src/mosemo/analytics/application/marking.py
  - id: openwiki-source-e650be5fbac67192522ee23b
    resource: repo://src/mosemo/analytics/bootstrap.py
  - id: openwiki-source-4a1d5eeac90db27fe87300ca
    resource: repo://src/mosemo/entrypoints/batch/__main__.py
  - id: openwiki-source-3442532cd6f9530cce2c8b79
    resource: repo://src/mosemo/entrypoints/batch/config.py
  - id: openwiki-source-b6bd642164e0d8070a6cc270
    resource: repo://src/mosemo/entrypoints/batch/registry.py
  - id: openwiki-source-2a8a85057635540b3dee97b4
    resource: repo://src/mosemo/entrypoints/consumer/__main__.py
  - id: openwiki-source-2b699ac23a30c5760b936ebd
    resource: repo://src/mosemo/entrypoints/consumer/activity_batches.py
  - id: openwiki-source-23befb1041268b878cf2ec94
    resource: repo://src/mosemo/entrypoints/consumer/replay.py
  - id: openwiki-source-021eeecf20993a00a2063ef5
    resource: repo://src/mosemo/identity/infrastructure/login_sessions.py
  - id: openwiki-source-27c8ad8557a3dd8a200e0245
    resource: repo://src/mosemo/labeling/application/embeddings.py
  - id: openwiki-source-ecc61ca58fb11d2321ca08b6
    resource: repo://src/mosemo/labeling/bootstrap.py
  - id: openwiki-source-0fd982e63e88ac7d0c67e0a1
    resource: repo://src/mosemo/labeling/infrastructure/model_call_limits.py
  - id: openwiki-source-487810e68fe6510e469b0a67
    resource: repo://src/mosemo/labeling/infrastructure/tables.py
  - id: openwiki-source-c9cecb972e94c477c68a5801
    resource: repo://src/mosemo/observation/application/batches.py
  - id: openwiki-source-ff1c6873748c2e03d4e8cb06
    resource: repo://src/mosemo/observation/application/focus_sessions.py
  - id: openwiki-source-fb0ec792c4101db3f47d9358
    resource: repo://src/mosemo/observation/domain/activities.py
  - id: openwiki-source-b4c795e80f40a7592c64b17c
    resource: repo://src/mosemo/observation/infrastructure/tables.py
  - id: openwiki-source-731f34422dbd773b6c36c5ab
    resource: repo://src/mosemo/observation/presentation/activities/router.py
  - id: openwiki-source-4574ae2cdea3d947c0cc8c37
    resource: repo://src/mosemo/observation/presentation/activities/schemas.py
  - id: openwiki-source-5e193d69747cf2f2e6517922
    resource: repo://src/mosemo/platform/database/persistence.py
  - id: openwiki-source-927994764141916779f261b9
    resource: repo://src/mosemo/platform/database/transactions.py
  - id: openwiki-source-917a61833f92ec87b9e30bf8
    resource: repo://src/mosemo/platform/messaging/config.py
  - id: openwiki-source-25ac83168948cb4014255129
    resource: repo://src/mosemo/platform/messaging/runtime.py
  - id: openwiki-source-b1c2d2c0d537037d7e21734f
    resource: repo://src/mosemo/platform/messaging/transfer.py
  - id: openwiki-source-fec543e4c1ebab497f4938ba
    resource: repo://src/mosemo/platform/redis/client.py
  - id: openwiki-source-59034fdec52925e5ec21fdd5
    resource: repo://src/mosemo/platform/scheduling.py
  - id: openwiki-source-59f6be83b429c22ed972c5eb
    resource: repo://src/mosemo/retention/bootstrap.py
  - id: openwiki-source-d69d9b9555cea40bff9f05d3
    resource: repo://src/mosemo/retention/infrastructure/tables.py
  - id: openwiki-source-974f1266b8a564e95f09538b
    resource: repo://src/mosemo/shared/application/events.py
  - id: openwiki-source-ee69523f0e0f910ff7b12481
    resource: repo://src/mosemo/shared/presentation/schemas.py
  - id: openwiki-source-bf64c7f959111123b762b90b
    resource: repo://tests/integration/platform/test_transactions.py
generated: { by: "claude-code", at: "2026-12-26T14:37:34.710Z" }
---

# 영속성·메시징·배치 실행

이 페이지는 데이터가 어떻게 저장되고, 활동 배치가 어떻게 전달·처리되며, 주기 작업이 어떻게 실행되는지를 정리한다. 패키지 경계는 [현재 구조](current-structure.md)를, 결정 목록은 [유효한 결정](../decisions/active-decisions.md)을 본다. 원본과 다르면 원본(ADR·코드)이 맞다.

## 도메인 모델과 매핑

근거: [ADR 0013](../../docs/adr/0013-persist-dataclass-aggregates-with-imperative-mapping.md)

- 엔티티는 BC `domain`의 `@dataclass(eq=False, repr=False, kw_only=True)` aggregate다. 값 객체·공개 읽기 모델·이벤트는 `@dataclass(frozen=True)`다.
- 기반 클래스는 `shared`의 `AggregateRoot`(이벤트 목록)와 `DomainEvent`뿐이다.
- `Table`과 imperative mapping은 BC `infrastructure`에 둔다. 각 BC `bootstrap.py`의 `map_tables()`가 `platform.database.persistence`의 `MetaData`(`ORM_METADATA`)에 테이블을 등록한다. `DeclarativeBase`·`mapped_column`은 Ruff `TID251`로 금지된다.
- 엔티티 자신의 식별자는 `id`, 다른 엔티티 참조는 `{엔티티}_id`로 짓는다.

## 트랜잭션과 도메인 이벤트

근거: [src/mosemo/platform/database/transactions.py](../../src/mosemo/platform/database/transactions.py), [ADR 0012](../../docs/adr/0012-notify-cross-context-changes-with-in-process-domain-events.md)

트랜잭션은 UseCase만 연다. Repository·Query·공개 협력자는 첫 인자로 받은 `db_session`을 쓰고 트랜잭션을 열지 않는다.

| 헬퍼 | 동작 |
| --- | --- |
| `unit_of_work(db_session, dispatcher)` | 쓰기 트랜잭션을 연다. 본문이 끝나면 flush하고, 추적 중인 aggregate의 이벤트와 `record_event`로 기록한 이벤트를 남은 것이 없을 때까지 dispatch한 뒤 커밋한다 |
| `read_snapshot(db_session)` | `SET TRANSACTION READ ONLY` 트랜잭션을 열고 이벤트를 dispatch하지 않는다 |
| `consistent_snapshot(db_session)` | `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY` 트랜잭션을 연다. 안의 모든 문장이 같은 스냅샷을 읽으므로 여러 조회를 합치는 읽기가 그 사이 커밋된 행을 보지 않는다. 이벤트를 dispatch하지 않는다. analytics의 조회 UseCase(`GetDailyStats`, `GetFocusSessionAnalysis`)가 쓴다([ADR 0016](../../docs/adr/0016-compute-activity-analytics-on-read-and-store-daily-stats.md) 「분석 조회」) |
| `reset_session(db_session)` | 한 세션에서 여러 트랜잭션을 돌 때 로드된 객체와 추적 root를 비운다 |

- 세 트랜잭션 헬퍼 모두 이미 열린 트랜잭션이 있으면 `TransactionAlreadyOpenError`를 낸다.
- `EventDispatcher`는 현재 `BEFORE_COMMIT` 단계만 지원한다. handler는 같은 세션·트랜잭션에서 실행되므로 handler가 실패하면 원래 변경도 롤백된다.
- 상류 BC가 하류 BC의 변경을 알아야 할 때 import 대신 이 이벤트를 쓴다. 예를 들어 API 조립 루트는 `labels_bootstrap.register_handlers(get_event_dispatcher())`로 labels의 handler를 등록한다.
- 세 조립 루트(API·consumer·batch)는 모두 analytics handler를 등록한다. analytics는 다음 이벤트를 구독해 원천 변경과 같은 트랜잭션에서 (계정, 날짜) 다시 계산 표시를 UPSERT한다. 어느 프로세스에서 일어난 변경이든 표시를 잃지 않도록 세 루트 모두에 묶는다(`tests/unit/harness/test_assembly_roots.py`가 검사).

| 이벤트 | 발행 BC | 표시하는 날짜 |
| --- | --- | --- |
| `TimelineChanged` | observation | 바뀐 범위의 날짜, 그 범위와 겹치는 완료 세션의 시작 날짜, 바로 앞 활동 구간의 끝 날짜 |
| `LabelConfirmed` | labeling | 확정 구간이 걸친 날짜와 겹치는 완료 세션의 시작 날짜 |
| `FocusSessionCompleted` | observation | 세션 시작 날짜 |
| `AccountTimezoneChanged` | identity | 저장 행·표시가 있는 날짜와 그 앞뒤 날짜(새 시간대 기준) |

## 계정 advisory 잠금

근거: [src/mosemo/platform/database/persistence.py](../../src/mosemo/platform/database/persistence.py)

- `lock_account(db_session, account_id)`는 `pg_advisory_xact_lock`으로 계정 잠금을 트랜잭션 끝까지 잡는다(같은 트랜잭션에서 재진입 가능). `SET LOCAL lock_timeout = '3s'` 안에 못 잡으면 `AccountLockTimeoutError`를 낸다.
- 잠금 키는 `activity_timeline:{account_id}`의 blake2b 8바이트 해시다. 계정의 모든 원천 쓰기가 이 키로 직렬화되므로 배포 사이에도 키 바이트를 바꾸면 안 된다.
- 활동 배치는 legacy와 Kafka 경로 모두 이 잠금을 트랜잭션 시작에 잡으므로, Kafka 배치 처리 동안 같은 계정의 다른 쓰기는 잠금을 기다린다.
- observation 타임라인 쓰기와 identity의 계정 시간대 변경(`ChangeAccountTimezone`)이 이 잠금을 쓴다. analytics 표시 handler도 타임라인 잠금을 먼저 잡은 뒤 계정 시간대를 읽으므로, 동시에 시간대가 바뀌어도 옛 시간대 날짜에 표시가 남지 않는다.

## 마이그레이션

- Alembic 환경 [migrations/env.py](../../migrations/env.py)는 일곱 BC(identity·labels·observation·labeling·analytics·agent·retention)의 `map_tables()`만 호출해 `ORM_METADATA`를 채운다. 테이블 정의를 따로 import하지 않는다.
- 리비전은 `migrations/versions/`에 날짜 접두어 파일로 쌓인다. 이미 적용된 마이그레이션은 다시 쓰지 않고, 스키마 변경에는 새 마이그레이션을 추가한다([AGENTS.md](../../AGENTS.md) 「변경 원칙」).
- 최근 리비전은 집중 세션 일시중지(`focus_session_pauses` 테이블과 `focus_sessions.pauses_reported`)와 analytics 테이블(`analytics_definitions` 정의 행 version 1, `analytics_daily_markers`, `analytics_daily_stats`, 표시 version 시퀀스)이다. analytics 테이블의 `account_id`는 `accounts.id`를 `ON DELETE CASCADE`로 참조한다.
- 계정 삭제 관련 최근 리비전 두 개가 있다. `e7f8a9b0c1d2`는 계정에 삭제 표시 `deleted_at`을 추가하고, `f8a9b0c1d2e3`(#400)은 retention의 `account_purges` 테이블(`account_id` 기본키, `requested_at`, `started_at`, nullable `finished_at`)을 만든다. `account_id`에 외래 키가 없어 계정 행을 지운 뒤에도 삭제 기록이 남는다. 동작은 [계정 데이터 삭제](../domain/account-data-retention.md)를 본다.
- 리비전 `a9b0c1d2e3f4`는 agent 테이블 셋을 만든다. `agent_conversations`(제목, `last_asked_at`), `agent_questions`(기본키 `(account_id, id)`, `status`가 `pending`이면 답변 열이 모두 NULL이고 `answered`면 모두 NOT NULL인 CHECK, `evidence` JSONB), `agent_answer_records`(결과·모델·토큰 수·소요 시간·조회 횟수, `outcome` CHECK). 모두 `account_id`가 `accounts.id`를 `ON DELETE CASCADE`로 참조한다. `agent_questions`는 `status = 'pending'`인 행에 `conversation_id`의 부분 유니크 인덱스를 두어 한 대화에 생성 중인 질문이 하나뿐임을 DB가 보장한다. 동작은 [활동 에이전트](../domain/activity-agent.md)를 본다.
- 라벨 제안 개인화 리비전 셋이 가장 최근이다. `b0c1d2e3f4a5`는 `activity_label_proposals.confidence`(0~1 CHECK, 기존 행은 NULL)를, `c1d2e3f4a5b6`은 `activity_label_confirmations`에 확정 구간의 `activity`·`place`(기존 행은 NULL이라 다시 확정되기 전에는 예시로 쓰지 않음)와 `(account_id, place, updated_at DESC)` 인덱스를 더한다. `d2e3f4a5b6c7`은 제안에 `threshold`·`strength`·`basis` 열을 더하고(`strength`는 라벨 답에만 있다는 CHECK, 이미 준비된 라벨 제안은 `strong`으로 채우되 `threshold`·`basis`는 NULL이라 임계값 평가에서 빠진다), 계정당 한 행인 `label_suggestion_thresholds`(`account_id` 기본키, `value` 0.50~0.99 CHECK, `evaluated_at`, `accounts.id`를 `ON DELETE CASCADE`로 참조)를 만든다. 동작은 [현재 구조](current-structure.md)의 「labeling의 제안 임계값」을 본다.
- 리비전 `e3f4a5b6c7d8`(#480)은 PostgreSQL 확장 `vector`(pgvector)와 `pg_trgm`을 `CREATE EXTENSION IF NOT EXISTS`로 켜고, 활동 임베딩 표 `label_activity_embeddings`(`activity` 텍스트, `embedding` `Vector(768)`, `model`, `created_at`, `accounts.id`를 `ON DELETE CASCADE`로 참조하는 `account_id`)를 만든다. `(account_id, md5(activity))` 유니크 인덱스로 계정·활동 문맥당 한 행을 보장하며, 근사 검색 인덱스와 트라이그램 인덱스는 아직 만들지 않는다. downgrade는 표만 지우고 다른 객체가 쓸 수 있는 확장은 남긴다. 확장이 필요하므로 로컬·테스트 DB 이미지는 `pgvector/pgvector:pg18`이다([docker-compose.yml](../../docker-compose.yml)).
- 인덱스 리비전 `d6e7f8a9b0c1`(#343)은 앞에 인덱스가 없던 외래 키 열 9개(`activity_timeline_segments`의 `first_event_id`·`last_event_id`, `activity_label_confirmations`·`activity_label_proposals`의 `first_event_id`·라벨 참조 열, `focus_sessions`의 `device_id`·`label_id`, `activity_batch_receipts.device_id`)에 단일 열 B-tree 인덱스를 만든다. 부모 행을 지울 때 PostgreSQL이 자식 테이블을 외래 키 열로 조회하므로 순차 스캔을 피하려는 것이다. 운영 서버가 아직 없어 `CONCURRENTLY` 없이 만들며, 같은 인덱스가 observation·labeling `tables.py`에도 선언돼 있다.
- 리비전 `f4a5b6c7d8e9`(#503)는 답변 중단을 저장한다. `agent_questions`에 `stopped`(boolean, 기존 `answered` 행은 false로 채움)와 `stop_requested_at`(중단 요청 시각)을 더하고, 답변 열 CHECK에 `stopped`를 포함시켜 `pending`이면 NULL, `answered`면 NOT NULL로 맞춘다. 새 CHECK `agent_questions_stop_requested_check`는 `pending`이 아닌 행에 `stop_requested_at`이 없도록 한다. `agent_answer_records.outcome` CHECK는 `stopped`를 허용한다. downgrade는 결과가 `stopped`인 답변 기록을 지우고 두 열을 떼므로 중단된 답변은 일반 답변으로 읽힌다. 동작은 [활동 에이전트](../domain/activity-agent.md)의 「스트리밍 질문과 답변 중단」을 본다.
- 로컬 적용은 `poe migration-dev`(`alembic upgrade head`)다.

## 활동 배치 전달(Kafka)

근거: [ADR 0006](../../docs/adr/0006-deliver-activity-batches-through-kafka.md), [ADR 0007](../../docs/adr/0007-store-batch-receipts-with-activity-transactions.md), [ADR 0008](../../docs/adr/0008-order-observations-and-transition-existing-timelines.md)

```mermaid
sequenceDiagram
  participant App as 클라이언트
  participant API as API 프로세스
  participant K as Kafka
  participant C as Consumer 프로세스
  participant DB as PostgreSQL
  App->>API: POST /api/v1/activities/batches
  API->>K: 발행(acks=1, idempotence 미사용)
  K-->>API: ACK
  API-->>App: 202 accepted
  K->>C: 메시지(key=accountId)
  C->>DB: receipt·원본·타임라인을 한 트랜잭션에 커밋
```

- API의 `POST /api/v1/activities/batches`는 인증·입력·Device 귀속 확인과 24시간 수락 기간 검사 뒤 배치를 Kafka에 발행하고, 발행 ACK를 받으면 `202`를 돌려준다. 수락 기간 검사는 모든 원본의 `observedAt`이 `수락 시각 − 24시간 ≤ observedAt ≤ 수락 시각`(양 끝 포함, 절대 시간)인지 보며, 서버가 `OUTAGE_START`·`OUTAGE_END`로 설정한 장애 기간 안에 관찰한 원본은 24시간이 지나도 받는다. 하나라도 벗어나면 발행하지 않고 배치 전체를 422 `ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW`로 거절하되, Kafka가 응답하지 않는 동안(`is_reachable()`이 거짓)에는 클라이언트가 기록을 보관하도록 422 대신 503 `ActivityDeliveryUnavailableError`로 응답한다. Device 귀속 404가 먼저다. 직접 처리 경로 `/activities/batches/legacy`도 타임라인 잠금 전에 같은 검사를 하고 아무것도 저장하지 않는다. Consumer는 다시 검사하지 않는다. DB 처리나 Consumer offset commit을 기다리지 않는다. 발행할 수 없거나 ACK가 늦으면 `503`과 `Retry-After: 1`을 돌려주고, 클라이언트는 같은 `batchId`·내용으로 재시도한다.
- 요청 스키마는 DB가 저장할 수 없는 값도 발행 전에 422 `INVALID_ARGUMENT`로 거절한다. 레코드의 문자열 값(`value`·`reason`)은 NUL 문자를 포함할 수 없고(PostgreSQL JSONB·Text가 거부), `sequence`는 0 이상 2^63 − 1 이하, `utcOffsetMinutes`는 −1440 이상 1440 이하다. 오류 `details`의 `loc`은 `["body", "records", i, ...]`로 틀린 원본의 요청 내 순번을 가리키며, 클라이언트는 그 원본만 버리고 남은 원본을 새 `batchId`로 보낸다([src/mosemo/observation/presentation/activities/schemas.py](../../src/mosemo/observation/presentation/activities/schemas.py), [PRD](../../docs/prd/activity-batches.md)).
- Publisher와 Consumer 모두 `acks=1`만 지정하고 producer idempotence는 쓰지 않는 `KafkaBroker`를 쓴다. Consumer 브로커는 더 이상 `consumer_only`가 아니다. 건너뛴 배치를 skipped 토픽에 발행해야 해서 같은 브로커로 Producer도 쓴다. 리더 ACK만 기다리므로 복제본이 둘 이상일 때 리더가 복제 전에 죽으면 202를 받은 배치가 사라질 수 있고, producer 재전송으로 토픽에 생긴 중복은 receipt가 DB에서 막는다([src/mosemo/platform/messaging/runtime.py](../../src/mosemo/platform/messaging/runtime.py)). 메시지 key는 계정 ID라서 같은 계정은 같은 partition으로 모인다.
- 기본 토픽은 `activities.registration-requested`, 건너뛴 배치 토픽(`BATCH_SKIPPED_TOPIC`)은 `activities.registration-requested.skipped`, Consumer group은 `mosemo.activity-batches`다. `BATCH_TOPIC`과 `BATCH_SKIPPED_TOPIC`이 같은 값이면 `BatchDeliveryConfig`의 모델 검증이 거절해, 이 설정을 쓰는 API·Consumer·`replay-skipped`가 모두 시작하지 않는다([src/mosemo/platform/messaging/config.py](../../src/mosemo/platform/messaging/config.py)).
- Consumer 진입점(`poe batch-consumer`, [src/mosemo/entrypoints/consumer/activity_batches.py](../../src/mosemo/entrypoints/consumer/activity_batches.py))은 `BATCH_ENABLED=true`가 아니면 시작하지 않는다. 시작할 때 identity·labels·observation·analytics의 테이블을 매핑하고 analytics handler를 등록한 뒤, 메시지마다 새 세션을 열어 observation의 배치 처리 UseCase를 부른다. 같은 브로커로 만든 `KafkaPublisher(topic=skipped_topic)`를 처리 함수에 넘겨 건너뛴 배치를 보관한다. 처리하지 못한 메시지는 아래 「처리 실패 정책」대로 다룬다.
- 원본 저장은 배치 단위 질의로 묶는다. 키가 비어 있는 원본은 키 조회·INSERT(`create_many`, `ON CONFLICT DO NOTHING`)·기기 순서 확인을 배치당 한 번씩 하므로 이 질의의 SQL 문 수는 원본 수에 따라 늘지 않는다. 이미 쓰인 키, 배치 안에서 키가 겹치는 원본, 동시 저장 경쟁에서 진 원본은 순서대로 한 건씩 판정한다. 연결된 집중 세션은 묶음 확인(`FocusSessionLinks.validate`)에서 세션마다 한 번만 읽고 잠근다. UNIQUE 제약과 중복·충돌 판정, 단일 트랜잭션은 그대로다([ADR 0007](../../docs/adr/0007-store-batch-receipts-with-activity-transactions.md), [src/mosemo/observation/application/batches.py](../../src/mosemo/observation/application/batches.py)).
- 배치 처리는 receipt claim, 원본별 채택·거절, 원본 저장, 관찰 타임라인 갱신, 처리 결과 저장을 하나의 DB 트랜잭션에서 수행한다. receipt의 식별 범위는 `(accountId, deviceId, batchId)`다(ADR 0007). Kafka 경로도 트랜잭션 시작에 계정 advisory 잠금을 잡아(`ProcessActivityBatch`), 집중 세션 행 잠금보다 먼저 얻는 다른 쓰기 경로(legacy 배치·집중 세션 완료)와 같은 순서로 직렬화한다. 잠금 전 Device 귀속·수락 기간 검사는 legacy 경로만 먼저 하고, Consumer에서는 처리기 안에 남는다. 수락 경로(`AcceptActivityBatch`)와 legacy 경로는 Device 귀속 확인 앞에서 `AccountDirectory.ensure_active`를 먼저 불러 삭제됐거나 없는 계정을 `AccountNotFoundError`로 거절한다. 집중 세션 시작·완료도 같은 확인을 한다(완료는 타임라인 잠금 뒤).
- 원본 순서는 같은 Device 안에서는 `sequence`, 여러 Device 사이에서는 `(observedAt, deviceId, sequence, eventId)` 오름차순으로 병합한다(ADR 0008).

### 처리 실패 정책

근거: [ADR 0006](../../docs/adr/0006-deliver-activity-batches-through-kafka.md) 「처리 실패 정책」, [src/mosemo/entrypoints/consumer/activity_batches.py](../../src/mosemo/entrypoints/consumer/activity_batches.py)

분류와 재시도는 Consumer 진입점에 있다. `platform.messaging`의 `MessageConsumer`는 업무 예외를 모르며, 처리 함수가 정상 반환하면 ACK하고 예외가 올라오면 ACK 없이 끝낸다는 계약만 지킨다.

| 종류 | 예외 | 처리 |
| --- | --- | --- |
| 영구 실패 | `InvalidBatchMessageError`, `TerminalBatchError` | 재시도 없이 WARNING 로그 후 ACK, 다음 메시지로 진행. `TerminalBatchError`(업무 규칙 거절)는 다시 처리해도 같으므로 skipped 토픽에 보관하지 않고, `InvalidBatchMessageError`는 보관한다 |
| 일시 실패 | `ActivityTimelineBusyError`, `DBAPIError`, 연결 풀 `TimeoutError`, `OSError` | 같은 메시지를 최초 포함 5회까지 재시도(대기 1·2·4·8초, jitter 없음, 시도마다 새 세션·트랜잭션). 모두 실패하면 ERROR 로그 후 ACK 없이 Consumer 종료. 단 마지막 예외가 SQLSTATE 22·23으로 시작하는 `DBAPIError`이면 skipped 토픽에 보관한 뒤 ERROR 로그(`error_code`=SQLSTATE)를 남기고 ACK하고 건너뛴다 |
| 그 밖의 예외 | 위에 없는 모든 `Exception` | 재시도 없이 skipped 토픽에 보관(`error_code`=예외 타입 이름)한 뒤 ERROR 로그(예외 타입·마지막 프레임만) 후 ACK, 다음 메시지로 진행 |

- 업무 규칙 거절을 뺀 건너뛴 배치는 원문(key·value)을 skipped 토픽에 발행해 보관한다. 헤더 `skipped-topic`·`skipped-partition`·`skipped-offset`·`skipped-error-code`가 원래 위치와 사유를 알려 주고, 로그의 `topic`·`partition`·`offset`으로도 찾는다. 토픽은 파티션 1개, `retention.ms`=30일로 `scripts/init-kafka-topic.sh`와 `infra/kubernetes/kafka-init-job.yaml`이 만든다. 발행 ACK를 받지 못하면(`DeliveryUnavailableError`) ACK 없이 Consumer를 끝내 그 위치에서 재개한다. 같은 Device의 뒤 배치는 보류하지 않는다. 관찰 타임라인이 역순 도착을 재구성하기 때문이다(ADR 0008).
- 보관한 배치는 운영자가 `python -m mosemo.entrypoints.consumer replay-skipped`로 원래 토픽에 다시 넣는다(아래 「건너뛴 배치 다시 넣기」).
- 일시 실패를 다 쓰면 건너뛰지 않고 끝낸다. offset이 그대로라 장애가 풀린 뒤 이어서 처리한다. 예외는 5회째 실패의 `DBAPIError`가 SQLSTATE 22(데이터 예외)·23(무결성 제약 위반)인 경우다(`data_error_code`, `error.orig.sqlstate`가 문자열일 때만). DB가 배치 자체를 거절한 것이라 다시 처리해도 같으므로 건너뛰며, 1~4회째 DB 오류는 SQLSTATE와 관계없이 재시도한다. 연결·교착 같은 나머지 DB 오류는 계속 Consumer를 끝낸다.
- 예외를 잡았을 때 현재 task가 취소 중(`task.cancelling() > 0`)이면 건너뛰거나 재시도하지 않고 그대로 올려, 취소가 다른 예외로 바뀌어도 ACK하지 않는다.
- 로그에는 `operation="activity_batch_consume"`과 메시지 위치를 담고 계정·기기 식별자와 메시지 내용은 넣지 않는다.

### 건너뛴 배치 다시 넣기

근거: [ADR 0006](../../docs/adr/0006-deliver-activity-batches-through-kafka.md), [src/mosemo/entrypoints/consumer/replay.py](../../src/mosemo/entrypoints/consumer/replay.py), [src/mosemo/platform/messaging/transfer.py](../../src/mosemo/platform/messaging/transfer.py)

- 진입점: `python -m mosemo.entrypoints.consumer replay-skipped`. `__main__.py`의 `run(args)`가 하위 명령을 보고 DB 설정을 읽거나 검증하지 않은 채 `replay_skipped_batches`로 간다. 종료 코드는 `main()`이 `SystemExit`로 돌려준다. `BATCH_ENABLED=false`이면 거절한다.
- 이동은 `platform.messaging.transfer.transfer_records(bootstrap_servers, source=, target=)`가 맡는다. Consumer group 없이(`group_id=None`, 자동 커밋 끔) 시작할 때의 파티션별 시작·끝 offset을 잡고, 끝 offset 미만 레코드를 offset 순서로 읽어 key·value만(헤더·파티션 제외) 원래 토픽에 발행한다. 시작한 뒤 들어온 레코드는 건드리지 않는다.
- 발행이 전부 확인된 뒤에만 admin `delete_records`로 각 파티션의 끝 offset 앞을 지운다. 어느 단계든 실패하면 `RecordTransferError`(메시지는 원인 예외의 클래스 이름)가 되어 ERROR 로그(`operation="skipped_batch_replay"`, `outcome="failed"`, `error_code`=원인 클래스 이름, 예 `TimeoutError`·`DeliveryUnavailableError`)와 종료 코드 1로 끝난다. 원인 예외의 메시지·traceback은 로그에 남기지 않는다. 소스 토픽에 레코드가 남아 다음 실행이 처음부터 다시 넣는다(receipt가 이미 처리한 배치를 거른다).
- 성공하면 `transfer_records`가 `TransferResult(moved, unread)`를 돌려주고, 로그에 `replayed`(옮긴 건수)와 `unread`(시작할 때 범위에 있었지만 읽기 전에 사라진 건수)가 남는다. `unread`가 0이면 INFO, 0보다 크면 WARNING이다. 소스 토픽은 트랜잭션·압축을 쓰지 않아 offset이 연속이므로 `unread`는 범위 크기에서 옮긴 건수를 뺀 값이다. 원인은 보관 기간 만료일 수도, 동시에 실행한 다른 `replay-skipped`의 삭제일 수도 있다.
- 읽는 동안 보관 기간이 지나 앞쪽 레코드가 사라져도 읽는 위치가 끝 offset에 닿으면 정상 종료한다. 읽는 위치 조회(`consumer.position`)와 레코드 읽기는 각각 10초(`READ_TIMEOUT_MS`)로 제한되어, 넘으면 `TimeoutError`로 실패하고 아무것도 지우지 않는다(aiokafka의 position 대기는 broker가 끊겨 있으면 끝이 없어 `asyncio.timeout`으로 감쌌다). 명령 전체의 마감 시간은 두지 않는다. 동시 실행은 막지 않아 중복이 생길 수 있다.
- 테스트: `tests/integration/platform/test_record_transfer.py`, `tests/integration/entrypoints/test_skipped_batch_replay.py`.

## 관찰 타임라인 projection

근거: [ADR 0004](../../docs/adr/0004-project-observation-timeline-on-write.md)

- 활동 원본은 보존하고, 관찰 활동 구간과 수집 공백은 쓰기 시 `activity_timeline_segments` 테이블에 projection한다. 조회는 projection을 다시 계산하지 않는다.
- 늦게 도착한 원본도 받아들이며, 영향받는 구간부터 다시 재생해 기존 구간과 수렴할 때까지만 범위를 넓힌다.
- 날짜 경계는 계정의 IANA 시간대로 계산한다.
- ADR 0004의 쓰기 경계 일부는 ADR 0007이, 원본 순서·이력 전환 일부는 ADR 0008이 부분 대체했다. 대체 관계는 [유효한 결정](../decisions/active-decisions.md)에 정리되어 있다.

## 배치 job(APScheduler)

근거: [ADR 0010](../../docs/adr/0010-run-batch-jobs-in-apscheduler-process.md)(실행 경로는 [ADR 0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md)이 부분 대체), [src/mosemo/platform/scheduling.py](../../src/mosemo/platform/scheduling.py), [src/mosemo/entrypoints/batch/registry.py](../../src/mosemo/entrypoints/batch/registry.py)

- 활동 배치(Kafka)와 구분하려고 이 구조는 "batch job"으로 부른다.
- 모든 job은 `entrypoints/batch/registry.py`의 `build_jobs`에 등록하고 이름이 유일해야 한다. `build_jobs`는 job을 만들기 전에 일곱 BC의 테이블을 매핑하고 analytics handler를 등록한다. 현재 등록된 job은 네 개다.

| job | 스케줄 | 하는 일 |
| --- | --- | --- |
| 라벨 제안 job(labeling) | 시작 즉시 전체 훑기 후 5분마다 | 먼저 Gemini 임베딩으로 확정한 활동 문맥의 빠진 임베딩을 채우고(한 번에 최대 100건), `LABEL_PROVIDER`가 고른 제안기(`jev` 기본 TypeSafe Jev, `gemini` Gemini Decisions)로 AI 라벨 제안. `gemini`는 Redis의 공유 호출 한도 안에서만 호출한다 |
| `analytics-daily-stats` | 5분마다, 시작 즉시 1회 | 끝난 날짜의 다시 계산 표시를 선점해 일간 통계를 저장 |
| `analytics-definition-mark` | 없음(`run`으로 손으로 실행) | 정의 version이 바뀐 뒤 옛 정의로 저장된 날짜에 정의 재처리 표시를 씀 |
| `retention-account-purge` | 매일 04:00 KST(`daily_at`, UTC 19:00), 시작 즉시 1회 | 삭제된 계정의 데이터를 지움(observation·labeling·agent·analytics·labels purger를 넘겨 받음) |

- [ADR 0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)에 따라 계정 삭제 job은 analytics가 아니라 `retention` BC가 만들고 `entrypoints/batch/registry.py`에서 등록한다. 삭제는 여러 트랜잭션에 걸쳐 진행하며 중간에 멈추면 다음 실행이 처음 단계부터 다시 한다([계정 데이터 삭제](../domain/account-data-retention.md)). 같은 ADR에 따라 일간 통계 배치는 삭제됨 계정의 다시 계산 표시를 저장 없이 지운다.
- 실행 방식은 두 가지다: `poe batch-jobs serve`(스케줄 있는 job을 주기 실행하는 상시 프로세스)와 `poe batch-jobs run JOB_NAME`(한 번 실행하고 결과를 exit 코드로 알림).
- batch 설정([src/mosemo/entrypoints/batch/config.py](../../src/mosemo/entrypoints/batch/config.py))은 필수 비밀값 `TYPESAFE_API_KEY`(라벨 제안기용)와 `GOOGLE_API_KEY`(Gemini 활동 임베딩용)를 둘 다 `SecretStr`로 읽고(엔진과 관계없이 둘 다 필수), `LABEL_PROVIDER`(`jev` 기본·`gemini`, 그 밖의 값은 시작 시 실패)와 함께 설정 객체째 `build_jobs(session_factory, config=, redis_client=)`에 넘기고(`create_label_proposal_job`이 제안기와 한도를 조립), `ANALYTICS_REPROCESS_PER_RUN`(기본 600, 0이면 정의 재처리 중지, 음수 거절)을 읽는다. `ANALYTICS_TEST_WAIT_*`는 테스트 전용이다. `REDIS_URL`은 `LABEL_PROVIDER=gemini`일 때만 필수여서 없으면 설정 검증이 시작 때 실패하고(`hide_input_in_errors`로 오류에 키가 나오지 않음), `GEMINI_DECISION_REQUESTS_PER_MINUTE`(기본 150, 1 이상)와 `GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE`(기본 40000, 1000 이상)가 분당 한도다. `__main__.py`는 gemini일 때만 `create_redis_client`로 클라이언트를 만들고 종료 때 `aclose()`한다.
- job은 `JobReport`(로그에 붙일 카운터 `fields`, 예외 없이 실패한 실행을 알리는 `failed`)를 돌려줄 수 있다. 카운터는 결과 로그 한 줄(`batch job completed`/`batch job failed`)에 더해지고, `failed=True`면 실패 로그를 남기고 실패로 판정한다.
- 스케줄러는 UTC `AsyncIOScheduler`이며 모든 job에 `max_instances=1`, `coalesce=True`, `misfire_grace_time=None`을 적용한다. 종료할 때는 실행 중 job을 취소하고 최대 10초 기다린다.
- 상시 프로세스는 단일 인스턴스를 가정하며 분산 잠금이 없다.

## Redis(로그인 세션·인가 코드·모델 호출 한도)

근거: [ADR 0020](../../docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md), [docker-compose.yml](../../docker-compose.yml), [model_call_limits.py](../../src/mosemo/labeling/infrastructure/model_call_limits.py)

- 업무 데이터의 원본은 PostgreSQL이다. ADR 0020은 잃어도 다시 만들 수 있는 값(로그인 세션 30일, 일회용 인증 코드 60초, 분 단위 모델 호출 한도)만 Redis에 두기로 했다. 모든 키에 만료를 두고 `maxmemory-policy noeviction`으로 세션이 조용히 밀려나지 않게 한다.
- Redis를 쓸 수 없으면 인증이 필요한 API·로그인·토큰 갱신은 503으로 거절하고, 라벨 제안 job은 모델을 호출하지 않고 다음 실행으로 넘기며 시도 횟수는 늘리지 않는다.
- 반영된 것은 로컬 `docker-compose.yml`의 `redis` 서비스(`redis:7.0-alpine`, 루프백 6379, `redis-cli ping` healthcheck), batch의 모델 호출 한도, API의 로그인 세션·일회용 인가 코드다. AWS 배포 위치는 정하지 않았다.
- 로그인 세션([login_sessions.py](../../src/mosemo/identity/infrastructure/login_sessions.py))은 세션 ID별 해시(`mosemo:login-session:{id}`: 계정 ID와 현재 리프레시 토큰의 digest)와 계정별 세션 ID 집합(`mosemo:account-login-sessions:{계정}`)으로 저장한다. 리프레시 회전은 Lua script가 저장된 digest가 제시된 digest와 같을 때만 새 digest로 바꾸고, 다르면(재사용) 세션을 지우며, 세션이 없으면 만들지 않는다. 계정 삭제 요청은 집합으로 그 계정의 세션을 모두 지운다. 일회용 인가 코드는 `AuthorizationCodeStore`가 코드 digest를 키로 TTL과 함께 저장한다. 이전 native 인가 코드의 PostgreSQL 테이블은 마이그레이션 `a5b6c7d8e9f0`이 삭제했다.
- 클라이언트(`platform.redis.client.create_redis_client`)는 소켓·연결 타임아웃 2초, 재시도 없음이라 장애가 한 실행을 오래 붙잡지 않는다. 만들 때는 접속하지 않는다.
- `RedisModelCallLimiter`는 모델별 키 `mosemo:model-rate-limit:{model}`의 sorted set에 슬라이딩 윈도(60초)로 호출을 기록한다. 예약 Lua script(`#!lua`라 Redis 7.0 이상 필요, 메모리가 가득 차면 쓰기를 거절)가 Redis `TIME`을 기준으로 오래된 항목을 지우고 요청 수와 입력 토큰 합이 모두 한도 안일 때만 항목(`{예약 ID}:{토큰}`)을 추가한다. 예약 때는 입력 토큰 1000을 잡고, 답을 받으면 `record`가 같은 점수로 실제 토큰 수로 바꾼다. 한도가 차면 가장 오래된 항목이 빠질 때까지 기다리되 누적 대기가 `max_wait`(60초)를 넘길 것 같으면 `SuggestionRateLimitedError`를 낸다.
- Redis 오류는 예약에서 `SuggestionRateLimitedError`로 바뀌어(경고 로그에는 예외 타입만) 모델을 부르지 않고 시도를 돌려준 뒤 그 실행을 멈추며, `record` 오류는 로그만 남기고 예약 토큰이 유지된다.
- 한도 테스트: `tests/integration/labeling/test_model_call_limiter.py`, `test_label_proposal_rate_limit.py`(실제 Redis, `requires_redis`).

## 관련 페이지

- [현재 구조](current-structure.md)
- [유효한 결정](../decisions/active-decisions.md)
- [AWS EKS 랩과 측정 세션](../operations/aws-eks-lab.md)
