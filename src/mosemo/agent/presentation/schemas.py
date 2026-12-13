import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field

from mosemo.observation.public import TimelineTimestamp
from mosemo.shared.presentation.schemas import (
    ApiRequestModel,
    ApiResponseModel,
    PublicTimestamp,
    RequestText,
)

QUESTION_TEXT_MAX_LENGTH = 2_000


def _not_blank(text: str) -> str:
    if not text.strip():
        raise ValueError("the question text must not be blank")
    return text


class QuestionRequest(ApiRequestModel):
    """에이전트에게 보내는 질문입니다."""

    id: UUID = Field(
        description="클라이언트가 만든 질문 식별자입니다. 재전송을 가려내는 요청 식별 키입니다."
    )
    conversation_id: UUID | None = Field(
        description="이어 물을 대화입니다. null이면 서버가 새 대화를 만듭니다."
    )
    text: Annotated[
        RequestText,
        Field(min_length=1, max_length=QUESTION_TEXT_MAX_LENGTH),
        AfterValidator(_not_blank),
    ] = Field(
        description="질문 본문입니다. 비어 있거나 공백뿐이거나 2,000자를 넘으면 거절합니다."
    )


# -- answer evidence -----------------------------------------------------------


class EvidencePeriodResponse(ApiResponseModel):
    """실제로 조회한 계정 시간대 날짜 범위입니다. 양 끝을 포함합니다."""

    first: datetime.date = Field(alias="from", description="첫 날짜입니다.")
    last: datetime.date = Field(alias="to", description="마지막 날짜입니다.")


class EvidenceTargetResponse(ApiResponseModel):
    """분석 API의 사용 대상 형식입니다."""

    kind: Literal["site", "app"] = Field(
        description="사이트(eTLD+1)인지 앱(bundleId)인지 나타냅니다."
    )
    key: str = Field(
        description="비교 키입니다. 사이트는 IDNA ASCII 소문자, 앱은 bundleId입니다."
    )
    display_name: str = Field(description="화면 표시 이름입니다.")


class EvidenceCompositionResponse(ApiResponseModel):
    """대상 세션들의 세션 분석 시간 구성의 합입니다."""

    analysis_us: int = Field(description="세션 분석 시간(마이크로초)입니다.")
    focus_us: int = Field(description="세션 라벨로 확정된 시간(마이크로초)입니다.")
    lapse_us: int = Field(description="다른 라벨로 확정된 이탈 시간(마이크로초)입니다.")
    unclassified_us: int = Field(description="미분류로 확정된 시간(마이크로초)입니다.")
    pending_us: int = Field(description="판정 대기 시간(마이크로초)입니다.")
    opaque_us: int = Field(description="불투명 활동 시간(마이크로초)입니다.")
    unobserved_us: int = Field(description="관찰이 없는 시간(마이크로초)입니다.")
    lapse_count: int = Field(description="집중 이탈 건수입니다.")


class EvidenceTargetCountResponse(ApiResponseModel):
    """사용 대상별 집중 이탈 건수입니다."""

    target: EvidenceTargetResponse | None = Field(
        description="사용 대상입니다. `앱 미확인`이거나 대상이 없으면 null입니다."
    )
    count: int = Field(description="집중 이탈 건수입니다.")


class EvidenceDistractionResponse(ApiResponseModel):
    """이탈 중 들어간 사용 대상입니다."""

    target: EvidenceTargetResponse | None = Field(
        description="사용 대상입니다. `앱 미확인` 활동이면 null입니다."
    )
    entries: int = Field(description="이탈 중 이 대상에 들어간 횟수입니다.")
    lapse_us: int = Field(description="이 대상에서 보낸 이탈 시간(마이크로초)입니다.")


class EvidenceElapsedBinResponse(ApiResponseModel):
    """경과 구간 `[fromMinutes, toMinutes)` 하나의 집중 이탈 건수입니다."""

    from_minutes: int = Field(description="구간 시작(분)입니다.")
    to_minutes: int | None = Field(
        description="구간 끝(분)입니다. 60분 이후 구간이면 null입니다."
    )
    count: int = Field(description="집중 이탈 건수입니다.")


class EvidenceElapsedResponse(ApiResponseModel):
    """이탈까지 경과한 세션 분석 시간의 구간별 건수입니다."""

    bin_minutes: int = Field(
        description="구간 폭(분)입니다. 5, 10, 15, 30 중 하나입니다."
    )
    bins: list[EvidenceElapsedBinResponse] = Field(
        description="0분부터 60분까지 폭마다 하나와 60분 이후 하나의 구간입니다."
    )


class EvidenceReturnsResponse(ApiResponseModel):
    """복귀한 이탈과 복귀하지 않은 이탈입니다."""

    returned_count: int = Field(description="복귀한 이탈 건수입니다.")
    returned_lapse_us: int = Field(
        description="복귀한 이탈의 이탈 시간(마이크로초)입니다."
    )
    unreturned_count: int = Field(description="복귀하지 않은 이탈 건수입니다.")
    unreturned_lapse_us: int = Field(
        description="복귀하지 않은 이탈의 이탈 시간(마이크로초)입니다."
    )


