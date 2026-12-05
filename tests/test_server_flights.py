# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remove one flight from a scan over the API (KAN-83).

AC 1: video, flight entry and derived results go; downstream caches are invalidated.
AC 2: refused with 409 while a job waits or runs; a running upload is waited for.
AC 3: atomic (rename, then remove); leftovers of a crash are removed at server start.
AC 4/5: strict ids, error codes from the catalog, covered by the LAN session check.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dronescan.capture.scan import SCAN_FILE, create_scan, load_scan, scan_lock, write_scan
from dronescan.common.stage import MANIFEST_NAME
from dronescan.server.api import create_app
from dronescan.server.lan import LanAccess
from dronescan.server.scans import TRASH_PREFIX
from tests import test_server
from tests.test_lan import LAN_URL, PHONE, lan_app, lan_dir, lan_settings, viewer_dir
from tests.test_server import new_scan, submit
from tests.test_server_scans import add_fake_flight, scans_by_id

# fixtures shared with tests/test_server.py and tests/test_lan.py
workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client
_LAN_FIXTURES = (lan_app, lan_dir, viewer_dir)


def scan_with_results(client: TestClient, workspace: Path, flights: int = 2) -> Path:
    """A scan with synthetic flights, their videos, ingest results and all stage manifests."""
    scan = workspace / new_scan(client, workspace)
    for _ in range(flights):
        add_fake_flight(workspace, scan.name)
    for flight in load_scan(scan).flights:
        (scan / "flights" / flight.id).mkdir(parents=True)
        (scan / "flights" / flight.id / "video.mp4").write_bytes(b"video-" + flight.id.encode())
        (scan / "ingest" / flight.id / "frames").mkdir(parents=True)
        (scan / "ingest" / flight.id / "frames" / "0001.jpg").write_bytes(b"frame")
    for stage in ("ingest", "sfm", "recon", "compress"):
        (scan / stage).mkdir(exist_ok=True)
        (scan / stage / MANIFEST_NAME).write_text("{}")
    (scan / "compress" / "scene.spz").write_bytes(b"spz")
    return scan


def leftovers(scan: Path) -> list[Path]:
    return list(scan.glob(f"{TRASH_PREFIX}*"))


