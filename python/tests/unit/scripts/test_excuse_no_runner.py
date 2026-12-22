from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from excuse_no_runner import (
    Decision,
    decide,
    main,
    own_prefix,
    parse_jobs,
    parse_skips,
    render,
    summary,
)

WORKFLOWS = Path(__file__).parents[4] / ".github" / "workflows"
CI = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")

# Shaped like GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{n}/jobs
# returned them for CI run 50831793798, trimmed to the fields the script reads.
NO_RUNNER: dict[str, Any] = {
    "id": 156880790971,
    "run_attempt": 1,
    "status": "completed",
    "conclusion": "cancelled",
    "started_at": "2026-12-21T15:16:27Z",
    "completed_at": "2026-12-21T15:39:35Z",
    "name": "py-unit (macos-latest, 3.9)",
    "steps": [],
    "labels": ["macos-latest"],
    "runner_id": 0,
    "runner_name": "",
    "runner_group_name": "",
}
STEPS = [
    {"name": "Set up job", "status": "completed", "conclusion": "success", "number": 1},
    {"name": "Run make py-unit", "status": "completed", "conclusion": "failure", "number": 2},
    {"name": "Complete job", "status": "completed", "conclusion": "success", "number": 3},
]


def leg(name: str, conclusion: str = "success", **changes: object) -> dict[str, Any]:
    """A job that ran on a runner; a macOS one if its name says so."""
    system = re.search(r"\((\w+-latest)", name)
    job = {
        **NO_RUNNER,
        "name": name,
        "conclusion": conclusion,
        "labels": [system.group(1) if system else "ubuntu-latest"],
        "runner_id": 1000029161,
        "runner_name": "GitHub Actions 1000029161",
        "runner_group_name": "GitHub Actions",
        "steps": [dict(step, conclusion="success") for step in STEPS],
    }
    job.update(changes)
    return job


def no_runner(name: str) -> dict[str, Any]:
    """A job GitHub cancelled before any runner took it."""
    system = re.search(r"\((\w+-latest)", name)
    return {**NO_RUNNER, "name": name, "labels": [system.group(1) if system else "ubuntu-latest"]}


def needs(**results: str) -> dict[str, Any]:
    """The needs context, with job ids spelled with dashes."""
    return {key.replace("_", "-"): {"result": res, "outputs": {}} for key, res in results.items()}


GATE = leg("ci-gate", "success", status="in_progress")
PY_UNIT = [
    leg("py-unit (ubuntu-latest, 3.9)"),
    leg("py-unit (windows-latest, 3.9)"),
    leg("py-unit (macos-latest, 3.15)"),
]
RUST = [leg("rust (ubuntu-latest, stable)"), leg("rust (windows-latest, msrv)")]


def results(decision: Decision) -> dict[str, str]:
    return {key: entry["result"] for key, entry in decision.needs.items()}


def test_a_macos_leg_that_never_started_is_excused() -> None:
    jobs = [GATE, leg("changes"), *PY_UNIT, no_runner("py-unit (macos-latest, 3.9)")]
    decision = decide(needs(changes="success", py_unit="abandoned"), [], jobs, "ci-gate")
    assert results(decision) == {"changes": "success", "py-unit": "skipped"}
    assert decision.allowed_skips == ["py-unit"]
    assert decision.excused == ["py-unit (macos-latest, 3.9)"]


def test_the_failures_seen_on_main_are_excused() -> None:
    # CI run 50831793798: two py-unit and one rust leg on macOS got no runner.
    jobs = [
        GATE,
        leg("py-unit (ubuntu-latest, 3.9)"),
        no_runner("py-unit (macos-latest, 3.9)"),
        no_runner("py-unit (macos-latest, 3.15)"),
        *RUST,
        leg("rust (macos-latest, stable)"),
        no_runner("rust (macos-latest, msrv)"),
        leg("coverage"),
    ]
    given = needs(py_unit="abandoned", rust="abandoned", coverage="success", pr_size="skipped")
    decision = decide(given, ["pr-size"], jobs, "ci-gate")
    assert results(decision) == {
        "py-unit": "skipped",
        "rust": "skipped",
        "coverage": "success",
        "pr-size": "skipped",
    }
    assert decision.allowed_skips == ["pr-size", "py-unit", "rust"]
    assert decision.excused == [
        "py-unit (macos-latest, 3.9)",
        "py-unit (macos-latest, 3.15)",
        "rust (macos-latest, msrv)",
    ]


