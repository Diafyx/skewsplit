"""The py-unit job tests every Python on Linux and Windows, and the oldest and newest on macOS."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def job(text: str, name: str) -> str:
    """Return the text of one job of a workflow."""
    match = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\n)*)", text, re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def version(text: str) -> tuple[int, ...]:
    """Turn "3.10" into (3, 10), so versions sort as numbers."""
    return tuple(int(part) for part in text.split("."))


def legs(text: str) -> dict[str, set[str]]:
    """The Python versions that each operating system of the py-unit matrix tests."""
    body = job(text, "py-unit")
    systems = re.search(r"^        os: \[(.*)\]$", body, re.MULTILINE)
    pythons = re.search(r"^        python: \[(.*)\]$", body, re.MULTILINE)
    assert systems is not None
    assert pythons is not None
    every = set(re.findall(r'"([0-9.]+)"', pythons.group(1)))
    found = {name.strip(): set(every) for name in systems.group(1).split(",")}
    for name, python in re.findall(
        r'^          - \{ os: ([a-z0-9-]+), python: "([0-9.]+)" \}$', body, re.MULTILINE
    ):
        found[name].remove(python)
    return found


def test_linux_and_windows_test_every_python() -> None:
    found = legs(CI)
    assert found["ubuntu-latest"] == found["windows-latest"]
    assert len(found["ubuntu-latest"]) >= 2


def test_macos_tests_the_oldest_and_the_newest_python_only() -> None:
    found = legs(CI)
    every = sorted(found["ubuntu-latest"], key=version)
    assert found["macos-latest"] == {every[0], every[-1]}


def test_every_exclude_entry_is_read() -> None:
    # An entry in another form would be skipped by legs() and pass unseen.
    body = job(CI, "py-unit")
    entries = re.findall(r"^          - .*$", body, re.MULTILINE)
    read = re.findall(r'^          - \{ os: [a-z0-9-]+, python: "[0-9.]+" \}$', body, re.MULTILINE)
    assert entries
    assert entries == read


def test_a_new_python_without_a_macos_exclude_fails() -> None:
    newer = CI.replace('"3.14", "3.15"]', '"3.14", "3.15", "3.16"]', 1)
    assert newer != CI
    found = legs(newer)
    every = sorted(found["ubuntu-latest"], key=version)
    assert found["macos-latest"] != {every[0], every[-1]}


def test_an_exclude_of_an_unknown_python_fails() -> None:
    broken = CI.replace('python: "3.10" }', 'python: "3.8" }', 1)
    assert broken != CI
    with pytest.raises(KeyError):
        legs(broken)
