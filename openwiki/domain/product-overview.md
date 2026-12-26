---
type: domain
title: 제품 기능과 도메인 용어
description: PRD·요구사항·용어집으로 본 Mosemo 서버의 기능 범위(Device 등록, 활동 관찰과 배치 전달, 관찰 타임라인, 집중 세션, 라벨링, 설계 중인 활동 분석)와 핵심 용어, 각 기능을 맡는 BC와 공개 API를 정리한다.
tags: [domain, prd, glossary, api]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-26T07:59:02.745Z
sources:
  - id: openwiki-source-8e9d01622c02cac4ba03a4c8
    resource: repo://docs/adr/0005-separate-observation-and-personal-label-confirmation.md
  - id: openwiki-source-0dbe9c015eddcfd9fd71ce78
    resource: repo://docs/prd/observation-timeline.md
  - id: openwiki-source-e93406604bf76d0aeb28f3eb
    resource: repo://docs/ubiquitous-language.md
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-4f7e1a54ac18078c53e2bab7
    resource: repo://src/mosemo/entrypoints/api/routes.py
  - id: openwiki-source-49edb45749484c6263cb7a12
    resource: repo://src/mosemo/identity/application/accounts.py
  - id: openwiki-source-1087f812e8d6e8371d39eac2
    resource: repo://src/mosemo/identity/presentation/auth/router.py
  - id: openwiki-source-fb0ec792c4101db3f47d9358
    resource: repo://src/mosemo/observation/domain/activities.py
  - id: openwiki-source-0980a9e9d235fc09cd6def9d
    resource: repo://src/mosemo/observation/domain/timeline.py
  - id: openwiki-source-4cd5f40751206be23fa2ad3f
    resource: repo://src/mosemo/observation/presentation/focus_sessions/schemas.py
generated: { by: "claude-code", at: "2026-12-26T05:04:51.941Z" }
---

# 제품 기능과 도메인 용어

Mosemo는 계정에 등록된 앱 설치(Device)가 관찰한 활동을 받아 날짜별 관찰 타임라인으로 보여 주고, 사용자가 그 활동에 라벨을 붙여 집계하게 하는 서비스다. 도메인 언어의 핵심은 **관찰한 사실**과 **그 사실에 대한 후속 해석**을 구분하는 것이다([docs/ubiquitous-language.md](../../docs/ubiquitous-language.md)).

용어의 원본은 용어집, 기능 요구의 원본은 [docs/prd/](../../docs/prd/)와 [docs/requirements/](../../docs/requirements/), 공개 API 계약의 원본은 [openapi/openapi.json](../../openapi/openapi.json)이다. 이 페이지와 다르면 원본이 맞다.

## 기능과 담당 BC

