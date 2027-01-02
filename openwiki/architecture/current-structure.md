---
type: architecture
title: 현재 구조
description: Mosemo 서버의 Bounded Context(identity·labels·observation·labeling·analytics·agent·retention), 공용 패키지(shared·platform), 조립 루트(entrypoints)의 책임과 import 경계를 정리한다.
tags: [architecture, bounded-context, layering, import-linter]
verified:
  - by: openwiki/0.9.0
    at: 2027-01-02T11:39:26.842Z
sources:
  - id: openwiki-source-362e06c30ccfdafd87339cb0
    resource: repo://ARCHITECTURE.md
  - id: openwiki-source-92b226f1fc2791fa3f0e90f2
    resource: repo://docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md
  - id: openwiki-source-25b125fb2afb2eea7aaaf3a1
    resource: repo://docs/adr/0017-delete-account-data-in-a-retention-context.md
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-931dd89ecb8ffe2d5c7f1d0e
    resource: repo://src/mosemo/agent/bootstrap.py
  - id: openwiki-source-375e44f7a4a0439d8ae64119
    resource: repo://src/mosemo/AGENTS.md
  - id: openwiki-source-bb13b9e59ba576c7f5d03355
    resource: repo://src/mosemo/analytics/application/purge.py
  - id: openwiki-source-e650be5fbac67192522ee23b
    resource: repo://src/mosemo/analytics/bootstrap.py
  - id: openwiki-source-952434c716093a656d999b64
    resource: repo://src/mosemo/analytics/public.py
  - id: openwiki-source-dc474aa9e915a73b11ead181
    resource: repo://src/mosemo/entrypoints/api/config.py
  - id: openwiki-source-6cee5734b0ac2e4c9346952b
    resource: repo://src/mosemo/entrypoints/api/contexts.py
  - id: openwiki-source-183010fe25587e212f53c913
    resource: repo://src/mosemo/entrypoints/api/main.py
  - id: openwiki-source-6a98d79ef2a8a1d086eeb03e
    resource: repo://src/mosemo/entrypoints/api/middleware.py
  - id: openwiki-source-dc50021d96828d2216d68a20
    resource: repo://src/mosemo/entrypoints/api/openapi.py
  - id: openwiki-source-4f7e1a54ac18078c53e2bab7
    resource: repo://src/mosemo/entrypoints/api/routes.py
  - id: openwiki-source-b6bd642164e0d8070a6cc270
    resource: repo://src/mosemo/entrypoints/batch/registry.py
  - id: openwiki-source-49edb45749484c6263cb7a12
    resource: repo://src/mosemo/identity/application/accounts.py
  - id: openwiki-source-edb6e6a365c40ef37f1d86c7
    resource: repo://src/mosemo/identity/application/sign_in.py
  - id: openwiki-source-1087f812e8d6e8371d39eac2
    resource: repo://src/mosemo/identity/presentation/auth/router.py
  - id: openwiki-source-f91fc7b22033044b5d80a841
    resource: repo://src/mosemo/identity/public.py
  - id: openwiki-source-8c84f335bb02f1d59026f884
    resource: repo://src/mosemo/labeling/application/proposals.py
  - id: openwiki-source-e6e8f80bbf7db4570b02d33f
    resource: repo://src/mosemo/labeling/application/purge.py
  - id: openwiki-source-ecc61ca58fb11d2321ca08b6
    resource: repo://src/mosemo/labeling/bootstrap.py
  - id: openwiki-source-47ff97d975b628f889abef0b
    resource: repo://src/mosemo/labeling/domain/proposals.py
  - id: openwiki-source-4301dd41ce62e8f69731d732
    resource: repo://src/mosemo/labeling/domain/suggestions.py
  - id: openwiki-source-1793e9c4bfadc5f430197adc
    resource: repo://src/mosemo/labeling/domain/thresholds.py
  - id: openwiki-source-f96417141b72eeb91b0969b7
    resource: repo://src/mosemo/labeling/infrastructure/embeddings.py
  - id: openwiki-source-0fd982e63e88ac7d0c67e0a1
    resource: repo://src/mosemo/labeling/infrastructure/model_call_limits.py
  - id: openwiki-source-4e01244d23d25e9004a2cae1
    resource: repo://src/mosemo/labeling/infrastructure/suggestions.py
  - id: openwiki-source-56a4fc793cd320cb0d3cbb20
    resource: repo://src/mosemo/labeling/public.py
  - id: openwiki-source-2691a9eb707c0808b4313343
    resource: repo://src/mosemo/labels/public.py
  - id: openwiki-source-835f357093b23e043b9345a3
    resource: repo://src/mosemo/observation/public.py
  - id: openwiki-source-4fdb3a97131f1d805ca73807
    resource: repo://src/mosemo/retention/public.py
  - id: openwiki-source-abb70e94f31522099fd20f17
    resource: repo://tests/unit/agent/test_answer_model.py
  - id: openwiki-source-fe1140fea79716d25a3b3efa
    resource: repo://tests/unit/harness/test_assembly_roots.py
