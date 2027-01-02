---
type: operations
title: AWS EKS 랩과 측정 세션
description: 운영 복제 AWS 환경(Terraform root 3개, EKS·RDS·ALB, Kubernetes manifest, Docker 이미지)과 작업 세션 스크립트(session-up·deploy·session-down·session-audit), 5단계 부하 측정 세션 절차를 정리한다.
tags: [operations, aws, eks, terraform, kubernetes, deployment, measurement]
verified:
  - by: openwiki/0.9.0
    at: 2027-01-02T11:39:26.842Z
sources:
  - id: openwiki-source-b4c3599391634fa467609ba0
    resource: repo://docs/activity-analytics-operations.md
  - id: openwiki-source-1e21e3da9c491d01e53412e7
    resource: repo://docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md
  - id: openwiki-source-7b59c8a3b46cd6f5a5872a42
    resource: repo://infra/deployment/README.md
  - id: openwiki-source-0ae89e0a083e2819c2401aa6
    resource: repo://infra/kubernetes/configmap.yaml
  - id: openwiki-source-b6a4754a8297a5fd18338d0d
    resource: repo://infra/kubernetes/kafka-init-job.yaml
  - id: openwiki-source-2eb8882419ddc5236eb1b4ec
    resource: repo://infra/terraform/infrastructure/rds.tf
  - id: openwiki-source-8d3b5b603cb892396084b3ca
    resource: repo://infra/terraform/infrastructure/README.md
  - id: openwiki-source-6e469af0598439a58635b57e
    resource: repo://infra/terraform/infrastructure/variables.tf
  - id: openwiki-source-a399ef57993632bd3c3ad8b3
    resource: repo://infra/terraform/README.md
generated: { by: "claude-code", at: "2027-01-02T11:39:26.842Z" }
---

# AWS EKS 랩과 측정 세션

`infra/`는 운영과 같은 설정의 AWS 환경을 코드로 둔다. 비용 때문에 작업 세션마다 띄우고 내릴 뿐이며, 껐다 켜기 위한 처리는 설정이 아니라 `infra/deployment`의 세션 스크립트에만 둔다. 실제 apply·ECR push·Kubernetes 적용은 별도 승인 뒤에만 실행한다. 원본은 [infra/terraform/README.md](../../infra/terraform/README.md)와 [infra/deployment/README.md](../../infra/deployment/README.md)이며, 이 페이지와 다르면 원본이 맞다.

## Terraform 실행 단위

| Root | 수명 | 관리 대상 |
| --- | --- | --- |
| `admin/` | 장기 | IAM 실행 역할·권한(`policies/*.json`). 변경은 plan 검토·승인 뒤 적용 |
| `foundation/` | 장기 | ECR 저장소, ACM 인증서와 Cloudflare 검증 CNAME, ALB 접근 로그 S3 버킷(90일 수명 주기) |
| `infrastructure/` | 작업 세션 | VPC·EKS·노드 그룹·add-on·ALB·HTTPS 리스너·RDS·API CNAME |

- 세 root는 S3 state 버킷을 공유하고 key와 lock을 따로 쓴다. 계정 ID·Cloudflare zone ID는 커밋하지 않고, 각 root의 `backend.hcl.example`·`terraform.tfvars.example`을 Git 제외 파일로 복사해 `init -backend-config=backend.hcl`로 초기화한다. 상위 디렉터리에서 Terraform을 실행하지 않는다.
- `infrastructure`는 foundation의 `ecr_repository_url`·`api_certificate_arn`·`alb_access_log_bucket` 출력만 참조하므로 foundation이 먼저 적용되어 있어야 한다.
- DB 비밀번호(`TF_VAR_db_password`)는 세션 스크립트가 저장소 밖 비밀값 파일에서 읽어 프로세스 안에서만 넘긴다.
- 각 root에는 `*.tftest.hcl`이 있어 `terraform test`로 검증한다.

## 이미지와 프로세스

[Dockerfile](../../Dockerfile)은 Python 3.14·uv로 locked 설치하고 UID/GID 10001로 실행한다. `.dockerignore`는 소스·migration·빌드 입력만 허용한다. 모든 프로세스는 **같은 이미지 digest**를 쓴다.