| 기능 | 담당 BC | 공개 API(`/api/v1` 아래) | 원본 문서 |
| --- | --- | --- | --- |
| 로그인·토큰, 내 계정 | `identity` | `GET /auth/kakao/login`, `GET /auth/kakao/callback`, `POST /auth/token`, `POST /auth/refresh`, `POST /auth/logout`, `GET /accounts/me` | — |
| Device 등록 | `identity` | `POST /devices` | [device-registration.md](../../docs/prd/device-registration.md) |
| 활동 관찰과 개인정보 보호 | `observation` | (배치 전달로 수집) | [activity-capture.md](../../docs/prd/activity-capture.md) |
| 활동 배치 수락과 비동기 처리 | `observation` | `POST /activities/batches`, `POST /activities/batches/legacy` | [activity-batches.md](../../docs/prd/activity-batches.md), [요구사항](../../docs/requirements/activity-batches.md) |
| 날짜별 관찰 타임라인 | `observation` | `GET /activities/timeline` | [observation-timeline.md](../../docs/prd/observation-timeline.md) |
| 집중 세션(완료 때 선택적 일시중지 구간 `pauses`, 시작·종료 시각은 서버 처리 시각 24시간 안으로 제한) | `observation` | `GET·POST /focus-sessions`, `PUT /focus-sessions/{focus_session_id}/completion` | [focus-sessions.md](../../docs/prd/focus-sessions.md) |
| 라벨 목록 | `labels` | `GET /labels` | [activity-labeling.md](../../docs/prd/activity-labeling.md) |
| 라벨 제안·확정·라벨 타임라인 | `labeling` | `POST /activities/label-confirmations`, `PUT /activities/segments/{segment_id}/label-confirmation`, `GET /activities/segments/{segment_id}/label-state`, `GET /activities/label-timeline` | [activity-labeling.md](../../docs/prd/activity-labeling.md), [activity-label-package-structure.md](../../docs/prd/activity-label-package-structure.md) |
| 활동 분석(사용 시간·전환·집중 이탈·라벨 전환) | `analytics` | `GET /analytics/daily-stats?date=`, `GET /analytics/focus-sessions/{focus_session_id}` | [요구사항](../../docs/requirements/activity-analytics.md), [활동 분석](activity-analytics.md) |
| 활동 에이전트(질문·대화) | `agent` | `POST /agent/questions`, `POST /agent/questions/stream`, `POST /agent/questions/{question_id}/stop`, `GET /agent/conversations`, `GET·DELETE /agent/conversations/{conversation_id}` | [activity-agent.md](../../docs/prd/activity-agent.md), [요구사항](../../docs/requirements/activity-agent.md), [활동 에이전트](activity-agent.md) |

- 완료 요청의 `pauses`는 최대 1000개이며, 보내지 않으면 일시중지 정보가 없는 세션이다. 조회 응답의 `pauses`는 시작 순으로 정렬되고 정보가 없으면 `null`이다.
- 계정 시간대 변경은 identity의 `ChangeAccountTimezone` UseCase로 구현되어 있고(지난 날짜의 분석 결과를 새 날짜 경계로 다시 계산하도록 표시), 아직 공개 API 경로는 없다.

BC 사이 의존과 패키지 구조는 [현재 구조](../architecture/current-structure.md)를, 배치 전달과 타임라인 projection 구현은 [영속성·메시징·배치 실행](../architecture/persistence-and-messaging.md)을 본다.

## 핵심 용어

### 계정과 Device

- **Device**: 한 계정에 귀속되어 서버에 등록된 하나의 앱 설치. 재설치로 등록 상태를 잃으면 새 Device로 취급하며 서버 식별자는 `deviceId`다. "Device Registration"이라고 부르지 않는다([ADR 0003](../../docs/adr/0003-devices-own-device-identity.md)).
- **계정 시간대**: 날짜별 관찰 타임라인의 하루 경계를 정하는 계정의 IANA 시간대.
- **삭제됨 계정**: 사용자가 삭제를 요청해 로그인·조회·쓰기가 모두 거절되는 계정. 데이터는 삭제 job의 다음 실행이 지우며 삭제 요청은 취소할 수 없다. "탈퇴 대기 계정"·"비활성 계정"·"휴면 계정"이라고 부르지 않는다([용어집](../../docs/ubiquitous-language.md), [ADR 0017](../../docs/adr/0017-delete-account-data-in-a-retention-context.md)).

### 활동 관찰(사실)

