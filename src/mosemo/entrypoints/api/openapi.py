from collections.abc import Iterable, Iterator, Mapping
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.agent.public import AgentErrorCode
from mosemo.analytics import bootstrap as analytics_bootstrap
from mosemo.analytics.public import AnalyticsErrorCode
from mosemo.entrypoints.api.exception_handlers import is_no_store_path
from mosemo.entrypoints.api.middleware import is_batch_body_request
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.identity.public import IdentityErrorCode
from mosemo.labeling import bootstrap as labeling_bootstrap
from mosemo.labeling.public import LabelingErrorCode
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.labels.public import LabelErrorCode
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.observation.public import ObservationErrorCode
from mosemo.shared.error_docs import ERROR_DOCS as COMMON_ERROR_DOCS
from mosemo.shared.errors import ApiErrorCode, CommonErrorCode
from mosemo.shared.openapi import ErrorDocs, error_example

# Every public error code enum and the ERROR_DOCS that documents it.
REGISTERED_ERROR_DOCS: Mapping[type[ApiErrorCode], Mapping[ApiErrorCode, ErrorDocs]] = {
    CommonErrorCode: COMMON_ERROR_DOCS,
    IdentityErrorCode: identity_bootstrap.ERROR_DOCS,
    LabelErrorCode: labels_bootstrap.ERROR_DOCS,
    ObservationErrorCode: observation_bootstrap.ERROR_DOCS,
    LabelingErrorCode: labeling_bootstrap.ERROR_DOCS,
    AnalyticsErrorCode: analytics_bootstrap.ERROR_DOCS,
    AgentErrorCode: agent_bootstrap.ERROR_DOCS,
}

_ERROR_RESPONSE_REF = "#/components/schemas/ErrorResponse"
_VALIDATION_ERROR_REF = "#/components/schemas/HTTPValidationError"
_EVENT_STREAM = "text/event-stream"
_FIRST_ERROR_STATUS = 400


def merge_error_docs(
    registered: Iterable[Mapping[ApiErrorCode, ErrorDocs]],
) -> dict[str, tuple[ApiErrorCode, ErrorDocs]]:
    merged: dict[str, tuple[ApiErrorCode, ErrorDocs]] = {}
    for error_docs in registered:
        for code, docs in error_docs.items():
            if code.status in merged:
                raise ValueError(f"duplicate error status in ERROR_DOCS: {code.status}")
            merged[code.status] = (code, docs)
    return merged


def _operations(schema: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for path_item in schema["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict):
                yield operation


def _json_content(response: Any) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {}
    return response.get("content", {}).get("application/json", {})


def _documented_examples(
    examples: Mapping[str, Any],
    docs_by_status: Mapping[str, tuple[ApiErrorCode, ErrorDocs]],
) -> dict[str, dict[str, Any]]:
    documented: dict[str, dict[str, Any]] = {}
    for status in examples:
        if status not in docs_by_status:
            raise ValueError(f"no ERROR_DOCS registered for error status: {status}")
        code, docs = docs_by_status[status]
        documented[status] = {
            "summary": docs.summary,
            "description": docs.description,
            "value": error_example(code, docs.example_details),
        }
    return documented


def fill_error_examples(
    schema: dict[str, Any],
    docs_by_status: Mapping[str, tuple[ApiErrorCode, ErrorDocs]],
) -> None:
    for operation in _operations(schema):
        for response in operation.get("responses", {}).values():
            content = _json_content(response)
            if content.get("schema", {}).get("$ref") != _ERROR_RESPONSE_REF:
                continue
            content["examples"] = _documented_examples(
                content.get("examples", {}), docs_by_status
            )


def _document_stream_errors_as_json(schema: dict[str, Any]) -> None:
    """FastAPI documents a response model in the route's media type; an
    event-stream route's error responses are JSON all the same."""
    for operation in _operations(schema):
        for status_code, response in operation.get("responses", {}).items():
            content = response.get("content", {})
            if int(status_code) < _FIRST_ERROR_STATUS or _EVENT_STREAM not in content:
                continue
            stream = content.pop(_EVENT_STREAM)
            content.setdefault("application/json", {}).update(stream)


def _remove_framework_validation_responses(schema: dict[str, Any]) -> None:
    for operation in _operations(schema):
        response = operation.get("responses", {}).get("422")
        if _json_content(response).get("schema", {}).get("$ref") == (
            _VALIDATION_ERROR_REF
        ):
            del operation["responses"]["422"]

    schemas = schema.get("components", {}).get("schemas", {})
    schemas.pop("HTTPValidationError", None)
    schemas.pop("ValidationError", None)


def _document_body_limit(schema: dict[str, Any]) -> None:
    """RequestBodyLimitMiddleware answers 413 to any operation that takes a
    body; the batches document their own 413."""
    too_large = CommonErrorCode.REQUEST_BODY_TOO_LARGE
    for path, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if (
                not isinstance(operation, dict)
                or "requestBody" not in operation
                or is_batch_body_request(method.upper(), path)
            ):
                continue
            operation["responses"][str(too_large.code)] = {
                "description": HTTPStatus(too_large.code).phrase,
                "content": {
                    "application/json": {
                        "schema": {"$ref": _ERROR_RESPONSE_REF},
                        "examples": {too_large.status: {}},
                    }
                },
            }
            operation["responses"] = dict(
                sorted(operation["responses"].items(), key=lambda item: int(item[0]))
            )


_NO_STORE_HEADER = {
    "description": "응답을 저장하지 않도록 no-store로 설정됩니다.",
    "schema": {"type": "string", "const": "no-store"},
}


def document_no_store(schema: dict[str, Any]) -> None:
    """Every response of a no-store path, errors too, documents the header
    that the routes and the exception handlers set, unless the route
    documents its own."""
    for path, path_item in schema["paths"].items():
        if not is_no_store_path(path):
            continue
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            for response in operation.get("responses", {}).values():
                headers = response.setdefault("headers", {})
                headers.setdefault("Cache-Control", _NO_STORE_HEADER)


_SESSION_UNAVAILABLE = IdentityErrorCode.AUTH_SESSION_UNAVAILABLE
_RETRY_AFTER_HEADER = {
    "description": "같은 요청을 재시도하기 전 대기할 초입니다.",
    "schema": {"type": "string", "const": "1"},
}


def document_session_unavailable(schema: dict[str, Any]) -> None:
    """Every Bearer operation answers 503 when its login session cannot be
    checked (ADR 0020); merged into an operation's own 503 if it has one."""
    for operation in _operations(schema):
        if "security" not in operation:
            continue
        response = operation["responses"].setdefault(
            "503",
            {
                "description": "Service Unavailable",
                "content": {
                    "application/json": {"schema": {"$ref": _ERROR_RESPONSE_REF}}
                },
            },
        )
        response.setdefault("headers", {}).setdefault(
            "Retry-After", _RETRY_AFTER_HEADER
        )
        examples = _json_content(response).setdefault("examples", {})
        examples[_SESSION_UNAVAILABLE.status] = {
            "value": error_example(_SESSION_UNAVAILABLE)
        }


def public_openapi(app: FastAPI) -> dict[str, Any]:
    if app.openapi_schema is not None:
        return app.openapi_schema

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    _document_stream_errors_as_json(schema)
    _remove_framework_validation_responses(schema)
    _document_body_limit(schema)
    document_session_unavailable(schema)
    fill_error_examples(schema, merge_error_docs(REGISTERED_ERROR_DOCS.values()))
    document_no_store(schema)
    app.openapi_schema = schema
    return schema
