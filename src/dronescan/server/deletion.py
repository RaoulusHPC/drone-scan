# SPDX-License-Identifier: AGPL-3.0-or-later
"""Complete deletion of a scan with a deletion log (KAN-63, US-048).

Builds on KAN-55: under the queue lock and the scan lock the scan directory is only renamed to
a hidden ``.deleted-*`` entry of the workspace (`take_out`); removing, measuring and checking
happen without any lock (`erase`). The job history goes with the rename (`JobStore.delete_jobs`,
overwritten on disk by ``secure_delete``). The published model (``model/``, KAN-91), partial
uploads (``.uploads/``) and the job logs (``jobs/``) live inside the scan directory.

A scan directory that is a symlink (scan data on another disk) loses its target too (PO,
KAN-63): before the link is renamed, a target outside the workspace with ``scan.yaml`` gets a
``.deleting`` marker, so a deletion a crash cut off is finished at the next server start
(`purge_trash`) even when ``scan.yaml`` is already gone. Only marked targets are ever deleted:
not foreign folders, not targets inside the workspace (another scan), not links left by the
KAN-55 code.

Every deletion appends one line to ``<workspace>/deletions.jsonl``: a random id, the time, the
number of files and bytes, the number of jobs removed and whether nothing remained. Never the
scan id, name, notes, paths or contents (scan ids are slugs of names, CLAUDE.md).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field

from dronescan.capture.scan import SCAN_FILE, load_scan, scan_lock
from dronescan.server.scans import TRASH_PREFIX

DELETION_LOG = "deletions.jsonl"
DELETING_MARKER = ".deleting"

DeletionSource = Literal["api", "cli", "purge"]

log = structlog.get_logger(__name__)


class DeletionRecord(BaseModel):
    """One line of the deletion log; also the answer of ``DELETE /api/scans/{id}``."""

    deletion_id: str = Field(description="Random id of this deletion (no relation to the scan).")
    deleted_at: datetime
    source: DeletionSource
    files: int = Field(description="Files and links removed (directories not counted).")
    bytes: int = Field(description="Bytes of the removed files.")
    jobs_removed: int = Field(description="Jobs of the scan removed from the job history.")
    complete: bool = Field(description="Nothing of the scan remained after the deletion.")


class TakenOut(BaseModel):
    """A scan renamed into the trash, still to be erased."""

    trash: Path
    jobs_removed: int = 0


def _link_target(path: Path) -> Path | None:
    """Directory a scan link points to, if `take_out` marked it for deletion."""
    if not path.is_symlink():
        return None
    target = path.resolve()
    return target if (target / DELETING_MARKER).is_file() else None


def _marks_target(workspace: Path, scan_dir: Path) -> Path | None:
    """Marker path for the target of a symlinked scan; None for a plain directory and for a
    target inside the workspace (another scan there would go too: only the link is removed)."""
    if not scan_dir.is_symlink():
        return None
    target, root = scan_dir.resolve(), workspace.resolve()
    if target.is_relative_to(root) or root.is_relative_to(target):
        return None
    if not (target / SCAN_FILE).is_file():
        return None
    return target / DELETING_MARKER


def take_out(workspace: Path, scan_id: str) -> Path:
    """Rename ``workspace/scan_id`` into a ``.deleted-*`` entry; returns the entry.

    Under the scan lock (waits for a flight import and edits of info.yaml). A symlinked scan
    outside the workspace marks its target first (`_marks_target`). The caller makes sure no
    job of the scan waits or runs and removes its job history before. Raises
    ``ScanError`` (scan gone or unreadable) or ``OSError``.
    """
    scan_dir = workspace / scan_id
    with scan_lock(scan_dir):
        load_scan(scan_dir)  # deleted while waiting for the lock?
        marker = _marks_target(workspace, scan_dir)
        if marker is not None:
            marker.touch()
        trash = workspace / f"{TRASH_PREFIX}{uuid.uuid4().hex[:12]}"
        try:
            scan_dir.rename(trash)
        except OSError:
            if marker is not None:
                marker.unlink(missing_ok=True)
            raise
    return trash


def _count(path: Path) -> tuple[int, int]:
    """Files (and links) below ``path`` and their bytes; links are not followed."""
    if path.is_symlink() or path.is_file():
        try:
            return 1, os.lstat(path).st_size
        except OSError:
            return 0, 0
    files = size = 0
    for root, dirs, names in os.walk(path, onerror=lambda _: None):
        for name in [*names, *(d for d in dirs if os.path.islink(os.path.join(root, d)))]:
            try:
                size += os.lstat(os.path.join(root, name)).st_size
                files += 1
            except OSError:
                continue
    return files, size


def _remove_tree(path: Path) -> None:
    """Remove a directory; errors are left for the check afterwards."""
    shutil.rmtree(path, ignore_errors=True)


def _remove_target(target: Path) -> None:
    """Remove a link target; the marker goes last, so a crash leaves it for `purge_trash`."""
    for entry in target.iterdir():
        if entry.name == DELETING_MARKER:
            continue
        if entry.is_dir() and not entry.is_symlink():
            _remove_tree(entry)
        else:
            entry.unlink(missing_ok=True)
    (target / DELETING_MARKER).unlink(missing_ok=True)
    target.rmdir()


def _gone(path: Path) -> bool:
    return not path.exists() and not path.is_symlink()


def erase(trash: Path) -> tuple[int, int, bool]:
    """Remove a ``.deleted-*`` scan (and the target of a link); returns files, bytes, complete.

    Never raises for files that cannot be removed: ``complete`` is then False and the rest
    stays in the trash for `purge_trash` at the next server start.
    """
    target = _link_target(trash)
    files, size = _count(target if target is not None else trash)
    if target is not None:
        with contextlib.suppress(OSError):  # checked below; the link stays for the next start
            _remove_target(target)
    if target is None or _gone(target):
        if trash.is_symlink() or trash.is_file():
            trash.unlink(missing_ok=True)
        else:
            _remove_tree(trash)
    complete = _gone(trash) and (target is None or _gone(target))
    return files, size, complete


def append_record(workspace: Path, record: DeletionRecord) -> None:
    """Append ``record`` to the deletion log (one JSON line, synced to disk)."""
    line = record.model_dump_json() + "\n"
    with (workspace / DELETION_LOG).open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    # same fields as the log line: no scan id, name or path
    log.info("scan_deleted", **record.model_dump(mode="json"))


class DeletionLogError(OSError):
    """The scan was erased, but its line could not be written to the deletion log."""

    def __init__(self, record: DeletionRecord) -> None:
        super().__init__("deletion log not writable")
        self.record = record


def finish_deletion(workspace: Path, taken: TakenOut, source: DeletionSource) -> DeletionRecord:
    """Erase a scan taken out, write the deletion log and return its record (no lock held).

    Raises `DeletionLogError` (with the record) when the log line cannot be written.
    """
    files, size, complete = erase(taken.trash)
    record = DeletionRecord(
        deletion_id=uuid.uuid4().hex,
        deleted_at=datetime.now(UTC),
        source=source,
        files=files,
        bytes=size,
        jobs_removed=taken.jobs_removed,
        complete=complete,
    )
    try:
        append_record(workspace, record)
    except OSError as exc:
        log.warning("deletion_log_failed", **record.model_dump(mode="json"))
        raise DeletionLogError(record) from exc
    return record


def purge_trash(workspace: Path) -> int:
    """Finish deletions a crash or a failure cut off (one log line each); returns the count."""
    removed = 0
    for entry in sorted(workspace.glob(f"{TRASH_PREFIX}*")):
        with contextlib.suppress(DeletionLogError):  # logged as warning; the files are gone
            finish_deletion(workspace, TakenOut(trash=entry), "purge")
        removed += 1
    return removed
