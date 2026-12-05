"""The answer record fields and outcomes (#426, #503)."""

from mosemo.agent.domain.answer_records import AnswerOutcome, AnswerRecord


def test_a_record_has_no_text_or_conversation_field() -> None:
    assert set(AnswerRecord.__dataclass_fields__) == {
        "id",
        "events",
        "account_id",
        "created_at",
        "outcome",
        "model",
        "prompt_version",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "duration_ms",
        "tool_calls",
    }


def test_the_outcomes_are_the_seven_of_the_plans() -> None:
    assert [outcome.value for outcome in AnswerOutcome] == [
        "answered",
        "model_error",
        "timeout",
        "tool_limit",
        "query_error",
        "expired",
        "stopped",
    ]
