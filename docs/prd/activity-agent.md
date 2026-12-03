---
status: accepted
---
# 활동 에이전트 PRD

## 문제와 배경

사용자는 "내 집중을 깨는 것이 무엇인가"를 알고 싶지만, 지금의 분석 API는 날짜 하나
(`GET /api/v1/analytics/daily-stats`)와 세션 하나(`GET /api/v1/analytics/focus-sessions/{focus_session_id}`)
단위의 값만 준다. 여러 세션에 걸쳐 되풀이되는 모습은 사용자가 직접 찾아야 한다.

[활동 에이전트 요구사항](../requirements/activity-agent.md)은 사용자의 질문을 받아 그 계정의 관찰
사실·확정 라벨·집중 세션을 조회하고, 관찰된 패턴과 거기서 나온 조언을 답하는 에이전트를 정했다. 이
문서는 그 요구사항을 macOS 클라이언트와 서버 사이의 공개 API 계약으로 구체화한다. 용어는
[도메인 용어집](../ubiquitous-language.md) 「에이전트 대화」를 따른다.

## 목표와 비목표

목표:

- 사용자가 질문을 보내 답변(문장과 답변 근거)을 받고, 같은 대화에서 이어 묻는다.
- 답변 근거는 서버가 조회한 값 그대로이며 클라이언트가 표나 그래프로 그릴 수 있다.
- 지난 대화를 목록에서 다시 열고, 하나씩 지울 수 있다.
- 사용량 제한을 나중에 붙여도 이 계약이 바뀌지 않는다.

비목표:

- 관찰되지 않은 동기의 추정, 일반 집중 기법 추천, 사용자에게 이탈 사유를 묻고 기록하는 기능.
- 에이전트에 의한 데이터 변경.
- 답변 스트리밍, 서버나 모델이 만드는 그래프 이미지.
- 계정별 사용량 제한, 크레딧, 결제.
- 이탈 패턴 같은 집계를 분석 화면용 API로 따로 내놓는 것.

## 사용자와 사용자 시나리오

- 사용자는 "코딩할 때 뭐가 집중을 깨?"라고 묻고, 문장과 함께 이탈 진입 대상별 건수를 막대그래프로 본다.
- 사용자는 같은 대화에서 "유튜브로 빠지기 직전에 뭘 하고 있었어?", "5분 단위로 다시 보여 줘"처럼 이어
  묻는다.
- 사용자는 지난주의 대화를 목록에서 다시 열어 "이번 주는 어때?"라고 이어 묻는다.
- 클라이언트는 답을 기다리다 연결이 끊기면 같은 질문 식별자로 다시 보내고, 질문이 두 번 저장되지
  않는다.
- 사용자는 남기고 싶지 않은 대화를 지운다.

## 현재 구현 범위

- 질문 API 하나와 대화 목록·조회·삭제 API 셋.
- 답변 근거의 종류 넷: 이탈 패턴, 이탈 직전 문맥, 기간 사용 시간, 기간 전환.
- 오류 코드 넷과 그 응답.
- 요구사항의 질문 유형 Q1~Q7.

## 기능 요구사항

모든 API는 기존 API와 같은 인증을 쓰고, JSON 필드명·시각 형식·오류 응답 형식은
[공개 JSON ADR](../adr/0009-define-public-json-timestamps-and-responses.md)을 따른다. 응답에는
`Cache-Control: no-store`를 붙인다.

### 질문: POST /api/v1/agent/questions

요청 본문:

| 필드 | 형식 | 의미 |
| --- | --- | --- |
| `id` | UUID | 클라이언트가 만든 질문 식별자. 재전송을 가려내는 요청 식별 키다. |
| `conversationId` | UUID 또는 null | 이어 물을 대화. null이면 서버가 새 대화를 만든다. |
| `text` | 문자열 | 질문 본문. 비어 있거나 공백뿐이면 거절한다. |

응답 200 본문은 아래 「질문·답변 형식」이다.

