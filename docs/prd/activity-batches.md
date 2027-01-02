---
status: accepted
---

# 활동 배치 수락과 비동기 처리 PRD

## 문제와 배경

macOS 클라이언트는 수집한 활동 레코드를 함께 전송하고, 서버의 원본 저장과
타임라인 계산이 끝나기 전에 전달 수락 여부를 확인해야 한다. 응답 유실에 따른
재전송은 안전해야 하며, 개별 원본의 중복·순번 충돌과 배치 전체를
실패시키는 집중 세션 연결 오류를 구분해야 한다. 사용자는 DB에 반영된 결과를
열린 타임라인 화면에서 확인한다.

## 목표와 비목표

### 목표

- 한 Device의 활동 레코드를 배치로 수락하고 DB 처리를 별도로 수행한다.
- 전달 수락, 원본별 거절, 채택 집합의 DB 반영을 구분한다.
- 재전송·순번 누락·역순 도착에도 원본을 중복 반영하지 않는다.
- 계정·Device 격리와 원본·타임라인 변경의 원자성을 유지한다.
- 클라이언트 배치 전송·재시도와 열린 화면의 주기적 조회를 정의한다.

### 비목표

- 운영 Kafka 배포·다중 브로커 장애 내성·운영 retention·복제 정책, Outbox·CDC.
- 원본별 부분 실패를 클라이언트에 알리는 응답·조회·복구 계약.
- 단조 시계 도입, 원본 시각 자동 보정, 단일 활성 Device 강제.
- 다른 macOS 기능·UI 전체 재설계·인증 정책 변경, 분석·AI 신규 기능.

## 사용자와 사용자 시나리오

- 활동 수집 클라이언트는 한 Device의 원본들을 모아 보내고 전달 수락 후 다음
  배치를 전송한다. DB 처리 완료까지 업로드 요청을 유지하지 않는다.
- 클라이언트는 응답이 확인되지 않으면 같은 식별자와 내용으로 재전송한다.
- 서버는 원본별 중복·충돌과 집중 세션 연결을 검사해 채택할 원본을 결정한다.
- 사용자는 화면을 열거나 재활성화하면 최신 타임라인을 조회하고, 화면이 열려 있는
  동안 후속 반영 결과를 주기적으로 확인한다.
- 운영자는 Consumer가 건너뛰거나 처리를 멈춘 배치를 로그의 Kafka 위치로 확인한다.

## 현재 구현 범위

애플리케이션과 독립된 Kafka를 통한 배치 수락과 별도 처리, 원본별 채택·거절, 타임라인 갱신,
정상 DB 처리와 중복 안전성, 처리하지 못한 배치의 건너뜀과 일시 실패 재시도를 이번 목표로 둔다. 단건 활동 POST는 배치 API로
대체한다. 클라이언트 연동은 배치 생성·전송·수락 확인·재시도와 타임라인 polling이다.

날짜별 조회·구간 계산·라벨 적용성은 [관찰 타임라인 PRD](observation-timeline.md)를,
집중 세션 연결의 유효성은 [집중 세션 PRD](focus-sessions.md)를 따른다.

## 이번 Kafka 전환의 합의 범위

