---
type: decision-index
title: 유효한 기획
description: docs/prd의 PRD 중 앞부분 status가 accepted인 유효한 기획 목록을 원본 링크와 범위 요약으로 정리하고, draft·superseded PRD를 다루는 규칙을 안내한다.
tags: [prd, planning, supersession]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-26T14:37:34.710Z
sources:
  - id: openwiki-source-fb4b9ae1c4cd229650dbdc2f
    resource: repo://.codex/skills/specification/SKILL.md
  - id: openwiki-source-3f3aafd47fa1456e587f04a7
    resource: repo://docs/prd/activity-agent.md
  - id: openwiki-source-ea10ab99eb10f44aef738f44
    resource: repo://docs/prd/activity-batches.md
  - id: openwiki-source-25c559c5d2e9eb36069e3dc8
    resource: repo://docs/prd/activity-capture.md
  - id: openwiki-source-d8bf75df712257f7d0c8d961
    resource: repo://docs/prd/activity-label-package-structure.md
  - id: openwiki-source-8b862b573c95d1ffd17bb171
    resource: repo://docs/prd/activity-labeling.md
  - id: openwiki-source-855ffdc4bc4914301090ca25
    resource: repo://docs/prd/device-registration.md
  - id: openwiki-source-21f0dc39b7ec888bdabede7c
    resource: repo://docs/prd/focus-sessions.md
  - id: openwiki-source-0dbe9c015eddcfd9fd71ce78
    resource: repo://docs/prd/observation-timeline.md
  - id: openwiki-source-d02d7452468eeaa18c9c150f
    resource: repo://docs/requirements/activity-analytics.md
generated: { by: "claude-code", at: "2026-12-26T14:37:34.710Z" }
---

# 유효한 기획

유효 여부는 각 PRD 앞부분의 `status`로 판단한다. `accepted`만 유효 목록에 넣고, `draft`는 확정되지 않은 기획으로 따로 표시하며, `superseded`는 목록에서 빼고 `superseded_by`가 가리키는 PRD로 안내한다. 이 페이지와 PRD 원문이 다르면 원문이 맞다. 작성 절차는 [specification Skill](../../.codex/skills/specification/SKILL.md)을 따른다.

## 유효한 PRD 목록 (`status: accepted`)