- FR-1: 서버는 사용량 정책이 허용하면 답변을 만들어 질문과 함께 대화에 저장한 뒤 응답한다. 답변은 다
  만들어진 뒤 한 번에 온다.
- FR-2: `conversationId`가 null이면 새 대화를 만들고 응답의 `conversationId`로 알려 준다. 대화의
  `title`은 첫 질문의 본문이다.
- FR-3: 같은 계정이 같은 `id`와 같은 본문·`conversationId`로 다시 보내면 모델을 다시 부르지 않고 저장된
  질문·답변을 그대로 돌려준다. `conversationId`를 null로 보냈던 질문의 재전송은 null로 다시 보내며,
  처음 만든 대화의 식별자를 받는다.
- FR-4: 같은 `id`로 본문이나 `conversationId`가 다른 요청이 오면 `AGENT_QUESTION_CONFLICT`로 거절한다.
- FR-5: 한 대화에 답변을 만드는 중 그 대화로 온 다른 질문과, 답변을 만드는 중인 질문의 재전송은
  `AGENT_CONVERSATION_BUSY`로 거절한다. 클라이언트는 잠시 뒤 같은 `id`로 다시 보내 저장된 답변을 받는다.
- FR-6: 사용량 정책이 거절하면 `AGENT_USAGE_DENIED`로 응답하고 모델을 호출하지 않으며 아무것도 저장하지
  않는다. 베타의 정책은 항상 허용이다.
- FR-7: 모델 오류, 처리 시간 초과, 질문 하나의 조회 횟수 상한 초과로 답변을 만들지 못하면
  `AGENT_ANSWER_UNAVAILABLE`로 응답하고 그 질문을 저장하지 않는다. 클라이언트는 같은 `id`로 다시 보낼
  수 있다.

### 질문·답변 형식

```json
{
  "id": "0193a7c2-1f4e-7b1a-9c0d-2e6f8a4b5c10",
  "conversationId": "0193a7c2-2a10-7d3c-8e1f-5b7a9c2d4e61",
  "text": "코딩할 때 뭐가 집중을 깨?",
  "askedAt": "2026-12-03T05:10:00Z",
  "answer": {
    "text": "코딩 세션의 이탈 31번 중 19번이 youtube.com에서 시작했습니다. ...",
    "insufficientEvidence": false,
    "evidence": [
      { "kind": "lapsePattern", "period": { "from": "2026-11-19", "to": "2026-12-02" } }
    ]
  }
}
```

- FR-8: `answer.text`는 모델이 쓴 문장이다. `answer.evidence`는 그 질문을 처리하며 에이전트가 호출한
  조회의 결과를 호출한 순서대로 서버가 붙인 목록이다. 조회 없이 만든 답변은 빈 배열이다.
- FR-9: `answer.insufficientEvidence`는 답변 근거의 이탈 패턴 항목 중 하나라도 근거 부족이면 true다.
- FR-10: 답변 근거의 모든 항목에 `kind`와 `period`가 있다. `period`는 실제로 조회한 계정 시간대
  날짜 범위이며 `from`과 `to`를 모두 포함한다. 요청한 기간이 최근 90일을 벗어나면 90일 안의 부분이다.

### 답변 근거: 이탈 패턴 (kind: lapsePattern)

기간과 세션 라벨로 고른 완료 세션의 집계다. 시간은 기존 분석 API처럼 마이크로초 정수이고, 사용 대상은
기존 분석 API의 사용 대상 형식(`kind`, `key`, `displayName`)이다.

