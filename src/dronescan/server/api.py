# SPDX-License-Identifier: AGPL-3.0-or-later
"""REST API of the local server (KAN-52): scans, flights, jobs, results, progress via SSE.

OpenAPI 3.1 at ``/api/openapi.json``. The interactive docs pages are off: they load their
scripts from a CDN, and the server makes no network access (CLAUDE.md rule 3; FastAPI's
OpenTelemetry hooks are disabled as well). Errors are JSON ``{code, cause, hints}`` with a
code from ``error_catalog.yaml``. The app only serves what lies in the workspace.

Binding to loopback is not enough against web pages in the local browser: requests whose
``Host`` is not a loopback name (DNS rebinding) and writes with a foreign ``Origin`` (CSRF)
are refused with 403 ``server.host_not_allowed``.

With ``lan`` (``serve --lan``, KAN-54, ADR-0013) the bound LAN address is allowed as
``Host``/``Origin`` as well, and clients that are not on loopback need a paired session
(cookie from ``/pair``) for everything under ``/api``. The built PWA (``viewer/dist``) is
served under ``/`` in both modes; it is public code without scan data.
"""

from __future__ import annotations

import mimetypes
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

import anyio
import structlog
from fastapi import Depends, FastAPI, Header, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from dronescan import __version__
from dronescan.capture.camera import CameraError, available_cameras, load_camera
from dronescan.capture.probe import ProbeError, probe_video
from dronescan.capture.scan import (
    NAME_MAX,
    NOTES_MAX,
    SCAN_FILE,
    FlightMeta,
    ScanError,
    ScanInfo,
    ScanMeta,
    create_scan,
    display_name,
    load_info,
    load_scan,
    update_info,
)
from dronescan.common import error_catalog as catalog
from dronescan.common.config import Settings, available_profiles, is_preview_profile
from dronescan.common.stage import MANIFEST_NAME, Manifest, load_manifest
from dronescan.ingest.guide import CaptureGuide, capture_guide
from dronescan.server import is_loopback
from dronescan.server.cleanup import CleanupResult, finish_cleanup, plan_cleanup
from dronescan.server.deletion import (
    DeletionLogError,
    DeletionRecord,
    finish_deletion,
    purge_trash,
)
from dronescan.server.lan import FailureLimiter, LanAccess, LanState, pairing_url, qr_svg
from dronescan.server.published import (
    SCENE_FILE,
    PublishedModel,
    current_model,
    is_published,
    model_file,
    publish_pending,
)
from dronescan.server.queue import (
    PIPELINE,
    JobQueue,
    JobStateError,
    StageCommand,
    StageName,
    stage_command,
)
from dronescan.server.scans import (
    FLIGHT_ID,
    FlightNotFoundError,
    ScanStatus,
    disk_usage,
    purge_orphan_flights,
    remove_trash,
    scan_status,
)
from dronescan.server.source_notice import SourceNotice, build_notice
from dronescan.server.store import DB_NAME, FINAL, Job, JobEvent, JobStore
from dronescan.server.uploads import (
    UPLOAD_DIR,
    UPLOAD_ID,
    BodyEnd,
    ChunkError,
    ChunkRange,
    OffsetMismatch,
    PartialUpload,
    UploadStatus,
    check_chunk,
    commit_chunk,
    new_staging_file,
    parse_content_range,
    purge_stale,
    read_body,
)

API_PREFIX = "/api"
SESSION_COOKIE = "__Host-dronescan_session"  # __Host-: Secure, Path=/, no Domain (ADR-0013)
DEFAULT_VIEWER_DIR = Path(__file__).resolve().parents[3] / "viewer" / "dist"
GIB = 1024**3
VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".avi"})
RESULT_FILES: dict[str, tuple[str, ...]] = {
    "recon": ("splat/scene.ply", "splat/metrics.json"),
    "compress": ("scene.spz",),
}
"""Downloadable artifacts per stage (relative to ``<scan>/<stage>/``); nothing else is served."""

_SCAN_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_FILENAME = re.compile(r"^[\w][\w .-]*$")

log = structlog.get_logger(__name__)
mimetypes.add_type("application/manifest+json", ".webmanifest")


class ErrorResponse(BaseModel):
    code: str = Field(description="Code from docs/fehlercodes.md, e.g. server.scan_not_found.")
    cause: str
    hints: list[str]


class ApiError(Exception):
    """Answer with ``status_code`` and catalog ``code``; ``cause`` overrides the catalog text."""

    def __init__(
        self,
        status_code: int,
        code: str,
        cause: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code, self.code, self.headers = status_code, code, headers
        self.cause = cause or catalog.cause(code)


def _deletion_error(code: str, record: DeletionRecord) -> ApiError:
    """500 with the catalog cause plus the id of the deletion (KAN-63)."""
    return ApiError(500, code, f"{catalog.cause(code)} Löschprotokoll: {record.deletion_id}")


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    version: str
    lan: bool = Field(default=False, description="Server runs with --lan (HTTPS, pairing).")


class PairingOffer(BaseModel):
    url: str = Field(description="Pairing address for the phone (contains the one-time token).")
    expires: datetime
    qr_svg: str = Field(description="QR code of ``url`` as inline SVG.")


class ScanCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200, examples=["Haus Muster EG"])