def test_remove_deletes_video_entry_and_derived_results(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan with two flights and results of all stages
    When the first flight is removed
    Then its video, its ingest results and its scan.yaml entry are gone, the other flight is
    untouched, the manifests of ingest, sfm, recon and compress are invalidated (the scan is no
    longer ready) and nothing is left behind.
    """
    scan = scan_with_results(client, workspace)

    response = client.delete(f"/api/scans/{scan.name}/flights/f01")

    assert response.status_code == 204
    assert [f.id for f in load_scan(scan).flights] == ["f02"]
    assert not (scan / "flights" / "f01").exists()
    assert not (scan / "ingest" / "f01").exists()
    assert (scan / "flights" / "f02" / "video.mp4").read_bytes() == b"video-f02"
    assert (scan / "ingest" / "f02" / "frames" / "0001.jpg").is_file()
    for stage in ("ingest", "sfm", "recon", "compress"):
        assert not (scan / stage / MANIFEST_NAME).exists(), stage
    summary = scans_by_id(client)[scan.name]
    assert (summary["status"], summary["flights"]) == ("uploaded", 1)
    assert leftovers(scan) == []
    assert [f["id"] for f in client.get(f"/api/scans/{scan.name}/flights").json()] == ["f02"]


def test_removing_the_last_flight_leaves_an_empty_scan(client: TestClient, workspace: Path) -> None:
    """Given a scan with one flight, When it is removed, Then the scan is empty and stays."""
    scan = scan_with_results(client, workspace, flights=1)

    assert client.delete(f"/api/scans/{scan.name}/flights/f01").status_code == 204

    assert scans_by_id(client)[scan.name]["status"] == "empty"
    assert (scan / SCAN_FILE).is_file()


def test_second_remove_and_unknown_flight_are_404(client: TestClient, workspace: Path) -> None:
    """Given a removed flight, When it is removed again or an unknown id is used,
    Then 404 server.flight_not_found; an unknown scan is 404 server.scan_not_found."""
    scan = scan_with_results(client, workspace, flights=1)
    assert client.delete(f"/api/scans/{scan.name}/flights/f01").status_code == 204

    for flight in ("f01", "f07"):
        answer = client.delete(f"/api/scans/{scan.name}/flights/{flight}")
        assert answer.status_code == 404
        assert answer.json()["code"] == "server.flight_not_found"
        assert answer.json()["hints"]
    gone = client.delete("/api/scans/nope/flights/f01")
    assert (gone.status_code, gone.json()["code"]) == (404, "server.scan_not_found")


@pytest.mark.parametrize(
    "flight", ["F01", "f1", "f01%0A", "f01.", "f%EF%BC%91%EF%BC%91", "f01%2F..", "x01", "f01%00"]
)
def test_flight_ids_are_validated_strictly(
    client: TestClient, workspace: Path, flight: str
) -> None:
    """Given a scan with results, When the flight id is not exactly f<digits>,
    Then it is refused and nothing is touched (no path traversal)."""
    scan = scan_with_results(client, workspace)

    answer = client.delete(f"/api/scans/{scan.name}/flights/{flight}")

    assert answer.status_code in (404, 405), flight
    assert [f.id for f in load_scan(scan).flights] == ["f01", "f02"]
    assert (scan / "flights" / "f01" / "video.mp4").is_file()
    assert (scan / "compress" / MANIFEST_NAME).is_file()


def test_remove_is_refused_while_a_job_waits_or_runs(client: TestClient, workspace: Path) -> None:
    """Given a scan whose job waits or runs
    When a flight is removed
    Then 409 server.job_conflict and the flight and all results stay."""
    scan = scan_with_results(client, workspace)
    (scan / "fake.json").write_text('{"ingest": {"sleep": 30}}')
    job = submit(client, scan.name)

    answer = client.delete(f"/api/scans/{scan.name}/flights/f01")

    assert answer.status_code == 409
    assert answer.json()["code"] == "server.job_conflict"
    assert [f.id for f in load_scan(scan).flights] == ["f01", "f02"]
    assert (scan / "flights" / "f01" / "video.mp4").is_file()
    client.post(f"/api/jobs/{job['id']}/cancel")


def test_remove_waits_for_a_running_upload(client: TestClient, workspace: Path) -> None:
    """Given a scan whose scan lock is held (a flight import in progress)
    When a flight is removed meanwhile
    Then the removal waits until the import is done and then succeeds."""
    scan = scan_with_results(client, workspace)
    answers: list[int] = []
    with scan_lock(scan):
        remover = threading.Thread(
            target=lambda: answers.append(
                client.delete(f"/api/scans/{scan.name}/flights/f02").status_code
            )
        )
        remover.start()
        time.sleep(0.3)
        assert [f.id for f in load_scan(scan).flights] == ["f01", "f02"]  # still waiting
    remover.join(timeout=10)

    assert answers == [204]
    assert [f.id for f in load_scan(scan).flights] == ["f01"]


def test_remove_after_the_scan_was_deleted_meanwhile_is_404(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a scan deleted while the removal waited for the lock
    When the removal proceeds
    Then 404 server.scan_not_found and nothing is recreated."""
    scan = scan_with_results(client, workspace)
    real = scan_lock

    def deleting_lock(path: Path) -> Any:
        shutil.rmtree(path)  # a parallel DELETE of the scan won before the lock was taken
        return real(path)

    monkeypatch.setattr("dronescan.server.scans.scan_lock", deleting_lock)

    answer = client.delete(f"/api/scans/{scan.name}/flights/f01")

    assert (answer.status_code, answer.json()["code"]) == (404, "server.scan_not_found")
    assert not scan.exists()


def test_files_are_renamed_before_they_are_removed(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a removal whose final deletion is cut off (crash)
    When the flight list is read
    Then the flight is already gone from scan.yaml and from its directories (renamed into a
    hidden entry), so no half-removed flight is visible."""
    scan = scan_with_results(client, workspace)
    monkeypatch.setattr("dronescan.server.api.remove_trash", lambda _: None)

    assert client.delete(f"/api/scans/{scan.name}/flights/f01").status_code == 204

    assert [f["id"] for f in client.get(f"/api/scans/{scan.name}/flights").json()] == ["f02"]
    assert not (scan / "flights" / "f01").exists()
    assert not (scan / "ingest" / "f01").exists()
    hidden = leftovers(scan)
    assert hidden
    assert any((p / "video.mp4").is_file() for p in hidden)  # the video waits in the trash


def test_leftovers_of_an_interrupted_removal_are_removed_at_start(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a crash after the flight left scan.yaml (renamed trash, unlisted flight directories)
    When the server starts
    Then the trash and the unlisted directories are removed, listed flights stay."""
    scan = workspace / create_scan(workspace, "Testraum").id
    for _ in range(2):
        add_fake_flight(workspace, scan.name)
    (scan / "flights" / "f01").mkdir(parents=True)  # unlisted dirs of a removed f01 survived
    (scan / "flights" / "f01" / "video.mp4").write_bytes(b"x")
    (scan / "flights" / "f02").mkdir()
    (scan / "flights" / "f02" / "video.mp4").write_bytes(b"y")
    (scan / "ingest" / "f01").mkdir(parents=True)
    (scan / f"{TRASH_PREFIX}abc123").mkdir()
    (scan / "flights" / "notes").mkdir()  # not a flight id: never touched
    meta = load_scan(scan)
    meta.flights = [f for f in meta.flights if f.id == "f02"]
    write_scan(scan, meta)

    second = make_client()

    assert not (scan / "flights" / "f01").exists()
    assert not (scan / "ingest" / "f01").exists()
    assert not (scan / f"{TRASH_PREFIX}abc123").exists()
    assert (scan / "flights" / "notes").is_dir()
    assert (scan / "flights" / "f02" / "video.mp4").is_file()
    assert second.get("/api/scans").status_code == 200


def test_lan_session_covers_the_endpoint(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given the server in LAN mode and a phone that is not paired
    When it removes a flight
    Then 401 server.not_paired and nothing is removed (the session middleware covers /api);
    the browser on the server machine needs no pairing."""
    workspace_dir = tmp_path / "workspace"
    app = create_app(
        workspace_dir, lan_settings(viewer_dir=viewer_dir), run_queue=False, lan=lan_app
    )
    phone = TestClient(app, base_url=LAN_URL, client=PHONE, follow_redirects=False)
    local = TestClient(app, base_url="https://127.0.0.1:8765", client=("127.0.0.1", 40000))
    created = local.post("/api/scans", json={"name": "Küche"}).json()["id"]
    add_fake_flight(workspace_dir, created)

    answer = phone.delete(f"/api/scans/{created}/flights/f01")

    assert answer.status_code == 401
    assert answer.json()["code"] == "server.not_paired"
    assert [f.id for f in load_scan(workspace_dir / created).flights] == ["f01"]
    assert local.delete(f"/api/scans/{created}/flights/f01").status_code == 204
