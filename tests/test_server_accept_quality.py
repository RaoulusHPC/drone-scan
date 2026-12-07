# SPDX-License-Identifier: AGPL-3.0-or-later
"""Server: process a red quality ampel anyway (KAN-99, PO decision 2026-12-06).

The stages are `tests/fake_stage.py`; it records its arguments in ``calls.log``.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from dronescan.server.store import Job
from tests.test_server import calls, client, make_client, new_scan, submit, wait_for, workspace

__all__ = ["client", "make_client", "workspace"]  # fixtures re-exported from test_server

RED = {"ingest": {"exit": 20, "error_code": "ingest.quality_red", "hints": ["Licht an."]}}


def test_job_without_acceptance_stops_at_a_red_ampel(client: TestClient, workspace: Path) -> None:
    """Given a scan whose ampel is red,
    When a normal job runs,
    Then it fails with exit 20 `ingest.quality_red` and ingest got no --accept-quality.
    """
    scan_id = new_scan(client, workspace, RED)

    job = wait_for(client, submit(client, scan_id)["id"])

    assert job["status"] == "failed"
    assert job["error_code"] == "ingest.quality_red"
    assert job["accept_quality"] is False
    assert calls(workspace, scan_id) == ["ingest low_vram_6gb 0"]


def test_accepting_job_passes_the_flag_only_to_ingest(client: TestClient, workspace: Path) -> None:
    """Given a scan whose ampel was red,
    When the user starts "Trotzdem verarbeiten" (a job with accept_quality),
    Then ingest runs with --accept-quality, the other stages without, and the job records
    the acceptance.
    """
    scan_id = new_scan(client, workspace)

    job = wait_for(client, submit(client, scan_id, accept_quality=True)["id"])

    assert job["status"] == "succeeded"
    assert job["accept_quality"] is True
    assert calls(workspace, scan_id) == [
        "ingest low_vram_6gb 0 --accept-quality",
        "sfm low_vram_6gb 0",
        "recon low_vram_6gb 0",
        "compress low_vram_6gb 0",
    ]


def test_openapi_documents_accept_quality(client: TestClient) -> None:
    """Given the API description, Then the job body offers accept_quality (default false)."""
    schema = client.get("/api/openapi.json").json()["components"]["schemas"]["JobCreate"]

    assert schema["properties"]["accept_quality"]["default"] is False


def test_resumed_job_keeps_the_acceptance(client: TestClient, workspace: Path) -> None:
    """Given an accepting job that failed later (sfm),
    When it is resumed,
    Then ingest is not repeated and the job still carries accept_quality.
    """
    scan_id = new_scan(client, workspace, {"sfm": {"exit": 1}})
    failed = wait_for(client, submit(client, scan_id, accept_quality=True)["id"])
    (workspace / scan_id / "fake.json").write_text("{}")

    response = client.post(f"/api/jobs/{failed['id']}/resume")
    job = wait_for(client, response.json()["id"])

    assert failed["status"] == "failed" and job["status"] == "succeeded"
    assert job["accept_quality"] is True
    assert calls(workspace, scan_id)[0] == "ingest low_vram_6gb 0 --accept-quality"


def test_jobs_stored_before_kan_99_do_not_accept() -> None:
    """Given a job row written before KAN-99 (no accept_quality), Then it does not accept."""
    job = Job.model_validate(
        {"id": "a", "scan_id": "s", "stages": ["ingest"], "profile": None, "force": False}
    )

    assert job.accept_quality is False
