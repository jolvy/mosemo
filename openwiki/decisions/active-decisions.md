---
type: decision-index
title: 유효한 결정
description: docs/adr의 ADR 중 앞부분 status가 accepted인 유효한 결정 목록과, 전체 대체(0002 → 0004)·부분 대체 관계 관계를 원본 ADR 링크와 함께 정리한다.
tags: [adr, decisions, supersession]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-26T03:12:05.484Z
sources:
  - id: openwiki-source-8037e2358a2c4f9b2c722a11
    resource: repo://AGENTS.md
  - id: openwiki-source-ddac3c633b69628f629b47e0
    resource: repo://docs/adr/0001-public-api-error-boundary.md
  - id: openwiki-source-73c5e061729618ef1f550195
    resource: repo://docs/adr/0002-activity-record-storage-and-read-time-timeline.md
  - id: openwiki-source-59cd7f52587f74e8bd891755
    resource: repo://docs/adr/0003-devices-own-device-identity.md
  - id: openwiki-source-d1449bb9b8fd8b54431d973d
    resource: repo://docs/adr/0004-project-observation-timeline-on-write.md
  - id: openwiki-source-8e9d01622c02cac4ba03a4c8
    resource: repo://docs/adr/0005-separate-observation-and-personal-label-confirmation.md
  - id: openwiki-source-d518fe7f3f6959ce80a5ce9d
    resource: repo://docs/adr/0006-deliver-activity-batches-through-kafka.md
  - id: openwiki-source-b6d3db16ac14391f66e21084
    resource: repo://docs/adr/0007-store-batch-receipts-with-activity-transactions.md
  - id: openwiki-source-a8f4222bf516e7cad0ac1023
    resource: repo://docs/adr/0008-order-observations-and-transition-existing-timelines.md
  - id: openwiki-source-b8752c801a07040f0dfdffd5
    resource: repo://docs/adr/0009-define-public-json-timestamps-and-responses.md
  - id: openwiki-source-92b226f1fc2791fa3f0e90f2
    resource: repo://docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md
  - id: openwiki-source-807de334e3d8e668f51e2f7e
    resource: repo://docs/adr/0012-notify-cross-context-changes-with-in-process-domain-events.md
  - id: openwiki-source-90a050a36b222be01f4315ff
    resource: repo://docs/adr/0013-persist-dataclass-aggregates-with-imperative-mapping.md
  - id: openwiki-source-e48b5496c93af7a4b29bb055
    resource: repo://docs/adr/0014-align-public-identifiers-and-error-codes-with-contexts.md
  - id: openwiki-source-9e0b4f09690c4e5751a0f6ce
    resource: repo://docs/adr/0015-group-entrypoints-and-platform-packages.md
  - id: openwiki-source-254df237bb9ef98aebc51d56
    resource: repo://docs/adr/0016-compute-activity-analytics-on-read-and-store-daily-stats.md
  - id: openwiki-source-25b125fb2afb2eea7aaaf3a1
    resource: repo://docs/adr/0017-delete-account-data-in-a-retention-context.md
  - id: openwiki-source-a4f947e402eefe2346b124bb
    resource: repo://docs/adr/0018-run-the-activity-agent-in-an-agent-context.md
  - id: openwiki-source-254f074d070961314dd70759
    resource: repo://docs/adr/0019-make-answers-in-a-detached-task-and-stop-them-by-a-stored-mark.md
  - id: openwiki-source-1e21e3da9c491d01e53412e7
    resource: repo://docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md
generated: { by: "claude-code", at: "2026-12-22T14:14:00.855Z" }
---

# 유효한 결정

유효 여부는 각 ADR 앞부분의 `status`로 판단한다. `status: accepted`만 유효 목록에 넣고, `status: superseded`는 목록에서 빼고 `superseded_by`가 가리키는 ADR로 안내한다. 본문의 "부분 대체" 표기는 대체한 ADR과 함께 보여 준다. 이 페이지와 ADR 원문이 다르면 원문이 맞다. ADR 작성 절차는 [architecture-decision Skill](../../.codex/skills/architecture-decision/SKILL.md)을 따른다.

