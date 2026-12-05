# SPDX-License-Identifier: AGPL-3.0-or-later
"""Uploading a video while another one is processed (KAN-90).

AC 1: an upload into another scan works during a running job.
AC 2: an upload into the same scan is stored at once but added as a flight only after the job
      (ok, failed or cancelled), under the scan lock; the job keeps a stable flight list.
AC 3: GPU jobs still never run in parallel; the upload needs no GPU.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dronescan.server.queue import JobQueue
from dronescan.server.store import JobStore
from dronescan.server.uploads import PartialUpload, purge_stale
from tests import test_ingest, test_server
from tests.test_ingest import needs_ffmpeg, panning, write_video
from tests.test_server import TIMEOUT_S, calls, server_settings, submit, wait_for
from tests.test_server_upload import UPLOAD_ID, parts, put_chunk

workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client
require_ffmpeg = test_ingest.require_ffmpeg

HELD = {"ingest": {"sleep": 60, "snapshot": True}}  # runs until the test writes "release"


def scan(client: TestClient, workspace: Path, name: str, fake: dict[str, Any]) -> str:
    response = client.post("/api/scans", json={"name": name})
    assert response.status_code == 201, response.text
    scan_id: str = response.json()["id"]
    (workspace / scan_id / "fake.json").write_text(json.dumps(fake))
    return scan_id


def running_job(client: TestClient, workspace: Path, scan_id: str) -> str:
    job_id: str = submit(client, scan_id)["id"]
    deadline = time.monotonic() + TIMEOUT_S
    while not calls(workspace, scan_id) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert calls(workspace, scan_id), "the held stage never started"
    return job_id


def release(workspace: Path, scan_id: str) -> None:
    (workspace / scan_id / "release").touch()


def flights(client: TestClient, scan_id: str) -> list[str]:
    return [f["id"] for f in client.get(f"/api/scans/{scan_id}").json()["flights"]]


def upload_status(client: TestClient, scan_id: str, upload_id: str = UPLOAD_ID) -> dict[str, Any]:
    response = client.get(f"/api/scans/{scan_id}/uploads/{upload_id}")
    assert response.status_code == 200, response.text
    status: dict[str, Any] = response.json()
    return status


def wait_until(check: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def upload_in_two_chunks(client: TestClient, scan_id: str, data: bytes) -> Any:
    half = len(data) // 2
    assert put_chunk(client, scan_id, data[:half], 0, len(data)).status_code == 202
    return put_chunk(client, scan_id, data[half:], half, len(data))


@pytest.fixture
def video(tmp_path: Path, require_ffmpeg: None) -> bytes:
    return write_video(tmp_path / "clip.mp4", panning(12)).read_bytes()


@needs_ffmpeg
def test_upload_into_another_scan_during_a_job_is_added_at_once(
    client: TestClient, workspace: Path, video: bytes
) -> None:
    """Given scan A with a running job
    When a video is uploaded in chunks into scan B
    Then the last chunk answers 201 with the flight and scan B lists it at once (AC 1)."""
    busy = scan(client, workspace, "Wohnung EG", HELD)
    other = scan(client, workspace, "Wohnung OG", {})
    job_id = running_job(client, workspace, busy)

    answer = upload_in_two_chunks(client, other, video)

    assert answer.status_code == 201, answer.text
    assert flights(client, other) == ["f01"]
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "running"
    release(workspace, busy)
    assert wait_for(client, job_id)["status"] == "succeeded"


@needs_ffmpeg
@pytest.mark.parametrize(("exit_code", "final"), [(0, "succeeded"), (1, "failed")])
def test_upload_into_the_same_scan_waits_for_the_job(
    client: TestClient, workspace: Path, video: bytes, exit_code: int, final: str
) -> None:
    """Given a scan whose job runs (ingest held until released)
    When a video is uploaded into the same scan
    Then the last chunk answers 202 with pending = true and offset == total, the scan and the
    job's flight list stay unchanged, and right after the job ends (ok or failed) the flight
    is added and the upload status reports it (AC 2)."""
    scan_id = scan(
        client, workspace, "Wohnung EG", {"ingest": {**HELD["ingest"], "exit": exit_code}}
    )
    job_id = running_job(client, workspace, scan_id)

    answer = upload_in_two_chunks(client, scan_id, video)

    assert answer.status_code == 202, answer.text
    body = answer.json()
    assert body["pending"] is True and body["offset"] == body["total"] == len(video)
    assert body["flight"] is None
    assert flights(client, scan_id) == []
    assert upload_status(client, scan_id)["pending"] is True
    assert put_chunk(client, scan_id, video[len(video) // 2 :], len(video) // 2, len(video)).json()[
        "pending"
    ]  # a repeated last chunk (lost answer) gets the same 202

    release(workspace, scan_id)
    assert wait_for(client, job_id)["status"] == final
    wait_until(lambda: upload_status(client, scan_id)["flight"] is not None, "the flight")

    status = upload_status(client, scan_id)
    assert status["pending"] is False and status["flight"]["id"] == "f01"
    assert flights(client, scan_id) == ["f01"]
    assert parts(workspace, scan_id) == [f"done-{UPLOAD_ID}.json"]
    seen = workspace / scan_id / "ingest.scan-start", workspace / scan_id / "ingest.scan-end"
    assert seen[0].read_text() == seen[1].read_text()  # stable flight list during the job
    assert "f01" not in seen[1].read_text()


@needs_ffmpeg
def test_pending_upload_is_added_when_the_waiting_job_is_cancelled(
    client: TestClient, workspace: Path, video: bytes
) -> None:
    """Given scan A with a running job and scan B with a queued job behind it
    When a video is uploaded into B and B's queued job is cancelled
    Then the upload is added to B while A's job still runs (AC 2)."""
    busy = scan(client, workspace, "Wohnung EG", HELD)
    waiting = scan(client, workspace, "Wohnung OG", {})
    running = running_job(client, workspace, busy)
    queued = submit(client, waiting)["id"]
    assert upload_in_two_chunks(client, waiting, video).json()["pending"] is True

    assert client.post(f"/api/jobs/{queued}/cancel").json()["status"] == "cancelled"

    wait_until(lambda: flights(client, waiting) == ["f01"], "the flight in the cancelled scan")
    assert client.get(f"/api/jobs/{running}").json()["status"] == "running"
    release(workspace, busy)
    wait_for(client, running)
    assert not (workspace / "overlap.log").exists()  # still one stage process at a time (AC 3)