| 프로세스 | manifest(`infra/kubernetes/`) | 실행 |
| --- | --- | --- |
| API | `deployment.yaml` | uvicorn `mosemo.entrypoints.api.main:app`, port 8000. probe는 `/health`(프로세스가 HTTP에 응답하는지만 확인). `MOSEMO_ENV=prod`인 공개 ConfigMap에서는 `/docs`·`/redoc`·`/openapi.json`을 제공하지 않는다 |
| 활동 consumer | `consumer-deployment.yaml` | `python -m mosemo.entrypoints.consumer`. HTTP Service·probe 없음. 영구 실패·분류에 없는 예외 배치는 로그 후 ACK하고 건너뛴다(Pod 신호 없음, `"outcome":"skipped"` 로그로만 확인). 일시 실패는 5회 재시도 뒤 ACK 없이 종료해 Kubernetes가 재시작한다. 다만 마지막 예외가 SQLSTATE 22·23인 DB 오류이면 ERROR 로그(`error_code`가 다섯 글자 SQLSTATE) 후 ACK하고 건너뛴다. 업무 규칙 거절을 뺀 건너뛴 배치는 원문을 별도 토픽 `BATCH_SKIPPED_TOPIC`(`activities.registration-requested.skipped`, 파티션 1, 보관 30일)에 먼저 넣고, 발행이 실패하면 ACK 없이 종료한다. 원인을 고쳐 배포한 뒤에는 `kubectl -n mosemo exec deploy/mosemo-consumer -- python -m mosemo.entrypoints.consumer replay-skipped`로 그 배치를 전부 원래 토픽에 다시 넣고 넣은 것을 별도 토픽에서 지운다(성공은 `"operation":"skipped_batch_replay"` 줄의 `replayed`와 `unread`이며 `unread`가 0보다 크면 WARNING으로 그만큼이 다시 넣기 전에 별도 토픽에서 사라졌다는 뜻이고, 실패는 `"outcome":"failed"` ERROR 줄과 0이 아닌 종료 코드이며 `error_code`가 원인 예외의 클래스 이름(`TimeoutError`·`DeliveryUnavailableError`는 Kafka 연결·지연 문제)이고 같은 명령을 다시 실행한다. consumer 컨테이너의 메모리 한도를 함께 쓴다). 이 토픽은 kafka-init Job이 만들며 `deploy.sh`는 이 Job을 실행하지 않으므로 기존 클러스터에는 Job을 다시 실행해야 한다. 종료 유예 45초 > drain 30초. 배포 뒤 `kubectl -n mosemo logs deploy/mosemo-consumer`에서 `skipped`·`failed` 줄을 확인하며, 로그는 Pod 교체 시 사라진다([ADR 0006](../../docs/adr/0006-deliver-activity-batches-through-kafka.md) 「처리 실패 정책」) |
| 배치 job | `batch-deployment.yaml` | `python -m mosemo.entrypoints.batch serve`. 라벨 제안 job과 analytics 일간 통계 job(`analytics-daily-stats`)을 주기 실행한다. replicas=1·maxSurge=0으로 중복 실행 방지. 라벨 제안 엔진은 ConfigMap의 `LABEL_PROVIDER`(기본 `jev`)로 고른다. `jev`는 Secret의 `TYPESAFE_API_KEY`로 TypeSafe Jev를, `gemini`는 `GOOGLE_API_KEY`로 Gemini Decisions API(`gemini-decision-2`)를 부르며, 그 밖의 값이면 시작 시 실패한다. `gemini`는 모든 batch 프로세스가 분당 호출 한도를 함께 지키도록 `REDIS_URL`도 필수라 없으면 시작 시 실패하는데, 지금 AWS에는 Redis가 없으므로 AWS에서 `LABEL_PROVIDER=gemini`로 바꾸면 안 된다(Redis는 7.0 이상, `jev`는 Redis 없이 동작). 되돌릴 때는 `LABEL_PROVIDER=jev`로 바꾸고 batch를 재시작한다. 매 실행 앞에서 Secret의 `GOOGLE_API_KEY`로 Gemini 임베딩을 불러 확정한 활동 문맥의 빠진 임베딩을 채운다. ConfigMap의 `LABEL_MODEL`은 없어졌다. 세션 `secrets.env`에도 두 키를 둔다 |
| 마이그레이션 | `migration-job.yaml` | `alembic upgrade head` |
| 랩 Kafka | `kafka.yaml` | StatefulSet 1개, KRaft, PLAINTEXT·replication 1(격리된 실습용) |
| 토픽 초기화 | `kafka-init-job.yaml` | 목표 파티션까지 늘리고 줄이지 않음 |

