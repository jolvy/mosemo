"""AC-9307: the command examples of ``docs/agent-answer-eval.md`` parse with
the argument parsers of the three scripts."""

import re
import shlex
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[3]
GUIDE = ROOT / "docs" / "agent-answer-eval.md"
SCRIPTS = {
    "scripts/agent_eval_seed.py": "agent_eval_seed",
    "scripts/agent_eval_run.py": "agent_eval_run",
    "scripts/agent_eval_score.py": "agent_eval_score",
}
EXPECTED = {
    ("scripts/agent_eval_seed.py", None),
    ("scripts/agent_eval_run.py", "check"),
    ("scripts/agent_eval_run.py", "run"),
    ("scripts/agent_eval_score.py", "judge"),
    ("scripts/agent_eval_score.py", "export-sample"),
    ("scripts/agent_eval_score.py", "import"),
    ("scripts/agent_eval_score.py", "report"),
}


def examples() -> list[tuple[str, list[str]]]:
    """Each ``sh`` block command that runs a script: the script and its argv."""
    text = GUIDE.read_text(encoding="utf-8")
    found = []
    for block in re.findall(r"^```sh\n(.*?)^```", text, re.MULTILINE | re.DOTALL):
        for command in block.replace("\\\n", " ").splitlines():
            words = shlex.split(command)
            scripts = [i for i, word in enumerate(words) if word in SCRIPTS]
            if scripts:
                found.append((words[scripts[0]], words[scripts[0] + 1 :]))
    return found


def test_every_command_has_an_example() -> None:
    commands = {
        (script, None if script.endswith("seed.py") else argv[0])
        for script, argv in examples()
    }

    assert commands == EXPECTED


@pytest.mark.parametrize(
    ("script", "argv"), examples(), ids=lambda value: str(value)[:60]
)
def test_the_example_parses(
    request: pytest.FixtureRequest, script: str, argv: list[str]
) -> None:
    module: ModuleType = request.getfixturevalue(SCRIPTS[script])

    module._parser().parse_args(argv)
