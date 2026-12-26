import json
import os
from collections.abc import Iterator
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest

from mosemo.entrypoints.api.openapi import REGISTERED_ERROR_DOCS
from mosemo.shared.errors import ErrorSpec

HTTP_METHODS = frozenset(
    {"delete", "get", "head", "options", "patch", "post", "put", "trace"}
)
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
STREAM_SUCCESS = ("post", "/api/v1/agent/questions/stream", "200")
OPENAPI_TEST_ENVIRONMENT = {
    "MOSEMO_ENV": "openapi",
    "DB_DATABASE": "mosemo_openapi",
    "DB_USER": "mosemo",
    "DB_PASSWORD": "mosemo",
    "DB_HOST": "localhost",
    "DB_PORT": "5432",
    "KAKAO_REST_API_KEY": "openapi-placeholder",
    "KAKAO_CLIENT_SECRET": "openapi-placeholder",
    "KAKAO_REDIRECT_URI": "http://localhost:8000/api/v1/auth/kakao/callback",
    "AUTH_JWT_SECRET_KEY": "openapi-placeholder-key-at-least-32-bytes",
    "AUTH_JWT_ISSUER": "mosemo",
    "AUTH_JWT_AUDIENCE": "mosemo-api",
    "AUTH_ACCESS_TOKEN_TTL_SECONDS": "86400",
    "AUTH_AUTHORIZATION_CODE_TTL_SECONDS": "60",
    "AUTH_MACOS_CALLBACK_URI": "com.example.mosemo:/auth/callback",
    "AGENT_MODEL": "openai:fake-model",
    "REDIS_URL": "redis://localhost:6379/0",
}
OPENAPI_SNAPSHOT_PATH = Path(__file__).resolve().parents[3] / "openapi" / "openapi.json"
_PUBLIC_ERROR_SPECS = tuple(member for enum in REGISTERED_ERROR_DOCS for member in enum)
ERROR_DOCS = {
    code: docs
    for error_docs in REGISTERED_ERROR_DOCS.values()
    for code, docs in error_docs.items()
}