- **활동 레코드**: 한 시점의 활동 관찰 또는 수집 가능 상태의 변화를 나타내는 원본 사실.
- **관찰 시각**: Device가 레코드에 기록한 시각. 서버 수신 시각과 구분한다. 같은 Device 안의 순서는 `sequence`로 정한다.
- **관찰 타임라인**: 계정의 모든 Device에서 관찰된 활동과 공백을 시간순으로 배치한 기록. Device 출처나 AI 해석을 포함하지 않는다.
- **관찰 활동 구간**: 동일한 관찰 문맥이 60초를 넘겨 끊기지 않고 이어진 반개구간 `[시작, 종료)`.
- **열린 관찰 활동 구간**: 후속 레코드가 없고 마지막 관찰 후 120초가 지나지 않은 최신 구간. 구간을 나누는 60초(`MAX_OBSERVATION_GAP`)와 진행 중으로 보는 120초(`IN_PROGRESS_WINDOW`)는 다른 기준이다. 앱이 60초마다 배치를 보내도 사용 중인 활동이 끝난 것으로 보이지 않게 하려는 분리이며, 마지막 관찰 뒤 정확히 120초까지는 진행 중이다. 120초를 넘기면 조회 시 `lastObservedAt`에 닫아 반환한다.
- **수집 공백**: 수집 중단이나 관찰 실패로 실제 활동을 알 수 없는 시간. 명시적인 `suspended`로 시작하며 순번 누락이나 침묵만으로 추정하지 않는다.
- **불투명 활동**: 관찰했지만 개인정보 보호를 위해 식별 정보를 남기지 않은 정상 활동. 라벨링 대상에서 제외한다.
- **집중 세션**: 사용자가 직접 남긴 작업 의도 기록. 관찰 레코드가 진행 중인 세션을 가리킬 수 있지만, 세션 라벨은 관찰 구간의 확정 라벨과 별개다.
- **일시중지 구간**: 집중 세션 중 사용자가 직접, 또는 잠자기·앱 종료 등으로 자동으로 타이머가 멈춰 있던 반개구간 `[시작, 종료)`. 세션 완료 때 함께 기록하며 세션 안에 있고 서로 겹치지 않는다. 이 구간의 관찰은 세션에 연결하지 않는다. 수집 공백·집중 이탈과 다르다.

### 활동 해석

- **라벨**: 사용자가 활동의 의미로 붙이는 사용자별 대표 분류. 한 구간에 최대 하나.
- **라벨 제안**: AI가 사용 중인 라벨 중에서 골라 제시한 확정 전 판단. 이미 만든 제안은 조용히 바뀌지 않는다. 같은 활동을 같은 선택으로 반복 확정했으면 AI에 묻지 않고 그 선택을 제시한다.
- **제안 강도 / 제안 문턱**: AI가 고른 답의 확률이 계정별 제안 문턱 이상이면 일반 제안, 미만이면 약한 제안이다(복사한 제안은 일반 제안, 미분류 제안은 강도 없음). 강도는 제안을 만들 때 정해져 바뀌지 않고, 문턱은 계정 시간대 04:00 경계로 하루 최대 한 번 조정된다.
- **미분류**: 어느 라벨에도 넣지 않아 라벨이 없는 구간의 상태. 라벨 제안이 제시하거나(미분류 제안) 사용자가 확정할 수 있다.
- **확정 라벨**: 사용자가 승인하거나 다른 라벨을 골라 확정한 라벨. 최신 확정값만 집계와 이후 제안에 반영된다([ADR 0005](../../docs/adr/0005-separate-observation-and-personal-label-confirmation.md)).
- **라벨별 활동 시간 / 검토 대기 활동 시간 / 불투명 활동 시간**: 확정 시간, 미확정 시간, 불투명 시간을 서로 섞지 않고 따로 집계한다.

### 활동 분석

계산 규칙은 [활동 분석](activity-analytics.md)과 [지표 명세](../../docs/activity-analytics-metrics.md)를 본다.

