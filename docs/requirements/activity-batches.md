---
status: draft
---
# 활동 배치 수락과 비동기 처리

## 목적과 사용자

활동을 수집하는 macOS 클라이언트는 여러 활동 레코드를 배치로 보내고, 서버의
DB 처리 완료를 기다리지 않고 전달 수락 여부를 확인한다. 사용자는 열린 화면에서
DB에 반영된 관찰 타임라인을 주기적으로 조회한다.

## 현재 구현 범위

이번 서버 범위는 애플리케이션과 독립된 Kafka 전달 경로, 활동 배치 수락 API, 별도 Handler의
원본 저장·타임라인 갱신과 처리하지 못한 배치의 건너뜀·재시도다. 기존 단건 활동 POST를
배치 API로 대체하고, 타임라인 GET과 라벨·집중 세션·계정 API 계약은 유지한다.
클라이언트 연동 범위는 배치 생성·재전송·수락 확인과 타임라인 polling이다.

## 이번 Kafka 전환의 합의 범위

2026-10-18 승인한 정상 전달·처리 설계를 반영한 목표 문서다. 구현 완료 보고가 아니다.
[Plan Issue #61](https://github.com/jolvy/mosemo/issues/61)을 기준으로 서버를 변경하며
클라이언트 요구는 기존 범위로 유지한다.

- 배치 전체 rollback·소유권·시간·중복 검증은 이번에도 유지한다.
- 처리하지 못한 배치의 정책은 2026-11-22 [Issue #349](https://github.com/jolvy/mosemo/issues/349)에서 [Kafka 전달 ADR](../adr/0006-deliver-activity-batches-through-kafka.md) 「처리 실패 정책」으로 정했다.
  형식 오류·영구 실패와 분류에 없는 예외는 로그를 남기고 건너뛰며, 일시 실패는 재시도한다(FR-15).
  배치 규칙 위반을 뺀 건너뜀은 건너뛴 배치 토픽에 30일([ADR 0022](../adr/0022-keep-activity-originals-in-s3-and-three-days-in-db.md) 적용 뒤 7일) 남기고 같은 Device의 뒤 배치를 보류하지 않는다.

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

### 서버 수락

- FR-1: `POST /api/v1/activities/batches`는 Bearer 인증 계정과 `deviceId`의
  귀속을 확인한다. 계정은 인증 결과에서 결정하며 요청 body에서 받지 않는다.
- FR-2: 요청은 UUID `batchId`, UUID `deviceId`, 1~200건의 `records`로 구성한다.
  개별 레코드의 `deviceId` 반복을 제거하고 `eventId`, `sequence`, `recordType`,
  `observedAt`, `timezoneId`, `utcOffsetMinutes`, 선택적 `focusSessionId`와 종류별
  문맥 또는 수집 상태·사유의 기존 의미와 검증을 유지한다.
- FR-3: 비압축 JSON 본문은 512 KiB 이하다. 입력 검증에 실패한 요청은 일부도
  전달하지 않으며, Kafka에는 배치 전체를 하나의 메시지로 발행한다.
- FR-4: 수락 성공 시 `202 {"batchId": "...", "status": "accepted"}`를 반환한다.
  Kafka 발행 ACK를 확인한 뒤 응답하며 Handler의 DB 처리 완료를 기다리지 않는다.
  최초 저장 시각·원본별 처리 건수·DB
  완료 시각을 반환하지 않는다.
- FR-5: 스키마·빈 배열·건수·필드 오류는 422, 크기 초과는 413, 인증 실패는 401,
  Device 미등록·귀속 불일치는 404, 발행 실패·ACK 제한 시간 초과·과부하는 503으로 응답한다.
  기존 공통 오류 형식을 유지한다.
  DB가 저장할 수 없는 값도 발행 전에 422 `INVALID_ARGUMENT`로 거절한다: 레코드 안의
  문자열 값은 NUL 문자를 포함할 수 없고, `sequence`는 0 이상 2^63 − 1 이하,
  `utcOffsetMinutes`는 −1440 이상 1440 이하다. 오류 `details`의 `loc`은
  `["body", "records", i, ...]`처럼 틀린 원본의 요청 내 순번 i(0부터)를 가리킨다.

### 원본 처리와 타임라인

- FR-6: 이미 저장된 `eventId`와 Device별 `sequence`의 중복·충돌은 Handler에서
  판정한다. 기존 처리 결과를 덮어쓰지 않고 계정·Device 경계를 보호한다.
- FR-7: 같은 Device sequence의 서로 다른 원본은 먼저 온 기록을 유지하고 후발
  기록만 거절한다. 배치 내부 중복도 한 번만 반영하고 충돌 승자를 결정적으로 선택한다.
- FR-8: sequence의 연속성을 요구하지 않는다. 미사용 낮은 sequence와 역순 도착도
  수용하고 영향받는 타임라인을 재구성한다. 같은 Device에서 sequence 증가에 따라
  관찰 시각이 감소하면 배치 전체를 롤백하고 그 배치를 건너뛴다.
- FR-9: 중복·충돌 원본을 제외하고,
  채택 원본과 구간 변경을 하나의 DB 트랜잭션으로 반영한다. DB 처리 장애 시 채택 집합의 변경을 전부 롤백한다.
- FR-10: 동일 Device 내 관찰 순서는 sequence를 기준으로 하며 관찰 시각은
  구간 경계의 근거로 보존한다. 서로 다른 Device의 sequence를 계정 전역 순번으로
  비교하지 않는다. 서로 다른 Device의 관찰 시각이 같으면
  `deviceId → sequence → eventId` 오름차순으로 정렬한다.
- FR-11: 뒤에 이어지는 입력은 마지막 상태에서 증분 갱신하고, 과거 변경은 배치
  단위로 묶어 영향받는 지점부터 재구성한다. 기존 상태·경계와 일치하는 안전한
  경계에서 재계산을 멈춘다.
- FR-12: 문맥 전체 동등성, 불투명 활동, 명시적 수집 중단·재개 공백, 60초 병합,
  길이 없는 구간, 날짜를 넘는 구간, 내용 버전과 라벨 적용성은 보존한다.
- FR-13: 선택적 집중 세션 연결의 소유권·시간·수집 상태 규칙을 보존한다.
  Handler에서 소유권·시간 검증에 실패하면 배치 전체를 롤백하고 그 배치를 건너뛴다.
  오류 원본만 제외하거나 연결만 제거해 저장하지 않는다.

### 실행 자원과 처리 실패

- FR-14: partition 내부 순차·partition 간 최대 두 배치 처리와 각 프로세스의 자원
  수명주기를 관리한다. Consumer 종료는 진행 중 배치를 최대 30초 기다린다. Publisher의
  별도 동시 발행 수 제한은 두지 않는다.
  처리 메시지는 종료된 HTTP 요청의 DB 세션을 재사용하지 않는다.
- FR-15: Handler의 일시 실패(계정 잠금 대기 초과, DB 오류, 연결 풀 대기 초과, `OSError`)는
  최초 시도를 포함해 총 5회 처리하며 시도 사이 대기는 1/2/4/8초다. 5회 모두 실패하면 ACK 없이
  Consumer를 끝낸다. 다만 마지막 예외가 `DBAPIError`이고 SQLSTATE가 22 또는 23으로 시작하면 ERROR 로그를 남기고 ACK한 뒤 건너뛴다. 정상 중복·sequence 충돌은 장애 재시도 대상이 아니다. 형식 오류·영구 실패와
  분류에 없는 예외는 재시도하지 않고 로그를 남긴 뒤 건너뛴다. 형식 오류, 분류에 없는 예외, 5회 뒤에도
  남은 SQLSTATE 22·23으로 건너뛰는 배치는 로그 전에 원래 key·value와 원래 위치·`error_code` 헤더를 담아
  건너뛴 배치 토픽(`BATCH_SKIPPED_TOPIC`, 보관 30일, [ADR 0022](../adr/0022-keep-activity-originals-in-s3-and-three-days-in-db.md) 적용 뒤 7일)에 넣고 발행 확인 뒤 ACK한다. 영구 실패 가운데
  배치 규칙 위반(`TerminalBatchError`)은 넣지 않는다. 건너뛴 배치 토픽 발행이 실패하면 ERROR 로그를
  남기고 ACK 없이 Consumer를 끝낸다. 같은 Device의 뒤 배치는 보류하지 않고 처리한다.
  별도 토픽의 배치는 운영자가 명령으로 원래 토픽에 다시 넣는다(`python -m mosemo.entrypoints.consumer replay-skipped`).

### 클라이언트 연동

- FR-17: 전송 가능한 상태에서 대기 60초, 최대 200건, 비압축 본문 512 KiB 중
  먼저 도달한 조건으로 전송한다. Device별 전송 중인 배치는 하나이며, 수락 응답 후
  해당 로컬 배치를 제거하고 적체가 있으면 다음 배치를 즉시 전송한다.
- FR-18: 응답이 확인되지 않으면 로컬 원본을 보존하고 같은 batchId와 내용으로
  재시도한다. full jitter를 적용한 backoff 상한은 1/2/4/8/16/32/60초이며
  `Retry-After`를 존중한다.
- FR-19: 전달 수락 전에 명확하게 받은 413에는 원본 ID·sequence·내용을 유지해
  재분할하고 새 batchId를 사용할 수 있다. 단건 원본이 크기를 초과해도 절삭하지 않는다.
- FR-21: 422 `INVALID_ARGUMENT`를 받은 배치는 같은 내용으로 재시도하지 않는다.
  `details`가 한 개 이상이고 모든 `loc`의 둘째 원소가 `records`, 셋째 원소가 정수이면
  그 순번의 원본만 버리고 남은 원본을 새 batchId로 보낸다.
  `details`가 비었거나 순번을 가리키지 않는 `loc`이 하나라도 있으면 배치 전체를 버린다.
  봉투 오류와 legacy 경로의 `details` 없는 422 `INVALID_ARGUMENT`가 여기에 든다.
  버리고 남은 원본이 없으면 보내지 않는다. 이 규칙은 422 `INVALID_ARGUMENT` 전체에 적용한다.
- FR-20: 화면을 열거나 재활성화하면 즉시 조회하고 열린 화면은 초기 5초 간격으로
  polling한다. 숨김 상태에서는 중단하며 겹치는 요청·오래된 응답 반영을 방지한다.
  조회 오류 시 기존 화면을 유지하고 backoff한다. 타임라인을 열거나, 다른 앱을 쓰다가
  타임라인이 떠 있는 앱으로 돌아오면 밀린 기록을 한 번 바로 보낸다. 타임라인을 열어 둔
  동안은 60초마다 보낸다. 재시도 대기 중이면 그 대기를 지킨다.

## 정책과 불변식

- `accepted`는 Kafka 브로커의 발행 ACK를 확인했다는 뜻이다. DB commit,
  consumer offset commit, 원본별 처리 성공을 뜻하지 않는다. 보존과 장애 내성의
  범위는 연결한 Kafka의 복제·저장·retention 설정에 따른다.
- 같은 batchId의 재시도는 같은 계정·Device와 같은 원본 내용으로 한다. 다른 내용은
  내부 거절·진단 대상이며 동기 DB 조회를 통한 즉시 HTTP 409는 보장하지 않는다.
- HTTP 입력 검증 실패 시 전체 미전달과, Handler의 원본별 거절 후 채택 집합
  원자적 반영은 서로 다른 경계다. 중복·sequence 충돌은 원본별로 처리하며
  집중 세션 연결 오류·DB 장애·관찰 시각 역행은 배치 전체를 롤백한다.
- 재전송·재시작·동시 처리에도 원본의 중복 안전성과 계정 격리를 유지한다.
- 시간 역행을 음수 간격의 정상 병합으로 처리하거나 원본 시각을 자동 보정하거나
  거짓 구간 경계를 만들지 않는다. 관찰 시각 역행 시 배치 전체를 롤백하고 그 배치를 건너뛴다.
- Kafka 발행 ACK를 확인하지 못하면 성공을 반환하지 않는다. 다만 브로커에
  기록됐을 가능성은 있으므로 동일 batchId·내용으로 재시도한다.

## 예외와 경계 조건

- 빈 배치·건수 초과·잘못된 종류별 필드·미등록 및 다른 계정 Device를 거절한다.
- 동일 eventId 재전송, Device별 sequence 충돌, 배치 내부 중복, 순번 누락,
  낮은 sequence의 지연 도착을 구분한다.
- 같은 계정·Device의 동시 처리와 프로세스 재시작 후 중복 처리에서도 기존
  UNIQUE/FK 및 필요한 DB 동시성 보호를 유지한다.
- 미시작·종료 중·전달 용량 부족 상태에서 새 배치를 수락 성공으로 응답하지 않는다.
- 자정 경계, 길이 없는 구간, 불투명 활동, 명시적 수집 공백과 라벨 확정 이력의
  적용성을 배치 도입 후에도 보존한다.

## 비기능 요구사항

- 개인정보 보호와 기존 입력 검증·공통 오류 계약을 유지한다. 요청 세션·인증 토큰 등
  HTTP 요청 자원을 비동기 메시지에 의존시켜 처리하지 않는다.
- Consumer는 메시지마다 무제한 처리 task를 생성하지 않고 partition별 실행을 관리한다.
  Publisher에는 별도 동시 발행 수 제한을 두지 않으며 API 전체 메모리 상한을 보장하지 않는다.
  종료 시 소비 task·메시지 세션·트랜잭션을
  정리하고 미관찰 task 예외를 남기지 않는다.
- 정상 경로에서 매 배치마다 계정 원본 전체 조회 또는 구간 전체 삭제·재삽입을 하지 않는다.
  전체 재생과 증분·부분 재생 결과의 관찰 의미가 같은지 비교해 정확성을 검증한다.
- 처리 속도·응답 지연의 수치 목표는 미정이다. 측정하지 않은 성능 개선을 주장하거나
  정상 계산에 근거 없이 짧은 hard timeout을 정하지 않는다.
- FastStream을 유지하고 API·Consumer는 별도 프로세스로 실행한다.
  기존 faststream_fastapi 결합을 필수 구조로 강제하지 않는다.
  실제 등록 Handler 실행, HTTP 응답 선반환, 독립 세션, lifespan, 수락 실패를
  실제 라이브러리 조합으로 검증해야 한다.

## 확장 방향

Kafka 연결 정보는 환경별로 구성하며 개발·운영 환경에 같은 발행 수락 계약을
적용한다. 개발 환경의 로컬 Docker 실행 방식으로 운영 배포 방식을 제한하지 않는다.
운영 환경의 복제·retention·장애 대응 정책은 별도로 정의한다.

기존 이력의 최초 정렬 전환은 부분 재구성으로 최적화할 필요가 있다. 변경 지점
식별과 안전한 재구성 범위의 조건은 [활동 배치 PRD](../prd/activity-batches.md)의
확장 방향을 따른다.

## 제외 범위

- 원본별 부분 실패를 클라이언트에 알리는 응답·조회·복구 계약.
- 운영 Kafka 배포·다중 브로커 장애 내성·운영 retention·복제 정책, Outbox·CDC.
- Spark·분석·AI 신규 기능, 전체 모듈 이동, Account–Device 리팩토링 재도입.
- 단조 시계 도입, 단일 활성 Device 강제, 원본 시각 자동 보정.
- 다른 macOS 기능·UI 전체 재설계·인증 정책 변경.
- 처리 지연의 수치 목표 확정.

## 인수 조건

- AC-6001: 인증 계정 소유 Device의 유효한 1~200건 배치를 발행하고 브로커 ACK를 확인하면,
  Handler의 DB 처리가 대기 중이어도 batchId와 accepted만 담은 202가 먼저 반환된다.
  ACK를 확인하기 전에는 202를 반환하지 않는다.
- AC-6002: 잘못된 스키마·빈 배열·건수 초과는 422, 512 KiB 초과는 413,
  인증 실패는 401, Device 미등록·귀속 불일치는 404이며 일부 원본도 전달하지 않는다.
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
  별도 API·Consumer 프로세스 시작·종료 시 자원과 세션을 정리하고 미관찰 task 예외를 남기지 않는다.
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

## 확인된 사실·가정·미결정

### 확인된 사실

수락 응답은 Kafka 발행 ACK 이후이며 DB 처리 완료는 기다리지 않는다.
동일 Device 내 관찰 순서는 sequence를 기준으로 하고 관찰 시각은 구간 경계에 사용한다.

### 미결정

정상 DB commit 후 offset 확정과 처리 실패 정책은 승인됐다([Kafka 전달 ADR](../adr/0006-deliver-activity-batches-through-kafka.md)). 연속 건너뛰기 상한,
원래 토픽의 보관 기간 설정은 정하지 않았다.

단건 원본 자체의 크기 초과 시 사용자 진단·복구 방법은 미정이다.
원본은 보존하며 내용을 절삭하지 않는다. 처리 속도·응답 지연의 수치 목표도 미정이다.

## 관련 PRD·ADR·티켓

- [배치 receipt·트랜잭션 ADR](../adr/0007-store-batch-receipts-with-activity-transactions.md)
- [관찰 순서·이력 전환 ADR](../adr/0008-order-observations-and-transition-existing-timelines.md)
- [Kafka 전달 ADR](../adr/0006-deliver-activity-batches-through-kafka.md)
- [활동 배치 PRD](../prd/activity-batches.md)
- [관찰 타임라인 PRD](../prd/observation-timeline.md)
- [집중 세션 PRD](../prd/focus-sessions.md)
- [활동 라벨링 PRD](../prd/activity-labeling.md)
- [유비쿼터스 언어](../ubiquitous-language.md)
- [ADR 0001: 공개 API 오류 경계](../adr/0001-public-api-error-boundary.md)
- [ADR 0004: 쓰기 시 타임라인 projection](../adr/0004-project-observation-timeline-on-write.md)

2026-10-18 승인된 정상 경로·메시지·실행·receipt 결정을 반영했다. 실패·복구는 후속이며 구현 완료를 뜻하지 않는다.

2026-10-18 추가 승인: 발행 확인 5초, Consumer 종료 대기 30초, Publisher 동시 발행·내부
메시지 크기 추가 제한 없음. 기존 HTTP 512 KiB·Kafka 자체 제약은 유지한다.

2026-11-22 [Issue #349](https://github.com/jolvy/mosemo/issues/349)에 따라 FR-15·AC-6013에 처리 실패 정책을 반영하고, 실패 원본 보관·Device별 보류 요구를 지웠다.

2026-11-22 [Issue #350](https://github.com/jolvy/mosemo/issues/350)에 따라 FR-5에 NUL 문자·`sequence`·`utcOffsetMinutes` 제약을, FR-21에 422 `INVALID_ARGUMENT`를 받은 클라이언트의 원본 폐기 규칙을 더했다.

2026-11-22 [Issue #369](https://github.com/jolvy/mosemo/issues/369)에 따라 발행을 acks=1·producer idempotence 미사용으로 바꾸고, DB 중복 보호 문장을 producer 재전송으로 생긴 중복도 receipt가 막는다는 내용으로 고쳤다.

2026-11-28 [Issue #380](https://github.com/jolvy/mosemo/issues/380)에 따라 FR-15·AC-6013에 5회 뒤에도 남는 SQLSTATE 22·23 DB 오류를 건너뛰는 예외를 더했다.

2026-11-29 [Issue #384](https://github.com/jolvy/mosemo/issues/384)에 따라 앞부분 요약과 FR-15에 형식 오류, 분류에 없는 예외, 5회 뒤에도 남은 SQLSTATE 22·23 DB 오류로 건너뛰는 배치를 건너뛴 배치 토픽(보관 30일)에 넣은 뒤 ACK하고 발행이 실패하면 Consumer를 끝내는 정책을 반영했다.

2026-11-29 [Issue #385](https://github.com/jolvy/mosemo/issues/385)에 따라 FR-15에 별도 토픽의 배치를 운영자가 명령으로 원래 토픽에 다시 넣는 정책을 적고, 미결정 문장에서 그 명령을 뺐다.

2026-12-26 [Issue #552](https://github.com/jolvy/mosemo/issues/552)에 따라 FR-17·AC-6015의 전송 대기를 60초로 바꾸고, 타임라인을 열거나 돌아올 때 바로 보내는 규칙을 FR-20·AC-6017에 더했다.

2027-01-02 [ADR 0022](../adr/0022-keep-activity-originals-in-s3-and-three-days-in-db.md)에 따라 건너뛴 배치 토픽의 보관 기간을 적용 뒤 7일로, receipt는 3일 보관하고 저장되지 않은 원본의 결과만 적는 것으로 정했다.