- 노드는 기본 t3.small. Kafka 전용 그룹 1대(taint `dedicated=kafka:NoSchedule`, ap-southeast-2a 고정)와 나머지가 함께 쓰는 app 그룹 1~2대다.
- PriorityClass는 `mosemo-api` > `mosemo-consumer` > `mosemo-batch` 순이라 batch가 가장 먼저 밀려난다. LimitRange가 requests/limits 기본값과 컨테이너 상한을 넣는다.
- Kafka의 9092는 앱 Pod와 kafka-init만, 9093(KRaft controller)은 Kafka 자신만 들어오도록 NetworkPolicy가 막는다. Kafka 데이터는 암호화 gp3 PVC(StorageClass `mosemo-kafka-gp3`, Retain)에 둔다.
- 일간 통계 배치와 정의 재처리는 batch 프로세스에서만 돌린다. API·consumer Pod에서 돌리면 조회와 CPU를 다퉈 조회 지연이 크게 늘기 때문이다. `analytics-definition-mark`는 스케줄이 없어 정의 변경 때 `run`으로 손으로 실행한다([docs/activity-analytics-operations.md](../../docs/activity-analytics-operations.md)).
- consumer Pod 하나는 consumer 그룹 멤버 2개(`max_workers=2`)이므로 토픽 파티션 수를 consumer Pod 수 × 2 이상으로 둔다.
- 세션 사이 데이터는 보존하지 않는다. RDS가 세션마다 새로 만들어지므로 Kafka만 옛 메시지·offset을 들고 오면 상태가 어긋나기 때문이다.

## 작업 세션 절차

```sh
bash infra/deployment/session-up.sh    # 세션 시작 (--profile measurement: 5단계 측정 세션)
bash infra/deployment/deploy.sh        # 현재 커밋 배포 (반복 가능)
bash infra/deployment/session-down.sh  # 세션 종료
bash infra/deployment/session-audit.sh # 남은 리소스 0개 확인
```

비밀값과 전용 kubeconfig는 저장소 밖 `$MOSEMO_SESSION_DIR`(기본 `~/.mosemo/lab`)에 둔다. 각 스크립트는 단계마다 검증하고 실패하면 즉시 멈추며 비밀값을 출력하지 않는다.

1. **session-up.sh**: 세션 스택 apply(plan 검토 후 yes) → 다시 plan해 변경 없음 확인 → 노드 Ready·prefix delegation·allocatable memory·CSI 확인 → namespace·PriorityClass·LimitRange·ConfigMap·Secret(server-side apply)·RDS CA·NetworkPolicy → Kafka StatefulSet·PVC → 토픽 초기화 Job 성공.
2. **deploy.sh**: 깨끗한 작업 트리의 커밋 SHA 태그로 ECR 이미지를 찾고 없을 때만 linux/amd64로 빌드·push한다. 같은 digest로 migration Job 성공을 확인한 뒤 API·consumer·batch를 rollout하고, HTTPS `/health` 200·비인증 `/api/v1/accounts/me` 401·HTTP 301, CNAME, consumer group Stable, batch 성공 로그를 확인한다.
3. **session-down.sh**: Kafka StatefulSet·PVC와 Retain EBS를 지우고, RDS 최종 스냅샷을 건너뛰도록 apply한 뒤 RDS·ALB 삭제 보호를 풀고 세션 스택을 destroy한다. foundation은 건드리지 않는다.
4. **session-audit.sh**: state가 비었고 EKS·인스턴스·RDS·LB·EBS·EIP·VPC·ENI가 0개인지, 측정 창이 있으면 그 구간 CloudTrail 변경 이벤트가 0건인지 확인한다. 남은 것이 있으면 exit 1.

