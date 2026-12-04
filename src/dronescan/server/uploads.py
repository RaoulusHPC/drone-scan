# SPDX-License-Identifier: AGPL-3.0-or-later
"""Resumable flight uploads in chunks (KAN-30).

The flight upload (``POST /api/scans/{id}/flights``) takes either the whole video as request
body or, with the headers ``Upload-Id`` and ``Content-Range: bytes <first>-<last>/<total>``, one
chunk of it. Chunks are appended to ``<scan>/.uploads/part-<upload_id>/data``; the client asks
``GET …/uploads/{upload_id}`` for the stored offset after an interruption. Bytes received before a
connection drop are kept: they are a correct prefix of the chunk. A completed upload leaves
``done-<upload_id>.json`` with the flight, so a client whose final answer was lost learns the
result instead of uploading the video a second time.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from typing import NamedTuple

import structlog
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request

from dronescan.capture.scan import FlightMeta

UPLOAD_DIR = ".uploads"
PART_PREFIX = "part-"
UPLOAD_ID = re.compile(r"^[a-z0-9][a-z0-9-]{7,63}$")
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")

log = structlog.get_logger(__name__)


class UploadStatus(BaseModel):
    """State of a partial upload; the next chunk starts at ``offset``."""

    upload_id: str
    filename: str
    offset: int = Field(ge=0, description="Bytes stored so far.")
    total: int = Field(gt=0, description="Size of the whole video in bytes.")
    flight: FlightMeta | None = Field(
        default=None, description="Set once the upload is complete (offset == total)."
    )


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

    def status(self) -> UploadStatus | None:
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
            upload_id=self.upload_id, filename=meta.filename, offset=self.offset(), total=meta.total
        )

    def begin(self, filename: str, total: int, camera: str | None) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.data.touch()
        meta = _PartMeta(filename=filename, total=total, camera=camera)
        self._meta.write_text(meta.model_dump_json(), encoding="utf-8")

    def discard(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def forget(self) -> None:
        """Remove partial data and the result marker (DELETE)."""
        self.discard()
        self._done.unlink(missing_ok=True)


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


async def receive_chunk(request: Request, part: PartialUpload, chunk: ChunkRange) -> int:
    """Append the request body to ``part`` and return the new offset.

    A body longer than announced is refused and truncated away; a shorter one or a dropped
    connection keeps what arrived (the client continues from the stored offset).
    """
    received = 0
    too_long = False
    with part.data.open("ab") as handle:
        try:
            async for data in request.stream():
                if received + len(data) > chunk.length:
                    too_long = True
                    break
                received += len(data)
                await run_in_threadpool(handle.write, data)
        except ClientDisconnect:
            log.info("upload_chunk_disconnected", received=received)
        if too_long:
            handle.truncate(chunk.first)
    if too_long:
        raise ChunkError(
            422,
            "server.invalid_request",
            "Der Teil ist länger als im Content-Range angegeben. Abhilfe: Upload fortsetzen.",
        )
    return chunk.first + received


def purge_stale(workspace: Path, max_age_s: float) -> int:
    """Remove leftovers in ``<scan>/.uploads/`` untouched for ``max_age_s``; returns the count."""
    cutoff = time.time() - max_age_s
    removed = 0
    for entry in workspace.glob(f"*/{UPLOAD_DIR}/*"):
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
