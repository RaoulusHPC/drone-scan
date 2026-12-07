# SPDX-License-Identifier: AGPL-3.0-or-later
"""Last model stays walkable while the scan is recomputed (KAN-91).

AC 1: while a job waits or runs, the last successful model opens (with its date).
AC 2: the published scene and quality report switch only after a successful job; a failed
      or cancelled job leaves the old one.
AC 3: a scan without a successful model behaves as before.
AC 4: an open viewer never loads a half written file (versions are immutable, the pointer
      switches atomically, the previous version stays).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dronescan.common.stage import MANIFEST_NAME
from dronescan.server import published
from dronescan.server.published import (
    CURRENT,
    MODEL_DIR,
    current_model,
    publish,
)
from tests import test_server
from tests.test_server import new_scan, submit, wait_for, wait_for_process
from tests.test_server_scans import add_fake_flight, scans_by_id

LOCK = published.LOCK_FILE
workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client


def fake(scene: str, **sfm: Any) -> dict[str, Any]:
    return {"compress": {"files": {"scene.spz": scene}}, "sfm": sfm}


def set_fake(workspace: Path, scan_id: str, spec: dict[str, Any]) -> None:
    """New stage behaviour for the next job; also forgets the stage calls of earlier jobs, so
    that ``wait_for_process`` waits for a process of the next job, not an old log line."""
    (workspace / scan_id / "fake.json").write_text(json.dumps(spec))
    (workspace / scan_id / "calls.log").unlink(missing_ok=True)


def model_of(client: TestClient, scan_id: str) -> dict[str, Any] | None:
    entry: dict[str, Any] | None = scans_by_id(client)[scan_id]["model"]  # type: ignore[assignment]
    return entry


def scene_of(client: TestClient, scan_id: str, version: str) -> bytes:
    response = client.get(f"/api/scans/{scan_id}/model/{version}/scene.spz")
    assert response.status_code == 200, response.text
    content: bytes = response.content
    return content


def built_scan(client: TestClient, workspace: Path, scene: str = "alt") -> tuple[str, str]:
    """A scan with one flight and a successfully published model; returns (scan, version)."""
    scan_id = new_scan(client, workspace, fake(scene))
    add_fake_flight(workspace, scan_id, datetime.now(UTC) - timedelta(hours=1))
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "succeeded"
    model = model_of(client, scan_id)
    assert model is not None
    return scan_id, model["version"]


# --- AC 3: no model --------------------------------------------------------------------------
def test_scan_without_model_has_none(client: TestClient, workspace: Path) -> None:
    """Given a scan with a flight whose only job failed
    When the list, the model and a model file are requested
    Then the summary has no model, and both requests are 404 server.model_not_found.
    """
    scan_id = new_scan(client, workspace, {"sfm": {"exit": 20}})
    add_fake_flight(workspace, scan_id)
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "failed"

    assert scans_by_id(client)[scan_id]["status"] == "failed"
    assert model_of(client, scan_id) is None
    response = client.get(f"/api/scans/{scan_id}/model")
    assert (response.status_code, response.json()["code"]) == (404, "server.model_not_found")
    response = client.get(f"/api/scans/{scan_id}/model/v20261206T000000000000Z-0000aaaa/scene.spz")
    assert (response.status_code, response.json()["code"]) == (404, "server.model_not_found")


# --- AC 2: publication after success --------------------------------------------------------
def test_success_publishes_scene_and_quality(client: TestClient, workspace: Path) -> None:
    """Given a scan whose job succeeds
    When the model is requested
    Then it carries the compress date, and its scene and quality report are served from the
    published copy (also after the compress result was removed).
    """
    scan_id, version = built_scan(client, workspace, "szene-1")
    compress = json.loads((workspace / scan_id / "compress" / MANIFEST_NAME).read_text())
    ingest = json.loads((workspace / scan_id / "ingest" / MANIFEST_NAME).read_text())

    model = client.get(f"/api/scans/{scan_id}/model").json()
    assert model["version"] == version
    assert datetime.fromisoformat(model["finished"]) == datetime.fromisoformat(compress["finished"])
    (workspace / scan_id / "compress" / "scene.spz").unlink()
    assert scene_of(client, scan_id, version) == b"szene-1"
    quality = client.get(f"/api/scans/{scan_id}/model/{version}/quality.json")
    assert quality.status_code == 200
    assert quality.json() == ingest


# --- AC 1/2: old model while a job waits, runs, fails or is cancelled ----------------------
def test_old_model_stays_while_running_failed_and_cancelled(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan with a published model and a new flight
    When a recomputation runs, then fails, then is cancelled
    Then the old model stays listed and served the whole time, the status shows the job.
    """
    scan_id, version = built_scan(client, workspace, "alt")
    add_fake_flight(workspace, scan_id)

    set_fake(workspace, scan_id, fake("neu", sleep=30))
    job = submit(client, scan_id)
    wait_for_process(workspace, scan_id, "sfm")
    assert scans_by_id(client)[scan_id]["status"] == "running"
    assert model_of(client, scan_id) == client.get(f"/api/scans/{scan_id}/model").json()
    assert model_of(client, scan_id)["version"] == version  # type: ignore[index]
    assert scene_of(client, scan_id, version) == b"alt"
    (workspace / scan_id / "release").touch()
    assert wait_for(client, job["id"])["status"] == "succeeded"
    (workspace / scan_id / "release").unlink()

    # the run above published "neu"; build a fresh base for the failure cases
    current = model_of(client, scan_id)
    assert current is not None and current["version"] != version
    add_fake_flight(workspace, scan_id)
    set_fake(workspace, scan_id, {"compress": {"exit": 1}})
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "failed"
    assert model_of(client, scan_id) == current
    assert scene_of(client, scan_id, current["version"]) == b"neu"

    set_fake(workspace, scan_id, fake("abgebrochen", sleep=30))
    job = submit(client, scan_id)
    wait_for_process(workspace, scan_id, "sfm")
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    assert wait_for(client, job["id"])["status"] == "cancelled"
    assert model_of(client, scan_id) == current
    assert scene_of(client, scan_id, current["version"]) == b"neu"