RDS 저장 공간은 terraform 변수 `db_allocated_storage`(기본 20GB, gp3, 20 이상의 정수)다. 큰 데이터를 올리는 세션만 커밋하지 않는 `terraform.tfvars`에서 키운다. RDS 저장 공간은 줄일 수 없으므로 같은 세션의 session-down도 같은 값으로 실행해야 하고(빠뜨리면 plan이 축소를 제안하고 apply가 실패한다), 세션이 끝나면 tfvars에서 값을 지운다. 이미 만든 인스턴스를 키우면 저장소 최적화가 끝날 때까지(최소 6시간) 다시 바꿀 수 없어 처음 만들 때 크게 잡는다. 원본은 [infrastructure README](../../infra/terraform/infrastructure/README.md)다.

`$MOSEMO_SESSION_DIR/measurement.lock`이 있으면 session-up·deploy·session-down·measurement-ready는 AWS·kubectl·terraform을 호출하기 전에 멈춘다.

## 5단계 측정 세션

`session-up.sh --profile measurement`는 loadgen 노드 그룹(1대, taint `dedicated=loadgen:NoSchedule`)을 더하고 batch를 뺀다. 모든 노드는 크레딧 없는 `m7i.large`, app 그룹은 4대 고정, 토픽 파티션은 8개(consumer 4 Pod × max_workers 2)다. deploy.sh는 API·consumer를 4 replica로 app 노드마다 하나씩 둔다. 프로필은 세션 디렉터리의 `profile` 기록으로 정해지고, state가 남았는데 다른 프로필을 요청하면 실패한다.

| 스크립트 | 하는 일 |
| --- | --- |
| `measurement-ready.sh` | 권한 매트릭스, 이미지 digest·커밋·alembic head, RDS·API·loadgen·크레딧 등 P1~P9 사전 점검 |
| `measurement-lock.sh start/end` | 측정 창 잠금과 기간 한정 토큰 kubeconfig 발급·해제 |
| `measurement-observe.sh start/stop` | `lab-dbstat` Pod로 `pg_stat_database`, API·consumer cgroup CPU·메모리, RDS 1분 지표 수집 |
| `measurement-metrics.sh` | 측정 창 CloudWatch 지표 CSV(session-down 전에 실행) |
| `session-cost.sh` | 다음 날 Cost Explorer 비용 조회 |

측정 운영자 권한은 `measurement-rbac.yaml`의 ServiceAccount `step5-operator`(Pod 생성·삭제·exec·logs, consumer scale)이며 기대 매트릭스는 `measurement-rbac-matrix.txt`다.

## 서버 장애 뒤 기록 받기

서버는 관찰한 지 24시간이 넘은 활동 기록과 새 집중 세션을 거절한다. ConfigMap `mosemo-config`의 `OUTAGE_START`·`OUTAGE_END`(시간대가 있는 ISO 8601 시각)로 장애 기간을 정하면 그 구간(양 끝 포함)에 관찰한 것은 24시간이 지나도 받는다. 평소에는 둘 다 빈 값이다. 하나만 있거나 시간대가 없거나 시작이 끝보다 늦으면 API가 시작에 실패한다. 값은 API가 시작할 때만 읽으므로 바꾼 뒤에는 API를 다시 시작해야 한다.

- 1시간 이상 이어진 장애부터 이 절차를 한다. 시작은 장애가 난 날짜 0시로 앞당기고, 끝은 수락을 다시 열 시각보다 넉넉히 잡는다. 장애 시작에서 24시간이 되기 전에 값을 바꾼다.
- Kafka가 멈춘 채 24시간에 가까워지면 값을 바꾼 뒤 StatefulSet `mosemo-kafka`를 replicas 0으로 꺼 둔다. 멈춘 Kafka가 있는 동안에는 API를 다시 시작하지 않는다(API는 Kafka에 연결해야 시작이 끝난다).
- 꺼 두었거나 24시간 넘게 멈춘 Kafka는 살리기 직전에 API(`mosemo-server`)를 replicas 0으로 내리고, Kafka Ready를 확인한 뒤 API를 되돌린다. 옛 설정의 API가 살아난 Kafka를 만나 422를 주지 않게 하는 순서다.
- `session-up.sh`는 값을 저장소의 빈 값으로 되돌리므로 랩을 다시 띄웠다면 `deploy.sh` 전에 다시 설정한다. 끝 시각에서 7일이 지나면 두 값을 비우고 API를 다시 시작한다. 원본은 [infra/deployment/README.md](../../infra/deployment/README.md)다.

