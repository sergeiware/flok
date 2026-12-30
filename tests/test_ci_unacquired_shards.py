"""A macOS shard that never got a hosted runner runs once more before the required check judges."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import unacquired_shards

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"
SUPERSEDED = "Canceling since a higher priority waiting request for CI (macOS)-pr-7 exists"


def job(number: int, conclusion: str, **extra: Any) -> dict[str, Any]:
    name = f"test-macos (shard {number}/5)"
    return {"id": number, "name": name, "conclusion": conclusion, "runner_id": 0, "steps": [], **extra}


def output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: list[dict], notes: dict[int, str]) -> str:
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    answers: dict[str, Any] = {"actions/runs/42/attempts/1/jobs?per_page=100": {"jobs": jobs}}
    answers |= {f"check-runs/{number}/annotations": [{"message": text}] for number, text in notes.items()}
    target = tmp_path / "output"
    assert unacquired_shards.main(["-c", "test-macos", "-g", str(target)], fetch=answers.__getitem__) == 0
    return target.read_text(encoding="utf-8")


def test_given_shards_without_a_runner_when_looked_up_then_exactly_those_run_again(tmp_path, monkeypatch):
    passed = [job(4, "success", runner_id=9, steps=[{}]), {"id": 90, "name": "plan", "conclusion": "success"}]
    waiting = [job(5, "cancelled"), job(1, "cancelled")]

    assert output(tmp_path, monkeypatch, passed + waiting, {1: NO_RUNNER, 5: NO_RUNNER}) == 'shards=["1/5", "5/5"]\n'


@pytest.mark.parametrize(
    "other",
    [
        job(2, "failure", runner_id=9, steps=[{}]),
        job(2, "cancelled", runner_id=9, steps=[{}]),
        job(2, "timed_out", runner_id=9, steps=[{}]),
        job(2, "cancelled"),
    ],
    ids=["test-failure", "stopped-while-running", "timed-out", "superseded-run"],
)
def test_given_a_shard_that_failed_for_another_reason_when_looked_up_then_nothing_runs_again(
    tmp_path, monkeypatch, other
):
    notes = {1: NO_RUNNER, 2: SUPERSEDED}

    assert output(tmp_path, monkeypatch, [job(1, "cancelled"), other], notes) == "shards=\n"


def test_given_the_macos_workflow_when_read_then_the_second_round_repeats_the_shard_steps_and_is_what_gets_judged():
    jobs = yaml.safe_load((WORKFLOWS / "ci-macos.yml").read_text(encoding="utf-8"))["jobs"]
    second, judge = jobs["test-macos-second-round"], jobs["test-macos"]["steps"][-3]["run"]

    assert second["steps"] == jobs["test-macos-shard"]["steps"]
    assert second["timeout-minutes"] == jobs["test-macos-shard"]["timeout-minutes"]
    assert second["if"] == "always() && needs.unacquired-shards.outputs.shards != ''"
    assert (
        '-s "${{ needs.unacquired-shards.outputs.shards && needs.test-macos-second-round.result'
        ' || needs.test-macos-shard.result }}"'
    ) in judge


def test_given_a_closed_pull_request_when_its_workflow_runs_then_it_takes_over_the_group_of_every_ci_workflow():
    closed = yaml.safe_load((WORKFLOWS / "ci-cancel-closed.yml").read_text(encoding="utf-8"))
    ci = ["ci.yml", "ci-windows.yml", "ci-macos.yml"]
    names = [yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["name"] for name in ci]
    cancel = closed["jobs"]["cancel"]

    assert closed[True] == {"pull_request": {"types": ["closed"]}}
    assert cancel["strategy"]["matrix"]["workflow"] == names
    assert cancel["concurrency"] == {
        "group": "${{ matrix.workflow }}-pr-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
