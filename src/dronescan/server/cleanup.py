# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remove intermediate results of a scan to free disk space (KAN-64, US-049).

Intermediate results are what only a later stage or a cached rerun needs:

    ingest/<flight>/frames/          extracted keyframes (by far the largest part)
    sfm/colmap/database.db, models/  COLMAP features and matches, all partial models
    recon/work/ (except logs/)       undistorted scene and training attempts
    recon/splat/scene.ply            the splat before compress

Everything else stays: videos, scan.yaml, all manifests and metrics, the camera poses
(``sfm/colmap/sparse/0``, measurements come from SfM), ``sfm/cameras``, ``compress/scene.spz``,
the published model versions (``model/``, KAN-91) and the logs. The scan stays ``ready`` and
its walkthrough and quality report keep working.

The manifest of every stage that loses files is marked ``cleaned`` *before* the files go: it
still describes the result, but is never a cache hit again, so the next job recomputes all
stages from the videos (and a following stage alone exits 10, ``common.input_cleaned``). A
crash between marking and removing costs a recomputation, never a wrong cache hit. Removal
follows KAN-55/KAN-83: under the scan lock the paths are only renamed into hidden
``.deleted-*`` entries of the scan directory; measuring and deleting happen without any lock,
and leftovers of a crash are removed at server start (``purge_orphan_flights``).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field

from dronescan.capture.scan import load_scan, scan_lock
from dronescan.common.stage import MANIFEST_NAME, mark_cleaned
from dronescan.server.scans import FLIGHT_ID, disk_usage
from dronescan.server.scans import into_trash as into_trash  # re-exported: tests patch it here
from dronescan.server.scans import remove_trash as remove_trash

CleanupArea = Literal["ingest", "sfm", "recon"]
"""Stage whose intermediate results are removed (key of the per-area sizes)."""

AREA_LABELS: dict[CleanupArea, str] = {
    "ingest": "Einzelbilder",
    "sfm": "COLMAP-Datenbank",
    "recon": "Trainingsdaten und unkomprimierte Szene (PLY)",
}
# Literal names instead of the stage modules' constants (tests/test_cleanup.py checks them):
# importing the stage modules would pull numpy and friends into the server.
_FRAMES_DIR = "frames"
_SFM_PATHS = ("colmap/database.db", "colmap/models", "colmap/best")
_RECON_WORK = "work"
_RECON_KEEP = {"logs"}
_RECON_PLY = "splat/scene.ply"

log = structlog.get_logger(__name__)


class CleanupResult(BaseModel):
    """Answer of the cleanup (also of its dry run)."""

    freed_bytes: int = Field(description="Bytes removed (dry run: that would be removed).")
    areas: dict[CleanupArea, int] = Field(
        description="Bytes per stage whose intermediate results go; only stages with files."
    )
    size_bytes: int = Field(description="Disk usage of the scan afterwards (dry run: now).")
    dry_run: bool = False


def _entries(path: Path) -> list[Path]:
    return sorted(path.iterdir()) if path.is_dir() else []


def _targets(scan_dir: Path) -> dict[CleanupArea, list[Path]]:
    """Existing intermediate results per stage."""
    ingest = scan_dir / "ingest"
    frames = sorted(
        entry / _FRAMES_DIR
        for entry in _entries(ingest)
        if FLIGHT_ID.fullmatch(entry.name) and (entry / _FRAMES_DIR).exists()
    )
    sfm = [scan_dir / "sfm" / name for name in _SFM_PATHS]
    work = scan_dir / "recon" / _RECON_WORK
    recon = [entry for entry in _entries(work) if entry.name not in _RECON_KEEP]
    recon.append(scan_dir / "recon" / _RECON_PLY)
    found: dict[CleanupArea, list[Path]] = {
        "ingest": frames,
        "sfm": [path for path in sfm if path.exists() or path.is_symlink()],
        "recon": [path for path in recon if path.exists() or path.is_symlink()],
    }
    return {area: paths for area, paths in found.items() if paths}


def _size(path: Path) -> int:
    if path.is_dir() and not path.is_symlink():
        return disk_usage(path)
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


def _sizes(targets: dict[CleanupArea, list[Path]]) -> dict[CleanupArea, int]:
    return {area: sum(_size(path) for path in paths) for area, paths in targets.items()}


def plan_cleanup(scan_dir: Path) -> CleanupResult:
    """Dry run: what a cleanup would free now. Takes no lock. Raises ``ScanError``."""
    load_scan(scan_dir)
    areas = _sizes(_targets(scan_dir))
    return CleanupResult(
        freed_bytes=sum(areas.values()),
        areas=areas,
        size_bytes=disk_usage(scan_dir),
        dry_run=True,
    )


def move_intermediates(scan_dir: Path) -> dict[CleanupArea, list[Path]]:
    """Mark the manifests and rename the intermediate results into ``.deleted-*`` entries.

    Under the scan lock (waits for a flight import and edits of scan.yaml). The caller makes
    sure no job of the scan waits or runs. Returns the renamed entries per stage; remove them
    with `finish_cleanup`. Raises ``ScanError`` (scan gone) or ``OSError``.
    """
    with scan_lock(scan_dir):
        load_scan(scan_dir)  # deleted while waiting for the lock?
        targets = _targets(scan_dir)
        now = datetime.now(UTC)
        for area in targets:
            mark_cleaned(scan_dir / area / MANIFEST_NAME, now)
        moved: dict[CleanupArea, list[Path]] = {}
        try:
            for area, paths in targets.items():
                for path in paths:
                    moved.setdefault(area, []).append(into_trash(scan_dir, path))
        except OSError:
            # what was renamed already goes now, not only at the next server start (a CLI
            # user may never start one); the manifests stay marked: a rerun recomputes
            for entries in moved.values():
                for entry in entries:
                    remove_trash(entry)
            raise
        return moved


def finish_cleanup(scan_dir: Path, trash: dict[CleanupArea, list[Path]]) -> CleanupResult:
    """Measure and remove the renamed entries; no lock is held (KAN-85)."""
    areas = _sizes(trash)
    for paths in trash.values():
        for path in paths:
            remove_trash(path)  # leftovers: purge_orphan_flights at the next server start
    result = CleanupResult(
        freed_bytes=sum(areas.values()), areas=areas, size_bytes=disk_usage(scan_dir)
    )
    # no scan id or paths: ids are slugs of names (CLAUDE.md)
    log.info("scan_cleaned", freed_bytes=result.freed_bytes, stages=sorted(areas))
    return result


def clean_scan(scan_dir: Path) -> CleanupResult:
    """Remove the intermediate results of ``scan_dir`` and report the freed bytes."""
    return finish_cleanup(scan_dir, move_intermediates(scan_dir))
