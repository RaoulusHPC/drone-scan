# SPDX-License-Identifier: AGPL-3.0-or-later
"""Complete deletion of a scan (KAN-63, US-048).

AC 1: deletes videos, frames, models, index, cache and job history; a deletion log without
      contents.
AC 2: a test makes sure no file of the scan remains.
Synthetic scans in tmp_path only (CLAUDE.md rule 3).
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from dronescan.capture.scan import SCAN_FILE, create_scan, update_info
from dronescan.cli import app as cli_app
from dronescan.server import deletion
from dronescan.server.deletion import DELETING_MARKER, DELETION_LOG, purge_trash
from dronescan.server.queue import SERVER_LOCK
from dronescan.server.scans import TRASH_PREFIX
from dronescan.server.store import DB_NAME, Job, JobStore
from tests import test_server
from tests.test_server import new_scan, submit, wait_for, wait_for_process
from tests.test_server_model import built_scan

workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client

NAME = "Wohnung Musterfrau"
NOTES = "Schlüssel bei Frau Beispiel"


def fill_every_artifact(scan_dir: Path) -> None:
    """Add one file of every kind a scan can hold besides what a job wrote."""
    files = {
        "flights/f01/video.mp4": b"v" * 3000,
        "ingest/f01/frames/000001.jpg": b"j" * 2000,
        "sfm/colmap/database.db": b"d" * 1000,
        "sfm/colmap/sparse/0/images.bin": b"p" * 100,
        "recon/work/scene/images/a.jpg": b"u" * 500,
        "recon/splat/scene.ply": b"s" * 800,
        "search/index.bin": b"i" * 50,  # future search index (EP search)
        ".uploads/part-abc/data": b"x" * 400,
        "cache/thumb.jpg": b"c" * 30,
    }
    for name, content in files.items():
        path = scan_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def raw_bytes(workspace: Path) -> bytes:
    """Contents of the job database with its WAL and shared memory files."""
    return b"".join(path.read_bytes() for path in workspace.glob(f"{DB_NAME}*") if path.is_file())


def job(job_id: str, scan_id: str) -> Job:
    return Job(id=job_id, scan_id=scan_id, stages=["ingest"], profile=None, force=False)


def entries(workspace: Path) -> set[str]:
    """Names in the workspace; SQLite's -wal/-shm files come and go with connections (their
    bytes are checked by `raw_bytes`)."""
    return {p.name for p in workspace.iterdir() if not p.name.startswith(f"{DB_NAME}-")}


def log_lines(workspace: Path) -> list[dict[str, object]]:
    path = workspace / DELETION_LOG
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --- AC 1 + AC 2: everything goes, nothing remains -----------------------------------------
def test_delete_leaves_no_file_row_or_published_model(client: TestClient, workspace: Path) -> None:
    """Given a processed scan with a published model, a renamed name with notes, and frames,
    COLMAP database, training data, PLY, a search index, a cache and a partial upload
    When it is deleted via the API
    Then the answer is the deletion log entry, no entry of the scan (or trash) remains in the
    workspace, its jobs and events are gone, its id no longer appears in the bytes of the job
    database, the published model is 404 and a second scan is untouched.
    """
    scan_id, version = built_scan(client, workspace)
    scan_dir = workspace / scan_id
    update_info(scan_dir, NAME, NOTES)
    fill_every_artifact(scan_dir)
    other = client.post("/api/scans", json={"name": "Anderer"}).json()["id"]
    before = entries(workspace)
    assert (scan_dir / "model").is_dir() and (scan_dir / "jobs").is_dir()

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["complete"] is True
    assert answer["files"] >= 15 and answer["bytes"] >= 8680
    assert answer["jobs_removed"] == 1
    assert entries(workspace) == (before - {scan_id}) | {DELETION_LOG}
    assert not any(p.name.startswith(TRASH_PREFIX) for p in workspace.rglob("*"))
    assert client.get(f"/api/scans/{scan_id}/model/{version}/scene.spz").status_code == 404
    assert client.get("/api/jobs", params={"scan_id": scan_id}).json() == []
    with closing(sqlite3.connect(workspace / DB_NAME)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM job_events").fetchone() == (0,)
    assert scan_id.encode() not in raw_bytes(workspace)
    assert (workspace / other / SCAN_FILE).is_file()


def test_deletion_log_has_no_contents(client: TestClient, workspace: Path) -> None:
    """Given a scan with a name and notes
    When it is deleted
    Then the deletion log gets one line with id, time, counts and complete, and neither the
    scan id, the name, the notes nor any path."""
    scan_id = new_scan(client, workspace)
    update_info(workspace / scan_id, NAME, NOTES)
    fill_every_artifact(workspace / scan_id)

    answer = client.delete(f"/api/scans/{scan_id}").json()

    raw = (workspace / DELETION_LOG).read_text(encoding="utf-8")
    assert log_lines(workspace) == [answer]
    assert set(answer) == {
        "deletion_id",
        "deleted_at",
        "source",
        "files",
        "bytes",
        "jobs_removed",
        "complete",
    }
    assert answer["source"] == "api"
    for secret in (scan_id, "Testraum", NAME, NOTES, "Musterfrau", str(workspace), "/"):
        assert secret not in raw.replace(answer["deleted_at"], "")


def test_delete_of_a_symlinked_scan_removes_the_target(
    client: TestClient, workspace: Path, tmp_path: Path
) -> None:
    """Given a scan directory that is a symlink to a folder on another disk (PO, KAN-63)
    When the scan is deleted
    Then the link and the target folder with all files are gone."""
    scan_id = new_scan(client, workspace)
    fill_every_artifact(workspace / scan_id)
    outside = tmp_path / "andere-platte" / "scan"
    outside.parent.mkdir()
    (workspace / scan_id).rename(outside)
    (workspace / scan_id).symlink_to(outside, target_is_directory=True)

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 200, response.text
    assert response.json()["complete"] is True
    assert response.json()["files"] >= 9
    assert not (workspace / scan_id).is_symlink()
    assert not outside.exists()
    assert outside.parent.is_dir()  # only the scan folder goes
    assert not any(p.name.startswith(TRASH_PREFIX) for p in workspace.iterdir())


def test_link_target_without_scan_marks_is_never_touched(tmp_path: Path) -> None:
    """Given a .deleted-* link whose target has no deletion marker (a foreign folder, or a
    link left by the KAN-55 code that removed only links)
    When the trash is purged
    Then only the link goes; the folder stays."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    foreign = tmp_path / "fremd"
    foreign.mkdir()
    (foreign / "wichtig.txt").write_text("bleibt")
    (foreign / SCAN_FILE).write_text("id: x\n")  # a KAN-55 leftover: link only, no marker
    (workspace / f"{TRASH_PREFIX}abc").symlink_to(foreign, target_is_directory=True)

    assert purge_trash(workspace) == 1

    assert (foreign / "wichtig.txt").is_file()
    assert not (workspace / f"{TRASH_PREFIX}abc").is_symlink()


