# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scan overview and management over the API (KAN-55, US-040).

AC 1: list with name, date, status and disk usage; rename and notes.
AC 2: delete (US-048 adds the deletion log) – the confirmation is asked by the UI.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from dronescan.capture.scan import (
    INFO_FILE,
    NOTES_MAX,
    SCAN_FILE,
    FlightMeta,
    ScanError,
    add_flight,
    load_info,
    load_scan,
    scan_lock,
    update_info,
)
from dronescan.common.stage import MANIFEST_NAME
from dronescan.server.api import create_app
from dronescan.server.queue import JobStateError
from dronescan.server.scans import TRASH_PREFIX, disk_usage
from dronescan.server.store import DB_NAME
from tests import test_server
from tests.test_server import (
    BASE_URL,
    fake_command,
    new_scan,
    server_settings,
    submit,
    wait_for,
    wait_for_process,
)

# fixtures shared with tests/test_server.py
workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client


def add_fake_flight(workspace: Path, scan_id: str, added: datetime | None = None) -> None:
    """Register a flight in scan.yaml without a video (the status only reads the list)."""
    meta = load_scan(workspace / scan_id)
    meta.flights.append(
        FlightMeta(
            id=f"f{len(meta.flights) + 1:02d}",
            source_name="flug.mp4",
            sha256="0" * 64,
            added=added or datetime.now(UTC),
            width=640,
            height=480,
            rotation=0,
            display_width=640,
            display_height=480,
            fps=30.0,
            duration_s=10.0,
            codec="h264",
        )
    )
    text = yaml.safe_dump(meta.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    (workspace / scan_id / SCAN_FILE).write_text(text, encoding="utf-8")


def scans_by_id(client: TestClient) -> dict[str, dict[str, object]]:
    response = client.get("/api/scans")
    assert response.status_code == 200, response.text
    return {scan["id"]: scan for scan in response.json()}


SCENE = {"compress": {"files": {"scene.spz": "spz"}}}


# --- AC 1: list with name, date, status, disk usage --------------------------------------
def test_list_shows_name_date_status_size_and_notes(client: TestClient, workspace: Path) -> None:
    """Given two scans, the second created later
    When the list is requested
    Then both are listed newest first with name, creation date, flight count, notes,
    status and the bytes of their directory.
    """
    first = new_scan(client, workspace)
    second = client.post("/api/scans", json={"name": "Büro OG"}).json()["id"]
    (workspace / second / "blob.bin").write_bytes(b"x" * 5000)

    scans = client.get("/api/scans").json()

    assert [s["id"] for s in scans] == [second, first]
    entry = scans[0]
    assert entry["name"] == "Büro OG"
    assert datetime.fromisoformat(entry["created"]) <= datetime.now(UTC)
    assert (entry["flights"], entry["notes"], entry["status"]) == (0, "", "empty")
    assert entry["size_bytes"] == disk_usage(workspace / second) >= 5000


def test_status_follows_flights_jobs_and_the_scene(client: TestClient, workspace: Path) -> None:
    """Given a scan without video, then with a flight, a failing job, a succeeding job and
    finally a flight added after the scene was built
    When the list is requested after each step
    Then the status is empty, uploaded, failed, ready and again uploaded.
    """
    scan_id = new_scan(client, workspace, {"sfm": {"exit": 20}})

    def status() -> object:
        return scans_by_id(client)[scan_id]["status"]

    assert status() == "empty"

    add_fake_flight(workspace, scan_id, datetime.now(UTC) - timedelta(hours=1))
    assert status() == "uploaded"

    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "failed"
    assert status() == "failed"

    (workspace / scan_id / "fake.json").write_text(json.dumps(SCENE))
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "succeeded"
    assert status() == "ready"

    add_fake_flight(workspace, scan_id)  # new video, scene not rebuilt yet
    assert status() == "uploaded"


def test_status_of_waiting_and_running_jobs(client: TestClient, workspace: Path) -> None:
    """Given a scan whose job runs a long stage and a second scan whose job waits for it
    When the list is requested
    Then the first is running and the second queued.
    """
    slow = new_scan(client, workspace, {"ingest": {"sleep": 30}})
    waiting = client.post("/api/scans", json={"name": "Zweiter"}).json()["id"]
    (workspace / waiting / "fake.json").write_text("{}")
    running_job = submit(client, slow)
    wait_for_process(workspace, slow, "ingest")
    submit(client, waiting)

    scans = scans_by_id(client)

    assert (scans[slow]["status"], scans[waiting]["status"]) == ("running", "queued")
    client.post(f"/api/jobs/{running_job['id']}/cancel")
    assert wait_for(client, running_job["id"])["status"] == "cancelled"


def test_scene_without_a_successful_manifest_is_not_ready(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan with a flight and a scene.spz whose compress manifest says error
    When the list is requested
    Then the scan is not ready (the viewer would load a broken scene).
    """
    scan_id = new_scan(client, workspace, SCENE)
    add_fake_flight(workspace, scan_id, datetime.now(UTC) - timedelta(hours=1))
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "succeeded"
    manifest = workspace / scan_id / "compress" / MANIFEST_NAME
    manifest.write_text(json.dumps(json.loads(manifest.read_text()) | {"status": "error"}))

    assert scans_by_id(client)[scan_id]["status"] == "uploaded"


def test_disk_usage_counts_symlinks_without_following_them(tmp_path: Path) -> None:
    """Given a directory with a file and a symlink to a large file outside
    When its disk usage is computed
    Then the large target is not counted.
    """
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x" * 100_000)
    scan = tmp_path / "scan"
    (scan / "sub").mkdir(parents=True)
    (scan / "sub" / "a.bin").write_bytes(b"y" * 1000)
    (scan / "link").symlink_to(outside)
    (scan / "dirlink").symlink_to(tmp_path, target_is_directory=True)

    assert 1000 <= disk_usage(scan) < 2000


# --- AC 1: rename and notes ----------------------------------------------------------------
def test_rename_and_notes_keep_the_id_and_the_stage_inputs(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan
    When it is renamed and gets notes via PATCH
    Then list and detail show the new name and notes, the id stays the same and scan.yaml
    (an input of ingest and sfm: their cache must stay valid) is unchanged.
    """
    scan_id = new_scan(client, workspace)
    scan_yaml = (workspace / scan_id / SCAN_FILE).read_bytes()

    renamed = client.patch(f"/api/scans/{scan_id}", json={"name": " Familie Muster "})
    noted = client.patch(f"/api/scans/{scan_id}", json={"notes": "Besichtigung am Freitag"})

    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Familie Muster"
    assert noted.json() | {"size_bytes": 0} == renamed.json() | {
        "notes": "Besichtigung am Freitag",
        "size_bytes": 0,
    }
    assert scans_by_id(client)[scan_id]["name"] == "Familie Muster"
    assert scans_by_id(client)[scan_id]["notes"] == "Besichtigung am Freitag"
    assert client.get(f"/api/scans/{scan_id}").json()["name"] == "Familie Muster"
    assert (workspace / scan_id / SCAN_FILE).read_bytes() == scan_yaml
    assert (workspace / scan_id / INFO_FILE).is_file()


def test_notes_can_be_cleared(tmp_path: Path) -> None:
    """Given a scan with notes
    When the notes are set to an empty text
    Then they are empty and the name is kept.
    """
    (tmp_path / SCAN_FILE).write_text("id: x\nname: X\ncreated: 2026-12-01T00:00:00Z\n")
    update_info(tmp_path, name="Neu", notes="alt")

    info = update_info(tmp_path, notes="")

    assert (info.name, info.notes) == ("Neu", "")
    assert load_info(tmp_path) == info


@pytest.mark.parametrize(
    "body",
    [{"name": ""}, {"name": "   "}, {"name": "x" * 201}, {"notes": "x" * (NOTES_MAX + 1)}],
)
def test_invalid_rename_is_refused(client: TestClient, workspace: Path, body: object) -> None:
    """Given a scan
    When an empty, blank or too long name or too long notes are sent
    Then the request is refused with server.invalid_request and nothing is stored.
    """
    scan_id = new_scan(client, workspace)

    response = client.patch(f"/api/scans/{scan_id}", json=body)

    assert response.status_code == 422
    assert response.json()["code"] == "server.invalid_request"
    assert not (workspace / scan_id / INFO_FILE).exists()


def test_unreadable_info_file_names_the_remedy(tmp_path: Path) -> None:
    """Given a broken info.yaml
    When it is read
    Then a ScanError with a remedy is raised."""
    (tmp_path / INFO_FILE).write_text("notes: [")

    with pytest.raises(ScanError, match="Abhilfe"):
        load_info(tmp_path)


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_unknown_scan_is_404(client: TestClient, method: str) -> None:
    """Given no scan 'unbekannt'
    When it is renamed or deleted
    Then the answer is 404 server.scan_not_found."""
    response = client.request(method, "/api/scans/unbekannt", json={"name": "x"})

    assert response.status_code == 404
    assert response.json()["code"] == "server.scan_not_found"


# --- AC 2: delete ----------------------------------------------------------------------------
def test_delete_removes_the_directory_and_the_job_history(
    client: TestClient, workspace: Path
) -> None:
    """Given a processed scan with a finished job and a second scan
    When the first is deleted
    Then its directory and its jobs (with events) are gone, the second scan is untouched
    and a new scan with the same name does not inherit the old history.
    """
    scan_id = new_scan(client, workspace)
    other = client.post("/api/scans", json={"name": "Anderer"}).json()["id"]
    job = wait_for(client, submit(client, scan_id)["id"])

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 204
    assert not (workspace / scan_id).exists()
    assert list(workspace.glob(f"{TRASH_PREFIX}*")) == []
    assert list(scans_by_id(client)) == [other]
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404
    with closing(sqlite3.connect(workspace / DB_NAME)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM job_events").fetchone() == (0,)
    assert client.get(f"/api/scans/{scan_id}").status_code == 404
    assert new_scan(client, workspace) == scan_id
    assert client.get("/api/jobs", params={"scan_id": scan_id}).json() == []


def test_delete_is_refused_while_a_job_waits_or_runs(client: TestClient, workspace: Path) -> None:
    """Given a scan whose job is running
    When it is deleted
    Then the answer is 409 server.job_conflict and nothing is removed.
    """
    scan_id = new_scan(client, workspace, {"ingest": {"sleep": 30}})
    job = submit(client, scan_id)
    wait_for_process(workspace, scan_id, "ingest")

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 409
    assert response.json()["code"] == "server.job_conflict"
    assert (workspace / scan_id / SCAN_FILE).is_file()
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_for(client, job["id"])["status"] == "cancelled"
    assert client.delete(f"/api/scans/{scan_id}").status_code == 204


def test_no_job_can_be_submitted_for_a_deleted_scan(workspace: Path) -> None:
    """Given a scan that was deleted after the API checked it
    When a job is submitted for it
    Then the queue refuses it with server.scan_not_found."""
    app = create_app(workspace, server_settings(), command=fake_command, run_queue=False)
    with TestClient(app, base_url=BASE_URL) as api:
        scan_id = new_scan(api, workspace)
        app.state.queue.delete_scan(scan_id)

        with pytest.raises(JobStateError) as refused:
            app.state.queue.submit(scan_id, ["ingest"], None, False)
        assert refused.value.code == "server.scan_not_found"


def test_leftovers_of_an_interrupted_delete_are_removed_at_start(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a scan directory a crash left in the trash (.deleted-*)
    When the server starts
    Then it is removed and never listed.
    """
    trash = workspace / f"{TRASH_PREFIX}abc123"
    (trash / "flights").mkdir(parents=True)
    (trash / SCAN_FILE).write_text("id: x\nname: X\ncreated: 2026-12-01T00:00:00Z\n")

    client = make_client()

    assert not trash.exists()
    assert client.get("/api/scans").json() == []


def test_delete_with_a_foreign_origin_is_refused(client: TestClient, workspace: Path) -> None:
    """Given a scan
    When a web page of another origin sends DELETE
    Then it is refused with 403 (CSRF) and the scan stays."""
    scan_id = new_scan(client, workspace)

    response = client.delete(f"/api/scans/{scan_id}", headers={"origin": "https://evil.example"})

    assert response.status_code == 403
    assert (workspace / scan_id).is_dir()


def test_delete_waits_for_a_running_import_and_later_imports_fail(
    client: TestClient, workspace: Path, tmp_path: Path
) -> None:
    """Given a scan whose scan lock is held (a flight import or rename in progress)
    When it is deleted meanwhile
    Then the deletion waits until the lock is released, then removes the scan; an import or
    edit arriving afterwards fails with a ScanError and recreates nothing.
    """
    scan_id = new_scan(client, workspace)
    scan = workspace / scan_id
    answers: list[int] = []
    with scan_lock(scan):
        deleter = threading.Thread(
            target=lambda: answers.append(client.delete(f"/api/scans/{scan_id}").status_code)
        )
        deleter.start()
        time.sleep(0.3)
        assert (scan / SCAN_FILE).is_file()  # still waiting for the import
    deleter.join(timeout=10)

    assert answers == [204]
    assert not scan.exists()
    video = tmp_path / "flug.mp4"
    video.write_bytes(b"x")
    with pytest.raises(ScanError):  # before the lock ("nicht lesbar") or inside ("gelöscht")
        add_flight(scan, video)
    with pytest.raises(ScanError, match="gelöscht"):
        update_info(scan, notes="spät")
    assert not scan.exists()


def test_second_delete_of_the_same_scan_is_404(client: TestClient, workspace: Path) -> None:
    """Given a deleted scan
    When it is deleted again
    Then the answer is 404 server.scan_not_found, not a server error."""
    scan_id = new_scan(client, workspace)
    assert client.delete(f"/api/scans/{scan_id}").status_code == 204

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 404
    assert response.json()["code"] == "server.scan_not_found"


def test_scan_with_unreadable_info_stays_listed_and_repairable(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan with a broken info.yaml
    When the list is requested and the scan is renamed
    Then it is listed with its original name, and PATCH reports capture.scan_invalid."""
    scan_id = new_scan(client, workspace)
    (workspace / scan_id / INFO_FILE).write_text("notes: [")

    assert scans_by_id(client)[scan_id]["name"] == "Testraum"
    response = client.patch(f"/api/scans/{scan_id}", json={"notes": "x"})
    assert response.status_code == 422
    assert response.json()["code"] == "capture.scan_invalid"
    assert client.delete(f"/api/scans/{scan_id}").status_code == 204


def test_deleting_a_symlinked_scan_removes_only_the_link(
    client: TestClient, workspace: Path, tmp_path: Path
) -> None:
    """Given a scan directory that is a symlink to a folder outside the workspace
    When the scan is deleted
    Then the link is gone, no trash stays behind and the target is untouched."""
    scan_id = new_scan(client, workspace)
    outside = tmp_path / "elsewhere"
    (workspace / scan_id).rename(outside)
    (workspace / scan_id).symlink_to(outside, target_is_directory=True)

    assert client.delete(f"/api/scans/{scan_id}").status_code == 204

    assert not (workspace / scan_id).is_symlink()
    assert list(workspace.glob(f"{TRASH_PREFIX}*")) == []
    assert (outside / SCAN_FILE).is_file()
