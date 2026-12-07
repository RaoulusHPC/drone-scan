# SPDX-License-Identifier: AGPL-3.0-or-later
"""Storage cleanup of intermediate results (KAN-64, US-049).

AC 1: a command/switch removes frames and intermediate stages after processing; results stay.
AC 2: the freed storage is shown.
Synthetic files only (CLAUDE.md rule 3).
"""

from __future__ import annotations

import fcntl
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
import structlog
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from dronescan.capture.scan import add_flight, create_scan, load_scan
from dronescan.cli import app as cli_app
from dronescan.common.config import load_settings
from dronescan.common.stage import (
    MANIFEST_NAME,
    InputMissingError,
    Manifest,
    Stage,
    StageContext,
    load_manifest,
    mark_cleaned,
    run_stage,
)
from dronescan.export.stage import CompressStage
from dronescan.ingest.stage import FRAMES_DIR, IngestStage
from dronescan.recon.job import PLY_NAME
from dronescan.recon.stage import SPLAT_DIR, WORK_DIR, ReconStage
from dronescan.server import cleanup
from dronescan.server.cleanup import clean_scan, move_intermediates, plan_cleanup
from dronescan.server.queue import SERVER_LOCK
from dronescan.server.scans import TRASH_PREFIX, disk_usage, purge_orphan_flights, scan_status
from dronescan.sfm.stage import COLMAP_DIR, SPARSE_DIR, SfmStage
from tests import test_ingest, test_server
from tests.test_ingest import ingest, make_scan, panning, write_video
from tests.test_server import (
    TIMEOUT_S,
    calls,
    new_scan,
    server_settings,
    submit,
    wait_for,
    wait_for_process,
)
from tests.test_server_scans import add_fake_flight

workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client
# ffmpeg fixtures shared with tests/test_ingest.py
require_ffmpeg = test_ingest.require_ffmpeg
moving_video = test_ingest.moving_video

STAGES = ("ingest", "sfm", "recon", "compress")
INTERMEDIATE = {
    "ingest/f01/frames/000001.jpg": 3000,
    "ingest/f02/frames/000001.jpg": 2000,
    "sfm/colmap/database.db": 1500,
    "sfm/colmap/models/0/points3D.bin": 700,
    "recon/work/undistorted/sparse/cameras.bin": 300,
    "recon/work/attempt-1/checkpoint.pt": 900,
    "recon/splat/scene.ply": 1100,
}
AREAS = {"ingest": 5000, "sfm": 2200, "recon": 2300}
KEPT = (
    "flights/f01/video.mp4",
    "ingest/f01/frames.parquet",
    "ingest/f01/quality.json",
    "sfm/colmap/sparse/0/images.txt",
    "sfm/colmap/logs/mapper.log",
    "sfm/cameras/f01.yaml",
    "recon/work/logs/train-1.log",
    "recon/splat/metrics.json",
    "compress/scene.spz",
    "model/current.json",
    "model/v20261207T120000000000Z-0123abcd/scene.spz",
)


def manifest(stage: str) -> Manifest:
    now = datetime.now(UTC)
    return Manifest(
        stage=stage,
        version="1",
        profile="low_vram_6gb",
        inputs={},
        params={},
        tools={},
        started=now,
        finished=now,
        peak_vram_mb=None,
        status="ok",
        exit_code=0,
    )


