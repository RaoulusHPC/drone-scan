# SPDX-License-Identifier: AGPL-3.0-or-later
"""CI pipeline and SITL test gating (KAN-17)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
MAX_CI_MINUTES = 10  # AC 3


def load_workflow() -> dict[Any, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def all_steps(workflow: dict[Any, Any]) -> list[dict[str, Any]]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def test_ci_runs_on_every_push_and_pull_request() -> None:
    """Given the GitHub Actions workflow,
    When its triggers are read,
    Then it runs on every push and every pull request (AC 1).
    """
    # PyYAML parses the bare key `on` as boolean True.
    triggers = load_workflow()[True]

    assert "push" in triggers
    assert "pull_request" in triggers


def test_ci_runs_make_check() -> None:
    """Given the workflow steps,
    When they are executed,
    Then `make check` runs, so a failing test or type error fails the job (AC 1/2).
    """
    commands = [step.get("run", "") for step in all_steps(load_workflow())]

    assert any(re.search(r"\bmake check\b", cmd) for cmd in commands)
    assert any("uv sync --locked" in cmd for cmd in commands)


def test_ci_job_has_time_limit() -> None:
    """Given every CI job,
    When it runs,
    Then GitHub cancels it after at most 10 minutes (AC 3).
    """
    for job in load_workflow()["jobs"].values():
        assert 0 < job["timeout-minutes"] <= MAX_CI_MINUTES


def test_actions_are_pinned_to_commit_sha() -> None:
    """Given third-party actions in the workflow,
    When they are referenced,
    Then they are pinned to a full commit SHA (supply-chain safety).
    """
    uses = [step["uses"] for step in all_steps(load_workflow()) if "uses" in step]

    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref


def e2e_shard_job(workflow: dict[Any, Any]) -> dict[str, Any]:
    jobs = [job for job in workflow["jobs"].values() if "--shard" in str(job["steps"])]
    assert len(jobs) == 1, "exactly one job runs the sharded Playwright tests"
    job = jobs[0]
    assert isinstance(job, dict)
    return job


def test_viewer_e2e_is_split_into_shards() -> None:
    """Given the viewer e2e job,
    When it runs,
    Then the Playwright tests are split over at least two parallel shard jobs that all finish
    even if one fails (KAN-104 AC 2).
    """
    job = e2e_shard_job(load_workflow())
    shards = job["strategy"]["matrix"]["shard"]

    assert len(shards) >= 2
    assert job["strategy"]["fail-fast"] is False
    run = next(step["run"] for step in job["steps"] if "--shard" in step.get("run", ""))
    assert "--shard=${{ matrix.shard }}/${{ strategy.job-total }}" in run
    assert "${{ matrix.shard }}" in job["name"], "stable, distinct job name per shard"


def test_playwright_tests_run_fully_parallel() -> None:
    """Given the Playwright config,
    When the tests are sharded,
    Then single tests (not whole files) are distributed, so one slow file cannot block a shard
    (KAN-104 AC 2).
    """
    config = (ROOT / "viewer" / "playwright.config.ts").read_text(encoding="utf-8")

    assert re.search(r"fullyParallel:\s*true", config)


def test_playwright_browsers_are_cached_per_version() -> None:
    """Given the e2e shard job,
    When the Playwright browsers are installed,
    Then they come from a cache keyed on the Playwright version, and the download only runs
    on a cache miss (KAN-104 AC 1).
    """
    steps = e2e_shard_job(load_workflow())["steps"]
    version = next(i for i, step in enumerate(steps) if "@playwright/test" in step.get("run", ""))
    cache = next(
        i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/cache@")
    )
    download = next(
        i for i, step in enumerate(steps) if "install --with-deps" in step.get("run", "")
    )
    deps = next(i for i, step in enumerate(steps) if "install-deps" in step.get("run", ""))
    tests = next(i for i, step in enumerate(steps) if "--shard" in step.get("run", ""))
    hit = f"steps.{steps[cache]['id']}.outputs.cache-hit"

    assert version < cache < download < tests and cache < deps < tests
    assert "ms-playwright" in steps[cache]["with"]["path"]
    assert f"steps.{steps[version]['id']}.outputs.version" in steps[cache]["with"]["key"]
    assert steps[download]["if"] == f"{hit} != 'true'"
    assert steps[deps]["if"] == f"{hit} == 'true'", "system packages are not part of the cache"


def test_e2e_report_sums_all_shards() -> None:
    """Given the sharded e2e run,
    When all shards are done,
    Then one job merges their reports, so passed/skipped counts over all shards stay readable
    in one log (KAN-104 AC 3).
    """
    workflow = load_workflow()
    jobs = workflow["jobs"]
    shard_job_id = next(key for key, job in jobs.items() if "--shard" in str(job["steps"]))
    shard_job = jobs[shard_job_id]
    report = next(job for job in jobs.values() if "merge-reports" in str(job["steps"]))
    needs = report["needs"] if isinstance(report["needs"], list) else [report["needs"]]

    assert shard_job_id in needs
    assert "always()" in report["if"] or "!cancelled()" in report["if"]
    run = next(step["run"] for step in shard_job["steps"] if "--shard" in step.get("run", ""))
    assert re.search(r"--reporter=\S*\bblob\b", run)
    upload = next(s for s in shard_job["steps"] if s.get("uses", "").startswith("actions/upload-"))
    download = next(s for s in report["steps"] if s.get("uses", "").startswith("actions/download-"))
    assert upload["with"]["name"] == "blob-report-${{ matrix.shard }}"
    assert upload["with"]["path"] == "viewer/blob-report"
    assert download["with"]["pattern"] == "blob-report-*"
    assert download["with"]["merge-multiple"] is True
    merge = next(step for step in report["steps"] if "merge-reports" in step.get("run", ""))
    assert "--reporter=list" in merge["run"]
    assert int(merge["env"]["SHARDS"]) == len(shard_job["strategy"]["matrix"]["shard"])
    assert "exit 1" in merge["run"], "a missing shard report fails instead of shrinking the totals"


SITL_TEST = """
import pytest

