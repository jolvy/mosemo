---
status: accepted
date: 2026-12-02
---
# 계정 데이터의 삭제는 analytics 위의 retention BC가 맡는다

> [ADR 0018](0018-run-the-activity-agent-in-an-agent-context.md)이 이 ADR을 부분 대체한다. BC 사이
> 방향에서 `retention`과 `analytics` 사이에 `agent`가 들어가고, 삭제 순서에 agent의 대화와 답변
> 기록이 더해진다.
>
> [ADR 0020](0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md)으로 삭제 순서에서 인증 코드 표
> (`native_auth_codes`)가 빠진다. 일회용 인증 코드는 Redis에 60초 동안만 남는다.
>
> [ADR 0022](0022-keep-activity-originals-in-s3-and-three-days-in-db.md)가 이 ADR을 부분 대체한다. 정하지 않았던 S3 사본 삭제를 정했다. 계정을
> 삭제하면 그 계정의 S3 폴더도 지운다. 삭제 배치는 시작할 때 돌지 않고, 매일 새벽 4시(KST)에 Airflow가 S3 정리 뒤에 실행한다.

## 맥락

계정 삭제 기능을 만든다([#394](https://github.com/jolvy/mosemo/issues/394)). 삭제를 요청하면 계정을
곧바로 "삭제됨"으로 바꿔 접근을 막고, 그 뒤 배치가 그 계정의 DB 데이터를 지운다.

지울 데이터는 다섯 BC에 흩어져 있고 FK 때문에 순서가 고정된다: 구간(observation) → 라벨 확정·제안
(labeling) → 활동 레코드 → 집중 세션 → 배치 영수증(observation) → 일간 통계·다시 계산 표시
(analytics) → 라벨(labels) → 기기 → 인증 코드 → 계정(identity). 한 BC의 표를 지우고 다른 BC로 갔다가
다시 돌아오므로, 이 순서를 아는 코드는 다섯 BC 모두를 부를 수 있는 자리에 있어야 한다.
[ADR 0011](0011-split-bounded-contexts-logically-with-layered-packages.md)의 Context Map에서 그 자리는
가장 위의 BC뿐이다.

[ADR 0016](0016-compute-activity-analytics-on-read-and-store-daily-stats.md) 「90일 지난 날짜」는 계정
삭제를 분석 쪽 새벽 배치가 아카이브와 같은 job에서 차례로 하는 것으로 적었다. 그 절의 90일 이관과
S3 재계산은 원본 저장 구조를 다시 검토하고 있어 지금 구현하지 않는다. 계정 삭제는 그 결과와
무관하게 필요하므로 DB 부분을 먼저 만든다.

선택 기준은 다음과 같다.

- BC 사이 의존이 한 방향이라는 규칙(ADR 0011)을 지키는가
- 삭제 순서를 한 곳만 아는가
- 원본 보관 기한에 따른 정리가 나중에 들어올 자리가 있는가
- 기존 배치 job의 배치(job 로직은 각 BC, 등록은 `entrypoints/batch`)와 어긋나지 않는가

## 결정

### retention BC

- 새 BC `retention`을 analytics 위에 둔다. 맡는 일은 계정 데이터의 보관 기한과 삭제다.
- BC 사이 의존 방향은 `retention` → `analytics` → `labeling` → `observation` → `labels` →
  `identity`가 된다. 건너뛴 import는 지금처럼 허용한다.
- 계정 삭제 job과 삭제 순서는 retention에 둔다. 각 BC는 "이 계정의 내 표에서 한 묶음을 지운다"는
  공개 협력자만 `public.py`로 내놓고 삭제 순서를 알지 못한다.
- retention은 다른 BC가 쓸 것을 내놓지 않는다. `public.py`는 내보내는 것 없이 둔다. HTTP 경로가 없어
  `presentation`은 두지 않는다.
- 삭제 진행과 완료는 retention의 표 `account_purges`에 적는다. 이 표는 계정과 FK로 묶지 않아 계정
  행이 사라진 뒤에도 남는다.
- 계정의 "삭제됨" 표시와 삭제 API는 identity에 둔다. 삭제됨 계정의 접근 차단은 identity가 다른 BC에
  내놓는 계정·기기 확인 창구에서 한다.

### 삭제됨 계정의 다시 계산 표시

- 일간 통계 배치는 삭제됨 계정의 다시 계산 표시를 저장 없이 지우고 다음 표시로 간다.
- 이것은 ADR 0016 「변경 표시」의 "저장과 표시 삭제는 같은 트랜잭션에서 한다"의 예외다. 그 원칙은
  저장 값이 원천과 어긋난 채 표시가 사라지는 것을 막는다. 삭제됨 계정은 조회가 모두 거절되고 일간
  통계 행도 곧 지워지므로 지킬 저장 값이 없다.
- 표시를 남겨 두면 선점할 때마다 시도 횟수가 올라 격리되거나, 반납하면 같은 실행에서 다시 선점된다.

## 고려한 대안

| 대안 | 장점 | 기각 이유 |
| --- | --- | --- |
| 삭제 job을 analytics에 둔다(ADR 0016의 서술) | 패키지와 import 계약이 늘지 않는다. | 분석 BC가 데이터 수명 관리까지 맡게 된다. 원본 보관 기한에 따른 정리가 들어오면 같은 BC에 더 쌓인다. |
| identity가 BC별 삭제 함수를 주입받아 순서대로 부른다 | 삭제가 계정 BC에 모인다. | 아래 BC가 위 BC의 동작을 포트로 받게 된다. 포트는 외부 시스템 경계에만 둔다는 규칙과 어긋난다. |
| 배치 전체를 별도 모듈로 분리한다 | 배치 코드가 한곳에 모인다. | job 로직은 각 BC에 두고 등록만 `entrypoints/batch`가 한다는 [ADR 0010](0010-run-batch-jobs-in-apscheduler-process.md)·[ADR 0015](0015-group-entrypoints-and-platform-packages.md)와 어긋난다. 일간 통계 계산처럼 한 BC의 일인 로직이 그 BC 밖으로 나간다. |
| 계정 행 삭제 한 번에 FK `CASCADE`로 맡긴다 | 삭제 순서 코드가 없다. | 한 트랜잭션이 계정 전체를 지워 길어진다. 집중 세션 → 활동 레코드의 `RESTRICT` 때문에 RI 트리거 실행 순서에 따라 실패한다. |

## 결과와 트레이드오프

- BC와 import 계약이 하나씩 늘어난다. 지금 retention의 유스케이스는 계정 삭제 하나다.
- 새 표가 계정이나 기기를 참조하면 그 BC의 삭제 창구와 retention의 삭제 순서를 함께 고쳐야 한다.
- 삭제는 여러 트랜잭션에 걸친다. 중간에 멈추면 다음 실행이 처음 단계부터 다시 하며, 단계별 진행은
  기록하지 않는다.
- 이 ADR은 DB 데이터만 다룬다. S3 사본 삭제와 백업 복원 뒤 재삭제는 원본 저장 구조가 정해질 때
  정한다. Kafka에 남는 사본([ADR 0006](0006-deliver-activity-batches-through-kafka.md))은 보관 기간이
  끝나야 사라진다.

## 대체한 ADR

- [ADR 0011](0011-split-bounded-contexts-logically-with-layered-packages.md)을 부분 대체한다. BC 목록에
  `retention`을 더하고, Context Map과 「강제 방법」의 BC 사이 방향 맨 위에 `retention`을 둔다. BC
  내부 계층과 그 밖의 규칙은 ADR 0011을 그대로 따른다.
- [ADR 0016](0016-compute-activity-analytics-on-read-and-store-daily-stats.md)을 부분 대체한다. 바뀌는
  조항은 다음과 같다.
  - 「90일 지난 날짜」의 계정 삭제 항목 중 삭제 배치의 위치. 분석 쪽 배치가 아니라 retention의 job이
    한다. 삭제 요청이 계정을 "삭제됨"으로 바꾸고 모든 경로가 계정 상태를 확인한다는 부분은 그대로다.
  - 「변경 표시」의 "저장과 표시 삭제는 같은 트랜잭션"에 위 예외를 더한다.

## 연관 PRD·ADR

- [활동 분석 요구사항](../requirements/activity-analytics.md) 「비기능 요구사항」의 계정 삭제 항목,
  AC-8032, AC-8036~AC-8040
- [ADR 0012](0012-notify-cross-context-changes-with-in-process-domain-events.md): 계정 삭제에는 새 도메인
  이벤트를 두지 않는다. 구독자가 없다.
- [ADR 0013](0013-persist-dataclass-aggregates-with-imperative-mapping.md): `account_purges`도 domain의
  dataclass와 infrastructure의 `Table`로 둔다.
- [ADR 0014](0014-align-public-identifiers-and-error-codes-with-contexts.md): 삭제 API의 새 오류 코드는
  identity의 `AUTH_` 접두사를 쓴다.