class LapsePatternEvidenceResponse(ApiResponseModel):
    """이탈 패턴: 기간과 세션 라벨로 고른 완료 세션의 집계입니다."""

    kind: Literal["lapsePattern"] = Field(description="답변 근거의 종류입니다.")
    period: EvidencePeriodResponse = Field(description="실제로 조회한 날짜 범위입니다.")
    label_id: UUID | None = Field(
        description="고른 세션 라벨입니다. 모든 세션 라벨이면 null입니다."
    )
    session_count: int = Field(description="대상 완료 세션 수입니다.")
    composition: EvidenceCompositionResponse = Field(
        description="세션 분석 시간 구성의 합입니다."
    )
    entry_targets: list[EvidenceTargetCountResponse] = Field(
        description="이탈 진입 대상별 집중 이탈 건수입니다. 건수 내림차순입니다."
    )
    distractions: list[EvidenceDistractionResponse] = Field(
        description="방해 앱별 진입 횟수와 이탈 시간입니다."
    )
    previous_focus_targets: list[EvidenceTargetCountResponse] = Field(
        description="직전 집중 사용 대상별 집중 이탈 건수입니다."
    )
    elapsed: EvidenceElapsedResponse = Field(
        description="세션 시작부터 이탈까지 경과한 시간의 분포입니다."
    )
    returns: EvidenceReturnsResponse = Field(
        description="복귀한 이탈과 복귀하지 않은 이탈의 건수와 이탈 시간입니다."
    )
    insufficient_evidence: bool = Field(description="근거 부족 여부입니다.")


class EvidenceSegmentResponse(ApiResponseModel):
    """이탈 직전 집중 구간이나 첫 이탈 구간입니다."""

    target: EvidenceTargetResponse | None = Field(
        description="사용 대상입니다. `앱 미확인`이면 null입니다."
    )
    host: str | None = Field(
        description="호스트입니다. 수집하지 못했거나 개인정보로 지웠으면 null입니다."
    )
    window_title: str | None = Field(
        description="창 제목입니다. 수집하지 못했거나 개인정보로 지웠으면 null입니다."
    )
    tab_title: str | None = Field(
        description="탭 제목입니다. 수집하지 못했거나 개인정보로 지웠으면 null입니다."
    )
    label_id: UUID | None = Field(description="그 구간의 확정 라벨입니다.")


class EvidenceLapseItemResponse(ApiResponseModel):
    """집중 이탈 하나의 직전 집중 구간과 첫 이탈 구간입니다."""

    focus_session_id: UUID = Field(description="집중 세션 식별자입니다.")
    started_at: TimelineTimestamp = Field(description="이탈 시작 시각입니다.")
    previous_focus: EvidenceSegmentResponse | None = Field(
        description="직전 집중 구간입니다. 없으면 null입니다."
    )
    entry: EvidenceSegmentResponse = Field(description="첫 이탈 구간입니다.")


class LapseContextEvidenceResponse(ApiResponseModel):
    """이탈 직전 문맥: 고른 집중 이탈마다 직전 집중 구간과 첫 이탈 구간입니다."""

    kind: Literal["lapseContext"] = Field(description="답변 근거의 종류입니다.")
    period: EvidencePeriodResponse = Field(description="실제로 조회한 날짜 범위입니다.")
    label_id: UUID | None = Field(
        description="고른 세션 라벨입니다. 모든 세션 라벨이면 null입니다."
    )
    entry_target: str | None = Field(
        description="고른 이탈 진입 대상 키입니다. 모든 대상이면 null입니다."
    )
    items: list[EvidenceLapseItemResponse] = Field(
        description="이탈 시작 시각 오름차순의 집중 이탈입니다."
    )


class EvidenceAppUsageResponse(ApiResponseModel):
    """앱 하나의 관찰 활동 시간입니다."""

    bundle_id: str = Field(description="앱 bundleId입니다.")
    display_name: str = Field(description="앱 이름이며 없으면 bundleId입니다.")
    duration_us: int = Field(description="관찰 활동 시간(마이크로초)입니다.")


class EvidenceTargetUsageResponse(ApiResponseModel):
    """사용 대상 하나의 관찰 활동 시간입니다."""

    target: EvidenceTargetResponse = Field(description="사용 대상입니다.")
    duration_us: int = Field(description="관찰 활동 시간(마이크로초)입니다.")