@needs_ffmpeg
def test_whole_video_upload_during_a_job_gets_an_upload_id_to_follow(
    client: TestClient, workspace: Path, video: bytes
) -> None:
    """Given a scan with a running job
    When the whole video is uploaded in one request (no chunks)
    Then the answer is 202 pending with a server-chosen upload id whose status reports the
    flight after the job (AC 2)."""
    scan_id = scan(client, workspace, "Wohnung EG", HELD)
    job_id = running_job(client, workspace, scan_id)

    answer = client.post(
        f"/api/scans/{scan_id}/flights", params={"filename": "flug1.mp4"}, content=video
    )

    assert answer.status_code == 202, answer.text
    upload_id = answer.json()["upload_id"]
    assert answer.json()["pending"] is True
    release(workspace, scan_id)
    wait_for(client, job_id)
    wait_until(
        lambda: upload_status(client, scan_id, upload_id)["flight"] is not None, "the flight"
    )
    assert flights(client, scan_id) == ["f01"]


def test_invalid_video_during_a_job_is_refused_at_once(client: TestClient, workspace: Path) -> None:
    """Given a scan with a running job
    When bytes that are no video are uploaded into it
    Then the answer is 422 capture.scan_invalid right away and nothing waits for the job."""
    scan_id = scan(client, workspace, "Wohnung EG", HELD)
    job_id = running_job(client, workspace, scan_id)

    response = put_chunk(client, scan_id, b"no video" * 8, 0, 64)

    assert response.status_code == 422 and response.json()["code"] == "capture.scan_invalid"
    assert parts(workspace, scan_id) == []
    release(workspace, scan_id)
    wait_for(client, job_id)