## 유효한 ADR 목록

| ADR | 결정 요지 | 대체 관계 |
| --- | --- | --- |
| [0001](../../docs/adr/0001-public-api-error-boundary.md) | 공개 API 오류 경계를 명시적으로 닫는다. 공통 `ErrorResponse`와 `error.status` 분기, 런타임 응답과 OpenAPI 문서 레지스트리 분리, validation detail 규칙 | 일부를 0014가 부분 대체 |
| [0003](../../docs/adr/0003-devices-own-device-identity.md) | `Device`·`deviceId`를 공통 용어로 쓰고 Device 등록 API는 `POST /api/v1/devices`다 | 패키지 위치는 이후 0011로 identity BC에 속한다 |
| [0004](../../docs/adr/0004-project-observation-timeline-on-write.md) | 활동 원본은 유지하고 관찰 타임라인은 쓰기 시 `activity_timeline_segments`로 projection한다 | 0002를 대체. 일부를 0007·0008이 부분 대체 |
| [0005](../../docs/adr/0005-separate-observation-and-personal-label-confirmation.md) | 관찰 사실과 개인 라벨 확정을 분리한다. AI는 제안만 하고 사용자의 최신 확정값만 집계에 반영한다. 2026-12-05 보완: "근거가 부족하면 미분류" 문장은 더 따르지 않고 [활동 라벨링 PRD](../../docs/prd/activity-labeling.md)의 제안 강도 규칙을 따른다. AI가 라벨을 골랐으면 확률이 낮아도 미분류로 바꾸지 않고(문턱 미만이면 약한 제안), 미분류 제안은 AI가 미분류를 골랐을 때나 같은 활동의 유효한 확정이 모두 미분류여서 복사했을 때만 생긴다. 문턱 값·조정 규칙·복사 기준은 PRD가 원본이다 | 없음(보완은 같은 ADR 안) |
| [0006](../../docs/adr/0006-deliver-activity-batches-through-kafka.md) | 활동 배치는 독립 Kafka 브로커로 전달하고 발행 ACK 후 `202`로 수락한다. 2026-11-22 Issue #369로 발행을 `acks=1`·producer idempotence 미사용으로 바꿨다: 지연을 줄이는 대신 복제 전 리더 장애로 수락 배치가 사라질 수 있고, 재전송 중복은 receipt가 막는다. 같은 날 Issue #349로 「처리 실패 정책」을 더했다: 영구 실패와 분류에 없는 예외는 로그 후 ACK하고 그 배치만 건너뛰며(Device별 보류 없음), 일시 실패는 5회(1·2·4·8초) 재시도한 뒤 ACK 없이 Consumer를 끝낸다. 2026-11-28 Issue #380으로 예외를 더했다: 5회째 마지막 예외가 SQLSTATE 22·23(데이터 예외·무결성 제약 위반)인 `DBAPIError`이면 DB가 배치 자체를 거절한 것이므로 ERROR 로그 후 ACK하고 건너뛴다. 2026-11-29 Issue #384로 보관을 바꿨다: 형식 오류·분류에 없는 예외·5회째 SQLSTATE 22·23 오류로 건너뛰는 배치는 별도 토픽 `activities.registration-requested.skipped`(`BATCH_SKIPPED_TOPIC`, 보관 30일)에 원문과 원래 위치·사유 헤더를 넣은 뒤 ACK하고, 발행이 실패하면(`DeliveryUnavailableError`) ACK 없이 Consumer를 끝낸다. 업무 규칙 거절은 다시 처리해도 같아 넣지 않는다. 2026-11-29 Issue #385로 다시 넣는 길을 더했다: 운영자가 `python -m mosemo.entrypoints.consumer replay-skipped`로 별도 토픽의 배치를 전부 원래 토픽에 다시 넣고(key·value만, Consumer group·DB 미사용), 모두 발행이 확인된 뒤 넣은 것을 별도 토픽에서 지운다. 실패하면 0이 아닌 종료 코드로 끝나고 다음 실행이 남은 배치를 처음부터 다시 넣는다. 2026-11-30 Issue #391로 다듬었다: `BATCH_TOPIC`과 `BATCH_SKIPPED_TOPIC`이 같은 값이면 설정 검증이 거절하고, 성공 로그에 읽기 전에 사라진 건수 `unread`를 남기며(0보다 크면 WARNING), 읽는 위치 대기를 10초로 제한하고(명령 전체 마감은 없음), 실패 로그에 원인 예외의 클래스 이름 `error_code`를 남긴다 | 없음 |
| [0007](../../docs/adr/0007-store-batch-receipts-with-activity-transactions.md) | 배치 처리 receipt를 원본·타임라인과 같은 DB 트랜잭션에 저장한다 | 0004의 쓰기 경계를 부분 대체 |
| [0008](../../docs/adr/0008-order-observations-and-transition-existing-timelines.md) | Device별 관찰 순번(`sequence`)과 결정적 병합으로 원본 순서를 정하고 기존 이력을 전환한다 | 0004의 원본 순서·이력 전환을 부분 대체 |
| [0009](../../docs/adr/0009-define-public-json-timestamps-and-responses.md) | 공개 JSON은 camelCase, 시각은 UTC `Z` 문자열, 성공 응답은 공통 envelope 없이 도메인 데이터를 직접 반환한다 | 없음 |
| [0010](../../docs/adr/0010-run-batch-jobs-in-apscheduler-process.md) | 배치 job 정의와 실행 방식을 분리하고 APScheduler 단일 프로세스에서 주기 실행한다 | 패키지 위치·실행 경로를 0011이 부분 대체 |
| [0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md) | Bounded Context를 논리 분리하고 BC마다 계층 패키지를 둔다. BC 사이 의존 방향과 `public.py` 규칙 | 0010을 부분 대체. 일부를 0015·0017·0018·0020이 부분 대체 |
| [0012](../../docs/adr/0012-notify-cross-context-changes-with-in-process-domain-events.md) | BC 간 변경은 프로세스 내 도메인 이벤트로 알리고 커밋 직전 같은 트랜잭션에서 처리한다 | 없음 |
| [0013](../../docs/adr/0013-persist-dataclass-aggregates-with-imperative-mapping.md) | dataclass aggregate와 imperative mapping으로 영속화하고, 쓰기는 UseCase·Repository, 읽기는 Query로 나눈다 | 없음 |
| [0014](../../docs/adr/0014-align-public-identifiers-and-error-codes-with-contexts.md) | 오류 코드는 BC가 소유하고 공개 식별자·오류 코드 이름을 BC 경계에 맞춘다. BC별 허용 접두사 표에 analytics의 `AnalyticsErrorCode`(`ANALYTICS_`)도 있다 | 0001을 부분 대체 |
| [0015](../../docs/adr/0015-group-entrypoints-and-platform-packages.md) | 진입점을 `entrypoints`로 묶고 기술 기반을 `platform`으로 재구성하며 설정 소유 규칙을 정한다 | 0011을 부분 대체 |
| [0016](../../docs/adr/0016-compute-activity-analytics-on-read-and-store-daily-stats.md) | 활동 분석은 조회 때 계산하고, 지난 날짜의 일간 통계만 변경 표시와 배치로 저장한다. 앞선 15분 칸 저장 초안을 하루 활성 사용자 1천 명 목표로 다시 검토한 결과다 | 일부를 0017이 부분 대체 |
| [0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md) | 계정 데이터 삭제는 analytics 위의 새 `retention` BC가 맡는다. 삭제 순서는 retention만 알고, 각 BC는 자기 표의 삭제 협력자만 `public.py`로 내놓는다. 진행·완료는 계정과 FK로 묶지 않은 `account_purges`에 적는다. 삭제됨 계정의 다시 계산 표시는 일간 통계 배치가 저장 없이 지운다(2026-12-02, Issue #394). DB 데이터만 다루며 S3 사본·백업 복원 뒤 재삭제는 정하지 않았다 | 0011·0016을 부분 대체. 일부를 0018이 부분 대체 |
| [0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md) | 활동 에이전트는 retention과 analytics 사이의 새 `agent` BC가 맡는다. 질문 하나는 접수(쓰기 트랜잭션)·답변 만들기(트랜잭션 없이 모델 호출)·마무리(쓰기 트랜잭션) 세 구간으로 처리하고, 한 대화에 생성 중인 질문은 하나라는 규칙을 저장된 접수와 DB 제약으로 지키며 접수에는 만료를 둔다. 모델은 정해진 조회 도구 넷만 부르고 SQL을 쓰지 않으며, 기간 집계는 analytics가 `public.py`로 내놓는다. 모델 호출은 `application/ports.py` 포트 뒤의 PydanticAI 하나다. 답변 만들기와 마무리를 질문 요청이 아니라 답변 작업이 하는 부분은 0019가 부분 대체했다 | 0011·0017을 부분 대체. 일부를 0019가 부분 대체 |
| [0019](../../docs/adr/0019-make-answers-in-a-detached-task-and-stop-them-by-a-stored-mark.md) | 질문 요청은 접수만 하고, 답변 만들기와 마무리는 접수한 API 프로세스 안의 asyncio 답변 작업이 자기 DB 세션으로 한다. 한 번에 받는 질문과 스트리밍 질문(SSE)이 같은 작업을 쓰며 스트림 이벤트는 저장하지 않는다. 답변 중단은 대화의 만드는 중인 질문에 저장한 중단 표시를 답변 작업이 주기적으로 읽어 모델 실행을 취소하고 그때까지의 문장으로 마무리하게 한다. 대기 시간 안에 정리되지 않으면 중단 요청이 질문을 지운다. 새 외부 시스템(Redis, LISTEN/NOTIFY)은 쓰지 않는다 | 0018을 부분 대체 |
| [0020](../../docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md) | 모델 호출 한도(라벨 제안 job의 분당 입력 토큰 한도를 여러 프로세스가 함께 지킴)와 로그인 세션을 Redis에 둔다(2026-12-22). 로그인 세션(30일, 리프레시 토큰 해시)·일회용 인증 코드(60초)·모델 호출 한도(분 단위)만 두고 PostgreSQL은 업무 데이터의 원본으로 남는다. 액세스 토큰은 15분짜리 JWT에 세션 식별자를 담아 서명·만료 확인 뒤 세션 존재를 조회하며, 로그아웃은 세션 삭제다. 모든 키에 만료를 두고 `noeviction`이다. Redis 장애 때 인증이 필요한 API·로그인·갱신은 503, 라벨 제안 job은 모델을 호출하지 않고 시도 횟수 없이 다음 실행으로 넘긴다. 접속은 `mosemo.platform`, 저장은 각 BC infrastructure가 맡고 AWS 위치는 정하지 않았다. 지금 반영된 것은 로컬 `redis` compose 서비스뿐이고 코드는 뒤따른다 | 0011을 부분 대체(인증 구현 반영 전까지는 0011의 동작이 그대로) |

ADR 0016은 `status: accepted`다. `analytics` BC 구현(조회 API, 다시 계산 표시 handler, 일간 통계 테이블과 배치 job)과 `consistent_snapshot` 헬퍼가 이 결정을 바탕으로 한다. 시간 예산이 끝나 처리하지 못한 선점 날짜는 같은 version일 때만 시도 횟수를 1 되돌리고 `next_attempt_at`을 실행 시작 시각으로 당기는 조항도 담는다. 내용은 [활동 분석](../domain/activity-analytics.md)을 본다.

## 대체된 결정

| 대체된 ADR | 상태 | 대신 볼 ADR |
| --- | --- | --- |
| [0002](../../docs/adr/0002-activity-record-storage-and-read-time-timeline.md) 활동 원본 단건 저장·조회 시 타임라인 계산 | `status: superseded`, `superseded_by: ADR-0004` | [0004](../../docs/adr/0004-project-observation-timeline-on-write.md) |

ADR 0002는 유효 목록에 넣지 않는다. 원문은 당시 판단의 근거로 보존되어 있다.

## 부분 대체 관계

부분 대체는 대체된 ADR이 여전히 `status: accepted`로 남아 있고, 바뀐 조항만 새 ADR을 따른다는 뜻이다. 아래 관계에서는 두 ADR을 함께 읽는다.

- **[0004](../../docs/adr/0004-project-observation-timeline-on-write.md) ← [0007](../../docs/adr/0007-store-batch-receipts-with-activity-transactions.md)**: 0004의 쓰기 경계 중 Kafka 경로의 DB 쓰기를 receipt와 함께 Handler에서 수행하고, 트랜잭션 소유를 Executor로 나누고 legacy 직접 처리에 계정 advisory lock을 적용한다. 2026-11-22 Issue #346 이후 Kafka 처리 트랜잭션도 시작에 같은 잠금을 잡는다([ADR 0016](../../docs/adr/0016-compute-activity-analytics-on-read-and-store-daily-stats.md)의 잠금 순서). 읽기 모델 구조, 날짜 경계, Device 출처 비노출 등 나머지는 0004를 유지한다. Consumer의 재시도·실패 처리는 0007이 아니라 [0006](../../docs/adr/0006-deliver-activity-batches-through-kafka.md) 「처리 실패 정책」을 따른다.
- **[0004](../../docs/adr/0004-project-observation-timeline-on-write.md) ← [0008](../../docs/adr/0008-order-observations-and-transition-existing-timelines.md)**: `receivedAt` 동률 정렬을 Device별 관찰 순서와 결정적 병합으로 바꾸고, Device별 `sequence`를 관찰 순서에도 쓴다. 원본·projection 원자성, 계정 잠금, 날짜 경계는 0004를 유지한다. 같은 Device에서 sequence가 증가하는데 observedAt이 역행한 배치는 전체를 롤백하고 Consumer가 건너뛴다(후속 보류 없음, 업무 규칙 거절이라 별도 토픽에도 넣지 않음, ADR 0006 「처리 실패 정책」).
- **[0001](../../docs/adr/0001-public-api-error-boundary.md) ← [0014](../../docs/adr/0014-align-public-identifiers-and-error-codes-with-contexts.md)**: 단일 `ErrorCode` Enum 대신 BC별 오류 코드 enum과 `CommonErrorCode`(공통 기반 `ApiErrorCode`)가 오류를 소유하고, BC별 `ERROR_DOCS`를 조립 루트가 합친다. 런타임과 OpenAPI 분리, 헤더의 전송 문맥 소유, 공통 오류 구조, validation detail 규칙은 0001을 유지한다.
- **[0010](../../docs/adr/0010-run-batch-jobs-in-apscheduler-process.md) ← [0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md)**: `mosemo/batch_jobs` 패키지와 `python -m mosemo.batch_jobs` 실행 경로를 스케줄링 기반 모듈, `batch` 조립 루트, 각 BC `bootstrap.py`로 바꾼다. job 정의와 실행 방식 분리, 단일 프로세스, 겹침 방지·misfire 정책은 0010을 유지한다.
- **[0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md) ← [0015](../../docs/adr/0015-group-entrypoints-and-platform-packages.md)**: `infra/`, `api/`, `consumer/`, `batch/`의 위치와 이름을 `platform/`, `entrypoints/{api,consumer,batch}/`로 바꾸고, BC → `mosemo.entrypoints` 금지 계약을 더한다. BC 구성, Context Map, BC 내부 계층은 0011을 유지한다. 그래서 0011 본문의 `infra.scheduling`은 지금 `platform.scheduling`이다.

- **[0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md) ← [0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)**: BC 목록에 `retention`을 더하고 Context Map과 「강제 방법」의 BC 사이 방향 맨 위에 둔다. BC 내부 계층과 나머지 규칙은 0011을 유지한다. `retention` 코드와 import 계약은 구현돼 있다.
- **[0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md) ← [0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md)**: BC 목록에 `agent`를 더하고 BC 사이 방향에서 `retention`과 `analytics` 사이에 둔다(`retention → agent → analytics → …`). 나머지 규칙은 0011을 유지한다.
- **[0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md) ← [0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md)**: BC 사이 방향에 `agent`가 들어가고 retention의 삭제 순서에 agent의 대화와 답변 기록이 더해진다. 그 밖은 0017을 유지한다.
- **[0018](../../docs/adr/0018-run-the-activity-agent-in-an-agent-context.md) ← [0019](../../docs/adr/0019-make-answers-in-a-detached-task-and-stop-them-by-a-stored-mark.md)**: 「질문 하나의 처리」에서 답변 만들기와 마무리를 질문 요청이 아니라 요청과 분리된 답변 작업이 하고, 조회가 쓰는 세션은 답변 작업의 세션이다. 세 구간의 트랜잭션 경계, 저장된 접수와 DB 제약, 접수 만료, 그 밖은 0018을 유지한다.
- **[0016](../../docs/adr/0016-compute-activity-analytics-on-read-and-store-daily-stats.md) ← [0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)**: 「90일 지난 날짜」의 계정 삭제 배치 위치를 analytics 배치가 아니라 retention job으로 바꾸고, 「변경 표시」의 "저장과 표시 삭제는 같은 트랜잭션"에 삭제됨 계정의 표시는 저장 없이 지운다는 예외를 더한다. 나머지는 0016을 유지한다.

- **[0011](../../docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md) ← [0020](../../docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md)**: "현재 계정 provider는 액세스 토큰의 서명과 만료만 검증한다"에 Redis의 세션 확인을 더한다. DB를 조회하지 않는 것은 그대로다. 인증 구현이 반영되기 전까지는 0011의 동작이 그대로다. 0019가 답변 중단에 Redis를 쓰지 않은 결정은 바꾸지 않는다.

```mermaid
graph RL
  A0004[0004] -- 전체 대체 --> A0002[0002]
  A0007[0007] -- 부분 대체 --> A0004
  A0008[0008] -- 부분 대체 --> A0004
  A0014[0014] -- 부분 대체 --> A0001[0001]
  A0011[0011] -- 부분 대체 --> A0010[0010]
  A0015[0015] -- 부분 대체 --> A0011
  A0017[0017] -- 부분 대체 --> A0011
  A0017 -- 부분 대체 --> A0016[0016]
  A0018[0018] -- 부분 대체 --> A0011
  A0018 -- 부분 대체 --> A0017
  A0019[0019] -- 부분 대체 --> A0018
  A0020[0020] -- 부분 대체 --> A0011
```

## 관련 페이지

- [현재 구조](../architecture/current-structure.md): ADR 0011·0015가 정한 패키지 구조
- [영속성·메시징·배치 실행](../architecture/persistence-and-messaging.md): ADR 0004·0006·0007·0008·0010·0012·0013의 현재 구현
- [활동 분석](../domain/activity-analytics.md): ADR 0016의 설계와 근거 문서
- [활동 에이전트](../domain/activity-agent.md): ADR 0018·0019의 구현과 동작
- [유효한 기획](active-prds.md): 같은 방식으로 정리한 유효한 PRD 목록

`docs/adr/`·`docs/prd/`를 열거하거나 검색하기 전에 이 페이지와 [유효한 기획](active-prds.md)에서 현재 유효한 문서를 먼저 확인하고 링크된 원본으로 확정한다. 이 규칙은 [AGENTS.md](../../AGENTS.md) 「기획·결정 확인」에 있다.