class UsageEvidenceResponse(ApiResponseModel):
    """기간 사용 시간: 기간 안 날짜들의 일간 통계 사용 시간의 합입니다."""

    kind: Literal["usage"] = Field(description="답변 근거의 종류입니다.")
    period: EvidencePeriodResponse = Field(description="실제로 조회한 날짜 범위입니다.")
    apps: list[EvidenceAppUsageResponse] = Field(description="앱 순위입니다.")
    targets: list[EvidenceTargetUsageResponse] = Field(
        description="사용 대상 순위입니다."
    )
    unknown_app_us: int = Field(description="`앱 미확인` 시간(마이크로초)입니다.")
    opaque_us: int = Field(description="불투명 활동 시간(마이크로초)입니다.")
    observed_us: int = Field(description="전체 관찰 활동 시간(마이크로초)입니다.")
    browser_without_url_us: int = Field(
        description="URL로 사이트를 정하지 못한 브라우저 앱 시간(마이크로초)입니다."
    )


class TargetTransitionsEvidenceResponse(ApiResponseModel):
    """기간 전환: 기간 안 날짜들의 사용 대상 전환의 합입니다."""

    kind: Literal["targetTransitions"] = Field(description="답변 근거의 종류입니다.")
    period: EvidencePeriodResponse = Field(description="실제로 조회한 날짜 범위입니다.")
    count: int = Field(description="전환 횟수입니다.")
    short_dwell_count: int = Field(
        description="앞 사용 대상에 5초 미만 머문 뒤의 전환 횟수입니다."
    )


EvidenceResponse = Annotated[
    LapsePatternEvidenceResponse
    | LapseContextEvidenceResponse
    | UsageEvidenceResponse
    | TargetTransitionsEvidenceResponse,
    Field(discriminator="kind"),
]


# -- questions and conversations -----------------------------------------------


class AnswerResponse(ApiResponseModel):
    """질문 하나의 답변입니다."""

    text: str = Field(description="모델이 쓴 답변 문장입니다.")
    stopped: bool = Field(
        description=(
            "답변 중단으로 끝난 답변이면 true입니다. 이때 `text`는 중단할 때까지 "
            "모델이 낸 문장입니다."
        )
    )
    insufficient_evidence: bool = Field(
        description="답변 근거의 이탈 패턴 항목 중 하나라도 근거 부족이면 true입니다."
    )
    evidence: list[EvidenceResponse] = Field(
        description=(
            "답변하며 호출한 조회의 결과를 호출한 순서대로 붙인 목록입니다. 답변을 "
            "만든 시점의 값이며 `kind`로 형식을 구분합니다. 모르는 `kind`는 건너뜁니다."
        )
    )


class QuestionResponse(ApiResponseModel):
    """답변을 받은 질문입니다."""

    id: UUID = Field(description="클라이언트가 만든 질문 식별자입니다.")
    conversation_id: UUID = Field(description="질문이 속한 대화입니다.")
    text: str = Field(description="질문 본문입니다.")
    asked_at: PublicTimestamp = Field(description="서버가 질문을 받은 시각입니다.")
    answer: AnswerResponse = Field(description="질문의 답변입니다.")


class ConversationSummaryResponse(ApiResponseModel):
    """대화 목록의 대화 하나입니다."""

    id: UUID = Field(description="대화 식별자입니다.")
    title: str = Field(description="대화 제목이며 첫 질문의 본문입니다.")
    created_at: PublicTimestamp = Field(description="대화를 만든 시각입니다.")
    last_asked_at: PublicTimestamp = Field(
        description="답변을 받은 마지막 질문을 받은 시각입니다."
    )


class ConversationResponse(ApiResponseModel):
    """대화와 그 질문·답변입니다."""

    id: UUID = Field(description="대화 식별자입니다.")
    title: str = Field(description="대화 제목이며 첫 질문의 본문입니다.")
    created_at: PublicTimestamp = Field(description="대화를 만든 시각입니다.")
    questions: list[QuestionResponse] = Field(
        description="답변을 받은 질문을 보낸 순서대로 담은 목록입니다."
    )


# -- streamed question events --------------------------------------------------


class QuestionAcceptedEvent(ApiResponseModel):
    """스트리밍 질문의 `accepted` 이벤트: 질문을 접수했습니다."""

    id: UUID = Field(description="클라이언트가 만든 질문 식별자입니다.")
    conversation_id: UUID = Field(
        description="질문이 속한 대화입니다. 새 대화면 서버가 만든 식별자입니다."
    )
    asked_at: PublicTimestamp = Field(description="서버가 질문을 받은 시각입니다.")


class AnswerTextEvent(ApiResponseModel):
    """스트리밍 질문의 `text` 이벤트: 모델이 낸 문장 조각입니다."""

    delta: str = Field(description="앞에 받은 문장에 이어 붙일 조각입니다.")


class AnswerTextRollbackEvent(ApiResponseModel):
    """스트리밍 질문의 `textRollback` 이벤트입니다. 이 질문에서 그때까지 받은 `text`를
    모두 버립니다. 그 문장은 답변이 아니라 조회 전 문장이었습니다."""


class QuestionCancelledEvent(ApiResponseModel):
    """스트리밍 질문의 `cancelled` 이벤트: 문장 없이 답변 중단되어 질문을 저장하지
    않았습니다."""

    id: UUID = Field(description="클라이언트가 만든 질문 식별자입니다.")