def test_a_macos_leg_that_started_and_failed_is_not_excused() -> None:
    failed = leg("py-unit (macos-latest, 3.9)", "failure", steps=STEPS)
    decision = decide(needs(py_unit="failure"), [], [GATE, *PY_UNIT, failed], "ci-gate")
    assert results(decision) == {"py-unit": "failure"}
    assert decision.allowed_skips == []
    assert decision.excused == []
    note = "py-unit (macos-latest, 3.9): failure, runner GitHub Actions 1000029161, 3 steps"
    assert decision.notes == [f"py-unit is failure: {note}"]


def test_a_macos_leg_cancelled_after_steps_ran_is_not_excused() -> None:
    # A timeout: a runner took the job and steps ran, then it was cancelled.
    timed_out = leg("rust (macos-latest, stable)", "cancelled", steps=STEPS[:2])
    decision = decide(needs(rust="cancelled"), [], [GATE, *RUST, timed_out], "ci-gate")
    assert results(decision) == {"rust": "cancelled"}
    assert decision.excused == []


def test_a_macos_leg_cancelled_on_a_runner_before_any_step_is_not_excused() -> None:
    cancelled = leg("rust (macos-latest, stable)", "cancelled", steps=[])
    decision = decide(needs(rust="cancelled"), [], [GATE, *RUST, cancelled], "ci-gate")
    assert results(decision) == {"rust": "cancelled"}


def test_a_macos_leg_with_only_skipped_steps_and_no_runner_is_excused() -> None:
    skipped = no_runner("rust (macos-latest, msrv)")
    skipped["steps"] = [dict(STEPS[0], conclusion="skipped"), dict(STEPS[1], conclusion=None)]
    decision = decide(needs(rust="abandoned"), [], [GATE, *RUST, skipped], "ci-gate")
    assert results(decision) == {"rust": "skipped"}


def test_a_linux_leg_that_never_started_is_not_excused() -> None:
    linux = no_runner("py-unit (ubuntu-latest, 3.15)")
    decision = decide(needs(py_unit="abandoned"), [], [GATE, *PY_UNIT, linux], "ci-gate")
    # The gate action knows no "abandoned", and crashed on it: pass it on as a failure.
    assert results(decision) == {"py-unit": "failure"}
    assert decision.excused == []
    assert decision.notes[-1] == "py-unit: passing 'abandoned' on to the gate as 'failure'"


def test_a_windows_leg_that_never_started_is_not_excused() -> None:
    windows = no_runner("rust (windows-latest, stable)")
    decision = decide(needs(rust="abandoned"), [], [GATE, *RUST, windows], "ci-gate")
    assert results(decision) == {"rust": "failure"}


def test_mixed_legs_are_not_excused_when_any_failure_is_real() -> None:
    jobs = [
        GATE,
        *PY_UNIT,
        no_runner("py-unit (macos-latest, 3.9)"),
        leg("py-unit (windows-latest, 3.15)", "failure", steps=STEPS),
        *RUST,
        no_runner("rust (macos-latest, msrv)"),
    ]
    decision = decide(needs(py_unit="failure", rust="abandoned"), [], jobs, "ci-gate")
    assert results(decision) == {"py-unit": "failure", "rust": "skipped"}
    assert decision.allowed_skips == ["rust"]
    assert decision.excused == ["rust (macos-latest, msrv)"]


def test_a_job_whose_legs_are_not_found_is_not_excused() -> None:
    decision = decide(needs(docs="failure"), [], [GATE, *PY_UNIT], "ci-gate")
    assert results(decision) == {"docs": "failure"}
    assert decision.notes == []


def test_a_job_named_like_another_is_not_mixed_up() -> None:
    # py-unit's legs are not py-unit-extra's, nor the other way round.
    jobs = [GATE, leg("py-unit-extra (ubuntu-latest, 3.9)", "failure"), *PY_UNIT]
    jobs.append(no_runner("py-unit (macos-latest, 3.9)"))
    decision = decide(needs(py_unit="abandoned"), [], jobs, "ci-gate")
    assert results(decision) == {"py-unit": "skipped"}


def test_a_called_workflow_reads_only_its_own_jobs() -> None:
    # nightly.yml and release.yml call ci.yml: its jobs are named "ci / ...".
    called = [{**job, "name": f"ci / {job['name']}"} for job in [*PY_UNIT, GATE]]
    caller = leg("py-unit (macos-latest, 3.9)", "failure", steps=STEPS)
    jobs = [*called, no_runner("ci / py-unit (macos-latest, 3.9)"), caller]
    decision = decide(needs(py_unit="abandoned"), [], jobs, "ci-gate")
    assert results(decision) == {"py-unit": "skipped"}
    assert decision.excused == ["ci / py-unit (macos-latest, 3.9)"]