generated: { by: "claude-code", at: "2027-01-02T11:39:26.842Z" }
---

# 현재 구조

이 페이지는 [ARCHITECTURE.md](../../ARCHITECTURE.md)와 [src/mosemo/AGENTS.md](../../src/mosemo/AGENTS.md)를 요약한다. 두 문서와 다르면 원본이 맞다. 구조의 근거 결정은 [ADR 0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md)과 이를 부분 대체한 [ADR 0015](../../docs/adr/0015-group-entrypoints-and-platform-packages.md)·[ADR 0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md)이다.

## 한눈에 보기

애플리케이션 코드는 `src/mosemo/` 아래 열 개 최상위 패키지로 나뉜다.

| 패키지 | 종류 | 책임 |
| --- | --- | --- |
| `identity` | BC | 계정, 로그인·토큰, 계정에 등록된 앱 설치(Device) |
| `labels` | BC | 계정의 라벨 목록, 가입 시 기본 라벨 |
| `observation` | BC | 활동 레코드, 관찰 타임라인 투영과 조회, 집중 세션 |
| `labeling` | BC | 라벨 확정·정정(확정 구간의 활동·장소 기록), AI 라벨 제안(`LABEL_PROVIDER`로 고르는 TypeSafe Jev 또는 Gemini Decisions 제안기, 확률·강도·근거 저장)과 제안 job, 계정별 제안 임계값, 라벨 타임라인 |
| `analytics` | BC | 활동 분석 조회(일간 통계·세션 분석), 다시 계산 표시, 일간 통계 저장과 배치 job |
| `agent` | BC | 활동 에이전트의 대화·질문 처리, 사용량 정책, 답변 기록, 모델 호출, `/api/v1/agent` API. 동작은 [활동 에이전트](../domain/activity-agent.md) |
| `retention` | BC | 삭제된 계정의 데이터 삭제 job과 삭제 기록(`presentation` 없음). 동작은 [계정 데이터 삭제](../domain/account-data-retention.md) |
| `shared` | 공용 커널 | 둘 이상의 BC가 쓰고 업무 의미가 없는 것(domain·application·presentation) |
| `platform` | 실행 기반 | 로깅·시계·provider·스케줄링, `database/`(설정·엔진·매핑·트랜잭션), `messaging/`(Kafka 어댑터), `redis/`(Redis 클라이언트 생성 `create_redis_client`) |
| `entrypoints` | 조립 루트 | 프로세스마다 하나: `api/`(FastAPI), `consumer/`(활동 배치 Consumer), `batch/`(배치 job) |

프로세스·DB·Postgres 스키마는 하나다. BC 분리는 논리 분리(ADR 0011의 L1)이며, BC 사이 외래키와 한 트랜잭션 안의 BC 간 호출은 허용된다.

## labeling의 제안 임계값

