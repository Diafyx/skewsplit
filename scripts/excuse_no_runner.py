"""Excuse the macOS jobs that GitHub never started, before ci-gate decides.

Usage: python scripts/excuse_no_runner.py --needs JSON --allowed-skips SKIPS --jobs FILE
       [--gate NAME]

GitHub often has no macOS runner free. Such a job waits in the queue, then
ends ``cancelled`` without running a step, and the ``needs`` context reports
its whole matrix job as ``abandoned``. ci-gate would fail though no test did.

``--needs`` is ``toJSON(needs)`` of the gate job, ``--allowed-skips`` the
skips it already accepts (a comma-separated list), and ``--jobs`` a file with
the jobs of this run attempt from the GitHub API, as JSON objects one after
another (``gh api --paginate ... --jq '.jobs[]'``). ``--gate`` is the gate's
own job name, which tells the jobs of this workflow from those of a calling
one: in a called workflow every name starts with ``<caller> / ``.

A matrix job that did not succeed is counted as skipped, and added to the
allowed skips, only if each of its legs either succeeded or is a macOS leg
that never started: it ended ``cancelled``, no runner took it, and no step
ran. A leg that started and then failed, or was cancelled after a step ran (a
timeout, say), still fails the gate, and so does any leg on Linux or Windows.
Each excused leg is reported as a warning.

Any other result the gate's action does not know, such as ``abandoned``, is
passed on as ``failure``. Writes ``jobs=<JSON>`` and ``allowed-skips=<jobs>``
to the file in ``$GITHUB_OUTPUT`` (or to stdout), and a note on the excused
legs to ``$GITHUB_STEP_SUMMARY`` when it is set.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The results that re-actors/alls-green knows.
KNOWN_RESULTS = frozenset({"success", "failure", "cancelled", "skipped"})
SEPARATOR = " / "


@dataclass
class Decision:
    """What the gate should see, and why."""

    needs: dict[str, Any]
    allowed_skips: list[str]
    excused: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_jobs(text: str) -> list[dict[str, Any]]:
    """Read JSON objects written one after another, as ``gh api --jq`` prints them."""
    decoder = json.JSONDecoder()
    jobs: list[dict[str, Any]] = []
    index = 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index == len(text):
            return jobs
        value, index = decoder.raw_decode(text, index)
        if not isinstance(value, dict):
            msg = f"expected a job object, got {value!r}"
            raise TypeError(msg)
        jobs.append(value)


def parse_skips(text: str) -> list[str]:
    """Read a comma-separated list, or a JSON list, as re-actors/alls-green does."""
    stripped = text.strip()
    if stripped.startswith("["):
        value = json.loads(stripped)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            msg = f"--allowed-skips must be a list of job names, got {text!r}"
            raise TypeError(msg)
        return [item for item in value if item]
    return [item.strip() for item in stripped.split(",") if item.strip()]


def own_prefix(jobs: list[dict[str, Any]], gate: str) -> str | None:
    """Return what the names of this workflow's jobs start with, or None if unclear."""
    found = {
        str(job.get("name", ""))
        for job in jobs
        if job.get("name") == gate or str(job.get("name", "")).endswith(SEPARATOR + gate)
    }
    if len(found) != 1:
        return None
    return found.pop()[: -len(gate)]


def legs_of(key: str, jobs: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """Return the jobs of one ``needs`` entry: ``<key>``, or its legs ``<key> (...)``."""
    legs = []
    for job in jobs:
        name = str(job.get("name", ""))
        if not name.startswith(prefix):
            continue
        own = name[len(prefix) :]
        if own == key or own.startswith(key + " ("):
            legs.append(job)
    return legs


def is_macos(job: dict[str, Any]) -> bool:
    """Whether the job asked for a macOS runner."""
    return any("macos" in str(label).lower() for label in job.get("labels") or [])


def never_started(job: dict[str, Any]) -> bool:
    """Whether GitHub cancelled the job before any runner took it or any step ran."""
    steps = job.get("steps") or []
    ran = [step for step in steps if step.get("conclusion") not in {None, "skipped"}]
    return job.get("conclusion") == "cancelled" and not job.get("runner_name") and not ran


def describe(job: dict[str, Any]) -> str:
    """One line on a leg that did not succeed."""
    steps = len(job.get("steps") or [])
    runner = job.get("runner_name") or "none"
    return (
        f"{job.get('name')}: {job.get('conclusion') or job.get('status')}, "
        f"runner {runner}, {steps} steps"
    )


def decide(
    needs: dict[str, Any], allowed_skips: list[str], jobs: list[dict[str, Any]], gate: str
) -> Decision:
    """Excuse the macOS legs that never started, and pass on only results the gate knows."""
    decision = Decision(needs={}, allowed_skips=list(allowed_skips))
    prefix = own_prefix(jobs, gate)
    if prefix is None:
        decision.notes.append(f"found no single job named {gate!r}: excusing nothing")
    for key, entry in needs.items():
        result = entry.get("result")
        updated = dict(entry)
        decision.needs[key] = updated
        if result in {"success", "skipped"}:
            continue
        legs = [] if prefix is None else legs_of(key, jobs, prefix)
        failed = [leg for leg in legs if leg.get("conclusion") != "success"]
        decision.notes += [f"{key} is {result}: {describe(leg)}" for leg in failed]
        excusable = [leg for leg in failed if is_macos(leg) and never_started(leg)]
        if failed and excusable == failed:
            updated["result"] = "skipped"
            if key not in decision.allowed_skips:
                decision.allowed_skips.append(key)
            decision.excused += [str(leg.get("name")) for leg in excusable]
        elif result not in KNOWN_RESULTS:
            updated["result"] = "failure"
            decision.notes.append(f"{key}: passing {result!r} on to the gate as 'failure'")
    return decision


def render(decision: Decision) -> str:
    """Format the decision as GitHub Actions step outputs."""
    jobs = json.dumps(decision.needs, separators=(",", ":"))
    return f"jobs={jobs}\nallowed-skips={','.join(decision.allowed_skips)}\n"


def summary(decision: Decision) -> str:
    """Markdown for the job summary, naming each excused leg."""
    if not decision.excused:
        return ""
    lines = [
        "### macOS jobs excused: GitHub found no runner for them",
        "",
        "These never started, so ci-gate counts their jobs as skipped:",
        "",
    ]
    lines += [f"- {name}" for name in decision.excused]
    return "\n".join(lines) + "\n"


def _append(variable: str, text: str) -> None:
    path = os.environ.get(variable)
    if path and text:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments, decide, and write the outputs."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--needs", required=True, help="toJSON(needs) of the gate job")
    parser.add_argument("--allowed-skips", default="", help="the skips the gate accepts")
    parser.add_argument("--jobs", required=True, type=Path, help="this run attempt's jobs")
    parser.add_argument("--gate", default="ci-gate", help="the gate's own job name")
    args = parser.parse_args(argv)
    needs = json.loads(args.needs)
    if not isinstance(needs, dict):
        msg = f"--needs must be a JSON object, got {args.needs!r}"
        raise TypeError(msg)
    jobs = parse_jobs(args.jobs.read_text(encoding="utf-8"))
    decision = decide(needs, parse_skips(args.allowed_skips), jobs, args.gate)
    for note in decision.notes:
        print(note)
    for name in decision.excused:
        print(f"::warning title=No macOS runner::{name} never started: GitHub found no runner")
    text = render(decision)
    _append("GITHUB_OUTPUT", text)
    _append("GITHUB_STEP_SUMMARY", summary(decision))
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