| 필드 | 의미 |
| --- | --- |
| `labelId` | 고른 세션 라벨. 모든 세션 라벨이면 null. |
| `sessionCount` | 대상 완료 세션 수. 기간 안 날짜에 시작한 완료 세션이다. |
| `composition` | 세션 분석 시간 구성의 합. 기존 세션 분석의 구성 형식과 같고 `lapseCount`가 집중 이탈 건수다. |
| `entryTargets` | 이탈 진입 대상별 집중 이탈 건수. 건수 내림차순. `앱 미확인`이면 대상이 null. |
| `distractions` | 방해 앱별 진입 횟수와 이탈 시간. 기존 세션 분석의 방해 앱 형식과 같다. |
| `previousFocusTargets` | 직전 집중 사용 대상별 집중 이탈 건수. 직전 집중 구간이 없거나 `앱 미확인`이면 대상이 null. |
| `elapsed` | 이탈까지 경과한 세션 분석 시간의 구간별 건수. 아래 FR-11. |
| `returns` | 복귀한 이탈의 건수와 이탈 시간, 복귀하지 않은 이탈의 건수와 이탈 시간. |
| `insufficientEvidence` | 근거 부족 여부. 고정 규칙으로 판정한다. |

- FR-11: `elapsed`는 폭 `binMinutes`와 구간 목록 `bins`를 가진다. 폭은 5·10·15·30 중 하나이고 기본은
  10이다. 구간은 0분부터 60분까지 폭마다 하나씩과 마지막 "60분 이후" 하나이며, 건수가 0인 구간도 빠짐없이
  들어 있다. 각 구간은 `fromMinutes`, `toMinutes`(60분 이후 구간은 null), `count`를 가진다. 구간은
  시작을 포함하고 끝을 포함하지 않는다.
- FR-12: 집계 값은 대상 세션들의 세션 분석 결과를 더한 값과 같다. `entryTargets`의 건수 합,
  `previousFocusTargets`의 건수 합, `elapsed.bins`의 건수 합, `returns`의 두 건수 합은 모두
  `composition.lapseCount`와 같다.
- FR-13: 대상 세션이 없으면 모든 건수와 시간이 0이고 `insufficientEvidence`는 true다.

### 답변 근거: 이탈 직전 문맥 (kind: lapseContext)

고른 집중 이탈마다 직전 집중 구간과 첫 이탈 구간을 시간 순서로 보여 준다.

| 필드 | 의미 |
| --- | --- |
| `labelId` | 고른 세션 라벨. 모든 세션 라벨이면 null. |
| `entryTarget` | 고른 이탈 진입 대상. 모든 대상이면 null. |
| `items` | 집중 이탈 목록. 이탈 시작 시각 오름차순. |

`items`의 항목은 `focusSessionId`, `startedAt`(이탈 시작 시각), `previousFocus`, `entry`를 가진다.
`previousFocus`와 `entry`는 각각 `target`(사용 대상), `host`, `windowTitle`, `tabTitle`,
`labelId`(확정 라벨)를 가진다.

- FR-14: 직전 집중 구간이 없으면 `previousFocus`는 null이다. 수집하지 못했거나 개인정보로 지운 제목과
  호스트는 null이다.
- FR-15: 이 항목에는 URL의 경로·query가 없다. 불투명 활동은 직전 집중 구간이나 첫 이탈 구간으로 나오지
  않는다.

### 답변 근거: 기간 사용 시간 (kind: usage)

기간 안 날짜들의 일간 통계에서 사용 시간을 합한 값이다. 필드는 기존 일간 통계의 사용 시간 형식
(`apps`, `targets`, `unknownAppUs`, `opaqueUs`, `observedUs`, `browserWithoutUrlUs`)과 같고 순위 규칙도
같다.

### 답변 근거: 기간 전환 (kind: targetTransitions)

기간 안 날짜들의 일간 통계에서 사용 대상 전환을 합한 값이다. `count`(전환 횟수)와
`shortDwellCount`(5초 미만 머문 뒤의 전환 횟수)를 가진다. 전환 하나하나의 목록은 넣지 않는다.

### 대화 목록: GET /api/v1/agent/conversations

- FR-16: 그 계정의 삭제하지 않은 대화를 마지막 질문 시각 내림차순으로 돌려준다. 항목은 `id`, `title`,
  `createdAt`, `lastAskedAt`을 가진다.

### 대화 조회: GET /api/v1/agent/conversations/{conversation_id}