- 계정마다 `SuggestionThreshold` aggregate 하나가 있다. 초기값은 0.70이고 0.50~0.99 범위에서 하루에 최대 한 단계 움직인다([thresholds.py](../../src/mosemo/labeling/domain/thresholds.py)).
- 평가는 계정의 하루(현지 시각 04:00 시작)가 바뀐 뒤 새 확인이 있을 때만 한다. 확인된 강한 제안 최근 100건 중 20건 이상이어야 하며, 틀린 비율이 5%를 넘으면 0.03 올리고 3% 미만이면 0.01 내린다.
- 제안의 강도는 임계값으로 정한다. 미분류 답은 강도가 없고, 확률이 없는 복사 제안은 강함이며, 그 밖에는 확률이 임계값 이상이면 강함·미만이면 약함이다. 제안에는 `confidence`·`threshold`·`strength`·`basis`(`copy`·`personal`·`general`)가 저장된다([proposals.py](../../src/mosemo/labeling/domain/proposals.py)).
- 제안 job은 batch 설정의 `LABEL_PROVIDER`(`jev` 기본, `gemini`, 그 밖의 값은 시작 시 실패)로 제안기를 고른다. `jev`는 `TYPESAFE_API_KEY`로 `JevLabelSuggester`를, `gemini`는 `GOOGLE_API_KEY`로 `GeminiLabelSuggester`를 만든다(`create_label_suggester`, [bootstrap.py](../../src/mosemo/labeling/bootstrap.py)). 제안기 호출은 `SuggestionCall`이 감싸며, `gemini`일 때만 Redis로 모든 batch 프로세스가 공유하는 `ModelCallLimiter`(`RedisModelCallLimiter`)를 거친다. 호출 전에 `reserve`, 답을 받은 뒤 실제 입력 토큰으로 `record`하며 트랜잭션 밖에서 부른다. 한도가 막거나 Redis를 쓸 수 없으면 `SuggestionRateLimitedError`가 나 시도를 돌려주고 그 실행을 멈춘다. `jev`는 한도 없이 바로 호출한다. 예시는 `ConfirmedExampleSelector`가 고른다. 같은 job은 `GOOGLE_API_KEY`로 `GeminiActivityEmbedder`도 만들어, 매 실행 앞에서 `FillActivityEmbeddings`(한 번에 최대 100건, 삭제 요청 계정 제외)로 확정한 활동 문맥의 빠진 임베딩을 `ActivityEmbeddingStore`에 채운 뒤 `SweepLabelProposals`를 돌린다(`label_proposal_run`). 채우기 실패는 로그만 남기고 던지지 않는다. 같은 `GeminiActivityEmbedder`는 제안 쪽에도 넘겨져(`label_proposals(suggester, embedder, limiter=...)`), 처음 보는 앱·사이트(R5)이고 활동 문맥이 기록된 최근 확정이 있으면 `ProposeLabel`이 대상 활동 문맥의 임베딩(저장된 것, 없으면 트랜잭션 밖에서 새로 만들어 저장)으로 `SimilarConfirmationQuery`를 돌려 유사 확정 예시(R8)를 고르고 제안기 입력의 `similar_examples`(최대 6개)로 넘긴다. 후보는 계정의 최근 확정 2000건 안에서 활동 문맥별 최신 확정이며, 문자 겹침(`pg_trgm similarity`) 순위와 임베딩 코사인 거리 순위를 `1/(60+순위)`로 합쳐 상위 20건을 뽑는다. 임베딩 생성이 실패하면 경고만 남기고 문자 겹침 순위만 쓴다([proposals.py](../../src/mosemo/labeling/application/proposals.py)).
- 제안기(`JevLabelSuggester`·`GeminiLabelSuggester`)가 HTTP 429로 답하거나 모델 호출 한도가 호출을 보내지 않으면 실패 시도가 아니라 `SuggestionRateLimitedError`를 던진다. `ProposeLabel`은 별도 트랜잭션에서 `ProposalAttempts.release`로 잡았던 시도를 돌려주고(시도 횟수 1 감소, 임대 해제, 타임라인 잠금 없이 제안 행 잠금만 사용) 오류를 다시 던진다. `SweepLabelProposals`는 경고만 남기고 그 실행을 멈추며 다음 예약 실행이 이어 간다. 돌려준 제안은 대기 상태로 보인다. 그 밖의 오류는 기존대로 세 번 시도 한도를 센다([proposals.py](../../src/mosemo/labeling/application/proposals.py), [suggestions.py](../../src/mosemo/labeling/domain/suggestions.py)).
- 확정 활동 문맥의 임베딩은 `ActivityEmbeddingStore`가 `label_activity_embeddings`(768차원 pgvector, 계정·활동당 한 행)에 저장·조회한다. 이미 있는 활동은 기존 행을 유지하고, 임베딩이 없는 확정 활동은 `list_missing`이 고른다([embeddings.py](../../src/mosemo/labeling/infrastructure/embeddings.py)).