2026-10-18 승인한 정상 전달·처리 설계를 반영한 목표 문서다. 구현 완료 보고가 아니다.
[Plan Issue #61](https://github.com/jolvy/mosemo/issues/61)을 기준으로 서버를 변경하며
클라이언트 요구는 기존 범위로 유지한다.

- 배치 전체 rollback·소유권·시간·중복 검증은 이번에도 유지한다.
- 처리하지 못한 배치의 정책은 2026-11-22 [Issue #349](https://github.com/jolvy/mosemo/issues/349)에서 [Kafka 전달 ADR](../adr/0006-deliver-activity-batches-through-kafka.md) 「처리 실패 정책」으로 정했다
  (아래 「처리 실패」).

현재 서버의 공개 수락 경로는 Kafka Publisher만 실행하며 Consumer는 별도
프로세스로 실행한다. 직접 DB 처리용 `/activities/batches/legacy`는 별도 계약이다.
정상 전달 경로의 재현 명령과 TC-1~9 테스트 대응은
[README](../../README.md#real-broker-tests), 실행 결과와 검증한 revision·diff는
[검증 Issue #66](https://github.com/jolvy/mosemo/issues/66)에서 관리한다.
이는 macOS 인수 조건의 완료를 뜻하지 않으며, 현재 서버를 운영 준비 완료로 보지 않는다.

## 기능 요구사항

### Kafka 메시지·실행·receipt 계약

- HTTP 요청은 기존 batchId·deviceId·records이며 accountId는 인증에서 결정한다.
  별도 Pydantic 내부 메시지의 value에는 accountId·batchId·deviceId·records를 담는다.
  인증 계정으로 value를 채운 뒤 같은 UUID의 UTF-8 문자열을 key로 생성한다.
  accountId header는 사용하지 않으며 Consumer가 key·value의 계정 일치를 검증한다.
- HTTP 원본 bytes 보존과 JSON 문자열의 이중 포장은 요구하지 않는다.
- 토픽 초기화 설정으로 partition 2개를 생성한다. 앱은 개수·번호를 직접 지정하지
  않고 기본 key partitioner를 사용한다. 계정 전용 partition은 아니다.
- partition 내부는 DB commit·해당 위치 offset commit 후 다음 배치를 시작한다.
  partition 간은 병렬로 최대 두 배치를 처리한다. 다른 partition의 미처리 offset을
  넘어 확정하지 않는다. 계정 순서는 Kafka 기록 순서이며 관찰 원본 정렬 규칙과 구분한다.
- API와 Consumer는 별도 진입점·프로세스로 실행하고 코드·업무 처리를 공유한다.
- 발행은 acks=1을 사용하고 producer idempotence는 쓰지 않는다. producer 재전송으로 생긴 중복도 receipt가 막는다.
  유효한 committed offset은 이어서 읽고 없을 때에만 earliest로 현재 보관된 처음부터 읽는다.
- Consumer 정상 종료는 새 배치 실행을 멈추고 실행 중인 최대 두 배치의 DB·offset 확정을
  최대 30초 기다린 후 자원을 정리한다. 전체 대기 메시지를 처리하는 종료가 아니며
  FastAPI 서버의 종료 대기 설정과 구분한다.
- 2026-10-20 추가 승인: Kafka 시작 예외는 단일 API worker·Consumer 프로세스의
  비정상 종료로 전파하며 같은 프로세스 안에서 시작을 재시도하지 않는다. 시작 task의
  취소도 프로세스 경계로 전파한다. Consumer의 SIGINT·SIGTERM 종료 요청은 시작을
  취소하고 정상 종료할 수 있다. 재시작 책임은 외부 supervisor에 있으며 실제 배포·재시작
  설정은 범위 밖이다. 부분 시작된 FastStream 내부 자원의 정리 완료는 보장하지 않는다.
  정상 종료의 최대 30초 대기와 DB commit 후 offset ACK 계약은 유지한다.
- Kafka 발행 확인은 최대 5초 기다리며 기존 HTTP 전체 수락 제한도 유지한다.
  Publisher 동시 발행 수와 내부 Kafka 메시지 크기에 애플리케이션 자체의 추가 제한을
  두지 않는다. 기존 HTTP 본문 512 KiB와 Kafka·클라이언트 자체 한도는 적용된다.
  최대 유효 HTTP 입력의 실제 직렬화 결과가 전달 가능한지 검증한다.
  로컬 단일 broker의 ACK를 운영 복제 내성으로 표현하지 않는다.
- receipt는 accountId·deviceId·batchId로 식별하고 fingerprint·results·processedAt을
  유지한다. fingerprint는 검증된 batchId·deviceId·records를 기본값 포함·키 정렬·배열
  순서 유지로 정규화해 SHA-256 64자리 해시로 저장한다. 같으면 기존 결과, 다르면 충돌이다.
- receipt는 3일 보관하고 저장되지 않은 원본의 결과만 적는다. [ADR 0022](../adr/0022-keep-activity-originals-in-s3-and-three-days-in-db.md) 「적용 순서」에 이르기 전까지는 모두
  적고 지우지 않는다.
- receipt source와 Processor의 원본 bytes 인자를 제거한다. 운영·보존 데이터가 없다는
  사용자 전제로 기존 생성 migration에서 컬럼을 직접 제거하며 새 이관 migration은 만들지 않는다.

### 배치 수락

`POST /api/v1/activities/batches`는 Bearer 인증을 요구한다. 계정은 인증 결과에서
결정하고 body에서 받지 않는다. `deviceId`는 해당 계정에 등록된 Device여야 한다.

| 항목 | 계약 |
| --- | --- |
| 최상위 요청 | UUID batchId, UUID deviceId, records 배열 |
| 원본 개수 | 1~200건 |
| 본문 크기 | 비압축 JSON 전체 512 KiB 이하 |
| 개별 원본 | eventId, sequence, recordType, observedAt, timezoneId, utcOffsetMinutes, 선택 focusSessionId, 종류별 context 또는 state/reason |
| Device 지정 | 최상위 deviceId를 모든 원본에 적용하며 개별 원본에는 반복하지 않음 |
| 수락 기간 | 모든 원본의 observedAt이 수락 시각보다 늦지 않고, `수락 시각 − 24시간 ≤ observedAt` 이거나 장애 기간 안, 양 끝 포함 |
| 성공 응답 | 202, batchId와 status: accepted만 반환 |

수락 시각은 서버가 HTTP 요청을 수락할 때의 서버 시계(UTC)다. 비교는 시간대와
무관한 절대 시간이며 계정 시간대와 원본의 timezoneId·utcOffsetMinutes는 쓰지 않는다.
미래 쪽 허용 오차는 없다. 원본 하나라도 수락 기간을 벗어나면 발행하지 않고 배치
전체를 거절한다. 판단은 HTTP 수락 시점에 한 번만 하며 Handler는 다시 검사하지 않는다.
직접 처리 경로 `/activities/batches/legacy`도 같은 규칙으로 거절하고 receipt·원본·
타임라인을 저장하지 않는다.

**장애 기간**은 서버 장애가 있었던 구간(시작, 끝)이며 운영자가 서버에 설정한다. 그 안에
관찰한 원본은 24시간이 지나도 받는다. 장애 기간 안이어도 수락 시각보다 늦은 원본은
거절한다. 기간은 하나이고 평소에는 없으며, 끝은 미래여도 된다. 서버는 시작할 때
`OUTAGE_START`·`OUTAGE_END`(시간대가 있는 ISO 8601 시각)를 한 번 읽는다. 둘 다 없거나 빈
값이면 장애 기간이 없고, 하나만 있거나 시각이 아니거나 시간대가 없거나 시작이 끝보다
늦으면 API가 시작에 실패한다. 설정 절차는
[배포 문서](../../infra/deployment/README.md#서버-장애-뒤-기록-받기)를 따른다.

입력 검증과 Device 귀속 확인이 끝난 배치 전체를 Kafka에 발행하고 브로커 ACK를
확인한 뒤 수락 응답을 반환한다. Handler의 원본 저장·타임라인 갱신·DB commit은
기다리지 않는다. 원본별 처리 결과,
최초 저장 시각, DB 완료 시각은 수락 응답에 포함하지 않는다.

| 수락 실패 조건 | HTTP 상태 |
| --- | --- |
| 인증 실패 | 401 |
| Device 미등록·귀속 불일치 | 404 |
| JSON 본문 크기 초과 | 413 |
| 스키마·빈 배열·건수·필드 검증 실패(문자열 값의 NUL 문자, `sequence` > 2^63 − 1, `utcOffsetMinutes`가 −1440~1440 밖 포함) | 422 `INVALID_ARGUMENT` |
| 수락 기간을 벗어난 원본 포함(`/activities/batches`는 Kafka가 응답할 때) | 422 `ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW` |
| 발행 실패·ACK 제한 시간 초과·미시작·종료 중·용량 부족, `/activities/batches`에서 Kafka가 응답하지 않는 동안의 수락 기간을 벗어난 원본 | 503 |

검사 순서는 두 경로가 같다: 본문 검증 → 인증 → Device 귀속 → 수락 기간 → 발행
(legacy는 타임라인 잠금과 처리). `/activities/batches`는 수락 기간을 벗어난 원본이 있으면
Kafka가 응답하는지 확인해, 응답하면 위 422를, 응답하지 않으면 `Retry-After: 1`과 함께 503
`ACTIVITY_DELIVERY_UNAVAILABLE`을 반환하고 발행하지 않는다(**Kafka가 멈춘 동안의 응답**).
앱은 422를 받은 원본을 버리고 503을 받은 원본은 보관하기 때문이다. 미래 원본도 같다.
벗어난 원본이 없으면 확인 없이 발행한다. legacy는 Kafka를 쓰지 않으므로 바로 422를 준다.
수락 기간 오류의 `details`는 벗어난 원본마다 요청
순서대로 하나씩 담는다. `loc`는 `["body", "records", i, "observedAt"]`(i는 0부터 센
원본 위치), `type`은 `activity_record_outside_acceptance_window`, `msg`는 오류
`message`(`Activity record is outside the acceptance window`)와 같다.

오류는 공통 오류 형식을 따른다. 입력 검증 실패 시 일부 원본도 전달하지 않으며,
배치 전체를 하나의 메시지로 발행한다. ACK를 확인하지 못하면 202를 반환하지
않지만 브로커에는 기록됐을 수 있으므로 같은 batchId·내용으로 재시도한다.

### 원본별 처리와 트랜잭션

- 같은 계정·Device·batchId와 같은 내용의 재시도는 기존 결과를 중복 반영하지 않는다.
  같은 batchId의 내용 변경은 내부 거절·진단 대상이며 기존 결과를 덮어쓰지 않는다.
  HTTP 수락 단계에서 동기 DB 대조로 즉시 409를 반환하는 계약은 두지 않는다.
- 이미 저장된 eventId는 다시 처리하거나 덮어쓰지 않는다. 다른 계정·Device의
  원본이나 처리 결과를 재사용·노출하지 않는다.
- 같은 Device sequence의 서로 다른 원본은 먼저 온 기록을 유지하고 후발 원본만
  거절한다. 한 배치 안의 중복도 한 번만 반영하고 승자 선택은 결정적이어야 한다.
- Handler에서 집중 세션 소유권·시간 검증에 실패하면 배치 전체를 롤백하고 그 배치를
  건너뛴다. 해당 원본만 제외하거나 연결만 제거해 저장하지 않는다.
- 채택된 원본과 타임라인 변경은 하나의 DB 트랜잭션으로 반영한다. DB 장애가
  발생하면 채택 집합의 변경을 모두 롤백한다.
- 같은 Device에서 sequence가 증가하는데 관찰 시각이 감소하면 배치 전체를
  롤백하고 그 배치를 건너뛴다. 시각이나 구간 경계를 임의로 보정하지 않는다.

### 순서와 타임라인 반영

Device 내 순서는 sequence다. 연속된 숫자를 요구하지 않으며, 미사용 낮은
sequence가 늦게 도착해도 관찰 시각 역행이 없다면 저장하고 재구성한다.
늦은 도착과 과거 삽입은 수락 기간(수락 시각 기준 24시간, 또는 장애 기간) 안에서만 허용한다.
여러 Device를 합친 순서와 구간 의미는 관찰 타임라인 PRD에서 정의한다.

append는 마지막 상태에서 증분 계산하고, 과거 변경은 배치 단위로 묶어 영향을
받는 지점부터 계산한다. 기존 상태·경계와 일치하는 안전한 지점에서 중단한다.
문맥 동등성, 불투명 활동, 수집 공백, 60초 병합, 길이 없는 구간, 날짜 경계,
내용 버전과 라벨 적용성은 보존한다.

### 처리 실패

partition별 순차·partition 간 최대 두 배치 처리와 HTTP 요청에서 독립된 DB
세션·트랜잭션은 이번 범위다. Publisher에는 별도 동시 발행 수 제한을 두지 않는다.
Consumer는 처리하지 못한 배치를 실패 종류에 따라 다루며 근거는 [Kafka 전달 ADR](../adr/0006-deliver-activity-batches-through-kafka.md) 「처리 실패 정책」이다.

| 종류 | 해당 실패 | 처리 |
| --- | --- | --- |
| 영구 실패 | 형식이 틀린 메시지, 집중 세션 연결 오류·관찰 시각 역행·Device 소유권 불일치·내용 충돌 같은 배치 규칙 위반 | 재시도 없이 로그를 남기고 ACK한 뒤 다음 메시지로 넘어간다. 형식이 틀린 메시지는 로그 전에 건너뛴 배치 토픽에 넣고, 배치 규칙 위반은 넣지 않는다 |
| 일시 실패 | 계정 잠금 대기 초과, DB 오류, 연결 풀 대기 초과, `OSError` | 최초 시도 포함 최대 5회, 1/2/4/8초 대기로 같은 메시지를 재시도한다. 모두 실패하면 ACK 없이 Consumer를 끝낸다. 다만 마지막 예외가 `DBAPIError`이고 SQLSTATE가 22 또는 23으로 시작하면 건너뛴 배치 토픽에 넣고 ERROR 로그를 남기고 ACK한 뒤 건너뛴다 |
| 그 밖의 예외 | 위에 없는 모든 예외 | 재시도 없이 건너뛴 배치 토픽에 넣고 ERROR 로그를 남기고 ACK한 뒤 다음 메시지로 넘어간다 |

중복·sequence 충돌은 정상 처리 결과이며 장애 재시도 대상이 아니다. 코드나 버전이 바뀌면
처리될 수 있는 건너뜀(형식이 틀린 메시지, 그 밖의 예외, 5회 뒤에도 남은 SQLSTATE 22·23)은 원래
key·value와 원래 위치·`error_code` 헤더를 담아 건너뛴 배치 토픽
`activities.registration-requested.skipped`(`BATCH_SKIPPED_TOPIC`, 보관 30일, [ADR 0022](../adr/0022-keep-activity-originals-in-s3-and-three-days-in-db.md) 적용 뒤 7일)에 넣은 뒤 ACK한다.
배치 규칙 위반은 다시 넣어도 같은 결과라 넣지 않으며, 원래 토픽의 보관 기간 동안 Kafka에 남고
로그의 위치(`topic`, `partition`, `offset`)로 찾는다. 건너뛴 배치 토픽 발행이 실패하면 ACK 없이
Consumer를 끝내고, 재시작한 Consumer가 같은 메시지부터 다시 처리한다. 같은 메시지가 건너뛴 배치
토픽에 두 번 들어갈 수 있다. 같은 Device의 뒤 배치는 보류하지 않고 정상 처리한다.
별도 토픽의 배치는 운영자가 명령으로 원래 토픽에 다시 넣는다(`python -m mosemo.entrypoints.consumer replay-skipped`).

202는 Kafka 발행 ACK만 뜻하며 처리 성공이나 원본 보존을 뜻하지 않는다.
수락 뒤 건너뛴 배치는 반영되지 않으며 클라이언트에 알리지 않는다.

### 클라이언트 전송과 조회

- 전송 가능한 상태에서 대기 60초, 최대 200건, 비압축 본문 512 KiB 중 먼저
  도달한 조건으로 전송한다. Device별 전송 중인 배치는 하나로 제한한다.
- 수락 응답이 확인되면 해당 로컬 배치를 제거한다. 적체가 있으면 다음 배치를
  즉시 전송한다. 수락 응답이 확인되지 않으면 원본과 batchId·내용을 보존한다.
- 타임라인을 열거나, 다른 앱을 쓰다가 타임라인이 떠 있는 앱으로 돌아오면 밀린
  기록을 한 번 바로 보낸다. 타임라인을 열어 둔 동안은 60초마다 보낸다. 재시도
  대기 중이면 그 대기를 지킨다.
- 재시도에는 full jitter를 적용하고 backoff 상한은 1/2/4/8/16/32/60초다.
  서버의 Retry-After를 존중한다.
- 수락 전 명확한 413을 받으면 원본 ID·sequence·내용을 유지해 재분할하고
  새 batchId를 사용할 수 있다. 단건 원본 크기 초과에도 원본을 절삭하지 않는다.
- 못 보낸 원본은 관찰 시각부터 7일(고정값)까지 보관하고 오래된 것부터 보낸다. 전송 전에는
  기기 시계로 7일이 넘었거나 미래인 원본만 버리며, 24시간이 지났다고 미리 버리지 않는다.
  422 `ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW`를 받으면 `details`가 가리키는 원본을
  버리고 남은 원본을 새 batchId로 보낸다. 앱은 장애 여부를 구별하지 않는다. 장애 기간에
  관찰하지 않은 원본(예: 노트북만 하루 넘게 오프라인)은 24시간이 지나면 거절되어 버려질 수 있다.
- 422 `INVALID_ARGUMENT`를 받은 배치는 같은 내용으로 재시도하지 않는다. `details`가 한 개
  이상이고 모든 `loc`이 `["body", "records", 3, ...]`처럼 `records`의 순번을 가리키면(둘째
  원소가 `records`, 셋째 원소가 정수) 그 원본만 버리고 남은 원본을 새 batchId로 보낸다.
  `details`가 비었거나 순번을 가리키지 않는 `loc`이 하나라도 있으면 배치 전체를 버린다.
  봉투 오류와 legacy의 `projection_time_regression`처럼 `details` 없이 오는 422
  `INVALID_ARGUMENT`가 여기에 든다. 버리고 남은 원본이 없으면 보내지 않는다. 이 규칙은
  422 `INVALID_ARGUMENT` 전체에 적용한다. 같은 내용의 재시도는 같은 422를 반복해 Device의
  뒤 배치를 모두 막는다. sequence 연속성은 요구하지 않으므로 틀린 원본만 버려도 된다.
- 화면 열기·재활성화 시 즉시 조회하고, 열린 화면은 초기 5초 간격으로 polling한다.
  화면을 숨기면 중단하고 요청 겹침·오래된 응답 반영을 방지한다. 조회 실패 시
  기존 화면을 유지하고 backoff한다.

## 정책·제약·엣지케이스

`accepted`는 Kafka 브로커의 발행 ACK를 확인했다는 뜻이다. 원본별 처리 성공·DB
commit·consumer offset commit은 뜻하지 않는다. 보존과 장애 내성의 범위는
연결한 Kafka의 복제·저장·retention 설정에 따른다.

| 경계 | 결과 |
| --- | --- |
| HTTP 스키마·필드 검증 실패 | 배치 전체 미전달 |
| 수락 기간을 벗어난 원본 포함 | 배치 전체 미전달(legacy는 저장 없음) |
| Kafka가 응답하지 않는 동안 `/activities/batches`의 수락 기간을 벗어난 원본 | 422가 아닌 503, 미전달 |
| Handler의 원본 중복 | 기존 저장 결과 보존, 중복 반영 없음 |
| Handler의 sequence 충돌 | 해당 원본 제외, 나머지 채택 원본 반영 |
| 집중 세션 연결 오류·관찰 시각 역행·DB 처리 장애 | 배치 전체 변경 롤백 |

집중 세션 연결의 소유권·시간 오류는 수락 후 Handler에서 배치 전체 실패로
처리한다. 수집 중단 레코드에 허용되지 않는 연결처럼 요청 스키마에서 거절하는
입력은 수락하지 않고 전체 미전달로 처리한다.
수락 후 발견한 원본별 거절을 수락 응답에 뒤늦게 추가하거나 공개 부분 실패
조회·복구 API를 제공하지 않는다.

원본 채택과 재처리에도 계정 격리·중복 안전성·필요한 DB 동시성 보호를 유지한다.
Kafka의 partition 순서만으로 DB 원자성이나 계정·Device별 실패 격리가
보장된다고 가정하지 않는다.

## 비기능 요구사항

- 개인정보 보호와 기존 종류별 입력 검증·공통 오류 계약을 유지한다.
- HTTP 요청 세션·토큰·요청 자원의 수명을 비동기 처리에 의존시키지 않는다.
- Consumer는 수신한 메시지마다 무제한 처리 task를 생성하지 않고 partition별
  실행을 관리하며, 종료 시 소비 task·DB 세션·트랜잭션을 정리한다.
  Publisher에는 별도 동시 발행 수 제한을 두지 않으므로 API 전체 메모리 상한을 보장하지 않는다.
  처리 task의 예외를 관찰하지 않은 채 남기지 않는다.
- 정상 경로에서 매 배치마다 계정 원본 전체 조회나 구간 전체 삭제·재삽입을 하지 않는다.
  전체 재생과 증분·부분 재생의 관찰 의미가 같아야 한다.
- 응답 지연·처리량의 수치 목표는 정하지 않는다. 정상 계산에 근거 없는 짧은
  hard timeout을 적용하지 않는다.

## 확장 방향

Kafka 연결 정보는 환경별로 구성하며 개발·운영 환경에 같은 발행 수락 계약을
적용한다. 개발 환경의 로컬 Docker 실행 방식으로 운영 배포 방식을 제한하지 않는다.
운영 환경의 복제·retention·장애 대응 정책은 별도로 정의한다.
클라이언트의 부분 실패 통지·복구 계약은 후속 범위로 둔다.

기존 이력의 최초 정렬 전환은 현재 계정 전체를 한 번 재구축한다. 이를 부분
재구성으로 최적화하는 후속 작업이 필요하다. 정렬이 달라지는 지점을 먼저 식별하고,
최초 영향 구간부터 마지막 변경 지점을 지난 안전한 수렴 경계까지 재구성해야 한다.
중간 구간이 기존 결과와 같다는 이유만으로 이후 구간을 재사용해서는 안 된다.
최적화 전까지 최초 전체 재구축을 유지하며, 변경 지점 탐색 비용과 재구성 비용을
구분해 검증한다.

## 인수 조건

- AC-6001: 인증 계정 소유 Device의 유효한 1~200건 배치를 발행하고 브로커 ACK를 확인하면,
  Handler의 DB 처리가 대기 중이어도 batchId와 accepted만 담은 202가 먼저 반환된다.
  ACK를 확인하기 전에는 202를 반환하지 않는다.
- AC-6002: 잘못된 스키마·빈 배열·건수 초과는 422, 512 KiB 초과는 413,
  인증 실패는 401, Device 미등록·귀속 불일치는 404이며 일부 원본도 전달하지 않는다.
  DB가 저장할 수 없는 값(문자열 값의 NUL 문자, 2^63 − 1을 넘는 `sequence`, −1440~1440 밖의
  `utcOffsetMinutes`)도 422 `INVALID_ARGUMENT`이며, `details`의 `loc`은 `records` 다음 원소로
  틀린 원본의 요청 내 순번(0부터)을 가리킨다.
- AC-6003: 발행 실패·5초 내 ACK 미확인·미시작·종료 중·전달 자원 부족에는 503으로 응답하고
  수락 성공을 반환하지 않는다. Kafka가 응답하지 않는 동안 `/activities/batches`는 수락 기간을
  벗어난 원본(오래됨 또는 미래)이 있는 배치에도 422가 아닌 503과 `Retry-After: 1`을 반환하고
  발행하지 않는다.
- AC-6004: 동일 계정·Device·batchId와 같은 내용의 재시도는 결과를 중복 반영하지
  않으며, 다른 내용은 기존 결과를 덮어쓰지 않고 내부 거절·진단 대상으로 처리한다.
- AC-6005: 저장된 eventId의 재전송은 다시 반영하지 않고, Device별 sequence 충돌은
  먼저 온 기록을 보존하며 충돌하지 않은 원본은 반영한다. 계정·Device 경계도 보호한다.
- AC-6006: 배치 내부 중복은 한 번만 반영하고 충돌 승자는 결정적이다.
- AC-6007: sequence가 누락되거나 미사용 낮은 sequence가 늦게 도착해도 연속성을
  기다리지 않고 저장하며, 관찰 시각 역행이 없는 입력의 타임라인을 재구성한다.
- AC-6008: DB 처리 장애 시 해당 채택 집합의 원본과 구간 변경을 모두 롤백한다.
- AC-6009: 동일 Device의 순서는 sequence로 정하고 다른 Device의 sequence를
  전역 순번으로 비교하지 않는다. 서로 다른 Device의 관찰 시각이 같으면
  deviceId·sequence·eventId 오름차순으로 정렬해 전송 순서와 무관한 결과를 얻는다.
- AC-6010: append·과거 삽입·배치 내 여러 과거 변경의 결과가 전체 재생과 같은
  관찰 의미를 가지며, 정상 경로는 증분 또는 영향 범위 재구성을 사용한다.
- AC-6011: 배치 처리 후에도 문맥 동등성·불투명 활동·명시적 공백·60초 병합·길이 없는
  구간·날짜 경계·내용 버전·라벨 적용성이 기존 계약대로 유지된다.
- AC-6012: 유효한 집중 세션 연결은 기존 소유권·시간·수집 상태 규칙대로 반영한다.
  Handler의 집중 세션 소유권·시간 검증에 실패하면 배치 전체의 원본·타임라인
  변경을 롤백하고 그 배치를 건너뛴다.
- AC-6013: 일시 Handler 실패(계정 잠금 대기 초과, DB 오류, 연결 풀 대기 초과, `OSError`)는 최초 포함
  최대 5회, 1/2/4/8초 대기로 재시도하고 모두 실패하면 ACK 없이 Consumer를 끝낸다.
  다만 마지막 예외가 `DBAPIError`이고 SQLSTATE가 22 또는 23으로 시작하면 ERROR 로그를 남기고 ACK한 뒤 건너뛴다. 정상 중복·sequence
  충돌에는 장애 재시도를 하지 않으며, 영구 실패와 분류에 없는 예외는 건너뛰고 같은 Device의 뒤 배치를 처리한다.
- AC-6014: Handler는 HTTP 요청과 독립된 메시지별 세션·트랜잭션을 사용하며,
  정상 실행·종료에서 자원과 세션을 정리하고 미관찰 task 예외를 남기지 않는다.
  Kafka 시작 실패·task 취소는 단일 API worker·Consumer 프로세스 종료로 전파하며
  내부 시작 재시도 없이 외부 supervisor에 재시작을 맡긴다. 라이브러리 부분 시작 자원의
  정리 완료를 보장하는 조건은 아니며 실제 supervisor 설정은 범위 밖이다.
- AC-6015: 클라이언트는 전송 가능한 상태에서 60초·200건·512 KiB 중 먼저 도달한
  조건으로 전송하며 Device별 한 배치만 전송 중으로 둔다. 수락 후 로컬 배치를
  제거하고 적체가 있으면 즉시 다음 배치를 전송한다.
- AC-6016: 응답 미확인 시 로컬 원본과 batchId·내용을 보존해 지정 backoff와
  Retry-After에 따라 재시도한다. 원본 보관은 관찰 시각부터 7일까지다. 수락 전 명확한 413에는 원본을 보존한 재분할과
  새 batchId를 허용하며 단건 초과 원본을 절삭하지 않는다.
- AC-6017: 화면 열기·재활성화 즉시 조회하고 열린 화면은 초기 5초 간격으로 갱신한다.
  숨김 시 중단하며 겹치는 요청·오래된 응답을 방지하고 오류 시 기존 화면을 유지한다.
  타임라인을 열거나 다른 앱에서 타임라인이 떠 있는 앱으로 돌아오면 밀린 기록을 한 번
  바로 보내고, 열어 둔 동안은 60초마다 보낸다. 재시도 대기 중이면 그 대기를 지킨다.
- AC-6018: 수락 경로의 API 설명과 실행 설정에서 accepted가 Kafka 발행 ACK를
  뜻하며 DB 처리 완료와 구분됨을 확인할 수 있다. 원본 보존·장애 내성의 범위는
  해당 환경의 Kafka 설정을 기준으로 설명한다.

- AC-6019: 같은 Device에서 sequence가 증가하는데 관찰 시각이 감소하면 배치
  전체의 원본·타임라인 변경을 롤백하고 그 배치를 건너뛴다.

- AC-6021: 내부 메시지 value는 인증 accountId·batchId·deviceId·records이며 key는 같은
  accountId의 UTF-8 문자열이다. header에 계정을 중복하지 않고 Consumer가 일치를 검증한다.
- AC-6022: 초기 partition 2개에서 내부 순차·partition 간 병렬 처리를 지원하며 최대 두
  배치를 실행한다. API·Consumer는 별도 프로세스이며 계정 순서는 Kafka 기록 순서다.
- AC-6023: acks=1을 사용하고 producer idempotence는 쓰지 않으며 정상 DB commit 후
  해당 offset을 확정한다. 두 commit 사이 재전달에도 receipt로 중복 반영하지 않는다.
- AC-6024: 유효한 offset에서 재개하며 없을 때에만 earliest를 사용한다. 정상 종료는 새
  실행을 멈추고 진행 중 배치만 최대 30초 기다리며 broker·DB 자원을 정리한다.
  이는 Consumer 종료 대기이며 FastAPI 서버 종료 설정과 구분한다.
- AC-6025: source 없는 초기 스키마와 Processor 입력을 사용한다. fingerprint는 유지하고
  동일 식별자의 같은 내용은 기존 결과, 다른 내용은 충돌로 판정한다. 기존 생성 migration을 수정한다.

- AC-6026: observedAt이 수락 시각보다 늦지 않고 `수락 시각 − 24시간 ≤ observedAt`이거나
  장애 기간 안이어야 한다(모두 양 끝 포함, 시간대와 무관). 이를 벗어난 원본이 하나라도 있는
  배치는 `/activities/batches`(Kafka가 응답할 때)와 `/activities/batches/legacy` 모두 422
  `ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW`로 전체 거절한다. details는 벗어난 원본의 위치를 요청 순서대로 가리키고, 발행하지 않으며 legacy는
  receipt·원본·타임라인을 저장하지 않는다. Device 귀속 불일치 404가 이 오류보다 우선한다.
- AC-6027: Handler는 수락 기간을 다시 검사하지 않는다. 수락된 배치는 처리 시각이 관찰
  시각보다 24시간 넘게 뒤여도 저장한다.
- AC-6028: 클라이언트는 못 보낸 원본을 관찰 시각부터 7일까지 보관하고 오래된 것부터 보낸다.
  전송 전에는 기기 시계로 7일이 넘었거나 미래인 원본만 버린다. 서버가 기간 초과로 거절한
  원본은 버리고 남은 원본을 새 batchId로 보낸다.

## 미결정 사항과 가정

단건 원본 자체가 크기 제한을 초과할 때의 사용자 진단·복구 방법과 응답 지연·처리량의
수치 목표는 미정이다. 크기 초과 원본 보존·비절삭 원칙은 유지한다.

클라이언트는 수락 응답 후 로컬 배치를 제거하며, 수락 뒤 서버 처리 실패를 사용자에게
통지·복구하는 계약은 현재 범위에 없다. 정상 처리의 DB commit 후 offset 확정과 처리
실패 정책은 합의됐으며 Kafka 전달 ADR을 따른다. 연속 건너뛰기 상한,
원래 토픽의 보관 기간 설정은 정하지 않았다.

## 관련 요구사항과 ADR

- [활동 관찰과 개인정보 보호 PRD](activity-capture.md)
- [배치 receipt·트랜잭션 ADR](../adr/0007-store-batch-receipts-with-activity-transactions.md)
- [관찰 순서·이력 전환 ADR](../adr/0008-order-observations-and-transition-existing-timelines.md)
- [Kafka 전달 ADR](../adr/0006-deliver-activity-batches-through-kafka.md)
- [활동 배치 요구사항](../requirements/activity-batches.md)
- [관찰 타임라인 PRD](observation-timeline.md)
- [집중 세션 PRD](focus-sessions.md)
- [활동 라벨링 PRD](activity-labeling.md)
- [도메인 용어집](../ubiquitous-language.md)
- [공개 API 오류 경계 ADR](../adr/0001-public-api-error-boundary.md)

2026-10-18 승인된 정상 경로·메시지·실행·receipt 결정을 반영했다. 실패·복구는 후속이며 구현 완료를 뜻하지 않는다.

2026-10-18 추가 승인: 발행 확인 5초, Consumer 종료 대기 30초, Publisher 동시 발행·내부
메시지 크기 추가 제한 없음. 기존 HTTP 512 KiB·Kafka 자체 제약은 유지한다.

2026-10-20 사용자가 라이브러리 수정·fork를 금지하고 시작 실패의 프로세스 종료와 외부
supervisor 재시작 책임을 승인했다. 실제 소켓·task 누수는 입증되지 않았으며,
라이브러리 내부 정리 보장으로 확대하지 않는다.

2026-11-22 [Issue #349](https://github.com/jolvy/mosemo/issues/349)에 따라 「처리 실패」와 AC-6013에 처리 실패 정책을 반영하고, 실패 원본 보관·Device별 보류·개발용 재처리 서술을 지웠다.

2026-11-22 [Issue #350](https://github.com/jolvy/mosemo/issues/350)에 따라 수락 실패 조건 표와 AC-6002에 NUL 문자·`sequence`·`utcOffsetMinutes` 제약을, 「클라이언트 전송과 조회」에 422 `INVALID_ARGUMENT`를 받은 클라이언트의 원본 폐기 규칙을 더했다.

2026-11-22 [Issue #369](https://github.com/jolvy/mosemo/issues/369)에 따라 발행을 acks=1·producer idempotence 미사용으로 바꾸고, DB 중복 보호 문장을 producer 재전송으로 생긴 중복도 receipt가 막는다는 내용으로 고쳤다.

2026-11-28 [Issue #380](https://github.com/jolvy/mosemo/issues/380)에 따라 「처리 실패」의 일시 실패 줄과 AC-6013에 5회 뒤에도 남는 SQLSTATE 22·23 DB 오류를 건너뛰는 예외를 더했다.

2026-11-29 [Issue #384](https://github.com/jolvy/mosemo/issues/384)에 따라 「처리 실패」에 형식 오류, 그 밖의 예외, 5회 뒤에도 남은 SQLSTATE 22·23 DB 오류로 건너뛰는 배치를 건너뛴 배치 토픽(보관 30일)에 넣은 뒤 ACK하고 발행이 실패하면 Consumer를 끝내는 정책을 반영했다.

2026-11-29 [Issue #385](https://github.com/jolvy/mosemo/issues/385)에 따라 「처리 실패」에 별도 토픽의 배치를 운영자가 명령으로 원래 토픽에 다시 넣는 정책을 적고, 미결정 문장에서 그 명령을 뺐다.

2026-12-26 [Issue #552](https://github.com/jolvy/mosemo/issues/552)에 따라 「클라이언트 전송과 조회」와 AC-6015의 전송 대기를 60초로 바꾸고, 타임라인을 열거나 돌아올 때 바로 보내는 규칙을 그 절과 AC-6017에 더했다.

2026-12-26 [Issue #551](https://github.com/jolvy/mosemo/issues/551)에 따라 수락 기간에 장애 기간 예외를 더하고, Kafka가 멈춘 동안의 기간 초과를 503으로 바꿨으며, 클라이언트 보관 기한을 7일로 정해 AC-6003·AC-6016·AC-6026을 고치고 AC-6028을 더했다.

2027-01-02 [ADR 0022](../adr/0022-keep-activity-originals-in-s3-and-three-days-in-db.md)에 따라 건너뛴 배치 토픽의 보관 기간을 적용 뒤 7일로, receipt는 3일 보관하고 저장되지 않은 원본의 결과만 적는 것으로 정했다.