def pending_on_disk(workspace: Path, scan_id: str, video: bytes) -> PartialUpload:
    """A complete upload marked pending, as a server stopped during a job leaves it."""
    part = PartialUpload(workspace / scan_id / ".uploads", UPLOAD_ID)
    part.begin("flug1.mp4", len(video), None)
    part.data.write_bytes(video)
    part.mark_pending()
    return part


@needs_ffmpeg
def test_pending_upload_is_added_at_server_start(
    make_client: Callable[..., TestClient], workspace: Path, video: bytes
) -> None:
    """Given a pending upload left by a server that stopped during a job
    When the server starts again
    Then the upload is added as a flight during the start (AC 2)."""
    first = make_client(server_settings(), run_queue=False)
    scan_id = scan(first, workspace, "Wohnung EG", {})
    pending_on_disk(workspace, scan_id, video)

    restarted = make_client()

    assert flights(restarted, scan_id) == ["f01"]  # before any request: at start-up
    assert upload_status(restarted, scan_id)["flight"]["id"] == "f01"


def test_failed_pending_upload_reports_the_error(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a pending upload whose data turns out not to be a video
    When the server adds it
    Then the upload status reports capture.scan_invalid with cause and hints, no flight."""
    first = make_client(server_settings(), run_queue=False)
    scan_id = scan(first, workspace, "Wohnung EG", {})
    pending_on_disk(workspace, scan_id, b"no video" * 8)

    restarted = make_client()

    status = upload_status(restarted, scan_id)
    assert status["flight"] is None and status["pending"] is False
    assert status["error"]["code"] == "capture.scan_invalid"
    assert status["error"]["hints"] and status["error"]["cause"]
    assert flights(restarted, scan_id) == []


@needs_ffmpeg
def test_deleting_a_scan_discards_its_pending_upload(
    make_client: Callable[..., TestClient], workspace: Path, video: bytes
) -> None:
    """Given a scan with a pending upload
    When the scan is deleted
    Then the upload goes with it and a later pass over pending uploads finds nothing."""
    client = make_client(server_settings(), run_queue=False)
    scan_id = scan(client, workspace, "Wohnung EG", {})
    pending_on_disk(workspace, scan_id, video)

    assert client.delete(f"/api/scans/{scan_id}").status_code == 204

    queue = JobQueue(JobStore(workspace / "jobs-check.db"), workspace, server_settings().server)
    assert queue.import_pending() == 0
    assert not (workspace / scan_id).exists()


def test_job_submit_waits_for_a_running_flight_import(tmp_path: Path) -> None:
    """Given a flight import into a scan that has just begun (no job active)
    When a job for that scan is submitted
    Then the submit waits until the import ends, so the job never sees a half-added flight."""
    workspace = tmp_path / "ws"
    scan_dir = workspace / "s"
    scan_dir.mkdir(parents=True)
    (scan_dir / "scan.yaml").write_text("name: s\n")
    queue = JobQueue(JobStore(tmp_path / "jobs.db"), workspace, server_settings().server)
    assert queue.import_or_defer("s", lambda: None) is True
    submitted = threading.Event()

    def submit_job() -> None:
        queue.submit("s", ["ingest"], None, False)
        submitted.set()

    thread = threading.Thread(target=submit_job)
    thread.start()
    time.sleep(0.2)
    assert not submitted.is_set()  # blocked by the import
    queue.end_import("s")
    thread.join(timeout=5)

    assert submitted.is_set()
    assert queue.import_or_defer("s", lambda: None) is False  # the job is queued now


@needs_ffmpeg
def test_pending_upload_is_added_when_the_running_job_is_cancelled(
    client: TestClient, workspace: Path, video: bytes
) -> None:
    """Given a pending upload into a scan whose job runs
    When the running job is cancelled
    Then the flight is added right after the job has ended (PM addition 1)."""
    scan_id = scan(client, workspace, "Wohnung EG", HELD)
    job_id = running_job(client, workspace, scan_id)
    assert upload_in_two_chunks(client, scan_id, video).json()["pending"] is True

    client.post(f"/api/jobs/{job_id}/cancel")

    assert wait_for(client, job_id)["status"] == "cancelled"
    wait_until(lambda: flights(client, scan_id) == ["f01"], "the flight after the cancel")


@needs_ffmpeg
def test_deleted_pending_upload_is_not_added_after_the_job(
    client: TestClient, workspace: Path, video: bytes
) -> None:
    """Given a pending upload into a scan whose job runs
    When the client discards it (DELETE) and the job ends
    Then the answer is 204, the status 404, and no flight is added."""
    scan_id = scan(client, workspace, "Wohnung EG", HELD)
    job_id = running_job(client, workspace, scan_id)
    assert upload_in_two_chunks(client, scan_id, video).json()["pending"] is True

    url = f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}"
    assert client.delete(url).status_code == 204

    release(workspace, scan_id)
    wait_for(client, job_id)
    time.sleep(0.3)  # several worker passes
    assert client.get(url).status_code == 404
    assert flights(client, scan_id) == []


def test_delete_of_an_upload_waits_for_its_running_import(tmp_path: Path) -> None:
    """Given a flight import into the scan that has begun
    When the upload is discarded meanwhile
    Then the discard waits until the import has ended (never both flight and 204 mid-way)."""
    workspace = tmp_path / "ws"
    part = PartialUpload(workspace / "s" / ".uploads", UPLOAD_ID)
    part.begin("flug1.mp4", 10, None)
    queue = JobQueue(JobStore(tmp_path / "jobs.db"), workspace, server_settings().server)
    assert queue.import_or_defer("s", lambda: None) is True
    discarded = threading.Event()

    def discard() -> None:
        queue.discard_upload("s", part)
        discarded.set()

    thread = threading.Thread(target=discard)
    thread.start()
    time.sleep(0.2)
    assert not discarded.is_set()
    queue.end_import("s")
    thread.join(timeout=5)
    assert discarded.is_set() and part.status() is None


@needs_ffmpeg
def test_pending_upload_cut_off_after_its_rename_is_still_added(
    make_client: Callable[..., TestClient], workspace: Path, video: bytes
) -> None:
    """Given a pending upload whose data was already renamed to the video name when the server
    died (crash during the takeover)
    When the server starts again
    Then the video is still added as a flight instead of being lost."""
    first = make_client(server_settings(), run_queue=False)
    scan_id = scan(first, workspace, "Wohnung EG", {})
    part = pending_on_disk(workspace, scan_id, video)
    part.data.rename(part.dir / "flug1.mp4")

    restarted = make_client()

    assert flights(restarted, scan_id) == ["f01"]


def test_stale_cleanup_keeps_pending_uploads(tmp_path: Path) -> None:
    """Given a pending upload (waiting for a queued job) and an unfinished one, both old
    When stale uploads are purged
    Then only the unfinished one is removed: the pending one becomes a flight later."""
    workspace = tmp_path / "ws"
    pending = pending_on_disk(workspace, "s", b"x" * 10)
    other = PartialUpload(workspace / "s" / ".uploads", "1a2b3c4d-old")
    other.begin("flug2.mp4", 10, None)

    assert purge_stale(workspace, max_age_s=-1) == 1

    assert pending.pending() and other.meta() is None