## BC 사이 의존 방향

```mermaid
graph LR
  retention --> agent --> analytics --> labeling --> observation --> labels --> identity
```

- 왼쪽 BC만 오른쪽 BC를 import한다(건너뛴 import 허용). 상류 BC가 하류의 변경을 알아야 하면 import하지 않고 도메인 이벤트로 알린다([ADR 0012](../../docs/adr/0012-notify-cross-context-changes-with-in-process-domain-events.md)).
- 다른 BC 코드는 그 BC의 `public.py`로만 쓴다. 다른 BC의 테이블은 조회·조인하지 않고, 여러 BC 데이터가 필요하면 애플리케이션에서 조립한다.
- `pyproject.toml`의 `bounded contexts: retention > agent > analytics > labeling > observation > labels > identity` `layers` 계약이 이 방향을 강제한다.

## retention BC와 계정 삭제 협력자

[ADR 0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)(accepted)에 따라 계정 데이터 삭제를 맡는 BC `retention`이 가장 위에 구현돼 있고, [ADR 0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md)을 부분 대체한다. [ADR 0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md)이 `agent`를 retention과 analytics 사이에 더해 의존 방향은 `retention → agent → analytics → labeling → observation → labels → identity`이며 import 계약도 이에 맞춰 있다. 삭제 순서는 retention이 알고, 각 BC는 "이 계정의 내 표에서 한 묶음을 지운다"는 공개 협력자만 `public.py`로 내놓는다. retention의 `public.py`는 다른 BC에 공개하는 것이 없고, `bootstrap.py`가 `map_tables()`, `create_account_data_eraser`, `create_account_purge_job`(job `retention-account-purge`)을 조립 루트에 준다. 삭제 흐름은 [계정 데이터 삭제](../domain/account-data-retention.md)를 본다.

협력자는 각 BC의 `public.py`에 있다.

- `agent`: `AgentPurger`(대화와 답변 기록 삭제, `create_agent_purger()`)
- `analytics`: `AnalyticsPurger`. 일간 통계·다시 계산 표시를 `batch_size` 단위로 지우고 지운 행 수를 돌려준다. 호출자의 트랜잭션 안에서 동작하고, 0이 될 때까지 호출자가 반복한다.
- `labeling`: `LabelingPurger`(확정·제안에 더해 계정별 제안 임계값과 활동 임베딩도 지운다), `labels`: `LabelPurger`, `observation`: `ObservationPurger`
- `identity`: 계정 삭제 요청 API와 삭제 표시(`deleted_at`), `AccountDirectory`의 삭제된 계정 목록 조회(`DeletedAccount`)

삭제 표시를 받은 계정은 retention이 지우기 전에도 이미 차단된다.