def test_nothing_is_excused_when_the_gate_cannot_find_itself() -> None:
    jobs = [*PY_UNIT, no_runner("py-unit (macos-latest, 3.9)")]
    decision = decide(needs(py_unit="abandoned"), [], jobs, "ci-gate")
    assert results(decision) == {"py-unit": "failure"}
    assert decision.notes[0] == "found no single job named 'ci-gate': excusing nothing"


def test_own_prefix() -> None:
    assert own_prefix([GATE], "ci-gate") == ""
    assert own_prefix([{"name": "test / ci-gate"}], "ci-gate") == "test / "
    assert own_prefix([GATE, {"name": "ci / ci-gate"}], "ci-gate") is None
    assert own_prefix([{"name": "not-ci-gate"}], "ci-gate") is None


def test_parse_jobs_reads_compact_and_indented_objects() -> None:
    text = '{"name": "a"}\n{"name": "b"}\n{\n  "name": "c"\n}\n\n'
    assert [job["name"] for job in parse_jobs(text)] == ["a", "b", "c"]
    assert parse_jobs("") == []
    with pytest.raises(TypeError, match="expected a job object"):
        parse_jobs("[1]")


def test_parse_skips_reads_commas_and_json() -> None:
    assert parse_skips("") == []
    assert parse_skips("pr-size, docs,") == ["pr-size", "docs"]
    assert parse_skips('["pr-size", ""]') == ["pr-size"]
    with pytest.raises(TypeError, match="list of job names"):
        parse_skips("[1]")


def test_render_writes_one_line_per_output() -> None:
    entry = {"result": "success", "outputs": {"x": "1\n2"}}
    decision = Decision(needs={"a": entry}, allowed_skips=["b", "c"])
    text = render(decision)
    assert text.splitlines() == [
        'jobs={"a":{"result":"success","outputs":{"x":"1\\n2"}}}',
        "allowed-skips=b,c",
    ]


def test_summary_names_each_excused_leg() -> None:
    assert summary(Decision(needs={}, allowed_skips=[])) == ""
    text = summary(Decision(needs={}, allowed_skips=[], excused=["rust (macos-latest, msrv)"]))
    assert "- rust (macos-latest, msrv)\n" in text


def test_main_writes_outputs_summary_and_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = tmp_path / "jobs.json"
    jobs.write_text(
        "\n".join(json.dumps(job) for job in [GATE, *RUST, no_runner("rust (macos-latest, msrv)")]),
        encoding="utf-8",
    )
    output = tmp_path / "output"
    step_summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    given = json.dumps(needs(lint="success", rust="abandoned"))
    assert main(["--needs", given, "--allowed-skips", "pr-size", "--jobs", str(jobs)]) == 0
    written = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert json.loads(written["jobs"])["rust"] == {"result": "skipped", "outputs": {}}
    assert written["allowed-skips"] == "pr-size,rust"
    assert "- rust (macos-latest, msrv)" in step_summary.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "::warning title=No macOS runner::rust (macos-latest, msrv) never started" in out


def test_main_without_github_files_prints_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps(GATE), encoding="utf-8")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert main(["--needs", json.dumps(needs(lint="success")), "--jobs", str(jobs)]) == 0
    assert capsys.readouterr().out.endswith("allowed-skips=\n")


def test_main_refuses_needs_that_are_not_an_object(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs.json"
    jobs.write_text("", encoding="utf-8")
    with pytest.raises(TypeError, match="JSON object"):
        main(["--needs", "[]", "--jobs", str(jobs)])


def gate_needs() -> list[str]:
    match = re.search(r"^  ci-gate:\n(?:    .*\n)*?    needs: \[(.*)\]$", CI, re.MULTILINE)
    assert match is not None
    return match.group(1).split(", ")


def test_every_gated_job_is_named_after_its_id() -> None:
    # The script finds a job's legs by name: "<id>" or "<id> (...)".
    for key in gate_needs():
        match = re.search(rf"^  {re.escape(key)}:\n    name: (.*)$", CI, re.MULTILINE)
        assert match is not None, key
        assert match.group(1) == key or match.group(1).startswith(f"{key} ("), key


def test_the_gate_excuses_before_deciding() -> None:
    gate = CI[CI.index("\n  ci-gate:\n") :]
    assert "      actions: read" in gate
    assert "python3 scripts/excuse_no_runner.py" in gate
    assert "jobs: ${{ steps.excuse.outputs.jobs || toJSON(needs) }}" in gate


@pytest.mark.parametrize("workflow", ["nightly.yml", "release.yml"])
def test_the_callers_of_ci_let_the_gate_list_the_jobs(workflow: str) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    call = text.index("uses: ./.github/workflows/ci.yml")
    start = [match.start() for match in re.finditer(r"^  [a-z-]+:$", text[:call], re.MULTILINE)]
    assert start
    assert "\n      actions: read" in text[start[-1] : call]
