# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scan overview and management for the API (KAN-55): status, disk usage, deletion.

The status of a scan is derived, not stored: from its newest job and the ``compress`` result
(the scene the viewer loads). Deleting renames the directory to ``.deleted-*`` first, so a
half-removed scan never shows up; leftovers of a crash are removed at server start.
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Literal

import structlog

from dronescan.capture.scan import FlightMeta
from dronescan.common.stage import MANIFEST_NAME, load_manifest
from dronescan.server.store import Job

ScanStatus = Literal[
    "empty", "uploaded", "queued", "running", "failed", "cancelled", "interrupted", "ready"
]
TRASH_PREFIX = ".deleted-"
SCENE = Path("compress") / "scene.spz"

log = structlog.get_logger(__name__)


def scan_status(scan_dir: Path, flights: list[FlightMeta], latest_job: Job | None) -> ScanStatus:
    """``latest_job``: the newest job of the scan. A job that did not succeed decides; else
    ``ready`` once the scene exists and no flight was added after it."""
    if latest_job is not None and latest_job.status != "succeeded":
        return latest_job.status
    manifest = load_manifest(scan_dir / "compress" / MANIFEST_NAME)
    if (
        flights
        and manifest is not None
        and manifest.status == "ok"
        and (scan_dir / SCENE).is_file()
        and all(flight.added <= manifest.finished for flight in flights)
    ):
        return "ready"
    return "uploaded" if flights else "empty"


def disk_usage(path: Path) -> int:
    """Bytes of all files below ``path``; symlinks are counted, not followed."""
    total = 0
    for root, dirs, files in os.walk(path, onerror=lambda _: None):
        for name in [*files, *(d for d in dirs if os.path.islink(os.path.join(root, d)))]:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue  # removed meanwhile
    return total


def move_to_trash(workspace: Path, scan_id: str) -> Path:
    """Rename ``workspace/scan_id`` to a hidden name (atomic, same file system)."""
    trash = workspace / f"{TRASH_PREFIX}{uuid.uuid4().hex[:12]}"
    (workspace / scan_id).rename(trash)
    return trash


def remove_trash(trash: Path) -> None:
    """Remove a renamed scan; a scan directory that was a symlink only loses the link."""
    if trash.is_symlink():
        trash.unlink(missing_ok=True)
    else:
        shutil.rmtree(trash, ignore_errors=True)


def purge_trash(workspace: Path) -> int:
    """Remove directories of deletions a crash cut off; returns the count."""
    removed = 0
    for entry in workspace.glob(f"{TRASH_PREFIX}*"):
        remove_trash(entry)
        removed += 1
    if removed:
        log.info("deleted_scans_purged", count=removed)
    return removed