- `AccountDirectory`의 모든 메서드(`ensure_active`, `get_timezone` 등)와 기기 조회는 삭제된 계정을 없는 계정처럼 보고 `AccountNotFoundError`를 낸다. 다른 BC의 UseCase는 계정 확인을 거쳐 같은 오류를 받는다.
- `POST /auth/token`은 삭제된 계정의 인가 코드에 `AUTH_ACCOUNT_DELETION_PENDING`(403)을 돌려준다. 인가 코드는 Redis에 있으므로 먼저 코드를 조회하고 `AccountQuery.exists`로 활성 계정을 확인한다. 활성 계정이 없으면 코드를 소비하지 않고 남기며(`AccountDeletionPendingError`), 활성 계정을 확인한 뒤에야 `consume`으로 한 번만 소비한다.

## analytics BC의 조립

`analytics`는 가장 위 BC다. 하류 BC(identity·observation·labeling)의 `public.py`만 읽고, 그 BC들은 analytics를 모른다. 동작은 [활동 분석](../domain/activity-analytics.md)을, 설계 근거는 [ADR 0016](../../docs/adr/0016-compute-activity-analytics-on-read-and-store-daily-stats.md)을 본다.

[bootstrap.py](../../src/mosemo/analytics/bootstrap.py)가 조립 루트에 주는 입구는 다음과 같다.

| 입구 | 하는 일 |
| --- | --- |
| `map_tables()` | `analytics_definitions`·`analytics_daily_markers`·`analytics_daily_stats`를 매핑한다 |
| `register_handlers(dispatcher, *, timeline, accounts, focus_sessions, clock)` | `TimelineChanged`·`LabelConfirmed`·`FocusSessionCompleted`·`AccountTimezoneChanged`에 다시 계산 표시 handler를 구독한다 |
| `Analytics(...)` | 조회 UseCase(`GetDailyStats`, `GetFocusSessionAnalysis`)와 `router()`, 배치용 `refresh_daily_stats()`를 만든다 |
| `create_daily_stats_job`, `create_definition_mark_job` | batch 프로세스의 `analytics-daily-stats`·`analytics-definition-mark` job |

analytics `bootstrap.py`는 다른 BC의 `bootstrap.py`를 import할 수 없으므로 `ObservationTimeline`·`AccountDirectory`·`FocusSessionLog`·`LabelConfirmationDirectory` 같은 협력자를 조립 루트가 만들어 넘긴다. `public.py`는 오류 코드 `AnalyticsErrorCode`, 삭제 협력자 `AnalyticsPurger`에 더해 agent가 쓰는 기간 집계 협력자 `PeriodLapseReader`·`PeriodStatsReader`와 그 값 객체(`Period`, `LapsePattern`, `PeriodUsage` 등)를 공개한다. `Analytics`는 이 둘을 `period_lapses`·`period_stats`로 내놓는다.

세 조립 루트(API `contexts.py`, consumer `activity_batches.py`, batch `registry.py`)는 모두 `analytics_bootstrap.map_tables()`를 부르고, 각자 `register_analytics_handlers(...)` 함수로 협력자를 만들어 `analytics_bootstrap.register_handlers(...)`를 호출한다. `tests/unit/harness/test_assembly_roots.py`는 세 루트가 이 등록 함수를 정의만 하지 않고 실제로 부르는지 검사한다. 한 프로세스라도 빠지면 그 프로세스의 원천 변경이 다시 계산 표시를 조용히 잃기 때문이다.

## agent BC의 조립

`agent`는 analytics 바로 위 BC이며 identity(`AccountDirectory`)·labels(`LabelCatalog`)·analytics(`PeriodLapseReader`·`PeriodStatsReader`)의 `public.py`만 읽는다. 동작과 설계는 [활동 에이전트](../domain/activity-agent.md)와 [ADR 0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md)을 본다. [bootstrap.py](../../src/mosemo/agent/bootstrap.py)는 `map_tables()`, `AgentQuestions`, 활동 조회 `create_activity_lookups(...)`, 모델 이름·상한을 담는 순수 타입 `AgentConfig`, `create_agent_purger()`를 조립 루트에 준다. `AgentQuestions`는 세션 팩토리(`sessions`)를 받아 답변 작업(`AnswerJob`)이 자기 세션을 열게 하고, `ask_question`·`stream_question`·`stop_answer`·`router(...)`로 질문·스트리밍 질문·답변 중단·대화 라우트를 만든다. 실행 중인 답변 작업은 `AnswerTasks`가 쥐며 `wait_for_answers()`·`cancel_answers()`로 기다리거나 취소한다(API 종료 시 `AGENT.cancel_answers()`). API 프로세스만 라우터를 붙이고, batch 프로세스는 purger만 쓴다.