- **앱 / 사이트 / 사용 대상**: 앱은 bundleId로 식별한다. 사이트는 브라우저 탭 URL의 eTLD+1이며 비교 키는 IDNA ASCII 소문자다. 사용 대상은 사용 시간과 전환을 세는 단위로, URL을 수집한 브라우저 구간은 사이트, URL이 없는 브라우저 구간은 그 브라우저 앱, 그 밖에는 그 앱이다. 앱 미확인 구간과 불투명 활동에는 사용 대상이 없다.
- **사용 시간**: 한 앱·사용 대상으로 관찰된 활동 구간의 시간 합계. 열린 구간은 마지막 관찰 시각까지, 수집 공백과 관찰 침묵은 넣지 않는다.
- **사용 대상 전환 / 라벨 전환**: 경계가 맞닿은 두 구간의 사용 대상(또는 유효한 확정 라벨)이 양쪽 모두 식별되고 서로 다를 때의 전환. 공백·침묵을 사이에 둔 변화는 전환이 아니다.
- **세션 분석 시간 / 이탈 활동 / 판정 대기 시간 / 집중 이탈**: 세션 분석 시간은 완료된 세션에서 일시중지 구간을 뺀 시간이다. 그 안에서 세션 라벨과 다른 라벨로 확정된 활동이 이탈 활동, 유효한 확정이 없어 판정할 수 없는 시간이 판정 대기 시간이다. 집중 이탈은 이탈이 시작된 뒤 세션 라벨 활동으로 돌아오거나 분석 시간이 끝날 때까지의 묶음이다.
- **일간 통계**: 계정 시간대 하루의 C1·C2·C7 결과와 그날 시작한 완료 세션의 합, 보조 값. 지난 날짜는 저장하고 원천이 바뀌면 다시 계산하며, 오늘은 조회할 때 계산한다.
- **다시 계산 표시**: 원천·지표 정의·계정 시간대가 바뀐 (계정, 날짜)에 붙는 표시. 표시가 남은 날짜는 저장된 일간 통계 대신 조회 때 원천에서 계산하고, 배치가 다시 저장하면 사라진다. "갱신 대기"·"dirty 플래그"라고 부르지 않는다.

### 에이전트 대화

동작은 [활동 에이전트](activity-agent.md)를 본다. 용어집 「에이전트 대화」의 용어는 다음과 같다.

- **에이전트 / 대화 / 답변**: 에이전트는 질문을 받아 그 계정의 관찰 사실·확정 라벨·집중 세션을 조회해 답하는 AI로 데이터를 바꾸지 않고 관찰되지 않은 동기를 추정하지 않는다. 대화는 한 계정이 에이전트와 주고받은 질문·답변의 묶음이고, 답변은 질문 하나에 대한 문장과 답변 근거의 쌍이다. "챗봇"·"채팅방"이라 부르지 않으며 대화는 집중 세션이 아니다.
- **답변 근거**: 답변을 만드는 동안 조회한 값을 서버가 그대로 붙인 목록이다. 모델이 쓴 글이 아니다.
- **답변 스트리밍 / 답변 중단 / 중단된 답변**: 스트리밍은 답변 근거와 문장 조각을 만들어지는 대로 보내는 응답 방식이며 저장되는 답변은 한 번에 받을 때와 같다. 답변 중단은 사용자가 답변을 만드는 중에 멈추게 하는 것으로, 문장이 있었으면 그때까지의 문장을 중단된 답변으로 저장하고 없었으면 그 질문을 저장하지 않는다. 연결이 끊긴 것은 답변 중단이 아니다.
- **이탈 패턴 / 조언 / 근거 부족**: 이탈 패턴은 기간과 세션 라벨로 고른 완료 세션들의 집중 이탈을 대상·방해 앱·경과 시간·복귀 여부로 집계한 관찰 사실(동기 없음)이다. 조언은 이탈 패턴에서 바로 끌어낸 행동 제안이며 일반 집중 기법은 포함하지 않는다. 근거 부족은 표본이 기준에 못 미쳐 결론과 조언을 보류하고 수치와 이유만 답하는 상태다.
- **사용량 정책**: 계정의 질문을 받을지 정하는 규칙. 베타에서는 항상 허용한다.

## 관련 페이지

- [활동 에이전트](activity-agent.md)
- [현재 구조](../architecture/current-structure.md)
- [유효한 결정](../decisions/active-decisions.md)
- [활동 분석](activity-analytics.md)