class ScanSummary(BaseModel):
    id: str
    name: str
    created: datetime
    flights: int
    notes: str
    status: ScanStatus = Field(
        description="From the newest job and the compress result; ready: the walkthrough opens."
    )
    size_bytes: int = Field(description="Disk usage of the scan directory.")
    model: PublishedModel | None = Field(
        description="Last successfully computed model; stays while a new one is computed."
    )


class ScanUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=NAME_MAX)
    notes: str | None = Field(default=None, max_length=NOTES_MAX)

    @field_validator("name")
    @classmethod
    def _not_blank(cls, name: str | None) -> str | None:
        if name is not None and not name.strip():
            raise ValueError("Der Name darf nicht nur aus Leerzeichen bestehen")
        return name


class StageResult(BaseModel):
    stage: str
    status: str
    exit_code: int
    error_code: str | None
    finished: datetime
    warnings: list[str]
    hints: list[str]
    files: list[str] = Field(description="Downloadable via .../results/{stage}/files/{path}.")


class JobCreate(BaseModel):
    scan_id: str
    stages: list[StageName] = Field(
        default=list(PIPELINE), min_length=1, description="In pipeline order, no duplicates."
    )
    profile: str | None = Field(default=None, description="Default: the server's profile.")
    preview: bool = Field(
        default=False,
        description="Quick preview with the server's preview profile (KAN-100); not together "
        "with profile.",
    )
    force: bool = Field(default=False, description="Recompute even if a stage is cached.")
    accept_quality: bool = Field(
        default=False,
        description="Continue although the quality ampel of ingest is red (KAN-99); the "
        "ingest manifest records it (metrics.quality.accepted).",
    )

    @model_validator(mode="after")
    def _one_profile_choice(self) -> Self:
        if self.preview and self.profile is not None:
            raise ValueError("preview und profile schließen sich aus")
        return self

    @field_validator("stages")
    @classmethod
    def _pipeline_order(cls, stages: list[StageName]) -> list[StageName]:
        positions = [PIPELINE.index(stage) for stage in stages]
        if positions != sorted(set(positions)):
            raise ValueError(f"Stufen ohne Wiederholung in der Reihenfolge {', '.join(PIPELINE)}")
        return stages


_ERRORS: dict[int | str, dict[str, object]] = {
    code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 413, 422, 429, 500, 507)
}


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _host_name(host_header: str) -> str:
    """Host without port; IPv6 literals keep no brackets."""
    if host_header.startswith("["):
        return host_header[1 : host_header.find("]")]
    return host_header.rsplit(":", 1)[0] if host_header.count(":") == 1 else host_header


def _request_allowed(request: Request, lan: LanAccess | None = None) -> bool:
    """Loopback (or the bound LAN address) as ``Host``; writes only from such an ``Origin``."""
    host = _host_name(request.headers.get("host", "")).lower()
    if not (is_loopback(host) or (lan is not None and host == lan.host)):
        return False
    origin = request.headers.get("origin")
    if origin is None or request.method in _SAFE_METHODS:
        return True
    parts = urlsplit(origin)
    if is_loopback(parts.hostname or ""):
        return True
    try:
        port = parts.port
    except ValueError:
        return False
    return (
        lan is not None
        and parts.scheme == "https"
        and parts.hostname == lan.host
        and port == lan.port
    )


def _client_is_local(request: Request) -> bool:
    return request.client is not None and is_loopback(request.client.host)


def _needs_session(path: str) -> bool:
    return path == API_PREFIX or path.startswith(f"{API_PREFIX}/")