## BC 내부 구조

BC 루트에는 세 파일만 둔다.

- `public.py`: 다른 BC와 조립 루트가 쓰는 공개 입구
- `bootstrap.py`: 조립 루트와 Alembic 전용. 테이블 매핑 함수(`map_tables`)와 BC 객체 그래프를 제공한다
- `__init__.py`: docstring만 허용

나머지 코드는 계층 폴더 네 개에 둔다. 의존 방향은 presentation → application → infrastructure → domain이며, presentation은 infrastructure를 직접 import하지 않는다.

| 역할(위치) | 요약 |
| --- | --- |
| router(`presentation`) | HTTP 입출력만 바꾸고 UseCase의 `execute`만 호출한다. 공개 오류는 BC 오류 코드의 `ApiException`으로 바꾼다 |
| Mapper(`presentation`) | 요청 스키마와 엔티티·입출력 값 사이의 상태 없는 변환 |
| UseCase(`application`) | 유스케이스 하나에 클래스 하나, 공개 메서드는 `async def execute`만. 쓰기는 `unit_of_work`, 읽기는 `read_snapshot`, 여러 조회가 한 스냅샷을 봐야 하는 읽기는 `consistent_snapshot`으로 트랜잭션을 연다 |
| 공개 협력자(`application`) | 다른 BC의 UseCase가 자기 트랜잭션 안에서 부르는 입구. 첫 인자로 `db_session`을 받고 트랜잭션을 열지 않는다 |
| Repository(`infrastructure`) | aggregate root 하나를 통째로 불러오고 저장한다. 판단과 트랜잭션은 하지 않는다. 동시 생성은 `get_or_create`, 여러 건 생성은 `create_many`의 `ON CONFLICT DO NOTHING`으로 처리한다 |
| Query(`infrastructure`) | 읽기 모델을 읽고 데이터를 바꾸지 않는다 |
| 엔티티(`domain`) | dataclass aggregate와 값 객체. SQLAlchemy·FastAPI·Pydantic을 import하지 않는다 |

자세한 규칙은 [src/mosemo/AGENTS.md](../../src/mosemo/AGENTS.md) 「역할 규칙」을 본다. 영속화와 트랜잭션 헬퍼는 [영속성·메시징·배치 실행](persistence-and-messaging.md)에서 다룬다.

## 조립 루트와 설정

`entrypoints/{api,consumer,batch}`는 BC의 `bootstrap.py`·`public.py`만 import해서 객체 그래프를 만든다. retention은 batch 프로세스([registry.py](../../src/mosemo/entrypoints/batch/registry.py))만 조립하며, 거기서 `retention-account-purge` job에 agent·analytics 등 BC의 purger를 넘긴다. 예를 들어 API 프로세스는 [src/mosemo/entrypoints/api/contexts.py](../../src/mosemo/entrypoints/api/contexts.py)에서 여섯 BC(identity·labels·observation·labeling·analytics·agent)의 테이블을 매핑하고 labels·analytics의 이벤트 handler를 등록한 뒤, `Identity` → `Labels` → `Observation` → `Labeling` → `Analytics` → `AgentQuestions` 순서로 하류 BC의 공개 객체(`account_directory`, `label_catalog`, `observation_timeline` 등)를 상류 BC 생성자에 넘긴다. Observation 옆에는 활동·집중 세션 라우터가 공유하는 `ObservationAcceptance`(서버 시각과 선택적 장애 기간)도 조립한다. 장애 기간은 `config.py`의 `OutageSettings`(`OUTAGE_START`·`OUTAGE_END`, 시간대를 포함한 ISO 8601, 둘 다 있거나 둘 다 없어야 함)가 읽어 `period()`로 넘긴다. `AgentQuestions`에는 analytics의 `period_lapses`·`period_stats`로 만든 활동 조회와 `get_session_factory()`도 넘긴다. 라우터는 [src/mosemo/entrypoints/api/routes.py](../../src/mosemo/entrypoints/api/routes.py)에서 `/api/v1` 아래에 묶이며, analytics 라우터는 `/api/v1/analytics`, agent 라우터는 `/api/v1/agent` 아래에 붙는다.

