"""make py-unit installs only the test tools, so the canary can run it on a prerelease Python."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[3]
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
CANARY = (ROOT / ".github" / "workflows" / "canary.yml").read_text(encoding="utf-8")


def target(name: str) -> str:
    """Return the recipe of one Makefile target."""
    match = re.search(rf"^{re.escape(name)}:.*\n((?:\t.*\n)*)", MAKEFILE, re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def test_make_py_unit_installs_only_the_test_group() -> None:
    # uv's default group, dev, adds the lint tools. twine, one of them, needs
    # cffi on Linux, which did not build on Python 3.16.0a2 (issue #166).
    recipe = target("py-unit")
    assert "\t$(UV_RUN) --no-default-groups --group test coverage run -m pytest " in recipe
    assert recipe.count("$(UV_RUN)") == 1


def test_the_canary_tests_the_next_python_with_make_py_unit() -> None:
    assert '- run: make py-unit PYTHON="$PYTHON"' in CANARY