def test_success_switches_and_keeps_the_previous_version(
    client: TestClient, workspace: Path
) -> None:
    """Given a published model
    When two more jobs succeed
    Then the newest is current, the one before it is still served (a viewer may be loading it)
    and older versions are removed.
    """
    scan_id, first = built_scan(client, workspace, "eins")
    versions = [first]
    for scene in ("zwei", "drei"):
        add_fake_flight(workspace, scan_id)
        set_fake(workspace, scan_id, fake(scene))
        assert wait_for(client, submit(client, scan_id)["id"])["status"] == "succeeded"
        model = model_of(client, scan_id)
        assert model is not None
        versions.append(model["version"])

    assert scans_by_id(client)[scan_id]["status"] == "ready"
    assert len(set(versions)) == 3
    assert scene_of(client, scan_id, versions[2]) == b"drei"
    assert scene_of(client, scan_id, versions[1]) == b"zwei"
    gone = client.get(f"/api/scans/{scan_id}/model/{versions[0]}/scene.spz")
    assert gone.status_code == 404
    names = sorted(p.name for p in (workspace / scan_id / MODEL_DIR).iterdir())
    assert names == sorted([CURRENT, LOCK, versions[1], versions[2]])


def test_failed_publication_fails_the_job_and_keeps_the_old_model(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a published model and a disk that refuses the copy of the new one
    When the next job succeeds in all stages
    Then the job fails with server.publish_failed and the old model stays current.
    """
    scan_id, version = built_scan(client, workspace, "alt")
    add_fake_flight(workspace, scan_id)
    set_fake(workspace, scan_id, fake("neu"))

    def full_disk(source: Path, target: Path) -> None:
        target.write_bytes(b"ha")  # half written
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(published, "_copy_synced", full_disk)
    job = wait_for(client, submit(client, scan_id)["id"])

    assert (job["status"], job["error_code"]) == ("failed", "server.publish_failed")
    assert model_of(client, scan_id)["version"] == version  # type: ignore[index]
    assert scene_of(client, scan_id, version) == b"alt"
    leftovers = [p.name for p in (workspace / scan_id / MODEL_DIR).iterdir()]
    assert sorted(leftovers) == sorted([CURRENT, LOCK, version])


# --- AC 4 and publication details -----------------------------------------------------------
def write_compress(scan_dir: Path, scene: bytes, finished: datetime) -> None:
    out = scan_dir / "compress"
    out.mkdir(parents=True, exist_ok=True)
    (out / "scene.spz").write_bytes(scene)
    manifest: dict[str, Any] = {
        "stage": "compress",
        "version": "1",
        "profile": "-",
        "inputs": {},
        "params": {},
        "tools": {},
        "started": finished.isoformat(),
        "finished": finished.isoformat(),
        "peak_vram_mb": None,
        "status": "ok",
        "exit_code": 0,
        "error": None,
        "error_code": None,
        "warnings": [],
        "hints": [],
    }
    (out / MANIFEST_NAME).write_text(json.dumps(manifest))


def test_cli_result_is_published_at_the_next_start_never_in_a_request(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a published model and a newer compress result from the CLI (or a scan from before
    KAN-91), written while the server runs
    When the scan list and the model are requested, and then the server restarts
    Then the requests publish nothing: the ready scan has no model (the page opens the stage
    results as before); after the restart the CLI result is the published model.
    """
    first = make_client()
    scan_id, version = built_scan(first, workspace, "alt")
    write_compress(workspace / scan_id, b"cli", datetime.now(UTC))

    entry = scans_by_id(first)[scan_id]
    assert (entry["status"], entry["model"]) == ("ready", None)
    assert first.get(f"/api/scans/{scan_id}/model").status_code == 404
    versions = [p.name for p in (workspace / scan_id / MODEL_DIR).iterdir() if p.is_dir()]
    assert versions == [version]  # nothing copied by the requests
    first.__exit__(None, None, None)

    second = make_client()
    model = model_of(second, scan_id)
    assert model is not None and model["version"] != version
    assert scene_of(second, scan_id, model["version"]) == b"cli"
    assert scene_of(second, scan_id, version) == b"alt"  # previous version kept


def test_scan_size_counts_the_published_versions(client: TestClient, workspace: Path) -> None:
    """Given a scan with a published model (copy of the scene)
    When the list is requested
    Then its size includes the model directory.
    """
    scan_id, version = built_scan(client, workspace, "x" * 50_000)
    size = scans_by_id(client)[scan_id]["size_bytes"]
    assert isinstance(size, int)
    assert size >= 2 * 50_000  # compress/scene.spz plus model/<version>/scene.spz
    assert (workspace / scan_id / MODEL_DIR / version / "scene.spz").stat().st_size == 50_000


def test_publish_does_not_switch_when_compress_changes_during_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a compress result and a new compress run that finishes while it is copied
    When it is published
    Then nothing is switched and no temporary directory remains.
    """
    scan_dir = tmp_path / "scan"
    write_compress(scan_dir, b"a", datetime(2026, 12, 6, 10, tzinfo=UTC))
    copy = published._copy_synced

    def copy_then_rerun(source: Path, target: Path) -> None:
        copy(source, target)
        write_compress(scan_dir, b"b", datetime(2026, 12, 6, 11, tzinfo=UTC))

    monkeypatch.setattr(published, "_copy_synced", copy_then_rerun)
    assert publish(scan_dir) is None
    assert current_model(scan_dir) is None
    assert [p.name for p in (scan_dir / MODEL_DIR).iterdir()] == [LOCK]


def test_publish_is_idempotent_and_cleans_leftovers(tmp_path: Path) -> None:
    """Given a published model and a temporary directory of an interrupted publication
    When the same compress result is published again and then a newer one
    Then the first call changes nothing, the second switches and removes the leftover.
    """
    scan_dir = tmp_path / "scan"
    write_compress(scan_dir, b"a", datetime(2026, 12, 6, 10, tzinfo=UTC))
    first = publish(scan_dir)
    assert first is not None
    assert publish(scan_dir) == first
    (scan_dir / MODEL_DIR / ".tmp-crash").mkdir()
    (scan_dir / MODEL_DIR / ".tmp-crash" / "scene.spz").write_bytes(b"h")

    write_compress(scan_dir, b"b", datetime(2026, 12, 6, 11, tzinfo=UTC))
    second = publish(scan_dir)

    assert second is not None and second.version > first.version
    assert current_model(scan_dir) == second
    assert not (scan_dir / MODEL_DIR / ".tmp-crash").exists()
    assert (scan_dir / MODEL_DIR / second.version / "scene.spz").read_bytes() == b"b"
    assert not (scan_dir / MODEL_DIR / second.version / "quality.json").exists()  # no ingest


@pytest.mark.parametrize(
    "path",
    [
        "model/..%2F..%2Fscan.yaml/scene.spz",
        "model/v20261206T000000000000Z-0000aaaa/manifest.json",
        "model/current.json/scene.spz",
        "model/../model/v20261206T000000000000Z-0000aaaa/scene.spz",
        "model/v20261206T000000000000Z-0000aaaa%2F..%2F..%2Fscan.yaml/scene.spz",
        "model/%2E%2E/scene.spz",
        "model/v20261206T000000000000Z-0000aaaa%00/scene.spz",
        "model/V20261206T000000000000Z-0000AAAA/scene.spz",
        "model/v20261206T000000000000Z-0000aaaa /scene.spz",
        "model/.tmp-abc/scene.spz",
        "model/v20261206T000000000000Z-0000aaaa/..%2Fcurrent.json",
    ],
)
def test_only_versioned_model_files_are_served(
    client: TestClient, workspace: Path, path: str
) -> None:
    """Given a scan with a published model
    When anything but scene.spz or quality.json of a version is requested
    Then the answer is 404.
    """
    scan_id, _ = built_scan(client, workspace)
    assert client.get(f"/api/scans/{scan_id}/{path}").status_code == 404


def test_removing_a_flight_drops_the_published_model(client: TestClient, workspace: Path) -> None:
    """Given a published model that contains flight f01 (the flight may be removed for privacy)
    When f01 is removed
    Then the model is gone: no summary entry, 404 for the model and its old version.
    """
    scan_id, version = built_scan(client, workspace)

    assert client.delete(f"/api/scans/{scan_id}/flights/f01").status_code == 204

    assert model_of(client, scan_id) is None
    assert client.get(f"/api/scans/{scan_id}/model").status_code == 404
    assert client.get(f"/api/scans/{scan_id}/model/{version}/scene.spz").status_code == 404
    assert not (workspace / scan_id / MODEL_DIR).exists()


def test_interrupted_job_keeps_the_old_model(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a published model and a recomputation that runs while the server stops
    When the server starts again
    Then the job is interrupted and the old model is still current and served.
    """
    first = make_client()
    scan_id, version = built_scan(first, workspace, "alt")
    add_fake_flight(workspace, scan_id)
    set_fake(workspace, scan_id, fake("neu", sleep=30))
    job = submit(first, scan_id)
    wait_for_process(workspace, scan_id, "sfm")
    first.__exit__(None, None, None)  # server stops: the running job is interrupted

    second = make_client()
    assert second.get(f"/api/jobs/{job['id']}").json()["status"] == "interrupted"
    assert scans_by_id(second)[scan_id]["status"] == "interrupted"
    assert model_of(second, scan_id)["version"] == version  # type: ignore[index]
    assert scene_of(second, scan_id, version) == b"alt"


def test_an_orphan_version_never_evicts_the_previous_one(tmp_path: Path) -> None:
    """Given two published versions and a version directory a crash left before current.json
    was switched
    When a newer compress result is published
    Then the orphan goes, the previous (now former current) and the new version stay.
    """
    scan_dir = tmp_path / "scan"
    write_compress(scan_dir, b"a", datetime(2026, 12, 6, 10, tzinfo=UTC))
    first = publish(scan_dir)
    write_compress(scan_dir, b"b", datetime(2026, 12, 6, 11, tzinfo=UTC))
    second = publish(scan_dir)
    assert first is not None and second is not None
    orphan = scan_dir / MODEL_DIR / "v20261206T115900000000Z-deadbeef"
    orphan.mkdir()
    (orphan / "scene.spz").write_bytes(b"crash")

    write_compress(scan_dir, b"c", datetime(2026, 12, 6, 12, tzinfo=UTC))
    third = publish(scan_dir)

    assert third is not None
    versions = {p.name for p in (scan_dir / MODEL_DIR).iterdir() if p.is_dir()}
    assert versions == {second.version, third.version}


@pytest.mark.parametrize(
    "version",
    [
        "..",
        ".",
        "",
        "current.json",
        ".tmp-x",
        "V20261206T000000000000Z-0000AAAA",
        "v20261206T000000000000Z-0000aaaa/..",
        "v20261206T000000000000Z-0000aaaa\n",
        "../v1",
    ],
)
def test_model_file_rejects_every_version_that_is_not_the_fixed_form(
    tmp_path: Path, version: str
) -> None:
    """Given a scan directory in which a file exists under the requested path
    When a version that is not exactly v<timestamp>Z-<8 hex> is asked for
    Then no path is returned (the file is never served).
    """
    target = tmp_path / MODEL_DIR / version / "scene.spz"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")
    assert published.model_file(tmp_path, version, "scene.spz") is None


# --- KAN-100: preview marking ----------------------------------------------------------------
def test_preview_model_is_marked_and_replaced_by_the_full_one(
    client: TestClient, workspace: Path
) -> None:
    """Given a scan computed as a quick preview
    When the scans are listed, then the full quality is computed
    Then the first model is marked as preview; the full run publishes a new version without
    the mark, while the preview version stays served (an open viewer keeps it).
    """
    scan_id = new_scan(client, workspace, fake("vorschau"))
    add_fake_flight(workspace, scan_id)
    assert wait_for(client, submit(client, scan_id, preview=True)["id"])["status"] == "succeeded"
    preview = model_of(client, scan_id)
    assert preview is not None and preview["preview"] is True
    assert client.get(f"/api/scans/{scan_id}/model").json()["preview"] is True

    set_fake(workspace, scan_id, fake("voll"))
    assert wait_for(client, submit(client, scan_id)["id"])["status"] == "succeeded"

    full = model_of(client, scan_id)
    assert full is not None and full["preview"] is False
    assert full["version"] != preview["version"]
    assert scene_of(client, scan_id, full["version"]) == b"voll"
    assert scene_of(client, scan_id, preview["version"]) == b"vorschau"


def test_model_without_preview_field_reads_as_full(tmp_path: Path) -> None:
    """Given a current.json written before KAN-100 (no preview field)
    When it is read
    Then the model counts as full quality.
    """
    version = "v20261206T000000000000Z-0000aaaa"
    models = tmp_path / MODEL_DIR
    (models / version).mkdir(parents=True)
    (models / version / "scene.spz").write_bytes(b"x")
    (models / CURRENT).write_text(
        json.dumps({"version": version, "finished": "2026-12-06T00:00:00Z"})
    )

    model = current_model(tmp_path)

    assert model is not None and model.preview is False
