# Mosemo 서버 아키텍처

패키지 구조와 의존 규칙은 [ADR 0011](docs/adr/0011-split-bounded-contexts-logically-with-layered-packages.md)과
[ADR 0015](docs/adr/0015-group-entrypoints-and-platform-packages.md)를 따르고,
`pyproject.toml`의 import-linter 계약(`poe lint-imports`)이 강제한다.

## 주요 영역과 패키지

```text
.
├── openapi/
│   └── openapi.json        # 공개 API 스냅샷
└── src/mosemo/
    ├── identity/          # BC: 계정, 로그인·토큰, 계정에 등록된 앱 설치(Device)
    ├── labels/            # BC: 계정의 라벨 목록, 가입 시 기본 라벨
    ├── observation/       # BC: 활동 레코드, 관찰 타임라인 투영과 조회, 집중 세션
    ├── labeling/          # BC: 라벨 확정·정정, AI 라벨 제안과 제안 job, 라벨 타임라인
    ├── analytics/         # BC: 활동 분석 결과, 일간 통계, 다시 계산 표시, 배치
    ├── agent/             # BC: 활동 에이전트의 대화·질문, 답변 기록
    ├── retention/         # BC: 삭제됨 계정의 데이터 삭제 job과 삭제 기록(presentation 없음)
    ├── shared/            # 공용 커널(domain·application·presentation)
    ├── platform/          # 누구 소유도 아닌 실행 기반: 로깅·시계·provider·스케줄링
    │   ├── database/      # DB 설정(config, `DB_*`), 엔진·세션(engine), 매핑 registry·MetaData(persistence), 트랜잭션 헬퍼(transactions)
    │   ├── messaging/     # Kafka 전달 설정 모델(config), 업무 메시지를 모르는 Kafka 발행·구독·런타임 어댑터, Kafka 호환(kafka_compat)
    │   └── redis/         # Redis 클라이언트 생성(client). 조립 루트만 쓰고, 저장 방식은 BC infrastructure가 맡는다(ADR 0020)
    └── entrypoints/       # 조립 루트(프로세스마다 하나). 각 진입점의 config.py가 자기 프로세스의 환경 변수만 읽는다
        ├── api/           # FastAPI 앱, 미들웨어, 예외 handler
        ├── consumer/      # 활동 Consumer 진입점
        └── batch/         # 배치 job 등록과 진입점
```

- Bounded Context 사이 의존은 retention → agent → analytics → labeling → observation → labels → identity 방향으로만 둔다.
- BC마다 루트에 `public.py`(다른 BC용)·`bootstrap.py`(조립 루트용)·`__init__.py`를 두고, 계층은
  presentation → application → infrastructure → domain 방향으로만 의존한다.
- BC는 `mosemo.entrypoints`를 직접·간접 모두 import하지 않는다. `shared`·`platform`은 BC와 진입점을
  import하지 않는다.
- 설정은 ADR 0015 「설정 소유 규칙」을 따른다. BC는 설정 모듈(`platform.database.config`,
  `platform.messaging.config`)을 직접 import하지 않고, 조립 루트가 BC `bootstrap.py`의 순수 타입
  (예: identity의 `IdentityConfig`)으로 값을 넘긴다.
- Redis는 조립 루트가 `platform.redis`로 만든 클라이언트를 BC `bootstrap.py`에 넘긴다. BC는 `platform.redis`를
  import하지 않고, `shared`와 BC의 domain·application은 `redis`를 직접 import하지 않는다(import-linter 계약).
- 테이블 메타데이터는 각 BC `bootstrap.py`의 매핑 함수가 `platform.database.persistence`의 `MetaData`에 등록하며,
  Alembic 환경(`migrations/env.py`)도 이 함수만 호출한다.