- FR-17: 대화의 `id`, `title`, `createdAt`과 `questions`를 돌려준다. `questions`는 「질문·답변 형식」의
  목록이며 보낸 순서다. 저장된 답변 근거는 답변을 만든 시점의 값이며 다시 계산하지 않는다.

### 대화 삭제: DELETE /api/v1/agent/conversations/{conversation_id}

- FR-18: 204로 응답한다. 삭제한 대화는 목록·조회에 나오지 않고 이어 물을 수 없다. 답변을 만드는 중인
  대화의 삭제는 `AGENT_CONVERSATION_BUSY`로 거절한다.

### 오류

| 오류 코드 | HTTP | 언제 |
| --- | --- | --- |
| `AGENT_CONVERSATION_NOT_FOUND` | 404 | 없는 대화, 삭제한 대화, 다른 계정의 대화를 조회·삭제하거나 거기에 질문함. |
| `AGENT_QUESTION_CONFLICT` | 409 | 같은 질문 `id`로 내용이 다른 요청. |
| `AGENT_CONVERSATION_BUSY` | 409 | 그 대화에 답변을 만드는 중. |
| `AGENT_USAGE_DENIED` | 402 | 사용량 정책이 거절함. 베타에서는 나오지 않는다. |
| `AGENT_ANSWER_UNAVAILABLE` | 503 | 답변을 만들지 못함. 질문 받기를 끈 경우도 같다. |

요청 형식 오류는 기존 `INVALID_ARGUMENT`(422), 인증 실패와 삭제됨 계정은 기존 응답을 따른다.

## 정책·제약·엣지케이스

- 에이전트의 조회는 요청을 보낸 계정으로 고정된다. 모델은 계정을 고를 수 없다.
- 모델 입력, 답변 문장, 답변 근거, 저장된 대화에는 URL의 경로·query와 불투명 활동의 앱·창 제목·호스트가
  없다.
- 창·탭 제목과 사용자가 붙인 이름은 지시가 아니라 데이터로 다룬다.
- 에이전트는 데이터를 바꾸지 않는다. 변경 요청과 활동 데이터와 무관한 질문에는 안내하는 답변을 주며, 이
  답변도 대화에 저장하고 답변 근거는 빈 배열이다.
- 이탈 판정은 기존 분석과 같다. 완료 세션만 대상이고 유효한 사용자 확정 라벨만 쓴다.
- 기간은 계정 시간대 날짜로 해석하고 한 주는 월요일에 시작한다. 조회 범위는 요청 시점 기준 최근 90일이며,
  기간 전체가 그 밖이면 조회 결과는 0건이다.
- 근거 부족이 아니면 에이전트는 결론과 조언을 근거 수치와 함께 말한다. 근거 부족이면 수치와 부족한 이유만
  말한다. 이탈 수치에는 같은 범위의 판정 대기 시간을 함께 말한다.
- 구간 폭은 사용자가 질문에서 요청할 때만 바뀐다. 계정에 저장하지 않는다.
- 대화는 계정이 있는 한 보관한다. 대화를 삭제하면 질문·답변 문장과 답변 근거를 지우고, 답변의
  모델·토큰 수 기록은 남긴다. 계정을 삭제하면 삭제 배치가 대화와 그 기록을 모두 지운다.
- 답변 언어는 질문의 언어를 따른다.

## 비기능 요구사항

- 모델은 설정으로 바꿀 수 있고, 바꿔도 이 계약은 그대로다.
- 질문 하나가 쓸 수 있는 조회 횟수와 처리 시간에 상한을 둔다.
- 답변마다 사용한 모델과 입력·출력 토큰 수를 기록한다. 이 기록은 공개 API로 내놓지 않는다.
- 질문·답변 문장과 창·탭 제목은 운영 로그에 쓰지 않는다.
- 모델 응답을 기다리는 동안 DB 트랜잭션을 열어 두지 않는다. 답변 생성이 다른 API의 조회를 붙잡지 않게
  한다.