@pytest.fixture
def openapi_document(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    for name, value in OPENAPI_TEST_ENVIRONMENT.items():
        if name not in os.environ:
            monkeypatch.setenv(name, value)

    from mosemo.entrypoints.api.main import app

    return app.openapi()


def _has_description(value: dict[str, Any]) -> bool:
    description = value.get("description")
    return isinstance(description, str) and bool(description.strip())


def _iter_operations(
    document: dict[str, Any],
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for path, path_item in document.get("paths", {}).items():
        for method, operation in path_item.items():
            if method in HTTP_METHODS:
                yield path, method, operation


def test_public_openapi_descriptions_are_present(
    openapi_document: dict[str, Any],
) -> None:
    missing: list[str] = []
    for name, schema in openapi_document["components"]["schemas"].items():
        if schema.get("type") != "object":
            continue
        if not _has_description(schema):
            missing.append(f"schema {name}: description")
        for field_name, field_schema in schema.get("properties", {}).items():
            if not _has_description(field_schema):
                missing.append(f"schema {name}.{field_name}: description")
    for path, method, operation in _iter_operations(openapi_document):
        if not _has_description(operation):
            missing.append(f"operation {method.upper()} {path}: description")
        path_parameters = openapi_document["paths"][path].get("parameters", [])
        for parameter in [*path_parameters, *operation.get("parameters", [])]:
            if not _has_description(parameter):
                missing.append(f"parameter {method.upper()} {path} {parameter['name']}")
        for status_code, response in operation.get("responses", {}).items():
            if not _has_description(response):
                missing.append(f"response {method.upper()} {path} {status_code}")
    assert not missing, "Missing OpenAPI descriptions:\n" + "\n".join(missing)


def test_error_code_registry_and_error_docs_have_exact_coverage() -> None:
    assert all(isinstance(spec.value, ErrorSpec) for spec in _PUBLIC_ERROR_SPECS)
    error_codes = set(_PUBLIC_ERROR_SPECS)
    assert set(ERROR_DOCS) == error_codes
    assert all(
        docs.summary.strip() and docs.description.strip()
        for docs in ERROR_DOCS.values()
    )


def test_path_level_parameters_are_checked_alongside_operation_parameters(
    openapi_document: dict[str, Any],
) -> None:
    path_level_parameters = [
        parameter
        for path_item in openapi_document["paths"].values()
        for parameter in path_item.get("parameters", [])
    ]
    assert all(_has_description(parameter) for parameter in path_level_parameters)


def test_openapi_metadata_and_public_data_contract_are_stable(
    openapi_document: dict[str, Any],
) -> None:
    assert openapi_document["info"]["title"] == "Mosemo API"
    assert openapi_document["info"]["version"] == "0.1.0"
    description = openapi_document["info"]["description"]
    assert "camelCase" in description
    assert "0~6자리" in description
    assert "Python 값에서는 마이크로초를 보존" in description
    assert "YYYY-MM-DDTHH:MM:SSZ" in description
    assert "공통 envelope" in description

    schemas = openapi_document["components"]["schemas"]
    assert set(schemas["TokenRequest"]["properties"]) == {
        "grantType",
        "code",
        "codeVerifier",
    }
    assert set(schemas["AccountResponse"]["properties"]) == {
        "id",
        "provider",
        "timezone",
        "createdAt",
        "lastAuthenticatedAt",
    }
    assert schemas["Timezone"]["enum"] == [
        "Asia/Seoul",
        "America/New_York",
        "UTC",
    ]
    assert schemas["AccountResponse"]["properties"]["timezone"]["$ref"] == (
        "#/components/schemas/Timezone"
    )
    assert schemas["CollectionState"]["enum"] == ["active", "suspended"]
    assert schemas["BatchActivityObservation"]["properties"]["recordType"]["const"] == (
        "activity_observation"
    )
    assert schemas["BatchCollectionStateChanged"]["properties"]["recordType"][
        "const"
    ] == ("collection_state_changed")
    assert schemas["BatchCollectionStateChanged"]["properties"]["state"]["$ref"] == (
        "#/components/schemas/CollectionState"
    )
    assert schemas["ActivitySegmentResponse"]["properties"]["segmentType"]["const"] == (
        "activity"
    )
    assert schemas["CaptureGapResponse"]["properties"]["segmentType"]["const"] == (
        "capture_gap"
    )
    assert set(schemas["ActivityBatchResponse"]["properties"]) == {"batchId", "status"}
    assert set(schemas["DeviceCreateResponse"]["properties"]) == {"id"}
    for activity_schema in ("BatchActivityObservation", "BatchCollectionStateChanged"):
        assert "deviceId" not in schemas[activity_schema]["properties"]
        assert "deviceRegistrationId" not in schemas[activity_schema]["properties"]
        assert schemas[activity_schema]["properties"]["timezoneId"]["$ref"] == (
            "#/components/schemas/Timezone"
        )
    device_operation = openapi_document["paths"]["/api/v1/devices"]["post"]
    assert device_operation["operationId"] == "devicesCreate"
    assert device_operation["tags"] == ["devices"]
    assert "requestBody" not in device_operation
    idempotency_key = device_operation["parameters"][0]
    assert idempotency_key["name"] == "Idempotency-Key"
    assert idempotency_key["in"] == "header"
    assert idempotency_key["required"] is True
    assert idempotency_key["schema"]["format"] == "uuid"
    created_at_schema = schemas["AccountResponse"]["properties"]["createdAt"]
    assert created_at_schema["type"] == "string"
    assert created_at_schema["format"] == "date-time"
    assert created_at_schema["pattern"].endswith("Z$")


def test_success_responses_document_content_and_important_headers(
    openapi_document: dict[str, Any],
) -> None:
    operations_by_id: dict[str, dict[str, Any]] = {}
    for path, method, operation in _iter_operations(openapi_document):
        operations_by_id[operation["operationId"]] = operation
        for status_code, response in operation["responses"].items():
            numeric_status = int(status_code)
            if not 200 <= numeric_status < 400:
                continue

            if numeric_status >= 300 or numeric_status in {204, 205}:
                assert "content" not in response, (path, method, status_code)
            else:
                content = response.get("content")
                assert isinstance(content, dict), (path, method, status_code)
                assert content, (path, method, status_code)
                # An event stream documents the schema of each event.
                assert all(
                    "schema" in media or "itemSchema" in media
                    for media in content.values()
                ), (
                    path,
                    method,
                    status_code,
                )

            headers = response.get("headers", {})
            assert all(
                _has_description(header) and "schema" in header
                for header in headers.values()
            ), (path, method, status_code)

            if numeric_status in REDIRECT_STATUS_CODES:
                assert "Location" in headers, (path, method, status_code)

    expected_headers = {
        "authKakaoLogin": {"Location", "Set-Cookie", "Cache-Control", "Pragma"},
        "authKakaoCallback": {
            "Location",
            "Set-Cookie",
            "Cache-Control",
            "Pragma",
        },
        "authExchangeToken": {"Cache-Control", "Pragma"},
        "analyticsDailyStatsGet": {"Cache-Control"},
        "analyticsFocusSessionGet": {"Cache-Control"},
        "agentQuestionsAsk": {"Cache-Control"},
        "agentQuestionsStream": {"Cache-Control"},
        "agentQuestionStop": {"Cache-Control"},
        "agentConversationsList": {"Cache-Control"},
        "agentConversationGet": {"Cache-Control"},
        "agentConversationDelete": {"Cache-Control"},
    }
    # The answer stop answers 200 with the stored answer or 204 without one.
    success_codes = {"agentQuestionStop": {"200", "204"}}
    for operation_id, header_names in expected_headers.items():
        success_responses = {
            code: response
            for code, response in operations_by_id[operation_id]["responses"].items()
            if 200 <= int(code) < 400
        }
        assert len(success_responses) == len(success_codes.get(operation_id, "1"))
        if operation_id in success_codes:
            assert set(success_responses) == success_codes[operation_id]
        for response in success_responses.values():
            assert set(response["headers"]) == header_names


def test_openapi_uses_one_common_error_schema_and_framework_validation_detail(
    openapi_document: dict[str, Any],
) -> None:
    schemas = openapi_document["components"]["schemas"]
    assert set(schemas["ErrorResponse"]["properties"]) == {"error"}
    assert schemas["ErrorResponse"]["required"] == ["error"]
    assert schemas["ErrorResponse"]["additionalProperties"] is False
    assert schemas["ErrorPayload"]["required"] == [
        "status",
        "code",
        "message",
        "details",
    ]
    assert schemas["ValidationDetail"]["required"] == [
        "loc",
        "msg",
        "type",
    ]
    assert schemas["ValidationDetail"]["properties"]["type"]["type"] == "string"
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    error_schemas = {
        name: schemas[name]
        for name in ("ErrorResponse", "ErrorPayload", "ValidationDetail")
    }
    assert "oneOf" not in json.dumps(error_schemas)
    assert "discriminator" not in json.dumps(error_schemas)


def test_public_error_examples_match_status_and_common_schema(
    openapi_document: dict[str, Any],
) -> None:
    error_response_ref = {"$ref": "#/components/schemas/ErrorResponse"}
    for path, method, operation in _iter_operations(openapi_document):
        responses = operation["responses"]
        assert {"404", "405", "500"} <= set(responses), (path, method)
        for status_code, response in responses.items():
            if int(status_code) < 400:
                continue
            assert response["description"] == HTTPStatus(int(status_code)).phrase
            assert (
                response["content"]["application/json"]["schema"] == error_response_ref
            )
            for status, example in response["content"]["application/json"][
                "examples"
            ].items():
                error = example["value"]["error"]
                spec = next(
                    spec for spec in _PUBLIC_ERROR_SPECS if spec.status == status
                )
                assert example["summary"] == ERROR_DOCS[spec].summary
                assert example["description"] == ERROR_DOCS[spec].description
                assert error["code"] == int(status_code)
                assert error["status"] == status
                assert error["details"] == [
                    detail.model_dump(mode="json", by_alias=True)
                    for detail in ERROR_DOCS[spec].example_details
                ]

        if path == "/api/v1/accounts/me":
            assert "422" not in responses

    callback_responses = openapi_document["paths"]["/api/v1/auth/kakao/callback"][
        "get"
    ]["responses"]
    assert "422" not in callback_responses
    assert set(
        callback_responses["400"]["content"]["application/json"]["examples"]
    ) == {"AUTH_INVALID_OAUTH_CONTEXT"}

    assert "/api/v1/activities" not in openapi_document["paths"]
    activity_post = openapi_document["paths"]["/api/v1/activities/batches"]["post"]
    assert activity_post["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ActivityBatchRequest"
    }
    batch_schema = openapi_document["components"]["schemas"]["ActivityBatchRequest"]
    assert set(batch_schema["properties"]) == {"batchId", "deviceId", "records"}
    assert batch_schema["properties"]["records"]["minItems"] == 1
    assert batch_schema["properties"]["records"]["maxItems"] == 200
    assert (
        batch_schema["properties"]["records"]["items"]["discriminator"]["propertyName"]
        == "recordType"
    )
    activity_responses = activity_post["responses"]
    assert "202" in activity_responses
    assert "201" not in activity_responses
    assert "409" not in activity_responses
    assert "413" in activity_responses
    assert set(
        activity_responses["404"]["content"]["application/json"]["examples"]
    ) == {"REQUEST_ROUTE_NOT_FOUND", "ACTIVITY_DEVICE_NOT_FOUND"}
    assert set(
        activity_responses["503"]["content"]["application/json"]["examples"]
    ) == {"ACTIVITY_DELIVERY_UNAVAILABLE", "AUTH_SESSION_UNAVAILABLE"}
    assert activity_responses["503"]["headers"]["Retry-After"]["schema"] == {
        "type": "string",
        "const": "1",
    }

    timeline = openapi_document["paths"]["/api/v1/activities/timeline"]["get"]
    assert timeline["operationId"] == "activitiesGetTimeline"
    assert len(timeline["parameters"]) == 1
    date_parameter = timeline["parameters"][0]
    assert date_parameter["name"] == "date"
    assert date_parameter["in"] == "query"
    assert date_parameter["required"] is True
    assert date_parameter["schema"]["format"] == "date"
    success_schema = timeline["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert success_schema["type"] == "array"
    assert success_schema["items"]["discriminator"] == {
        "propertyName": "segmentType",
        "mapping": {
            "activity": "#/components/schemas/ActivitySegmentResponse",
            "capture_gap": "#/components/schemas/CaptureGapResponse",
        },
    }
    schemas = openapi_document["components"]["schemas"]
    assert set(schemas["ActivitySegmentResponse"]["required"]) == {
        "id",
        "segmentType",
        "startedAt",
        "endedAt",
        "lastObservedAt",
        "context",
    }

    label_state = openapi_document["paths"][
        "/api/v1/activities/segments/{segment_id}/label-state"
    ]["get"]
    assert label_state["operationId"] == "activitiesGetSegmentLabelState"
    assert label_state["responses"]["200"]["content"]["application/json"]["schema"][
        "discriminator"
    ] == {
        "propertyName": "state",
        "mapping": {
            "pending": "#/components/schemas/PendingActivityLabelStateResponse",
            "confirmed": "#/components/schemas/ConfirmedActivityLabelStateResponse",
        },
    }
    assert schemas["PendingActivityLabelStateResponse"]["properties"]["proposal"][
        "discriminator"
    ] == {
        "propertyName": "status",
        "mapping": {
            "waiting": "#/components/schemas/WaitingLabelProposalResponse",
            "processing": "#/components/schemas/ProcessingLabelProposalResponse",
            "failed": "#/components/schemas/FailedLabelProposalResponse",
            "ready": "#/components/schemas/ReadyLabelProposalResponse",
        },
    }
    label_timeline = openapi_document["paths"]["/api/v1/activities/label-timeline"][
        "get"
    ]
    assert label_timeline["operationId"] == "activitiesGetLabelTimeline"
    assert len(label_timeline["parameters"]) == 1
    date_parameter = label_timeline["parameters"][0]
    assert date_parameter["name"] == "date"
    assert date_parameter["in"] == "query"
    assert date_parameter["required"] is False
    assert {option.get("format") for option in date_parameter["schema"]["anyOf"]} >= {
        "date",
        None,
    }
    label_timeline_schema = label_timeline["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert label_timeline_schema["type"] == "array"
    assert label_timeline_schema["items"]["discriminator"] == {
        "propertyName": "itemType",
        "mapping": {
            "activity_group": "#/components/schemas/ActivityGroupResponse",
            "in_progress_activity": "#/components/schemas/InProgressActivityResponse",
            "opaque_activity": "#/components/schemas/OpaqueActivityResponse",
            "capture_gap": "#/components/schemas/LabelTimelineCaptureGapResponse",
        },
    }
    batch_confirmation = openapi_document["paths"][
        "/api/v1/activities/label-confirmations"
    ]["post"]
    assert batch_confirmation["operationId"] == "activitiesConfirmSegmentLabels"
    batch_request_schema = schemas["BatchLabelConfirmationRequest"]
    item_schema = schemas["SegmentLabelConfirmationItemRequest"]
    assert set(item_schema["properties"]) == {
        "segmentId",
        "segmentVersion",
        "selection",
    }
    assert batch_request_schema["properties"]["items"]["items"]["$ref"] == (
        "#/components/schemas/SegmentLabelConfirmationItemRequest"
    )
    batch_response_schema = batch_confirmation["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert batch_response_schema["$ref"] == (
        "#/components/schemas/BatchLabelConfirmationResponse"
    )
    assert schemas["BatchLabelConfirmationResponse"]["properties"]["items"]["items"][
        "$ref"
    ] == ("#/components/schemas/ConfirmedActivityLabelStateResponse")
    assert set(
        batch_confirmation["responses"]["409"]["content"]["application/json"][
            "examples"
        ]
    ) == {
        "LABELING_SEGMENT_NOT_LABELABLE",
        "LABELING_SEGMENT_CHANGED",
        "LABELING_CONFIRMATION_CONFLICT",
    }
    assert batch_confirmation["responses"]["503"]["headers"]["Retry-After"][
        "schema"
    ] == {"type": "string", "const": "1"}
    confirmation = openapi_document["paths"][
        "/api/v1/activities/segments/{segment_id}/label-confirmation"
    ]["put"]
    assert confirmation["operationId"] == "activitiesPutSegmentLabelConfirmation"
    assert set(
        confirmation["responses"]["409"]["content"]["application/json"]["examples"]
    ) == {
        "LABELING_SEGMENT_NOT_LABELABLE",
        "LABELING_SEGMENT_CHANGED",
    }


def test_body_operations_document_the_body_limit_413(
    openapi_document: dict[str, Any],
) -> None:
    batches = {
        ("post", "/api/v1/activities/batches"),
        ("post", "/api/v1/activities/batches/legacy"),
    }
    for path, method, operation in _iter_operations(openapi_document):
        too_large = operation["responses"].get("413")
        if "requestBody" not in operation:
            assert too_large is None, (method, path)
            continue
        expected = (
            {"ACTIVITY_BATCH_TOO_LARGE"}
            if (method, path) in batches
            else {"REQUEST_BODY_TOO_LARGE"}
        )
        assert set(too_large["content"]["application/json"]["examples"]) == (
            expected
        ), (method, path)


def test_kakao_callback_keeps_optional_query_parameters(
    openapi_document: dict[str, Any],
) -> None:
    parameters = openapi_document["paths"]["/api/v1/auth/kakao/callback"]["get"][
        "parameters"
    ]
    query_parameters = {
        parameter["name"]: parameter
        for parameter in parameters
        if parameter["in"] == "query"
    }

    assert set(query_parameters) == {"code", "state", "error", "error_description"}
    assert all(
        parameter["required"] is False and _has_description(parameter)
        for parameter in query_parameters.values()
    )


def test_openapi_documents_fixed_and_dynamic_error_headers(
    openapi_document: dict[str, Any],
) -> None:
    operations = openapi_document["paths"]
    auth_headers = operations["/api/v1/accounts/me"]["get"]["responses"]["401"][
        "headers"
    ]
    assert auth_headers["WWW-Authenticate"]["schema"] == {
        "type": "string",
        "const": "Bearer",
    }
    for _path, _method, operation in _iter_operations(openapi_document):
        assert operation["responses"]["405"]["headers"]["Allow"]["schema"] == {
            "type": "string"
        }
    callback_headers = operations["/api/v1/auth/kakao/callback"]["get"]["responses"][
        "400"
    ]["headers"]
    assert {"Set-Cookie", "Cache-Control", "Pragma"} <= set(callback_headers)


def test_account_deletion_openapi_contract(openapi_document: dict[str, Any]) -> None:
    delete_me = openapi_document["paths"]["/api/v1/accounts/me"]["delete"]
    responses = delete_me["responses"]

    assert delete_me["operationId"] == "accountsDeleteMe"
    assert "requestBody" not in delete_me
    assert "content" not in responses["204"]
    assert set(responses["401"]["content"]["application/json"]["examples"]) == {
        "AUTH_INVALID_ACCESS_TOKEN"
    }
    assert set(responses["503"]["content"]["application/json"]["examples"]) == {
        "AUTH_ACCOUNT_BUSY",
        "AUTH_SESSION_UNAVAILABLE",
    }
    assert responses["503"]["headers"]["Retry-After"]["schema"] == {
        "type": "string",
        "const": "1",
    }


def test_openapi_operation_ids_are_unique(openapi_document: dict[str, Any]) -> None:
    operation_ids = [
        operation["operationId"]
        for _path, _method, operation in _iter_operations(openapi_document)
    ]
    assert len(set(operation_ids)) == len(operation_ids)


def test_label_catalog_openapi_contract(openapi_document: dict[str, Any]) -> None:
    operation = openapi_document["paths"]["/api/v1/labels"]["get"]
    assert operation["operationId"] == "labelsList"
    assert operation["security"] == [{"HTTPBearer": []}]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"][
        "items"
    ] == {"$ref": "#/components/schemas/LabelResponse"}
    assert set(
        operation["responses"]["401"]["content"]["application/json"]["examples"]
    ) == {"AUTH_INVALID_ACCESS_TOKEN"}

    schema = openapi_document["components"]["schemas"]["LabelResponse"]
    assert set(schema["properties"]) == {
        "id",
        "displayName",
        "createdAt",
        "updatedAt",
        "archivedAt",
    }
    assert set(schema["required"]) == set(schema["properties"])
    assert {
        item.get("type") for item in schema["properties"]["archivedAt"]["anyOf"]
    } == {
        "string",
        "null",
    }


def test_exported_openapi_matches_runtime_schema(
    openapi_document: dict[str, Any],
) -> None:
    exported_document = json.loads(OPENAPI_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    assert exported_document == openapi_document, (
        "OpenAPI snapshot is stale. Run `uv run --locked poe openapi`."
    )


def test_agent_openapi_contract(openapi_document: dict[str, Any]) -> None:
    """AC-9112: six operations, five error codes, evidence told apart by
    kind."""
    paths = openapi_document["paths"]
    agent = {
        (method, path)
        for path, item in paths.items()
        if path.startswith("/api/v1/agent/")
        for method in item
        if method in HTTP_METHODS
    }
    assert agent == {
        ("post", "/api/v1/agent/questions"),
        ("post", "/api/v1/agent/questions/stream"),
        ("post", "/api/v1/agent/questions/{question_id}/stop"),
        ("get", "/api/v1/agent/conversations"),
        ("get", "/api/v1/agent/conversations/{conversation_id}"),
        ("delete", "/api/v1/agent/conversations/{conversation_id}"),
    }
    documented = {
        (int(code), status)
        for path, method in ((p, m) for m, p in agent)
        for code, response in paths[path][method]["responses"].items()
        for status in response.get("content", {})
        .get("application/json", {})
        .get("examples", {})
        if status.startswith("AGENT_")
    }
    assert documented == {
        (404, "AGENT_CONVERSATION_NOT_FOUND"),
        (409, "AGENT_QUESTION_CONFLICT"),
        (409, "AGENT_CONVERSATION_BUSY"),
        (402, "AGENT_USAGE_DENIED"),
        (503, "AGENT_ANSWER_UNAVAILABLE"),
    }
    schemas = openapi_document["components"]["schemas"]
    # TC-13: every answer says whether it was stopped.
    assert schemas["AnswerResponse"]["properties"]["stopped"]["type"] == "boolean"
    assert "stopped" in schemas["AnswerResponse"]["required"]
    evidence = schemas["AnswerResponse"]["properties"]["evidence"]["items"]
    assert evidence["discriminator"]["propertyName"] == "kind"
    assert evidence["discriminator"]["mapping"] == {
        "lapsePattern": "#/components/schemas/LapsePatternEvidenceResponse",
        "lapseContext": "#/components/schemas/LapseContextEvidenceResponse",
        "usage": "#/components/schemas/UsageEvidenceResponse",
        "targetTransitions": "#/components/schemas/TargetTransitionsEvidenceResponse",
    }
    assert len(evidence["oneOf"]) == 4
    for method, path in agent:
        responses = paths[path][method]["responses"]
        assert {"401", "404", "405", "500"} <= set(responses), (method, path)
        for code, response in responses.items():
            if (method, path, code) == STREAM_SUCCESS:
                continue
            assert response["headers"]["Cache-Control"]["schema"]["const"] == (
                "no-store"
            ), (method, path, code)
    assert (
        "WWW-Authenticate"
        in paths["/api/v1/agent/conversations"]["get"]["responses"]["401"]["headers"]
    )
    assert (
        "Allow"
        in paths["/api/v1/agent/conversations"]["get"]["responses"]["405"]["headers"]
    )
    other = paths["/api/v1/labels"]["get"]["responses"]["401"]["headers"]
    assert "Cache-Control" not in other
    request = schemas["QuestionRequest"]
    assert request["required"] == ["id", "conversationId", "text"]
    assert request["properties"]["text"]["maxLength"] == 2_000


def test_the_streamed_question_documents_its_event_forms(
    openapi_document: dict[str, Any],
) -> None:
    """TC-13, AC-9112: the 200 response is an event stream whose `data` is
    one of the event forms, each declared in `components.schemas`."""
    operation = openapi_document["paths"]["/api/v1/agent/questions/stream"]["post"]
    schemas = openapi_document["components"]["schemas"]
    success = operation["responses"]["200"]

    assert set(success["content"]) == {"text/event-stream"}
    data = success["content"]["text/event-stream"]["itemSchema"]["properties"]["data"]
    forms = data["contentSchema"]["anyOf"]
    refs = {form["$ref"].rsplit("/", 1)[1] for form in forms if "$ref" in form}
    assert refs == {
        "QuestionAcceptedEvent",
        "AnswerTextEvent",
        "AnswerTextRollbackEvent",
        "QuestionResponse",
        "QuestionCancelledEvent",
        "ErrorResponse",
    }
    evidence = next(form for form in forms if "discriminator" in form)
    assert evidence["discriminator"]["propertyName"] == "kind"
    assert len(evidence["oneOf"]) == 4
    assert set(schemas["QuestionAcceptedEvent"]["properties"]) == {
        "id",
        "conversationId",
        "askedAt",
    }
    assert set(schemas["AnswerTextEvent"]["properties"]) == {"delta"}
    assert schemas["AnswerTextRollbackEvent"]["properties"] == {}
    assert set(schemas["QuestionCancelledEvent"]["properties"]) == {"id"}
    # The stream's header also carries FastAPI's no-cache.
    header = success["headers"]["Cache-Control"]
    assert header["schema"] == {"type": "string"}
    assert "no-store" in header["description"]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/QuestionRequest"
    }
    for code, response in operation["responses"].items():
        if code != "200":
            assert set(response["content"]) == {"application/json"}, code


def test_the_answer_stop_documents_its_two_success_responses(
    openapi_document: dict[str, Any],
) -> None:
    """TC-13, AC-9112: 200 with the question and answer, or 204 without a
    body; no request body and no new error code."""
    operation = openapi_document["paths"]["/api/v1/agent/questions/{question_id}/stop"][
        "post"
    ]
    responses = operation["responses"]

    assert "requestBody" not in operation
    assert responses["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/QuestionResponse"
    }
    assert "content" not in responses["204"]
    # 503 is the login session store's, which every Bearer operation has (#537).
    assert set(responses) == {"200", "204", "401", "404", "405", "422", "500", "503"}
    [parameter] = operation["parameters"]
    assert parameter["name"] == "question_id"
    assert parameter["schema"]["format"] == "uuid"


def test_every_operation_that_uses_the_login_session_documents_its_503(
    openapi_document: dict[str, Any],
) -> None:
    """#537 AC-9: Bearer operations, token, refresh, and the callback answer
    503 `AUTH_SESSION_UNAVAILABLE` with `Retry-After: 1`; the login start
    does not use the store."""
    paths = openapi_document["paths"]
    unauthenticated = {
        ("get", "/api/v1/auth/kakao/callback"),
        ("post", "/api/v1/auth/token"),
        ("post", "/api/v1/auth/refresh"),
    }
    for path, method, operation in _iter_operations(openapi_document):
        if (method, path) == ("get", "/api/v1/auth/kakao/login"):
            assert "503" not in operation["responses"]
            continue
        assert "security" in operation or (method, path) in unauthenticated
        response = operation["responses"]["503"]
        assert (
            "AUTH_SESSION_UNAVAILABLE"
            in (response["content"]["application/json"]["examples"])
        ), (method, path)
        assert response["headers"]["Retry-After"]["schema"] == {
            "type": "string",
            "const": "1",
        }
    assert paths["/api/v1/auth/refresh"]["post"]["operationId"] == "authRefresh"
    assert "security" not in paths["/api/v1/auth/refresh"]["post"]
    refresh_errors = paths["/api/v1/auth/refresh"]["post"]["responses"]["401"]
    assert set(refresh_errors["content"]["application/json"]["examples"]) == {
        "AUTH_INVALID_REFRESH_TOKEN"
    }
    logout = paths["/api/v1/auth/logout"]["post"]
    assert logout["operationId"] == "authLogout"
    assert "content" not in logout["responses"]["204"]
    token = paths["/api/v1/auth/token"]["post"]["responses"]["200"]
    response_schema = token["content"]["application/json"]["schema"]["$ref"]
    token_schema = openapi_document["components"]["schemas"][
        response_schema.rsplit("/", 1)[1]
    ]
    assert "refreshToken" in token_schema["required"]


def test_openapi_documents_the_outage_exception_to_the_24_hour_window(
    openapi_document: dict[str, Any],
) -> None:
    paths = openapi_document["paths"]
    batches = paths["/api/v1/activities/batches"]["post"]
    legacy = paths["/api/v1/activities/batches/legacy"]["post"]
    start = paths["/api/v1/focus-sessions"]["post"]
    started_at = openapi_document["components"]["schemas"]["FocusSessionCreateRequest"][
        "properties"
    ]["startedAt"]
    outside_window = batches["responses"]["422"]["content"]["application/json"][
        "examples"
    ]["ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW"]
    for text in (batches, legacy, outside_window, start, started_at):
        description = text["description"]
        assert "장애 기간으로 설정한 구간에" in description
        assert "24시간이 지나도 받습니다" in description
    unavailable = batches["responses"]["503"]["content"]["application/json"][
        "examples"
    ]["ACTIVITY_DELIVERY_UNAVAILABLE"]
    for text in (batches, unavailable):
        description = text["description"]
        assert "Kafka가 응답하지 않는 동안" in description
        assert "503" in description
    assert "OUTAGE_" not in json.dumps(openapi_document)