def processed_scan(workspace: Path) -> Path:
    """A scan with two flights after a successful pipeline run (synthetic files)."""
    scan_dir = workspace / create_scan(workspace, "Testraum").id
    add_fake_flight(workspace, scan_dir.name)
    add_fake_flight(workspace, scan_dir.name)
    for name, size in INTERMEDIATE.items():
        (scan_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (scan_dir / name).write_bytes(b"x" * size)
    for name in KEPT:
        (scan_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (scan_dir / name).write_bytes(b"keep")
    for stage in STAGES:
        (scan_dir / stage / MANIFEST_NAME).write_text(manifest(stage).model_dump_json())
    return scan_dir


# --- paths: the literal names in the cleanup match the stage modules ------------------
def test_cleanup_paths_match_the_stage_layout() -> None:
    """Given the stage modules, Then the names the cleanup uses are theirs."""
    assert cleanup._FRAMES_DIR == FRAMES_DIR
    assert {path.split("/")[0] for path in cleanup._SFM_PATHS} == {COLMAP_DIR}
    assert f"{SPLAT_DIR}/{PLY_NAME}" == cleanup._RECON_PLY
    assert cleanup._RECON_WORK == WORK_DIR
    assert SPARSE_DIR.split("/")[0] not in {p.split("/")[1] for p in cleanup._SFM_PATHS}
    assert (IngestStage.name, SfmStage.name, ReconStage.name) == tuple(cleanup.AREA_LABELS)


# --- AC 1: intermediate results go, results stay --------------------------------------
def test_cleanup_removes_intermediates_and_keeps_results(workspace: Path) -> None:
    """Given a processed scan
    When it is cleaned
    Then frames, the COLMAP database and models, the training data and the PLY are gone,
    videos, poses, cameras, logs, metrics, the scene and the published model stay, and the
    scan is still ready.
    """
    scan_dir = processed_scan(workspace)

    clean_scan(scan_dir)

    for name in INTERMEDIATE:
        assert not (scan_dir / name).exists(), name
    assert not (scan_dir / "ingest/f01/frames").exists()
    for name in KEPT:
        assert (scan_dir / name).read_bytes() == b"keep", name
    assert not list(scan_dir.glob(f"{TRASH_PREFIX}*"))
    assert scan_status(scan_dir, load_scan(scan_dir).flights, None) == "ready"


def test_cleanup_marks_the_manifests_of_cleaned_stages_only(workspace: Path) -> None:
    """Given a processed scan, When it is cleaned, Then ingest, sfm and recon are marked
    cleaned (status and metrics unchanged) and compress is not."""
    scan_dir = processed_scan(workspace)

    clean_scan(scan_dir)

    for stage in ("ingest", "sfm", "recon"):
        marked = load_manifest(scan_dir / stage / MANIFEST_NAME)
        assert marked is not None and marked.cleaned is not None, stage
        assert marked.status == "ok"
    compress = load_manifest(scan_dir / "compress" / MANIFEST_NAME)
    assert compress is not None and compress.cleaned is None


def test_cleaning_twice_frees_nothing_the_second_time(workspace: Path) -> None:
    """Given a cleaned scan, When it is cleaned again, Then nothing is freed or changed."""
    scan_dir = processed_scan(workspace)
    clean_scan(scan_dir)
    marked = load_manifest(scan_dir / "ingest" / MANIFEST_NAME)

    again = clean_scan(scan_dir)

    assert (again.freed_bytes, again.areas) == (0, {})
    assert load_manifest(scan_dir / "ingest" / MANIFEST_NAME) == marked


def test_crash_after_renaming_is_finished_at_server_start(workspace: Path) -> None:
    """Given a cleanup that renamed the intermediates but crashed before removing them
    When the server starts (purge_orphan_flights)
    Then the leftovers are gone and the manifests are marked (no wrong cache hit)."""
    scan_dir = processed_scan(workspace)

    move_intermediates(scan_dir)  # no finish_cleanup: the crash
    assert list(scan_dir.glob(f"{TRASH_PREFIX}*"))
    purge_orphan_flights(workspace)

    assert not list(scan_dir.glob(f"{TRASH_PREFIX}*"))
    marked = load_manifest(scan_dir / "ingest" / MANIFEST_NAME)
    assert marked is not None and marked.cleaned is not None


# --- AC 2: freed storage --------------------------------------------------------------
def test_freed_bytes_are_reported_per_stage(workspace: Path) -> None:
    """Given a processed scan, When it is cleaned, Then the freed bytes per stage and in
    total equal the removed files and the size afterwards is the scan's disk usage."""
    scan_dir = processed_scan(workspace)
    before = disk_usage(scan_dir)

    def manifests() -> int:
        return sum((scan_dir / stage / MANIFEST_NAME).stat().st_size for stage in STAGES)

    unmarked = manifests()
    result = clean_scan(scan_dir)

    assert result.areas == AREAS
    assert result.freed_bytes == 9500
    assert result.size_bytes == disk_usage(scan_dir)
    # the manifests grew by the cleaned field; all else is the removed bytes
    assert before - result.size_bytes == 9500 - (manifests() - unmarked)
    assert not result.dry_run


def test_dry_run_reports_the_same_and_deletes_nothing(workspace: Path) -> None:
    """Given a processed scan, When the cleanup is only planned, Then it reports what a
    cleanup frees and the scan is unchanged."""
    scan_dir = processed_scan(workspace)
    before = disk_usage(scan_dir)

    plan = plan_cleanup(scan_dir)

    assert (plan.freed_bytes, plan.areas, plan.dry_run) == (9500, AREAS, True)
    assert plan.size_bytes == before == disk_usage(scan_dir)
    assert all((scan_dir / name).exists() for name in INTERMEDIATE)
    unmarked = load_manifest(scan_dir / "ingest" / MANIFEST_NAME)
    assert unmarked is not None and unmarked.cleaned is None


# --- the stage contract: a cleaned manifest is never a cache hit ----------------------
class CountingStage(Stage):
    name: ClassVar[str] = "ingest"
    version: ClassVar[str] = "1"

    def __init__(self) -> None:
        self.runs = 0

    def inputs(self, scan_dir: Path) -> list[Path]:
        return [scan_dir / "video.mp4"]

    def run(self, ctx: StageContext) -> None:
        self.runs += 1
        (ctx.out_dir / "frames").mkdir(exist_ok=True)


def test_cleaned_manifest_is_recomputed_instead_of_skipped(tmp_path: Path) -> None:
    """Given a cached stage result that a cleanup marked
    When the stage runs again with the same inputs
    Then it is recomputed (not skipped) and the new manifest is no longer marked."""
    (tmp_path / "video.mp4").write_bytes(b"video")
    stage, settings = CountingStage(), load_settings()
    run_stage(stage, tmp_path, settings)
    assert run_stage(stage, tmp_path, settings).skipped
    assert mark_cleaned(tmp_path / "ingest" / MANIFEST_NAME, datetime.now(UTC))

    result = run_stage(stage, tmp_path, settings)

    assert (result.skipped, stage.runs) == (False, 2)
    assert result.manifest.cleaned is None


def test_mark_cleaned_skips_missing_and_marked_manifests(tmp_path: Path) -> None:
    path = tmp_path / MANIFEST_NAME
    assert not mark_cleaned(path, datetime.now(UTC))
    path.write_text(manifest("ingest").model_dump_json())
    assert mark_cleaned(path, datetime.now(UTC))
    assert not mark_cleaned(path, datetime.now(UTC))


@pytest.mark.parametrize(
    ("stage", "cleaned"),
    [
        (SfmStage(), "ingest"),
        (ReconStage(), "sfm"),
        (ReconStage(), "ingest"),
        (CompressStage(), "recon"),
    ],
)
def test_following_stage_alone_exits_10_after_a_cleanup(
    workspace: Path, stage: Stage, cleaned: str
) -> None:
    """Given a cleaned scan, When a following stage is started alone
    Then it refuses with exit 10 and common.input_cleaned (the whole pipeline must run)."""
    scan_dir = processed_scan(workspace)
    mark_cleaned(scan_dir / cleaned / MANIFEST_NAME, datetime.now(UTC))

    with pytest.raises(InputMissingError) as exc:
        stage.inputs(scan_dir)

    assert exc.value.code == "common.input_cleaned"
    assert "Abhilfe" in exc.value.hints[0]


def test_compress_after_a_real_cleanup_names_the_cleanup(workspace: Path) -> None:
    """Given a cleaned scan (the PLY is gone), When compress is started alone
    Then it exits 10 with common.input_cleaned, not with 'recon missing'."""
    scan_dir = processed_scan(workspace)
    clean_scan(scan_dir)

    with pytest.raises(InputMissingError) as exc:
        CompressStage().inputs(scan_dir)

    assert exc.value.code == "common.input_cleaned"


def test_failed_rename_removes_what_was_moved_already(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a rename that fails after the first entry, When the cleanup runs
    Then it raises, no .deleted-* entry is left behind and the manifests stay marked."""
    scan_dir = processed_scan(workspace)
    real = cleanup.into_trash
    done: list[Path] = []

    def flaky(scan: Path, path: Path) -> Path:
        if done:
            raise PermissionError("busy")
        done.append(path)
        return real(scan, path)

    monkeypatch.setattr(cleanup, "into_trash", flaky)

    with pytest.raises(OSError):
        clean_scan(scan_dir)

    assert not list(scan_dir.glob(f"{TRASH_PREFIX}*"))
    assert not done[0].exists()
    marked = load_manifest(scan_dir / "ingest" / MANIFEST_NAME)
    assert marked is not None and marked.cleaned is not None


@pytest.mark.usefixtures("require_ffmpeg")
def test_new_flight_after_cleanup_recomputes_all_frames(tmp_path: Path, moving_video: Path) -> None:
    """KAN-38 runs in parallel: Given an ingested scan that was cleaned
    When a second flight is added and ingest runs
    Then ingest runs again (not cached), both flights have frames again, the manifest is
    no longer marked and sfm accepts its inputs (the next job is a clean complete rerun)."""
    scan_dir = make_scan(tmp_path, moving_video)
    assert ingest(scan_dir).exit_code == 0
    (scan_dir / "sfm" / "colmap").mkdir(parents=True)
    (scan_dir / "sfm" / "colmap" / "database.db").write_bytes(b"db")
    (scan_dir / "sfm" / MANIFEST_NAME).write_text(manifest("sfm").model_dump_json())
    clean_scan(scan_dir)
    assert not (scan_dir / "ingest" / "f01" / FRAMES_DIR).exists()
    second = write_video(tmp_path / "zweiter.mp4", panning(3 * 30, step=5))
    add_flight(scan_dir, second)

    result = ingest(scan_dir)

    assert (result.exit_code, result.skipped) == (0, False)
    assert result.manifest.cleaned is None
    for flight in ("f01", "f02"):
        assert any((scan_dir / "ingest" / flight / FRAMES_DIR).iterdir()), flight
    assert SfmStage().inputs(scan_dir)  # no exit 10: ingest is fresh
    sfm = load_manifest(scan_dir / "sfm" / MANIFEST_NAME)
    assert sfm is not None and sfm.cleaned is not None  # sfm is recomputed, not reused


# --- API ------------------------------------------------------------------------------
def api_scan(client: TestClient, workspace: Path) -> str:
    """A scan processed by a (fake) job, plus synthetic intermediate files."""
    scan_id = new_scan(client, workspace, {"compress": {"files": {"scene.spz": "spz"}}})
    add_fake_flight(workspace, scan_id)
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "succeeded"
    for name, size in INTERMEDIATE.items():
        (workspace / scan_id / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / scan_id / name).write_bytes(b"x" * size)
    return scan_id


def test_api_dry_run_then_cleanup_reports_freed_bytes(client: TestClient, workspace: Path) -> None:
    """Given a processed scan
    When the dry run and then the cleanup are requested
    Then both report the freed bytes per stage, the scan stays ready with its model,
    and the overview shows the smaller size."""
    scan_id = api_scan(client, workspace)
    url = f"/api/scans/{scan_id}/cleanup"

    plan = client.get(url)
    assert plan.status_code == 200, plan.text
    assert (plan.json()["freed_bytes"], plan.json()["dry_run"]) == (9500, True)
    assert (workspace / scan_id / "ingest/f01/frames/000001.jpg").exists()

    with structlog.testing.capture_logs() as events:
        done = client.post(url)

    assert done.status_code == 200, done.text
    body = done.json()
    assert (body["freed_bytes"], body["areas"], body["dry_run"]) == (9500, AREAS, False)
    entry = {s["id"]: s for s in client.get("/api/scans").json()}[scan_id]
    assert entry["status"] == "ready" and entry["model"] is not None
    assert entry["size_bytes"] == body["size_bytes"]
    model = client.get(f"/api/scans/{scan_id}/model").json()
    assert client.get(f"/api/scans/{scan_id}/model/{model['version']}/scene.spz").status_code == 200
    # no scan ids or paths in the log (scan ids are slugs of names)
    cleaned = [e for e in events if e["event"] == "scan_cleaned"]
    assert cleaned and all(scan_id not in repr(e) for e in events)


def test_api_cleanup_is_refused_while_a_job_runs(client: TestClient, workspace: Path) -> None:
    """Given a scan with a running job, When the cleanup is requested
    Then it answers 409 server.job_conflict and nothing is removed."""
    scan_id = api_scan(client, workspace)
    (workspace / scan_id / "fake.json").write_text('{"ingest": {"sleep": 30}}')
    job = submit(client, scan_id)
    wait_for(client, job["id"], {"running"})

    response = client.post(f"/api/scans/{scan_id}/cleanup")

    assert response.status_code == 409
    assert response.json()["code"] == "server.job_conflict"
    assert (workspace / scan_id / "sfm/colmap/database.db").exists()
    (workspace / scan_id / "release").touch()
    wait_for(client, job["id"])


def test_api_cleanup_failure_is_500_with_remedy(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given files that cannot be renamed, When the cleanup is requested
    Then it answers 500 server.cleanup_failed with a remedy."""
    scan_id = api_scan(client, workspace)
    monkeypatch.setattr(cleanup, "into_trash", _fail)

    response = client.post(f"/api/scans/{scan_id}/cleanup")

    assert response.status_code == 500
    assert response.json()["code"] == "server.cleanup_failed"
    assert response.json()["hints"][0].startswith("Abhilfe")


def _fail(*_: object) -> Path:
    raise PermissionError("busy")


def test_api_does_not_lock_the_server_while_deleting(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lessons learned KAN-85: Given a cleanup whose deletion hangs
    When the overview is requested and a job is submitted meanwhile
    Then both are answered (the deletion holds neither the queue lock nor the scan lock)."""
    scan_id = api_scan(client, workspace)
    deleting, release = threading.Event(), threading.Event()
    real = cleanup.remove_trash

    def slow(path: Path) -> None:
        deleting.set()
        release.wait(TIMEOUT_S)
        real(path)

    monkeypatch.setattr(cleanup, "remove_trash", slow)
    answer: list[int] = []
    worker = threading.Thread(
        target=lambda: answer.append(client.post(f"/api/scans/{scan_id}/cleanup").status_code)
    )
    worker.start()
    try:
        assert deleting.wait(TIMEOUT_S)
        assert client.get("/api/scans").status_code == 200
        job = submit(client, scan_id)
    finally:
        release.set()
        worker.join(TIMEOUT_S)
    assert answer == [200]
    assert wait_for(client, job["id"])["status"] == "succeeded"


def test_resume_after_a_cleanup_starts_over(client: TestClient, workspace: Path) -> None:
    """Given a job cancelled during recon (ingest and sfm finished) and a cleanup afterwards
    When the job is resumed
    Then it starts again with ingest instead of failing in recon (clean complete rerun)."""
    scan_id = new_scan(client, workspace, {"recon": {"sleep": 60}})
    add_fake_flight(workspace, scan_id)
    job_id = submit(client, scan_id)["id"]
    wait_for_process(workspace, scan_id, "recon")
    client.post(f"/api/jobs/{job_id}/cancel")
    wait_for(client, job_id)
    (workspace / scan_id / "fake.json").write_text('{"compress": {"files": {"scene.spz": "x"}}}')
    (workspace / scan_id / "ingest/f01/frames").mkdir(parents=True)
    assert client.post(f"/api/scans/{scan_id}/cleanup").status_code == 200

    resumed = client.post(f"/api/jobs/{job_id}/resume").json()
    job = wait_for(client, job_id)

    assert (resumed["stages_done"], job["status"]) == (0, "succeeded")
    stages = [c.split()[0] for c in calls(workspace, scan_id)]
    assert stages == ["ingest", "sfm", "recon", "ingest", "sfm", "recon", "compress"]


def test_resume_without_a_cleanup_keeps_its_place(client: TestClient, workspace: Path) -> None:
    """Given a cancelled job and no cleanup, When it is resumed, Then finished stages stay done."""
    scan_id = new_scan(client, workspace, {"recon": {"sleep": 60}})
    job_id = submit(client, scan_id)["id"]
    wait_for_process(workspace, scan_id, "recon")
    client.post(f"/api/jobs/{job_id}/cancel")
    wait_for(client, job_id)
    (workspace / scan_id / "fake.json").write_text("{}")

    assert client.post(f"/api/jobs/{job_id}/resume").json()["stages_done"] == 2
    wait_for(client, job_id)


def test_api_cleanup_of_unknown_scan_is_404(client: TestClient) -> None:
    for method in (client.get, client.post):
        response = method("/api/scans/unbekannt/cleanup")
        assert response.status_code == 404
        assert response.json()["code"] == "server.scan_not_found"


@pytest.mark.parametrize("enabled", [True, False])
def test_switch_cleans_after_each_successful_job(
    make_client: Callable[..., TestClient], workspace: Path, enabled: bool
) -> None:
    """Given server.cleanup_after_job on (or off)
    When a job succeeds
    Then its intermediate results are removed after publishing (or kept) and the model is
    published either way."""
    frames = {"f01/frames/000001.jpg": "jpg"}
    client = make_client(server_settings(cleanup_after_job=enabled))
    scan_id = new_scan(
        client,
        workspace,
        {"ingest": {"files": frames}, "compress": {"files": {"scene.spz": "spz"}}},
    )
    add_fake_flight(workspace, scan_id)

    job = wait_for(client, submit(client, scan_id)["id"])

    assert job["status"] == "succeeded"
    assert (workspace / scan_id / "ingest/f01/frames").exists() is not enabled
    assert client.get(f"/api/scans/{scan_id}/model").status_code == 200
    marked = load_manifest(workspace / scan_id / "ingest" / MANIFEST_NAME)
    assert marked is not None and (marked.cleaned is not None) is enabled


def test_switch_failure_only_warns(
    make_client: Callable[..., TestClient], workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given the switch on and files that cannot be renamed, When a job succeeds
    Then it stays succeeded with a warning and the model is published."""
    client = make_client(server_settings(cleanup_after_job=True))
    scan_id = new_scan(
        client,
        workspace,
        {"ingest": {"files": {"f01/frames/1.jpg": "x"}}, "compress": {"files": {"scene.spz": "x"}}},
    )
    add_fake_flight(workspace, scan_id)
    monkeypatch.setattr(cleanup, "into_trash", _fail)

    job = wait_for(client, submit(client, scan_id)["id"])

    assert job["status"] == "succeeded"
    assert any("Zwischenstände konnten nicht gelöscht werden" in w for w in job["warnings"])
    assert client.get(f"/api/scans/{scan_id}/model").status_code == 200


def test_switch_is_off_in_the_shipped_profiles() -> None:
    """PM decision 07.12.2026: a later full-quality run must not lose its cache."""
    for profile in ("low_vram_6gb", "default_8gb", "preview_6gb", "preview_8gb"):
        assert load_settings(profile).server.cleanup_after_job is False


# --- CLI ------------------------------------------------------------------------------
def run_cli(*args: str) -> Any:
    return CliRunner().invoke(cli_app, list(args))


def test_cli_clean_shows_freed_storage(workspace: Path) -> None:
    """Given a processed scan, When `scan clean --dry-run` and then `scan clean` run
    Then the dry run lists what would be freed and deletes nothing, the cleanup frees it
    and shows the freed storage per stage and the new size."""
    scan_dir = processed_scan(workspace)

    dry = run_cli("scan", "clean", scan_dir.name, "--workspace", str(workspace), "--dry-run")
    assert dry.exit_code == 0, dry.output
    assert "Würde freigeben: 10 kB" in dry.output  # like the PWA: 1024-based, kB below 1 MB
    assert (scan_dir / "sfm/colmap/database.db").exists()

    done = run_cli("scan", "clean", scan_dir.name, "--workspace", str(workspace))

    assert done.exit_code == 0, done.output
    assert "Freigegeben: 10 kB" in done.output
    assert "Einzelbilder (ingest): 5 kB" in done.output
    assert "Speicherbedarf jetzt:" in done.output
    assert not (scan_dir / "sfm/colmap/database.db").exists()
    again = run_cli("scan", "clean", scan_dir.name, "--workspace", str(workspace))
    assert "Keine Zwischenstände vorhanden" in again.output


def test_cli_clean_refuses_while_a_server_holds_the_workspace(workspace: Path) -> None:
    """Given a running server on the workspace (its lock is held)
    When `scan clean` runs Then it exits 1 with cause, remedy and code and deletes nothing."""
    scan_dir = processed_scan(workspace)
    with (workspace / SERVER_LOCK).open("ab") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run_cli("scan", "clean", scan_dir.name, "--workspace", str(workspace))

    assert result.exit_code == 1
    assert "cli.cleanup_server_running" in result.output
    assert "Abhilfe" in result.output
    assert (scan_dir / "sfm/colmap/database.db").exists()


def test_cli_clean_failure_exits_1_with_remedy(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scan_dir = processed_scan(workspace)
    monkeypatch.setattr(cleanup, "into_trash", _fail)

    result = run_cli("scan", "clean", scan_dir.name, "--workspace", str(workspace))

    assert result.exit_code == 1
    assert "server.cleanup_failed" in result.output and "Abhilfe" in result.output


def test_cli_clean_of_unknown_scan_exits_10(workspace: Path) -> None:
    result = run_cli("scan", "clean", "unbekannt", "--workspace", str(workspace))
    assert result.exit_code == 10