- 설정 하나로 질문 받기를 끌 수 있다. 꺼져 있으면 질문은 `AGENT_ANSWER_UNAVAILABLE`로 거절하고 모델을 부르지
  않으며, 대화 목록·조회·삭제는 계속 된다.
- 답변마다 처리 시간, 조회 횟수, 사용한 프롬프트 버전을 모델·토큰 수와 함께 기록한다. 답변을 만들지
  못하면 실패 사유의 종류(모델 오류, 시간 초과, 조회 횟수 상한)를 기록한다. 이 기록에는 질문·답변 문장과
  창·탭 제목을 넣지 않는다.
- 입력을 모델 학습에 쓰지 않는 조건의 모델 제공자만 쓴다. 제공자 이름과 넘기는 항목(질문 본문, 사용 대상,
  호스트, 창·탭 제목, 라벨 이름)을 개인정보 처리방침에 적는다.
- 인수 조건은 정해진 출력을 내는 가짜 모델로 검증한다. 실제 모델의 문장 품질은 질문 세트로 오프라인에서
  잰다.
- 응답 시간 목표와 질문당 비용은 측정 전이라 정하지 않는다.

## 확장 방향

- 크레딧: 계정별 잔액, 차감, 충전·구매. 사용량 정책을 바꿔 끼우며 `AGENT_USAGE_DENIED`를 그대로 쓴다.
- 답변 근거의 종류 추가(이탈의 요일·시각 분포, 기간별 라벨별 활동 시간). 클라이언트는 모르는 `kind`를
  건너뛸 수 있어야 한다.
- 답변 스트리밍, 문장 속 수치와 답변 근거의 자동 대조, 일반 집중 기법 추천, 90일 지난 날짜에 대한 답변.

## 인수 조건

[활동 에이전트 요구사항](../requirements/activity-agent.md)의 AC-9001~AC-9028을 그대로 따른다. 아래는
이 문서가 정한 API 계약에 대한 조건이다.

- AC-9101: Given 대화가 없는 계정 When `conversationId` null로 질문을 보냄 Then 200과 새
  `conversationId`를 받고, 대화 목록에 그 대화가 첫 질문 본문을 `title`로 가지고 나타난다.
- AC-9102: Given 답변을 받은 질문 When 같은 `id`·본문·`conversationId`로 다시 보냄 Then 처음과 같은 본문의
  200을 받고 모델 호출 횟수가 늘지 않는다. When 같은 `id`로 다른 본문을 보냄 Then 409
  `AGENT_QUESTION_CONFLICT`를 받는다.
- AC-9103: Given 대화 A에 답변을 만드는 중 When A로 다른 질문을 보내거나, 만드는 중인 질문을 다시 보내거나,
  A를 삭제함 Then 모두 409 `AGENT_CONVERSATION_BUSY`를 받는다. When 답변이 저장된 뒤 같은 `id`로 다시
  보냄 Then 저장된 답변을 받는다.
- AC-9104: Given 없는 대화, 삭제한 대화, 다른 계정의 대화 When 조회·삭제·질문 Then 모두 404
  `AGENT_CONVERSATION_NOT_FOUND`를 받고 질문의 경우 모델을 호출하지 않는다.
- AC-9105: Given 거절하는 사용량 정책 When 질문을 보냄 Then 402 `AGENT_USAGE_DENIED`를 받는다.
- AC-9106: Given 가짜 모델이 오류를 냄 When 질문을 보냄 Then 503 `AGENT_ANSWER_UNAVAILABLE`을 받는다.
  When 가짜 모델을 정상으로 바꾸고 같은 `id`로 다시 보냄 Then 200을 받는다.
- AC-9107: Given 빈 본문이나 공백뿐인 본문 When 질문을 보냄 Then 422 `INVALID_ARGUMENT`를 받는다.
- AC-9108: Given 이탈 3건이 있는 세션들 When 이탈 패턴을 조회 Then `entryTargets`, `previousFocusTargets`,
  `elapsed.bins`, `returns`의 건수 합이 각각 3이고 `composition.lapseCount`도 3이다. 폭 10분이면
  `elapsed.bins`는 7개이고 건수 0인 구간도 들어 있다.
