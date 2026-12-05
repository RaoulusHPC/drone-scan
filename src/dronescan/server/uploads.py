# SPDX-License-Identifier: AGPL-3.0-or-later
"""Resumable flight uploads in chunks (KAN-30).

The flight upload (``POST /api/scans/{id}/flights``) takes either the whole video as request
body or, with the headers ``Upload-Id`` and ``Content-Range: bytes <first>-<last>/<total>``, one
chunk of it. Chunks are appended to ``<scan>/.uploads/part-<upload_id>/data``; the client asks
``GET …/uploads/{upload_id}`` for the stored offset after an interruption. Bytes received before a
connection drop or after ``server.upload_idle_timeout_s`` without data are kept: they are a
correct prefix of the chunk. Each request reads its body without a lock into a staging file and
appends it under the lock afterwards, so a hanging connection never blocks a retry (KAN-85).
A completed upload leaves ``done-<upload_id>.json`` with the flight, so a client whose final
answer was lost learns the result instead of uploading the video a second time.

While a job of the scan waits or runs, a complete upload is not imported (the job reads the
flight list): it is marked ``pending`` and the job queue imports it once the job has ended
(KAN-90). An import that fails then leaves ``failed-<upload_id>.json`` with the error.
"""

from __future__ import annotations

import re
import secrets
import shutil
import time
from enum import Enum
from pathlib import Path
from typing import BinaryIO, NamedTuple

import anyio
import structlog
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request

from dronescan.capture.camera import CameraError, load_camera
from dronescan.capture.scan import FlightMeta, ScanError, add_flight
from dronescan.common import error_catalog as catalog

UPLOAD_DIR = ".uploads"
PART_PREFIX = "part-"
STAGING_PREFIX = "in-"
COPY_BYTES = 1024 * 1024
UPLOAD_ID = re.compile(r"^[a-z0-9][a-z0-9-]{7,63}$")
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")

log = structlog.get_logger(__name__)


class UploadFailure(BaseModel):
    """Error of a pending upload that could not be added (code from the error catalog)."""

    code: str
    cause: str
    hints: list[str]


class UploadStatus(BaseModel):
    """State of a partial upload; the next chunk starts at ``offset``."""

    upload_id: str
    filename: str
    offset: int = Field(ge=0, description="Bytes stored so far.")
    total: int = Field(gt=0, description="Size of the whole video in bytes.")
    flight: FlightMeta | None = Field(
        default=None, description="Set once the upload is complete (offset == total)."
    )
    pending: bool = Field(
        default=False,
        description="All bytes are stored; the flight is added once the running job of the "
        "scan has ended (KAN-90).",
    )
    error: UploadFailure | None = Field(
        default=None, description="Set when adding the pending upload as a flight failed."
    )


class _Failed(BaseModel):
    filename: str
    total: int
    error: UploadFailure


class _Done(BaseModel):
    total: int
    flight: FlightMeta


class _PartMeta(BaseModel):
    filename: str
    total: int
    camera: str | None


class ChunkRange(NamedTuple):
    first: int
    last: int  # inclusive, as in Content-Range
    total: int

    @property
    def length(self) -> int:
        return self.last - self.first + 1


class ChunkError(Exception):
    """A chunk is refused: HTTP ``status_code``, catalog ``code``, optional ``cause``."""

    def __init__(self, status_code: int, code: str, cause: str | None = None) -> None:
        super().__init__(code)
        self.status_code, self.code, self.cause = status_code, code, cause


class OffsetMismatch(ChunkError):
    def __init__(self, offset: int) -> None:
        super().__init__(409, "server.upload_offset_mismatch")
        self.offset = offset


def parse_content_range(value: str) -> ChunkRange | None:
    """``bytes a-b/total`` with ``a <= b < total``; anything else is None."""
    match = _CONTENT_RANGE.fullmatch(value.strip())
    if match is None:
        return None
    chunk = ChunkRange(*(int(group) for group in match.groups()))
    return chunk if chunk.first <= chunk.last < chunk.total else None