| PRD | 범위 |
| --- | --- |
| [활동 관찰과 개인정보 보호](../../docs/prd/activity-capture.md) | 현재 포커스한 대상의 관찰값을 활동 레코드로 만든다. 식별 정보는 서버 전송 전에 클라이언트에서 거르고, 앱·창·웹의 관찰 상태를 독립적으로 표현한다. |
| [활동 배치 수락과 비동기 처리](../../docs/prd/activity-batches.md) | 한 Device의 활동 레코드를 배치로 수락하고 DB 처리는 따로 수행한다. 전달 수락·원본별 거절·DB 반영을 구분하고 재전송·순번 누락·역순 도착에도 중복 반영하지 않는다. 서버 수락 시각 기준 24시간 밖(서버에 설정한 장애 기간 제외)에서 관찰한 원본이 하나라도 있으면 배치 전체를 422로 거절하되, Kafka가 응답하지 않는 동안에는 503으로 응답한다(2026-12-26 Issue #551). 2026-11-22 Issue #349로 처리 실패 요구를 확정했다: Consumer는 영구 실패·분류에 없는 예외를 건너뛰고(같은 Device 뒤 배치 보류 없음), 일시 실패는 최대 5회(1/2/4/8초) 재시도한 뒤 ACK 없이 끝낸다. 2026-11-28 Issue #380으로 예외를 더했다: 마지막 예외가 SQLSTATE 22·23으로 시작하는 `DBAPIError`이면 ERROR 로그 후 ACK하고 건너뛴다(AC-6013). 2026-11-29 Issue #384로 건너뛴 배치 보관을 확정했다: 형식 오류·그 밖의 예외·5회 뒤에도 남은 SQLSTATE 22·23 건너뜀은 원문과 원래 위치·`error_code` 헤더를 건너뛴 배치 토픽 `activities.registration-requested.skipped`(`BATCH_SKIPPED_TOPIC`, 보관 30일)에 넣은 뒤 ACK하고, 배치 규칙 위반은 넣지 않으며, 발행이 실패하면 ACK 없이 Consumer를 끝낸다. 건너뛴 배치는 로그의 Kafka 위치로도 찾으며 클라이언트에는 알리지 않는다. 같은 날 Issue #385로 별도 토픽의 배치를 운영자가 `python -m mosemo.entrypoints.consumer replay-skipped` 명령으로 원래 토픽에 다시 넣는 정책을 더했다. 2026-11-22 Issue #350으로 DB가 저장할 수 없는 값(문자열 값의 NUL 문자, 2^63 − 1을 넘는 `sequence`, −1440~1440 밖의 `utcOffsetMinutes`)을 422 `INVALID_ARGUMENT`로 거절하도록 했고, 이 422를 받은 클라이언트는 같은 내용을 재시도하지 않고 `details`의 `loc`이 가리키는 원본만(순번을 가리키지 않으면 배치 전체를) 버린다. |
| [날짜별 관찰 타임라인 API](../../docs/prd/observation-timeline.md) | 계정 시간대의 날짜를 지정해 하루 전체의 관찰 타임라인을 조회한다. 모든 Device의 원본을 하나의 관찰 순서로 해석해 활동 구간과 수집 공백을 저장형 projection으로 제공한다. |
| [개인화 활동 라벨링](../../docs/prd/activity-labeling.md) | 관찰 사실과 별도로 사용자별 라벨 목록, AI 라벨 제안, 사용자 확정값을 관리한다. 대시보드 합계에는 사용자 확정값만 넣는다. 2026-12-04 제안 개인화 결정(AC-2015~AC-2022)을 더했다: AI는 라벨 하나 또는 미분류와 답의 확률을 내고, 확률이 계정별 제안 문턱(0.70에서 시작, 0.50~0.99) 이상이면 일반 제안·미만이면 약한 제안이다(강도는 제안 때 고정). 문턱은 계정 시간대 04:00 경계로 하루 한 번, 확정된 일반 제안 최근 100개 중 틀린 비율이 5% 초과면 0.03 올리고 3% 미만이면 0.01 내린다(20개 미만이면 유지). 같은 활동의 유효한 확정이 3건 이상이고 모두 같으면 AI 없이 그 선택을 제안하고, 확정 이력이 없는 첫날에도 제안하며, 제안마다 근거 종류(복사·개인·일반)를 기록한다. 앱은 약한 제안도 일괄 승인에 포함하고(2026-12-05 변경, 이전에는 제외) 남은 검토 대기를 한 번에 미분류로 확정할 수 있다. 이전 "근거 부족은 미분류" 문구는 이 규칙으로 대체됐다. |
| [활동 라벨 모듈의 패키지 재배치](../../docs/prd/activity-label-package-structure.md) | 관찰·라벨 목록·확정·AI 제안 흐름을 책임별 패키지로 재배치한다. 관찰 사실은 `activities`, 라벨 기능은 `activity_labels`에 둔다. |
| [Device 등록 API](../../docs/prd/device-registration.md) | `Device`를 계정에 귀속된 등록된 앱 설치로 정의한다. UUID `Idempotency-Key`와 함께 `POST /api/v1/devices`를 호출하면 UUIDv7 `deviceId`를 발급한다. |
| [집중 세션 API](../../docs/prd/focus-sessions.md) | 의도한 집중 작업을 관찰 활동과 구분해 생성·완료·날짜별 조회하고, 관찰 시점에 진행 중인 세션을 활동 레코드와 연결한다. 완료 후 늦게 도착한 관찰은 수락 기간(24시간 또는 장애 기간) 안에서만 받는다. 2026-12-13 Issue #523으로 시각 범위를 더했다(AC-4009~AC-4011): 새 세션의 `startedAt`은 서버 처리 시각 24시간 전부터(또는 장애 기간 안에서) 처리 시각까지, 첫 완료의 `endedAt`은 `startedAt`부터 처리 시각까지(양 끝 포함, 시계 오차 허용 없음)만 받고 벗어나면 422 `INVALID_ARGUMENT`다. 완료 설명(`description`)의 NUL·짝 없는 surrogate도 422다. 2026-12-22 macOS 앱의 일시정지·복구를 더했다(AC-4012~AC-4018): 잠자기·화면 꺼짐·사용자 세션 전환·앱 종료·로그아웃 때 진행 중 세션을 자동 일시정지하고 자동 재개하지 않으며, 세션 상태를 기기·계정별로 저장해 앱을 다시 켜면 일시정지 상태로 되살린다. 일시정지 구간은 완료 요청의 `pauses`로 보내고 일시정지 상태에서 종료하면 `endedAt`은 마지막 일시정지 시작 시각이다. 서버 API 계약은 바뀌지 않으며, 서버가 진행 중 세션을 돌려주는 API와 다른 기기에서 이어가기는 범위 밖이다. 같은 ID·내용의 재시도는 범위 검사 없이 저장된 결과를 돌려준다. |
| [활동 에이전트](../../docs/prd/activity-agent.md) | 사용자의 질문(`POST /api/v1/agent/questions`)에 계정의 활동 기록을 조회해 문장과 답변 근거(이탈 패턴·이탈 직전 문맥·기간 사용 시간·기간 전환)로 답하고, 대화 목록·조회·삭제 API를 둔다. 스트리밍 질문(`POST /api/v1/agent/questions/stream`, SSE 이벤트 일곱 종류)과 답변 중단(`POST /api/v1/agent/questions/{question_id}/stop`)도 정한다. 중단하면 그때까지 낸 문장을 `stopped`가 true인 답변으로 저장하고, 문장이 없으면 질문을 저장하지 않는다(204). 같은 질문 `id`의 재전송은 저장된 답을 돌려주고, 한 대화에 생성 중인 질문은 하나다. 오류 코드는 `AGENT_` 다섯 개이며 사용량 정책은 베타에서 항상 허용이다. 질문 본문 `text`에 NUL이나 짝 없는 surrogate가 있으면 422 `INVALID_ARGUMENT`로 거절한다. 질문에 기간이 없으면 오늘을 포함한 최근 30일을 조회하고(최근 30일은 조회의 기간 종류이며 날짜는 조회가 계산한다), 대상 기간에 완료 세션이 없으면 집중 세션 사용을 안내하며, 이탈 직전 문맥이 5건 미만이면 사실만 말한다. 동작은 [활동 에이전트](../domain/activity-agent.md)를 본다. |

## 확정되지 않은 기획 (`status: draft`)

지금 `docs/prd/`에는 `draft` PRD가 없다. 새 PRD는 초안일 때 `draft`로 쓰고 사용자 승인 뒤 `accepted`로 바꾼다.

## 대체된 기획 (`status: superseded`)

지금 `superseded` PRD는 없다. 다른 PRD가 기획을 통째로 대신하면 옛 PRD를 `status: superseded`와 `superseded_by: <새 PRD 파일명>`으로 바꾸고 본문은 지우지 않는다. 그런 PRD는 현재 기획으로 인용하지 않고 `superseded_by` 문서를 따른다.

## PRD가 아닌 요구사항 문서

[활동 분석 요구사항](../../docs/requirements/activity-analytics.md)은 PRD가 아니라 `docs/requirements/`의 문서다. 2026-12-02에 「비기능 요구사항」의 계정 삭제 항목이 구체화됐다: `DELETE /api/v1/accounts/me`(204), 삭제됨 계정의 401·403 `AUTH_ACCOUNT_DELETION_PENDING` 거절, 새벽 4시(KST)와 배치 프로세스 시작 시 도는 삭제 배치, 삭제 뒤 재가입 시 새 계정 생성(AC-8032, AC-8036~AC-8040). S3 이관본 삭제는 원본 저장 구조가 정해질 때까지 구현 대상이 아니다. 결정은 [ADR 0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)이 기록한다.

## 관련 페이지

- [유효한 결정](active-decisions.md): 같은 방식으로 정리한 유효한 ADR 목록
- [활동 에이전트](../domain/activity-agent.md)
- [빠른 시작](../quickstart.md)
- [Engineering Harness 작업 흐름](../development/engineering-harness.md)