설정은 ADR 0015 「설정 소유 규칙」을 따른다. 각 진입점의 `config.py`가 자기 프로세스의 환경 변수만 읽고, BC는 설정 모듈(`platform.database.config`, `platform.messaging.config`)을 import하지 않는다. 필요한 값은 BC `bootstrap.py`가 정의한 순수 타입(예: identity의 `IdentityConfig`, agent의 `AgentConfig`)으로 조립 루트가 넘긴다. agent 설정(`AGENT_MODEL` 등)은 API 진입점 `config.py`의 `AgentSettings`가 읽고, `MOSEMO_ENV=prod`에서는 모델 `test`를 거부한다. 답변 모델 제공자 SDK 중 `anthropic`은 `pyproject.toml`에서 `>=1.8.0,<2`로 직접 고정한다. `pydantic-ai-slim` 2.48.0이 `BetaMessageParam`을 TypedDict로 호출하는데 anthropic 2.0.0부터는 Union 별칭이라 모든 Anthropic 요청이 실패하기 때문이다. `tests/unit/agent/test_answer_model.py`가 mock transport(`httpx2.MockTransport`)로 Anthropic 요청 매핑과 답변 초안·중단 동작을 검증한다.

## API 요청 본문 제한

API 프로세스는 [middleware.py](../../src/mosemo/entrypoints/api/middleware.py)의 `RequestBodyLimitMiddleware`로 활동 배치(`POST /api/v1/activities/batches`, `/batches/legacy`)를 뺀 모든 HTTP 요청의 본문을 256KiB(`REQUEST_BODY_LIMIT`)까지만 받는다. 청크를 모으다 한도를 넘으면 앱을 부르지 않고 `413 REQUEST_BODY_TOO_LARGE`(`CommonErrorCode`) 오류 envelope를 돌려주고, 경로가 no-store 대상이면 `Cache-Control: no-store`도 붙인다. 배치 경로는 기존 `BatchBodyLimitMiddleware`가 따로 제한하며, 두 미들웨어는 `is_batch_body_request`로 같은 경로 판정을 공유한다. [main.py](../../src/mosemo/entrypoints/api/main.py)는 이 미들웨어를 `RedactSensitiveQueryStringMiddleware`보다 안쪽에 등록해 413에서도 콜백 쿼리가 지워지게 한다. 공개 OpenAPI는 `_document_body_limit`이 요청 본문을 받는 operation(배치 제외)에만 413 응답을 선언한다. 이 미들웨어는 `shared` 오류 계약을 쓰므로 `pyproject.toml`의 import-linter 계약 `source_modules`에도 올라 있다.

## API 문서 노출과 `/health`

[main.py](../../src/mosemo/entrypoints/api/main.py)의 `create_app`은 `config.app_env == "prod"`이면 `openapi_url=None`으로 앱을 만든다. FastAPI는 스키마 URL이 없으면 `/docs`·`/redoc`도 제공하지 않으므로 운영 환경에서는 API 문서가 모두 숨겨지고, 그 밖의 환경에서는 `/openapi.json`이 열린다. 별도로 `/health` 경로를 `include_in_schema=False`로 등록한다. 이 핸들러는 프로세스가 HTTP에 응답하는지만 확인하며 DB·Redis는 보지 않는다. 동작은 `tests/integration/entrypoints/test_api_docs_exposure.py`가 검증한다.