class PartialUpload:
    """Files of one partial upload below ``<scan>/.uploads/``."""

    def __init__(self, uploads_dir: Path, upload_id: str) -> None:
        self.upload_id = upload_id
        self.dir = uploads_dir / f"{PART_PREFIX}{upload_id}"
        self.data = self.dir / "data"
        self._meta = self.dir / "upload.json"
        self._done = uploads_dir / f"done-{upload_id}.json"
        self._failed = uploads_dir / f"failed-{upload_id}.json"
        self._pending = self.dir / "pending"

    def meta(self) -> _PartMeta | None:
        try:
            return _PartMeta.model_validate_json(self._meta.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return None

    def offset(self) -> int:
        try:
            return self.data.stat().st_size
        except FileNotFoundError:
            return 0

    def finished(self) -> _Done | None:
        try:
            return _Done.model_validate_json(self._done.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return None

    def finish(self, total: int, flight: FlightMeta) -> None:
        """Remember the result (for a lost final answer) and remove the partial data."""
        self._done.write_text(_Done(total=total, flight=flight).model_dump_json(), "utf-8")
        self.discard()

    def pending(self) -> bool:
        return self._pending.is_file()

    def mark_pending(self) -> None:
        """All bytes are stored; the job queue adds the flight after the running job."""
        self._pending.touch()

    def fail(self, code: str, cause: str) -> None:
        """Remember why the pending upload could not be added and remove its data."""
        meta = self.meta()
        failed = _Failed(
            filename=meta.filename if meta else "",
            total=meta.total if meta else 1,  # meta lost: any valid size, the error matters
            error=UploadFailure(code=code, cause=cause, hints=catalog.hints(code)),
        )
        self._failed.write_text(failed.model_dump_json(), encoding="utf-8")
        self.discard()

    def failed(self) -> _Failed | None:
        try:
            return _Failed.model_validate_json(self._failed.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return None

    def status(self) -> UploadStatus | None:
        failed = self.failed()
        if failed is not None:
            return UploadStatus(
                upload_id=self.upload_id,
                filename=failed.filename,
                offset=failed.total,
                total=failed.total,
                error=failed.error,
            )
        done = self.finished()
        if done is not None:
            return UploadStatus(
                upload_id=self.upload_id,
                filename=done.flight.source_name,
                offset=done.total,
                total=done.total,
                flight=done.flight,
            )
        meta = self.meta()
        if meta is None:
            return None
        return UploadStatus(
            upload_id=self.upload_id,
            filename=meta.filename,
            offset=self.offset(),
            total=meta.total,
            pending=self.pending(),
        )

    def begin(self, filename: str, total: int, camera: str | None) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.data.touch()
        meta = _PartMeta(filename=filename, total=total, camera=camera)
        self._meta.write_text(meta.model_dump_json(), encoding="utf-8")

    def discard(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def forget(self) -> None:
        """Remove partial data and the result markers (DELETE)."""
        self.discard()
        self._done.unlink(missing_ok=True)
        self._failed.unlink(missing_ok=True)

    def add_to_scan(self, scan_dir: Path) -> FlightMeta:
        """Add the complete upload as a flight of ``scan_dir`` and remember the result.

        ``ScanError``/``CameraError`` (invalid video, unknown camera profile) leave the data in
        place; the caller decides whether resuming can help.
        """
        meta = self.meta()
        if meta is None:
            raise ScanError("Der Upload ist unvollständig. Abhilfe: den Upload fortsetzen.")
        profile = load_camera(meta.camera) if meta.camera is not None else None
        video = self.dir / meta.filename
        if self.data.exists() or not video.is_file():  # else: a crash came after the rename
            self.data.rename(video)
        try:
            flight = add_flight(scan_dir, video, profile, True)
        except BaseException:
            video.rename(self.data)
            raise
        self.finish(meta.total, flight)
        return flight


def pending_uploads(workspace: Path) -> list[tuple[Path, PartialUpload]]:
    """Complete uploads waiting for their scan's job to end, as (scan directory, upload)."""
    found: list[tuple[Path, PartialUpload]] = []
    for marker in sorted(workspace.glob(f"*/{UPLOAD_DIR}/{PART_PREFIX}*/pending")):
        part_dir = marker.parent
        upload_id = part_dir.name.removeprefix(PART_PREFIX)
        found.append((part_dir.parent.parent, PartialUpload(part_dir.parent, upload_id)))
    return found


def add_pending(scan_dir: Path, part: PartialUpload) -> FlightMeta | None:
    """Add a pending upload after the job; a failure is stored for the client's status query."""
    try:
        flight = part.add_to_scan(scan_dir)
    except ScanError as exc:
        part.fail("capture.scan_invalid", str(exc))
        log.warning("pending_upload_failed", error_code="capture.scan_invalid")
        return None
    except CameraError as exc:
        part.fail("capture.camera_profile_invalid", str(exc))
        log.warning("pending_upload_failed", error_code="capture.camera_profile_invalid")
        return None
    except OSError:
        code = "server.upload_failed"
        part.fail(code, catalog.cause(code))
        log.warning("pending_upload_failed", error_code=code)
        return None
    log.info("pending_upload_added", flight=flight.id)
    return flight


def check_chunk(
    part: PartialUpload, chunk: ChunkRange, filename: str, camera: str | None, limit: int
) -> None:
    """Refuse a chunk before any data is read; starts the upload on its first chunk."""
    if chunk.total > limit:
        raise ChunkError(413, "server.upload_too_large")
    meta = part.meta()
    if meta is not None and (meta.filename, meta.total, meta.camera) != (
        filename,
        chunk.total,
        camera,
    ):
        raise ChunkError(
            422,
            "server.invalid_request",
            "Die Upload-Id gehört zu einer anderen Datei. Abhilfe: den Upload neu beginnen.",
        )
    offset = part.offset() if meta is not None else 0
    if chunk.first != offset:
        raise OffsetMismatch(offset)
    part.dir.parent.mkdir(exist_ok=True)
    if shutil.disk_usage(part.dir.parent).free < chunk.total - offset:
        raise ChunkError(507, "server.upload_disk_full")
    if meta is None:
        part.begin(filename, chunk.total, camera)


class BodyEnd(Enum):
    """How reading a request body ended."""

    COMPLETE = "complete"
    DISCONNECTED = "disconnected"
    STALLED = "stalled"  # no bytes for idle_timeout_s: a hanging connection (KAN-85)
    TOO_LONG = "too_long"


async def read_body(
    request: Request, handle: BinaryIO, limit: int, idle_timeout_s: float
) -> tuple[int, BodyEnd]:
    """Write the request body to ``handle``; returns the bytes written and how reading ended.

    Every wait for the next piece of the body is bounded by ``idle_timeout_s``: uvicorn has no
    body timeout, and a silent connection would otherwise keep the request open forever. Bytes
    beyond ``limit`` are not written (TOO_LONG).
    """
    received = 0
    stream = request.stream()
    try:
        while True:
            with anyio.move_on_after(idle_timeout_s) as idle:
                data = await anext(stream, None)
            if idle.cancelled_caught:
                log.info("upload_body_stalled", received=received)
                return received, BodyEnd.STALLED
            if data is None:
                return received, BodyEnd.COMPLETE
            if received + len(data) > limit:
                return received, BodyEnd.TOO_LONG
            received += len(data)
            await run_in_threadpool(handle.write, data)
    except ClientDisconnect:
        log.info("upload_body_disconnected", received=received)
        return received, BodyEnd.DISCONNECTED


def new_staging_file(part: PartialUpload) -> Path:
    """Private file of one chunk request below the partial upload: bodies are read without a
    lock (a hanging request must not block the next one, KAN-85) and appended afterwards."""
    return part.dir / f"{STAGING_PREFIX}{secrets.token_hex(8)}"


def commit_chunk(part: PartialUpload, chunk: ChunkRange, staged: Path, received: int) -> int:
    """Append the staged bytes ``[chunk.first, chunk.first + received)`` that continue the
    stored data and return the new offset. Call with the upload lock held.

    Another request for the same range may have stored part of it meanwhile (a retry over a
    second route while the first connection hangs): only the bytes beyond the stored offset
    are appended. Staged bytes that do not reach the stored offset raise OffsetMismatch.
    """
    if part.meta() is None:  # discarded (DELETE) or completed meanwhile
        raise ChunkError(404, "server.upload_not_found")
    offset = part.offset()
    skip = offset - chunk.first
    if skip < 0 or skip > received:
        raise OffsetMismatch(offset)
    if skip < received:
        with staged.open("rb") as source, part.data.open("ab") as target:
            source.seek(skip)
            shutil.copyfileobj(source, target, COPY_BYTES)
    return chunk.first + received


def purge_stale(workspace: Path, max_age_s: float) -> int:
    """Remove leftovers in ``<scan>/.uploads/`` untouched for ``max_age_s``; returns the count."""
    cutoff = time.time() - max_age_s
    removed = 0
    for entry in workspace.glob(f"*/{UPLOAD_DIR}/*"):
        if (entry / "pending").is_file():
            continue  # complete, waits for a job of its scan: added later, never stale
        try:
            paths = [entry, *entry.iterdir()] if entry.is_dir() else [entry]
            newest = max(path.stat().st_mtime for path in paths)
        except OSError:
            continue
        if newest < cutoff:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
    if removed:
        log.info("stale_uploads_removed", count=removed)
    return removed
