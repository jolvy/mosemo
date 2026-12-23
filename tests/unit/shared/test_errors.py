from dataclasses import FrozenInstanceError
from typing import Any, cast

import pytest

from mosemo.identity.public import IdentityErrorCode
from mosemo.labeling.public import LabelingErrorCode
from mosemo.labels.public import LabelErrorCode
from mosemo.observation.public import ObservationErrorCode
from mosemo.shared.errors import (
    ApiErrorCode,
    ApiException,
    CommonErrorCode,
    ErrorSpec,
)
from mosemo.shared.presentation.schemas import ValidationDetail


def test_identity_error_codes_keep_their_public_specs() -> None:
    assert [
        (member.status, member.code, member.message) for member in IdentityErrorCode
    ] == [
        (
            "AUTH_INVALID_AUTHORIZATION_CODE",
            400,
            "Invalid or expired authorization code",
        ),
        (
            "AUTH_INVALID_OAUTH_CONTEXT",
            400,
            "Invalid or expired OAuth login context",
        ),
        ("AUTH_ACCOUNT_BUSY", 503, "Account is busy"),
        (
            "AUTH_ACCOUNT_DELETION_PENDING",
            403,
            "Account deletion is in progress",
        ),
        ("AUTH_INVALID_REFRESH_TOKEN", 401, "Invalid or expired refresh token"),
        ("AUTH_SESSION_UNAVAILABLE", 503, "Login session store is unavailable"),
    ]


def test_label_error_codes_keep_their_public_specs() -> None:
    assert [
        (member.status, member.code, member.message) for member in LabelErrorCode
    ] == [
        ("LABEL_NOT_AVAILABLE", 404, "Label not found or inactive"),
    ]


def test_observation_error_codes_keep_their_public_specs() -> None:
    assert [
        (member.status, member.code, member.message) for member in ObservationErrorCode
    ] == [
        ("FOCUS_SESSION_NOT_FOUND", 404, "Focus session not found"),
        ("FOCUS_SESSION_CONFLICT", 409, "Focus session conflicts with stored data"),
        (
            "ACTIVITY_DEVICE_NOT_FOUND",
            404,
            "Activity device not found",
        ),
        (
            "ACTIVITY_EVENT_ID_CONFLICT",
            409,
            "Activity event ID conflicts with a stored record",
        ),
        (
            "ACTIVITY_SEQUENCE_CONFLICT",
            409,
            "Activity sequence conflicts with a stored record",
        ),
        (
            "ACTIVITY_BATCH_CONFLICT",
            409,
            "Activity batch ID conflicts with stored content",
        ),
        (
            "ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW",
            422,
            "Activity record is outside the acceptance window",
        ),
        ("ACTIVITY_BATCH_TOO_LARGE", 413, "Activity batch body is too large"),
        ("ACTIVITY_DELIVERY_UNAVAILABLE", 503, "Activity delivery is unavailable"),
        ("ACTIVITY_TIMELINE_BUSY", 503, "Activity timeline is busy"),
    ]


def test_labeling_error_codes_keep_their_public_specs() -> None:
    public_members = tuple(LabelingErrorCode)
    assert all(isinstance(member.value, ErrorSpec) for member in public_members)
    assert [
        (member.status, member.code, member.message) for member in public_members
    ] == [
        ("LABELING_SEGMENT_NOT_FOUND", 404, "Activity segment not found"),
        (
            "LABELING_SEGMENT_NOT_LABELABLE",
            409,
            "Activity segment is not labelable",
        ),
        (
            "LABELING_SEGMENT_CHANGED",
            409,
            "Activity segment changed; refresh before confirming",
        ),
        (
            "LABELING_CONFIRMATION_CONFLICT",
            409,
            "Activity label confirmation conflicts with an existing selection",
        ),
    ]
    assert len({member.status for member in public_members}) == 4


def test_common_error_codes_contain_the_shared_specs() -> None:
    assert issubclass(CommonErrorCode, ApiErrorCode)
    assert list(ApiErrorCode) == []
    assert [
        (member.status, member.code, member.message) for member in CommonErrorCode
    ] == [
        ("AUTH_INVALID_ACCESS_TOKEN", 401, "Invalid or expired access token"),
        ("REQUEST_ROUTE_NOT_FOUND", 404, "API route not found"),
        ("REQUEST_METHOD_NOT_ALLOWED", 405, "Method not allowed"),
        ("REQUEST_BODY_TOO_LARGE", 413, "Request body is too large"),
        ("INVALID_ARGUMENT", 422, "Request validation failed."),
        ("INTERNAL_SERVER_ERROR", 500, "Internal server error"),
    ]


def test_error_spec_is_immutable_and_contains_no_documentation_metadata() -> None:
    with pytest.raises(FrozenInstanceError):
        cast(Any, CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN.value).code = 400

    assert not hasattr(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN.value, "status")
    assert not hasattr(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN.value, "description")
    assert not hasattr(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN.value, "headers")
    assert not hasattr(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN.value, "example")


def test_error_code_members_have_distinct_error_specs() -> None:
    members = (*CommonErrorCode, *ObservationErrorCode, *LabelingErrorCode)
    first = ErrorSpec(code=400, message="same")
    second = ErrorSpec(code=400, message="same")

    assert len({id(member.value) for member in members}) == len(members)
    assert first != second


def test_api_exception_accepts_error_codes_and_validation_details() -> None:
    detail = ValidationDetail(
        loc=["body", "email"],
        msg="Field required",
        type="missing",
    )
    error = ApiException(CommonErrorCode.INVALID_ARGUMENT, details=[detail])

    assert error.spec is CommonErrorCode.INVALID_ARGUMENT
    assert error.details == (detail,)
    assert str(error) == CommonErrorCode.INVALID_ARGUMENT.message

    non_validation_error = ApiException(
        CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN, details=[detail]
    )
    assert non_validation_error.details == (detail,)


def test_error_codes_are_enum_members_with_error_specs_as_values() -> None:
    assert isinstance(
        IdentityErrorCode.AUTH_INVALID_AUTHORIZATION_CODE, IdentityErrorCode
    )
    assert isinstance(IdentityErrorCode.AUTH_INVALID_OAUTH_CONTEXT, IdentityErrorCode)
    assert isinstance(CommonErrorCode.INTERNAL_SERVER_ERROR, CommonErrorCode)
