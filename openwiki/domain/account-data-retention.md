---
type: domain
title: 계정 데이터 삭제(retention)
description: 삭제 표시를 받은 계정의 데이터를 retention BC의 매일 도는 job이 단계별·배치별 트랜잭션으로 지우는 순서, 실패 동작, 삭제 기록 테이블을 설명한다.
tags: [retention, account-deletion, batch-job, purge]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-26T03:12:05.484Z
sources:
  - id: openwiki-source-49edb45749484c6263cb7a12
    resource: repo://src/mosemo/identity/application/accounts.py
  - id: openwiki-source-6584408941e87d55802553ce
    resource: repo://src/mosemo/retention/application/purge.py
  - id: openwiki-source-59f6be83b429c22ed972c5eb
    resource: repo://src/mosemo/retention/bootstrap.py
  - id: openwiki-source-6cdb4fbf77bb066140cd4aa7
    resource: repo://src/mosemo/retention/domain/purges.py
  - id: openwiki-source-d69d9b9555cea40bff9f05d3
    resource: repo://src/mosemo/retention/infrastructure/tables.py
generated: { by: "claude-code", at: "2026-12-26T03:12:05.484Z" }
---

# 계정 데이터 삭제(retention)

계정 삭제 요청은 계정에 삭제 표시(`deleted_at`)를 남기고, 실제 데이터 삭제는 `retention` BC의 batch job `retention-account-purge`가 맡는다. 결정 근거는 [ADR 0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)이고, BC 위치와 import 방향은 [현재 구조](../architecture/current-structure.md), job 실행 기반은 [영속성·메시징·배치 실행](../architecture/persistence-and-messaging.md)을 본다.

삭제 요청(`RequestAccountDeletion`)은 계정 잠금 아래 한 트랜잭션으로 삭제 표시를 남긴 뒤 그 계정의 로그인 세션을 모두 지운다. 커밋된 삭제는 확정이므로 세션 저장소(Redis) 장애는 경고 로그만 남기고, 남은 세션의 refresh는 계정 확인에서 거절된다. 일회용 인증 코드는 Redis에 60초만 남아 삭제 순서에 인증 코드 표가 없다([ADR 0020](../../docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md), [src/mosemo/identity/application/accounts.py](../../src/mosemo/identity/application/accounts.py)).

## 책임과 협력

- retention은 삭제 순서를 알고, 각 BC는 자기 표에서 한 묶음을 지우는 공개 협력자(`ObservationPurger`, `LabelingPurger`, `AgentPurger`, `AnalyticsPurger`, `LabelPurger`)와 identity의 `AccountDirectory`만 `public.py`로 내놓는다. agent의 `AgentPurger`는 답변 기록·질문·대화를 지운다([활동 에이전트](activity-agent.md)).
- `AccountDataEraser`가 협력자를 모아 `PurgeStep` 하나의 한 배치를 호출자의 트랜잭션 안에서 지우고 지운 행 수를 돌려준다. 0이면 그 표는 끝난 것이다.
- 활동 레코드는 계정 열이 없어서 observation의 purger가 기기 디렉터리를 받아(`create_observation_purger(devices=...)`) 계정의 기기로 지운다. `PurgeTarget` 같은 별도 대상 객체는 없다.
- retention의 `public.py`는 다른 BC에 공개하는 것이 없다. retention에는 presentation 계층이 없어 HTTP 입구도 없다.

## 삭제 순서와 트랜잭션

`PurgeStep` 순서는 다른 행이 참조하는 행을 먼저 지우지 않도록 정해져 있다.

1. `timeline_segments` → 2. `label_confirmations` → 3. `label_proposals` → 4. `label_suggestion_thresholds` → 5. `label_activity_embeddings` → 6. `activity_records` → 7. `focus_sessions` → 8. `batch_receipts` → 9. `agent_answer_records` → 10. `agent_questions` → 11. `agent_conversations` → 12. `daily_stats` → 13. `daily_markers` → 14. `labels`

identity 행(기기, 인가 코드, 계정)은 마지막 마무리 트랜잭션에서 지운다.

`PurgeDeletedAccounts`는 `deleted_at`이 오래된 계정부터 다음 순서로 처리한다.

1. 트랜잭션 하나: `account_purges` 행을 (없을 때만) 만든다.
2. 단계마다 한 배치씩 트랜잭션을 열어 0이 될 때까지 반복한다(`PURGE_BATCH_SIZE`=1000).
3. 마무리 트랜잭션: 계정과 identity 행을 지우고 `finished_at`을 기록한다.

계정 잠금은 트랜잭션 사이에 잡지 않고 단계별 진행 상태도 저장하지 않는다. 중간에 멈춘 실행은 다음 실행이 첫 단계부터 다시 한다. 이미 지운 표는 첫 배치에서 0을 돌려 바로 넘어간다.

## 실패 동작

- 한 계정에서 예외가 나면 로그를 남기고 `failed_accounts`를 올린 뒤 다른 계정으로 계속 간다. 그 계정은 다음 실행이 다시 맡는다.
- 한 계정이라도 실패하면 `PurgeReport.failed`가 참이라 job 결과가 실패로 판정된다.
- job은 계정 상태를 바꾸지 않고 행만 지운다. 로그 한 줄에는 `accounts`·`purged`·`failed` 카운터만 담고 계정 ID는 넣지 않는다.
- 계정마다 `reset_session`으로 앞 계정이 로드한 객체를 비운다.

## 일정과 기록

- job 이름 `retention-account-purge`, 매일 04:00 KST(UTC 19:00)에 돌고 시작할 때도 한 번 돈다. `batch` 프로세스의 `build_jobs`가 등록한다.
- `account_purges`(`account_id` 기본키, `requested_at`=계정의 `deleted_at`, `started_at`, `finished_at`)는 외래 키가 없어 계정 행이 지워진 뒤에도 남는다. `finished_at`이 NULL이면 아직 끝나지 않은 삭제다.
- 삭제 표시를 받은 계정은 삭제 전에도 이미 차단된다(없는 계정처럼 취급). 자세한 내용은 [현재 구조](../architecture/current-structure.md)를 본다.

## 테스트

`tests/integration/retention/`의 `test_account_purge_job.py`(작은 배치 크기로 여러 배치를 도는 삭제, job 흐름)와 `test_purged_tables.py`, 각 BC의 purger 통합 테스트(`test_observation_purger.py` 등)가 검증한다. 이 테스트들은 실제 PostgreSQL이 필요하다(`requires_db`).

## 관련 페이지

- [활동 에이전트](activity-agent.md)
- [현재 구조](../architecture/current-structure.md)
- [영속성·메시징·배치 실행](../architecture/persistence-and-messaging.md)