## Redis 도입 결정(ADR 0020)과 현재 상태

[ADR 0020](../../docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md)(accepted)은 모델 호출 한도와 로그인 세션·일회용 인증 코드를 Redis에 두기로 했다. PostgreSQL은 업무 데이터의 원본으로 남고 Redis에는 잃어도 다시 만들 수 있는 값만 둔다. 접속은 `mosemo.platform.redis`의 `create_redis_client`(타임아웃 2초, 재시도 없음)가 만들고 조립 루트만 쓴다. 조립 루트가 클라이언트를 BC `bootstrap.py`에 넘기고 저장 방식은 각 BC의 infrastructure가 구현하며, domain·application·`shared`는 Redis를 import하지 않는다.

현재 Redis를 쓰는 곳은 두 프로세스다([README.md](../../README.md) 「Local Redis」).

- **API 프로세스**: 항상 `REDIS_URL`(필수, `ApiConfig.redis_url`)로 클라이언트를 만들며 이 값이 없으면 시작하지 않는다. 생성은 연결하지 않고 앱 lifespan이 닫는다. identity infrastructure의 `AuthorizationCodeStore`가 일회용 인가 코드를, `LoginSessionStore`가 로그인 세션을 둔다. `POST /auth/token`이 코드를 15분 액세스 토큰과 30일 리프레시 토큰(로그인 세션 하나)으로 바꾸고, `POST /auth/refresh`가 리프레시 토큰을 회전하며, `POST /auth/logout`이 세션을 끝낸다. Redis를 쓸 수 없으면 이 엔드포인트와 인증이 필요한 모든 API가 503 `AUTH_SESSION_UNAVAILABLE`을 돌려준다. native 인가 코드의 PostgreSQL 테이블은 마이그레이션 `a5b6c7d8e9f0`으로 지워졌다.
- **batch 프로세스**: `LABEL_PROVIDER=gemini`일 때만 `REDIS_URL`로 클라이언트를 만들고(`jev`는 Redis 없이 동작), labeling infrastructure의 `RedisModelCallLimiter`가 `gemini-decision-2`의 분당 요청·입력 토큰 한도를 모든 batch 프로세스가 함께 지키게 한다.

로컬 `docker-compose.yml`의 `redis` 서비스는 `redis:7.0-alpine`, `--maxmemory-policy noeviction`, 루프백 6379이다.

## 강제 방법

규칙은 문서만이 아니라 도구로 강제된다.

- `poe lint-imports`: `pyproject.toml`의 `[tool.importlinter]` 계약. BC 사이 `layers` 계약, BC마다 계층·외부 import 제한 계약(analytics·agent·retention 포함), `shared`·`platform`이 BC와 진입점을 import하지 않는 계약, 일곱 BC 모두에 대한 `bounded contexts do not import entrypoints`·`bounded contexts do not import settings modules` 계약, `apscheduler`는 `platform.scheduling`만·`faststream`·`aiokafka`는 `platform`만 import하는 계약이 있다.
- `.codex/skills/verification/scripts/validate_architecture.py`, `validate_conventions.py`와 `tests/unit/harness/`가 나머지 구조 규칙을 검사한다.
- Ruff `TID251`이 `DeclarativeBase`·`mapped_column` 재도입을 막는다.

새 BC를 추가하면 BC 계약, BC 사이 `layers` 계약의 자리, `bounded contexts do not import entrypoints` 계약의 `source_modules`를 함께 추가해야 한다([AGENTS.md](../../AGENTS.md) 「빌드와 검증」).

## 관련 페이지

- [영속성·메시징·배치 실행](persistence-and-messaging.md)
- [유효한 결정](../decisions/active-decisions.md)
- [활동 분석](../domain/activity-analytics.md)
- [활동 에이전트](../domain/activity-agent.md)
