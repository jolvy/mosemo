"""stop hook의 단위 테스트 마커 식과 Redis import 계약(#536 AC-7)."""

import tomllib
from pathlib import Path
from types import ModuleType

REPOSITORY = Path(__file__).resolve().parents[3]

CONTAINER_MARKERS = ("requires_db", "requires_kafka", "requires_redis")


def test_stop_gate_unit_tests_deselect_every_container_marker(
    stop_gate: ModuleType,
) -> None:
    expression = stop_gate.PYTEST[stop_gate.PYTEST.index("-m") + 1]

    assert expression == " and ".join(f"not {marker}" for marker in CONTAINER_MARKERS)


def test_bounded_contexts_are_forbidden_to_import_platform_redis() -> None:
    pyproject = tomllib.loads((REPOSITORY / "pyproject.toml").read_text("utf-8"))
    contracts = pyproject["tool"]["importlinter"]["contracts"]

    (contract,) = [
        contract
        for contract in contracts
        if contract.get("forbidden_modules") == ["mosemo.platform.redis"]
    ]
    assert contract["type"] == "forbidden"
    assert set(contract["source_modules"]) == {
        "mosemo.identity",
        "mosemo.labels",
        "mosemo.observation",
        "mosemo.labeling",
        "mosemo.analytics",
        "mosemo.agent",
        "mosemo.retention",
    }
    assert (
        "requires_redis: needs a real Redis"
        in (pyproject["tool"]["pytest"]["ini_options"]["markers"])
    )