## Redis 위치 미정(ADR 0020)

`infra/kubernetes/configmap.yaml`은 access token TTL을 900초, refresh token TTL을 2592000초(30일), 인증 코드 TTL을 60초로 둔다.

[ADR 0020](../../docs/adr/0020-keep-model-rate-limits-and-sign-in-sessions-in-redis.md)은 로그인 세션·일회용 인증 코드·모델 호출 한도를 Redis에 두기로 했지만 AWS의 Redis 위치는 정하지 않았다. AWS 랩을 다시 띄우기 전에 정한다. 후보는 ElastiCache primary 1개+복제본 1개(Multi-AZ, 비용과 admin IAM 정책 추가), ElastiCache 노드 1개(노드가 죽으면 인증이 필요한 API가 모두 멈춤), EKS 안에 직접 띄우기(Kafka 방식, 데이터를 남기려면 EBS 볼륨·세션 종료 스크립트·볼륨 삭제 IAM 정책을 함께 바꾸고 장애 조치를 직접 만들어야 함)다. 지금은 로컬 `docker-compose.yml`의 `redis` 서비스만 있다. API는 항상 `REDIS_URL`이 필수이고(로그인 세션·일회용 인증 코드), batch는 `LABEL_PROVIDER=gemini`일 때만 `REDIS_URL`을 쓴다. 현재 배포 매니페스트와 절차에는 Redis가 없으므로 Redis를 구성하고 API에 `REDIS_URL`을 넣기 전에는 이 버전을 AWS에 배포하지 않는다. 그 전에 배포하면 API가 시작하지 못하고, gemini 설정이면 batch도 시작하지 못한다.

## 로컬 검증

- `bash infra/deployment/check-local.sh`: linux/amd64 이미지로 임시 PostgreSQL·Kafka·Redis(7.0)·API·consumer를 띄워 migration, consumer group Stable, OpenAPI 200, 비인증 401, 비루트 실행을 확인한다. 메시지→DB 흐름이나 Kubernetes·RDS·OAuth는 검증하지 않는다. 임시 환경 파일에 `AGENT_MODEL=openai:fake-model`을 넣어 API가 agent 설정을 읽게 하며 실제 모델은 부르지 않는다.
- API Pod는 필수 설정 `AGENT_MODEL`이 있어야 뜬다. [infra/kubernetes/configmap.yaml](../../infra/kubernetes/configmap.yaml)은 `AGENT_MODEL: google:gemini-3.1-flash-lite`를 두되 `AGENT_QUESTIONS_ENABLED: "false"`로 질문 받기를 꺼 둔다. 이 상태에서 질문 API는 `AGENT_ANSWER_UNAVAILABLE`(503)을 돌려주므로 랩에서 에이전트 응답을 쓰려면 이 값을 바꿔야 한다([활동 에이전트](../domain/activity-agent.md)).
- `bash infra/deployment/check-kafka-persistence.sh`: 같은 볼륨으로 broker 컨테이너를 교체해 메시지·offset이 이어지는지 확인한다.
- `infra/deployment/tests/`에는 kind 기반 검사(`kind-check.sh`, `observe.sh`, `run.sh`)가 있다.
- 무중단 배포 자동화 비교와 제안은 [AUTOMATION.md](../../infra/deployment/AUTOMATION.md)에 있다. 현재 API·consumer 업데이트는 maxSurge=0, maxUnavailable=1로 짧은 중단을 허용한다.

측정 Pod 안팎에서 부하를 만들고 DB를 기록하는 도구는 `infra/measurement/`에 있다. [부하 측정 도구](load-measurement.md)를 본다.

## 관련 페이지

- [부하 측정 도구](load-measurement.md)
- [활동 분석](../domain/activity-analytics.md)
- [영속성·메시징·배치 실행](../architecture/persistence-and-messaging.md)
- [빠른 시작](../quickstart.md)