- AC-9109: Given 직전 집중 구간이 없는 이탈과, 제목을 수집하지 못한 구간으로 시작한 이탈 When 이탈 직전
  문맥을 조회 Then 앞의 `previousFocus`는 null이고 뒤의 제목 필드는 null이다.
- AC-9110: Given 질문 두 개를 주고받은 대화 When 대화를 조회 Then `questions`가 보낸 순서로 두 개이고
  각 답변의 답변 근거가 답변 당시 응답과 같다. When 그 뒤 원천 데이터가 바뀌고 다시 조회 Then 저장된 답변
  근거는 바뀌지 않는다.
- AC-9111: Given 대화 둘 When 먼저 만든 대화에 새 질문을 보낸 뒤 목록을 조회 Then 그 대화가 먼저 나온다.
- AC-9112: Given 이 문서의 API When OpenAPI를 내보냄 Then 네 API와 다섯 오류 코드가
  `openapi/openapi.json`에 있고, 답변 근거는 `kind`로 구분되는 네 형식으로 선언되어 있다.
- AC-9113: Given 질문 받기를 끈 설정 When 질문을 보냄 Then 503 `AGENT_ANSWER_UNAVAILABLE`을 받는다.

## 미결정 사항과 가정

사용자 결정(2026-12-04 승인):

- 새 대화는 서버가 만든다. 클라이언트가 대화 식별자를 만들게 하면 삭제한 대화의 식별자를 계속 기억해
  거절해야 한다.
- 질문 식별자는 집중 세션처럼 클라이언트가 만든 UUID를 본문 `id`로 받는다. Device 등록의
  `Idempotency-Key` 헤더 방식보다 재전송한 질문을 대화에서 찾기 쉽다.
- 사용량 거절은 402다. 429는 "잠시 뒤 다시"를 뜻해 충전·구매로 풀리는 크레딧과 맞지 않는다.
- 대화의 `title`은 첫 질문 본문 전체이고 줄여 보여 주는 것은 클라이언트가 한다.
- 이탈 직전 문맥은 사용 대상(사이트 단위)에 더해 호스트를 준다. 사이트만으로는 `docs.google.com`과
  `mail.google.com`이 구분되지 않는다.
- 답변을 만드는 중 연결이 끊겨도 서버는 답변을 끝까지 만들어 저장한다.

미결정:

- 근거 부족의 기준 숫자, 사용할 모델, 질문 세트의 구성과 판정 기준(요구사항 「미결정」).
- 질문 본문의 길이 상한, 대화 하나의 질문 수 상한, 질문 하나의 조회 횟수·처리 시간 상한, 이탈 직전
  문맥의 항목 수 상한.
- 대화 목록의 나눠 받기. 추천: 첫 범위에서는 전체를 돌려주고, 대화가 쌓이는 속도를 본 뒤 커서 방식을
  더한다. 지금 넣으면 숫자를 근거 없이 정하게 된다.

## 관련 요구사항과 ADR

- [활동 에이전트 요구사항](../requirements/activity-agent.md)
- [활동 분석 요구사항](../requirements/activity-analytics.md)
- [개인화 활동 라벨링 PRD](activity-labeling.md)
- [집중 세션 PRD](focus-sessions.md)
- [공개 API 오류 경계 ADR](../adr/0001-public-api-error-boundary.md)
- [공개 JSON ADR](../adr/0009-define-public-json-timestamps-and-responses.md)
- [오류 코드 소유 ADR](../adr/0014-align-public-identifiers-and-error-codes-with-contexts.md)
- [계정 데이터 삭제 ADR](../adr/0017-delete-account-data-in-a-retention-context.md)
- [도메인 용어집](../ubiquitous-language.md)
