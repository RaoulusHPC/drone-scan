# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scan overview and management for the API (KAN-55): status, disk usage, deletion.

The status of a scan is derived, not stored: from its newest job and the ``compress`` result
(the scene the viewer loads). Deleting renames the directory to ``.deleted-*`` first, so a
half-removed scan never shows up; leftovers of a crash are removed at server start.

Removing one flight (KAN-83) follows the same pattern: everything that goes is renamed into a
hidden ``.deleted-*`` entry inside the scan directory first (same file system, also for a
symlinked scan), then removed.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Literal

import structlog

from dronescan.capture.scan import (
    SCAN_FILE,
    FlightMeta,
    ScanError,
    load_scan,
    scan_lock,
    write_scan,
)
from dronescan.common.stage import MANIFEST_NAME, load_manifest
from dronescan.server.published import MODEL_DIR
from dronescan.server.store import Job

ScanStatus = Literal[
    "empty", "uploaded", "queued", "running", "failed", "cancelled", "interrupted", "ready"
]
TRASH_PREFIX = ".deleted-"
FLIGHT_ID = re.compile(r"^f[0-9]{2,}$")  # ASCII digits only; matches FlightMeta.id
# Stages whose results depend on the flight list; their manifests go when a flight is removed.
DERIVED_STAGES = ("ingest", "sfm", "recon", "compress")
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
    """Remove a renamed scan, flight directory or manifest; a symlink only loses the link."""
    if trash.is_symlink() or trash.is_file():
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


class FlightNotFoundError(Exception):
    """The scan has no flight with this id."""


def into_trash(scan_dir: Path, path: Path) -> Path:
    """Rename ``path`` (inside ``scan_dir``) to a hidden ``.deleted-*`` entry of the scan."""
    trash = scan_dir / f"{TRASH_PREFIX}{uuid.uuid4().hex[:12]}"
    path.rename(trash)
    return trash


def remove_flight(scan_dir: Path, flight_id: str) -> list[Path]:
    """Take one flight out of the scan (KAN-83) and return the renamed leftovers to delete.

    Under the scan lock (waits for a running upload into the same scan): (1) the manifests of
    the stages that depend on the flights are renamed away, so the next job recomputes them and
    the scan is no longer ``ready``, and the published model (KAN-91) that still shows the flight;
    (2) the flight leaves ``scan.yaml`` atomically; (3) its video
    and its ``ingest/<id>`` results are renamed. A crash after (2) leaves unlisted directories
    that ``purge_orphan_flights`` removes at server start; before (2) the flight is still whole.
    Raises ``ScanError`` (scan gone or unreadable) or ``FlightNotFoundError``.
    """
    with scan_lock(scan_dir):
        meta = load_scan(scan_dir)  # deleted while waiting for the lock?
        if not any(flight.id == flight_id for flight in meta.flights):
            raise FlightNotFoundError(flight_id)
        trash: list[Path] = []
        for stage in DERIVED_STAGES:
            manifest = scan_dir / stage / MANIFEST_NAME
            if manifest.exists():
                trash.append(into_trash(scan_dir, manifest))
        if (scan_dir / MODEL_DIR).exists():  # the flight may have been removed for privacy
            trash.append(into_trash(scan_dir, scan_dir / MODEL_DIR))
        meta.flights = [flight for flight in meta.flights if flight.id != flight_id]
        write_scan(scan_dir, meta)
        for path in (scan_dir / "flights" / flight_id, scan_dir / "ingest" / flight_id):
            if path.exists():
                trash.append(into_trash(scan_dir, path))
    return trash


def _purge_scan(scan_dir: Path) -> int:
    removed = 0
    for entry in scan_dir.glob(f"{TRASH_PREFIX}*"):
        remove_trash(entry)
        removed += 1
    listed = {flight.id for flight in load_scan(scan_dir).flights}
    for parent in ("flights", "ingest"):
        for entry in (scan_dir / parent).glob("f*"):
            if FLIGHT_ID.fullmatch(entry.name) and entry.name not in listed:
                remove_trash(entry)
                removed += 1
    return removed


def purge_orphan_flights(workspace: Path) -> int:
    """Remove ``flights/f<nn>`` and ``ingest/f<nn>`` that no ``scan.yaml`` lists (a crash cut a
    flight removal off) and ``.deleted-*`` entries inside scans; returns the count."""
    removed = 0
    for scan_dir in workspace.iterdir() if workspace.is_dir() else []:
        if scan_dir.name.startswith(TRASH_PREFIX) or not scan_dir.is_dir():
            continue
        if not (scan_dir / SCAN_FILE).is_file():
            continue  # not a scan: never guess what belongs to it
        try:
            # under the scan lock: a flight import (also from the CLI) creates its directory
            # before it writes scan.yaml and must not be mistaken for a leftover
            with scan_lock(scan_dir):
                removed += _purge_scan(scan_dir)
        except ScanError:
            continue  # unreadable or gone
    if removed:
        log.info("flight_leftovers_purged", count=removed)
    return removed