def test_interrupted_link_target_deletion_is_finished_at_start(
    make_client: Callable[..., TestClient], workspace: Path, tmp_path: Path
) -> None:
    """Given a symlinked scan whose deletion a crash cut off after scan.yaml was removed
    (the target still has the .deleting marker and some files)
    When the server starts
    Then the target is removed and the deletion log gets a 'purge' line."""
    workspace.mkdir()
    target = tmp_path / "ziel"
    (target / "flights/f01").mkdir(parents=True)
    (target / "flights/f01/video.mp4").write_bytes(b"v" * 100)
    (target / DELETING_MARKER).touch()
    (workspace / f"{TRASH_PREFIX}abc").symlink_to(target, target_is_directory=True)

    make_client()

    assert not target.exists()
    assert not (workspace / f"{TRASH_PREFIX}abc").is_symlink()
    lines = log_lines(workspace)
    assert [(line["source"], line["complete"]) for line in lines] == [("purge", True)]


def test_link_to_another_scan_in_the_workspace_removes_only_the_link(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan that is a link to another scan of the same workspace
    When the link scan is deleted
    Then only the link goes; the other scan (with its own jobs and lock) stays whole."""
    target = new_scan(client, workspace)
    (workspace / "verweis").symlink_to(workspace / target, target_is_directory=True)

    response = client.delete("/api/scans/verweis")

    assert response.status_code == 200, response.text
    assert not (workspace / "verweis").is_symlink()
    assert (workspace / target / SCAN_FILE).is_file()
    assert not (workspace / target / DELETING_MARKER).exists()


def test_failed_deletion_log_is_reported_with_the_id(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a deletion log that cannot be written (disk full)
    When a scan is deleted
    Then the scan is gone anyway and the answer is 500 server.deletion_log_failed whose cause
    names the deletion id, so the user can note it."""
    scan_id = new_scan(client, workspace)

    def full(_workspace: Path, _record: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(deletion, "append_record", full)

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 500
    assert response.json()["code"] == "server.deletion_log_failed"
    assert "Löschprotokoll: " in response.json()["cause"]
    assert not (workspace / scan_id).exists()
    assert client.get("/api/scans").json() == []


# --- refusal while a job waits or runs ------------------------------------------------------
def test_delete_is_refused_while_a_job_runs_and_logs_nothing(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan whose job runs
    When it is deleted
    Then 409 server.job_conflict, every file stays and the deletion log stays empty; after
    cancelling the job the deletion succeeds."""
    scan_id = new_scan(client, workspace, {"ingest": {"sleep": 30}})
    fill_every_artifact(workspace / scan_id)
    job = submit(client, scan_id)
    wait_for_process(workspace, scan_id, "ingest")

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 409
    assert response.json()["code"] == "server.job_conflict"
    assert (workspace / scan_id / "flights/f01/video.mp4").is_file()
    assert log_lines(workspace) == []
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_for(client, job["id"])["status"] == "cancelled"
    assert client.delete(f"/api/scans/{scan_id}").status_code == 200


# --- incomplete deletion --------------------------------------------------------------------
def test_incomplete_deletion_is_reported_logged_and_finished_at_start(
    make_client: Callable[..., TestClient],
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a scan whose files cannot be removed (rmtree fails)
    When it is deleted
    Then the answer is 500 server.scan_delete_incomplete with cause and remedy, the log says
    complete=false, the scan is no longer listed, and the next server start removes the rest
    and logs it as complete."""
    client = make_client()
    scan_id = new_scan(client, workspace)
    fill_every_artifact(workspace / scan_id)
    monkeypatch.setattr(deletion, "_remove_tree", lambda _path: None)

    response = client.delete(f"/api/scans/{scan_id}")

    assert response.status_code == 500
    assert response.json()["code"] == "server.scan_delete_incomplete"
    deletion_id = log_lines(workspace)[0]["deletion_id"]
    assert response.json()["cause"].endswith(f"Löschprotokoll: {deletion_id}")
    assert any("Abhilfe" in hint for hint in response.json()["hints"])
    assert [line["complete"] for line in log_lines(workspace)] == [False]
    assert client.get("/api/scans").json() == []
    client.__exit__(None, None, None)  # server stops (a second exit by the fixture is a no-op)

    monkeypatch.undo()
    make_client()

    assert not any(p.name.startswith(TRASH_PREFIX) for p in workspace.iterdir())
    lines = log_lines(workspace)
    assert [(line["source"], line["complete"]) for line in lines] == [
        ("api", False),
        ("purge", True),
    ]


def test_secure_delete_overwrites_rows_of_other_job_stores(tmp_path: Path) -> None:
    """Given a job store with jobs of two scans
    When the jobs of one are deleted
    Then its id is not left in the database files, the other scan's jobs stay."""
    store = JobStore(tmp_path / DB_NAME)
    for scan_id in ("geheimer-name", "anderer-scan"):
        store.add(job(os.urandom(6).hex(), scan_id))

    assert store.delete_jobs("geheimer-name") == 1

    assert b"geheimer-name" not in raw_bytes(tmp_path)
    assert [job.scan_id for job in store.jobs()] == ["anderer-scan"]


# --- CLI ------------------------------------------------------------------------------------
def test_cli_delete_with_name_confirmation_removes_everything(tmp_path: Path) -> None:
    """Given a scan with jobs in the workspace and no server running
    When `scan delete` runs and the scan name is typed
    Then nothing of the scan remains, its jobs are gone and the log id is printed."""
    workspace = tmp_path / "ws"
    meta = create_scan(workspace, NAME)
    fill_every_artifact(workspace / meta.id)
    JobStore(workspace / DB_NAME).add(job("a1b2c3", meta.id))

    result = CliRunner().invoke(
        cli_app, ["scan", "delete", meta.id, "--workspace", str(workspace)], input=f"{NAME}\n"
    )

    assert result.exit_code == 0, result.output
    assert "Löschprotokoll:" in result.output and "1 Jobs" in result.output
    assert sorted(p.name for p in workspace.iterdir()) == sorted(
        [DB_NAME, DELETION_LOG, SERVER_LOCK, *(p.name for p in workspace.glob(f"{DB_NAME}-*"))]
    )
    assert meta.id.encode() not in raw_bytes(workspace)
    assert [line["source"] for line in log_lines(workspace)] == ["cli"]


def test_cli_delete_with_wrong_name_deletes_nothing(tmp_path: Path) -> None:
    """Given a scan
    When `scan delete` runs and a different name is typed
    Then it exits 1 with cli.delete_not_confirmed and every file stays."""
    workspace = tmp_path / "ws"
    meta = create_scan(workspace, NAME)

    result = CliRunner().invoke(
        cli_app, ["scan", "delete", meta.id, "--workspace", str(workspace)], input="Wohnung\n"
    )

    assert result.exit_code == 1
    assert "cli.delete_not_confirmed" in result.output
    assert (workspace / meta.id / SCAN_FILE).is_file()
    assert log_lines(workspace) == []


def test_cli_delete_refuses_while_a_server_holds_the_workspace(tmp_path: Path) -> None:
    """Given a running server on the workspace (its lock is held)
    When `scan delete --yes` runs
    Then it exits 1 with cause, remedy and cli.delete_server_running and deletes nothing."""
    workspace = tmp_path / "ws"
    meta = create_scan(workspace, NAME)
    with (workspace / SERVER_LOCK).open("ab") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = CliRunner().invoke(
            cli_app, ["scan", "delete", meta.id, "--workspace", str(workspace), "--yes"]
        )

    assert result.exit_code == 1
    assert "cli.delete_server_running" in result.output and "Abhilfe" in result.output
    assert (workspace / meta.id / SCAN_FILE).is_file()


def test_cli_delete_refuses_a_path_outside_the_workspace(tmp_path: Path) -> None:
    """Given a scan whose directory is linked into the workspace from another disk
    When `scan delete` gets the path of the target instead of the id
    Then it exits 10 with cli.delete_outside_workspace and nothing is deleted or written there
    (the server check and the job history belong to the workspace)."""
    workspace = tmp_path / "ws"
    meta = create_scan(workspace, NAME)
    disk = tmp_path / "platte"
    disk.mkdir()
    (workspace / meta.id).rename(disk / meta.id)
    (workspace / meta.id).symlink_to(disk / meta.id, target_is_directory=True)

    for scan in (str(disk / meta.id), f"../platte/{meta.id}"):
        result = CliRunner().invoke(
            cli_app, ["scan", "delete", scan, "--workspace", str(workspace), "--yes"]
        )
        assert result.exit_code == 10, result.output
        assert "cli.delete_outside_workspace" in result.output

    assert (disk / meta.id / SCAN_FILE).is_file()
    assert sorted(p.name for p in disk.iterdir()) == [meta.id]


def test_cli_delete_accepts_surrounding_spaces_like_the_pwa(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    meta = create_scan(workspace, NAME)
    result = CliRunner().invoke(
        cli_app, ["scan", "delete", meta.id, "--workspace", str(workspace)], input=f" {NAME} \n"
    )
    assert result.exit_code == 0, result.output
    assert not (workspace / meta.id).exists()


def test_cli_delete_of_unknown_scan_exits_10(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli_app, ["scan", "delete", "unbekannt", "--workspace", str(tmp_path), "--yes"]
    )
    assert result.exit_code == 10