def _error(
    status_code: int, code: str, cause: str | None = None, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = ErrorResponse(code=code, cause=cause or catalog.cause(code), hints=catalog.hints(code))
    return JSONResponse(body.model_dump(), status_code=status_code, headers=headers)


def existing_job(request: Request, job_id: str) -> Job:
    """Dependency: the job ``job_id`` or 404 (checked before a stream starts)."""
    store: JobStore = request.app.state.store
    job = store.get(job_id)
    if job is None:
        raise ApiError(404, "server.job_not_found")
    return job


def create_app(
    workspace: Path,
    settings: Settings,
    command: StageCommand = stage_command,
    run_queue: bool = True,
    stage_marker: str = "dronescan",
    lan: LanAccess | None = None,
) -> FastAPI:
    """App for ``workspace``; ``run_queue`` False leaves jobs queued (tests of the API only).

    ``lan``: LAN mode of ``serve --lan`` (pairing, sessions); None serves loopback only.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    store = JobStore(workspace / DB_NAME)
    queue = JobQueue(store, workspace, settings.server, command, stage_marker)
    server = settings.server
    notice = build_notice(server)
    lan_state = LanState(lan.directory) if lan is not None else None

    async def session_ok(request: Request) -> bool:
        """Loopback, no LAN mode, or a valid paired session (checked again in SSE streams)."""
        if lan_state is None or _client_is_local(request):
            return True
        cookie = request.cookies.get(SESSION_COOKIE)
        return await run_in_threadpool(lan_state.session_valid, cookie)

    pair_failures = FailureLimiter(server.lan_pair_failures_per_min)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if run_queue:
            queue.start()  # holds the workspace lock: no other server uses these uploads
            await run_in_threadpool(purge_trash, workspace)
            await run_in_threadpool(purge_orphan_flights, workspace)
            # results of CLI runs and scans from before KAN-91 (the queue publishes its jobs)
            await run_in_threadpool(publish_pending, workspace)
            # uploads that waited for a job when the server stopped (KAN-90)
            await run_in_threadpool(queue.import_pending)
            await run_in_threadpool(purge_stale, workspace, server.upload_stale_h * 3600)
        try:
            yield
        finally:
            if run_queue:
                await run_in_threadpool(queue.stop)

    app = FastAPI(
        title="drone-scan",
        version=__version__,
        description="Lokale API: Scans, Flüge, Pipeline-Jobs, Ergebnisse, Fortschritt (SSE).\n\n"
        + notice.text,
        license_info={"name": notice.license, "identifier": notice.license},
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        responses=_ERRORS,
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )
    app.state.queue, app.state.store = queue, store

    # HTTP only: a future websocket route needs its own Host/Origin and session check.
    @app.middleware("http")
    async def access_guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not _request_allowed(request, lan):
            response: Response = _error(403, "server.host_not_allowed")
        elif _needs_session(request.url.path) and not await session_ok(request):
            response = _error(401, "server.not_paired")
        else:
            response = await call_next(request)
        # The pairing token is in the URL of /pair: never pass it on as a referrer.
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.cause, exc.headers)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Only the type: messages may contain paths with names (CLAUDE.md).
        log.error("request_failed", error_type=type(exc).__name__)
        return _error(500, "common.unexpected")

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'][1:]) or e['loc'][0]}: {e['msg']}"
            for e in exc.errors()
        )
        code = "server.invalid_request"
        cause = f"{catalog.cause(code)} {details}"
        return _error(status.HTTP_422_UNPROCESSABLE_CONTENT, code, cause)

    def scan_dir(scan_id: str) -> Path:
        path = workspace / scan_id
        if not _SCAN_ID.fullmatch(scan_id) or not (path / SCAN_FILE).is_file():
            raise ApiError(404, "server.scan_not_found")
        return path

    def read_scan(scan_id: str) -> ScanMeta:
        path = scan_dir(scan_id)
        try:
            return load_scan(path)
        except ScanError as exc:
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc

    def manifest_of(scan_id: str, stage: str) -> Manifest:
        manifest = load_manifest(scan_dir(scan_id) / stage / MANIFEST_NAME)
        if manifest is None:
            raise ApiError(404, "server.result_not_found")
        return manifest

    # --- source notice (KAN-74) ---
    @app.get(f"{API_PREFIX}/about", tags=["system"])
    def about() -> SourceNotice:
        return notice

    # --- health ------------------------------------------------------------------------
    @app.get(f"{API_PREFIX}/health", tags=["system"])
    def health() -> Health:
        return Health(version=__version__, lan=lan is not None)

    # --- pre-flight capture guide (KAN-66) -------------------------------------------
    guide = capture_guide(settings.ingest)

    @app.get(f"{API_PREFIX}/capture-guide", tags=["system"])
    def get_capture_guide() -> CaptureGuide:
        """Checklist and flight pattern before the flight, with the limits of the quality ampel."""
        return guide

    # --- LAN pairing (KAN-54, ADR-0013) -----------------------------------------------
    def lan_mode() -> tuple[LanAccess, LanState]:
        if lan is None or lan_state is None:
            raise ApiError(404, "server.lan_disabled")
        return lan, lan_state

    @app.post(f"{API_PREFIX}/lan/pairing", status_code=201, tags=["system"])
    async def new_pairing(request: Request) -> PairingOffer:
        """New one-time pairing code with QR code; only on the server machine (loopback)."""
        access, state = lan_mode()
        if not _client_is_local(request):
            raise ApiError(403, "server.pairing_local_only")
        token, expires = await run_in_threadpool(
            state.issue_pairing_token, server.lan_pair_ttl_min * 60
        )
        url = pairing_url(access.host, access.port, token)
        return PairingOffer(
            url=url, expires=datetime.fromtimestamp(expires).astimezone(), qr_svg=qr_svg(url)
        )

    @app.get("/pair", include_in_schema=False)
    async def pair(request: Request, t: str = "") -> Response:
        """Exchange a one-time token for the session cookie, then 303 to a URL without it."""
        _, state = lan_mode()
        client = request.client.host if request.client else ""
        if pair_failures.blocked(client):
            raise ApiError(429, "server.pairing_rate_limited")
        session = await run_in_threadpool(state.redeem, t, server.lan_session_days * 86400)
        if session is None:
            pair_failures.failed(client)
            log.info("pairing_failed")  # never the token (ADR-0013, condition 1)
            raise ApiError(403, "server.pairing_invalid", headers={"Cache-Control": "no-store"})
        secret, _expires = session
        response = RedirectResponse(
            "/scans.html", status_code=303, headers={"Cache-Control": "no-store"}
        )
        response.set_cookie(
            SESSION_COOKIE,
            secret,
            max_age=int(server.lan_session_days * 86400),
            path="/",
            secure=True,
            httponly=True,
            samesite="strict",
        )
        log.info("device_paired")
        return response

    @app.get("/ca.crt", include_in_schema=False)
    def ca_certificate() -> FileResponse:
        """Public certificate of the local CA, to install on the phone (no key)."""
        access, _ = lan_mode()
        return FileResponse(
            access.ca_cert,
            media_type="application/x-x509-ca-cert",
            filename="drone-scan-ca.crt",
        )

    # --- scans and flights -------------------------------------------------------------
    def published_model(path: Path, status: ScanStatus) -> PublishedModel | None:
        """The published model. Never publishes here (no copy or lock in a request): a ready
        scan whose newer result came from the CLI gets None, so the page opens the stage
        results as before KAN-91; the next server start or job publishes it."""
        if status == "ready" and not is_published(path):
            return None
        return current_model(path)

    def summary(path: Path, meta: ScanMeta, latest_job: Job | None) -> ScanSummary:
        status = scan_status(path, meta.flights, latest_job)
        try:
            info = load_info(path)
        except ScanError:
            # Keep the scan visible (it can still be renamed, which rewrites info.yaml, or deleted).
            log.warning("scan_info_unreadable")
            info = ScanInfo()
        return ScanSummary(
            id=meta.id,
            name=display_name(meta, info),
            created=meta.created,
            flights=len(meta.flights),
            notes=info.notes,
            status=status,
            size_bytes=disk_usage(path),
            model=published_model(path, status),
        )

    def latest_job(scan_id: str) -> Job | None:
        return next(iter(store.jobs(scan_id)), None)

    @app.get(f"{API_PREFIX}/scans", tags=["scans"])
    def list_scans() -> list[ScanSummary]:
        """All scans, newest first, with status and disk usage."""
        latest: dict[str, Job] = {}
        for job in store.jobs():  # newest first: the first job per scan wins
            latest.setdefault(job.scan_id, job)
        scans: list[ScanSummary] = []
        for path in workspace.iterdir():
            if not _SCAN_ID.fullmatch(path.name) or not (path / SCAN_FILE).is_file():
                continue  # also skips scans being deleted (.deleted-*)
            try:
                scans.append(summary(path, load_scan(path), latest.get(path.name)))
            except ScanError:
                log.warning("scan_unreadable")
        return sorted(scans, key=lambda scan: (scan.created, scan.id), reverse=True)

    @app.post(f"{API_PREFIX}/scans", status_code=201, tags=["scans"])
    def new_scan(body: ScanCreate) -> ScanMeta:
        try:
            return create_scan(workspace, body.name)
        except ScanError as exc:
            raise ApiError(422, "server.invalid_request", str(exc)) from exc

    @app.get(f"{API_PREFIX}/scans/{{scan_id}}", tags=["scans"])
    def get_scan(scan_id: str) -> ScanMeta:
        meta = read_scan(scan_id)
        try:
            return meta.model_copy(
                update={"name": display_name(meta, load_info(scan_dir(scan_id)))}
            )
        except ScanError as exc:
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc

    @app.patch(f"{API_PREFIX}/scans/{{scan_id}}", tags=["scans"])
    def edit_scan(scan_id: str, body: ScanUpdate) -> ScanSummary:
        """Rename the scan and/or replace its notes. The id stays; no cached result is lost."""
        path = scan_dir(scan_id)
        meta = read_scan(scan_id)
        try:
            update_info(path, body.name, body.notes)
        except ScanError as exc:  # unreadable or deleted meanwhile (body checked by the model)
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc
        return summary(path, meta, latest_job(scan_id))

    @app.delete(f"{API_PREFIX}/scans/{{scan_id}}", tags=["scans"])
    def delete_scan(scan_id: str) -> DeletionRecord:
        """Delete the scan for good: videos, frames, models (also the published one), caches,
        partial uploads and its job history (KAN-63). Answers with the deletion log entry.

        Refused (409) while a job of the scan waits or runs. The UI asks for confirmation.
        Files that cannot be removed: 500 ``server.scan_delete_incomplete``; the next server
        start removes the rest.
        """
        scan_dir(scan_id)
        try:
            taken = queue.delete_scan(scan_id)
        except JobStateError as exc:
            raise ApiError(409, exc.code) from exc
        except (ScanError, FileNotFoundError) as exc:  # a parallel DELETE was faster
            raise ApiError(404, "server.scan_not_found") from exc
        except OSError as exc:
            raise ApiError(500, "server.scan_delete_failed") from exc
        try:
            record = finish_deletion(workspace, taken, "api")  # without a lock (KAN-85)
        except DeletionLogError as exc:
            raise _deletion_error("server.deletion_log_failed", exc.record) from exc
        if not record.complete:
            raise _deletion_error("server.scan_delete_incomplete", record)
        return record

    @app.get(f"{API_PREFIX}/scans/{{scan_id}}/flights", tags=["flights"])
    def list_flights(scan_id: str) -> list[FlightMeta]:
        return read_scan(scan_id).flights

    @app.delete(
        f"{API_PREFIX}/scans/{{scan_id}}/flights/{{flight_id}}", status_code=204, tags=["flights"]
    )
    def remove_flight(scan_id: str, flight_id: str) -> Response:
        """Remove one flight: its video, its entry in the scan and its derived results (KAN-83).

        The results of the following stages are invalidated, the next job recomputes them.
        Refused (409) while a job of the scan waits or runs. The UI asks for confirmation.
        """
        path = scan_dir(scan_id)
        if not FLIGHT_ID.fullmatch(flight_id):
            raise ApiError(404, "server.flight_not_found")
        try:
            trash = queue.remove_flight(scan_id, flight_id)
        except JobStateError as exc:
            raise ApiError(409, exc.code) from exc
        except FlightNotFoundError as exc:
            raise ApiError(404, "server.flight_not_found") from exc
        except ScanError as exc:  # the scan was deleted meanwhile (or is unreadable)
            if not (path / SCAN_FILE).is_file():
                raise ApiError(404, "server.scan_not_found") from exc
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc
        except OSError as exc:
            raise ApiError(500, "server.flight_remove_failed") from exc
        for entry in trash:
            remove_trash(entry)  # leftovers: purge_orphan_flights at the next start
        return Response(status_code=204)

    # --- storage cleanup (KAN-64) --------------------------------------------------------
    @app.get(f"{API_PREFIX}/scans/{{scan_id}}/cleanup", tags=["scans"])
    def cleanup_preview(scan_id: str) -> CleanupResult:
        """Dry run: how much a cleanup would free now (shown before the confirmation)."""
        path = scan_dir(scan_id)
        try:
            return plan_cleanup(path)
        except ScanError as exc:  # deleted meanwhile (or unreadable)
            if not (path / SCAN_FILE).is_file():
                raise ApiError(404, "server.scan_not_found") from exc
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc

    @app.post(f"{API_PREFIX}/scans/{{scan_id}}/cleanup", tags=["scans"])
    def cleanup(scan_id: str) -> CleanupResult:
        """Remove frames, the COLMAP database, training data and the PLY before compress.

        Videos, results, camera poses and the walkthrough stay; the next job recomputes all
        stages. Refused (409) while a job of the scan waits or runs. The UI asks first.
        """
        path = scan_dir(scan_id)
        try:
            trash = queue.clean_scan(scan_id)
        except JobStateError as exc:
            raise ApiError(409, exc.code) from exc
        except ScanError as exc:  # the scan was deleted meanwhile (or is unreadable)
            if not (path / SCAN_FILE).is_file():
                raise ApiError(404, "server.scan_not_found") from exc
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc
        except OSError as exc:
            raise ApiError(500, "server.cleanup_failed") from exc
        return finish_cleanup(path, trash)  # without a lock (KAN-85)

    upload_locks: dict[str, anyio.Lock] = {}

    @app.post(
        f"{API_PREFIX}/scans/{{scan_id}}/flights",
        status_code=201,
        tags=["flights"],
        response_model=FlightMeta,
        responses={202: {"model": UploadStatus, "description": "Chunk stored, upload incomplete."}},
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/octet-stream": {"schema": {"type": "string"}}},
            }
        },
    )
    async def upload_flight(
        scan_id: str,
        request: Request,
        filename: Annotated[str, Query(description="Original file name, e.g. flug1.mp4.")],
        camera: Annotated[
            str | None, Query(description="Name of a shipped camera profile (GET via CLI).")
        ] = None,
        upload_id: Annotated[
            str | None,
            Header(description="Chunked upload: client-chosen id, [a-z0-9-], 8-64 characters."),
        ] = None,
        content_range: Annotated[
            str | None,
            Header(description="Chunked upload: `bytes <first>-<last>/<total>` of this chunk."),
        ] = None,
    ) -> FlightMeta | JSONResponse:
        """Video of one battery flight as raw request body (streamed, not multipart).

        With ``Upload-Id`` and ``Content-Range`` the body is one chunk of the video (resumable,
        KAN-30): 202 with the stored offset until the last chunk, then 201 with the flight.
        A chunk must start at the stored offset (else 409 with header ``Upload-Offset``); after
        an interruption GET /api/scans/{scan_id}/uploads/{upload_id} tells where to continue.
        While a job of the scan waits or runs, the complete video is answered with 202 and
        ``pending: true`` (also without chunks, with a server-chosen upload id): the flight is
        added after the job and then reported by the upload status (KAN-90).
        """
        target_dir = scan_dir(scan_id)
        name = Path(filename).name
        if not _FILENAME.fullmatch(name) or Path(name).suffix.lower() not in VIDEO_SUFFIXES:
            raise ApiError(
                422,
                "server.invalid_request",
                f"Ungültiger Dateiname. Erlaubt: {', '.join(sorted(VIDEO_SUFFIXES))}.",
            )
        if camera is not None:
            # Names only: a path would let any caller make the server read files on disk.
            if camera not in available_cameras():
                known = ", ".join(available_cameras())
                raise ApiError(
                    422,
                    "capture.camera_profile_invalid",
                    f"Unbekanntes Kameraprofil. Bekannt: {known}.",
                )
            try:
                load_camera(camera)  # checked before any data; the import loads it by name
            except CameraError as exc:
                raise ApiError(422, "capture.camera_profile_invalid", str(exc)) from exc
        limit = int(server.max_upload_gb * GIB)
        uploads = target_dir / UPLOAD_DIR
        if upload_id is not None or content_range is not None:
            return await upload_chunk(
                request, target_dir, name, camera, limit, upload_id, content_range
            )
        uploads.mkdir(exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=uploads))
        try:
            video = tmp / name
            try:
                with video.open("wb") as handle:
                    size, end = await read_body(
                        request, handle, limit, server.upload_idle_timeout_s
                    )
            except OSError as exc:
                raise ApiError(500, "server.upload_failed") from exc
            if end is BodyEnd.TOO_LONG:
                raise ApiError(413, "server.upload_too_large")
            if end is BodyEnd.STALLED:
                raise ApiError(408, "server.upload_stalled")
            if end is BodyEnd.DISCONNECTED:
                raise ApiError(500, "server.upload_failed")
            if size == 0:
                raise ApiError(422, "server.invalid_request", "Der Upload enthält keine Daten.")
            # a server-side upload id: during a job the client polls it (KAN-90)
            part = PartialUpload(uploads, str(uuid.uuid4()))
            await run_in_threadpool(part.begin, name, size, camera)
            video.replace(part.data)
            result = await complete_upload(target_dir, part)
            if isinstance(result, FlightMeta):
                await run_in_threadpool(part.forget)  # nobody knows this id: no marker needed
            return result
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def complete_upload(target_dir: Path, part: PartialUpload) -> FlightMeta | JSONResponse:
        """All bytes are stored: add the flight now, or after the scan's job (KAN-90).

        The video is checked first, so an invalid one is refused at once and not only after
        the job. While a job of the scan waits or runs it keeps a stable flight list: the
        upload is marked pending (202) and the job queue adds it once the job has ended.
        """
        try:
            await run_in_threadpool(probe_video, part.data)
        except ProbeError as exc:
            await run_in_threadpool(part.discard)  # invalid video: resuming cannot help
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc
        if not await run_in_threadpool(queue.import_or_defer, target_dir.name, part.mark_pending):
            log.info("upload_pending")
            return pending_answer(part)
        try:
            return await run_in_threadpool(part.add_to_scan, target_dir)
        except FileNotFoundError as exc:  # scan deleted during the upload
            raise ApiError(404, "server.scan_not_found") from exc
        except ScanError as exc:
            await run_in_threadpool(part.discard)
            raise ApiError(422, "capture.scan_invalid", str(exc)) from exc
        except CameraError as exc:
            await run_in_threadpool(part.discard)
            raise ApiError(422, "capture.camera_profile_invalid", str(exc)) from exc
        except BaseException:
            await run_in_threadpool(part.discard)
            raise
        finally:
            # synchronous on purpose: it must also run when the request is cancelled; the queue
            # lock is only held briefly (job state changes, renames of scans and flights)
            queue.end_import(target_dir.name)

    def pending_answer(part: PartialUpload) -> JSONResponse:
        status_ = part.status()
        if status_ is None:  # added meanwhile and its marker already purged: unlikely
            raise ApiError(404, "server.upload_not_found")
        return JSONResponse(status_.model_dump(mode="json"), status_code=202)

    def known_result(
        part: PartialUpload, chunk: ChunkRange, name: str
    ) -> FlightMeta | JSONResponse | None:
        """Answer for a repeated last chunk: the flight, or 202 while it waits for a job."""
        done = part.finished()
        if done is not None and (done.total, done.flight.source_name) == (chunk.total, name):
            return done.flight  # the first answer got lost
        meta = part.meta()
        same_file = meta is not None and (meta.total, meta.filename) == (chunk.total, name)
        if part.pending() and same_file:
            return pending_answer(part)
        return None

    @asynccontextmanager
    async def upload_lock(key: str) -> AsyncIterator[None]:
        """One request per upload at a time; the entry goes once nobody holds or awaits it."""
        lock = upload_locks.setdefault(key, anyio.Lock())
        try:
            async with lock:
                yield
        finally:
            if not lock.locked() and lock.statistics().tasks_waiting == 0:
                upload_locks.pop(key, None)

    async def upload_chunk(
        request: Request,
        target_dir: Path,
        name: str,
        camera: str | None,
        limit: int,
        upload_id: str | None,
        content_range: str | None,
    ) -> FlightMeta | JSONResponse:
        chunk = parse_content_range(content_range or "")
        if upload_id is None or not UPLOAD_ID.fullmatch(upload_id) or chunk is None:
            raise ApiError(
                422,
                "server.invalid_request",
                "Teil-Uploads brauchen die Header Upload-Id ([a-z0-9-], 8–64 Zeichen) und "
                "Content-Range: bytes <erstes>-<letztes>/<gesamt>.",
            )
        part = PartialUpload(target_dir / UPLOAD_DIR, upload_id)
        key = f"{target_dir.name}/{upload_id}"
        async with upload_lock(key):
            known = await run_in_threadpool(known_result, part, chunk, name)
            if known is not None:
                return known
            try:
                await run_in_threadpool(check_chunk, part, chunk, name, camera, limit)
            except OffsetMismatch as exc:
                raise ApiError(409, exc.code, headers={"Upload-Offset": str(exc.offset)}) from exc
            except ChunkError as exc:
                raise ApiError(exc.status_code, exc.code, exc.cause) from exc
            except OSError as exc:
                raise ApiError(500, "server.upload_failed") from exc
        # The body is read without the lock: a hanging connection must not block the client's
        # retry over another route (KAN-85); the bytes are appended under the lock afterwards.
        staged = new_staging_file(part)
        try:
            try:
                with staged.open("wb") as handle:
                    received, end = await read_body(
                        request, handle, chunk.length, server.upload_idle_timeout_s
                    )
            except FileNotFoundError as exc:  # discarded (DELETE) or completed meanwhile
                raise ApiError(404, "server.upload_not_found") from exc
            except OSError as exc:
                raise ApiError(500, "server.upload_failed") from exc
            if end is BodyEnd.TOO_LONG:
                raise ApiError(
                    422,
                    "server.invalid_request",
                    "Der Teil ist länger als im Content-Range angegeben. "
                    "Abhilfe: Upload fortsetzen.",
                )
            async with upload_lock(key):
                return await store_chunk(part, chunk, staged, received, end, target_dir, name)
        finally:
            staged.unlink(missing_ok=True)

    async def store_chunk(
        part: PartialUpload,
        chunk: ChunkRange,
        staged: Path,
        received: int,
        end: BodyEnd,
        target_dir: Path,
        name: str,
    ) -> FlightMeta | JSONResponse:
        """Append a received chunk (upload lock held); add the video after the last one."""
        known = await run_in_threadpool(known_result, part, chunk, name)
        if known is not None:
            return known  # another request for the same last chunk completed the upload
        try:
            offset = await run_in_threadpool(commit_chunk, part, chunk, staged, received)
        except OffsetMismatch as exc:
            # 408 also when the hanging bytes are useless: the client continues at the offset
            code = "server.upload_stalled" if end is BodyEnd.STALLED else exc.code
            status_code = 408 if end is BodyEnd.STALLED else 409
            raise ApiError(status_code, code, headers={"Upload-Offset": str(exc.offset)}) from exc
        except ChunkError as exc:
            raise ApiError(exc.status_code, exc.code, exc.cause) from exc
        except OSError as exc:
            raise ApiError(500, "server.upload_failed") from exc
        if end is BodyEnd.STALLED:
            raise ApiError(408, "server.upload_stalled", headers={"Upload-Offset": str(offset)})
        if offset < chunk.total:
            status_ = UploadStatus(
                upload_id=part.upload_id, filename=name, offset=offset, total=chunk.total
            )
            return JSONResponse(status_.model_dump(mode="json"), status_code=202)
        return await complete_upload(target_dir, part)

    def partial_upload(scan_id: str, upload_id: str) -> PartialUpload:
        if not UPLOAD_ID.fullmatch(upload_id):
            raise ApiError(404, "server.upload_not_found")
        return PartialUpload(scan_dir(scan_id) / UPLOAD_DIR, upload_id)

    @app.get(f"{API_PREFIX}/scans/{{scan_id}}/uploads/{{upload_id}}", tags=["flights"])
    def upload_status(scan_id: str, upload_id: str) -> UploadStatus:
        """Stored offset of a chunked upload: the next chunk starts there. A completed upload
        reports offset == total and its flight (until it is purged as stale)."""
        status_ = partial_upload(scan_id, upload_id).status()
        if status_ is None:
            raise ApiError(404, "server.upload_not_found")
        return status_

    @app.delete(
        f"{API_PREFIX}/scans/{{scan_id}}/uploads/{{upload_id}}", status_code=204, tags=["flights"]
    )
    async def discard_upload(scan_id: str, upload_id: str) -> Response:
        """Discard a partial upload (stale ones are also removed at server start)."""
        part = partial_upload(scan_id, upload_id)
        async with upload_lock(f"{scan_id}/{upload_id}"):
            # through the queue: waits while a pending upload of the scan is being added
            if not await run_in_threadpool(queue.discard_upload, scan_id, part):
                raise ApiError(404, "server.upload_not_found")
        return Response(status_code=204)

    # --- results -----------------------------------------------------------------------
    @app.get(f"{API_PREFIX}/scans/{{scan_id}}/results", tags=["results"])
    def list_results(scan_id: str) -> list[StageResult]:
        path = scan_dir(scan_id)
        results: list[StageResult] = []
        for stage in PIPELINE:
            manifest = load_manifest(path / stage / MANIFEST_NAME)
            if manifest is None:
                continue
            files = [f for f in RESULT_FILES.get(stage, ()) if (path / stage / f).is_file()]
            results.append(
                StageResult(
                    stage=stage,
                    status=manifest.status,
                    exit_code=manifest.exit_code,
                    error_code=manifest.error_code,
                    finished=manifest.finished,
                    warnings=manifest.warnings,
                    hints=manifest.hints,
                    files=files if manifest.status == "ok" else [],
                )
            )
        return results

    @app.get(f"{API_PREFIX}/scans/{{scan_id}}/results/{{stage}}", tags=["results"])
    def get_result(scan_id: str, stage: StageName) -> Manifest:
        return manifest_of(scan_id, stage)

    @app.get(
        f"{API_PREFIX}/scans/{{scan_id}}/results/{{stage}}/files/{{file_path:path}}",
        tags=["results"],
        response_class=FileResponse,
    )
    def get_result_file(scan_id: str, stage: StageName, file_path: str) -> FileResponse:
        manifest = manifest_of(scan_id, stage)
        target = scan_dir(scan_id) / stage / file_path
        if (
            manifest.status != "ok"
            or file_path not in RESULT_FILES.get(stage, ())
            or not target.is_file()
        ):
            raise ApiError(404, "server.result_not_found")
        media_type = "application/octet-stream" if target.suffix == ".spz" else None
        return FileResponse(target, filename=Path(file_path).name, media_type=media_type)

    # --- published model (KAN-91) -------------------------------------------------------
    @app.get(f"{API_PREFIX}/scans/{{scan_id}}/model", tags=["results"])
    def get_model(scan_id: str) -> PublishedModel:
        """The model the walkthrough opens; it stays while a job recomputes the scan."""
        path = scan_dir(scan_id)
        status = scan_status(path, read_scan(scan_id).flights, latest_job(scan_id))
        model = published_model(path, status)
        if model is None:
            raise ApiError(404, "server.model_not_found")
        return model

    @app.get(
        f"{API_PREFIX}/scans/{{scan_id}}/model/{{version}}/{{name}}",
        tags=["results"],
        response_class=FileResponse,
    )
    def get_model_file(scan_id: str, version: str, name: str) -> FileResponse:
        """``scene.spz`` or ``quality.json`` of one version; a version never changes."""
        target = model_file(scan_dir(scan_id), version, name)
        try:
            stat = os.stat(target) if target is not None else None
        except OSError:  # version pruned or scan deleted meanwhile
            stat = None
        if target is None or stat is None:
            raise ApiError(404, "server.model_not_found")
        media_type = "application/octet-stream" if name == SCENE_FILE else "application/json"
        return FileResponse(target, filename=name, media_type=media_type, stat_result=stat)

    # --- jobs --------------------------------------------------------------------------
    @app.post(f"{API_PREFIX}/jobs", status_code=201, tags=["jobs"])
    def new_job(body: JobCreate) -> Job:
        scan_dir(body.scan_id)
        if body.profile is not None and body.profile not in available_profiles():
            raise ApiError(422, "server.profile_unknown")
        if body.preview:
            profile = settings.server.preview_profile
            if profile is None or profile not in available_profiles():
                raise ApiError(422, "server.preview_unavailable")
        else:
            profile = body.profile or settings.profile
        try:
            return queue.submit(
                body.scan_id,
                list(body.stages),
                profile,
                body.force,
                accept_quality=body.accept_quality,
                preview=is_preview_profile(profile),
            )
        except JobStateError as exc:
            raise ApiError(404 if exc.code == "server.scan_not_found" else 409, exc.code) from exc

    @app.get(f"{API_PREFIX}/jobs", tags=["jobs"])
    def list_jobs(scan_id: str | None = None) -> list[Job]:
        return store.jobs(scan_id)

    @app.get(f"{API_PREFIX}/jobs/{{job_id}}", tags=["jobs"])
    def job_details(job: Annotated[Job, Depends(existing_job)]) -> Job:
        return job

    @app.post(f"{API_PREFIX}/jobs/{{job_id}}/cancel", tags=["jobs"])
    def cancel_job(job: Annotated[Job, Depends(existing_job)]) -> Job:
        """Cancel the job. A running job is returned still running: its stage gets SIGINT and
        the final state (cancelled) follows via the event stream or GET /api/jobs/{job_id}."""
        try:
            return queue.cancel(job.id)
        except JobStateError as exc:
            raise ApiError(409, exc.code) from exc

    @app.post(f"{API_PREFIX}/jobs/{{job_id}}/resume", tags=["jobs"])
    def resume_job(job: Annotated[Job, Depends(existing_job)]) -> Job:
        try:
            return queue.resume(job.id)
        except JobStateError as exc:
            raise ApiError(409, exc.code) from exc

    @app.get(
        f"{API_PREFIX}/jobs/{{job_id}}/events",
        tags=["jobs"],
        response_class=EventSourceResponse,
        responses={200: {"model": JobEvent, "description": "text/event-stream of JobEvent"}},
    )
    async def job_events(
        request: Request,
        job: Annotated[Job, Depends(existing_job)],
        last_event_id: Annotated[int | None, Header(ge=0)] = None,
    ) -> AsyncIterator[ServerSentEvent]:
        """Progress as Server-Sent Events (event = job|stage, id for Last-Event-ID).

        Ends after the event of the final job status, or when the device was unpaired.
        """
        job_id = job.id
        seq = last_event_id or 0
        while True:
            if not await session_ok(request):  # `lan unpair` also ends open streams
                return
            # Status before events: status and final event are written in one transaction.
            current = await run_in_threadpool(store.get, job_id)
            events = await run_in_threadpool(store.events_after, job_id, seq)
            for event in events:
                seq = event.seq
                yield ServerSentEvent(data=event, event=event.type, id=str(event.seq))
            if (current is None or current.status in FINAL) and not events:
                return
            await anyio.sleep(server.events_poll_s)

    # --- PWA (KAN-54): after all routes, so /api, /pair and /ca.crt take precedence -------
    viewer_dir = server.viewer_dir or DEFAULT_VIEWER_DIR
    if (viewer_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=viewer_dir, html=True), name="viewer")
    else:
        log.warning("viewer_missing", hint="make viewer-build")  # no path: may contain names

    return app