@pytest.mark.sitl
def test_needs_simulator():
    assert True
"""


@pytest.fixture
def sitl_project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makeconftest((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    pytester.makeini("[pytest]\nmarkers =\n    sitl: sitl\n    gpu: gpu\n")
    pytester.makepyfile(test_sitl_demo=SITL_TEST)
    return pytester


def test_sitl_tests_are_skipped_without_simulator(
    sitl_project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a test marked `sitl` and no DRONESCAN_SITL=1,
    When the test suite runs (e.g. `make check` in CI),
    Then the test is skipped with a reason instead of failing.
    """
    monkeypatch.delenv("DRONESCAN_SITL", raising=False)

    result = sitl_project.runpytest("-rs")

    result.assert_outcomes(skipped=1)
    result.stdout.fnmatch_lines(["*DRONESCAN_SITL=1*"])


def test_sitl_tests_run_with_simulator(
    sitl_project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a test marked `sitl` and DRONESCAN_SITL=1 (set by `make test-sitl`),
    When the test suite runs,
    Then the test is executed.
    """
    monkeypatch.setenv("DRONESCAN_SITL", "1")

    sitl_project.runpytest().assert_outcomes(passed=1)


def test_sitl_tests_keep_dronescan_env(
    sitl_project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given DRONESCAN_SITL=1,
    When a `sitl` test runs,
    Then the env isolation fixture keeps the DRONESCAN_* variables visible to it.
    """
    sitl_project.makepyfile(
        test_sitl_env="""
import os
import pytest

@pytest.mark.sitl
def test_sees_env():
    assert os.environ["DRONESCAN_SITL"] == "1"
"""
    )
    monkeypatch.setenv("DRONESCAN_SITL", "1")

    sitl_project.runpytest().assert_outcomes(passed=2)
