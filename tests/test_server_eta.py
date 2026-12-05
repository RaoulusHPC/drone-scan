# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remaining-time estimate of pipeline jobs (KAN-53, US-038).

AC: "Fortschritt mit geschätzter Restzeit" – the server estimates each stage from the video
length of the scan; earlier runs with the same profile correct the start values.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dronescan.capture.scan import SCAN_FILE, FlightMeta, ScanMeta
from dronescan.common.config import StageEta, available_profiles, load_settings
from dronescan.server.eta import estimate_stages, remaining_s, video_seconds
from dronescan.server.queue import PIPELINE

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
MODEL = {
    "ingest": StageEta(fixed_s=10, per_video_s=1),
    "recon": StageEta(fixed_s=100, per_video_s=0),
}


def flight(index: int, duration_s: float, added: datetime = T0) -> FlightMeta:
    return FlightMeta(
        id=f"f{index:02d}",
        source_name=f"flug{index}.mp4",
        sha256="0" * 64,
        added=added,
        width=1920,
        height=1080,
        display_width=1920,
        display_height=1080,
        rotation=0,
        fps=30.0,
        duration_s=duration_s,
        codec="h264",
    )


def write_scan(workspace: Path, scan_id: str, *flights: FlightMeta) -> Path:
    path = workspace / scan_id
    path.mkdir(parents=True)
    meta = ScanMeta(id=scan_id, name=scan_id, created=T0, flights=list(flights))
    (path / SCAN_FILE).write_text(meta.model_dump_json())
    return path


def write_manifest(
    scan: Path,
    stage: str,
    seconds: float,
    profile: str = "low_vram_6gb",
    status: str = "ok",
    started: datetime = T0 + timedelta(hours=1),
) -> None:
    (scan / stage).mkdir(exist_ok=True)
    manifest: dict[str, object] = {
        "stage": stage,
        "version": "1",
        "profile": profile,
        "inputs": {},
        "params": {},
        "tools": {},
        "started": started.isoformat(),
        "finished": (started + timedelta(seconds=seconds)).isoformat(),
        "peak_vram_mb": None,
        "status": status,
        "exit_code": 0 if status == "ok" else 20,
    }
    (scan / stage / "manifest.json").write_text(json.dumps(manifest))


def estimate(workspace: Path, scan_id: str, stages: list[str]) -> list[float | None]:
    return estimate_stages(workspace, scan_id, stages, "low_vram_6gb", MODEL)


def test_video_seconds_sums_flights() -> None:
    """Given a scan with two flights, the estimate is based on their total length."""
    meta = ScanMeta(id="s", name="s", created=T0, flights=[flight(1, 20), flight(2, 10.5)])
    assert video_seconds(meta) == pytest.approx(30.5)


def test_start_values_without_history(tmp_path: Path) -> None:
    """Given no earlier run, When estimating, Then fixed_s + per_video_s * video seconds."""
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest", "recon"]) == [40.0, 100.0]


def test_unknown_stage_has_no_estimate(tmp_path: Path) -> None:
    """Given a stage without start values (e.g. a later search index), it is None."""
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest", "search"]) == [40.0, None]


def test_history_corrects_by_median_ratio(tmp_path: Path) -> None:
    """Given earlier runs that took 2x, 3x and 10x the start value, Then the median (3x) is used."""
    for name, factor in (("a", 2), ("b", 3), ("c", 10)):
        scan = write_scan(tmp_path, name, flight(1, 10))  # start value ingest: 20 s
        write_manifest(scan, "ingest", 20 * factor)
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [pytest.approx(120.0)]


def test_history_ignores_other_profiles_and_failed_runs(tmp_path: Path) -> None:
    """Given runs of another profile or not ok, Then they do not change the estimate."""
    other = write_scan(tmp_path, "a", flight(1, 10))
    write_manifest(other, "ingest", 999, profile="default_8gb")
    failed = write_scan(tmp_path, "b", flight(1, 10))
    write_manifest(failed, "ingest", 999, status="quality_insufficient")
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [40.0]


def test_history_ignores_broken_files(tmp_path: Path) -> None:
    """Given an unreadable manifest or scan file, Then it is skipped, not fatal."""
    scan = write_scan(tmp_path, "a", flight(1, 10))
    (scan / "ingest").mkdir()
    (scan / "ingest" / "manifest.json").write_text("{kaputt")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / SCAN_FILE).write_text("{kaputt")
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [40.0]


def test_history_counts_only_flights_present_at_the_run(tmp_path: Path) -> None:
    """Given a flight added after the run, Then the run's video length excludes it."""
    scan = write_scan(tmp_path, "a", flight(1, 10), flight(2, 50, added=T0 + timedelta(days=1)))
    write_manifest(scan, "ingest", 40)  # 2x the start value for 10 s of video
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [pytest.approx(80.0)]


def test_missing_scan_gives_no_estimate(tmp_path: Path) -> None:
    """Given a scan deleted meanwhile, Then no estimate instead of an error."""
    assert estimate(tmp_path, "weg", ["ingest"]) == [None]


def test_remaining_sums_current_and_later_stages() -> None:
    """Given estimates per stage, Then the remaining time counts from the current stage on."""
    assert remaining_s([40.0, 100.0, 5.0], 1) == pytest.approx(105.0)
    assert remaining_s([40.0, None, 5.0], 1) == pytest.approx(5.0)
    assert remaining_s([None, None], 0) is None


@pytest.mark.parametrize("profile", available_profiles())
def test_every_profile_has_start_values_for_exactly_the_pipeline(profile: str) -> None:
    """Given a shipped profile, Then server.eta names every pipeline stage and nothing else
    (a typo such as ``recn`` would silently drop the stage from the remaining time)."""
    assert set(load_settings(profile).server.eta) == set(PIPELINE)
